#!/usr/bin/env python3
"""Did the app's default-named process throw a Java crash in a bounded window after a launch?

The observer ``build_and_test --run`` reads a launch through (v0.11.0). It has
no CLI of its own. Its caller opens it BEFORE sending ``am start``, tells it
when the launch came back, and gets one :class:`Observation`: a verified Java
crash, a clean window, or "unknown" with the reasons. "Clean" means no Java
crash of the default-named process was seen in the stated window; ANRs and
native crashes are not assessed, and neither is any other process of the app.

What it stands on, each recorded:

- the window is read through :class:`common.dump_read.DumpRead` (a cursor
  opened before the launch, then bounded dumps after it), so it can hold
  records from just before the launch;
- which records are the app's is :class:`common.logcat.AppWindowStream`'s
  answer -- system_server's own sentences about a pid of the package's uid --
  given the ONE uid of the user the launch runs as (``common.app_ops
  .target_user``). Incarnations are taken in log order; no pid's life is
  stretched back before its ``Start proc``;
- a Java crash is written to logd's crash buffer (``LOG_ID_CRASH``) by the
  crashing thread: a head record that starts ``FATAL EXCEPTION``, then, when
  the trace is longer than one logger payload, records that continue it --
  the runtime's ``Log.printlns`` cuts at line breaks
  (``launch_crash_long_trace_records``: one crash, four records). A
  main-buffer ``AndroidRuntime`` record is not one;
- a crash's records are read together through :func:`read_crash_block`,
  which prints them as crash_triage reads them (three fractional digits; the
  escaping of ``LogRecord.lines``) and checks the runtime's ``Process:
  <package>, PID: N`` against what logd stamped.

Unknown, never clean: no process of the package's uid started in the window
(identity not shown); a crash-buffer record of that uid that no life in the
window accounts for, or a crash whose records do not read as one whole crash
of their writer; a read that failed, or the device lost; more crash records
or lifecycle sentences than are kept, or lines the hold dropped -- past any
bound nothing more is decided; another boot at the close than at the open; no
read that began at the deadline and ended within ``FINAL_READ_GRACE``. A
crash already verified stays verified whatever follows. Lines of the
package's uid that are NOT crash records and that no life accounts for
(recorded, V11-A: ``Late-enabling -Xcheck:jni``, logged before system_server
announces the process) are counted, apart, and do not make the window
unknown.

Nothing here clears a buffer, kills a process or writes to the device, except
the marker line ``DumpRead.open`` writes into a buffer holding no system
record to start from.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import tzinfo

import crash_triage

from common import adb_exec, cli, dump_read, log_lifecycle, logcat
from common.device_utils import get_system_server_pid
from common.env_config import env_int

# logd's id for the crash buffer (AOSP log_id_t LOG_ID_CRASH); the id the
# recorded crash records carry.
LOG_ID_CRASH = 4

# How the runtime's head record of a crash starts (RuntimeInit); its
# continuations do not.
FATAL_HEAD = "FATAL EXCEPTION"

# How long after the deadline the last read may finish. It begins at or after
# the deadline; each of its dumps is bounded by dump_read (DUMP_FLOOR plus the
# time since the read before), and a read that takes longer than this is a
# device too slow to vouch for where the window ends. No read begins once it
# is spent.
FINAL_READ_GRACE = env_int("ANDROID_EMU_RUN_FINAL_READ_GRACE", 15, min_value=1)

# What one window keeps, each bounded: crash records of the app (in crashes,
# unreadable, or not yet attributed); system_server's lifecycle sentences
# about ANY process (each decides who a pid belongs to, here and in
# AppWindowStream; the app's are kept in order); and lines held for a pid not
# yet decided (AppWindowStream).
MAX_CRASH_RECORDS = env_int("ANDROID_EMU_RUN_MAX_CRASH_RECORDS", 64, min_value=1)
MAX_LIFECYCLE_SENTENCES = env_int("ANDROID_EMU_RUN_MAX_LIFECYCLE_SENTENCES", 4096, min_value=1)
PENDING_CAP = env_int("ANDROID_EMU_RUN_PENDING_CAP", 2000, min_value=1)

# Verdicts.
CRASHED = "crashed"
CLEAN = "clean"
UNKNOWN = "unknown"


class IdentityUnknownError(dump_read.ReadRefusedError):
    """Who the app's processes are cannot be told, so no window is opened."""


