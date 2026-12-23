"""The bounded Java crash observer `build_and_test --run` will read a launch through.

Everything here is a recording replayed (the seven `--run` launch windows on
both emulator profiles, the crash buffer's text and records from one run, a
boot id from each profile, adb's own words for a device that is gone) or a
recording cut or edited in a way the test states. The clock is injected; no
adb text is written here.
"""

from __future__ import annotations

import dataclasses
import math
import re
from zoneinfo import ZoneInfo

import crash_triage
import pytest
import test_run_recordings as runs
from conftest import RECORDED_ROOT, RecordedFixtures

from common import adb_exec, crash_observer, dump_read, logcat
from common.device_utils import parse_package_uids

PACKAGE = runs.PACKAGE
OTHER = runs.OTHER
SERIAL = "emulator-5560"
LONG = "launch_crash_long_trace_records"
CRASH = crash_observer.LOG_ID_CRASH
GRACE = crash_observer.FINAL_READ_GRACE

CRASH_WINDOWS = [
    "launch_crash_on_launch_records",
    "launch_crash_before_pidof_records",
    "launch_crash_loop_records",
    LONG,
    "launch_stop_running_crash_records",
]
CLEAN_WINDOWS = [
    "launch_fresh_install_records",
    "launch_stop_running_records",
    "launch_same_app_crash_before_window_records",
    "launch_other_app_crash_in_window_records",
]
assert sorted(CRASH_WINDOWS + CLEAN_WINDOWS) == sorted(runs.LAUNCH_WINDOWS)


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _boot_id(profile: str) -> str:
    value = dump_read.parse_boot_id(_profile(profile).text("boot_id"))
    assert value
    return value


def _uid(entry: dict, package: str) -> int:
    """The one user's uid the recording lists: the target user's, as `--run` will pass it."""
    (uid,) = parse_package_uids(entry["package_uid_listings"][package]["stdout"], package)
    return uid


def _window(profile: str, name: str) -> tuple[dict, list[logcat.LogRecord]]:
    """The window `--run` would read: what follows the recorder's mark."""
    return runs._device_entry(profile, name), runs._after_mark(runs._records(profile, name))


# --- an injected clock and a reader that replays recorded records -------------


class Clock:
    """``now``, moved by a wait; ``oversleep`` is how much later than asked the host wakes."""

    def __init__(self, start: float = 1000.0, oversleep: float = 0.0) -> None:
        self.now = start
        self.oversleep = oversleep
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        assert seconds >= 0
        self.waits.append(seconds)
        self.now += seconds + self.oversleep


class Replay:
    """A DumpRead that hands back recorded records, one script entry per read.

    Each entry is a list of records, or an exception to raise. ``took`` is how
    long a read takes on the injected clock: one figure for every read, or one
    per read in order (reads past the list take none). Past the script, reads
    find nothing new; past ``MAX_READS`` the test fails, so a window that never
    ends is a failure rather than a hang.
    """

    MAX_READS = 1000

    def __init__(self, clock: Clock, script, took: float | list[float] = 0.0):
        self.clock = clock
        self.script = list(script)
        self.took = took
        self.opened = 0
        self.began: list[float] = []
        self.start_by: list[float | None] = []
        self.cursors: list[object] = []
        self.last_reads: list[float] = []

    def open(self, budget: float, **_kwargs) -> logcat.Cursor:
        self.opened += 1
        return "cursor"  # type: ignore[return-value]

    def read(self, cursor, last_read: float, *, start_by: float | None = None):
        self.start_by.append(start_by)
        self.cursors.append(cursor)
        self.last_reads.append(last_read)
        if len(self.began) >= self.MAX_READS:
            raise AssertionError(f"{self.MAX_READS} reads and the window has not ended")
        began = self.clock()
        index = len(self.began)
        self.began.append(began)
        entry = self.script.pop(0) if self.script else []
        if isinstance(self.took, list):
            self.clock.now += self.took[index] if index < len(self.took) else 0.0
        else:
            self.clock.now += self.took
        if isinstance(entry, BaseException):
            raise entry
        return list(entry), f"cursor-{index + 1}", began


_RECORDED = object()  # the recording's uid, as `--run` will pass it


def _observer(entry: dict, reader: Replay, clock: Clock, *, package: str = PACKAGE, **kwargs):
    boots = iter(kwargs.pop("boots", ["boot", "boot"]))

    def boot_id(_serial: str) -> str:
        value = next(boots)
        if isinstance(value, BaseException):
            raise value
        return value

    return crash_observer.Observer(
        SERIAL,
        package,
        _uid(entry, package) if (uid := kwargs.pop("uid", _RECORDED)) is _RECORDED else uid,
        reader=reader,
        clock=clock,
        wait=clock.wait,
        boot_id=boot_id,
        system_server_pid=kwargs.pop(
            "system_server_pid", lambda serial, **_: entry["system_server_pid"]
        ),
        **kwargs,
    )


def _watch(
    entry,
    script,
    *,
    seconds: float = 3,
    took: float | list[float] = 0.0,
    oversleep: float = 0.0,
    **kwargs,
):
    clock = Clock(oversleep=oversleep)
    reader = Replay(clock, script, took)
    observer = _observer(entry, reader, clock, **kwargs)
    observer.open()
    clock.now += 0.5  # the launch: `am start -W` sent after the cursor opened
    return observer.watch(clock(), seconds), reader


def _codes(observation) -> list[str]:
    return [reason.code for reason in observation.reasons]


def _chunks(records, size):
    return [records[i : i + size] for i in range(0, len(records), size)]


# --- a crash's records, read through the adapter -----------------------------------


