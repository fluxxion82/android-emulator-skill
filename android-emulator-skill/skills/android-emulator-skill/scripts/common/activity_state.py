#!/usr/bin/env python3
"""What is in front, which activity records an app has, its process and a task's intent.

Four reads for one app on one device, each one bounded adb call, and each
answering :class:`Answer` ``PRESENT``, ``ABSENT`` or ``UNKNOWN``. "Unknown" is
the answer for every call that failed or came back in a shape these readers do
not know, and it is never folded into "absent": a ``grep`` that matched
nothing, a dump without its header and a ``pidof`` that wrote to stderr all
look like "nothing there" to a reader that only counts lines, and that is how
``get_current_activity`` can report no focus for a command that failed.
Packages and components are compared exactly by the caller; these readers
return them as the device printed them.

Ground truth, recorded on emulator-api33 and emulator-api35
(``tests/fixtures/recorded/``, the ``lifecycle_*`` and ``dumpsys_window_focus*``
sets):

- **The focus** is the two lines ``dumpsys window`` prints for the focused
  window and app, filtered on the device as every recording was:
  ``mCurrentFocus=Window{<id> u<user> <title>}`` (an activity's window is
  titled ``<package>/<class>``) or ``mCurrentFocus=null``, and
  ``mFocusedApp=ActivityRecord{<id> u<user> <component> t<task>}``. API 33
  prints a brace after the component (``.../.StateActivity} t17}``). Right
  after a Recents card's tap the window line said ``null`` while the app line
  named the activity.
- **The records**: ``dumpsys activity -p <package> activities`` lists each
  record under ``* Hist #<n>: ActivityRecord{...}``, top first, each below a
  ``* Task{...}`` header that is printed again for every record, then its
  ``processName=``, its
  ``app=ProcessRecord{<id> <pid>:<process>/<uid>}`` and its ``state=``. HOME
  moves the focus to the launcher while the record is still ``PAUSED``; it is
  ``STOPPED`` some polls later.
- **The process**: ``pidof <package>`` prints the pid and exits 0; with no
  process it exits 1 and both streams are empty, exactly as for a package
  that never ran. adb exits 1 for a device it cannot find too, but writes to
  stderr, so the status alone is not the answer, and an answer with anything
  on stderr is not read at all.
- **A task's base intent**: ``dumpsys activity recents`` lists each task as
  ``* Recent #<n>: Task{<id> #<task> ...}`` with an ``intent={...}`` line and a
  ``taskId=`` line. A task can also be named in ``mHiddenTasks=[...]``, which
  lists no intent. The intent line holds ``act=``, ``cat=[...]``, ``flg=`` and
  ``cmp=`` in the recordings; a field outside those is reported, not guessed
  at, and so is a ``cmp=`` that is not ``<package>/<class>`` or a ``cat=``
  outside brackets.

Every read takes the bound it may wait (``timeout``), so a caller polling
against its own deadline passes what is left of it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from . import adb_exec
from .app_ops import _CLASS_NAME, _PACKAGE_NAME, AdbCall
from .device_utils import quote_for_device_shell

# Every read here is quick: dumpsys of one section, or pidof.
READ_TIMEOUT_SECONDS = 15.0

# The focus lines, filtered on the device exactly as every recording was: the
# whole dump lists every window of every app. A grep that matches nothing
# exits 1 with nothing printed, which a booted device never answers, so that
# is "unknown", not "no focus".
FOCUS_COMMAND = "dumpsys window 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp'"

_ACTIVITIES_HEADER = "ACTIVITY MANAGER ACTIVITIES"
_RECENTS_HEADER = "ACTIVITY MANAGER RECENT TASKS"

_COMPONENT = r"[\w.$]+/[\w.$]+"
# A component as `am start -n` takes it, by the same names app_ops checks a launch's by.
_INTENT_COMPONENT = re.compile(rf"(?:{_PACKAGE_NAME.pattern})/(?:{_CLASS_NAME.pattern})")
_INTENT_CATEGORIES = re.compile(r"\[[\w.]+(?:,[\w.]+)*\]")
_FOCUS_LINE = re.compile(r"^\s*(mCurrentFocus|mFocusedApp)=(.*?)\s*$", re.MULTILINE)
_FOCUSED_APP = re.compile(rf"ActivityRecord\{{([0-9a-f]+) u(\d+) ({_COMPONENT})\}}? t(\d+)\}}")
_FOCUSED_WINDOW = re.compile(r"Window\{([0-9a-f]+) u(\d+) ([^}]*)\}")
_WINDOW_COMPONENT = re.compile(_COMPONENT)

_HIST = re.compile(
    rf"^\s*\* Hist +#\d+: ActivityRecord\{{([0-9a-f]+) u(\d+) ({_COMPONENT})\}}? t(\d+)\}}\s*$",
    re.MULTILINE,
)
# Where one record's block ends: the next record, or the next task.
_BLOCK_END = re.compile(r"^\s*\* (?:Hist|Task)", re.MULTILINE)
_PROCESS_NAME = re.compile(r"^\s+packageName=\S+ processName=(\S+)", re.MULTILINE)
_PROCESS_RECORD = re.compile(r"^\s+app=ProcessRecord\{[0-9a-f]+ (\d+):([^/\s]+)/", re.MULTILINE)
_STATE = re.compile(r"^\s+state=(\w+) ", re.MULTILINE)

_RECENT = re.compile(r"^  \* Recent #\d+: Task\{[0-9a-f]+ #(\d+) [^\n]*$", re.MULTILINE)
# A task's block ends at the next entry of any list, or at a blank line.
_RECENT_END = re.compile(r"^(?:  \* |\s*$)", re.MULTILINE)
_INTENT_LINE = re.compile(r"^\s+intent=\{(.*)\}\s*$", re.MULTILINE)
_TASK_ID_LINE = re.compile(r"^\s+taskId=(\d+) ", re.MULTILINE)
_INTENT_FIELD = re.compile(r"(?<!\S)(act|cat|flg|cmp)=(\[[^\]]*\]|\S+)")

MAIN_ACTION = "android.intent.action.MAIN"


class Answer(StrEnum):
    """What a read found: the thing, the known absence of it, or no answer."""

    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"


def _shell(*args: object, serial: str, timeout: float) -> AdbCall:
    """``adb -s <serial> shell <args>``, bounded; a timeout is an :class:`AdbCall` with no status.

    ``args`` reach the device's ``sh -c`` joined into one string, so each one
    that is not a literal is quoted at the call site.
    """
    try:
        result = adb_exec.run_adb("shell", serial, *args, timeout=timeout, check=False)
    except adb_exec.AdbTimeoutError as exc:
        command = adb_exec.build_command("shell", serial, *args)
        return AdbCall(command, None, timeout=timeout, error=exc)
    return AdbCall(result.command, result.returncode, result.stdout, result.stderr, timeout)


def _failed(call: AdbCall) -> str | None:
    """Why ``call`` is no answer at all, or None when it came back with exit 0."""
    if not call.came_back:
        return f"no answer within {call.timeout:g} s"
    if call.returncode != 0:
        stderr = call.stderr.strip().splitlines()
        said = f": {stderr[-1]}" if stderr else ""
        return f"exited {call.returncode}{said}"
    return None


# --- the focus -----------------------------------------------------------------


@dataclass(frozen=True)
class Focus:
    """The focused app and window, as ``dumpsys window`` named them.

    Attributes:
        call: The call, both streams and the status.
        answer: PRESENT (an app has the focus), ABSENT (``mFocusedApp=null``)
            or UNKNOWN.
        reason: Why the answer is UNKNOWN; empty otherwise.
        record: The focused activity record's id.
        user: The user the record runs as.
        component: The record's component, as printed (``pkg/.Name``).
        task: The id of the task the record is in.
        window: The focused window's title, or None for ``mCurrentFocus=null``.
        window_user: The user the focused window is shown for, or None.
        window_id: The focused window's own id (``Window{<id> ...}``), or None:
            a window made again for the same activity has the same title and
            another id.
    """

    call: AdbCall
    answer: Answer
    reason: str = ""
    record: str | None = None
    user: int | None = None
    component: str | None = None
    task: int | None = None
    window: str | None = None
    window_user: int | None = None
    window_id: str | None = None

    @property
    def package(self) -> str | None:
        """The focused record's package, or None."""
        return self.component.partition("/")[0] if self.component else None

    @property
    def window_package(self) -> str | None:
        """The package of the focused window when it is an activity's (``pkg/class``)."""
        if self.window is None or not _WINDOW_COMPONENT.fullmatch(self.window):
            return None
        return self.window.partition("/")[0]

    def shows(self, package: str) -> bool:
        """Whether ``package``'s activity has the focus with its own window, for the same user.

        The window is the activity's own when its title names the same
        component: the record writes ``.Class`` where the window writes the
        whole class, so both are compared written out.
        """
        return (
            self.answer is Answer.PRESENT
            and self.package == package
            and self.component is not None
            and self.window is not None
            and self.window_user == self.user
            and _written_out(self.window) == _written_out(self.component)
        )


