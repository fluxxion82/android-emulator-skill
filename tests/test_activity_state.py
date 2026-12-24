"""The checked readers `lifecycle.py --process-death` stands on, read against recordings.

Each reader answers present, absent or unknown, and never turns a call that
failed into an answer: a ``grep`` that matched nothing, a dump without its
header, a ``pidof`` that wrote to stderr and a call that timed out are all
"unknown". Every adb answer here is a recording from
``tests/fixtures/recorded/emulator-api3{3,5}/``, replayed with its recorded
exit status, or one line of one changed in the test.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import RECORDED_ROOT, RecordedFixtures

from common import activity_state
from common.activity_state import Answer
from common.app_ops import AdbCall

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
STATE = f"{PACKAGE}/.StateActivity"
DEFAULT = f"{PACKAGE}/.DefaultActivity"
LAUNCHER = "com.google.android.apps.nexuslauncher"
MAIN = "android.intent.action.MAIN"
LAUNCHER_CATEGORY = "android.intent.category.LAUNCHER"


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _text(profile: str, name: str) -> str:
    return _profile(profile).text(name)


def _call(stdout: str, returncode: int | None = 0, stderr: str = "") -> AdbCall:
    return AdbCall(["adb", "shell"], returncode, stdout, stderr, 10.0)


def _replayed(profile: str, name: str) -> AdbCall:
    """``name`` as its run left it: stdout and its recorded exit status.

    The oldest focus recordings kept no exit status. They are a device-side
    ``grep``, which exits 0 exactly when it printed a line, so theirs is read
    off what they hold.
    """
    entry, text = _entry(profile, name), _text(profile, name)
    return _call(text, entry.get("exit_status", 0 if text else 1))


def _focus_fixtures(profile: str) -> list[str]:
    names = [e["name"] for e in _profile(profile).manifest["fixtures"]]
    return [n for n in names if n.startswith(("dumpsys_window_focus", "lifecycle_focus_"))]


# --- The focus -----------------------------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_the_focus_names_the_record_its_task_and_its_window(profile):
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_before"))
    line = _text(profile, "lifecycle_focus_before")

    assert focus.answer is Answer.PRESENT
    assert focus.record == _entry(profile, "lifecycle_focus_before")["focused_record"]
    assert focus.component == STATE
    assert focus.package == PACKAGE
    assert focus.user == 0
    assert f" t{focus.task}}}" in line
    assert focus.window == f"{PACKAGE}/{PACKAGE}.StateActivity"
    assert focus.window_package == PACKAGE


@pytest.mark.parametrize("profile", PROFILES)
def test_every_recorded_focus_reads_as_the_record_its_line_names(profile):
    names = _focus_fixtures(profile)
    assert len(names) >= 6, names

    for name in names:
        focus = activity_state.parse_focus(_replayed(profile, name))
        (record,) = re.findall(r"mFocusedApp=ActivityRecord\{([0-9a-f]+) ", _text(profile, name))
        assert (focus.answer, focus.record) == (Answer.PRESENT, record), name


@pytest.mark.parametrize("profile", PROFILES)
def test_after_home_the_focus_is_the_launcher_s(profile):
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_after_home"))

    assert focus.answer is Answer.PRESENT
    assert focus.package == LAUNCHER
    assert focus.window_package == LAUNCHER


def test_an_exit_1_that_said_something_is_not_a_grep_that_matched_nothing():
    """grep ends 1 saying nothing when no line matches; adb's own failure at exit 1 says
    why on stderr (`error: closed`), and that is the reason given."""
    said = activity_state.parse_focus(AdbCall(["adb"], 1, "", "error: closed", 10.0))
    silent = activity_state.parse_focus(AdbCall(["adb"], 1, "", "", 10.0))

    assert said.answer is Answer.UNKNOWN and silent.answer is Answer.UNKNOWN
    assert "grep" not in said.reason and "error: closed" in said.reason, said.reason
    assert "grep matched nothing" in silent.reason


@pytest.mark.parametrize("profile", PROFILES)
def test_the_window_s_user_is_read_and_held_against_the_app_s(profile):
    call = _replayed(profile, "lifecycle_focus_before")
    other = re.sub(r"(mCurrentFocus=Window\{\w+ )u0 ", r"\1u10 ", call.stdout)
    assert other != call.stdout

    focus = activity_state.parse_focus(call)
    elsewhere = activity_state.parse_focus(_call(other))

    assert (focus.window_user, focus.shows(PACKAGE)) == (0, True)
    assert (elsewhere.window_user, elsewhere.window_package) == (10, PACKAGE)
    assert not elsewhere.shows(PACKAGE)
    assert not focus.shows("com.example")


@pytest.mark.parametrize("profile", PROFILES)
def test_a_window_of_another_activity_of_the_package_is_not_shown(profile):
    call = _replayed(profile, "lifecycle_focus_before")
    whole = PACKAGE + DEFAULT.partition("/")[2]
    window = r"(Focus=Window\{\w+ u0 [\w.]+/)[\w.]+"
    other = re.sub(window, r"\g<1>" + whole, call.stdout)
    assert other != call.stdout

    focus = activity_state.parse_focus(_call(other))

    assert focus.window_package == PACKAGE
    assert not focus.shows(PACKAGE)


@pytest.mark.parametrize("profile", PROFILES)
def test_every_recorded_focus_with_a_window_shows_its_own_activity(profile):
    """The window is named by the whole class, the record often by `.Class`: one component.

    Which recordings have both is read off their text, not the parser under test.
    """
    names = sorted(
        path.stem
        for path in (Path(__file__).parent / "fixtures" / "recorded" / profile).glob("*.txt")
        if path.stem.startswith(("lifecycle_focus_", "dumpsys_window_focus"))
    )
    both = [
        name
        for name in names
        if "mCurrentFocus=Window{" in (text := _text(profile, name))
        and "mFocusedApp=ActivityRecord{" in text
    ]
    assert len(both) >= 3, names
    for name in both:
        focus = activity_state.parse_focus(_replayed(profile, name))
        assert focus.answer is Answer.PRESENT and focus.window is not None, (name, focus.reason)
        assert focus.shows(focus.package), (name, focus.component, focus.window)


def test_a_focused_app_without_a_focused_window_keeps_the_app():
    """Right after a Recents card's tap the window line said null (API 35)."""
    call = _replayed("emulator-api35", "lifecycle_focus_after_recents_return")
    assert "mCurrentFocus=null" in call.stdout

    focus = activity_state.parse_focus(call)

    assert (focus.answer, focus.component) == (Answer.PRESENT, STATE)
    assert (focus.window, focus.window_package) == (None, None)


