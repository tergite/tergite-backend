# This code is part of Tergite
#
# (C) Copyright Chalmers Next Labs AB 2026
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
"""Runs the jobs as rows of the SQL database, which each worker claims, instead of on RQ's queues

A device's heavy worker claims the job the bookings let execute, then its oldest job to
preprocess, then its due recalibration; a light worker claims every device's oldest job to
postprocess. A booking's start and end are times the claim compares with now, a recalibration
is a row with a due time, a cancelled job one no claim takes, and a job whose stage outlives
its timeout is failed by whichever worker next looks. A worker with nothing to claim waits for
a wake-up, the next change in the bookings, or the fallback wait, whichever comes first. Each
pass first sends MSS the events kept while it could not be reached.
"""

import logging
import math
import signal
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable, Iterator, NoReturn, Optional, Type

from filelock import Timeout as FileLockTimeout
from sqlalchemy import Engine
from sqlmodel import Session, col, delete, or_, select
from sqlmodel.sql.expression import SelectOfScalar

from libs.queues.dtos import Job, JobStatus, Stage
from utils.datetime import get_utc_now, to_utc
from utils.exc import ItemNotFoundError, PostProcessingError, TimeLimitReached
from utils.sql_db import open_immediate_session

from ..booking import Booking, get_active_booking, get_next_booking
from ..devices import is_offline
from ..external.mss import delete_expired_mss_nonces, send_kept_mss_events
from .deadlines import WorkerDeadline
from .dtos import RecalibrationInfo, RecalibrationStatus
from .resources import DeviceResources
from .store import JobRow, RecalibrationRow
from .utils import (
    delete_job_files,
    mark_job_failed,
    update_job_in_mss,
    update_job_stage,
)
from .wakeups import WakeUpListener, WorkerKind, wake_workers

# what a worker may take past the time its step is allowed, MSS's response timeout aside,
# before the process that started it takes it to be stuck
_DEADLINE_MARGIN_SECONDS = 60.0
# picks, in the session, a waiting job of the device at the stage, or none
_RowPicker = Callable[[Session, DeviceResources, Stage], Optional[JobRow]]
_TERMINAL_STATUSES = tuple(status.value for status in JobStatus if status.is_terminal())
_ENDED_RECALIBRATION_STATUSES = (
    RecalibrationStatus.FINISHED,
    RecalibrationStatus.FAILED,
)