def _our_crashes():
    """Each of the app's crashes in the crash windows, as its records in log order.

    The head (`FATAL EXCEPTION`) and the crash records its thread wrote after
    it; each recorded process crashes once (test_run_recordings pins it).
    """
    for profile in runs.PROFILES:
        for name in CRASH_WINDOWS:
            entry, records = _window(profile, name)
            crash = [r for r in records if r.log_id == CRASH]
            for head in runs._fatal(records):
                block = [r for r in crash if (r.pid, r.tid) == (head.pid, head.tid)]
                assert block[0] is head
                yield profile, name, entry, block


def test_the_crash_windows_hold_fourteen_crashes_of_the_app_in_twenty_records():
    found = list(_our_crashes())
    assert len(found) == 14
    assert sum(len(block) for *_, block in found) == 20
    assert {r.log_id for *_, block in found for r in block} == {CRASH}
    assert {name for _, name, _, block in found if len(block) > 1} == {LONG}


@pytest.mark.parametrize(("profile", "name", "entry", "block"), list(_our_crashes()))
def test_each_crash_reads_as_one_java_crash_of_its_writer(profile, name, entry, block):
    reading = crash_observer.read_crash_block(block, PACKAGE, _uid(entry, PACKAGE))

    assert reading.problem is None
    crash = reading.crash
    assert crash.package == PACKAGE
    assert crash.pid == crash.process_pid == block[0].pid
    assert crash.exception_class and crash.frames
    assert str(block[0].pid) in entry["started_pids"][PACKAGE]


def test_without_the_adapter_no_crash_record_parses():
    """Why the adapter exists: crash_triage reads three fractional digits, a record prints six."""
    for *_, block in _our_crashes():
        for record in block:
            assert crash_triage.scan_crash_buffer("\n".join(record.lines())).crashes == []


def test_the_adapter_prints_what_logcat_printed_cut_to_milliseconds():
    """Same run, same records: the device's usec text, cut to three digits, is the adapter's."""
    recorded = _profile("emulator-api35")
    (entry,) = [e for e in recorded.manifest["fixtures"] if e["name"] == "logcat_crash_buffer"]
    zone = ZoneInfo(entry["timezone"])
    device = [
        re.sub(r"^(\S+ \d\d:\d\d:\d\d\.\d{3})\d{3}", r"\1", line)
        for line in recorded.lines("logcat_crash_buffer")
        if line and not line.startswith("--------- beginning of")
    ]
    records = logcat.parse_records(recorded.data("logcat_crash_buffer_records.bin"))
    assert records and len(device) > len(records)

    printed = [line for r in records for line in crash_observer.crash_lines(r, zone)]
    assert printed == device


def test_the_adapter_keeps_the_record_s_escaping():
    """A record holding a control prints it escaped, as LogRecord.lines does (logcat_tag_injection)."""
    records = logcat.parse_records(
        _profile("emulator-api35").data("logcat_tag_injection_records.bin")
    )
    tricky = [r for r in records if "\n" in r.tag or "\r" in r.message or "\x1b" in r.message]
    assert tricky
    for record in tricky:
        usec = record.lines()
        msec = crash_observer.crash_lines(record)
        assert len(msec) == len(usec)
        for short, long in zip(msec, usec, strict=True):
            assert short == re.sub(r"^(\S+ \S+\.\d{3})\d{3}", r"\1", long)


def _long_trace(profile: str):
    """The long-trace window and its one crash's records (head first)."""
    entry, records = _window(profile, LONG)
    (head,) = runs._fatal(records)
    block = [r for r in records if r.log_id == CRASH and r.pid == head.pid]
    assert len(block) == entry["crash_records"] > 1
    return entry, records, block


@pytest.mark.parametrize("profile", runs.PROFILES)
def test_a_trace_longer_than_a_record_is_read_whole_only_from_all_its_records(profile):
    """The runtime cut it at line breaks: joined, it is one crash; its head alone is not all of it."""
    entry, _, block = _long_trace(profile)
    uid = _uid(entry, PACKAGE)

    whole = crash_observer.read_crash_block(block, PACKAGE, uid).crash
    head = crash_observer.read_crash_block(block[:1], PACKAGE, uid).crash

    # CrashLongTraceActivity recurses DEPTH = 120 calls under onCreate.
    assert sum(1 for f in whole.frames if f.symbol.endswith(".descend")) == 121
    assert len(head.frames) < len(whole.frames)
    assert whole.extra_lines[-1].startswith("... ") and whole.extra_lines[-1].endswith(" more")
    assert not head.extra_lines[-1].endswith(" more")


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        (lambda b: [b[1], b[0], *b[2:]], "outside"),
        (lambda b: [b[0], dataclasses.replace(b[1], tid=b[1].tid + 1), *b[2:]], "thread"),
        (lambda b: [b[0], dataclasses.replace(b[1], log_id=0), *b[2:]], "buffer"),
    ],
    ids=["a-continuation-first", "a-record-of-another-thread", "a-record-of-another-buffer"],
)
def test_a_block_whose_records_are_not_one_thread_s_crash_in_order_is_not_read(edit, says):
    entry, _, block = _long_trace("emulator-api35")
    edited = edit(block)
    assert edited != block  # the edit applied

    reading = crash_observer.read_crash_block(edited, PACKAGE, _uid(entry, PACKAGE))

    assert reading.crash is None
    assert says in reading.problem


