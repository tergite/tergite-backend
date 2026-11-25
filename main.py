# This code is part of Tergite
#
# (C) Copyright Chalmers Next Labs 2026
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.

import argparse
import math
import multiprocessing
import os
import signal
import sys
import threading
import time
import urllib.request
from multiprocessing.connection import wait
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

import uvicorn

if TYPE_CHECKING:
    from services.scheduler import WorkerDeadline

COMMANDS = ("start", "serve", "worker")
# how often bcc start checks that no worker is past its deadline, and that the API answers
DEADLINE_CHECK_SECONDS = 5.0
# how long the API has to answer each /health, and how many in a row it may miss
HEALTH_CHECK_TIMEOUT_SECONDS = 5.0
HEALTH_CHECK_MAX_MISSES = 3
# the first delay before restarting a worker that stopped, doubled for each stop in a row up
# to the most; a worker that ran for the most has not stopped in a row
WORKER_RESTART_MIN_SECONDS = 10.0
WORKER_RESTART_MAX_SECONDS = 300.0


def main() -> None:
    """Runs the bcc command the command line names, start if it names none"""
    parser = _get_argument_parser()
    args = parser.parse_args(_with_default_command(sys.argv[1:]))
    if args.command == "start" and args.light_workers < 1:
        parser.error("--light-workers must be at least 1")
    _load_devices(args.env_files)
    _run_command(args)


def _start(
    host: str,
    port: int,
    forwarded_allow_ips: str | None,
    light_workers: int,
    env_files: list[str],
    workers: int | None,
) -> None:
    """Runs the API and the workers as child processes, restarting a worker alone when it
    stops, and stopping them all when the API stops, so that the service manager restarts
    the backend whole. The children start the platform's way: macOS cannot fork a process
    that has loaded its frameworks."""
    import settings

    # a light worker loads every device, so the longest any of them allows
    start_seconds = max(
        settings.get_device_settings(device).max_worker_start_time
        for device in settings.get_device_names()
    )
    supervised_workers = _get_workers(
        env_files,
        devices=settings.get_device_names(),
        light_workers=light_workers,
        start_seconds=start_seconds,
    )
    api_process = multiprocessing.Process(
        target=_serve,
        args=(host, port, forwarded_allow_ips, env_files, False, workers),
        name="api",
    )
    for worker in supervised_workers:
        worker.start()
    api_process.start()

    # after the children start, which keep the handlers uvicorn and the workers install
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    api_health = ApiHealth(
        api_process, url=f"http://{_get_loopback_host(host)}:{port}/health"
    )
    stopped = _supervise(supervised_workers, api_health=api_health)
    sys.exit(
        f"bcc: the {stopped.name} process stopped with exit code {stopped.exitcode}"
    )


def _get_workers(
    env_files: list[str], devices: list[str], light_workers: int, start_seconds: float
) -> list["SupervisedWorker"]:
    """Gets the workers, not yet started, a heavy worker for each device and the light workers

    Args:
        env_files: the env files of the devices
        devices: the names of the devices
        light_workers: the number of light workers
        start_seconds: the seconds each worker may take to start; 0 is no limit

    Returns:
        the heavy workers, in the devices' order, then the light workers
    """
    workers = [
        SupervisedWorker(
            f"heavy worker of {device}",
            target=_run_worker,
            args=("heavy", env_files, device),
            start_seconds=start_seconds,
        )
        for device in devices
    ]
    workers.extend(
        SupervisedWorker(
            f"light worker {number}",
            target=_run_worker,
            args=("light", env_files, None),
            start_seconds=start_seconds,
        )
        for number in range(1, light_workers + 1)
    )
    return workers