# --- one crash's records -------------------------------------------------------


def crash_lines(record: logcat.LogRecord, tz: tzinfo | None = None) -> list[str]:
    """``record`` as plain ``logcat -v threadtime`` prints it: what crash_triage reads.

    :meth:`common.logcat.LogRecord.lines` with three fractional digits; its
    escaping of controls is kept.
    """
    return record.lines(tz, millis=True)


@dataclass(frozen=True)
class CrashReading:
    """One crash's records read as a Java crash, or why they are not one.

    ``lines`` is what was read: each record as :func:`crash_lines` prints it.
    """

    crash: crash_triage.Crash | None
    problem: str | None
    lines: tuple[str, ...] = ()


def read_crash_block(
    records: Sequence[logcat.LogRecord], package: str, uid: int, tz: tzinfo | None = None
) -> CrashReading:
    """Read one crash's records, in log order, as one Java crash of ``package``'s process.

    Every record must be in the crash buffer, stamped with ``uid``, and from the
    first one's pid and thread; together they must read as exactly one
    ``FATAL EXCEPTION`` block and nothing else, whose ``Process:`` line names
    ``package`` and logd's pid, with an exception and at least one frame.
    """

    def no(problem: str) -> CrashReading:
        return CrashReading(None, problem)

    if not records:
        return no("there is no record")
    head = records[0]
    for record in records:
        if record.log_id != LOG_ID_CRASH:
            return no(f"a record is in log buffer {record.log_id}, not the crash buffer")
        if record.uid != uid:
            return no(f"logd stamped uid {record.uid}, not {uid}")
        if (record.pid, record.tid) != (head.pid, head.tid):
            return no(f"its records come from more than one thread ({head.pid}/{head.tid} first)")
    lines = [line for record in records for line in crash_lines(record, tz)]
    scan = crash_triage.scan_crash_buffer("\n".join(lines) + "\n")
    if len(scan.crashes) != 1 or scan.orphan_lines or scan.unparsed_lines or scan.other_tags:
        return no(
            f"it reads as {len(scan.crashes)} FATAL EXCEPTION block(s) with "
            f"{scan.orphan_lines + scan.unparsed_lines} line(s) outside one"
        )
    (crash,) = scan.crashes
    if crash.package is None:
        return no("it has no Process line")
    if crash.package != package:
        return no(f"its Process line names package {crash.package}, not {package}")
    if crash.process_pid != head.pid:
        return no(f"its Process line names pid {crash.process_pid}; logd stamped {head.pid}")
    if not crash.exception_class:
        return no("it names no exception")
    if not crash.frames:
        return no("it holds no stack frame")
    return CrashReading(crash, None, tuple(lines))


# --- what a window found -----------------------------------------------------


@dataclass(frozen=True)
class LifecycleEvent:
    """system_server's sentence about one of the app's processes, at its place in the window."""

    sequence: int
    what: str
    pid: str


@dataclass(frozen=True)
class VerifiedCrash:
    """A Java crash of the app's process ``pid``, and what ties it to the app.

    ``opened_by`` is the sentence that made ``pid`` the app's: its ``Start
    proc`` before the crash, or a uid-checked ``Killing`` after it.
    ``ended_by`` is system_server's sentence that the process ended, read
    after the crash; ``None`` when the window closed first (a crash dialog can
    keep the process alive), so records continuing the trace may be unread.
    ``record_count`` is how many crash records it was read from. ``trace`` is
    what they said, line by line in log order without logcat's header, its
    controls escaped: ``Caused by:`` and ``... N more`` stay where the runtime
    wrote them, which ``crash``'s separate frame and extra-line lists do not.
    """

    pid: str
    uid: int
    sequence: int
    sec: int
    nsec: int
    crash: crash_triage.Crash
    opened_by: LifecycleEvent | None
    ended_by: LifecycleEvent | None
    record_count: int
    trace: tuple[str, ...] = ()