def _crash_on_launch(profile: str = "emulator-api35"):
    entry, records = _window(profile, "launch_crash_on_launch_records")
    (record,) = runs._fatal(records)
    return entry, records, record


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        (lambda m, r: m[: m.index("\n", m.index("FATAL EXCEPTION"))], "no Process line"),
        (lambda m, r: m.replace(f"PID: {r.pid}", f"PID: {r.pid + 1}"), "pid"),
        (lambda m, r: m.replace(f"Process: {PACKAGE},", f"Process: {OTHER},"), "package"),
        (lambda m, r: m.split("\n\tat ")[0], "frame"),
        (lambda m, r: "\n".join(m.split("\n")[:2] + m.split("\n")[3:]), "exception"),
        (lambda m, r: "\n".join([m.split("\n")[-1], *m.split("\n")[:-1]]), "outside"),
    ],
    ids=[
        "cut-before-process",
        "other-pid",
        "other-package",
        "no-frames",
        "no-exception",
        "a-line-before-the-block",
    ],
)
def test_a_crash_record_that_is_not_one_whole_crash_of_its_writer_is_not_read(edit, says):
    entry, _, record = _crash_on_launch()
    edited = dataclasses.replace(record, message=edit(record.message, record))
    assert edited.message != record.message  # the edit applied

    reading = crash_observer.read_crash_block([edited], PACKAGE, _uid(entry, PACKAGE))

    assert reading.crash is None
    assert says in reading.problem


def test_a_crash_record_under_another_uid_or_buffer_is_not_read():
    entry, _, record = _crash_on_launch()
    uid = _uid(entry, PACKAGE)
    assert crash_observer.read_crash_block([record], PACKAGE, uid).crash is not None

    assert crash_observer.read_crash_block([record], PACKAGE, uid + 1).crash is None
    main = dataclasses.replace(record, log_id=0)
    assert crash_observer.read_crash_block([main], PACKAGE, uid).crash is None


def test_crash_triage_keeps_the_pid_its_process_line_names():
    crashes = crash_triage.scan_crash_buffer(
        _profile("emulator-api35").text("logcat_crash_java")
    ).crashes
    assert crashes
    for crash in crashes:
        assert crash.process_pid == crash.pid


# --- the seven launch windows, replayed ------------------------------------------


@pytest.mark.parametrize("profile", runs.PROFILES)
@pytest.mark.parametrize("name", runs.LAUNCH_WINDOWS)
@pytest.mark.parametrize("size", [None, 1, 7])
def test_each_launch_window_reads_as_the_recording_says(profile, name, size):
    entry, records = _window(profile, name)
    script = [records] if size is None else _chunks(records, size)

    observation, _ = _watch(entry, script, seconds=len(script) + 1)

    started = entry["started_pids"][PACKAGE]
    if name in CRASH_WINDOWS:
        assert observation.verdict == crash_observer.CRASHED, observation.reasons
        assert [c.pid for c in observation.crashes] == started
        assert all(c.crash.process_pid == int(c.pid) for c in observation.crashes)
        assert all(c.ended_by is not None for c in observation.crashes)
    else:
        assert observation.verdict == crash_observer.CLEAN, observation.reasons
        assert observation.crashes == []
    assert observation.reasons == []
    assert observation.unresolved_crash_records == 0
    launched = started[-1] if name != "launch_same_app_crash_before_window_records" else started[1]
    assert launched in observation.pids


@pytest.mark.parametrize("profile", runs.PROFILES)
@pytest.mark.parametrize("size", [None, 1, 7])
def test_a_crash_spread_over_records_is_one_crash_ended_by_its_death(profile, size):
    entry, records, block = _long_trace(profile)
    script = [records] if size is None else _chunks(records, size)

    observation, _ = _watch(entry, script, seconds=len(script) + 1)

    (crash,) = observation.crashes
    assert crash.record_count == len(block)
    whole = crash_observer.read_crash_block(block, PACKAGE, _uid(entry, PACKAGE)).crash
    assert crash.crash.frames == whole.frames
    assert crash.opened_by.what == "started" and crash.ended_by.what == "died"
    assert crash.opened_by.sequence < crash.sequence < crash.ended_by.sequence


def _message_lines(records) -> list[str]:
    """What the records hold, line by line in log order: a final newline adds no line."""
    return [line for record in records for line in record.message.removesuffix("\n").split("\n")]


@pytest.mark.parametrize("profile", runs.PROFILES)
@pytest.mark.parametrize("name", ["launch_crash_on_launch_records", LONG])
def test_a_crash_keeps_its_trace_as_read_in_log_order(profile, name):
    """`Caused by:` and `... N more` where the runtime wrote them, among the frames.

    crash_triage keeps frames and those lines apart; the trace is what the
    records said, in order, without logcat's header.
    """
    entry, records = _window(profile, name)
    (head,) = runs._fatal(records)
    block = [r for r in records if r.log_id == CRASH and r.pid == head.pid]

    observation, _ = _watch(entry, [records], seconds=2)

    (crash,) = observation.crashes
    assert list(crash.trace) == _message_lines(block)
    assert any(line.startswith("Caused by: ") for line in crash.trace)
    first_cause = next(i for i, line in enumerate(crash.trace) if line.startswith("Caused by: "))
    assert crash.trace[first_cause + 1].startswith("\tat "), "a cause's frames follow it"


@pytest.mark.parametrize("parts", [1, 2])
def test_a_trace_the_window_closes_inside_is_the_crash_and_says_it_may_go_on(parts):
    """The window cut after the head (and one continuation): the crash, with no end read."""
    entry, records, block = _long_trace("emulator-api33")
    cut = records[: records.index(block[parts - 1]) + 1]

    observation, _ = _watch(entry, [cut])

    (crash,) = observation.crashes
    assert observation.verdict == crash_observer.CRASHED
    assert crash.record_count == parts
    assert crash.ended_by is None
    assert observation.reasons == []


def test_continuations_with_no_head_in_the_window_are_unknown():
    entry, records, block = _long_trace("emulator-api35")
    headless = [r for r in records if r is not block[0]]

    observation, _ = _watch(entry, [headless])

    assert observation.verdict == crash_observer.UNKNOWN
    assert observation.crashes == []
    assert _codes(observation) == ["unreadable_crash_record"]
    assert len(observation.unreadable) == len(block) - 1