def test_a_null_focused_app_is_absent():
    recorded = _text("emulator-api35", "lifecycle_focus_before")
    none = re.sub(r"mFocusedApp=.*", "mFocusedApp=null", recorded)
    assert none != recorded

    focus = activity_state.parse_focus(_call(none))

    assert focus.answer is Answer.ABSENT
    assert focus.component is None


def test_a_window_that_is_not_an_activity_has_no_package():
    recorded = _text("emulator-api35", "lifecycle_focus_before")
    shade = re.sub(r"(mCurrentFocus=Window\{\w+ u0 )[^}]*", r"\1NotificationShade", recorded)
    assert shade != recorded

    focus = activity_state.parse_focus(_call(shade))

    assert focus.window == "NotificationShade"
    assert focus.window_package is None


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "why"),
    [
        (1, "", "", "no focus lines"),
        (None, "", "", "no answer"),
        (0, "", "", "no focus lines"),
        (255, "", "error: closed", "exited 255"),
    ],
    ids=["grep-found-nothing", "timed-out", "empty", "adb-failed"],
)
def test_a_focus_read_that_failed_is_unknown_not_absent(returncode, stdout, stderr, why):
    focus = activity_state.parse_focus(_call(stdout, returncode, stderr))

    assert focus.answer is Answer.UNKNOWN
    assert why in focus.reason