class Dispatcher:
    """Claims and runs the work of its devices: the heavy work, a device's recalibrations,
    preprocessing and executions; the light work, every device's postprocessing"""

    # a heavy worker runs one device, which switching off stops
    should_wait_while_offline = True

    def __init__(
        self,
        devices: dict[str, DeviceResources],
        should_run_heavy: bool,
        should_run_light: bool,
        deadline: Optional[WorkerDeadline] = None,
    ):
        """
        Args:
            devices: the resources of the devices whose work it runs, by name
            should_run_heavy: whether it runs the heavy work
            should_run_light: whether it runs the light work
            deadline: the deadline it sets itself as it goes, for the process that
                started it to check; default: none
        """
        self.device_resources = devices
        self._should_run_heavy = should_run_heavy
        self._should_run_light = should_run_light
        self._is_stopped = False
        self._listener: Optional[WakeUpListener] = None
        # the device a pass starts from, the one after that which last ran something, so
        # that a light worker takes its devices in turn
        self._next_device_index = 0
        self._deadline = deadline
        # by device, the monotonic time before which MSS, found unreachable, is not tried
        self._mss_retry_times: dict[str, float] = {}

    def run(self, is_burst: bool = False, max_jobs: Optional[int] = None) -> bool:
        """Runs what is due until stopped, or, in a burst, until nothing is

        Args:
            is_burst: whether to stop once nothing is due
            max_jobs: the most stages or recalibrations to run; default: no limit

        Returns:
            whether it ran anything
        """
        if not is_burst:
            self._listener = WakeUpListener(
                self.device_resources.values(), kinds=self._get_kinds()
            )
        run_count = 0
        try:
            devices = list(self.device_resources.values())
            while not self._is_stopped and (max_jobs is None or run_count < max_jobs):
                has_run = False
                for offset in range(len(devices)):
                    index = (self._next_device_index + offset) % len(devices)
                    if self._run_once(devices[index]):
                        has_run = True
                        run_count += 1
                        self._next_device_index = index + 1
                        break
                if not has_run:
                    if is_burst:
                        break
                    wait_seconds = self._get_wait_seconds()
                    if self._deadline is not None:
                        self._deadline.set_in(wait_seconds + _DEADLINE_MARGIN_SECONDS)
                    self._listener.wait(timeout=wait_seconds)
        finally:
            if self._listener is not None:
                self._listener.close()
                self._listener = None
        return run_count > 0

    def stop(self) -> None:
        """Stops the run after the work under way"""
        self._is_stopped = True
        if self._listener is not None:
            self._listener.wake()

    def _get_kinds(self) -> list[WorkerKind]:
        kinds: list[WorkerKind] = []
        if self._should_run_heavy:
            kinds.append("heavy")
        if self._should_run_light:
            kinds.append("light")
        return kinds

    def _get_wait_seconds(self) -> float:
        """Gets the seconds to the bookings' next change in which jobs may execute, at most
        the shortest of its devices' BCC_MAX_WORKER_WAIT_TIME: the delay of a lost wake-up, a
        due recalibration, or the failure of a job whose worker died"""
        max_wait_seconds = min(
            device.settings.max_worker_wait_time
            for device in self.device_resources.values()
        )
        change_times = []
        if self._should_run_heavy:
            change_times = [
                get_next_change_at(device) for device in self.device_resources.values()
            ]
        next_change_at = min(filter(None, change_times), default=None)
        if next_change_at is None:
            return max_wait_seconds
        seconds_to_change = (next_change_at - get_utc_now()).total_seconds()
        return min(seconds_to_change, max_wait_seconds)

    def _run_once(self, device: DeviceResources) -> bool:
        if self._deadline is not None:
            # for telling MSS of the kept events and of overdue jobs
            self._deadline.set_in(
                device.settings.mss_response_timeout + _DEADLINE_MARGIN_SECONDS
            )
        self._sync_with_mss(device)
        fail_overdue_jobs(device)
        fail_jobs_queued_too_long(device)
        delete_expired_mss_nonces(device.bookings_db)
        delete_expired_jobs(device)
        delete_expired_recalibrations(device)
        if self._should_run_light and run_next_postprocessing(device, self._deadline):
            return True
        if not self._should_run_heavy:
            return False

        device_name = device.settings.default_prefix
        if self.should_wait_while_offline and is_offline(
            device.bookings_db, device_name
        ):
            return False
        # recalibration last, when the device has no job to run
        return (
            run_next_execution(device, self._deadline)
            or run_next_preprocessing(device, self._deadline)
            or run_due_recalibration(device, self._deadline)
        )

    def _sync_with_mss(self, device: DeviceResources) -> None:
        """Sends MSS the device's kept events and, from its heavy worker, keeps it connected
        so that MSS counts it online, as after MSS restarts; tries one connection, and after
        a failure not again for the longest reconnection delay, so that an unreachable MSS
        costs the worker little"""
        device_name = device.settings.default_prefix
        if time.monotonic() < self._mss_retry_times.get(device_name, 0.0):
            return
        is_reached = send_kept_mss_events(
            device.bookings_db, device.mss_client, max_reconnections=0
        )
        if is_reached and self._should_run_heavy:
            is_reached = device.mss_client.ensure_connected()
        if not is_reached:
            self._mss_retry_times[device_name] = (
                time.monotonic() + device.settings.mss_max_reconnection_delay
            )