@pytest.mark.parametrize("differs", ["tag", "priority", "both"])
def test_another_tag_s_crash_record_of_the_thread_does_not_spoil_the_trace(differs):
    """The window's `Sending signal` record (I/Process, the same thread) put in the crash buffer.

    With its tag, its priority, or both as recorded; whatever it does not
    differ in is the trace's.
    """
    entry, records, block = _long_trace("emulator-api35")
    head = block[0]
    (signal,) = [
        r for r in records if (r.pid, r.tid) == (head.pid, head.tid) and r.tag == "Process"
    ]
    assert signal.tag != head.tag and signal.priority != head.priority
    moved = dataclasses.replace(
        signal,
        log_id=CRASH,
        tag=signal.tag if differs in ("tag", "both") else head.tag,
        priority=signal.priority if differs in ("priority", "both") else head.priority,
    )
    assert (moved.tag != head.tag) == (differs != "priority")
    assert (moved.priority != head.priority) == (differs != "tag")
    window = [moved if r is signal else r for r in records]

    observation, _ = _watch(entry, [window])

    (crash,) = observation.crashes
    assert crash.record_count == len(block)
    assert _codes(observation) == ["unreadable_crash_record"]


def test_a_pid_taken_by_another_user_s_process_closes_the_crash_without_an_end():
    """After the crash, a start of the same pid under user 10 (an edited recorded start)."""
    entry, records, record = _crash_on_launch("emulator-api35")
    (start,) = [r for r in records if runs.START_PROC.match(r.message)]
    app_uid = runs.START_PROC.match(start.message)["uid"]
    other_user = app_uid.replace("u0a", "u10a", 1)
    assert app_uid.startswith("u0a")
    taken = dataclasses.replace(start, message=start.message.replace(app_uid, other_user, 1))
    index = records.index(record) + 1
    window = [*records[:index], taken, *records[index:]]

    observation, _ = _watch(entry, [window])

    (crash,) = observation.crashes
    assert crash.ended_by is None
    assert [e.what for e in observation.lifecycle] == ["started"]


def test_a_kill_after_another_owner_took_the_pid_is_not_the_crash_s_end():
    """Crash, then the pid started under user 10, then the recorded uid-checked `Killing`."""
    found = list(_kept_alive_by_the_dialog())
    assert found
    for _profile_name, entry, records, crash in found:
        (start,) = [
            r
            for r in records
            if runs.START_PROC.match(r.message) and r.message.startswith(f"Start proc {crash.pid}:")
        ]
        app_uid = runs.START_PROC.match(start.message)["uid"]
        assert app_uid.startswith("u0a")
        taken = dataclasses.replace(
            start, message=start.message.replace(app_uid, app_uid.replace("u0a", "u10a", 1), 1)
        )
        index = records.index(crash) + 1
        window = [*records[:index], taken, *records[index:]]

        observation, _ = _watch(entry, [window])

        (seen,) = [c for c in observation.crashes if c.pid == str(crash.pid)]
        assert seen.ended_by is None
        killed = [e for e in observation.lifecycle if e.pid == seen.pid and e.what == "killed"]
        assert killed and killed[0].sequence > seen.sequence  # the Killing was read, as the app's


def test_a_continuation_from_another_thread_does_not_join_the_crash():
    entry, records, block = _long_trace("emulator-api35")
    moved = dataclasses.replace(block[2], tid=block[2].tid + 1)
    window = [moved if r is block[2] else r for r in records]

    observation, _ = _watch(entry, [window])

    (crash,) = observation.crashes
    assert crash.record_count == len(block) - 1
    assert _codes(observation) == ["unreadable_crash_record"]


def test_a_pid_that_comes_back_starts_a_crash_of_its_own():
    """Control: the long-trace window replayed twice, so one pid starts, crashes, dies twice."""
    entry, records, block = _long_trace("emulator-api33")

    observation, _ = _watch(entry, [records, records])

    first, second = observation.crashes
    assert first.pid == second.pid
    assert first.record_count == second.record_count == len(block)
    starts = [e for e in observation.lifecycle if e.what == "started"]
    deaths = [e for e in observation.lifecycle if e.what == "died"]
    assert [first.opened_by, second.opened_by] == starts
    assert [first.ended_by, second.ended_by] == deaths


def test_a_new_start_of_the_pid_closes_its_crash_to_continuation():
    """A first life cut before its death, then the pid again with its head removed."""
    entry, records, block = _long_trace("emulator-api33")
    first = records[: records.index(block[-1]) + 1]
    again = [r for r in records if r is not block[0]]

    observation, _ = _watch(entry, [first, again])

    (crash,) = observation.crashes
    assert crash.record_count == len(block) and crash.ended_by is None
    assert len(observation.unreadable) == len(block) - 1
    assert _codes(observation) == ["unreadable_crash_record"]


def test_v11a_s_early_line_is_counted_apart_and_does_not_make_the_window_unknown():
    """The process's own line ahead of its `Start proc` is not a crash record (V11-A)."""
    seen = 0
    for _profile_name, _name, entry, records, early in runs.v11a_inputs():
        observation, _ = _watch(entry, [records])
        assert observation.unresolved_lines == sum(len(r.lines()) for r in early)
        assert observation.unresolved_crash_records == 0
        assert observation.verdict != crash_observer.UNKNOWN
        seen += 1
    assert seen


def test_another_package_s_crash_is_read_as_that_package_s():
    """Control: the window the app reads as clean holds a crash, of OTHER's uid."""
    entry, records = _window("emulator-api35", "launch_other_app_crash_in_window_records")

    observation, _ = _watch(entry, [records], package=OTHER)

    assert observation.verdict == crash_observer.CRASHED
    assert [c.pid for c in observation.crashes] == [str(runs._fatal(records)[0].pid)]


