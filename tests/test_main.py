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
"""Tests for the bcc command's arguments and the processes bcc start runs"""

import http.server
import multiprocessing
import os
import signal
import socket
import sys
import time

import pytest

import main
from services.scheduler import WorkerDeadline

# The longest a stand-in API waits for a worker's starts: under the tests' 60 s timeout,
# and far past what a loaded CI runner needs to spawn a worker a few times
MOST_SECONDS_FOR_STARTS = 45


@pytest.fixture(autouse=True)
def use_spawned_processes():
    """Starts the tests' processes by spawning, as macOS does: forking a pytest worker in
    which an earlier test left threads, such as jax's, can deadlock the child on a lock one
    of them held, and the test then waits until pytest-timeout kills the worker"""
    start_method = multiprocessing.get_start_method()
    multiprocessing.set_start_method("spawn", force=True)
    yield
    multiprocessing.set_start_method(start_method, force=True)


@pytest.fixture
def started_processes():
    """The processes a test starts, killed after it if alive, as some ignore SIGTERM, which
    multiprocessing would otherwise wait on as the tests end"""
    processes = []
    yield processes
    for process in processes:
        if process.is_alive():
            process.kill()
            process.join()


def test_worker_takes_its_kind_and_each_env_file():
    args = main._get_argument_parser().parse_args(
        ["worker", "--kind", "light", "--env-file", "a.env", "--env-file", "b.env"]
    )

    assert (args.command, args.kind, args.env_files, args.device) == (
        "worker",
        "light",
        ["a.env", "b.env"],
        None,
    )


def test_start_runs_one_light_worker_unless_told():
    args = main._get_argument_parser().parse_args(["start"])

    assert (args.light_workers, args.port, args.workers) == (1, None, None)


@pytest.mark.parametrize(
    "arguments, expected",
    [
        (["--port", "8000"], ["start", "--port", "8000"]),
        (["serve", "--port", "8000"], ["serve", "--port", "8000"]),
        (["--help"], ["--help"]),
    ],
)
def test_start_is_the_command_where_none_is_named(arguments, expected):
    assert main._with_default_command(arguments) == expected


def test_each_device_gets_a_heavy_worker_and_shares_the_light_ones():
    workers = main._get_workers(
        ["a.env"], devices=["Alpha", "Beta"], light_workers=2, start_seconds=60
    )

    assert [worker.name for worker in workers] == [
        "heavy worker of Alpha",
        "heavy worker of Beta",
        "light worker 1",
        "light worker 2",
    ]
    assert all(worker.process is None for worker in workers)


def test_restart_back_off_doubles_up_to_its_most():
    back_off = main.RestartBackOff(min_seconds=1, max_seconds=5)

    delays = [back_off.get_delay(run_seconds=0) for _ in range(5)]

    assert delays == [1, 2, 4, 5, 5]


def test_restart_back_off_starts_over_after_a_long_run():
    back_off = main.RestartBackOff(min_seconds=1, max_seconds=5)
    for _ in range(3):
        back_off.get_delay(run_seconds=0)

    assert (back_off.get_delay(run_seconds=5), back_off.get_delay(run_seconds=0)) == (
        1,
        2,
    )


@pytest.mark.timeout(60)
def test_a_stopped_worker_is_restarted_alone_as_the_others_keep_running(
    monkeypatch, tmp_path, started_processes
):
    _speed_up_supervision(monkeypatch, restart_seconds=(0.2, 0.4))
    failing = main.SupervisedWorker(
        "heavy worker of Alpha",
        target=_record_start_then_fail,
        args=(str(tmp_path / "starts"),),
        start_seconds=60,
    )
    serving = main.SupervisedWorker(
        "heavy worker of Beta", target=_wait_forever, args=(), start_seconds=60
    )
    api = _start_api_stopping_at_starts(tmp_path / "starts", 3, started_processes)
    for worker in (failing, serving):
        worker.start()
    serving_process = serving.process
    started_processes.extend([failing.process, serving_process])

    stopped = main._supervise([failing, serving], api_health=api)

    assert stopped is api.process
    assert len((tmp_path / "starts").read_text().splitlines()) >= 3
    assert serving.process is serving_process
    assert serving_process.exitcode == -signal.SIGTERM


@pytest.mark.timeout(60)
def test_a_worker_past_its_deadline_is_killed_and_restarted(
    monkeypatch, tmp_path, started_processes
):
    """A worker stuck where no signal handler runs is killed, as SIGTERM would not stop it"""
    _speed_up_supervision(monkeypatch, restart_seconds=(0.2, 0.2))
    stuck = main.SupervisedWorker(
        "heavy worker of Alpha",
        target=_get_stuck_once,
        args=(str(tmp_path / "starts"),),
        start_seconds=60,
    )
    api = _start_api_stopping_at_starts(tmp_path / "starts", 2, started_processes)
    stuck.start()
    first_process = stuck.process
    started_processes.append(first_process)

    main._supervise([stuck], api_health=api)
    started_processes.append(stuck.process)

    assert first_process.exitcode == -signal.SIGKILL
    assert stuck.process is not first_process
    assert len((tmp_path / "starts").read_text().splitlines()) >= 2


@pytest.mark.timeout(60)
def test_a_worker_stuck_before_its_first_pass_is_killed_at_its_start_up_deadline(
    monkeypatch, started_processes
):
    """As connecting to the clusters may hang, before the worker sets a deadline itself"""
    _speed_up_supervision(monkeypatch, restart_seconds=(60, 60))
    starting = main.SupervisedWorker(
        "heavy worker of Alpha", target=_wait_forever, args=(), start_seconds=0.5
    )
    api = _start_api_stopping_in(2, started_processes)
    starting.start()
    started_processes.append(starting.process)

    main._supervise([starting], api_health=api)

    assert starting.process.exitcode == -signal.SIGKILL