def enqueue_job(
    device: DeviceResources, job: Job, is_booking_excluded: bool = False
) -> None:
    """Stores the new job for a heavy worker to preprocess

    Args:
        device: what the device runs on
        job: the job, at its preprocessing queue's stage
        is_booking_excluded: whether a booker's job is to wait for the time outside bookings

    Raises:
        ConflictError: job_id {job_id} already exists
    """
    device.jobs_store.insert(job)
    if is_booking_excluded:
        with Session(device.bookings_db) as session:
            row = session.get(JobRow, (device.settings.default_prefix, job.job_id))
            row.is_booking_excluded = True
            session.add(row)
            session.commit()
    wake_workers(device, "heavy")


def mark_preprocessed(device: DeviceResources, job: Job) -> None:
    """Leaves the preprocessed job for the bookings to let execute, or fails a booker's that
    is too long for what is left of their booking

    Args:
        device: what the device runs on
        job: the preprocessed job
    """
    now = get_utc_now()
    booking = get_active_booking(device.bookings_db, device.settings.default_prefix)
    if (
        booking is not None
        and booking.user_id == job.user_id
        and not _is_booking_excluded(device, job.job_id)
        and (job.estimated_duration or 0) > (booking.end_utc - now).total_seconds()
    ):
        _fail_job(
            device, job.job_id, reason="job too long for the time left in the booking"
        )
        return

    update_job_stage(device.jobs_store, job_id=job.job_id, stage=Stage.EXEC_Q)


def mark_executed(device: DeviceResources, job_id: str, results_file: str) -> Job:
    """Leaves the executed job for a light worker to postprocess its results file

    Args:
        device: what the device runs on
        job_id: the id of the executed job
        results_file: the path to the file of the job's raw results

    Returns:
        the job, at its postprocessing queue's stage

    Raises:
        ItemNotFoundError: '{job_id}' not found
    """
    # before the stage, which lets a light worker claim the job and read its results file
    with Session(device.bookings_db) as session:
        row = session.get(JobRow, (device.settings.default_prefix, job_id))
        if row is None:
            raise ItemNotFoundError(f"'{job_id}' not found")
        row.executed_at = get_utc_now()
        row.results_file = results_file
        session.add(row)
        session.commit()
    job = update_job_stage(device.jobs_store, job_id=job_id, stage=Stage.PST_PROC_Q)
    wake_workers(device, "light")
    return job


def mark_postprocessed(device: DeviceResources, job_id: str) -> None:
    """Moves the postprocessed job to its final stage, and tells MSS

    Args:
        device: what the device runs on
        job_id: the id of the postprocessed job
    """
    job = update_job_stage(device.jobs_store, job_id=job_id, stage=Stage.FINAL_Q)
    if job.status == JobStatus.SUCCESSFUL:
        job = update_job_stage(device.jobs_store, job_id=job_id, stage=Stage.FINAL_W)

    update_job_in_mss(device.bookings_db, device.mss_client, payload=job)


def run_next_preprocessing(
    device: DeviceResources, deadline: Optional[WorkerDeadline] = None
) -> bool:
    """Preprocesses the device's oldest job waiting for it

    Args:
        device: what the device runs on
        deadline: the worker's deadline, which preprocessing's time limit sets

    Returns:
        whether there was one
    """
    # imported here, as importing the tasks loads libraries the API need not
    from .tasks import preprocess

    row = _claim_job(device, Stage.PRE_PROC_Q, _pick_oldest)
    if row is None:
        return False
    job = Job.model_validate_json(row.data)
    job_file = device.settings.job_upload_pool / job.job_id
    with _ignore_deletion(job.job_id):
        preprocessed_job = _run_logged(
            preprocess,
            device,
            job,
            job_file=job_file,
            timeout=device.settings.max_preprocessing_time,
            deadline=deadline,
        )
        if preprocessed_job is not None:
            mark_preprocessed(device, preprocessed_job)
    return True