# --- identity -------------------------------------------------------------------


def test_no_process_of_the_package_s_uid_in_the_window_is_unknown():
    """Given another package's uid, the app's own launch is not seen: unknown, not clean."""
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, _ = _watch(entry, [records], uid=_uid(entry, PACKAGE) + 1)

    assert observation.verdict == crash_observer.UNKNOWN
    assert "no_process" in _codes(observation)


def test_an_unknown_uid_refuses_before_the_cursor_opens():
    entry, _ = _window("emulator-api35", "launch_fresh_install_records")
    clock = Clock()
    reader = Replay(clock, [])
    observer = _observer(entry, reader, clock, uid=None)

    with pytest.raises(crash_observer.IdentityUnknownError):
        observer.open()
    assert reader.opened == 0


def test_an_unknown_system_server_refuses_before_the_cursor_opens():
    entry, _ = _window("emulator-api35", "launch_fresh_install_records")
    clock = Clock()
    reader = Replay(clock, [])
    observer = _observer(entry, reader, clock, system_server_pid=lambda serial, **_: None)

    with pytest.raises(crash_observer.IdentityUnknownError):
        observer.open()
    assert reader.opened == 0


def test_a_crash_whose_process_started_before_the_window_is_unknown():
    """The window cut just after the crashed process's `Start proc`: its crash has no owner."""
    entry, records = _window("emulator-api35", "launch_crash_on_launch_records")
    (start,) = [i for i, r in enumerate(records) if runs.START_PROC.match(r.message)]
    cut = records[start + 1 :]
    assert runs._fatal(cut)

    observation, _ = _watch(entry, [cut])

    assert observation.verdict == crash_observer.UNKNOWN
    assert observation.unresolved_crash_records == 1
    assert {"unresolved_crash_record", "no_process"} <= set(_codes(observation))
    uid = _uid(entry, PACKAGE)
    assert observation.unresolved_lines == sum(
        len(r.lines()) for r in cut if r.uid == uid and r.log_id != CRASH
    )


def test_a_crash_loop_cut_after_its_first_start_keeps_the_later_crashes_and_says_why():
    entry, records = _window("emulator-api33", "launch_crash_loop_records")
    starts = [i for i, r in enumerate(records) if runs.START_PROC.match(r.message)]
    cut = records[starts[0] + 1 :]

    observation, _ = _watch(entry, [cut])

    assert observation.verdict == crash_observer.CRASHED
    assert [c.pid for c in observation.crashes] == entry["started_pids"][PACKAGE][1:]
    assert _codes(observation) == ["unresolved_crash_record"]


def test_an_unreadable_crash_record_of_the_app_is_unknown():
    entry, records, record = _crash_on_launch("emulator-api33")
    cut = dataclasses.replace(record, message=record.message.split("\n\tat ")[0])
    window = [cut if r is record else r for r in records]

    observation, _ = _watch(entry, [window])

    assert observation.verdict == crash_observer.UNKNOWN
    assert "unreadable_crash_record" in _codes(observation)


# --- the deadline, and how a window ends -----------------------------------------


def test_reads_run_from_the_launch_and_the_last_begins_at_the_deadline():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3)

    assert observation.deadline == observation.launched_at + 3
    assert reader.began == [observation.launched_at + k for k in (1, 2, 3)]
    assert observation.last_read_began == observation.deadline
    assert observation.verdict == crash_observer.CLEAN


@pytest.mark.parametrize("took", [0.0, 1.5])
def test_each_read_continues_from_the_cursor_and_the_time_the_read_before_it_gave(took):
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3, took=took)

    assert reader.cursors == ["cursor"] + [f"cursor-{n}" for n in range(1, observation.reads)]
    assert reader.last_reads == [observation.opened_at, *reader.began[:-1]]


def test_a_launch_long_past_begins_no_read():
    """A caller whose launch time is older than the window and its grace: nothing to read."""
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    clock = Clock()
    reader = Replay(clock, [records])
    observer = _observer(entry, reader, clock)
    observer.open()

    observation = observer.watch(clock() - 3 - GRACE - 1, 3)

    assert reader.began == []
    assert _codes(observation)[0] == "late_final_read"


def test_a_slow_read_is_followed_at_once_and_the_window_still_ends_on_a_read_after_it():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3, took=1.5)

    launched = observation.launched_at
    assert reader.began == [launched + 1, launched + 2.5, launched + 4]
    assert reader.clock.waits == [1.0]
    assert observation.last_read_finished == launched + 5.5
    assert observation.verdict == crash_observer.CLEAN


@pytest.mark.parametrize(("took", "late"), [(GRACE, False), (GRACE + 0.001, True)])
def test_a_final_read_must_finish_within_the_grace(took, late):
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3, took=[0.0, 0.0, took])

    assert reader.began[-1] == observation.deadline
    assert observation.last_read_finished == observation.deadline + took
    assert _codes(observation) == (["late_final_read"] if late else [])
    assert observation.verdict == (crash_observer.UNKNOWN if late else crash_observer.CLEAN)


def test_a_crash_first_read_by_a_late_final_read_is_the_crash_and_the_lateness_is_said():
    """The records are logd's and the app's whenever the read ends; lateness is the window's."""
    entry, records, _ = _crash_on_launch()

    observation, _ = _watch(entry, [[], [], records], seconds=3, took=[0.0, 0.0, GRACE + 1])

    assert observation.verdict == crash_observer.CRASHED
    assert _codes(observation) == ["late_final_read"]


def test_a_host_that_wakes_past_the_grace_begins_no_read():
    entry, records, _ = _crash_on_launch()

    observation, reader = _watch(entry, [records], oversleep=3 + GRACE)

    assert reader.began == []
    assert observation.crashes == []
    assert "late_final_read" in _codes(observation)
    assert observation.verdict == crash_observer.UNKNOWN


