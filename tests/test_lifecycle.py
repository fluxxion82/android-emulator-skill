"""`lifecycle.py --process-death`, run against a device that answers with recordings.

The device here replays what the lifecycle recordings captured on API 33 and
API 35 (``tests/fixtures/recorded/emulator-api3{3,5}/lifecycle_*``), command by
command and in the order the run read them: the state screen in front, typed
into; HOME, the record PAUSED and then STOPPED; ``am kill``; ``pidof`` until no
process; the task's base intent sent again; the state screen back. A case that
is not the recorded run changes one answer, named in the test.
"""

from __future__ import annotations

import json
import re
import subprocess

import lifecycle
import pytest
from conftest import RECORDED_ROOT, RecordedFixtures

from common import activity_state, adb_exec, screen_diff
from common.app_ops import AdbCall

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
SERIAL = "emulator-5560"
DEFAULT = f"{PACKAGE}/.DefaultActivity"
STATE = f"{PACKAGE}/.StateActivity"


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _answer(stdout: str, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _recorded(profile: str, name: str) -> subprocess.CompletedProcess:
    """``name`` with both streams and the exit status it was recorded with."""
    recorded, entry = _profile(profile), _entry(profile, name)
    stderr = recorded.text(f"{name}_stderr") if entry.get("stderr_bytes") else ""
    return _answer(recorded.text(name), entry["exit_status"], stderr)


def _focus_before(profile: str) -> activity_state.Focus:
    """The focus the recorded run started from, as the reader reads it."""
    return activity_state.parse_focus(
        AdbCall(["adb"], 0, _profile(profile).text("lifecycle_focus_before"), "", 10.0)
    )


def _pid(pid: str) -> subprocess.CompletedProcess:
    return _answer(f"{pid}\n")


class _Device:
    """Answers each kind of call from its own queue; the last answer repeats.

    Polling makes the count of reads a matter of timing, so the answers are
    queued per command rather than in one order. Every argv is kept.
    """

    KINDS = (
        ("focus", "dumpsys window"),
        ("activities", "dumpsys activity -p"),
        ("recents", "dumpsys activity recents"),
        ("pidof", "pidof"),
        ("home", "input keyevent KEYCODE_HOME"),
        ("kill", "am kill"),
        ("start", "am start"),
        ("dump", "uiautomator dump"),
    )

    def __init__(self, answers: dict[str, list]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []
        self.bounds: list[float] = []

    def kind(self, cmd: list[str]) -> str:
        text = " ".join(cmd)
        for kind, marker in self.KINDS:
            if marker in text:
                return kind
        raise AssertionError(f"the run sent a call this device does not answer: {cmd}")

    def __call__(self, cmd, **kwargs):
        assert kwargs.get("timeout"), f"unbounded adb call: {cmd}"
        self.calls.append(list(cmd))
        self.bounds.append(kwargs["timeout"])
        queue = self.answers[self.kind(cmd)]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(cmd, answer.returncode, answer.stdout, answer.stderr)

    def sent(self, kind: str) -> list[list[str]]:
        return [call for call in self.calls if self.kind(call) == kind]

    def order(self) -> list[str]:
        """The kinds of call in the order they were sent, repeats collapsed."""
        kinds: list[str] = []
        for call in self.calls:
            kind = self.kind(call)
            if not kinds or kinds[-1] != kind:
                kinds.append(kind)
        return kinds


def _recorded_run(profile: str) -> dict[str, list]:
    """Every answer of the recorded run, by kind, in the order it was read."""
    facts = _entry(profile, "lifecycle_am_kill_backgrounded")
    return {
        "focus": [
            _recorded(profile, "lifecycle_focus_before"),
            _recorded(profile, "lifecycle_focus_after_launcher_return"),
        ],
        "activities": [
            _recorded(profile, "lifecycle_activities_resumed"),
            _recorded(profile, "lifecycle_activities_paused"),
            _recorded(profile, "lifecycle_activities_stopped"),
        ],
        "recents": [_recorded(profile, "lifecycle_recents_launcher_task")],
        "pidof": [
            _pid(facts["background_kill"]["pid_before"]),
            _recorded(profile, "lifecycle_pidof_gone"),
            _pid(facts["return"]["pid_after"]),
        ],
        "home": [_answer("")],
        "kill": [_recorded(profile, "lifecycle_am_kill_backgrounded")],
        "start": [_recorded(profile, "lifecycle_return_launcher_intent")],
        "dump": [
            _recorded(profile, "lifecycle_state_screen_before"),
            _recorded(profile, "lifecycle_state_screen_after_launcher_return"),
        ],
    }


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def device(monkeypatch):
    def install(answers: dict[str, list]) -> _Device:
        fake = _Device(answers)
        clock = _Clock()
        monkeypatch.setattr(adb_exec.subprocess, "run", fake)
        monkeypatch.setattr(lifecycle.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(lifecycle.time, "sleep", clock.sleep)
        monkeypatch.setattr(lifecycle, "resolve_run_device", lambda serial: serial or SERIAL)
        return fake

    return install


def _main(*argv: str) -> int:
    with pytest.raises(SystemExit) as stopped:
        lifecycle.cli.run(lifecycle.main, list(argv))
    return stopped.value.code


def _json(capsys) -> dict:
    out = capsys.readouterr().out.strip()
    return json.loads(out)


def _nothing_changed(fake: _Device) -> None:
    assert not [kind for kind in ("home", "kill", "start") if fake.sent(kind)], fake.order()


# --- The recorded run -----------------------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_the_recorded_run_reports_what_came_back(device, capsys, profile):
    facts = _entry(profile, "lifecycle_am_kill_backgrounded")
    device(_recorded_run(profile))

    status = _main("--process-death", PACKAGE, "--json")
    answer = _json(capsys)

    assert status == 0
    assert answer["success"] is True
    assert answer["process"]["before"] == [int(facts["background_kill"]["pid_before"])]
    assert answer["process"]["disappeared"] == "gone"
    assert answer["process"]["after"] == [int(facts["return"]["pid_after"])]
    assert answer["came_back"] == "same_record"
    assert answer["focus"]["before"]["component"] == answer["focus"]["after"]["component"] == STATE
    changes = {m["key"]: m["changed"] for m in answer["difference"]["matched"] if m["changed"]}
    assert changes == {"state_remember_field": ["text"], "state_remember_checkbox": ["checked"]}
    saved = [m for m in answer["difference"]["matched"] if m["key"] == "state_saveable_field"]
    assert saved[0]["before"]["text"] == saved[0]["after"]["text"] == "saved"


@pytest.mark.parametrize("profile", PROFILES)
def test_the_app_is_killed_only_once_stopped_and_returned_to_by_its_task_s_intent(device, profile):
    fake = device(_recorded_run(profile))

    assert _main("--process-death", PACKAGE, "--json") == 0

    assert fake.order() == [
        "focus",
        "activities",
        "pidof",
        "recents",
        "dump",
        "home",
        "activities",
        "kill",
        "pidof",
        "start",
        "focus",
        "pidof",
        "dump",
    ]
    kinds = [fake.kind(call) for call in fake.calls]
    reads = [number for number, kind in enumerate(kinds) if kind == "activities"]
    assert len(reads) == 3 and kinds.index("kill") > reads[-1]
    assert "state=STOPPED " in _recorded_run(profile)["activities"][2].stdout
    (kill,) = fake.sent("kill")
    assert " ".join(kill).endswith(f"am kill --user 0 {PACKAGE}")
    (start,) = fake.sent("start")
    assert start[start.index("-n") + 1] == DEFAULT
    assert start[start.index("-a") + 1] == "android.intent.action.MAIN"
    assert start[start.index("-c") + 1] == "android.intent.category.LAUNCHER"
    assert start[start.index("--user") + 1] == "0"
    assert "-S" not in start
    sent = " ".join(" ".join(call) for call in fake.calls)
    for never in ("force-stop", "uninstall", "settings put", "pm clear", "logcat -c"):
        assert never not in sent


@pytest.mark.parametrize("profile", PROFILES)
def test_the_text_answer_names_the_pids_the_route_and_the_changes(device, capsys, profile):
    facts = _entry(profile, "lifecycle_am_kill_backgrounded")
    device(_recorded_run(profile))

    assert _main("--process-death", PACKAGE) == 0
    out = capsys.readouterr().out

    lines = out.strip().splitlines()
    assert 3 <= len(lines) <= 5, out
    task = _focus_before(profile).task
    assert lines[1] == (
        f"Returned by task {task}'s own intent (MAIN, LAUNCHER, .DefaultActivity): "
        f"the same activity record of {STATE}."
    )
    assert facts["background_kill"]["pid_before"] in lines[0]
    assert facts["return"]["pid_after"] in lines[0]
    assert "state_remember_field text 'remembered' -> ''" in out
    assert "state_remember_checkbox checked true -> false" in out
    assert "state_saveable_field" not in out


def test_an_id_two_controls_share_is_said_apart_from_structure(device, capsys):
    """Both are uncertain matches, but for different reasons: the line names each."""
    answers = _recorded_run("emulator-api35")
    shared = []
    for dump in answers["dump"]:
        renamed = dump.stdout.replace('"state_saveable_field"', '"state_remember_field"')
        assert renamed != dump.stdout
        shared.append(_answer(renamed))
    answers["dump"] = shared
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    out = capsys.readouterr().out

    assert "3 matched by structure" in out, out
    assert "2 matched by an id two or more controls share" in out, out


def test_controls_past_the_bound_are_said_in_the_text(device, capsys, monkeypatch):
    monkeypatch.setattr(screen_diff, "MAX_CONTROLS", 3)
    device(_recorded_run("emulator-api35"))

    assert _main("--process-death", PACKAGE) == 0
    out = capsys.readouterr().out

    assert "2 of 7 controls changed" in out, out
    assert "4 matched not listed" in out and "past the first" not in out, out
    assert "(--json lists up to 3 of each in screen order, changed ones picked first)" in out, out
    assert "--json lists all" not in out, out


def test_more_changes_than_the_bound_are_not_said_to_be_all_listed(device, capsys, monkeypatch):
    monkeypatch.setattr(screen_diff, "MAX_CONTROLS", 1)
    device(_recorded_run("emulator-api35"))

    assert _main("--process-death", PACKAGE, "--json") == 0
    answer = _json(capsys)

    assert answer["difference"]["changed"] == 2 and len(answer["difference"]["matched"]) == 1
    device(_recorded_run("emulator-api35"))
    assert _main("--process-death", PACKAGE) == 0
    out = capsys.readouterr().out
    assert "(--json lists up to 1 of each in screen order, changed ones picked first)" in out, out
    assert "kept" not in out, out


def test_a_screen_within_the_bound_says_json_lists_all(device, capsys):
    device(_recorded_run("emulator-api35"))

    assert _main("--process-death", PACKAGE) == 0

    assert "(--json lists all)" in capsys.readouterr().out


# --- Refused before anything is changed ------------------------------------------


@pytest.fixture
def refused(device, capsys):
    def check(answers: dict[str, list], said: str) -> dict:
        fake = device(answers)
        assert _main("--process-death", PACKAGE, "--json") == 1
        refusal = _json(capsys)
        assert said in refusal["error"], refusal["error"]
        assert refusal["stage"] == "precondition"
        _nothing_changed(fake)
        return refusal

    return check


@pytest.mark.parametrize("profile", PROFILES)
def test_another_app_in_front_is_refused_by_name(device, capsys, profile):
    answers = _recorded_run(profile)
    answers["focus"] = [_recorded(profile, "lifecycle_focus_after_home")]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert "com.google.android.apps.nexuslauncher" in refusal["error"]
    assert refusal["stage"] == "precondition"
    _nothing_changed(fake)


def test_a_package_that_only_starts_the_focused_one_is_not_it(device, capsys):
    fake = device(_recorded_run("emulator-api35"))

    assert _main("--process-death", "com.example.compose", "--json") == 1

    assert "not com.example.compose" in _json(capsys)["error"]
    _nothing_changed(fake)


def test_a_focus_that_could_not_be_read_is_refused_not_taken_for_none(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["focus"] = [_answer("", 1)]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1

    assert "could not be read" in _json(capsys)["error"]
    _nothing_changed(fake)


def test_an_activity_in_another_process_is_refused(refused):
    """Only the default-named process is watched."""
    answers = _recorded_run("emulator-api35")
    resumed = answers["activities"][0]
    moved = resumed.stdout.replace(f"processName={PACKAGE}\n", f"processName={PACKAGE}:remote\n", 1)
    assert moved != resumed.stdout
    answers["activities"] = [_answer(moved)]
    refused(answers, "default-named process")


def test_a_focused_activity_that_is_not_resumed_is_refused(refused):
    """The focus can name a record still PAUSED, recorded right after HOME: not one to kill."""
    answers = _recorded_run("emulator-api35")
    answers["activities"] = [_recorded("emulator-api35", "lifecycle_activities_paused")]
    refused(answers, "is PAUSED, not RESUMED")


def test_a_base_intent_this_cannot_send_again_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    recents = answers["recents"][0]
    changed = recents.stdout.replace(f" cmp={DEFAULT}}}", f" dat=content://x cmp={DEFAULT}}}", 1)
    assert changed != recents.stdout
    answers["recents"] = [_answer(changed)]
    refused(answers, "dat=content://x")


def test_a_focused_activity_whose_pid_pidof_does_not_list_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    answers["pidof"] = [_pid("1")]
    refused(answers, "pidof")


def test_a_window_of_something_else_over_the_app_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    focus = answers["focus"][0]
    shade = re.sub(r"(mCurrentFocus=Window\{\w+ u0 )[^}]*", r"\1NotificationShade", focus.stdout)
    answers["focus"] = [_answer(shade)]
    refused(answers, "NotificationShade")


def test_a_screen_that_could_not_be_captured_first_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    answers["dump"] = [_answer("ERROR: could not get idle state.\n")]
    refused(answers, "screen")


def test_a_first_capture_that_timed_out_is_refused_before_home(refused):
    answers = _recorded_run("emulator-api35")
    answers["dump"] = [subprocess.TimeoutExpired(["adb"], 5)]
    refused(answers, "could not be captured before HOME")


# --- After the app was sent home ---------------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_an_activity_that_never_stopped_is_not_killed(device, capsys, profile):
    answers = _recorded_run(profile)
    answers["activities"] = answers["activities"][:2]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "stop"
    assert "PAUSED" in refusal["error"]
    assert fake.sent("home") and not fake.sent("kill") and not fake.sent("start")
    assert refusal["difference"] is None


@pytest.mark.parametrize("profile", PROFILES)
def test_a_pid_that_never_went_away_gives_no_difference(device, capsys, profile):
    facts = _entry(profile, "lifecycle_am_kill_backgrounded")
    answers = _recorded_run(profile)
    answers["pidof"] = [_pid(facts["background_kill"]["pid_before"])]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "kill"
    assert facts["background_kill"]["pid_before"] in refusal["error"]
    assert refusal["process"]["disappeared"] is None
    assert not fake.sent("start")
    assert refusal["difference"] is None


def test_a_pidof_that_never_answers_is_unknown_not_gone(device, capsys):
    answers = _recorded_run("emulator-api35")
    pid = answers["pidof"][0]
    answers["pidof"] = [pid, _answer("", 1, "error: closed")]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "kill"
    assert "unknown" in refusal["error"]
    assert not fake.sent("start")


def test_a_new_pid_in_place_of_the_old_one_is_a_process_that_went(device, capsys):
    answers = _recorded_run("emulator-api35")
    before, _gone, after = answers["pidof"]
    answers["pidof"] = [before, _pid("424242"), after]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    process = _json(capsys)["process"]

    assert (process["disappeared"], process["listed_after_kill"]) == ("gone", [424242])


def test_another_user_s_process_of_the_same_name_does_not_hold_the_kill(device, capsys):
    """pidof lists every user's process of the name; only the activity's pid is watched."""
    answers = _recorded_run("emulator-api35")
    before, _gone, after = answers["pidof"]
    pid, new = before.stdout.strip(), after.stdout.strip()
    answers["pidof"] = [_pid(f"4242 {pid}"), _pid("4242"), _pid(f"4242 {new}")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    process = _json(capsys)["process"]

    assert (process["watched"], process["disappeared"]) == (int(pid), "gone")
    assert process["listed_after_kill"] == [4242]


def test_the_text_names_the_watched_pid_not_every_one_pidof_listed(device, capsys):
    answers = _recorded_run("emulator-api35")
    before, _gone, after = answers["pidof"]
    pid, new = before.stdout.strip(), after.stdout.strip()
    answers["pidof"] = [_pid(f"4242 {pid}"), _pid("4242"), _pid(f"4242 {new}")]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    first = capsys.readouterr().out.splitlines()[0]

    assert f"pid {pid} killed in the background, pidof lists 4242 {new} after the return." in first


def test_a_pid_read_that_failed_after_the_return_is_said_not_refused(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["pidof"] = [*answers["pidof"][:2], _answer("", 1, "error: closed")]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0

    assert "no pid read after the return" in capsys.readouterr().out


def test_a_pid_read_that_failed_after_the_return_is_unknown_in_the_json(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["pidof"] = [*answers["pidof"][:2], _answer("", 1, "error: closed")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    process = _json(capsys)["process"]

    assert (process["after"], process["after_answer"]) == ([], "unknown")


def test_a_new_pid_listed_beside_one_that_outlived_the_kill_is_not_said_to_be_the_app(
    device, capsys
):
    answers = _recorded_run("emulator-api35")
    pid = answers["pidof"][0].stdout.strip()
    answers["pidof"] = [_pid(f"{pid} 4242"), _pid("4242"), _pid("10199 4242")]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    first = capsys.readouterr().out.splitlines()[0]

    assert "back as pid" not in first, first
    assert "pidof lists 10199 4242 after the return" in first, first


def test_a_lone_pid_that_outlived_the_kill_is_not_said_to_be_the_app_back(device, capsys):
    answers = _recorded_run("emulator-api35")
    pid = answers["pidof"][0].stdout.strip()
    answers["pidof"] = [_pid(f"4242 {pid}"), _pid("4242"), _pid("4242")]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    first = capsys.readouterr().out.splitlines()[0]

    assert "pidof lists 4242 after the return" in first, first


def test_a_pid_that_survived_the_kill_is_not_said_to_be_the_app_back(device, capsys):
    """Two pids after the return: which one is the app's is not known from pidof."""
    answers = _recorded_run("emulator-api35")
    before, _gone, _after = answers["pidof"]
    pid = before.stdout.strip()
    answers["pidof"] = [_pid(pid), _pid("10199"), _pid("10199 4242")]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    first = capsys.readouterr().out.splitlines()[0]

    assert "back as pid" not in first, first
    assert "pidof lists 10199 4242 after the return" in first, first


def test_a_return_android_did_not_accept_is_said_with_its_output(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["start"] = [_recorded("emulator-api35", "am_start_wait_missing")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "return"
    assert refusal["route"]["status"] is None
    assert refusal["difference"] is None
    said = _recorded("emulator-api35", "am_start_wait_missing").stdout.splitlines()[-1]
    assert said.removeprefix("Error: ") in refusal["error"], refusal["error"]


@pytest.mark.parametrize("profile", PROFILES)
def test_a_different_activity_coming_back_is_the_answer_without_a_difference(
    device, capsys, profile
):
    answers = _recorded_run(profile)
    answers["focus"] = [
        answers["focus"][0],
        _recorded(profile, "lifecycle_focus_after_return_without_category"),
    ]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    answer = _json(capsys)

    assert answer["came_back"] == "different_activity"
    assert answer["focus"]["after"]["component"] == DEFAULT
    assert answer["difference"] is None
    assert DEFAULT in answer["difference_unavailable"]


def test_another_window_after_the_return_makes_the_difference_unavailable(device, capsys):
    answers = _recorded_run("emulator-api35")
    after = answers["focus"][1]
    shade = re.sub(r"(mCurrentFocus=Window\{\w+ u0 )[^}]*", r"\1NotificationShade", after.stdout)
    answers["focus"] = [answers["focus"][0], _answer(shade)]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture"
    assert "NotificationShade" in refusal["error"]
    assert refusal["difference"] is None
    assert refusal["process"]["disappeared"] == "gone"


def test_a_window_that_is_still_null_after_the_return_is_waited_for(device, capsys):
    answers = _recorded_run("emulator-api35")
    after = answers["focus"][1]
    unfocused = re.sub(r"mCurrentFocus=.*", "mCurrentFocus=null", after.stdout)
    answers["focus"] = [answers["focus"][0], _answer(unfocused), _answer(unfocused), after]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    assert len(fake.sent("focus")) == 4


def test_a_screen_that_could_not_be_captured_after_says_so(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["dump"] = [answers["dump"][0], _answer("ERROR: could not get idle state.\n")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture"
    assert refusal["came_back"] == "same_record"
    assert refusal["difference"] is None


def test_a_device_lost_after_home_is_exit_3_with_what_was_done(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["kill"] = [adb_exec.DeviceNotFoundError("device 'emulator-5560' not found")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 3
    refusal = _json(capsys)

    assert refusal["stage"] == "kill"
    assert refusal["stopped"]["state"] == "STOPPED"


def _focus_of(focus: subprocess.CompletedProcess, *, task: int | None = None, window=None):
    """``focus`` with its app line in another task or its window line another window."""
    stdout = focus.stdout
    if task is not None:
        stdout = re.sub(r"( t)\d+(\}+\s*$)", rf"\g<1>{task}\2", stdout, flags=re.MULTILINE)
    if window is not None:
        stdout = re.sub(r"(mCurrentFocus=Window\{\w+ u0 )[^}]*", rf"\g<1>{window}", stdout)
    assert stdout != focus.stdout
    return _answer(stdout)


def test_a_task_started_by_another_app_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    recents = answers["recents"][0]
    other = "com.example.other/.Main"
    changed = recents.stdout.replace(f" cmp={DEFAULT}}}", f" cmp={other}}}", 1)
    assert changed != recents.stdout
    answers["recents"] = [_answer(changed)]
    refused(answers, other)


def test_an_intent_that_names_no_component_is_refused_for_that(refused):
    answers = _recorded_run("emulator-api35")
    recents = answers["recents"][0]
    changed = recents.stdout.replace(f" cmp={DEFAULT}}}", "}", 1)
    assert changed != recents.stdout
    answers["recents"] = [_answer(changed)]
    refusal = refused(answers, "names no component")
    assert "not MAIN" not in refusal["error"]


def test_a_record_in_another_task_than_the_focus_names_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    focus = _focus_before("emulator-api35")
    resumed = answers["activities"][0].stdout
    moved = resumed.replace(
        f"{focus.record} u0 {STATE} t{focus.task}", f"{focus.record} u0 {STATE} t99"
    )
    assert moved != resumed
    answers["activities"] = [_answer(moved)]
    refused(answers, "task 99")


def test_a_record_whose_process_record_is_another_process_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    resumed = answers["activities"][0].stdout
    moved = resumed.replace(f":{PACKAGE}/", f":{PACKAGE}:remote/")
    assert moved != resumed
    answers["activities"] = [_answer(moved)]
    refused(answers, f"{PACKAGE}:remote")


def test_a_record_that_stopped_in_another_process_is_not_killed(device, capsys):
    answers = _recorded_run("emulator-api35")
    pid = answers["pidof"][0].stdout.strip()
    stopped = answers["activities"][2].stdout
    moved = stopped.replace(f" {pid}:{PACKAGE}/", f" 4242:{PACKAGE}/")
    assert moved != stopped
    answers["activities"][2] = _answer(moved)
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "stop"
    assert "4242" in refusal["error"]
    assert not fake.sent("kill")


def test_a_stop_wait_whose_reads_failed_says_so_not_the_state_before_home(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["activities"] = [answers["activities"][0], _answer("", 1, "error: closed")]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "stop"
    assert "could not be read" in refusal["error"] and "RESUMED" not in refusal["error"]
    assert not fake.sent("kill")


def test_a_different_activity_under_another_window_is_not_the_answer(device, capsys):
    answers = _recorded_run("emulator-api35")
    other = _recorded("emulator-api35", "lifecycle_focus_after_return_without_category")
    answers["focus"] = [answers["focus"][0], _focus_of(other, window="NotificationShade")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture"
    assert "NotificationShade" in refusal["error"]
    assert refusal["came_back"] is None


def test_an_overlay_that_goes_away_after_the_return_is_waited_out(device, capsys):
    answers = _recorded_run("emulator-api35")
    after = answers["focus"][1]
    answers["focus"] = [answers["focus"][0], _focus_of(after, window="NotificationShade"), after]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    assert _json(capsys)["came_back"] == "same_record"


def test_the_same_activity_back_in_another_task_is_not_compared(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["focus"] = [answers["focus"][0], _focus_of(answers["focus"][1], task=99)]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0
    answer = _json(capsys)

    assert answer["came_back"] == "different_instance"
    assert answer["difference"] is None
    assert "task 99" in answer["difference_unavailable"]


def test_a_dump_after_the_return_that_is_another_app_s_screen_is_not_compared(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["dump"] = [answers["dump"][0], _recorded("emulator-api35", "lifecycle_recents_screen")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture"
    assert f"no node of {PACKAGE}" in refusal["error"]
    assert refusal["difference"] is None


@pytest.mark.parametrize(
    ("kind", "stage", "keep"),
    [("home", "home", 0), ("kill", "kill", 0), ("dump", "capture", 1)],
)
def test_a_timeout_after_the_precondition_keeps_the_stage_and_what_was_sent(
    device, capsys, kind, stage, keep
):
    answers = _recorded_run("emulator-api35")
    answers[kind] = [*answers[kind][:keep], subprocess.TimeoutExpired(["adb"], 5)]
    device(answers)

    status = _main("--process-death", PACKAGE, "--json")
    refusal = _json(capsys)

    assert status == 1
    assert refusal["stage"] == stage
    assert refusal["sent"][0] == "input keyevent KEYCODE_HOME"


def test_every_read_while_waiting_is_bounded_by_the_wait(device):
    fake = device(_recorded_run("emulator-api35"))

    assert _main("--process-death", PACKAGE, "--json") == 0

    kinds = [fake.kind(call) for call in fake.calls]
    waiting = [
        bound
        for kind, bound in zip(
            kinds[kinds.index("home") :], fake.bounds[kinds.index("home") :], strict=True
        )
        if kind in ("activities", "pidof", "focus")
    ]
    assert waiting and max(waiting) <= lifecycle.STOP_WAIT_SECONDS


def test_a_window_that_is_not_the_app_s_after_the_return_does_not_say_it_returned(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["focus"] = [
        answers["focus"][0],
        _recorded("emulator-api35", "lifecycle_focus_after_home"),
    ]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture"
    assert "returned to" not in refusal["remedy"]


def _as_user(answer: subprocess.CompletedProcess, user: int) -> subprocess.CompletedProcess:
    """``answer`` with every activity record and window in it said to be ``user``'s."""
    changed = answer.stdout.replace(" u0 ", f" u{user} ")
    assert changed != answer.stdout
    return _answer(changed, answer.returncode, answer.stderr)


def test_a_run_for_another_user_kills_and_returns_as_that_user(device, capsys):
    answers = _recorded_run("emulator-api35")
    for kind in ("focus", "activities"):
        answers[kind] = [_as_user(answer, 10) for answer in answers[kind]]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    (kill,) = fake.sent("kill")
    (start,) = fake.sent("start")
    assert " ".join(kill).endswith(f"am kill --user 10 {PACKAGE}")
    assert start[start.index("--user") + 1] == "10"


@pytest.mark.parametrize("field", ["component", "user"])
def test_a_record_listed_otherwise_than_the_focus_names_it_is_refused(refused, field):
    answers = _recorded_run("emulator-api35")
    focus = _focus_before("emulator-api35")
    resumed = answers["activities"][0].stdout
    hist = f"{focus.record} u0 {STATE} t{focus.task}"
    other = {
        "component": f"{focus.record} u0 {DEFAULT} t{focus.task}",
        "user": f"{focus.record} u10 {STATE} t{focus.task}",
    }[field]
    moved = resumed.replace(hist, other)
    assert moved != resumed
    answers["activities"] = [_answer(moved)]
    refused(answers, "not as the focus names it")


def test_a_window_of_another_user_over_the_app_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    focus = answers["focus"][0]
    other = re.sub(r"(mCurrentFocus=Window\{\w+ )u0 ", r"\1u10 ", focus.stdout)
    assert other != focus.stdout
    answers["focus"] = [_answer(other)]
    refused(answers, "user 10")


def test_a_window_of_another_user_after_the_return_is_not_compared(device, capsys):
    answers = _recorded_run("emulator-api35")
    after = answers["focus"][1]
    other = re.sub(r"(mCurrentFocus=Window\{\w+ )u0 ", r"\1u10 ", after.stdout)
    assert other != after.stdout
    answers["focus"] = [answers["focus"][0], _answer(other)]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture" and "user 10" in refusal["error"]


def test_the_same_activity_back_for_another_user_is_not_compared(device, capsys):
    answers = _recorded_run("emulator-api35")
    answers["focus"] = [answers["focus"][0], _as_user(answers["focus"][1], 10)]
    device(answers)

    assert _main("--process-death", PACKAGE) == 0
    out = capsys.readouterr().out

    assert "for user 10, not task" in out and "for user 0" in out, out


def test_a_record_that_stopped_in_another_task_is_not_killed(device, capsys):
    answers = _recorded_run("emulator-api35")
    focus = _focus_before("emulator-api35")
    stopped = answers["activities"][2].stdout
    moved = stopped.replace(
        f"{focus.record} u0 {STATE} t{focus.task}", f"{focus.record} u0 {STATE} t55"
    )
    assert moved != stopped
    answers["activities"][2] = _answer(moved)
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "stop" and "task" in refusal["error"]
    assert not fake.sent("kill")


def test_a_stop_wait_says_when_its_state_was_last_read(device, capsys):
    answers = _recorded_run("emulator-api35")
    resumed, paused, _stopped = answers["activities"]
    answers["activities"] = [resumed, paused, _answer("", 1, "error: closed")]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    error = _json(capsys)["error"]

    assert "last read as PAUSED" in error and "error: closed" in error, error


@pytest.mark.parametrize(
    ("start", "said"),
    [
        (
            subprocess.TimeoutExpired(["adb"], 60),
            "whether Android accepted the return is not known",
        ),
        (_answer("", 1, "Security exception: not allowed"), "Security exception: not allowed"),
    ],
    ids=["timed-out", "stderr-only"],
)
def test_a_return_that_was_not_accepted_says_why(device, capsys, start, said):
    answers = _recorded_run("emulator-api35")
    answers["start"] = [start]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "return" and said in refusal["error"], refusal["error"]
    if isinstance(start, BaseException):
        assert "did not accept" not in refusal["error"]
        assert refusal["route"]["brought_to_front"] is None
    else:
        assert refusal["route"]["brought_to_front"] is False


def test_each_poll_of_a_wait_is_bounded_by_less_than_the_one_before(device):
    answers = _recorded_run("emulator-api35")
    resumed, paused, stopped = answers["activities"]
    answers["activities"] = [resumed, paused, paused, paused, stopped]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    kinds = [fake.kind(call) for call in fake.calls]
    after_home = kinds.index("home")
    bounds = [b for k, b in zip(kinds, fake.bounds, strict=True)][after_home:]
    polls = [b for k, b in zip(kinds[after_home:], bounds, strict=True) if k == "activities"]
    assert len(polls) == 4
    assert polls == sorted(polls, reverse=True) and len(set(polls)) == 4, polls


def test_the_first_window_wait_is_bounded_by_the_wait(device):
    answers = _recorded_run("emulator-api35")
    before = answers["focus"][0]
    unfocused = re.sub(r"mCurrentFocus=.*", "mCurrentFocus=null", before.stdout)
    answers["focus"] = [_answer(unfocused), before, answers["focus"][1]]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    kinds = [fake.kind(call) for call in fake.calls]
    retry = [b for k, b in zip(kinds, fake.bounds, strict=True) if k == "focus"][1]
    assert retry <= lifecycle.WINDOW_WAIT_SECONDS


def test_a_window_of_another_activity_of_the_app_is_refused(refused):
    answers = _recorded_run("emulator-api35")
    focus = answers["focus"][0]
    other = re.sub(
        r"(mCurrentFocus=Window\{\w+ u0 [\w.]+/)[\w.]+",
        r"\1com.example.composefixture.DefaultActivity",
        focus.stdout,
    )
    assert other != focus.stdout
    answers["focus"] = [_answer(other)]
    refused(answers, "DefaultActivity")


def test_a_window_of_another_activity_after_the_return_is_not_compared(device, capsys):
    answers = _recorded_run("emulator-api35")
    after = answers["focus"][1]
    other = re.sub(
        r"(mCurrentFocus=Window\{\w+ u0 [\w.]+/)[\w.]+",
        r"\1com.example.composefixture.DefaultActivity",
        after.stdout,
    )
    assert other != after.stdout
    answers["focus"] = [answers["focus"][0], _answer(other)]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "capture" and "DefaultActivity" in refusal["error"]


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (subprocess.TimeoutExpired(["adb"], 1), "could not be read"),
        (None, "no activity has the focus after the return"),
    ],
    ids=["unread", "none"],
)
def test_a_focus_after_the_return_that_names_no_app_says_so(device, capsys, answer, said):
    answers = _recorded_run("emulator-api35")
    if answer is None:
        after = answers["focus"][1].stdout
        answer = _answer(re.sub(r"mFocusedApp=.*", "mFocusedApp=null", after))
    answers["focus"] = [answers["focus"][0], answer]
    device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    error = _json(capsys)["error"]

    assert said in error and "is in front after the return, not" not in error, error


@pytest.mark.parametrize("field", ["component", "user", "process_name", "process_record_name"])
def test_a_record_that_stopped_changed_in_any_part_is_not_killed(device, capsys, field):
    answers = _recorded_run("emulator-api35")
    focus = _focus_before("emulator-api35")
    stopped = answers["activities"][2].stdout
    hist = f"{focus.record} u0 {STATE} t{focus.task}"
    head, found, rest = stopped.partition(f"Hist  #1: ActivityRecord{{{hist}}}")
    assert found
    block, after_block = rest.split("* Hist", 1)
    changed = {
        "component": (found.replace(STATE, DEFAULT), block),
        "user": (found.replace(" u0 ", " u10 "), block),
        "process_name": (
            found,
            block.replace(f"processName={PACKAGE}", f"processName={PACKAGE}:x"),
        ),
        "process_record_name": (found, block.replace(f":{PACKAGE}/u0a", f":{PACKAGE}:x/u0a")),
    }[field]
    moved = head + changed[0] + changed[1] + "* Hist" + after_block
    assert moved != stopped
    answers["activities"][2] = _answer(moved)
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 1
    refusal = _json(capsys)

    assert refusal["stage"] == "stop" and "not as it was in front" in refusal["error"]
    assert not fake.sent("kill")


def _poll_bounds(fake: _Device, kind: str, after: str) -> list[float]:
    kinds = [fake.kind(call) for call in fake.calls]
    start = kinds.index(after)
    return [b for k, b in zip(kinds[start:], fake.bounds[start:], strict=True) if k == kind]


def test_each_poll_of_the_kill_wait_is_bounded_by_less_than_the_one_before(device):
    answers = _recorded_run("emulator-api35")
    before, gone, after = answers["pidof"]
    pid = before.stdout.strip()
    answers["pidof"] = [before, _pid(pid), _pid(pid), gone, after]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    polls = _poll_bounds(fake, "pidof", "kill")[:3]
    assert len(polls) == 3 and polls == sorted(polls, reverse=True) and len(set(polls)) == 3, polls


def test_each_poll_of_the_return_wait_is_bounded_by_less_than_the_one_before(device):
    answers = _recorded_run("emulator-api35")
    before, after = answers["focus"][0], answers["focus"][1]
    unfocused = _answer(re.sub(r"mCurrentFocus=.*", "mCurrentFocus=null", after.stdout))
    answers["focus"] = [before, unfocused, unfocused, after]
    fake = device(answers)

    assert _main("--process-death", PACKAGE, "--json") == 0

    polls = _poll_bounds(fake, "focus", "start")
    assert len(polls) == 3 and polls == sorted(polls, reverse=True) and len(set(polls)) == 3, polls


# --- Usage --------------------------------------------------------------------------


@pytest.mark.parametrize("package", ["", "com", "com.example/x", "-x", "com..example"])
def test_a_package_that_is_not_a_package_name_is_a_usage_error(device, package):
    fake = device(_recorded_run("emulator-api35"))

    assert _main(f"--process-death={package}", "--json") == 2

    assert fake.calls == []


def test_process_death_is_required(device):
    fake = device(_recorded_run("emulator-api35"))

    assert _main("--json") == 2

    assert fake.calls == []
