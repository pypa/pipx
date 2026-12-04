from __future__ import annotations

import io
import logging
import os
import signal
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor, wait
from functools import partial
from typing import TYPE_CHECKING, Final

import pytest
from filelock import FileLock, Timeout

from harness import SKIP_IF_WINDOWS, wait_for_log
from pipx import fanout
from pipx.fanout import (
    fan_out,
    finished_on_interrupt,
    in_turn,
    locked_in_order,
    output_is_held,
    stopping_children_on_signals,
    uninterrupted,
)
from pipx.subprocess_runner import run_subprocess

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from concurrent.futures import Future
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType


@pytest.fixture
def second_done() -> threading.Event:
    return threading.Event()


def test_fan_out_returns_results_in_task_order(second_done: threading.Event) -> None:
    def first() -> str:
        second_done.wait(timeout=5)
        return "first"

    def second() -> str:
        second_done.set()
        return "second"

    assert fan_out([first, second], sequential=False) == ["first", "second"]


def test_fan_out_sequential_runs_tasks_in_calling_thread() -> None:
    assert fan_out([threading.get_ident, threading.get_ident], sequential=True) == [threading.get_ident()] * 2


def test_fan_out_prints_in_task_order(capsys: pytest.CaptureFixture[str], second_done: threading.Event) -> None:
    def first() -> None:
        second_done.wait(timeout=5)
        print("first")  # ruff:ignore[print]  # the output under test

    def second() -> None:
        print("second")  # ruff:ignore[print]  # the output under test
        second_done.set()

    fan_out([first, second], sequential=False)

    assert capsys.readouterr().out == "first\nsecond\n"


def test_fan_out_logs_in_task_order(capsys: pytest.CaptureFixture[str], second_done: threading.Event) -> None:
    logging.getLogger("pipx").addHandler(logging.StreamHandler(sys.stderr))
    logger: Final[logging.Logger] = logging.getLogger("pipx.test")

    def first() -> None:
        second_done.wait(timeout=5)
        logger.warning("first")

    def second() -> None:
        logger.warning("second")
        second_done.set()

    fan_out([first, second], sequential=False)

    assert capsys.readouterr().err == "first\nsecond\n"


def test_fan_out_streams_report_the_terminal_of_the_real_stream() -> None:
    expected: Final[bool] = sys.stdout.isatty()

    assert fan_out([sys.stdout.isatty, sys.stdout.isatty], sequential=False) == [expected, expected]


def test_fan_out_finishes_last_task_queued_after_the_others() -> None:
    assert fan_out([int, int], sequential=False) == [0, 0]


def test_fan_out_raises_first_failure_in_task_order(second_done: threading.Event) -> None:
    def first() -> None:
        second_done.wait(timeout=5)
        msg = "first"
        raise ValueError(msg)

    def second() -> None:
        second_done.set()
        msg = "second"
        raise ValueError(msg)

    with pytest.raises(ValueError, match=r"^first$"):
        fan_out([first, second], sequential=False)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(BrokenPipeError(), id="reader-gone"),
        pytest.param(ValueError("I/O operation on closed file."), id="closed"),
    ],
)
def test_fan_out_waits_for_tasks_when_held_output_cannot_be_written(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, second_done: threading.Event, error: Exception
) -> None:
    unwritable: Final[MockType] = mocker.create_autospec(
        io.TextIOWrapper, instance=True, **{"write.side_effect": error}
    )
    monkeypatch.setattr(sys, "stdout", unwritable)

    def second() -> str:
        print("held")  # ruff:ignore[print]  # the output under test
        second_done.set()
        return "second"

    assert fan_out([lambda: second_done.wait(timeout=5), second], sequential=False) == [True, "second"]


def test_fan_out_leaves_stream_closed_at_startup_alone(
    monkeypatch: pytest.MonkeyPatch, second_done: threading.Event
) -> None:
    monkeypatch.setattr(sys, "stdout", None)

    def second() -> str:
        print("dropped")  # ruff:ignore[print]  # the output under test
        second_done.set()
        return "second"

    assert fan_out([lambda: second_done.wait(timeout=5), second], sequential=False) == [True, "second"]