def _supervise(
    workers: list["SupervisedWorker"], api_health: Optional["ApiHealth"] = None
) -> multiprocessing.Process:
    """Watches the started workers and the API until the API stops, then stops the workers.

    A worker that stops, or passes its deadline, which it kills, as one stuck where no signal
    handler runs would not stop otherwise, is restarted alone after its back-off. The API is
    killed once it stops answering its health check. systemd's watchdog is fed on every check
    that finds the API alive, backing-off workers or not.

    Args:
        workers: the workers, started
        api_health: the started API's health check; default: none, for no API

    Returns:
        the API's process, once it stopped or was killed
    """
    from utils.systemd import notify_systemd

    try:
        while True:
            for worker in workers:
                worker.restart_if_due()
            sentinels = [
                worker.process.sentinel for worker in workers if worker.is_running()
            ]
            if api_health is not None:
                sentinels.append(api_health.process.sentinel)
            wait(sentinels, timeout=DEADLINE_CHECK_SECONDS)
            if api_health is not None and not api_health.process.is_alive():
                return api_health.process
            for worker in workers:
                worker.check()
            if api_health is not None and api_health.is_unresponsive():
                print(
                    f"bcc: the {api_health.process.name} process missed"
                    f" {HEALTH_CHECK_MAX_MISSES} health checks in a row, so stuck;"
                    " killing it",
                    flush=True,
                )
                api_health.process.kill()
                api_health.process.join()
                return api_health.process
            # for a unit with WatchdogSec, which restarts a bcc start that hangs itself
            notify_systemd("WATCHDOG=1")
    finally:
        processes = [worker.process for worker in workers if worker.is_running()]
        if api_health is not None:
            processes.append(api_health.process)
        for process in processes:
            process.terminate()
        for process in processes:
            process.join()


def _run_command(args: argparse.Namespace) -> None:
    """Runs the command the arguments name, with the devices loaded"""
    import settings

    if args.command == "start":
        _start(
            args.host,
            args.port or settings.get_device_settings().port,
            args.forwarded_allow_ips,
            args.light_workers,
            args.env_files,
            args.workers,
        )
    elif args.command == "serve":
        _serve(
            args.host,
            args.port or settings.get_device_settings().port,
            args.forwarded_allow_ips,
            args.env_files,
            args.should_reload,
            args.workers,
        )
    else:
        _run_worker(args.kind, args.env_files, args.device)


def _get_argument_parser() -> argparse.ArgumentParser:
    """Gets the parser of the bcc command's arguments"""
    # named bcc, also where the packages run it as python -m main
    parser = argparse.ArgumentParser(
        prog="bcc",
        description="Manage the Backend Control Computer (BCC); start is the default command.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser(
        "start",
        help="Serve the API, and run a heavy worker for each device and the light workers",
    )
    serve_parser = commands.add_parser("serve", help="Serve the API")
    worker_parser = commands.add_parser("worker", help="Run one worker")

    for command_parser in (start_parser, serve_parser, worker_parser):
        command_parser.add_argument(
            "--env-file",
            action="append",
            default=[],
            dest="env_files",
            help="The env file of a device to serve, given once for each device; "
            "default: the files BCC_ENV_FILE names, separated as in PATH, or .env.",
        )
    for command_parser in (start_parser, serve_parser):
        command_parser.add_argument(
            "--host", default="0.0.0.0", help="Bind socket to this host."
        )
        command_parser.add_argument(
            "--port",
            type=int,
            help="Bind socket to this port; default: the first device's PORT.",
        )
        command_parser.add_argument(
            "--forwarded-allow-ips",
            help="Allow forwarding of IPS only if done by the given IP.",
        )
        command_parser.add_argument(
            "--workers",
            type=int,
            help="Number of API worker processes; default: $WEB_CONCURRENCY, or 1.",
        )
    start_parser.add_argument(
        "--light-workers",
        type=int,
        default=1,
        help="The number of workers for every device's postprocessing.",
    )
    serve_parser.add_argument(
        "--reload",
        dest="should_reload",
        default=False,
        action="store_true",
        help="Enable reload (not recommended for production binaries).",
    )
    worker_parser.add_argument(
        "--kind",
        required=True,
        choices=("heavy", "light"),
        help="heavy runs a device's preprocessing, executions and recalibrations; "
        "light runs every device's postprocessing.",
    )
    worker_parser.add_argument(
        "--device", help="The device a heavy worker runs; default: the first."
    )
    return parser


