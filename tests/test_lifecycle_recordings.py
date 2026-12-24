"""What `lifecycle.py --process-death` will read, as recorded before any of it is parsed.

v0.11.0's second feature sends an app home, kills its process the way the
system would, returns to it and reports what changed on screen. Its plan
records each tool's answer first (PR 3), on the scaffold's state screen: a
field held by `remember`, a field held by `rememberSaveable` and a checkbox
held by `remember`, opened above the launcher activity so that what comes back
is a retained back stack. No parser exists yet for any of this; these tests
state what the recordings show on API 33 and API 35 and pin the facts PR 6
rests on:

- `am kill` prints nothing and exits 0 whether or not it killed. Without root
  it removes the process once the activity is STOPPED; it does not while the
  activity is in front or only PAUSED. The focus has already left the app
  while it is PAUSED, so the focus lines are not the signal: the record's
  ``state=`` in `dumpsys activity -p <package> activities` is;
- a process that is gone is `pidof` exiting 1 with both streams empty;
- **the return route chosen is the task's base intent, sent again with
  `am start -W`.** For a task a launcher started, that is the launcher's
  intent: action MAIN, category LAUNCHER, the launcher component. It brings
  the same activity record back in a new process. The same action and
  component with and without the LAUNCHER category are two intents: either,
  sent to a task started with the other, opens a new launcher activity above
  the task instead. The one without the category is what
  app_launcher.py --launch sends. The category is the only thing the return
  commands varied;
- the Recents card brought back the same record and the same screen, in the
  conditions recorded: one task in Recents, the emulator's Pixel Launcher. It
  is not the route, because the card carries no resource id and no
  description on API 33.
"""

from __future__ import annotations

import re
import subprocess
import xml.etree.ElementTree as ET

import app_launcher
import pytest
import record_fixtures as recorder
from app_launcher import AppLauncher, parse_am_start
from conftest import RECORDED_ROOT, RecordedFixtures

from common.device_utils import parse_focused_activity

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
STATE = f"{PACKAGE}/.StateActivity"
DEFAULT = f"{PACKAGE}/.DefaultActivity"
LAUNCHER_CATEGORY = "android.intent.category.LAUNCHER"
BROUGHT_TO_FRONT = "Warning: Activity not started, its current task has been brought to the front"
CONTROLS = ("state_remember_field", "state_saveable_field", "state_remember_checkbox")

LIFECYCLE_FIXTURES = sorted(
    fixture.name for fixture in recorder.FIXTURES if fixture.name.startswith("lifecycle_")
)
FOCUS_FIXTURES = [name for name in LIFECYCLE_FIXTURES if name.startswith("lifecycle_focus_")]

# Every return recorded: the manifest entry that holds it, the key it is under,
# the fixture with what `am start -W` said, and the fixture with the focus after.
RETURNS = [
    (
        "lifecycle_am_kill_backgrounded",
        "return",
        "lifecycle_return_launcher_intent",
        "lifecycle_focus_after_launcher_return",
    ),
    (
        "lifecycle_return_without_category",
        "return",
        "lifecycle_return_without_category",
        "lifecycle_focus_after_return_without_category",
    ),
    (
        "lifecycle_recents_task_without_category",
        "return_same_intent",
        "lifecycle_return_same_intent_without_category",
        "lifecycle_focus_after_return_same_intent",
    ),
    (
        "lifecycle_recents_task_without_category",
        "return_launcher_intent",
        "lifecycle_return_launcher_intent_to_other_task",
        "lifecycle_focus_after_launcher_intent_to_other_task",
    ),
]


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _text(profile: str, name: str) -> str:
    recorded = _profile(profile)
    return recorded.text(name)


def _alive(pid: str) -> dict:
    return {"exit": 0, "stdout": pid, "stderr": ""}


def _nodes(profile: str, name: str) -> list[dict[str, str]]:
    return [dict(node.attrib) for node in ET.fromstring(_text(profile, name)).iter("node")]


def _controls(profile: str, name: str) -> dict[str, tuple[str, str]]:
    """Each state control's text and ``checked``, by resource id."""
    by_id = {node["resource-id"]: node for node in _nodes(profile, name)}
    return {control: (by_id[control]["text"], by_id[control]["checked"]) for control in CONTROLS}