def test_output_is_held_only_for_task_waiting_its_turn(second_done: threading.Event) -> None:
    def first() -> bool:
        second_done.wait(timeout=5)
        return output_is_held()

    def second() -> bool:
        held: Final[bool] = output_is_held()
        second_done.set()
        return held

    assert fan_out([first, second], sequential=False) == [False, True]


def test_in_turn_waits_for_earlier_tasks() -> None:
    events: Final[list[str]] = []
    second_waiting: Final[threading.Event] = threading.Event()

    def first() -> None:
        second_waiting.wait(timeout=5)
        events.append("first")

    def not_done() -> bool:
        second_waiting.set()
        return False

    def second() -> None:
        with in_turn(not_done):
            events.append("second")

    fan_out([first, second], sequential=False)

    assert events == ["first", "second"]


def test_in_turn_proceeds_once_done(second_done: threading.Event) -> None:
    def second() -> None:
        with in_turn(lambda: True):
            second_done.set()

    assert fan_out([lambda: second_done.wait(timeout=5), second], sequential=False) == [True, None]


def test_in_turn_outside_fan_out_runs_immediately() -> None:
    events: Final[list[str]] = []

    with in_turn(lambda: False):
        events.append("ran")

    assert events == ["ran"]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_waits_for_rollback_through_second_interrupt() -> None:
    rolled_back: Final[list[str]] = []
    main_thread: Final[int] = threading.get_ident()

    def rolling_back() -> None:
        for _ in range(2):
            signal.pthread_kill(main_thread, signal.SIGINT)
            # The second signal must arrive while rollback is still active.
            time.sleep(0.2)  # simplint: ignore[sleep-in-test]  # signal timing
        rolled_back.append("first")

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([rolling_back, int], sequential=False)

    assert rolled_back == ["first"]


@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupt_does_not_strand_a_lock_the_wait_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    held: Final[threading.Lock] = threading.Lock()
    signalled: Final[list[bool]] = []

    def wait_signalled_under_lock(
        futures: Iterable[Future[int]], timeout: float
    ) -> tuple[set[Future[int]], set[Future[int]]]:
        # stands in for concurrent.futures.wait, which takes and releases its locks in Python frames: an interrupt
        # raised between the two leaves the lock held
        if not signalled:
            signalled.append(True)
            held.acquire()
            signal.raise_signal(signal.SIGINT)
            held.release()
        return wait(futures, timeout=timeout)

    monkeypatch.setattr(fanout, "wait", wait_signalled_under_lock)

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([int, int], sequential=False)

    assert not held.locked()


@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupt_in_the_last_slice_gives_interrupted_results(monkeypatch: pytest.MonkeyPatch) -> None:
    signalled: Final[list[bool]] = []

    def wait_signalled_once_done(
        futures: Sequence[Future[int]], timeout: float
    ) -> tuple[set[Future[int]], set[Future[int]]]:
        result = wait(futures, timeout=timeout)
        # the wait in task order first waits on the first task alone, which leaves the second one cancellable
        if len(futures) == 2 and not result.not_done and not signalled:
            signalled.append(True)
            signal.raise_signal(signal.SIGINT)
        return result

    monkeypatch.setattr(fanout, "wait", wait_signalled_once_done)

    with stopping_children_on_signals():
        results: Final[list[int]] = fan_out([int, int], sequential=False, interrupted=lambda _: -1)

    assert results == [0, 0]


@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_after_a_delivered_interrupt_runs_its_tasks() -> None:
    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        signal.raise_signal(signal.SIGINT)

    assert fan_out([int, int], sequential=False) == [0, 0]


@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupt_while_settling_still_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    finished: Final[list[bool]] = []

    def wait_signalled_while_settling(
        futures: Sequence[Future[int]], timeout: float
    ) -> tuple[set[Future[int]], set[Future[int]]]:
        result = wait(futures, timeout=timeout)
        # the wait in task order ends at the first wait seeing every task done, so the next such wait is the cleanup's
        if len(futures) == 2 and not result.not_done:
            finished.append(True)
            if len(finished) == 2:
                signal.raise_signal(signal.SIGINT)
        return result

    monkeypatch.setattr(fanout, "wait", wait_signalled_while_settling)

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([int, int], sequential=False)