@pytest.mark.parametrize("profile", PROFILES)
def test_two_focused_apps_are_unknown(profile):
    """One display, one pair of lines, in every recording; two is a dump this does not read."""
    recorded = _text(profile, "lifecycle_focus_before")

    focus = activity_state.parse_focus(_call(recorded + recorded))

    assert focus.answer is Answer.UNKNOWN
    assert "2 mFocusedApp lines" in focus.reason


def test_a_focused_app_line_in_another_shape_is_unknown():
    recorded = _text("emulator-api35", "lifecycle_focus_before")
    changed = recorded.replace("ActivityRecord{", "ActivityRecord[")
    assert changed != recorded

    focus = activity_state.parse_focus(_call(changed))

    assert focus.answer is Answer.UNKNOWN
    assert "mFocusedApp=" in focus.reason


def test_the_focus_is_read_as_the_recordings_were():
    assert activity_state.FOCUS_COMMAND == (
        "dumpsys window 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp'"
    )


# --- The activity records ------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "state"),
    [
        ("lifecycle_activities_resumed", "RESUMED"),
        ("lifecycle_activities_paused", "PAUSED"),
        ("lifecycle_activities_stopped", "STOPPED"),
    ],
)
@pytest.mark.parametrize("profile", PROFILES)
def test_the_focused_record_is_read_with_its_state_and_process(profile, name, state):
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_before"))
    records = activity_state.parse_records(_replayed(profile, name))
    pid = int(_entry(profile, "lifecycle_pidof_gone")["pid_before"])

    record = records.find(focus.record)

    assert records.answer is Answer.PRESENT
    assert record is not None
    assert (record.component, record.task, record.user) == (STATE, focus.task, 0)
    assert record.state == state
    assert (record.process_name, record.pid) == (PACKAGE, pid)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_record_s_process_record_names_the_process_it_is_in(profile):
    call = _replayed(profile, "lifecycle_activities_resumed")
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_before"))
    elsewhere = re.sub(r"(ProcessRecord\{\w+ \d+:[\w.]+)/", r"\1:remote/", call.stdout)
    assert elsewhere != call.stdout

    record = activity_state.parse_records(call).find(focus.record)
    moved = activity_state.parse_records(_call(elsewhere)).find(focus.record)

    assert record.process_record_name == PACKAGE
    assert (moved.process_name, moved.process_record_name) == (PACKAGE, f"{PACKAGE}:remote")


@pytest.mark.parametrize("profile", PROFILES)
def test_the_records_are_read_top_first_though_their_task_header_repeats(profile):
    call = _replayed(profile, "lifecycle_activities_stopped")
    headers = re.findall(r"^  \* Task\{(\w+) #", call.stdout, re.MULTILINE)
    assert len(headers) == 2 and len(set(headers)) == 1

    records = activity_state.parse_records(call)

    assert [record.component for record in records.records] == [STATE, DEFAULT]
    assert len({record.task for record in records.records}) == 1


@pytest.mark.parametrize("profile", PROFILES)
def test_a_record_the_dump_does_not_list_is_absent_from_a_known_dump(profile):
    records = activity_state.parse_records(_replayed(profile, "lifecycle_activities_stopped"))

    assert records.answer is Answer.PRESENT
    assert records.find("feedface") is None


@pytest.mark.parametrize(
    ("returncode", "header", "why"),
    [(1, True, "exited 1"), (None, True, "no answer"), (0, False, "no ACTIVITY MANAGER")],
    ids=["failed", "timed-out", "no-header"],
)
def test_an_activities_read_that_failed_is_unknown(returncode, header, why):
    recorded = _text("emulator-api35", "lifecycle_activities_stopped")
    stdout = recorded if header else recorded.split("\n", 1)[1]

    records = activity_state.parse_records(_call(stdout, returncode))

    assert records.answer is Answer.UNKNOWN
    assert why in records.reason
    assert records.find(re.search(r"ActivityRecord\{(\w+)", recorded).group(1)) is None