def test_each_read_is_bounded_to_begin_its_dumps_by_the_end_of_the_grace():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3)

    assert reader.start_by == [observation.deadline + GRACE] * observation.reads


def test_a_read_whose_tail_doubles_past_its_bound_begins_no_second_dump(monkeypatch):
    """DumpRead.read over the recorded crash loop: the cursor is past 64 records back."""
    data = _profile("emulator-api35").data("launch_crash_loop_records.bin")
    frames = [raw for raw, _ in logcat.parse_frames(data)]
    cursor = logcat.cursor_from(b"".join(frames[:2]))
    assert cursor is not None and len(frames) - 2 > 64
    clock = Clock()
    monkeypatch.setattr(dump_read, "time", type("T", (), {"monotonic": staticmethod(clock)}))
    asked: list[list[str]] = []

    def dump(args, budget, **_kwargs):
        asked.append(args)
        clock.now += 10
        return b"".join(frames[-int(args[args.index("-T") + 1]) :])

    reader = dump_read.DumpRead(SERIAL)
    reader.dump = dump  # type: ignore[method-assign]

    with pytest.raises(dump_read.ReadTooLateError):
        reader.read(cursor, clock(), start_by=clock() + 5)
    assert len(asked) == 1

    records, _, _ = reader.read(cursor, clock())  # control: unbounded, the tail doubles
    assert len(asked) == 3 and len(records) == len(frames) - 2


def test_a_late_retry_inside_a_read_is_said_as_late():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    late = dump_read.ReadTooLateError("the read's next dump would begin 1.0s past its bound", "")

    observation, _ = _watch(entry, [records, late], seconds=5)

    assert _codes(observation) == ["late_final_read"]
    assert observation.verdict == crash_observer.UNKNOWN


def test_a_last_read_that_is_late_and_fills_a_bound_says_both(monkeypatch):
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    monkeypatch.setattr(crash_observer, "MAX_CRASH_RECORDS", 1)

    observation, _ = _watch(entry, [[], [], records], seconds=3, took=[0.0, 0.0, GRACE + 1])

    assert observation.verdict == crash_observer.CRASHED
    assert sorted(_codes(observation)) == ["late_final_read", "overflow"]


def test_a_read_before_the_deadline_that_ends_past_the_grace_and_fills_a_bound_says_both(
    monkeypatch,
):
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    monkeypatch.setattr(crash_observer, "MAX_CRASH_RECORDS", 1)

    observation, _ = _watch(entry, [records], seconds=3, took=[3 + GRACE])

    assert observation.last_read_began < observation.deadline
    assert sorted(_codes(observation)) == ["late_final_read", "overflow"]


def test_no_read_begins_once_the_grace_is_spent():
    """A read before the deadline that ends past deadline + grace is the last one begun."""
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, reader = _watch(entry, [records], seconds=3, took=[3 + GRACE])

    assert reader.began == [observation.launched_at + 1]
    assert observation.reads == 1
    assert observation.last_read_began < observation.deadline
    assert _codes(observation) == ["late_final_read"]
    assert observation.verdict == crash_observer.UNKNOWN


def test_a_failed_read_with_no_crash_is_unknown_and_says_what_it_covered():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    lost = dump_read.PlaceLostError("the cursor's record is gone", "Retry.")

    observation, reader = _watch(entry, [records, lost], seconds=5)

    assert observation.verdict == crash_observer.UNKNOWN
    assert _codes(observation) == ["read_failed"]
    assert observation.failure is lost
    assert observation.last_read_began == reader.began[0] < observation.deadline


def test_a_verified_crash_survives_a_later_failed_read():
    entry, records, _ = _crash_on_launch()
    lost = dump_read.PlaceLostError("the cursor's record is gone", "Retry.")

    observation, _ = _watch(entry, [records, lost], seconds=5)

    assert observation.verdict == crash_observer.CRASHED
    assert len(observation.crashes) == 1
    assert _codes(observation) == ["read_failed"]


@pytest.mark.parametrize("crash_first", [False, True])
def test_a_dump_that_cannot_start_is_a_failed_read_and_keeps_the_observation(crash_first):
    """`subprocess.Popen` itself failing (no adb, no file descriptor) ends the window, said."""
    entry, records, _ = _crash_on_launch()
    if not crash_first:
        records = [r for r in records if r.log_id != CRASH]
    error = OSError(24, "Too many open files")

    observation, _ = _watch(entry, [records, error], seconds=5)

    assert _codes(observation) == ["read_failed"]
    assert observation.failure.__cause__ is error
    assert observation.verdict == (
        crash_observer.CRASHED if crash_first else crash_observer.UNKNOWN
    )


@pytest.fixture
def device_gone(monkeypatch) -> dump_read.DeviceGoneError:
    """adb's recorded words for a serial it cannot find, classified with no adb run."""
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: [])
    said = _profile("emulator-api35").text("adb_shell_device_not_found")
    error = adb_exec.classify_device_error(said, SERIAL)
    assert error is not None
    return dump_read.DeviceGoneError(error)


def test_a_device_lost_mid_window_is_said_and_keeps_the_crash(device_gone):
    entry, records, _ = _crash_on_launch()

    observation, _ = _watch(entry, [records, device_gone], seconds=5)

    assert observation.device_lost is device_gone
    assert observation.verdict == crash_observer.CRASHED
    assert "device_lost" in _codes(observation)