def run_next_execution(
    device: DeviceResources, deadline: Optional[WorkerDeadline] = None
) -> bool:
    """Executes the job the bookings let run next on the device

    Args:
        device: what the device runs on
        deadline: the worker's deadline, which execution's time limit sets

    Returns:
        whether there was one
    """
    from .tasks import execute

    row = _claim_job(device, Stage.EXEC_Q, _pick_next_execution)
    if row is None:
        return False
    job = Job.model_validate_json(row.data)
    with _ignore_deletion(job.job_id):
        results_file = _run_logged(
            execute,
            device,
            job,
            timeout=device.settings.max_execution_time,
            deadline=deadline,
        )
        if results_file is not None:
            mark_executed(device, job.job_id, results_file=results_file)
    return True


def run_next_postprocessing(
    device: DeviceResources, deadline: Optional[WorkerDeadline] = None
) -> bool:
    """Postprocesses the device's oldest executed job

    Args:
        device: what the device runs on
        deadline: the worker's deadline, which postprocessing's time limit sets

    Returns:
        whether there was one
    """
    from .tasks import postprocess

    row = _claim_job(device, Stage.PST_PROC_Q, _pick_oldest)
    if row is None:
        return False
    job = Job.model_validate_json(row.data)
    with _ignore_deletion(job.job_id):
        try:
            with _raise_after(
                device.settings.max_postprocessing_time,
                device=device,
                deadline=deadline,
            ):
                postprocess(device, job, results_file=row.results_file)
        except PostProcessingError as exp:
            logging.error(exp.exp)
            _fail_job(device, exp.job_id, reason="error during post processing")
        else:
            mark_postprocessed(device, job.job_id)
    return True


def run_due_recalibration(
    device: DeviceResources, deadline: Optional[WorkerDeadline] = None
) -> bool:
    """Recalibrates the device if one is due, having first scheduled the next

    Args:
        device: what the device runs on
        deadline: the worker's deadline, which recalibration's time limit sets

    Returns:
        whether one was due
    """
    from .tasks import recalibrate

    now = get_utc_now()
    with open_immediate_session(device.bookings_db) as session:
        row = session.exec(
            select(RecalibrationRow)
            .where(
                col(RecalibrationRow.device_name) == device.settings.default_prefix,
                col(RecalibrationRow.status) == RecalibrationStatus.SCHEDULED,
                col(RecalibrationRow.due_at) <= now,
            )
            .order_by(col(RecalibrationRow.due_at))
            .with_for_update(skip_locked=True)
        ).first()
        if row is None:
            return False
        row.status, row.started_at = RecalibrationStatus.STARTED, now
        session.add(row)
        if row.interval:
            session.add(
                RecalibrationRow(
                    device_name=row.device_name,
                    status=RecalibrationStatus.SCHEDULED,
                    due_at=now + timedelta(seconds=row.interval),
                    interval=row.interval,
                )
            )
        session.commit()
        recalibration_id = row.id

    status, error = RecalibrationStatus.FINISHED, None
    try:
        with _raise_after(
            device.settings.max_recalibration_queue_time,
            device=device,
            deadline=deadline,
            error=TimeLimitReached,
        ):
            recalibrate(device)
    except (Exception, TimeLimitReached) as exp:
        logging.error(f"recalibration failed: {exp}")
        status, error = RecalibrationStatus.FAILED, f"{exp!r}"
    _record_recalibration_end(
        device.bookings_db, recalibration_id, status=status, error=error
    )
    return True


