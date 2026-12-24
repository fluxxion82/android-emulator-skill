#!/usr/bin/env python3
"""What an app shows after Android kills its process in the background.

``--process-death PACKAGE`` takes the app in front, sends it home, kills its
process the way the system would, brings it back, and reports what changed:
the pids, the activity that came back, and the difference between the screen
before and after. It never says "state preserved" or "state lost": what the
dump does not show is not compared.

The steps, each with its readback (recorded on API 33 and 35, the
``lifecycle_*`` fixtures):

1. **In front**: the focused activity is ``PACKAGE``'s (compared exactly), in
   its default-named process, with its window focused; the task's base
   intent can be sent again; the screen is captured. Any of these failing is
   refused before anything is changed.
2. **HOME**, then the activity record polled until ``STOPPED``. The focus
   leaves while the record is only ``PAUSED``, and ``am kill`` does nothing to
   a paused app, so the focus is not the signal.
3. **``am kill``**, which prints nothing and exits 0 whether it killed or not;
   then ``pidof`` polled until it answers no process (exit 1, both streams
   empty). A new pid in place of the old one also means the process went. An
   answer it cannot read is "unknown", never "gone".
4. **The return**: the task's base intent sent again with ``am start -W``, its
   action, categories and component exactly, so the same task comes forward.
   A different intent stacks a new activity on the task instead.
5. **Back**: the focus polled until the app's window has it, the pid read,
   the screen captured and compared (:mod:`common.screen_diff`).

Exit 0 when the process went and the app came back: the difference, or the
other activity that came back in its place. Exit 1 for a refusal or a step
that did not complete, with what was done so far; 3 when the device went.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from dataclasses import dataclass, field
from typing import NoReturn

from common import adb_exec, app_ops, cli, dump_read, screen_diff
from common.activity_state import (
    READ_TIMEOUT_SECONDS,
    ActivityRecord,
    Answer,
    Focus,
    Processes,
    TaskIntent,
    read_focus,
    read_processes,
    read_records,
    read_task_intent,
)
from common.device_utils import confirm_transport, quote_for_device_shell, resolve_run_device
from common.hierarchy import HierarchyError, capture_hierarchy_dict
from common.screen_diff import ScreenDifference, compare, controls, shows_package

STOP_WAIT_SECONDS = 10.0
GONE_WAIT_SECONDS = 10.0
WINDOW_WAIT_SECONDS = 10.0
POLL_SECONDS = 0.2
RETURN_TIMEOUT_SECONDS = 60.0
# One dump of the screen: uiautomator waits for idle, which a busy screen delays.
CAPTURE_TIMEOUT_SECONDS = 30
# A screen is the activity's only when the focus is the same before and after
# its dump; after the return, the dump is made again this many times at most.
CAPTURE_ATTEMPTS = 3

_PACKAGE_NAME = re.compile(r"[A-Za-z][\w]*(?:\.[A-Za-z][\w]*)+")

PRECONDITION, HOME, STOP, KILL, RETURN, CAPTURE = (
    "precondition",
    "home",
    "stop",
    "kill",
    "return",
    "capture",
)

LIMITS = (
    "am kill removes the package's background processes for the user in front (its own "
    "scope); only the default-named one (named exactly as the package) is watched.",
    "The difference is of the controls the dump holds; what the dump does not hold, and "
    "state no control shows, is not compared.",
    "Not a verdict on the app's state: a control that matched unchanged is one the dump "
    "shows the same.",
)


def _package(value: str) -> str:
    if not _PACKAGE_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a package name (dotted, e.g. com.example.app)"
        )
    return value


class _Stopped(Exception):  # noqa: N818 -- the run ending at a stage, said by it
    def __init__(self, stage: str, error: str, remedy: str) -> None:
        super().__init__(error)
        self.stage = stage
        self.remedy = remedy


# What makes a record the same one when it is read again: everything but its state.
_IDENTITY = ("component", "task", "user", "process_name", "process_record_name", "pid")


def _moved(before: ActivityRecord, now: ActivityRecord) -> list[str]:
    """Each part of ``now``'s identity that is not ``before``'s, said as ``name a -> b``."""
    return [
        f"{name} {getattr(before, name)} -> {getattr(now, name)}"
        for name in _IDENTITY
        if getattr(before, name) != getattr(now, name)
    ]


_FOCUS_IDENTITY = (
    "answer",
    "record",
    "user",
    "component",
    "task",
    "window",
    "window_user",
    "window_id",
)


def _same_focus(first: Focus, second: Focus) -> bool:
    """Whether two reads name the same record, task, user and window."""
    return all(getattr(first, name) == getattr(second, name) for name in _FOCUS_IDENTITY)


def _focus_said(focus: Focus) -> str:
    if focus.answer is not Answer.PRESENT or focus.component is None:
        return "no activity"
    return f"{focus.component} (record {focus.record}, window {focus.window_id} {focus.window})"


def _window_said(focus: Focus) -> str:
    if focus.window is None:
        return "no window"
    return f"the window {focus.window!r} of user {focus.window_user}"


def _focus_json(focus: Focus | None) -> dict | None:
    if focus is None:
        return None
    return {
        "answer": str(focus.answer),
        "component": focus.component,
        "record": focus.record,
        "task": focus.task,
        "user": focus.user,
        "window": focus.window,
        "window_user": focus.window_user,
        "reason": focus.reason or None,
    }


@dataclass
class ProcessDeath:
    """One run: what each step read and sent, in order, kept as it went."""

    serial: str
    package: str
    stage: str = PRECONDITION
    boot: str | None = None
    focus_before: Focus | None = None
    record: ActivityRecord | None = None
    pids_before: tuple[int, ...] = ()
    intent: TaskIntent | None = None
    screen_before: dict | None = None
    stopped_state: str | None = None
    stopped_seconds: float | None = None
    disappeared: str | None = None
    gone_seconds: float | None = None
    listed_after_kill: tuple[int, ...] | None = None
    launch: app_ops.LaunchResult | None = None
    focus_after: Focus | None = None
    pids_after: Processes | None = None
    came_back: str | None = None
    difference: ScreenDifference | None = None
    unavailable: str | None = None
    sent: list[str] = field(default_factory=list)
    return_sent: str | None = None

    # --- the steps ------------------------------------------------------------

    def run(self) -> None:
        self.boot = self._boot_now()
        # The boot every later check compares with must be the chosen device's.
        confirm_transport(self.serial)
        self._in_front()
        self.stage = HOME
        self._home()
        self.stage = STOP
        self._await_stopped()
        self.stage = KILL
        self._kill()
        self.stage = RETURN
        self._return()
        self.stage = CAPTURE
        self._back()

    def _in_front(self) -> None:
        focus = self._focused_window(read_focus(self.serial))
        self.focus_before = focus
        record_reads = read_records(self.serial, self.package)
        if record_reads.answer is not Answer.PRESENT:
            self._refuse(
                f"{self.package}'s activity records could not be read ({record_reads.reason})"
            )
        record = record_reads.find(focus.record)
        if record is None:
            self._refuse(f"the activity records do not list the focused one ({focus.record})")
        self.record = record
        listed = (record.component, record.task, record.user)
        if listed != (focus.component, focus.task, focus.user):
            self._refuse(
                f"the focused record {focus.record} is listed as {record.component} in task "
                f"{record.task} for user {record.user}, not as the focus names it "
                f"({focus.component} in task {focus.task} for user {focus.user})"
            )
        if record.state != "RESUMED":
            self._refuse(f"the focused activity {record.component} is {record.state}, not RESUMED")
        if record.process_name != self.package or record.process_record_name != self.package:
            self._refuse(
                f"{record.component} runs in the process {record.process_name} (its "
                f"ProcessRecord names {record.process_record_name}); only the default-named "
                f"process ({self.package}) is watched"
            )
        processes = read_processes(self.serial, self.package)
        if processes.answer is not Answer.PRESENT or record.pid not in processes.pids:
            self._refuse(
                f"pidof {self.package} does not list the activity's process {record.pid} "
                f"(it answered {_processes_said(processes)})"
            )
        self.pids_before = processes.pids
        intent = read_task_intent(self.serial, focus.task)
        self.intent = intent
        if intent.answer is not Answer.PRESENT:
            self._refuse(
                f"the recent tasks do not give task {focus.task}'s intent"
                + (f" ({intent.reason})" if intent.reason else "")
            )
        why = intent.why_not_resendable
        if why is not None:
            self._refuse(
                f"task {focus.task}'s base intent cannot be sent again: {why}, so a "
                "return could open a new activity instead of the task"
            )
        assert intent.component is not None
        if intent.component.partition("/")[0] != self.package:
            self._refuse(
                f"task {focus.task} was started by {intent.component}, another app's activity: "
                "sending its intent again would open that app"
            )
        self.screen_before = self._capture("before HOME")
        again = read_focus(self.serial)
        if again.answer is Answer.UNKNOWN:
            self._refuse(
                f"what is in front after the screen was captured could not be read "
                f"({again.reason})"
            )
        if not _same_focus(focus, again):
            self._refuse(
                f"the focus moved from {_focus_said(focus)} to {_focus_said(again)} while the "
                "screen was captured, so the dump may be another screen's"
            )
        if not controls(self.screen_before, self.package):
            self._refuse(f"the screen shows none of {self.package}'s controls")

    def _focused_window(self, focus: Focus) -> Focus:
        """``focus``, read again while the app has the focus and its own window does not yet."""
        started = time.monotonic()
        while focus.answer is Answer.PRESENT and focus.package == self.package:
            if focus.shows(self.package) or time.monotonic() - started >= WINDOW_WAIT_SECONDS:
                break
            time.sleep(POLL_SECONDS)
            focus = read_focus(self.serial, timeout=self._left(started, WINDOW_WAIT_SECONDS))
        if focus.answer is Answer.UNKNOWN:
            self._refuse(f"what is in front could not be read ({focus.reason})")
        if focus.answer is Answer.ABSENT:
            self._refuse("no activity has the focus")
        if focus.package != self.package:
            self._refuse(f"{focus.component} is in front, not {self.package}")
        if not focus.shows(self.package):
            self._refuse(
                f"{_window_said(focus)} has the focus over {focus.component} (user {focus.user})"
            )
        return focus

    def _capture(self, when: str) -> dict:
        try:
            return capture_hierarchy_dict(self.serial, timeout=CAPTURE_TIMEOUT_SECONDS)
        except adb_exec.DeviceError:
            raise
        except (HierarchyError, adb_exec.AdbError) as error:
            self._refuse(f"the screen could not be captured {when}: {error}")

    @staticmethod
    def _left(started: float, wait: float) -> float:
        """The bound for one read while waiting: what is left of ``wait``, at least 1 s."""
        return max(1.0, min(READ_TIMEOUT_SECONDS, wait - (time.monotonic() - started)))

    def _boot_now(self) -> str:
        try:
            return dump_read.boot_id(self.serial)
        except dump_read.DeviceGoneError as error:
            raise error.error from error
        except dump_read.ReadRefusedError as error:
            if isinstance(error.__cause__, adb_exec.AdbError):
                raise error.__cause__ from error
            self._refuse(
                f"{error} So whether {self.serial} is still the device the run began on is "
                "not known"
            )

    def _same_device(self, before: str) -> None:
        """Send ``before`` only to the device the run began on.

        A serial can name another device with no failed call between: one
        rebooted, or another emulator took its port. The boot is read again
        right before each command that changes the device.
        """
        if self._boot_now() != self.boot:
            raise adb_exec.DeviceNotFoundError(
                f"The device the run began on is no longer on {self.serial}: {self.serial} is "
                "in another boot now (the device rebooted, or another emulator took its "
                f"serial), so {before} was not sent.",
                remedy=f"Check which device is {self.serial} now (`adb devices -l`), then run "
                "again.",
            )

    def _home(self) -> None:
        self._same_device("HOME")
        self.sent.append("input keyevent KEYCODE_HOME")
        result = adb_exec.run_adb(
            "shell", self.serial, "input", "keyevent", "KEYCODE_HOME", check=False
        )
        if result.returncode != 0:
            self._refuse(f"HOME exited {result.returncode}: {result.stderr.strip()}")

    def _await_stopped(self) -> None:
        record = self.record
        assert record is not None
        started = time.monotonic()
        observed: str | None = None
        unread = ""
        last_failed = False
        while True:
            time.sleep(POLL_SECONDS)
            reads = read_records(
                self.serial, self.package, timeout=self._left(started, STOP_WAIT_SECONDS)
            )
            now = reads.find(record.id)
            last_failed = reads.answer is not Answer.PRESENT
            if last_failed:
                unread = reads.reason
            elif now is None:
                observed = "no longer listed"
            else:
                observed = now.state
            if now is not None and now.state == "STOPPED":
                self.stopped_state = now.state
                self.stopped_seconds = round(time.monotonic() - started, 1)
                moved = _moved(record, now)
                if moved:
                    self._refuse(
                        f"{record.component} stopped, but its record is not as it was in front "
                        f"({'; '.join(moved)}), so it was not killed"
                    )
                return
            if time.monotonic() - started >= STOP_WAIT_SECONDS:
                self.stopped_state = observed
                if observed is None:
                    said = f"its record could not be read ({unread})"
                elif last_failed:
                    said = f"it was last read as {observed}, and the reads after failed ({unread})"
                elif observed == "no longer listed":
                    said = "its record was no longer listed"
                else:
                    said = f"it was {observed}, not STOPPED"
                self._refuse(
                    f"{STOP_WAIT_SECONDS:g} s after HOME, {record.component}: {said}, so it was "
                    "not killed: am kill does not remove an app that is not stopped"
                )

    def _kill(self) -> None:
        record, focus = self.record, self.focus_before
        assert record is not None and focus is not None and focus.user is not None
        user = str(focus.user)
        self._same_device("am kill")
        self.sent.append(f"am kill --user {user} {self.package}")
        killed = adb_exec.run_adb(
            "shell",
            self.serial,
            "am",
            "kill",
            "--user",
            quote_for_device_shell(user),
            quote_for_device_shell(self.package),
            check=False,
        )
        if killed.returncode != 0:
            self._refuse(f"am kill exited {killed.returncode}: {killed.stderr.strip()}")
        started = time.monotonic()
        while True:
            time.sleep(POLL_SECONDS)
            last = read_processes(
                self.serial, self.package, timeout=self._left(started, GONE_WAIT_SECONDS)
            )
            if last.answer is Answer.ABSENT or (
                last.answer is Answer.PRESENT and record.pid not in last.pids
            ):
                self.disappeared = "gone"
                self.listed_after_kill = last.pids
                self.gone_seconds = round(time.monotonic() - started, 1)
                return
            if time.monotonic() - started >= GONE_WAIT_SECONDS:
                if last.answer is Answer.UNKNOWN:
                    said = f"pidof's answer was unknown ({_processes_said(last)})"
                else:
                    said = f"pid {record.pid} was still running"
                self._refuse(f"{GONE_WAIT_SECONDS:g} s after am kill, {said}")

    def _return(self) -> None:
        intent, focus = self.intent, self.focus_before
        assert intent is not None and focus is not None and intent.component is not None
        self._same_device("the return")
        # Kept as sent before it is sent, as HOME and the kill are: a return
        # whose device is lost on the way was still attempted.
        self.return_sent = " ".join(
            app_ops.launch_command(intent.component, user=focus.user, categories=intent.categories)
        )
        self.sent.append(self.return_sent)
        self.launch = app_ops.launch_activity(
            self.serial,
            intent.component,
            user=focus.user,
            categories=intent.categories,
            timeout=RETURN_TIMEOUT_SECONDS,
        )
        if not self.launch.accepted:
            call = self.launch.call
            if not call.came_back:
                self._refuse(
                    f"am start gave no answer within {call.timeout:g} s, so whether Android "
                    "accepted the return is not known"
                )
            elif not self.launch.answered:
                self._refuse(
                    f"am start ended exit {call.returncode} with no Status or Error line, so "
                    "whether Android accepted the return is not known"
                )
            elif self.launch.android_accepted:
                self._refuse(
                    f"Android accepted the return (Status: ok), but am start ended exit "
                    f"{call.returncode}"
                )
            else:
                stderr = call.stderr.strip().splitlines()
                said = (
                    self.launch.error
                    or call.stdout.strip()
                    or (stderr[-1] if stderr else f"exit {call.returncode}, nothing said")
                )
            self._refuse(f"Android did not accept the return ({said})")

    def _back(self) -> None:
        before = self.focus_before
        assert before is not None
        started = time.monotonic()
        focus = self._own_window(
            read_focus(self.serial, timeout=self._left(started, WINDOW_WAIT_SECONDS)), started
        )
        # An app can hand the activity that came back on to another one (a
        # login, after process death) while the screen is dumped: the dump is
        # the activity's only when the focus reads the same on both sides of it.
        # The pids said are read with the focus each dump is checked against.
        for attempt in range(1, CAPTURE_ATTEMPTS + 1):
            self.focus_after = focus
            self.pids_after = read_processes(
                self.serial, self.package, timeout=self._left(started, WINDOW_WAIT_SECONDS)
            )
            if not self._comparable(focus, before):
                return
            # What came back is the focus's to say, the dump's success aside;
            # a focus that moves during the dump takes it back.
            self.came_back = "same_record" if focus.record == before.record else "same_activity"
            after = self._capture_after()
            again = read_focus(self.serial)
            if _same_focus(focus, again):
                break
            # The dump is dropped, and with it what was read for its focus.
            self.came_back = None
            self.pids_after = None
            self.focus_after = again
            if again.answer is Answer.UNKNOWN:
                self._unavailable(
                    "what is in front after the screen was captured could not be read "
                    f"({again.reason})"
                )
            if attempt == CAPTURE_ATTEMPTS:
                self._unavailable(
                    f"the focus moved from {_focus_said(focus)} to {_focus_said(again)} while "
                    f"the screen was captured, each of {CAPTURE_ATTEMPTS} times"
                )
            started = time.monotonic()
            focus = self._own_window(again, started)
        if not shows_package(after, self.package):
            self._unavailable(f"the dump after the return holds no node of {self.package}")
        assert self.screen_before is not None
        self.difference = compare(self.screen_before, after, self.package)

    def _own_window(self, focus: Focus, started: float) -> Focus:
        """``focus``, read again until the app's own window has it, at most the window wait.

        Not only its record: an overlay over it, or no window yet right after
        the launch, is waited out.
        """
        while not focus.shows(self.package):
            if time.monotonic() - started >= WINDOW_WAIT_SECONDS:
                break
            time.sleep(POLL_SECONDS)
            focus = read_focus(self.serial, timeout=self._left(started, WINDOW_WAIT_SECONDS))
        return focus

    def _capture_after(self) -> dict:
        try:
            return capture_hierarchy_dict(self.serial, timeout=CAPTURE_TIMEOUT_SECONDS)
        except adb_exec.DeviceError:
            raise
        except (HierarchyError, adb_exec.AdbError) as error:
            self._unavailable(f"the screen could not be captured after the return: {error}")

    def _comparable(self, focus: Focus, before: Focus) -> bool:
        """Whether the activity in front after the return is the one to compare.

        A different activity or instance is the answer itself (False, with
        ``came_back`` and why no difference); anything else in front is a refusal.
        """
        if focus.answer is Answer.UNKNOWN:
            self._unavailable(
                f"what is in front after the return could not be read ({focus.reason})"
            )
        if focus.answer is Answer.ABSENT:
            self._unavailable("no activity has the focus after the return")
        if focus.package != self.package:
            self._unavailable(f"{focus.component} is in front after the return, not {self.package}")
        if not focus.shows(self.package):
            self._unavailable(
                f"{_window_said(focus)} has the focus over {focus.component} (user "
                f"{focus.user}) after the return"
            )
        if focus.component != before.component:
            self.came_back = "different_activity"
            self.unavailable = (
                f"{focus.component} came back, not {before.component}: a different "
                "screen, so no difference is computed"
            )
            return False
        if (focus.task, focus.user) != (before.task, before.user):
            self.came_back = "different_instance"
            self.unavailable = (
                f"{focus.component} came back in task {focus.task} for user {focus.user}, not "
                f"task {before.task} for user {before.user}: another instance, so no "
                "difference is computed"
            )
            return False
        return True

    def _sendable(self, intent: TaskIntent | None) -> bool:
        return (
            intent is not None
            and intent.resendable
            and intent.component is not None
            and intent.component.partition("/")[0] == self.package
        )

    def _refuse(self, error: str) -> NoReturn:
        raise _Stopped(self.stage, error, _REMEDIES[self.stage])

    def _unavailable(self, why: str) -> NoReturn:
        self.unavailable = why
        raise _Stopped(CAPTURE, f"no difference: {why}", _REMEDIES[CAPTURE])

    # --- the answer -------------------------------------------------------------

    def to_json(self) -> dict:
        launch = self.launch
        intent = self.intent
        return {
            "package": self.package,
            "serial": self.serial,
            "stage": self.stage,
            "focus": {
                "before": _focus_json(self.focus_before),
                "after": _focus_json(self.focus_after),
            },
            "process": {
                "watched": self.record.pid if self.record else None,
                "before": list(self.pids_before),
                "disappeared": self.disappeared,
                "seconds": self.gone_seconds,
                "listed_after_kill": (
                    None if self.listed_after_kill is None else list(self.listed_after_kill)
                ),
                "after": list(self.pids_after.pids) if self.pids_after else None,
                "after_answer": str(self.pids_after.answer) if self.pids_after else None,
            },
            "stopped": {"state": self.stopped_state, "seconds": self.stopped_seconds},
            "route": {
                "task": intent.task if intent else None,
                # Only an intent the run would send is shown: one that can be
                # sent again (action, categories, flags and component, nothing
                # else) and names one of the package's own activities.
                "intent": intent.intent if self._sendable(intent) else None,
                "sent": self.return_sent,
                "status": launch.status if launch else None,
                "reported": launch.reported if launch else None,
                "brought_to_front": _brought_to_front(launch),
            },
            "came_back": self.came_back,
            "difference": self.difference.to_json() if self.difference else None,
            "difference_unavailable": self.unavailable,
            "sent": list(self.sent),
            "limits": list(LIMITS),
        }

    def lines(self, verbose: bool = False) -> list[str]:
        assert self.record is not None
        before = self.record.pid
        back = self._back_as()
        focus_before, focus_after = self.focus_before, self.focus_after
        assert focus_before is not None and focus_after is not None and self.intent is not None
        lines = [
            f"Process death of {self.package} on {self.serial}: pid {before} killed in the "
            f"background, {back}."
        ]
        route = f"Returned by task {self.intent.task}'s own intent ({_short(self.intent)})"
        if self.came_back == "different_activity":
            lines.append(
                f"{route}: {focus_after.component} came back, not {focus_before.component}."
            )
            lines.append("No difference: a different screen came back.")
            return lines
        if self.came_back == "different_instance":
            lines.append(
                f"{route}: {focus_after.component} came back in task {focus_after.task} for "
                f"user {focus_after.user}, not task {focus_before.task} for user "
                f"{focus_before.user}."
            )
            lines.append("No difference: another instance of the screen came back.")
            return lines
        record = "the same activity record" if self.came_back == "same_record" else "a new record"
        lines.append(f"{route}: {record} of {focus_after.component}.")
        difference = self.difference
        assert difference is not None
        counts = difference.counts
        shown = difference.changes[:6]
        if counts["changed"]:
            said = "; ".join(_change(m) for m in shown)
            rest = counts["changed"] - len(shown)
            more = f"; and {rest} more" if rest else ""
            lines.append(
                f"{counts['changed']} of {counts['matched']} controls changed: {said}{more}."
            )
        else:
            lines.append(f"None of the {counts['matched']} controls the dump shows changed.")
        extra = []
        if counts["added"] or counts["removed"]:
            extra.append(f"{counts['added']} added, {counts['removed']} removed")
        if counts["structure"]:
            extra.append(f"{counts['structure']} matched by structure (uncertain)")
        if counts["shared"]:
            extra.append(
                f"{counts['shared']} matched by an id two or more controls share (uncertain)"
            )
        if difference.truncated:
            past = " and ".join(f"{n} {name}" for name, n in difference.truncated.items())
            extra.append(f"{past} not listed")
        listed = (
            f"--json lists up to {screen_diff.MAX_CONTROLS} of each in screen order, changed ones "
            "picked first"
            if difference.truncated
            else "--json lists all"
        )
        said = "; ".join([*extra, f"what the dump does not show is not compared ({listed})"])
        lines.append(f"{said[0].upper()}{said[1:]}.")
        if verbose:
            for matched in difference.matched:
                lines.append(
                    f"  {_change(matched) if matched.changed else matched.key + ' unchanged'}"
                )
        return lines

    def _back_as(self) -> str:
        """The pid the app came back as, when pidof leaves no doubt; what it said otherwise.

        pidof names every user's process of the name, so a pid is the app's
        only when it is the one listed and not one that outlived the kill.
        """
        after = self.pids_after
        if after is None or after.answer is not Answer.PRESENT or not after.pids:
            return "no pid read after the return"
        if len(after.pids) == 1 and after.pids[0] not in (self.listed_after_kill or ()):
            return f"back as pid {after.pids[0]}"
        return f"pidof lists {' '.join(map(str, after.pids))} after the return"


_REMEDIES = {
    PRECONDITION: (
        "Bring PACKAGE's activity to the front, in its default-named process, then run again."
    ),
    HOME: "Check the device answers (`adb devices`), then run again.",
    STOP: "The app is in the background: bring it back by its launcher icon, then run again.",
    KILL: "The app is in the background and may still be running: bring it back by its launcher "
    "icon, then run again.",
    RETURN: "The process was killed; bring the app back by its launcher icon.",
    CAPTURE: "The process was killed and its task's intent sent; see what is on the screen "
    "with screen_mapper.py.",
}


def _processes_said(processes: Processes) -> str:
    call = processes.call
    if not call.came_back:
        return "no answer"
    stream = (call.stdout.strip() or call.stderr.strip() or "nothing")[:80]
    return f"exit {call.returncode}, {stream!r}"


_BROUGHT_TO_FRONT = "Warning: Activity not started, its current task has been brought to the front"


def _brought_to_front(launch: app_ops.LaunchResult | None) -> bool | None:
    """Whether am start said it brought the task to the front.

    Android writes that warning before the status, so a whole warning line is
    said whatever followed it; without one, None when Android's answer is not
    known.
    """
    if launch is None or not launch.call.came_back:
        return None
    if any(line.strip() == _BROUGHT_TO_FRONT for line in launch.call.stdout.splitlines()):
        return True
    return False if launch.answered else None


def _short(intent: TaskIntent) -> str:
    parts = [(intent.action or "").rsplit(".", 1)[-1]]
    parts += [category.rsplit(".", 1)[-1] for category in intent.categories]
    parts.append((intent.component or "").partition("/")[2])
    return ", ".join(part for part in parts if part)


def _value(control, name: str) -> str:
    if name == "text":
        if control.withheld:
            return "(withheld)"
        text = control.text or ""
        return repr(text if len(text) <= 40 else text[:37] + "...")
    value = getattr(control, name)
    return "unknown" if value is None else str(value).lower()


def _change(matched) -> str:
    parts = [
        f"{name} {_value(matched.before, name)} -> {_value(matched.after, name)}"
        for name in matched.changed
    ]
    return f"{matched.key} {', '.join(parts)}"


def _process_death(args: argparse.Namespace) -> int:
    serial = resolve_run_device(args.serial)
    run = ProcessDeath(serial, args.process_death)
    try:
        run.run()
    except _Stopped as stopped:
        details = run.to_json()
        details["stage"] = stopped.stage
        remedy = stopped.remedy.replace("PACKAGE", run.package)
        raise cli.Failure(
            f"process death, stage {stopped.stage}: {stopped}", remedy, details
        ) from None
    except adb_exec.DeviceError as error:
        if run.stage == PRECONDITION:
            raise
        details = run.to_json()
        raise cli.Failure(
            f"the device went during stage {run.stage} on {serial}: {error}",
            "Check the device is attached (`adb devices`); the app may be in the background.",
            details,
            exit_status=cli.exit_code_for(error),
        ) from error
    except adb_exec.AdbError as error:
        if run.stage == PRECONDITION:
            raise
        details = run.to_json()
        raise cli.Failure(
            f"process death, stage {run.stage}: adb failed: {error}",
            _REMEDIES[run.stage].replace("PACKAGE", run.package),
            details,
            exit_status=cli.exit_code_for(error),
        ) from error
    answer = {"success": True, **run.to_json()}
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        print("\n".join(run.lines(verbose=args.verbose)))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Main entry point."""
    parser = cli.parser(
        description="What an app shows after Android kills its process in the background",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # The app in front: send it home, kill its process, bring it back, compare the screen
  python3 "$SKILL_DIR/scripts/lifecycle.py" --process-death com.example.app

  # Each control, before and after, as JSON (up to 400 per list, changed ones picked first)
  python3 "$SKILL_DIR/scripts/lifecycle.py" --process-death com.example.app --json
""",
    )
    parser.add_argument(
        "--process-death",
        metavar="PACKAGE",
        type=_package,
        required=True,
        help="the package of the app in front; it is sent home, killed and returned to",
    )
    parser.add_argument(
        "--serial",
        help="device serial, exactly as `adb devices` prints it (default: the one ready emulator)",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="each control listed, changed or not"
    )
    parser.add_argument("--json", action="store_true", help="the whole answer as JSON")
    args = parser.parse_args(argv)
    with adb_exec.transport_scope():
        return _process_death(args)


if __name__ == "__main__":
    cli.run(main)