def _task_ids(activities: str) -> set[str]:
    """The task id on every activity record line of a `dumpsys activity activities` dump."""
    return set(re.findall(r"\* Hist +#\d+: ActivityRecord\{\w+ u\d+ \S+ t(\d+)\}", activities))


def _full_name(component: str) -> str:
    """``pkg/.Name`` and ``pkg/pkg.Name`` as one spelling."""
    package, _, name = component.partition("/")
    return f"{package}/{package}{name}" if name.startswith(".") else component


# --- The set ----------------------------------------------------------------


def test_both_emulator_profiles_recorded_every_lifecycle_fixture():
    assert len(LIFECYCLE_FIXTURES) == 29
    for profile in PROFILES:
        recorded = {entry["name"] for entry in _profile(profile).manifest["fixtures"]}
        assert set(LIFECYCLE_FIXTURES) <= recorded, profile


# --- The state screen, opened above the launcher activity -------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_am_start_names_the_state_screen_though_the_intent_named_the_launcher_activity(profile):
    text = _text(profile, "lifecycle_am_start_state_screen")
    report = parse_am_start(text)

    assert f"cmp={DEFAULT} " in text.splitlines()[0]
    assert report["status"] == "ok"
    assert report["activity"] == STATE


@pytest.mark.parametrize("profile", PROFILES)
def test_the_state_screen_is_one_task_s_second_record_and_the_resumed_one(profile):
    records = recorder._activity_records(_text(profile, "lifecycle_activities_resumed"))
    focused = recorder._focused_app(_text(profile, "lifecycle_focus_before"))

    assert [(r["component"], r["state"]) for r in records] == [
        (STATE, "RESUMED"),
        (DEFAULT, "STOPPED"),
    ]
    assert focused == (records[0]["id"], STATE)
    assert len(_task_ids(_text(profile, "lifecycle_activities_resumed"))) == 1


@pytest.mark.parametrize("profile", PROFILES)
def test_before_the_kill_both_fields_hold_what_was_typed_and_the_checkbox_is_ticked(profile):
    assert _controls(profile, "lifecycle_state_screen_before") == {
        "state_remember_field": ("remembered", "false"),
        "state_saveable_field": ("saved", "false"),
        "state_remember_checkbox": ("", "true"),
    }


# --- am kill: silent, and only once the activity has stopped ----------------


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    "name",
    ["lifecycle_am_kill_foreground", "lifecycle_am_kill_paused", "lifecycle_am_kill_backgrounded"],
)
def test_am_kill_prints_nothing_and_exits_0_whether_or_not_it_killed(profile, name):
    entry = _entry(profile, name)

    assert _text(profile, name) == ""
    assert (entry["exit_status"], entry["stream"]) == (0, "empty")
    assert (entry["stdout_bytes"], entry["stderr_bytes"]) == (0, 0)


@pytest.mark.parametrize("profile", PROFILES)
def test_am_kill_leaves_an_app_that_is_in_front(profile):
    foreground = _entry(profile, "lifecycle_am_kill_foreground")

    assert foreground["pid_before"].isdigit()
    assert foreground["pidof_after"] == [_alive(foreground["pid_before"])] * 4


@pytest.mark.parametrize("profile", PROFILES)
def test_right_after_home_the_focus_is_the_launcher_s_and_the_activity_is_only_paused(profile):
    """The focus lines were read first, the dump after: PAUSED outlasted the focus change."""
    focused = parse_focused_activity(_text(profile, "lifecycle_focus_after_home"))
    paused = recorder._record_of(_text(profile, "lifecycle_activities_paused"), STATE)

    assert focused is not None and not focused.startswith(f"{PACKAGE}/")
    assert (paused["state"], paused["have_state"]) == ("PAUSED", "false")
    assert paused["id"] == recorder._focused_app(_text(profile, "lifecycle_focus_before"))[0]


