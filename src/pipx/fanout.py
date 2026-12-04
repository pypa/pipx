from __future__ import annotations

from pipx.constants import WINDOWS

__lazy_modules__ = ["concurrent.futures", "functools", "signal"]

import enum
import logging
import os
import signal
import sys
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field
from functools import partial
from threading import Condition, Event, RLock, current_thread, main_thread
from typing import TYPE_CHECKING, Final, TextIO, TypeVar, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from subprocess import Popen
    from types import FrameType

    from filelock import BaseFileLock

    _Child = Popen[str] | Popen[bytes]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_ResultT = TypeVar("_ResultT")
_SLOT: Final[ContextVar[_Slot | None]] = ContextVar("fanout_slot", default=None)
_LOOSE_CHILDREN: Final[set[_Child]] = set()
# reentrant, as a signal handler stopping the loose children can run while its thread holds the lock
_LOOSE_CHILDREN_LOCK: Final[RLock] = RLock()
# one mark per interrupt no KeyboardInterrupt delivered yet, which a fan-out waiting on its tasks raises from: the
# interpreter drops the KeyboardInterrupt of a handler it runs inside a weakref callback or a finalizer, and a deferred
# handler raises none; a list, as appending and popping take no lock that a handler landing mid-update would wait for
_PENDING_INTERRUPTS: Final[list[int]] = []
# a parallel fan-out waits on the main thread inside concurrent.futures and threading, which take and release their
# locks in Python frames: a KeyboardInterrupt raised between the two leaves the lock held, and the tasks finishing their
# futures then wait for it forever, so while this holds an entry the handler only leaves its mark and the fan-out raises
# from its own loop; a list for the same reason as the marks
_INTERRUPT_DEFERRED: Final[list[bool]] = []


@contextmanager
def stopping_children_on_signals() -> Generator[list[int], None, None]:
    """Stop the child processes and raise ``KeyboardInterrupt`` when an interrupt arrives during the enclosed block.

    :yields: the signals that arrived, in order.
    """
    # a list rather than an event, whose lock a handler landing in the middle of setting it would wait for forever
    signalled: Final[list[int]] = []
    if current_thread() is not main_thread():
        yield signalled
        return
    _PENDING_INTERRUPTS.clear()

    def interrupt(number: int, _frame: FrameType | None) -> None:
        signalled.append(number)
        # children run in a process group of their own, so a Ctrl-C in the terminal reaches pipx alone
        with _LOOSE_CHILDREN_LOCK:
            for process in _LOOSE_CHILDREN:
                stop_process_group(process)
        if _INTERRUPT_DEFERRED:
            _PENDING_INTERRUPTS.append(number)
            return
        if not _PENDING_INTERRUPTS:
            _PENDING_INTERRUPTS.append(number)
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, interrupt) for number in _interrupt_signals()}
    try:
        yield signalled
    finally:
        # a signalled pipx is about to exit, and a further signal landing meanwhile would end it with a traceback
        # instead of its exit code
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_IGN if signalled else handler)
        # the marks belong to this block's interrupts, so a later fan-out in the same process must not raise them
        _PENDING_INTERRUPTS.clear()


def stop_process_group(process: _Child, *, force: bool = False) -> None:
    """Stop the process group of a child, or the child itself on Windows.

    :param process: the child to stop.
    :param force: stop the group without waiting for its signal handlers on POSIX.
    """
    if WINDOWS:
        process.terminate()
        return
    # the group outlives its leader while a grandchild such as a build backend still runs; an empty group raises
    # ProcessLookupError, and macOS raises PermissionError for one holding only zombies
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)


def _interrupt_signals() -> set[signal.Signals]:
    return {
        signal.SIGINT,
        signal.SIGTERM,
        getattr(signal, "SIGHUP", signal.SIGTERM),
        getattr(signal, "SIGQUIT", signal.SIGTERM),
    }


@contextmanager
def uninterrupted() -> Generator[None]:
    """Defer interrupts until the enclosed block finishes.

    :yields: nothing, while the enclosed block runs.
    """
    if current_thread() is not main_thread():
        yield
        return
    received: Final[list[int]] = []

    def record(number: int, _frame: FrameType | None) -> None:
        received.append(number)

    previous = {number: signal.signal(number, record) for number in _interrupt_signals()}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if received:
            signal.raise_signal(received[0])