def _serve(
    host: str,
    port: int,
    forwarded_allow_ips: str | None,
    env_files: list[str],
    should_reload: bool,
    workers: int | None,
) -> None:
    _load_devices(env_files)
    # by import string, as uvicorn reloads and runs workers only so
    uvicorn.run(
        "api:app",
        host=host,
        reload=should_reload,
        port=port,
        workers=workers,
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips,
    )


def _run_worker(
    kind: str,
    env_files: list[str],
    device: str | None = None,
    deadline: "WorkerDeadline | None" = None,
) -> None:
    _load_devices(env_files)
    import settings
    from utils.systemd import get_watchdog_seconds

    watchdog_seconds = get_watchdog_seconds()
    # run alone, as a unit's main process, it is watched by systemd rather than bcc start
    if deadline is None and watchdog_seconds is not None:
        deadline = _start_own_watchdog(
            watchdog_seconds,
            start_seconds=settings.get_device_settings(device).max_worker_start_time,
        )
    from api.worker import preload_worker_globals
    from services.scheduler.dispatcher import Dispatcher
    from utils.logging import set_up_logging

    is_heavy = kind == "heavy"
    devices = (
        [device or settings.get_device_names()[0]]
        if is_heavy
        else settings.get_device_names()
    )
    set_up_logging(settings.get_device_settings().log_level)
    if is_heavy:
        # qblox's dummy clusters assemble each program in ./tmp.q1asm, which the heavy
        # workers of devices started from one folder would overwrite in each other
        folder = settings.get_device_settings(devices[0]).executor_data_dir
        folder.mkdir(parents=True, exist_ok=True)
        os.chdir(folder)
    resources = {
        name: preload_worker_globals(
            settings.get_device_settings(name), should_load_executor=is_heavy
        )
        for name in devices
    }
    dispatcher = Dispatcher(
        resources,
        should_run_heavy=is_heavy,
        should_run_light=not is_heavy,
        deadline=deadline,
    )
    # as RQ's warm shutdown did, after the stage under way
    signal.signal(signal.SIGTERM, lambda *_: dispatcher.stop())
    # whatever the log level, as uvicorn announces its start
    print(f"bcc: the {kind} worker is ready", flush=True)
    dispatcher.run()


def _start_own_watchdog(
    watchdog_seconds: float, start_seconds: float
) -> "WorkerDeadline":
    """Starts a thread that tells systemd every half of its WatchdogSec that the worker is
    alive, for as long as it is on time, which its start-up's deadline bounds until its first
    pass sets one; 0 start seconds are no limit

    Returns:
        the deadline the worker is to keep
    """
    from services.scheduler import WorkerDeadline
    from utils.systemd import keep_watchdog_fed_while_on_time

    deadline = WorkerDeadline()
    deadline.set_in(start_seconds if start_seconds > 0 else math.inf)
    threading.Thread(
        target=keep_watchdog_fed_while_on_time,
        args=(lambda: deadline.get_seconds_left() > 0, watchdog_seconds / 2),
        name="watchdog",
        daemon=True,
    ).start()
    return deadline


def _load_devices(env_files: list[str]) -> None:
    """Serves the devices of the env files, if any were given, in this process and the
    API workers it starts"""
    if not env_files:
        return
    # importing settings loads BCC_ENV_FILE's devices, as each API worker does
    os.environ["BCC_ENV_FILE"] = os.pathsep.join(
        str(Path(env_file).resolve()) for env_file in env_files
    )
    import settings

    settings.load_devices([Path(env_file) for env_file in env_files])


def _with_default_command(arguments: list[str]) -> list[str]:
    """Gets the arguments with start before them when they name no command"""
    if {"-h", "--help", *COMMANDS}.intersection(arguments):
        return arguments
    return ["start", *arguments]


class RestartBackOff:
    """The delays before restarting a worker that keeps stopping: from the least, doubling
    with each stop in a row up to the most"""

    def __init__(self, min_seconds: float, max_seconds: float):
        """
        Args:
            min_seconds: the first delay
            max_seconds: the longest delay, and the run after which a stop is not in a row
        """
        self._min_seconds = min_seconds
        self._max_seconds = max_seconds
        self._next_seconds = min_seconds

    def get_delay(self, run_seconds: float) -> float:
        """Gets the delay before restarting a worker that stopped, which doubles the next

        Args:
            run_seconds: the seconds the worker ran before it stopped

        Returns:
            the seconds to wait; the least again after a run of the most or longer
        """
        if run_seconds >= self._max_seconds:
            self._next_seconds = self._min_seconds
        delay = self._next_seconds
        self._next_seconds = min(delay * 2, self._max_seconds)
        return delay