@pytest.mark.parametrize("profile", PROFILES)
def test_am_kill_leaves_an_app_whose_activity_is_only_paused(profile):
    """A dump on each side of the kill says PAUSED; the pid was still there once stopped.

    Nothing was sent between HOME and the second dump but the kill, so the
    record was PAUSED while it was sent: after HOME its state only moves on.
    """
    kill = _entry(profile, "lifecycle_am_kill_paused")
    before, after = kill["record_before_kill"], kill["record_after_kill"]
    resumed, _component = recorder._focused_app(_text(profile, "lifecycle_focus_before"))
    pid = _entry(profile, "lifecycle_am_kill_foreground")["pid_before"]

    assert (before["id"], before["state"]) == (resumed, "PAUSED")
    assert (after["id"], after["state"]) == (resumed, "PAUSED")
    assert after == recorder._record_of(_text(profile, "lifecycle_activities_paused"), STATE)
    assert kill["pidof_when_stopped"] == _alive(pid)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_stop_is_the_record_s_state_and_its_saved_state_arrives_with_it(profile):
    stopped = recorder._record_of(_text(profile, "lifecycle_activities_stopped"), STATE)
    *earlier, last = _entry(profile, "lifecycle_activities_stopped")["polls"]

    assert (stopped["state"], stopped["have_state"]) == ("STOPPED", "true")
    assert last == {"state": "STOPPED", "have_state": "true", "oom_score_adj": "700"}
    assert all(poll["state"] in ("PAUSED", "STOPPING") for poll in earlier)


@pytest.mark.parametrize("profile", PROFILES)
def test_am_kill_removes_a_stopped_app_s_process_without_root(profile):
    kill = _entry(profile, "lifecycle_am_kill_backgrounded")["background_kill"]
    pid = kill["pid_before"]
    *earlier, last = kill["pidof_after"]

    assert pid == _entry(profile, "lifecycle_am_kill_foreground")["pid_before"]
    assert last == {"exit": 1, "stdout": "", "stderr": ""}
    assert all(answer == _alive(pid) for answer in earlier)
    assert re.fullmatch(
        rf"Killing {pid}:{re.escape(PACKAGE)}/u0a\d+ \(adj 700\): kill background",
        kill["system_server_said"],
    )


@pytest.mark.parametrize("profile", PROFILES)
def test_a_process_that_is_gone_is_pidof_exiting_1_with_both_streams_empty(profile):
    gone = _entry(profile, "lifecycle_pidof_gone")

    assert _text(profile, "lifecycle_pidof_gone") == ""
    assert (gone["exit_status"], gone["stream"]) == (1, "empty")
    assert (gone["stdout_bytes"], gone["stderr_bytes"]) == (0, 0)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_exit_status_alone_does_not_tell_gone_from_a_failed_call(profile):
    """adb exits 1 for a device it cannot find too; that one writes to stderr.

    And `pidof` for a package that was never running answers exactly as it
    does for one whose process was just killed.
    """
    gone = _entry(profile, "lifecycle_pidof_gone")
    failed = _entry(profile, "adb_device_not_found")
    never_ran = _entry(profile, "pidof_not_running")

    assert gone["exit_status"] == failed["exit_status"] == 1
    assert (gone["stream"], failed["stream"]) == ("empty", "stderr")
    assert (never_ran["exit_status"], never_ran["stream"]) == (1, "empty")


@pytest.mark.parametrize("profile", PROFILES)
def test_the_task_and_both_its_records_outlive_the_process(profile):
    recents = _text(profile, "lifecycle_recents_launcher_task")
    (activities,) = [
        line for line in recents.splitlines() if "Activities=[" in line and PACKAGE in line
    ]

    assert re.findall(rf"u0 ({re.escape(PACKAGE)}/\.\w+)", activities) == [DEFAULT, STATE]


# --- The return: the task's base intent --------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_a_task_s_base_intent_is_the_intent_it_was_started_with(profile):
    started_by_launcher = recorder._task_intent(_text(profile, "lifecycle_recents_launcher_task"))
    started_without = recorder._task_intent(
        _text(profile, "lifecycle_recents_task_without_category")
    )

    assert started_by_launcher == (
        f"act=android.intent.action.MAIN cat=[{LAUNCHER_CATEGORY}] flg=0x10000000 cmp={DEFAULT}"
    )
    assert started_without == f"act=android.intent.action.MAIN flg=0x10000000 cmp={DEFAULT}"


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(("holder", "key", "am_start", "focus"), RETURNS)
def test_the_same_record_comes_back_only_for_the_task_s_base_intent(
    profile, holder, key, am_start, focus
):
    """Four returns: the task started with or without the category, the return likewise.

    Where the two agree, `am start -W` says the task was brought to the front
    and names the state screen, in the record that had the focus before the
    kill. Where they differ, it says no such thing and names the launcher
    activity, in a record that is none of those the package had before.
    """
    entry = _entry(profile, holder)
    back = entry[key]
    text = _text(profile, am_start)
    report = parse_am_start(text)
    record, component = recorder._focused_app(_text(profile, focus))
    task_has_category = f"cat=[{LAUNCHER_CATEGORY}]" in entry["task_intent"]
    return_has_category = f"-c {LAUNCHER_CATEGORY}" in back["intent"]
    same_intent = task_has_category == return_has_category

    assert report["status"] == "ok"
    assert (BROUGHT_TO_FRONT in text.splitlines()) == same_intent
    assert report["activity"] == component == (STATE if same_intent else DEFAULT)
    assert (record == back["focused_record_before"]) == same_intent
    assert (record in back["records_before"]) == same_intent
    assert back["focused_record_before"] in back["records_before"]
    assert record == back["focused_record_after"]
    assert back["pid_after"] != back["pid_before"]
    assert _entry(profile, am_start)["stderr_bytes"] == 0