# --- The process ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["lifecycle_pidof_gone", "pidof_not_running"])
@pytest.mark.parametrize("profile", PROFILES)
def test_no_process_is_exit_1_with_both_streams_empty(profile, name):
    processes = activity_state.parse_processes(_replayed(profile, name))

    assert processes.answer is Answer.ABSENT
    assert processes.pids == ()


@pytest.mark.parametrize("profile", PROFILES)
def test_a_running_process_is_its_pid(profile):
    alive = _entry(profile, "lifecycle_activities_stopped")["pidof_when_stopped"]

    processes = activity_state.parse_processes(
        _call(alive["stdout"] + "\n", alive["exit"], alive["stderr"])
    )

    assert processes.answer is Answer.PRESENT
    assert processes.pids == (int(alive["stdout"]),)


@pytest.mark.parametrize("profile", PROFILES)
def test_exit_1_that_wrote_to_stderr_is_unknown_not_gone(profile):
    """adb exits 1 for a device it cannot find too, and says so on stderr."""
    failed = _entry(profile, "adb_device_not_found")
    assert (failed["exit_status"], failed["stream"]) == (1, "stderr")

    processes = activity_state.parse_processes(
        _call("", failed["exit_status"], _text(profile, "adb_device_not_found"))
    )

    assert processes.answer is Answer.UNKNOWN


@pytest.mark.parametrize("profile", PROFILES)
def test_pids_with_anything_on_stderr_are_unknown(profile):
    alive = _entry(profile, "lifecycle_activities_stopped")["pidof_when_stopped"]
    warned = _text(profile, "adb_device_not_found")

    processes = activity_state.parse_processes(_call(alive["stdout"] + "\n", 0, warned))

    assert processes.answer is Answer.UNKNOWN
    assert processes.pids == ()


@pytest.mark.parametrize(
    ("returncode", "stdout"),
    [(None, ""), (0, ""), (0, "9953 not-a-pid"), (2, "")],
    ids=["timed-out", "exit-0-empty", "not-a-pid", "exit-2"],
)
def test_any_other_pidof_answer_is_unknown(returncode, stdout):
    processes = activity_state.parse_processes(_call(stdout, returncode))

    assert processes.answer is Answer.UNKNOWN
    assert processes.pids == ()


# --- The task's base intent ----------------------------------------------------


VIEW = "android.intent.action.VIEW"


def _task_line(recents: str) -> str:
    """The scaffold task's ``intent={...}`` line, as recorded: one line, changed in a test."""
    (line,) = re.findall(rf"intent=\{{act=[^}}\n]* cmp={re.escape(DEFAULT)}\}}", recents)
    return line


@pytest.mark.parametrize(
    ("focus_name", "recents_name", "categories"),
    [
        ("lifecycle_focus_before", "lifecycle_recents_launcher_task", (LAUNCHER_CATEGORY,)),
        (
            "lifecycle_focus_after_return_same_intent",
            "lifecycle_recents_task_without_category",
            (),
        ),
    ],
    ids=["started-by-the-launcher-s-intent", "started-without-the-category"],
)
@pytest.mark.parametrize("profile", PROFILES)
def test_the_task_s_base_intent_is_read_by_the_focused_task_s_id(
    profile, focus_name, recents_name, categories
):
    focus = activity_state.parse_focus(_replayed(profile, focus_name))

    intent = activity_state.parse_task_intent(_replayed(profile, recents_name), focus.task)

    assert intent.answer is Answer.PRESENT
    assert (intent.action, intent.categories, intent.component) == (MAIN, categories, DEFAULT)
    assert intent.unsupported == ()
    assert intent.resendable