def test_adb_unable_to_choose_a_device_mid_window_is_not_called_a_device_lost(monkeypatch):
    """dump_read wraps every device error as gone; the window names only a lost device so."""
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: [])
    said = _profile("emulator-api35").text("adb_more_than_one_device")
    error = adb_exec.classify_device_error(said, SERIAL)
    assert isinstance(error, adb_exec.MultipleDevicesError)
    entry, records, _ = _crash_on_launch()

    observation, _ = _watch(entry, [records, dump_read.DeviceGoneError(error)], seconds=5)

    assert observation.verdict == crash_observer.CRASHED
    assert "device_lost" not in _codes(observation)
    (reason,) = [r for r in observation.reasons if r.code == "adb_failed"]
    assert "went" not in reason.text and str(error) in reason.text


def test_an_adb_error_at_the_closing_boot_read_is_kept_with_its_cause():
    """The boot at the close refused because adb timed out: the refusal, and its cause, kept."""
    cause = adb_exec.AdbTimeoutError("adb shell cat timed out after 5s")
    refused = dump_read.ReadRefusedError("the boot could not be read", "retry")
    refused.__cause__ = cause
    entry, records = _window("emulator-api35", "launch_fresh_install_records")

    observation, _ = _watch(entry, [records], boots=["boot", refused])

    assert "boot_unknown" in _codes(observation)
    assert observation.failure is refused and observation.failure.__cause__ is cause


def test_another_boot_at_the_close_is_unknown():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    boots = [_boot_id("emulator-api35"), _boot_id("emulator-api33")]
    assert boots[0] != boots[1]

    observation, _ = _watch(entry, [records], boots=boots)

    assert observation.verdict == crash_observer.UNKNOWN
    assert _codes(observation) == ["rebooted"]


def test_the_same_boot_at_both_ends_is_clean():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    boot = _boot_id("emulator-api35")

    observation, _ = _watch(entry, [records], boots=[boot, boot])

    assert observation.verdict == crash_observer.CLEAN
    assert observation.boot_id == boot


def test_a_boot_that_cannot_be_read_at_the_close_is_unknown():
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    boot = _boot_id("emulator-api35")

    observation, _ = _watch(entry, [records], boots=[boot, OSError(2, "No such file")])

    assert observation.verdict == crash_observer.UNKNOWN
    assert _codes(observation) == ["boot_unknown"]


@pytest.mark.parametrize("seconds", [0, -1, math.nan, math.inf])
def test_a_window_must_be_a_finite_positive_length(seconds):
    entry, _ = _window("emulator-api35", "launch_fresh_install_records")
    clock = Clock()
    observer = _observer(entry, Replay(clock, []), clock)
    observer.open()

    with pytest.raises(ValueError, match="seconds"):
        observer.watch(clock(), seconds)


def test_a_launch_time_must_be_finite():
    entry, _ = _window("emulator-api35", "launch_fresh_install_records")
    clock = Clock()
    observer = _observer(entry, Replay(clock, []), clock)
    observer.open()

    with pytest.raises(ValueError, match="launched_at"):
        observer.watch(math.nan, 3)


# --- bounds: past one, nothing more is decided ----------------------------------


def test_more_crash_records_than_kept_ends_the_window_and_keeps_what_it_verified(monkeypatch):
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    monkeypatch.setattr(crash_observer, "MAX_CRASH_RECORDS", 2)

    observation, _ = _watch(entry, _chunks(records, 1), seconds=len(records) + 1)

    assert _codes(observation) == ["overflow"]
    assert observation.verdict == crash_observer.CRASHED
    assert len(observation.crashes) == 2
    assert observation.reads < len(records)


def test_a_crash_cut_by_the_crash_record_bound_is_kept_as_far_as_it_was_read(monkeypatch):
    entry, records, _ = _long_trace("emulator-api35")
    monkeypatch.setattr(crash_observer, "MAX_CRASH_RECORDS", 2)

    observation, _ = _watch(entry, [records])

    (crash,) = observation.crashes
    assert crash.record_count == 2 and crash.ended_by is None
    assert _codes(observation) == ["overflow"]


def test_a_crash_record_past_the_bound_is_not_counted_as_an_ordinary_line(monkeypatch):
    """Two crashes whose `Start proc` is cut away, then a third process: one candidate kept."""
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    starts = [r for r in records if runs.START_PROC.match(r.message)]
    window = [r for r in records if r is not starts[0] and r is not starts[1]]
    fatal = runs._fatal(window)
    monkeypatch.setattr(crash_observer, "MAX_CRASH_RECORDS", 1)

    observation, _ = _watch(entry, [window])

    uid = _uid(entry, PACKAGE)
    before = window[: window.index(fatal[1])]
    assert observation.unresolved_crash_records == 1
    assert observation.unresolved_lines == sum(
        len(r.lines()) for r in before if r.uid == uid and r.log_id != CRASH
    )
    assert "overflow" in _codes(observation)


def test_more_lifecycle_sentences_than_kept_is_unknown(monkeypatch):
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    monkeypatch.setattr(crash_observer, "MAX_LIFECYCLE_SENTENCES", 0)

    observation, _ = _watch(entry, [records])

    assert observation.verdict == crash_observer.UNKNOWN
    assert "overflow" in _codes(observation)


def test_no_crash_is_tied_to_a_life_the_lifecycle_bound_left_out(monkeypatch):
    """One pid twice, its first crash removed; the second `Start proc` is past the bound."""
    entry, records, record = _crash_on_launch("emulator-api33")
    first = [r for r in records if r is not record]
    monkeypatch.setattr(crash_observer, "MAX_LIFECYCLE_SENTENCES", 2)

    observation, _ = _watch(entry, [first, records])

    assert [e.what for e in observation.lifecycle] == ["started", "died"]
    assert observation.crashes == []
    assert observation.verdict == crash_observer.UNKNOWN
    assert "overflow" in _codes(observation)


def _held_after_the_second_start():
    """The API 35 crash loop after its second `Start proc`: that process's records are held."""
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    starts = [i for i, r in enumerate(records) if runs.START_PROC.match(r.message)]
    return entry, records[starts[1] + 1 :]