def fail_overdue_jobs(device: DeviceResources) -> None:
    """Fails the device's jobs whose stage has run past its timeout, as their worker died

    Args:
        device: what the device runs on
    """
    timeouts = {
        Stage.PRE_PROC_W: device.settings.max_preprocessing_time,
        Stage.EXEC_W: device.settings.max_execution_time,
        Stage.PST_PROC_W: device.settings.max_postprocessing_time,
    }
    # a timeout of 0 is none
    timeouts = {stage: timeout for stage, timeout in timeouts.items() if timeout > 0}
    if not timeouts:
        return
    now = get_utc_now()
    with Session(device.bookings_db) as session:
        overdue_job_ids = session.exec(
            select(JobRow.job_id).where(
                col(JobRow.device_name) == device.settings.default_prefix,
                col(JobRow.status).not_in(_TERMINAL_STATUSES),
                or_(
                    *(
                        (col(JobRow.stage) == stage.name)
                        & (col(JobRow.claimed_at) < now - timedelta(seconds=timeout))
                        for stage, timeout in timeouts.items()
                    )
                ),
            )
        ).all()
    for job_id in overdue_job_ids:
        with _ignore_deletion(job_id):
            _fail_job(device, job_id, reason="timed out")


def fail_jobs_queued_too_long(device: DeviceResources) -> None:
    """Fails the device's preprocessed jobs that have waited past BCC_MAX_EXECUTION_QUEUE_TIME
    to execute, e.g. finding no room between bookings, rather than leave them waiting; it
    counts from when each was last written, as nothing writes a waiting job before its claim

    Args:
        device: what the device runs on
    """
    max_wait_seconds = device.settings.max_execution_queue_time
    # a limit of 0 is none
    if max_wait_seconds <= 0:
        return
    with Session(device.bookings_db) as session:
        waited_job_ids = session.exec(
            select(JobRow.job_id).where(
                col(JobRow.device_name) == device.settings.default_prefix,
                col(JobRow.stage) == Stage.EXEC_Q.name,
                col(JobRow.status).not_in(_TERMINAL_STATUSES),
                col(JobRow.updated_at)
                < get_utc_now() - timedelta(seconds=max_wait_seconds),
            )
        ).all()
    for job_id in waited_job_ids:
        with _ignore_deletion(job_id):
            _fail_job(
                device,
                job_id,
                reason=f"waited longer than {max_wait_seconds} s to execute",
            )


def delete_expired_jobs(device: DeviceResources) -> None:
    """Deletes the device's jobs that ended over BCC_JOBS_STORE_TTL ago, and their files

    Args:
        device: what the device runs on
    """
    for job_id, experiment_folder in device.jobs_store.delete_expired().items():
        delete_job_files(device.settings, job_id, experiment_folder=experiment_folder)


def delete_expired_recalibrations(device: DeviceResources) -> None:
    """Deletes the device's recalibrations that ended over BCC_RECALIBRATIONS_TTL ago, but
    the last that ended, which /recalibration/info shows

    Args:
        device: what the device runs on
    """
    device_name = device.settings.default_prefix
    expired_at = get_utc_now() - timedelta(seconds=device.settings.recalibrations_ttl)
    with Session(device.bookings_db) as session:
        ended = select(RecalibrationRow.id).where(
            col(RecalibrationRow.device_name) == device_name,
            col(RecalibrationRow.status).in_(_ENDED_RECALIBRATION_STATUSES),
        )
        last_id = session.exec(
            ended.order_by(col(RecalibrationRow.ended_at).desc())
        ).first()
        if last_id is None:
            return
        session.exec(
            delete(RecalibrationRow).where(
                col(RecalibrationRow.device_name) == device_name,
                col(RecalibrationRow.status).in_(_ENDED_RECALIBRATION_STATUSES),
                col(RecalibrationRow.ended_at) <= expired_at,
                col(RecalibrationRow.id) != last_id,
            )
        )
        session.commit()