def _written_out(component: str) -> str:
    """``pkg/.Class`` as ``pkg/pkg.Class``; any other name as it is."""
    package, slash, name = component.partition("/")
    return f"{package}/{package}{name}" if slash and name.startswith(".") else component


def parse_focus(call: AdbCall) -> Focus:
    """Read the two focus lines; anything but exactly one of each is UNKNOWN."""
    failed = _failed(call)
    if failed is not None:
        # grep ends 1 saying nothing when no line matches; anything said is adb's.
        silent = not call.stdout.strip() and not call.stderr.strip()
        reason = (
            "no focus lines (grep matched nothing)" if call.returncode == 1 and silent else failed
        )
        return Focus(call, Answer.UNKNOWN, reason)
    lines: dict[str, list[str]] = {"mFocusedApp": [], "mCurrentFocus": []}
    for match in _FOCUS_LINE.finditer(call.stdout):
        lines[match.group(1)].append(match.group(2))
    if not lines["mFocusedApp"] and not lines["mCurrentFocus"]:
        return Focus(call, Answer.UNKNOWN, "no focus lines in the answer")
    for name, found in lines.items():
        if len(found) != 1:
            return Focus(call, Answer.UNKNOWN, f"{len(found)} {name} lines, not one")
    (window_line,) = lines["mCurrentFocus"]
    (app_line,) = lines["mFocusedApp"]
    window, window_user, window_id = None, None, None
    if window_line != "null":
        shown = _FOCUSED_WINDOW.fullmatch(window_line)
        if shown is None:
            return Focus(call, Answer.UNKNOWN, f"mCurrentFocus={window_line!r} is not a window")
        window_id, window_user, window = shown.group(1), int(shown.group(2)), shown.group(3)
    if app_line == "null":
        return Focus(
            call, Answer.ABSENT, window=window, window_user=window_user, window_id=window_id
        )
    app = _FOCUSED_APP.fullmatch(app_line)
    if app is None:
        return Focus(call, Answer.UNKNOWN, f"mFocusedApp={app_line!r} is not an activity record")
    return Focus(
        call,
        Answer.PRESENT,
        record=app.group(1),
        user=int(app.group(2)),
        component=app.group(3),
        task=int(app.group(4)),
        window=window,
        window_user=window_user,
        window_id=window_id,
    )