# Every line of a verified crash is AndroidRuntime's (read_crash_block refuses
# any other tag), so its header ends at the one place this occurs.
_CRASH_HEADER_END = f" {crash_triage.CRASH_TAG}: "


@dataclass(frozen=True)
class Reason:
    """Why a window is not clean (beside a verified crash, or instead of one)."""

    code: str
    text: str


@dataclass
class Observation:
    """One window's answer.

    Times are this host's ``time.monotonic()``. ``last_read_began`` is where
    the window's last read began: what it decided is what logd delivered up to
    there (and perhaps after). That is not a claim that every record was
    delivered -- logd can prune a busy buffer while it is read
    (``common.logcat``, "What a cursor read proves"). A window that filled a
    bound stopped deciding at the record that filled it.
    """

    verdict: str
    crashes: list[VerifiedCrash]
    reasons: list[Reason]
    opened_at: float
    launched_at: float
    deadline: float
    reads: int
    last_read_began: float | None
    last_read_finished: float | None
    pids: set[str]
    lifecycle: list[LifecycleEvent]
    unresolved_crash_records: int
    unresolved_lines: int
    boot_id: str
    # The first refusal that cut the window short or left its close unread.
    failure: dump_read.ReadRefusedError | None = None
    device_lost: dump_read.DeviceGoneError | None = None
    unreadable: list[tuple[str, str]] = field(default_factory=list)


# --- the observer --------------------------------------------------------------