def fail_abandoned_recalibrations(device: DeviceResources) -> None:
    """Fails the device's recalibrations that a worker started and stopped before they ended,
    as it died or was killed; unless one is running, which holds the executor lock

    Args:
        device: what the device runs on
    """
    try:
        with device.executor_lock.acquire(timeout=0):
            with Session(device.bookings_db) as session:
                for row in session.exec(
                    select(RecalibrationRow).where(
                        col(RecalibrationRow.device_name)
                        == device.settings.default_prefix,
                        col(RecalibrationRow.status) == RecalibrationStatus.STARTED,
                    )
                ):
                    row.status = RecalibrationStatus.FAILED
                    row.ended_at = get_utc_now()
                    row.error = "the worker running it stopped before it ended"
                    session.add(row)
                session.commit()
    except FileLockTimeout:
        logging.warning("a recalibration is running, so none was abandoned")


def schedule_recalibration(
    device: DeviceResources, due_at: Optional[datetime], interval: float
) -> None:
    """Schedules the device's recalibration, repeating every interval, in place of any other

    Args:
        device: what the device runs on
        due_at: when the first recalibration is due; None for now
        interval: the seconds between recalibrations; 0 for no repeat
    """
    device_name = device.settings.default_prefix
    # immediate, so that two schedulings at once leave one, not two that each repeat
    with open_immediate_session(device.bookings_db) as session:
        _stop_recalibration(session, device_name)
        session.add(
            RecalibrationRow(
                device_name=device_name,
                status=RecalibrationStatus.SCHEDULED,
                due_at=to_utc(due_at) if due_at else get_utc_now(),
                interval=interval,
            )
        )
        session.commit()
    wake_workers(device, "heavy")


def stop_recalibration(device: DeviceResources) -> None:
    """Cancels the device's scheduled recalibrations; one under way schedules no next

    Args:
        device: what the device runs on
    """
    with open_immediate_session(device.bookings_db) as session:
        _stop_recalibration(session, device.settings.default_prefix)
        session.commit()


def get_recalibration_info(device: DeviceResources) -> RecalibrationInfo:
    """Gets the device's recalibration under way, the last ended and the next due

    Args:
        device: what the device runs on

    Returns:
        the info of each of those recalibrations that there is
    """
    device_name = device.settings.default_prefix
    with Session(device.bookings_db) as session:
        query = select(RecalibrationRow).where(
            col(RecalibrationRow.device_name) == device_name
        )
        current = session.exec(
            query.where(col(RecalibrationRow.status) == RecalibrationStatus.STARTED)
        ).first()
        previous = session.exec(
            query.where(
                col(RecalibrationRow.status).in_(
                    (RecalibrationStatus.FINISHED, RecalibrationStatus.FAILED)
                )
            ).order_by(col(RecalibrationRow.ended_at).desc())
        ).first()
        upcoming = session.exec(
            query.where(
                col(RecalibrationRow.status) == RecalibrationStatus.SCHEDULED
            ).order_by(col(RecalibrationRow.due_at))
        ).first()

    info = {}
    if previous:
        info.update(
            previous_job_id=previous.id,
            previous_job_status=previous.status,
            previous_job_started_at=_to_aware(previous.started_at),
            previous_job_ended_at=_to_aware(previous.ended_at),
            previous_job_error=previous.error,
            interval=previous.interval,
        )
    if current:
        info.update(
            current_job_id=current.id,
            current_job_status=current.status,
            current_job_started_at=_to_aware(current.started_at),
            interval=current.interval,
        )
    if upcoming:
        info.update(
            next_job_id=upcoming.id,
            next_job_status=upcoming.status,
            next_job_enqueued_at=_to_aware(upcoming.due_at),
            interval=upcoming.interval,
        )
    return RecalibrationInfo(**info)