def fan_out(
    tasks: Sequence[Callable[[], _ResultT]],
    *,
    sequential: bool,
    interrupted: Callable[[int], _ResultT] | None = None,
) -> list[_ResultT]:
    """Run tasks concurrently, or one after the other when sequential, and return their results in task order.

    :param tasks: the tasks to run.
    :param sequential: run the tasks one after the other.
    :param interrupted: the result of a task that an interrupt skipped, or None to re-raise the interrupt.
    :returns: the results of the tasks.
    :raises KeyboardInterrupt: when an interrupt arrives and ``interrupted`` is None, or once the tasks are done.
    """
    # the output reads as if the tasks ran one after another: the earliest unfinished task writes to the terminal, the
    # others buffer until their turn
    if sequential or not tasks:
        return [task() for task in tasks]
    turn: Final[Condition] = Condition()
    # the turn's lock also guards the children, which no task holds while waiting for a child to exit
    children: Final[_Children] = _Children(lock=turn, submitted=Event(), finishes=interrupted is not None)
    slots: Final[list[_Slot]] = []
    for _ in tasks:
        slots.append(_Slot(turn=turn, children=children, live=not slots, after=slots[-1] if slots else None))
    # capped like the outdated check, so a large pipx home does not start dozens of pip or uv runs against the index
    executor: Final[ThreadPoolExecutor] = ThreadPoolExecutor(max_workers=min(len(tasks), os.cpu_count() or 1, 8))
    with _interrupts_deferred(), _routed_output(children):
        futures: Final[list[Future[_ResultT]]] = []
        try:
            futures.extend(
                executor.submit(_in_slot(slot, partial(_once_submitted, slot, task)))
                for slot, task in zip(slots, tasks, strict=True)
            )
            # an interrupt landing while the tasks were submitted must stop them before any starts its work
            _raise_pending_interrupt()
            children.submitted.set()
            _wait_in_order(futures, slots)
        except KeyboardInterrupt:
            _interrupt(futures, children)
            if interrupted is None:
                raise
            if not children.interrupted:
                # the tasks left to finish keep printing in task order, unless interrupted again
                try:
                    _wait_in_order(futures, slots)
                except KeyboardInterrupt:
                    _interrupt(futures, children)
        finally:
            children.submitted.set()
            _settle(futures, slots, children)
            executor.shutdown(cancel_futures=True)
    # an interrupt landing after the last wait, while the executor shut down, left only its mark; one the cleanup wait
    # handled stopped the tasks, which only an interrupted result may stand for
    _raise_pending_interrupt()
    if interrupted is None and children.stopping:
        raise KeyboardInterrupt
    if interrupted is None or not children.stopping:
        return [future.result() for future in futures]
    return [
        interrupted(index)
        if future.cancelled() or isinstance(future.exception(), KeyboardInterrupt)
        else future.result()
        for index, future in enumerate(futures)
    ]


@dataclass(slots=True, kw_only=True)
class _Children:
    lock: Condition
    submitted: Event
    finishes: bool
    running: dict[_Child, _Slot] = field(default_factory=dict)
    finishing: set[_Slot] = field(default_factory=set)
    stopping: bool = False
    interrupted: bool = False
    # the writer that left each stream's last line open
    open_lines: dict[TextIO, _Slot | _Stopped | None] = field(default_factory=dict)

    def stop(self) -> int:
        # the first interrupt stops the children of the tasks not finishing their work, the second stops every child
        with self.lock:
            if self.stopping or not self.finishing:
                self.interrupted = True
                # a line a stopped child left open stays unfinished, so whatever comes next starts a line of its own
                self.open_lines = dict.fromkeys(self.open_lines, _Stopped.STOPPED)
            self.stopping = True
            for process, slot in self.running.items():
                if self.stops(slot):
                    stop_process_group(process)
            return 0 if self.interrupted else len(self.finishing)

    def stops(self, slot: _Slot) -> bool:
        return self.interrupted or (self.stopping and slot not in self.finishing)

    def write(self, target: TextIO, text: str, writer: _Slot | None) -> int:
        with self.lock:
            # once interrupted, tasks write out of turn and must not run on into a line another one left unfinished
            if self.interrupted and self.open_lines.get(target, writer) is not writer and text[:1] not in {"\n", "\r"}:
                target.write("\n")
            if text.endswith("\n"):
                self.open_lines.pop(target, None)
            elif text:
                self.open_lines[target] = writer
            return target.write(text)


class _Stopped(enum.Enum):
    STOPPED = enum.auto()