def read_focus(serial: str, timeout: float = READ_TIMEOUT_SECONDS) -> Focus:
    """The focused app and window on ``serial``."""
    return parse_focus(_shell(FOCUS_COMMAND, serial=serial, timeout=timeout))


# --- the activity records ----------------------------------------------------


@dataclass(frozen=True)
class ActivityRecord:
    """One activity record, as ``dumpsys activity ... activities`` lists it first.

    Attributes:
        id: The record's id, as the focus line prints it.
        user: The user it runs as.
        component: Its component, as printed.
        task: The id of its task.
        state: Its ``state=`` (``RESUMED``, ``PAUSED``, ``STOPPED`` ...), or None.
        process_name: Its ``processName=``, or None.
        pid: The pid of the process it is in, or None when no ProcessRecord is named.
        process_record_name: The process name its ``app=ProcessRecord{...}`` gives, or None.
    """

    id: str
    user: int
    component: str
    task: int
    state: str | None
    process_name: str | None
    pid: int | None
    process_record_name: str | None = None


@dataclass(frozen=True)
class Records:
    """A package's activity records.

    Attributes:
        call: The call.
        answer: PRESENT when the dump was read (whatever it lists), UNKNOWN otherwise.
        reason: Why the answer is UNKNOWN.
        records: Each record, top first, as the dump lists it.
    """

    call: AdbCall
    answer: Answer
    reason: str = ""
    records: tuple[ActivityRecord, ...] = ()

    def find(self, record_id: str | None) -> ActivityRecord | None:
        """The record with ``record_id``, or None (absent from a read dump, or no dump)."""
        for record in self.records:
            if record.id == record_id:
                return record
        return None


def parse_records(call: AdbCall) -> Records:
    """Read every activity record and its state, process name and pid."""
    failed = _failed(call)
    if failed is not None:
        return Records(call, Answer.UNKNOWN, failed)
    if not call.stdout.lstrip().startswith(_ACTIVITIES_HEADER):
        return Records(call, Answer.UNKNOWN, f"no {_ACTIVITIES_HEADER} header")
    found: dict[str, ActivityRecord] = {}
    for match in _HIST.finditer(call.stdout):
        record_id = match.group(1)
        if record_id in found:
            continue
        end = _BLOCK_END.search(call.stdout, match.end())
        block = call.stdout[match.end() : end.start() if end else len(call.stdout)]
        name = _PROCESS_NAME.search(block)
        process = _PROCESS_RECORD.search(block)
        state = _STATE.search(block)
        found[record_id] = ActivityRecord(
            id=record_id,
            user=int(match.group(2)),
            component=match.group(3),
            task=int(match.group(4)),
            state=state.group(1) if state else None,
            process_name=name.group(1) if name else None,
            pid=int(process.group(1)) if process else None,
            process_record_name=process.group(2) if process else None,
        )
    return Records(call, Answer.PRESENT, records=tuple(found.values()))