def test_a_crash_record_the_hold_drops_ends_the_window_and_stays_a_crash_record(monkeypatch):
    """The held process's crash first: more lines than the hold keeps, so it is dropped."""
    entry, cut = _held_after_the_second_start()
    crash = runs._fatal(cut)[0]
    window = cut[cut.index(crash) :]
    assert len(crash.lines()) > 1
    monkeypatch.setattr(crash_observer, "PENDING_CAP", 1)

    observation, _ = _watch(entry, [window])

    assert _codes(observation)[0] == "overflow"
    assert observation.verdict == crash_observer.UNKNOWN
    assert observation.unresolved_crash_records == 1
    assert observation.unresolved_lines == 0


def test_an_ordinary_line_the_hold_drops_ends_the_window_before_the_crash(monkeypatch):
    """The held process's own lines first: the second one-line record drops the first."""
    entry, cut = _held_after_the_second_start()
    uid = _uid(entry, PACKAGE)
    first, second = [r for r in cut if r.uid == uid][:2]
    assert CRASH not in (first.log_id, second.log_id)
    assert len(first.lines()) == len(second.lines()) == 1
    monkeypatch.setattr(crash_observer, "PENDING_CAP", 1)

    observation, _ = _watch(entry, [cut])

    assert _codes(observation)[0] == "overflow"
    assert observation.verdict == crash_observer.UNKNOWN
    assert observation.unresolved_crash_records == 0
    assert observation.unresolved_lines == 2


def test_every_lifecycle_sentence_counts_against_its_bound_not_only_the_app_s(monkeypatch):
    """Starts of other processes (a recorded `Start proc`, renamed and renumbered) fill it too."""
    entry, records = _window("emulator-api35", "launch_fresh_install_records")
    (start,) = [r for r in records if runs.START_PROC.match(r.message)]
    others = [
        dataclasses.replace(
            start,
            message=re.sub(
                rf"^Start proc \d+:{re.escape(PACKAGE)}/",
                f"Start proc {40000 + n}:{OTHER}/",
                start.message,
            ),
        )
        for n in range(5)
    ]
    assert all(
        o.message.startswith(f"Start proc {40000 + n}:{OTHER}/") for n, o in enumerate(others)
    )
    monkeypatch.setattr(crash_observer, "MAX_LIFECYCLE_SENTENCES", 3)

    observation, _ = _watch(entry, [others + records])

    assert [e.what for e in observation.lifecycle] == []
    assert "overflow" in _codes(observation)
    assert observation.verdict == crash_observer.UNKNOWN


def test_the_stream_counts_every_line_its_hold_drops_whatever_its_pid_becomes():
    entry, records = _window("emulator-api35", "launch_crash_loop_records")
    starts = [i for i, r in enumerate(records) if runs.START_PROC.match(r.message)]
    stream = logcat.AppWindowStream(
        PACKAGE,
        system_server_pid=entry["system_server_pid"],
        package_uids=frozenset({_uid(entry, PACKAGE)}),
        pending_cap=1,
    )

    seen = []
    for record in records[starts[1] + 1 :]:
        stream.feed(record)
        seen.append(stream.dropped_lines)

    assert seen == sorted(seen) and seen[-1] > 0
    assert seen[-1] >= stream.pending_evicted


def test_a_crash_is_tied_to_the_start_before_it_when_its_pid_comes_back():
    """Control: the crash window replayed twice, so one pid starts, crashes and dies twice."""
    entry, records, _ = _crash_on_launch("emulator-api33")

    observation, _ = _watch(entry, [records, records], seconds=3)

    first, second = observation.crashes
    assert first.pid == second.pid
    starts = [e for e in observation.lifecycle if e.what == "started"]
    assert len(starts) == 2
    assert [first.opened_by, second.opened_by] == starts


def _kept_alive_by_the_dialog():
    """Each crash-loop process whose life system_server ended with `Killing`, after its crash."""
    for profile in runs.PROFILES:
        entry, records = _window(profile, "launch_crash_loop_records")
        server = int(entry["system_server_pid"])
        for crash in runs._fatal(records):
            index = records.index(crash)
            killed = [
                i
                for i, r in enumerate(records)
                if i > index
                and r.pid == server
                and r.message.startswith(f"Killing {crash.pid}:{PACKAGE}/")
            ]
            if killed:
                yield profile, entry, records, crash


def test_a_crash_held_until_system_server_kills_its_process_is_the_app_s():
    """Its `Start proc` cut away, the crash is held, then the uid-checked `Killing` names it."""
    found = list(_kept_alive_by_the_dialog())
    assert found  # test_run_recordings pins that the corpus holds one
    for _profile_name, entry, records, crash in found:
        (start,) = [
            i
            for i, r in enumerate(records)
            if runs.START_PROC.match(r.message) and r.message.startswith(f"Start proc {crash.pid}:")
        ]
        observation, _ = _watch(entry, [records[start + 1 :]], seconds=3)

        (held,) = [c for c in observation.crashes if c.pid == str(crash.pid)]
        assert held.opened_by.what == "killed" and held.opened_by.sequence > held.sequence
        assert held.ended_by == held.opened_by


def test_the_lifecycle_kept_is_system_server_s_sentences_about_the_app_in_order():
    entry, records = _window("emulator-api33", "launch_crash_loop_records")

    observation, _ = _watch(entry, _chunks(records, 5), seconds=len(records))

    started = [e.pid for e in observation.lifecycle if e.what == "started"]
    assert started == entry["started_pids"][PACKAGE]
    sequences = [e.sequence for e in observation.lifecycle]
    assert sequences == sorted(sequences)
    for crash in observation.crashes:
        assert crash.opened_by.what == "started" and crash.opened_by.pid == crash.pid
        assert crash.opened_by.sequence < crash.sequence