class SupervisedWorker:
    """A worker bcc start runs, restarted alone with its own back-off when it stops"""

    def __init__(
        self,
        name: str,
        target: Callable[..., Any],
        args: tuple,
        start_seconds: float,
    ):
        """
        Args:
            name: the name of its process
            target: what its process runs, given the args and then its deadline
            args: the arguments of the target
            start_seconds: the seconds it may take to start, until it sets its deadline
                itself; 0 is no limit
        """
        from services.scheduler import WorkerDeadline

        self.name = name
        self.deadline = WorkerDeadline()
        self.process: Optional[multiprocessing.Process] = None
        self._target = target
        self._args = args
        self._start_seconds = start_seconds
        self._back_off = RestartBackOff(
            WORKER_RESTART_MIN_SECONDS, WORKER_RESTART_MAX_SECONDS
        )
        self._started_at = 0.0
        self._restart_at: Optional[float] = None

    def start(self) -> None:
        """Starts a new process of the worker, with the deadline of its start-up"""
        self.deadline.set_in(
            self._start_seconds if self._start_seconds > 0 else math.inf
        )
        self.process = multiprocessing.Process(
            target=self._target, args=(*self._args, self.deadline), name=self.name
        )
        self.process.start()
        self._started_at = time.monotonic()
        self._restart_at = None

    def is_running(self) -> bool:
        """Checks whether it is started and not waiting to restart

        Returns:
            True if its process was started and not yet found stopped
        """
        return self.process is not None and self._restart_at is None

    def check(self) -> None:
        """Kills the worker if it is past its deadline, and, if it has stopped, sets when it
        is to restart"""
        if not self.is_running():
            return
        seconds_past = -self.deadline.get_seconds_left()
        if self.process.is_alive() and seconds_past > 0:
            print(
                f"bcc: the {self.name} process is {seconds_past:.0f}s past its"
                " deadline, so stuck; killing it",
                flush=True,
            )
            self.process.kill()
            self.process.join()
        if self.process.is_alive():
            return
        delay = self._back_off.get_delay(time.monotonic() - self._started_at)
        self._restart_at = time.monotonic() + delay
        print(
            f"bcc: the {self.name} process stopped with exit code"
            f" {self.process.exitcode}; restarting it in {delay:g}s",
            flush=True,
        )

    def restart_if_due(self) -> None:
        """Starts the worker again if it stopped and its back-off has passed"""
        if self._restart_at is not None and time.monotonic() >= self._restart_at:
            self.start()


class ApiHealth:
    """Whether the API still answers its /health, which bcc start asks from outside it, as a
    hung event loop leaves its process alive"""

    def __init__(
        self,
        process: multiprocessing.Process,
        url: str,
        timeout: float = HEALTH_CHECK_TIMEOUT_SECONDS,
    ):
        self.process = process
        self._url = url
        self._timeout = timeout
        self._misses = 0
        # misses count only once it has answered, as starting a device takes a while
        self._has_answered = False

    def is_unresponsive(self) -> bool:
        """Asks /health once, and checks whether the API has missed too many in a row

        Returns:
            True once the API has answered and then missed HEALTH_CHECK_MAX_MISSES in a row
        """
        try:
            with urllib.request.urlopen(self._url, timeout=self._timeout) as response:
                is_answered = response.status == 200
        except OSError:
            is_answered = False
        if is_answered:
            self._has_answered = True
            self._misses = 0
        elif self._has_answered:
            self._misses += 1
        return self._misses >= HEALTH_CHECK_MAX_MISSES


def _get_loopback_host(host: str) -> str:
    """Gets the host to ask the API on, which listens on the loopback too when on any address"""
    if host in ("", "0.0.0.0"):
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    return f"[{host}]" if ":" in host else host


if __name__ == "__main__":
    main()