def read_records(serial: str, package: str, timeout: float = READ_TIMEOUT_SECONDS) -> Records:
    """``package``'s activity records on ``serial``."""
    return parse_records(
        _shell(
            "dumpsys",
            "activity",
            "-p",
            quote_for_device_shell(package),
            "activities",
            serial=serial,
            timeout=timeout,
        )
    )


# --- the process ---------------------------------------------------------------


@dataclass(frozen=True)
class Processes:
    """The pids of the processes named exactly as the package (its default-named process).

    Attributes:
        call: The call.
        answer: PRESENT (exit 0, pids listed, stderr empty), ABSENT (exit 1, both
            streams empty) or UNKNOWN.
        pids: The pids, as listed.
    """

    call: AdbCall
    answer: Answer
    pids: tuple[int, ...] = ()


def parse_processes(call: AdbCall) -> Processes:
    """``pidof``'s answer: pids, no process, or unknown."""
    if not call.came_back:
        return Processes(call, Answer.UNKNOWN)
    if call.returncode == 1 and not call.stdout.strip() and not call.stderr.strip():
        return Processes(call, Answer.ABSENT)
    words = call.stdout.split()
    if call.stderr.strip():
        return Processes(call, Answer.UNKNOWN)
    if call.returncode == 0 and words and all(word.isdigit() for word in words):
        return Processes(call, Answer.PRESENT, tuple(int(word) for word in words))
    return Processes(call, Answer.UNKNOWN)


def read_processes(serial: str, package: str, timeout: float = READ_TIMEOUT_SECONDS) -> Processes:
    """The pids of ``package``'s default-named process on ``serial``."""
    return parse_processes(
        _shell("pidof", quote_for_device_shell(package), serial=serial, timeout=timeout)
    )


# --- a task's base intent -------------------------------------------------------


@dataclass(frozen=True)
class TaskIntent:
    """The intent a task was started with, as ``dumpsys activity recents`` lists it.

    Attributes:
        call: The call.
        answer: PRESENT (the task is listed with an intent), ABSENT (no task
            with that id is listed) or UNKNOWN.
        reason: Why the answer is UNKNOWN.
        task: The task id asked about.
        intent: The intent line's text inside its braces.
        action: Its ``act=``.
        categories: Its ``cat=[...]``, in order.
        component: Its ``cmp=`` when that is ``<package>/<class>``.
        unsupported: The name of every field of the line other than ``act``,
            ``cat``, ``flg`` and ``cmp`` (``dat``, ``(has extras)``), never its
            value: a deep link's data can carry a token.
        malformed: The name of a ``cmp=`` or ``cat=`` in a shape these do not
            read (``cmp``, ``cat``), never its value.
    """

    call: AdbCall
    answer: Answer
    task: int | None
    reason: str = ""
    intent: str | None = None
    action: str | None = None
    categories: tuple[str, ...] = ()
    component: str | None = None
    unsupported: tuple[str, ...] = ()
    malformed: tuple[str, ...] = ()

    @property
    def why_not_resendable(self) -> str | None:
        """Why ``am start -a MAIN [-c ...] -n <component>`` is not this intent, or None.

        Intent matching compares the action, the categories, the component,
        the data, the type, the package and the identifier; the flags are not
        compared. The launch sends the first three and nothing else, so any
        other field makes it a different intent.
        """
        if self.answer is not Answer.PRESENT:
            return self.reason or "no intent was read"
        if self.malformed:
            verb = "is" if len(self.malformed) == 1 else "are"
            return f"its {' and '.join(self.malformed)} {verb} in a shape this does not read"
        if self.action is None:
            return "it names no action"
        if self.action != MAIN_ACTION:
            return f"its action is not {MAIN_ACTION}"
        if self.component is None:
            return "it names no component"
        if self.unsupported:
            return f"its fields {', '.join(self.unsupported)} are not sent again"
        return None

    @property
    def resendable(self) -> bool:
        """Whether ``am start -a MAIN [-c ...] -n <component>`` is this intent."""
        return self.why_not_resendable is None