@pytest.mark.timeout(60)
def test_an_api_that_stops_answering_its_health_check_is_killed(
    monkeypatch, started_processes
):
    """As a hung event loop leaves the process alive, which nothing else would notice"""
    monkeypatch.setattr(main, "DEADLINE_CHECK_SECONDS", 0.2)
    port = _get_free_port()
    api = multiprocessing.Process(
        target=_answer_once_then_hang, args=(port,), name="api"
    )
    started_processes.append(api)
    api.start()

    stopped = main._supervise(
        [],
        api_health=main.ApiHealth(
            api, url=f"http://127.0.0.1:{port}/health", timeout=0.2
        ),
    )

    assert stopped is api
    assert api.exitcode == -signal.SIGKILL


@pytest.mark.timeout(60)
def test_systemd_is_told_bcc_start_is_alive_while_a_worker_backs_off(
    monkeypatch, tmp_path, notify_socket, started_processes
):
    """So that one device's failing worker does not get the whole service restarted"""
    _speed_up_supervision(monkeypatch, restart_seconds=(60, 60))
    failing = main.SupervisedWorker(
        "heavy worker of Alpha",
        target=_record_start_then_fail,
        args=(str(tmp_path / "starts"),),
        start_seconds=60,
    )
    api = _start_api_stopping_in(2, started_processes)
    failing.start()
    started_processes.append(failing.process)

    main._supervise([failing], api_health=api)
    notifications = _receive_all(notify_socket)

    assert not failing.is_running()
    assert len(notifications) >= 3
    assert set(notifications) == {b"WATCHDOG=1"}


def test_a_lone_worker_under_a_watchdog_keeps_it_fed_within_its_start_up_deadline(
    notify_socket,
):
    deadline = main._start_own_watchdog(watchdog_seconds=0.2, start_seconds=0.5)

    time.sleep(1)
    fed = _receive_all(notify_socket)

    assert deadline.get_seconds_left() < 0
    assert 3 <= len(fed) <= 8


def _speed_up_supervision(monkeypatch, restart_seconds: tuple[float, float]) -> None:
    """Checks the workers every 0.1 s, restarting them after the least and most seconds"""
    monkeypatch.setattr(main, "DEADLINE_CHECK_SECONDS", 0.1)
    monkeypatch.setattr(main, "WORKER_RESTART_MIN_SECONDS", restart_seconds[0])
    monkeypatch.setattr(main, "WORKER_RESTART_MAX_SECONDS", restart_seconds[1])


def _start_api_stopping_in(seconds: float, started_processes: list) -> main.ApiHealth:
    """Starts a stand-in for the API that stops after the seconds, whose health check, at a
    port nothing answers on, never counts a miss"""
    return _start_api(_wait_then_stop, (seconds,), started_processes)


def _start_api_stopping_at_starts(
    starts: os.PathLike, count: int, started_processes: list
) -> main.ApiHealth:
    """Starts a stand-in for the API that stops once a worker has recorded the count of
    starts in the file, or after MOST_SECONDS_FOR_STARTS, so a slow runner gets the time a
    restart takes rather than a fixed window"""
    return _start_api(
        _wait_for_starts_then_stop, (str(starts), count), started_processes
    )


def _start_api(target, args: tuple, started_processes: list) -> main.ApiHealth:
    """Starts the stand-in for the API, whose health check, at a port nothing answers on,
    never counts a miss"""
    api = multiprocessing.Process(target=target, args=args, name="api")
    started_processes.append(api)
    api.start()
    return main.ApiHealth(
        api, url=f"http://127.0.0.1:{_get_free_port()}/health", timeout=0.1
    )


def _receive_all(receiver: socket.socket) -> list[bytes]:
    """Receives the datagrams waiting on the socket"""
    received = []
    while True:
        try:
            received.append(receiver.recv(64))
        except TimeoutError:
            return received


def _wait_then_stop(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for_starts_then_stop(path: str, count: int) -> None:
    give_up_at = time.monotonic() + MOST_SECONDS_FOR_STARTS
    while time.monotonic() < give_up_at:
        if os.path.exists(path):
            with open(path) as starts:
                if len(starts.read().splitlines()) >= count:
                    return
        time.sleep(0.05)


def _record_start_then_fail(path: str, deadline: WorkerDeadline) -> None:
    with open(path, "a") as starts:
        starts.write("started\n")
    sys.exit(1)


def _get_stuck_once(path: str, deadline: WorkerDeadline) -> None:
    """Gets stuck past its deadline, ignoring SIGTERM, the first time it starts, and from
    then on waits as a worker that stops on SIGTERM"""
    is_first_start = not os.path.exists(path)
    with open(path, "a") as starts:
        starts.write("started\n")
    if is_first_start:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        deadline.set_in(0.5)
    while True:
        time.sleep(1)


def _wait_forever(deadline: WorkerDeadline | None = None) -> None:
    while True:
        time.sleep(1)


def _get_free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _answer_once_then_hang(port: int) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

    class Handler(http.server.BaseHTTPRequestHandler):
        answered = False

        def do_GET(self) -> None:
            if Handler.answered:
                time.sleep(3600)
            Handler.answered = True
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status": "ok"}')

    http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