class Observer:
    """One bounded window over one launch: :meth:`open` before ``am start``, then :meth:`watch`.

    Args:
        serial: The device.
        package: The application id; its default-named process is observed.
        uid: The package's uid for the user the launch runs as.
        reader, clock, wait, boot_id, system_server_pid: The device and the
            time, replaceable for a test.
    """

    def __init__(
        self,
        serial: str,
        package: str,
        uid: int | None,
        *,
        reader: dump_read.DumpRead | None = None,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], None] = time.sleep,
        boot_id: Callable[[str], str] = dump_read.boot_id,
        system_server_pid: Callable[..., str | None] = get_system_server_pid,
    ) -> None:
        self.serial = serial
        self.package = package
        self.uid = uid
        self._reader = reader or dump_read.DumpRead(serial)
        self._clock = clock
        self._wait = wait
        self._boot_id = boot_id
        self._system_server_pid = system_server_pid
        self._cursor: logcat.Cursor | None = None
        self._opened_at: float | None = None
        self._boot: str | None = None
        self._server: str | None = None

    def open(self, boot: str | None = None) -> None:
        """The boot, system_server, then the cursor: before the launch is sent.

        Args:
            boot: The boot id the run chose its device in, or None. Read in
                another boot, the serial names another device now (it
                rebooted, or another emulator took its serial), and nothing
                more is read or written on it.

        Raises:
            IdentityUnknownError: The uid or system_server's pid is not known.
            dump_read.DeviceGoneError, dump_read.ReadRefusedError: The device
                went or is in another boot than ``boot``, or the boot or the
                cursor could not be read.
        """
        if self.uid is None:
            raise IdentityUnknownError(
                f"The uid of {self.package} for the user the launch runs as is not known, so "
                "which processes are the app's cannot be told.",
                "Check the package is installed for the current user, then retry.",
            )
        try:
            self._boot = self._boot_id(self.serial)
            if boot is not None and self._boot != boot:
                raise adb_exec.DeviceNotFoundError(
                    f"The device the run chose is no longer on {self.serial}: {self.serial} is "
                    "in another boot now (the device rebooted, or another emulator took its "
                    "serial), so the window was not opened and nothing was launched.",
                    remedy=f"Check which device is {self.serial} now (`adb devices -l`), then "
                    "run again.",
                )
            server = self._system_server_pid(self.serial, timeout=dump_read.STATE_TIMEOUT)
        except adb_exec.DeviceError as error:
            raise dump_read.DeviceGoneError(error) from error
        except adb_exec.AdbError as error:
            raise dump_read.ReadRefusedError(
                f"`pidof system_server` failed ({error}), so no sentence about the app's "
                "processes can be authenticated.",
                "Check the device answers adb, then retry.",
            ) from error
        except OSError as error:
            raise _not_run(error) from error
        if server is None:
            raise IdentityUnknownError(
                "The device named no single system_server process, so no sentence about the "
                "app's processes can be authenticated.",
                "Check the device has finished booting, then retry.",
            )
        self._server = server
        try:
            self._cursor = self._reader.open(dump_read.NEWEST_TIMEOUT)
        except OSError as error:
            raise _not_run(error) from error
        self._opened_at = self._clock()

    def watch(self, launched_at: float, seconds: float) -> Observation:
        """Read from the cursor until a read that begins ``seconds`` after ``launched_at``.

        Reads are one ``POLL_SECONDS`` apart from ``launched_at`` (a slow one is
        followed at once); the last begins at the deadline or after it, unless
        the grace after the deadline is spent first, a bound fills, or a read
        fails.

        Args:
            launched_at: When the launch came back (``time.monotonic()``), or
                when ``am start`` gave up on it.
            seconds: The window after it.
        """
        if self._cursor is None or self._opened_at is None or self._boot is None:
            raise RuntimeError("Observer.watch before Observer.open")
        if not (math.isfinite(seconds) and seconds > 0):
            raise ValueError(f"seconds must be finite and positive, not {seconds}")
        if not math.isfinite(launched_at):
            raise ValueError(f"launched_at must be a finite time, not {launched_at}")
        window = _Window(self.package, self.uid, self._server)
        deadline = launched_at + seconds
        spent = deadline + FINAL_READ_GRACE
        cursor, last, reads = self._cursor, self._opened_at, 0
        began_last = finished_last = None
        failure = device_lost = None
        polls = 0
        while True:
            polls += 1
            due = min(launched_at + polls * dump_read.POLL_SECONDS, deadline)
            now = self._clock()
            if now > spent:
                window.reason(
                    "late_final_read",
                    f"no read began between the deadline and {FINAL_READ_GRACE}s after it",
                )
                break
            if due > now:
                self._wait(due - now)
                if self._clock() > spent:
                    window.reason(
                        "late_final_read",
                        f"no read began between the deadline and {FINAL_READ_GRACE}s after it",
                    )
                    break
            try:
                records, cursor, began = self._reader.read(cursor, last, start_by=spent)
            except dump_read.DeviceGoneError as error:
                device_lost = error
                window.reason(*_gone(error, "during the window"))
                break
            except dump_read.ReadTooLateError as error:
                window.reason("late_final_read", f"a read was not finished in time: {error}")
                break
            except dump_read.ReadRefusedError as error:
                failure = error
                window.reason("read_failed", f"a read of the window failed: {error}")
                break
            except OSError as error:
                failure = _not_run(error)
                failure.__cause__ = error
                window.reason("read_failed", f"a read of the window failed: {failure}")
                break
            finished = self._clock()
            window.take(records)
            reads += 1
            last = began_last = began
            finished_last = finished
            if finished > spent:
                window.reason(
                    "late_final_read",
                    f"a read finished {finished - deadline:.1f}s after the deadline, "
                    f"past the {FINAL_READ_GRACE}s allowed",
                )
            if window.full or began >= deadline or finished > spent:
                break
        if device_lost is None:
            try:
                closing = self._boot_id(self.serial)
            except dump_read.DeviceGoneError as error:
                device_lost = error
                window.reason(*_gone(error, "before the window closed"))
            except (dump_read.ReadRefusedError, OSError) as error:
                if failure is None and isinstance(error, dump_read.ReadRefusedError):
                    failure = error  # with its cause: adb's own error, when adb failed
                window.reason("boot_unknown", f"the boot at the close could not be read: {error}")
            else:
                if closing != self._boot:
                    window.reason(
                        "rebooted", f"the device booted again: {self._boot} at the open, {closing}"
                    )
        return window.observation(
            opened_at=self._opened_at,
            launched_at=launched_at,
            deadline=deadline,
            reads=reads,
            last_read_began=began_last,
            last_read_finished=finished_last,
            boot_id=self._boot,
            failure=failure,
            device_lost=device_lost,
        )