def test_the_four_returns_are_the_four_pairings():
    pairings = set()
    for holder, key, _am_start, _focus in RETURNS:
        entry = _entry("emulator-api35", holder)
        pairings.add(
            (
                f"cat=[{LAUNCHER_CATEGORY}]" in entry["task_intent"],
                f"-c {LAUNCHER_CATEGORY}" in entry[key]["intent"],
            )
        )

    assert pairings == {(True, True), (True, False), (False, False), (False, True)}


@pytest.mark.parametrize("profile", PROFILES)
def test_a_return_that_is_not_the_base_intent_stacks_a_launcher_activity_on_the_task(profile):
    entry = _entry(profile, "lifecycle_return_without_category")
    activities = _text(profile, "lifecycle_activities_after_return_without_category")
    records = recorder._activity_records(activities)

    assert [(r["component"], r["state"]) for r in records] == [
        (DEFAULT, "RESUMED"),
        (STATE, "DESTROYED"),
        (DEFAULT, "DESTROYED"),
    ]
    assert [r["id"] for r in records] == [
        entry["return"]["focused_record_after"],
        *entry["return"]["records_before"],
    ]
    assert records[1]["id"] == entry["return"]["focused_record_before"]
    assert len({r["id"] for r in records}) == 3
    assert records == entry["records_after"]
    assert len(_task_ids(activities)) == 1


@pytest.mark.parametrize("profile", PROFILES)
def test_the_launcher_s_intent_stacks_on_a_task_started_without_the_category_too(profile):
    back = _entry(profile, "lifecycle_recents_task_without_category")["return_launcher_intent"]
    activities = _text(profile, "lifecycle_activities_after_launcher_intent_to_other_task")
    records = recorder._activity_records(activities)

    assert records == back["records_after"]
    assert len(_task_ids(activities)) == 1
    assert [(r["component"], r["state"]) for r in records] == [
        (DEFAULT, "RESUMED"),
        (STATE, "DESTROYED"),
        (DEFAULT, "DESTROYED"),
    ]
    assert [r["id"] for r in records] == [back["focused_record_after"], *back["records_before"]]
    assert len({r["id"] for r in records}) == 3


def test_the_intent_recorded_as_without_the_category_is_the_one_app_launcher_sends(
    monkeypatch, recorded_anywhere
):
    """`app_launcher.py --launch` names the component and the action, and no category.

    So a task it starts has a base intent a launcher's own start does not match,
    and its intent sent to a task a launcher started stacks a new activity:
    the two cases recorded above.
    """
    sent = []
    answer = recorded_anywhere("lifecycle_return_without_category")

    def fake_run(argv, **_kwargs):
        sent.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=answer, stderr="")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    launched, _message, report = AppLauncher(serial="emulator-5554").launch(
        PACKAGE, ".DefaultActivity"
    )

    (argv,) = sent
    assert launched and report["activity"] == DEFAULT
    assert argv[argv.index("start") + 1 :] == ["-W", *recorder._NO_CATEGORY_INTENT]
    assert LAUNCHER_CATEGORY not in argv
    assert LAUNCHER_CATEGORY in recorder._LAUNCHER_INTENT


@pytest.mark.parametrize("profile", PROFILES)
def test_after_the_return_only_the_saveable_field_holds_what_it_held(profile):
    assert _controls(profile, "lifecycle_state_screen_after_launcher_return") == {
        "state_remember_field": ("", "false"),
        "state_saveable_field": ("saved", "false"),
        "state_remember_checkbox": ("", "false"),
    }