def get_next_change_at(device: DeviceResources) -> Optional[datetime]:
    """Gets when the bookings next change which waiting job may execute, if one waits

    Args:
        device: what the device runs on

    Returns:
        the next such time, or None if no job waits or no change is coming
    """
    with Session(device.bookings_db) as session:
        has_waiting_job = (
            session.exec(_get_waiting_query(device, Stage.EXEC_Q)).first() is not None
        )
    if not has_waiting_job:
        return None

    now = get_utc_now()
    times = []
    booking = get_active_booking(device.bookings_db, device.settings.default_prefix)
    if booking is not None:
        times.append(booking.end_utc)
        times.append(
            _get_booker_active_at(device, booking) + _get_max_idle_time(device)
        )
    next_booking = get_next_booking(device.bookings_db, device.settings.default_prefix)
    if next_booking is not None:
        times.append(next_booking.start_utc)
    later_times = [value for value in times if value > now]
    return min(later_times, default=None)


def _claim_job(
    device: DeviceResources, stage: Stage, select_row: _RowPicker
) -> Optional[JobRow]:
    """Claims the job select_row picks among those waiting at the stage, moving it on to the
    stage's worker, in one transaction no other worker's claim can interleave"""
    with open_immediate_session(device.bookings_db) as session:
        row = select_row(session, device, stage)
        if row is None:
            return None
        row.stage = Stage(stage + 1).name
        row.claimed_at = get_utc_now()
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row


def _pick_oldest(
    session: Session, device: DeviceResources, stage: Stage
) -> Optional[JobRow]:
    return session.exec(
        _get_waiting_query(device, stage).with_for_update(skip_locked=True)
    ).first()


def _pick_next_execution(
    session: Session, device: DeviceResources, stage: Stage
) -> Optional[JobRow]:
    """Selects the booker's oldest job that fits what is left of their booking, or, once they
    are idle, or outside bookings, the oldest of anyone's that ends before the next booking
    """
    now = get_utc_now()
    waiting = _get_waiting_query(device, stage).with_for_update(skip_locked=True)
    next_booking = get_next_booking(device.bookings_db, device.settings.default_prefix)
    seconds_to_next = (
        (next_booking.start_utc - now).total_seconds() if next_booking else None
    )

    booking = get_active_booking(device.bookings_db, device.settings.default_prefix)
    if booking is not None:
        seconds_left = (booking.end_utc - now).total_seconds()
        booker_job = session.exec(
            waiting.where(
                col(JobRow.user_id) == booking.user_id,
                col(JobRow.is_booking_excluded).is_(False),
                col(JobRow.estimated_duration) <= seconds_left,
            )
        ).first()
        if booker_job is not None:
            return booker_job
        if now - _get_booker_active_at(device, booking) < _get_max_idle_time(device):
            return None

    if seconds_to_next is not None:
        waiting = waiting.where(col(JobRow.estimated_duration) <= seconds_to_next)
    return session.exec(waiting).first()


def _get_waiting_query(device: DeviceResources, stage: Stage) -> SelectOfScalar[JobRow]:
    return (
        select(JobRow)
        .where(
            col(JobRow.device_name) == device.settings.default_prefix,
            col(JobRow.stage) == stage.name,
            col(JobRow.status).not_in(_TERMINAL_STATUSES),
        )
        .order_by(col(JobRow.created_at))
    )


def _get_booker_active_at(device: DeviceResources, booking: Booking) -> datetime:
    """Gets when the booker last had a job executing, or else when their booking started"""
    with Session(device.bookings_db) as session:
        rows = session.exec(
            select(JobRow).where(
                col(JobRow.device_name) == device.settings.default_prefix,
                col(JobRow.user_id) == booking.user_id,
                or_(
                    col(JobRow.stage) == Stage.EXEC_W.name,
                    col(JobRow.executed_at) >= booking.start_utc,
                ),
            )
        ).all()
    if any(
        row.stage == Stage.EXEC_W.name and row.status not in _TERMINAL_STATUSES
        for row in rows
    ):
        return get_utc_now()
    # an execution that failed or was cancelled stays at its stage, ended when last written
    active_times = [_to_aware(row.executed_at or row.updated_at) for row in rows]
    return max([booking.start_utc, *active_times])