@dataclass(eq=False, slots=True, kw_only=True)
class _Slot:
    turn: Condition
    children: _Children
    live: bool
    after: _Slot | None
    locked: bool = False
    chunks: list[tuple[TextIO, str]] = field(default_factory=list)

    def pass_lock(self) -> None:
        with self.turn:
            self.locked = True
            self.turn.notify_all()

    def go_live(self) -> None:
        with self.turn:
            # a reader that went away must keep neither the task from its turn nor the fan-out from waiting for its
            # tasks; what the task writes next fails in the task, which rolls back as it does running alone
            with suppress(OSError, ValueError):
                for stream, text in self.chunks:
                    self.children.write(stream, text, self)
                    stream.flush()
            self.chunks.clear()
            self.live = True
            self.turn.notify_all()


@contextmanager
def _interrupts_deferred() -> Generator[None]:
    if current_thread() is not main_thread():
        yield
        return
    _INTERRUPT_DEFERRED.append(True)
    try:
        yield
    finally:
        _INTERRUPT_DEFERRED.clear()


@contextmanager
def _routed_output(children: _Children) -> Generator[None, None, None]:
    stdout, stderr = sys.stdout, sys.stderr
    # the stream handler bound sys.stderr when logging was set up, so it does not see the replacement below
    handlers: Final[list[tuple[logging.StreamHandler[TextIO], TextIO]]] = [
        (handler, handler.stream)
        for handler in logging.getLogger("pipx").handlers
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
    ]
    # Python sets a stream closed at startup to None, which print skips, so a held task must not buffer output for it
    sys.stdout, sys.stderr = (None if stream is None else _routed(stream, children) for stream in (stdout, stderr))
    for handler, stream in handlers:
        handler.setStream(_routed(stream, children))
    try:
        yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
        for handler, stream in handlers:
            handler.setStream(stream)


def _routed(target: TextIO, children: _Children) -> TextIO:
    # a duck-typed stand-in rather than an io.TextIOBase subclass, whose finalizer would flush a target closed by then
    return cast("TextIO", _RoutedStream(target, children))


class _RoutedStream:
    def __init__(self, target: TextIO, children: _Children) -> None:
        self._target: Final[TextIO] = target
        self._children: Final[_Children] = children

    def __getattr__(
        self, name: str
    ) -> object:  # simplint: ignore[imprecise-annotation]  # TextIO attributes have unrelated types
        return getattr(self._target, name)

    def write(self, text: str) -> int:
        slot: Final[_Slot | None] = _SLOT.get()
        with self._children.lock:
            if slot is None or slot.live:
                return self._children.write(self._target, text, slot)
            slot.chunks.append((self._target, text))
        return len(text)

    def flush(self) -> None:
        if (slot := _SLOT.get()) is None or slot.live:
            self._target.flush()


def _in_slot(slot: _Slot, task: Callable[[], _ResultT]) -> Callable[[], _ResultT]:
    # executor threads do not inherit the submitter's context, which carries pipx's switches as well as the slot
    context: Final[Context] = copy_context()
    context.run(_SLOT.set, slot)
    return partial(context.run, task)


def _once_submitted(slot: _Slot, task: Callable[[], _ResultT]) -> _ResultT:
    # an interrupt landing while submit starts a worker thread leaves that thread out of the threads shutdown waits on,
    # so no task may start its work before every task is submitted, and none once the fan-out is interrupted
    try:
        slot.children.submitted.wait()
        if slot.children.stopping:
            raise KeyboardInterrupt
        return task()
    finally:
        # a task that ends without taking a lock must not hold back the later tasks waiting to take theirs
        slot.pass_lock()


def _raise_pending_interrupt() -> None:
    # the marks belong to the main thread, whose handler leaves them, and only it pops, so the check cannot race another
    # pop; a mark appended after the check waits for the next one
    if current_thread() is main_thread() and _PENDING_INTERRUPTS:
        _PENDING_INTERRUPTS.pop(0)
        raise KeyboardInterrupt


def _wait_in_order(futures: list[Future[_ResultT]], slots: list[_Slot]) -> None:
    for future, next_slot in zip(futures, slots[1:], strict=False):
        _wait_interruptibly((future,))
        # the first failure in task order propagates, so the tasks not started yet must not start
        if not future.cancelled() and future.exception() is not None:
            for later in futures:
                later.cancel()
        next_slot.go_live()
    # the loop stops short of the last task, which shutdown would cancel if no thread has picked it up yet
    _wait_interruptibly(futures)


def _wait_interruptibly(futures: Sequence[Future[_ResultT]]) -> None:
    # a blocked wait does not wake for a signal another thread handled or one that landed just before it blocked, so
    # wait in slices for the interpreter to run the handler, and raise the KeyboardInterrupt it deferred from here
    while True:
        done: bool = not wait(futures, timeout=0.1).not_done
        # an interrupt landing in the slice the last task finished in still counts, before the tasks count as done
        _raise_pending_interrupt()
        if done:
            return