# --- Recents: the same screen, by a card that is not labelled everywhere ----


@pytest.mark.parametrize(
    ("profile", "resource_id", "description"),
    [
        ("emulator-api35", "com.google.android.apps.nexuslauncher:id/task", "ComposeFixture"),
        ("emulator-api33", "", ""),
    ],
)
def test_recents_holds_one_card_and_api_33_does_not_label_it(profile, resource_id, description):
    (card,) = recorder._recents_cards(_text(profile, "lifecycle_recents_screen"))
    recorded = _entry(profile, "lifecycle_recents_screen")["card"]

    assert (card["resource-id"], card["content-desc"]) == (resource_id, description)
    assert (recorded["card_resource_id"], recorded["card_content_desc"]) == (
        resource_id,
        description,
    )
    assert recorded["cards_on_screen"] == 1


@pytest.mark.parametrize("profile", PROFILES)
def test_the_recents_card_brought_back_the_same_record_in_a_new_process(profile):
    back = _entry(profile, "lifecycle_recents_screen")["return"]
    record, component = recorder._focused_app(
        _text(profile, "lifecycle_focus_after_recents_return")
    )

    assert component == STATE
    assert record == back["focused_record_before"] == back["focused_record_after"]
    assert back["pid_after"] != back["pid_before"]


@pytest.mark.parametrize("profile", PROFILES)
def test_both_routes_brought_back_the_same_screen(profile):
    """Node for node, in the conditions recorded; ``focused`` aside."""

    def screen(name: str) -> list[dict[str, str]]:
        return [
            {key: value for key, value in node.items() if key != "focused"}
            for node in _nodes(profile, name)
        ]

    by_intent = screen("lifecycle_state_screen_after_launcher_return")

    assert by_intent == screen("lifecycle_state_screen_after_recents_return")
    assert any(node["resource-id"] == "state_title" for node in by_intent)


# --- What a reader of these has to get past ---------------------------------


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("name", FOCUS_FIXTURES)
def test_the_focus_parser_names_the_activity_the_focused_record_names(profile, name):
    text = _text(profile, name)
    _record, component = recorder._focused_app(text)

    assert _full_name(parse_focused_activity(text)) == _full_name(component)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_focus_parser_spells_a_component_as_the_line_it_read_spells_it(profile):
    """``pkg/pkg.Name`` from the window line, where the record line says ``pkg/.Name``.

    So a component read before the kill and one read after are compared by
    class, not as strings: which line the parser reads depends on whether the
    window has the focus yet.
    """
    text = _text(profile, "lifecycle_focus_before")

    assert parse_focused_activity(text) == f"{PACKAGE}/{PACKAGE}.StateActivity"
    assert recorder._focused_app(text)[1] == STATE


def test_api_33_prints_a_brace_after_the_component_that_api_35_does_not():
    newer = _text("emulator-api35", "lifecycle_focus_before")
    older = _text("emulator-api33", "lifecycle_focus_before")

    assert re.search(r"mFocusedApp=ActivityRecord\{\w+ u0 \S+/\.StateActivity t\d+\}", newer)
    assert re.search(r"mFocusedApp=ActivityRecord\{\w+ u0 \S+/\.StateActivity\} t\d+\}", older)


def test_the_state_line_has_a_stopped_field_on_api_33_only():
    newer = _text("emulator-api35", "lifecycle_activities_stopped")
    older = _text("emulator-api33", "lifecycle_activities_stopped")

    assert "state=STOPPED stopped=true delayedResume=false finishing=false" in older
    assert "state=STOPPED delayedResume=false finishing=false" in newer
    assert "stopped=true" not in newer


# --- The recorder's own readers ----------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_the_recorder_s_card_rule_finds_no_card_on_the_app_s_own_screen(profile):
    """The state screen has clickable nodes and no snapshot."""
    screen = _text(profile, "lifecycle_state_screen_before")

    assert 'clickable="true"' in screen
    assert recorder._recents_cards(screen) == []


@pytest.mark.parametrize("profile", PROFILES)
def test_the_recorder_s_task_reader_wants_the_package_s_own_task(profile):
    recents = _text(profile, "lifecycle_recents_launcher_task")
    other = recents.replace(f":{PACKAGE}}}", f":{PACKAGE}.other}}")

    assert other != recents
    assert recorder._task_intent(other) is None