_UNNAMED_PART = "a part that names no field"

# The fields Android's Intent.toShortString prints, and its two annotations:
# a part is named only as one of these. A value can hold a space, and what
# follows it can look like `word=` (a padded token, say), so a name read from
# the text itself could be part of a value.
_INTENT_FIELD_NAMES = frozenset(
    {"act", "cat", "dat", "typ", "id", "flg", "xflg", "pkg", "cmp", "bnds", "sel", "clip"}
)
_INTENT_ANNOTATIONS = frozenset({"(has clip)", "(has extras)"})


def _field_name(part: str) -> str:
    """What one unread part of an intent line is called, with none of its value."""
    name, equals, _value = part.partition("=")
    if equals and name in _INTENT_FIELD_NAMES:
        return name
    if part in _INTENT_ANNOTATIONS:
        return part
    return _UNNAMED_PART


def _intent_fields(text: str) -> tuple[dict[str, str], list[str]]:
    """The intent line's ``act``, ``cat``, ``flg`` and ``cmp``, and every other field's name.

    A field counts only where a word starts, so a ``cmp=`` inside another
    field's value is that field's; a known field printed twice is unsupported
    the second time. The others are named (:func:`_field_name`), each once,
    and never quoted.
    """
    fields: dict[str, str] = {}

    def take(match: re.Match[str]) -> str:
        if match.group(1) in fields:
            return match.group(0)
        fields[match.group(1)] = match.group(2)
        return " "

    rest = _INTENT_FIELD.sub(take, text)
    names = [_field_name(part) for part in re.findall(r"\([^)]*\)|\S+", rest)]
    return fields, list(dict.fromkeys(names))


def parse_task_intent(call: AdbCall, task: int | None) -> TaskIntent:
    """The base intent of task ``task``, read from its own entry under ``Recent tasks``."""
    failed = _failed(call)
    if failed is not None:
        return TaskIntent(call, Answer.UNKNOWN, task, failed)
    if not call.stdout.lstrip().startswith(_RECENTS_HEADER):
        return TaskIntent(call, Answer.UNKNOWN, task, f"no {_RECENTS_HEADER} header")
    entries = [match for match in _RECENT.finditer(call.stdout) if int(match.group(1)) == task]
    if not entries:
        return TaskIntent(call, Answer.ABSENT, task)
    if len(entries) > 1:
        return TaskIntent(
            call, Answer.UNKNOWN, task, f"task #{task} is listed {len(entries)} times"
        )
    (entry,) = entries
    end = _RECENT_END.search(call.stdout, entry.end() + 1)
    block = call.stdout[entry.end() : end.start() if end else len(call.stdout)]
    listed = _TASK_ID_LINE.search(block)
    if listed is None or int(listed.group(1)) != task:
        shown = f"taskId={listed.group(1)}" if listed else "no taskId= line"
        return TaskIntent(call, Answer.UNKNOWN, task, f"task #{task}'s entry says {shown}")
    line = _INTENT_LINE.search(block)
    if line is None:
        return TaskIntent(call, Answer.UNKNOWN, task, f"task #{task}'s entry has no intent= line")
    fields, unsupported = _intent_fields(line.group(1))
    malformed = []
    component = fields.get("cmp")
    if component is not None and not _INTENT_COMPONENT.fullmatch(component):
        malformed.append("cmp")
        component = None
    categories = fields.get("cat")
    if categories is not None and not _INTENT_CATEGORIES.fullmatch(categories):
        malformed.append("cat")
        categories = None
    return TaskIntent(
        call,
        Answer.PRESENT,
        task,
        intent=line.group(1),
        action=fields.get("act"),
        categories=tuple(categories[1:-1].split(",")) if categories else (),
        component=component,
        unsupported=tuple(unsupported),
        malformed=tuple(malformed),
    )


def read_task_intent(
    serial: str, task: int | None, timeout: float = READ_TIMEOUT_SECONDS
) -> TaskIntent:
    """Task ``task``'s base intent on ``serial``."""
    return parse_task_intent(
        _shell("dumpsys", "activity", "recents", serial=serial, timeout=timeout), task
    )


__all__ = [
    "FOCUS_COMMAND",
    "MAIN_ACTION",
    "READ_TIMEOUT_SECONDS",
    "ActivityRecord",
    "Answer",
    "Focus",
    "Processes",
    "Records",
    "TaskIntent",
    "parse_focus",
    "parse_processes",
    "parse_records",
    "parse_task_intent",
    "read_focus",
    "read_processes",
    "read_records",
    "read_task_intent",
]