@pytest.mark.parametrize("profile", PROFILES)
def test_a_task_a_launcher_s_icon_started_is_read_in_front_with_the_launcher_s_flags(profile):
    """A real launcher adds a flag `am start` does not; flags are not part of the match."""
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_after_launcher_icon"))
    recents = _replayed(profile, "lifecycle_recents_after_launcher_icon")

    intent = activity_state.parse_task_intent(recents, focus.task)

    assert intent.answer is Answer.PRESENT
    assert intent.intent == _entry(profile, "lifecycle_recents_after_launcher_icon")["task_intent"]
    assert "flg=0x10200000" in intent.intent
    assert (intent.action, intent.categories, intent.component) == (
        MAIN,
        (LAUNCHER_CATEGORY,),
        DEFAULT,
    )
    assert intent.resendable


@pytest.mark.parametrize("profile", PROFILES)
def test_right_after_a_launch_the_app_has_the_focus_before_its_window_does(profile):
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_after_launcher_icon"))

    assert (focus.answer, focus.component) == (Answer.PRESENT, DEFAULT)
    assert focus.window is None


@pytest.mark.parametrize("profile", PROFILES)
def test_a_task_only_named_hidden_or_absent_has_no_base_intent(profile):
    recents = _replayed(profile, "lifecycle_recents_launcher_task")
    hidden = re.findall(r"mHiddenTasks=\[Task\{\w+ #(\d+) ", recents.stdout)

    for task in [*map(int, hidden), 999999]:
        intent = activity_state.parse_task_intent(recents, task)
        assert intent.answer is Answer.ABSENT, task


def test_a_task_whose_task_id_line_disagrees_is_unknown():
    recents = _replayed("emulator-api35", "lifecycle_recents_launcher_task")
    changed = recents.stdout.replace("taskId=14 rootTaskId=14", "taskId=15 rootTaskId=14")
    assert changed != recents.stdout

    intent = activity_state.parse_task_intent(_call(changed), 14)

    assert intent.answer is Answer.UNKNOWN
    assert "taskId=" in intent.reason


@pytest.mark.parametrize(
    ("field", "added"),
    [
        ("dat", "dat=https://example.com/reset?token=s3cr3t"),
        ("typ", "typ=text/plain"),
        ("pkg", "pkg=com.example.other"),
        ("(has extras)", "(has extras)"),
    ],
)
def test_a_base_intent_with_a_field_this_does_not_send_is_not_resendable(field, added):
    """The field is named, never its value: a deep link's data can carry a token."""
    recents = _replayed("emulator-api35", "lifecycle_recents_launcher_task")
    line = _task_line(recents.stdout)
    changed = recents.stdout.replace(line, line.replace(" cmp=", " " + added + " cmp="))

    intent = activity_state.parse_task_intent(_call(changed), 14)

    assert intent.answer is Answer.PRESENT
    assert intent.unsupported == (field,)
    assert not intent.resendable
    value = added.partition("=")[2]
    if value:
        assert value not in intent.why_not_resendable
        assert value not in repr(intent.unsupported)


def test_a_part_of_an_intent_that_names_no_field_is_not_quoted():
    """What follows a space inside a value is no field of its own, and is not shown either."""
    intent = _changed_task(" cmp=", " dat=https://example.com/a b=c d s3cr3t cmp=")

    assert intent.unsupported == ("dat", "a part that names no field")
    assert "s3cr3t" not in intent.why_not_resendable


def test_a_value_shaped_like_a_field_after_a_space_is_no_field():
    """``dat=`` can hold a space, and what follows can look like ``word=``: not a name."""
    intent = _changed_task(" cmp=", " dat=content://example.com/Reset QWxhZA== cmp=")

    assert intent.unsupported == ("dat", "a part that names no field")
    assert "QWxhZA" not in intent.why_not_resendable
    assert "QWxhZA" not in repr(intent.unsupported)


def test_a_base_intent_whose_action_is_not_main_is_not_resendable():
    recents = _replayed("emulator-api35", "lifecycle_recents_launcher_task")
    line = _task_line(recents.stdout)
    changed = recents.stdout.replace(line, line.replace(MAIN, VIEW))

    intent = activity_state.parse_task_intent(_call(changed), 14)

    assert intent.action == "android.intent.action.VIEW"
    assert not intent.resendable