def _get_max_idle_time(device: DeviceResources) -> timedelta:
    return timedelta(seconds=device.settings.max_idle_time)


def _is_booking_excluded(device: DeviceResources, job_id: str) -> bool:
    with Session(device.bookings_db) as session:
        row = session.get(JobRow, (device.settings.default_prefix, job_id))
        return row is not None and row.is_booking_excluded


def _stop_recalibration(session: Session, device_name: str) -> None:
    """Deletes the device's scheduled recalibrations, and keeps the one under way from
    scheduling a next, in the session, which the caller commits"""
    session.exec(
        delete(RecalibrationRow).where(
            col(RecalibrationRow.device_name) == device_name,
            col(RecalibrationRow.status) == RecalibrationStatus.SCHEDULED,
        )
    )
    for row in session.exec(
        select(RecalibrationRow).where(
            col(RecalibrationRow.device_name) == device_name,
            col(RecalibrationRow.status) == RecalibrationStatus.STARTED,
        )
    ):
        row.interval = None
        session.add(row)


def _record_recalibration_end(
    db_engine: Engine,
    recalibration_id: str,
    status: RecalibrationStatus,
    error: Optional[str],
) -> None:
    with Session(db_engine) as session:
        row = session.get(RecalibrationRow, recalibration_id)
        if row is None:
            return
        row.status, row.ended_at, row.error = status, get_utc_now(), error
        session.add(row)
        session.commit()


def _fail_job(device: DeviceResources, job_id: str, reason: str) -> None:
    job = mark_job_failed(
        device.jobs_store,
        job_id=job_id,
        reason=reason,
        device_settings=device.settings,
    )
    if job is not None:
        update_job_in_mss(device.bookings_db, device.mss_client, payload=job)


@contextmanager
def _ignore_deletion(job_id: str) -> Iterator[None]:
    """Leaves the block quietly once it finds its job deleted, as a user may delete a job at
    any stage, and a worker that raised would stop bcc start"""
    try:
        yield
    except ItemNotFoundError:
        logging.info(f"job {job_id} was deleted while a worker had it")


def _run_logged(
    task: Callable[..., Any],
    device: DeviceResources,
    *args: Any,
    timeout: float,
    deadline: Optional[WorkerDeadline],
    **kwargs: Any,
) -> Optional[Any]:
    """Runs the task, which fails its job itself, logging what it raised

    Returns:
        what the task returned, or None if it raised
    """
    try:
        with _raise_after(timeout, device=device, deadline=deadline):
            return task(device, *args, **kwargs)
    except TimeoutError:
        job: Job = args[0]
        _fail_job(device, job.job_id, reason="timed out")
    except Exception as exp:
        logging.error(f"{task.__name__} failed: {exp!r}")
    return None


@contextmanager
def _raise_after(
    seconds: float,
    device: DeviceResources,
    deadline: Optional[WorkerDeadline] = None,
    error: Type[BaseException] = TimeoutError,
) -> Iterator[None]:
    """Raises the error, TimeoutError by default, in the block once it has run the
    seconds, from the main thread only, which alone receives signals; 0 seconds are no
    limit. It sets the worker's deadline past them by MSS's response timeout, for telling
    MSS of the step, and a margin, in case the block is stuck where the signal's handler
    cannot run."""
    if deadline is not None:
        deadline.set_in(
            seconds + device.settings.mss_response_timeout + _DEADLINE_MARGIN_SECONDS
            if seconds > 0
            else math.inf
        )
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def raise_timeout(*_: Any) -> NoReturn:
        raise error(f"took longer than {seconds} seconds")

    previous_handler = signal.signal(signal.SIGALRM, raise_timeout)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def _to_aware(value: Optional[datetime]) -> Optional[datetime]:
    """Gets the UTC datetime that SQLite gave back without its timezone"""
    return to_utc(value) if value is not None else None