def _interrupt(futures: list[Future[_ResultT]], children: _Children) -> None:
    # the children run in process groups of their own, out of reach of the terminal's Ctrl-C, so pipx stops them itself
    for future in futures:
        future.cancel()
    if finishing := children.stop():
        _LOGGER.warning(
            "Finishing the %d environment(s) already being changed; press Ctrl-C again to stop them too.", finishing
        )


def _settle(futures: list[Future[_ResultT]], slots: list[_Slot], children: _Children) -> None:
    # a further Ctrl-C must not cut short the wait for tasks rolling back: Python 3.12 marks a thread whose join was
    # interrupted as stopped, so the interpreter exits without waiting and kills the task mid rollback
    while True:
        try:
            # an interrupt can leave tasks waiting for their turn, so hand every slot over before waiting on them
            for slot in slots:
                slot.go_live()
            _wait_interruptibly(futures)
        except KeyboardInterrupt:
            _interrupt(futures, children)
        else:
            return


def output_is_held() -> bool:
    """Return whether the output of this task is held back until its turn.

    :returns: whether the output is held.
    """
    return (slot := _SLOT.get()) is not None and not slot.live


@contextmanager
def in_turn(done: Callable[[], bool]) -> Generator[None, None, None]:
    """Wait for the turn of a fan-out task before the enclosed block changes state shared by the tasks.

    :param done: return whether the change is already made, so the task making it need not wait.
    :yields: nothing, once the turn is taken or the change is already made.
    """
    # a change to state all tasks share waits for the earlier tasks unless done() reports it made, so the task making
    # it, its arguments and its output match a sequential run
    if (slot := _SLOT.get()) is None:
        yield
        return
    with slot.turn:
        slot.turn.wait_for(lambda: slot.live or done())
    try:
        yield
    finally:
        with slot.turn:
            slot.turn.notify_all()


@contextmanager
def locked_in_order(lock: BaseFileLock) -> Generator[BaseFileLock, None, None]:
    """Acquire a file lock in the order of the fan-out tasks.

    :param lock: the lock to acquire.
    :yields: the acquired lock.
    """
    # a task waiting for its turn holds its lock, so two pipx runs taking the same locks in different task orders could
    # each wait for the other forever; taking them in task order leaves no task waiting its turn on a lock another run
    # holds while it waits for this run
    if (slot := _SLOT.get()) is not None:
        with slot.turn:
            slot.turn.wait_for(lambda: slot.live or slot.after is None or slot.after.locked)
    with lock:
        if slot is not None:
            slot.pass_lock()
        yield lock


@contextmanager
def finished_on_interrupt() -> Generator[None, None, None]:
    """Let the children of a fan-out task finish when an interrupt arrives, instead of stopping them.

    :yields: nothing, while the enclosed block runs.
    :raises KeyboardInterrupt: when an interrupt arrives after the children were asked to stop.
    """
    if (slot := _SLOT.get()) is None or not slot.children.finishes:
        yield
        return
    children: Final[_Children] = slot.children
    with children.lock:
        if children.stopping:
            raise KeyboardInterrupt
        children.finishing.add(slot)
    try:
        yield
    finally:
        with children.lock:
            children.finishing.discard(slot)


@contextmanager
def stopped_on_interrupt(process: _Child) -> Generator[None, None, None]:
    """Stop a child process when an interrupt arrives during the enclosed block.

    :param process: the child to stop.
    :yields: nothing, while the enclosed block runs.
    :raises KeyboardInterrupt: when an interrupt arrives during the enclosed block.
    """
    # stopping ends the child's process group as a whole, so the child must run in one of its own
    if (slot := _SLOT.get()) is None:
        with _LOOSE_CHILDREN_LOCK:
            _LOOSE_CHILDREN.add(process)
        try:
            yield
        finally:
            with _LOOSE_CHILDREN_LOCK:
                _LOOSE_CHILDREN.discard(process)
        return
    children: Final[_Children] = slot.children
    with children.lock:
        children.running[process] = slot
        if children.stops(slot):
            stop_process_group(process)
    try:
        yield
    finally:
        with children.lock:
            del children.running[process]
    if children.stops(slot):
        raise KeyboardInterrupt


__all__ = [
    "fan_out",
    "finished_on_interrupt",
    "in_turn",
    "locked_in_order",
    "output_is_held",
    "stop_process_group",
    "stopped_on_interrupt",
    "stopping_children_on_signals",
    "uninterrupted",
]