def _changed_task(old: str, new: str) -> activity_state.TaskIntent:
    recents = _replayed("emulator-api35", "lifecycle_recents_launcher_task")
    line = _task_line(recents.stdout)
    changed = recents.stdout.replace(line, line.replace(old, new))
    assert changed != recents.stdout
    return activity_state.parse_task_intent(_call(changed), 14)


@pytest.mark.parametrize("cmp", ["invalid", f"{PACKAGE}/.", f"{PACKAGE}/..Main", f"{PACKAGE}/1x"])
def test_a_component_that_is_not_package_slash_class_is_not_resendable(cmp):
    intent = _changed_task(f"cmp={DEFAULT}", f"cmp={cmp}")

    assert intent.component is None
    assert intent.malformed == ("cmp",)
    assert not intent.resendable
    assert "its cmp is in a shape" in intent.why_not_resendable
    assert cmp not in intent.why_not_resendable


def test_the_focused_window_s_own_id_is_kept():
    """A window made again for the same activity has the same title and another id."""
    call = _replayed("emulator-api35", "lifecycle_focus_before")
    (shown,) = re.findall(r"mCurrentFocus=Window\{(\w+) ", call.stdout)

    focus = activity_state.parse_focus(call)

    assert focus.window_id == shown


def test_a_category_outside_brackets_is_not_read_as_one():
    intent = _changed_task(f"cat=[{LAUNCHER_CATEGORY}]", f"cat={LAUNCHER_CATEGORY}")

    assert intent.categories == ()
    assert intent.malformed == ("cat",)
    assert not intent.resendable
    assert LAUNCHER_CATEGORY not in intent.why_not_resendable


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        (f" cmp={DEFAULT}", "", "names no component"),
        (MAIN, VIEW, f"its action is not {MAIN}"),
        (" cmp=", " dat=content://x cmp=", "its fields dat are not sent again"),
    ],
    ids=["no-component", "not-main", "unsupported"],
)
def test_why_an_intent_is_not_resendable_is_said_by_its_own_reason(old, new, said):
    intent = _changed_task(old, new)

    assert not intent.resendable
    assert said in intent.why_not_resendable


@pytest.mark.parametrize("profile", PROFILES)
def test_a_resendable_intent_has_no_reason_not_to_be(profile):
    focus = activity_state.parse_focus(_replayed(profile, "lifecycle_focus_before"))
    recents = _replayed(profile, "lifecycle_recents_launcher_task")

    intent = activity_state.parse_task_intent(recents, focus.task)

    assert intent.resendable and intent.why_not_resendable is None


@pytest.mark.parametrize(
    ("read", "args"),
    [
        (activity_state.read_focus, ()),
        (activity_state.read_records, (PACKAGE,)),
        (activity_state.read_processes, (PACKAGE,)),
        (activity_state.read_task_intent, (14,)),
    ],
    ids=["focus", "records", "processes", "task-intent"],
)
def test_every_read_takes_the_bound_it_is_given(monkeypatch, read, args):
    given = []

    def run_adb(*argv, timeout, check):
        given.append(timeout)
        raise activity_state.adb_exec.AdbTimeoutError("timed out")

    monkeypatch.setattr(activity_state.adb_exec, "run_adb", run_adb)

    answer = read("emulator-5560", *args, timeout=2.5)

    assert given == [2.5]
    assert answer.answer is Answer.UNKNOWN


@pytest.mark.parametrize(
    ("returncode", "header", "why"),
    [(1, True, "exited 1"), (None, True, "no answer"), (0, False, "no ACTIVITY MANAGER")],
    ids=["failed", "timed-out", "no-header"],
)
def test_a_recents_read_that_failed_is_unknown(returncode, header, why):
    recorded = _text("emulator-api35", "lifecycle_recents_launcher_task")
    stdout = recorded if header else recorded.split("\n", 1)[1]

    intent = activity_state.parse_task_intent(_call(stdout, returncode), 14)

    assert intent.answer is Answer.UNKNOWN
    assert why in intent.reason
    assert not intent.resendable