@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupt_while_submitting_starts_no_task(monkeypatch: pytest.MonkeyPatch) -> None:
    started: Final[list[int]] = []

    class SignalledOnSubmit(ThreadPoolExecutor):
        def submit(self, fn: Callable[..., int], /, *args: object, **kwargs: object) -> Future[int]:
            if not started and not self._work_queue.qsize():
                signal.raise_signal(signal.SIGINT)
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(fanout, "ThreadPoolExecutor", SignalledOnSubmit)

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([partial(started.append, 1), partial(started.append, 2)], sequential=False)

    assert started == []


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_counts_two_quick_interrupts_as_two(monkeypatch: pytest.MonkeyPatch) -> None:
    finishing: Final[threading.Event] = threading.Event()
    other_done: Final[threading.Event] = threading.Event()
    signalled: Final[list[bool]] = []

    def finishing_child() -> str:
        with finished_on_interrupt():
            finishing.set()
            run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])
        return "finished"

    def other() -> str:
        other_done.set()
        return ""

    def wait_signalled_twice(
        futures: Iterable[Future[str]], timeout: float
    ) -> tuple[set[Future[str]], set[Future[str]]]:
        # the second interrupt lands before the fan-out handles the first, and must still stop the finishing child
        if finishing.is_set() and other_done.is_set() and not signalled:
            signalled.append(True)
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
        return wait(futures, timeout=timeout)

    monkeypatch.setattr(fanout, "wait", wait_signalled_twice)

    with stopping_children_on_signals():
        results: Final[list[str]] = fan_out([finishing_child, other], sequential=False, interrupted=lambda _: "stopped")

    assert results == ["stopped", ""]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupted_by_signal_another_thread_handles() -> None:
    def interrupted() -> None:
        # a signal sent to the whole process can land on any thread; the interpreter runs its handler on the main thread
        signal.pthread_kill(threading.get_ident(), signal.SIGINT)
        run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([interrupted, int], sequential=False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupted_by_signal_whose_interrupt_the_interpreter_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    dropped: Final[list[type[BaseException] | None]] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda unraisable: dropped.append(unraisable.exc_type))

    with stopping_children_on_signals():
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        target = {0}
        # the interpreter reports an exception raised in a weakref callback as unraisable instead of propagating it
        _reference = weakref.ref(target, lambda _: handler(signal.SIGINT, None))
        del target
        with pytest.raises(KeyboardInterrupt):
            fan_out(
                [partial(run_subprocess, [sys.executable, "-c", "import time; time.sleep(30)"]), int], sequential=False
            )

    assert dropped == [KeyboardInterrupt]


def test_locked_in_order_leaves_no_lock_cycle_with_another_run(tmp_path: Path) -> None:
    first_lock: Final[Path] = tmp_path / "first.lock"
    second_lock: Final[Path] = tmp_path / "second.lock"
    other_run_holds_first: Final[threading.Event] = threading.Event()
    second_task_locked: Final[threading.Event] = threading.Event()
    other_run: Final[list[str]] = []

    def take_locks_in_reverse() -> None:
        with FileLock(first_lock):
            other_run_holds_first.set()
            second_task_locked.wait(timeout=0.5)
            try:
                with FileLock(second_lock, timeout=2):
                    other_run.append("took both")
            except Timeout:
                other_run.append("deadlocked")

    def first() -> bool:
        with locked_in_order(FileLock(first_lock)) as lock:
            return lock.is_locked

    def second() -> str:
        with locked_in_order(FileLock(second_lock)):
            second_task_locked.set()
            with in_turn(lambda: False):
                return "in turn"

    thread: Final[threading.Thread] = threading.Thread(target=take_locks_in_reverse)
    thread.start()
    other_run_holds_first.wait(timeout=5)
    fan_out([first, second], sequential=False)
    thread.join()

    assert other_run == ["took both"]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_stops_children_on_sigterm() -> None:
    def terminated() -> None:
        run_subprocess([
            sys.executable,
            "-c",
            "import os, signal, time; os.kill(os.getppid(), signal.SIGTERM); time.sleep(30)",
        ])

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([terminated, int], sequential=False)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGQUIT"])
@pytest.mark.usefixtures("signal_handlers")
def test_signal_stops_the_grandchildren_of_a_child(tmp_path: Path, signal_name: str) -> None:
    pid_file: Final[Path] = tmp_path / "grandchild.pid"
    # the grandchild stands in for a build backend that pip or uv started
    script: Final[str] = (
        "import os, signal, subprocess, sys, time; "
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(grandchild.pid)); "
        f"os.kill(os.getppid(), signal.{signal_name}); time.sleep(30)"
    )

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        run_subprocess([sys.executable, "-c", script])

    assert _exits_within(int(pid_file.read_text()), seconds=5)