def _gone(error: dump_read.DeviceGoneError, when: str) -> tuple[str, str]:
    """The reason a device error ended the window: a device lost only when it is one.

    dump_read raises DeviceGoneError for every device error adb names; one
    unable to choose between devices is not the device going, and is said as
    what it is (``cli.exit_code_for`` is the one rule, as at every CLI).
    """
    if cli.exit_code_for(error.error) == cli.EXIT_DEVICE_UNAVAILABLE:
        return "device_lost", f"the device went {when} ({error})"
    return "adb_failed", f"adb failed {when} ({error})"


def _not_run(error: OSError) -> dump_read.ReadRefusedError:
    """adb itself could not be started (no executable, no file descriptor)."""
    return dump_read.ReadRefusedError(
        f"adb could not be run ({error})", "Check adb is installed and on PATH, then retry."
    )


@dataclass
class _Block:
    """A crash's records as they are kept: its head, then what its thread wrote after it."""

    sequence: int
    records: list[logcat.LogRecord]
    opened_by: LifecycleEvent | None
    ended_by: LifecycleEvent | None = None


class _Window:
    """The records of one window, decided in log order as they arrive, until a bound fills.

    Once :attr:`full` is set, :meth:`Observer.watch` reads no more into it.
    """

    def __init__(self, package: str, uid: int, system_server_pid: str) -> None:
        self.package = package
        self.uid = uid
        self._stream = logcat.AppWindowStream(
            package,
            system_server_pid=system_server_pid,
            package_uids=frozenset({uid}),
            pending_cap=PENDING_CAP,
        )
        self._lifecycle_reader = log_lifecycle.LifecycleReader(
            system_server_pid, lambda name: uid if name == package else None
        )
        self._sequence = 0
        self._crash_records = 0
        self._candidates: dict[int, logcat.LogRecord] = {}
        self._blocks: list[_Block] = []
        self._open: dict[tuple[int, int], _Block] = {}
        self._started_by: dict[str, LifecycleEvent] = {}
        # Whether each pid's newest uid-checked sentence (Start proc, Killing)
        # was the app's: a death sentence names no uid.
        self._owned: dict[str, bool] = {}
        self._sentences = 0
        self.unreadable: list[tuple[str, str]] = []
        self.lifecycle: list[LifecycleEvent] = []
        self.reasons: list[Reason] = []
        self.full = False

    def reason(self, code: str, text: str) -> None:
        if all(existing.code != code for existing in self.reasons):
            self.reasons.append(Reason(code, text))

    def _fill(self, text: str) -> None:
        self.full = True
        self.reason("overflow", f"{text}; nothing after it was decided")

    def take(self, records: list[logcat.LogRecord]) -> None:
        """Decide ``records`` in order; a bound filled ends it, and the caller reads no more."""
        for record in records:
            sequence = self._sequence
            self._sequence += 1
            _, sentence = self._lifecycle_reader.read(record)
            if sentence is not None:
                if self._sentences >= MAX_LIFECYCLE_SENTENCES:
                    self._fill(f"more than {MAX_LIFECYCLE_SENTENCES} lifecycle sentences")
                    return
                self._sentences += 1
            event = self._event(sequence, sentence)
            if record.uid == self.uid and record.log_id == LOG_ID_CRASH:
                if self._crash_records >= MAX_CRASH_RECORDS:
                    self._fill(f"more than {MAX_CRASH_RECORDS} crash records of the app")
                    return
                self._crash_records += 1
                self._candidates[sequence] = record
            for kept_sequence, kept, replayed in self._stream.feed(record):
                if self._candidates.pop(kept_sequence, None) is not None:
                    # Released by this record's `Killing`, or kept as its life is open.
                    opened_by = event if replayed else self._started_by.get(str(kept.pid))
                    self._keep(kept_sequence, kept, opened_by)
            if sentence is not None:
                self._note(sentence, event)
            if self._stream.dropped_lines:
                self._fill(
                    f"{self._stream.dropped_lines} line(s) of the app's uid dropped from the "
                    f"hold past {PENDING_CAP}"
                )
                return

    def _event(
        self, sequence: int, sentence: log_lifecycle.Sentence | None
    ) -> LifecycleEvent | None:
        """``sentence`` as an event of the app's processes, if it is one.

        A start or a kill is the app's when it names the package under the
        uid; a death names no uid, so it is the app's when the pid's newest
        start or kill was.
        """
        if sentence is None:
            return None
        if sentence.what == log_lifecycle.DIED:
            owned = self._owned.get(sentence.pid, False) and sentence.name == self.package
        else:
            owned = sentence.name == self.package and self._lifecycle_reader.is_package(sentence)
        return LifecycleEvent(sequence, sentence.what, sentence.pid) if owned else None

    def _note(self, sentence: log_lifecycle.Sentence, event: LifecycleEvent | None) -> None:
        """Who owns the pid now; the app's ``event`` kept.

        Any sentence about a pid closes its open crashes: a later sentence
        about it is another life's, whoever it names. Only the app's own death
        or kill is a crash's end.
        """
        if sentence.what == log_lifecycle.DIED:
            self._owned.pop(sentence.pid, None)
        else:
            self._owned[sentence.pid] = event is not None
        for key in [key for key in self._open if str(key[0]) == sentence.pid]:
            block = self._open.pop(key)
            if event is not None and event.what != log_lifecycle.STARTED:
                block.ended_by = event
        if event is None:
            return
        self.lifecycle.append(event)
        if event.what == log_lifecycle.STARTED:
            self._started_by[event.pid] = event

    def _keep(
        self, sequence: int, record: logcat.LogRecord, opened_by: LifecycleEvent | None
    ) -> None:
        """A crash record now the app's: a head opens a crash, any other continues its thread's."""
        key = (record.pid, record.tid)
        block = self._open.get(key)
        if record.message.startswith(FATAL_HEAD):
            block = _Block(sequence, [record], opened_by)
            self._blocks.append(block)
            self._open[key] = block
        elif block is None:
            self._unreadable(
                str(record.pid),
                f"it continues no {FATAL_HEAD} record of its thread read in the window",
            )
        elif (record.tag, record.priority) != (block.records[0].tag, block.records[0].priority):
            self._unreadable(
                str(record.pid),
                f"it is a {record.priority}/{record.tag} record beside its thread's "
                f"{block.records[0].tag} trace",
            )
        else:
            block.records.append(record)

    def _unreadable(self, pid: str, problem: str) -> None:
        self.unreadable.append((pid, problem))
        self.reason(
            "unreadable_crash_record",
            f"a crash record of the app's process {pid} is not one whole Java crash ({problem})",
        )

    def _crashes(self) -> list[VerifiedCrash]:
        crashes = []
        for block in sorted(self._blocks, key=lambda b: b.sequence):
            head = block.records[0]
            reading = read_crash_block(block.records, self.package, self.uid)
            if reading.crash is None:
                self._unreadable(str(head.pid), reading.problem or "")
                continue
            crashes.append(
                VerifiedCrash(
                    pid=str(head.pid),
                    uid=head.uid,
                    sequence=block.sequence,
                    sec=head.sec,
                    nsec=head.nsec,
                    crash=reading.crash,
                    opened_by=block.opened_by,
                    ended_by=block.ended_by,
                    record_count=len(block.records),
                    trace=tuple(line.partition(_CRASH_HEADER_END)[2] for line in reading.lines),
                )
            )
        return crashes

    def observation(self, **kwargs) -> Observation:
        crashes = self._crashes()
        unresolved = list(self._candidates.values())
        if unresolved:
            self.reason(
                "unresolved_crash_record",
                f"{len(unresolved)} crash record(s) of the app's uid that no process life in "
                "the window accounts for",
            )
        if not self._started_by:
            self.reason(
                "no_process",
                f"no process of {self.package} under uid {self.uid} started in the window",
            )
        crash_lines_left_out = sum(len(record.lines()) for record in unresolved)
        if crashes:
            verdict = CRASHED
        elif self.reasons:
            verdict = UNKNOWN
        else:
            verdict = CLEAN
        return Observation(
            verdict=verdict,
            crashes=crashes,
            reasons=list(self.reasons),
            pids=set(self._stream.pids),
            lifecycle=list(self.lifecycle),
            unresolved_crash_records=len(unresolved),
            unresolved_lines=self._stream.unresolved_lines - crash_lines_left_out,
            unreadable=list(self.unreadable),
            **kwargs,
        )