def _exits_within(pid: int, *, seconds: float) -> bool:
    deadline: Final[float] = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        # The external child exposes no completion event beyond its PID.
        time.sleep(0.05)  # simplint: ignore[sleep-in-test]  # process poll
    return False


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_sigquit_waits_for_an_uninterrupted_block_to_finish(tmp_path: Path) -> None:
    finished: Final[Path] = tmp_path / "finished"

    def finish_before_interrupt() -> None:
        with uninterrupted():
            signal.raise_signal(signal.SIGQUIT)
            finished.touch()

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        finish_before_interrupt()

    assert finished.is_file()


@pytest.mark.usefixtures("signal_handlers")
def test_signals_keep_their_handlers_after_an_unsignalled_block() -> None:
    previous = signal.getsignal(signal.SIGTERM)

    with stopping_children_on_signals():
        pass

    assert signal.getsignal(signal.SIGTERM) is previous


def test_signals_keep_their_handlers_off_the_main_thread() -> None:
    signalled: Final[list[bool]] = []

    def run() -> None:
        with stopping_children_on_signals() as event:
            signalled.append(bool(event))

    thread: Final[threading.Thread] = threading.Thread(target=run)
    thread.start()
    thread.join()

    assert signalled == [False]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_signals_are_ignored_once_signalled() -> None:
    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        signal.raise_signal(signal.SIGINT)

    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_finishes_started_work_after_first_interrupt(caplog: pytest.LogCaptureFixture) -> None:
    main_thread: Final[int] = threading.get_ident()

    def finishing() -> str:
        with finished_on_interrupt():
            signal.pthread_kill(main_thread, signal.SIGINT)
            wait_for_log(caplog, "Finishing the 1 environment(s)")
            run_subprocess([sys.executable, "-c", "pass"])
        return "finished"

    def not_started() -> str:
        wait_for_log(caplog, "Finishing the 1 environment(s)")
        with finished_on_interrupt():
            return "started"

    with stopping_children_on_signals():
        assert fan_out(
            [finishing, not_started], sequential=False, interrupted=lambda index: f"interrupted {index}"
        ) == ["finished", "interrupted 1"]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_stops_started_work_on_second_interrupt(caplog: pytest.LogCaptureFixture) -> None:
    main_thread: Final[int] = threading.get_ident()

    def finishing() -> str:
        with finished_on_interrupt():
            signal.pthread_kill(main_thread, signal.SIGINT)
            wait_for_log(caplog, "Finishing the 1 environment(s)")
            signal.pthread_kill(main_thread, signal.SIGINT)
            run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])
        return "finished"

    with stopping_children_on_signals():
        assert fan_out([finishing], sequential=False, interrupted=lambda index: f"interrupted {index}") == [
            "interrupted 0"
        ]


def test_fan_out_runs_off_the_main_thread() -> None:
    results: Final[list[list[int]]] = []
    thread: Final[threading.Thread] = threading.Thread(
        target=lambda: results.append(fan_out([int, int], sequential=False))
    )
    thread.start()
    thread.join()

    assert results == [[0, 0]]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("signal_handlers")
def test_fan_out_interrupted_ends_unfinished_line_before_held_output(
    capsys: pytest.CaptureFixture[str], second_done: threading.Event
) -> None:
    main_thread: Final[int] = threading.get_ident()

    def interrupted() -> None:
        second_done.wait(timeout=5)
        sys.stderr.write("building first -")
        signal.pthread_kill(main_thread, signal.SIGINT)
        run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])

    def held() -> None:
        sys.stderr.write("installing second\n")
        second_done.set()

    with pytest.raises(KeyboardInterrupt), stopping_children_on_signals():
        fan_out([interrupted, held], sequential=False)

    assert capsys.readouterr().err == "building first -\ninstalling second\n"
