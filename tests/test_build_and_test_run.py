"""``build_and_test.py --run``: build, install, launch, and one bounded window, end to end.

Run as a subprocess against the fake toolchain (tests/fake_toolchain.py), every
answer a recording:

- ``gradlew`` replays the recorded located debug build of the Compose
  scaffold (``assemble_debug_located``), placed in a temporary project, with
  what that build left on disk (``apk_located_debug``) put back under it;
- ``adb`` replays one run of ``-S`` launches over the running scaffold
  (``am_start_w_stop_running``, ``_crash``): the reads ``--run`` makes before
  it launches (current user, the uid for that user, the launcher component)
  from that run's manifest, the launch's report, and the window's records --
  the records up to the recorder's mark as the buffer the read opens on, all
  of them as what later dumps return.

A failure is composed from recorded results: another recording in one place
(a refused install, no launcher, a missing class), or a recording cut short.
Device loss and the precedence of outcomes are tested in process, against
:mod:`gradle.run` with its device operations replaced.
"""

from __future__ import annotations

import dataclasses
import json
import re
import stat
from pathlib import Path

import pytest
import test_crash_observer as observed
import test_run_recordings as runs
from conftest import RECORDED_ROOT, RecordedFixtures
from fake_toolchain import FakeToolchain, Rule, assert_refusal, printed_command

from common import adb_exec, app_ops, cli, crash_observer, dump_read, logcat
from gradle import BuildResultCache
from gradle import run as run_mod
from gradle.artifacts import ResolvedApk
from gradle.builder import BuildResult, LocatedApk, parse_build_output

PACKAGE = "com.example.composefixture"
PROFILES = runs.PROFILES
API35 = RecordedFixtures(RECORDED_ROOT / "emulator-api35")
GRADLE = RECORDED_ROOT / "gradle-8.13"
SCAFFOLD = "/scaffold"
CLEAN = ("am_start_w_stop_running", "launch_stop_running_records")
CRASH = ("am_start_w_stop_running_crash", "launch_stop_running_crash_records")
CRASH_ACTIVITY = ".CrashOnLaunchActivity"
MARK = ("aes-recorder", "run-window")

# Each launch window, and the activity its recorded launch started (None: the
# launcher's, DefaultActivity), as test_run_recordings' launch check reads them.
WINDOW_ACTIVITY = {
    "launch_fresh_install_records": None,
    "launch_crash_on_launch_records": CRASH_ACTIVITY,
    "launch_crash_before_pidof_records": CRASH_ACTIVITY,
    "launch_crash_loop_records": CRASH_ACTIVITY,
    "launch_crash_long_trace_records": ".CrashLongTraceActivity",
    "launch_stop_running_records": None,
    "launch_stop_running_crash_records": CRASH_ACTIVITY,
    "launch_same_app_crash_before_window_records": None,
    "launch_other_app_crash_in_window_records": None,
}
assert sorted(WINDOW_ACTIVITY) == sorted(runs.LAUNCH_WINDOWS)
# A window whose manifest entry keeps no `am_start`: its launch is its own fixture.
LAUNCH_TWIN = {
    "launch_fresh_install_records": "am_start_w_fresh_install",
    "launch_crash_on_launch_records": "am_start_w_crash_on_launch",
    "launch_crash_long_trace_records": "am_start_w_crash_long_trace",
    CLEAN[1]: CLEAN[0],
    CRASH[1]: CRASH[0],
}


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _gradle(name: str) -> str:
    return (GRADLE / name).read_text(encoding="utf-8")


def _serial() -> str:
    (row,) = [line.split() for line in API35.lines("adb_devices_single")[1:] if line.strip()]
    return row[0]


def _bound() -> list[str]:
    """How a call names the recorded single device: by the transport it is listed on."""
    (row,) = [line.split() for line in API35.lines("adb_devices_single")[1:] if line.strip()]
    (transport,) = [part.split(":", 1)[1] for part in row if part.startswith("transport_id:")]
    return ["-t", transport]


@pytest.fixture
def toolchain(tmp_path) -> FakeToolchain:
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()
    return chain


def _project(
    toolchain: FakeToolchain, tmp_path: Path, *, located: bool = True, rerun: Rule | None = None
) -> Path:
    """The scaffold's recorded debug build, as if it had run in a temporary project.

    ``located``: the build was asked where ``:app`` builds in its own
    invocation (``--module :app``): ``assemble_debug_located``. Without it,
    the plain build answers first (``assemble_debug``) and the resolver's
    second run, asked, answers as recorded for that (``_located_rerun``:
    packaging UP-TO-DATE), with what that run left on disk.
    """
    project = tmp_path.resolve() / "proj"
    project.mkdir()
    left = json.loads(
        _gradle("apk_located_debug.json" if located else "apk_located_debug_rerun.json")
    )
    for relative, text in left.items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text or "", encoding="utf-8")
    log = _gradle("assemble_debug_located.txt" if located else "assemble_debug_located_rerun.txt")
    assert f"buildDir: {SCAFFOLD}/app/" in log
    rules = [rerun or Rule((":app:properties",), stdout=log.replace(SCAFFOLD, str(project)))]
    if not located:
        rules.append(Rule(("assembleDebug",), stdout=_gradle("assemble_debug.txt")))
    toolchain.install("gradlew", rules, directory=project)
    return project


def _opening(records: bytes) -> bytes:
    """The window's records up to and including the recorder's mark: the buffer read first."""
    frames = logcat.parse_frames(records)
    (mark,) = [
        i for i, (_, record) in enumerate(frames) if (record.tag, record.message.strip()) == MARK
    ]
    assert logcat.system_written(frames[mark][1])  # the read opens on it
    return b"".join(raw for raw, _ in frames[: mark + 1])


def _launch_answer(profile: str, launch: str | None, window: str) -> tuple[str, int]:
    """The `am start` answer: ``launch``'s recording, else the window's own launch."""
    if launch is None:
        recorded = _entry(profile, window).get("am_start")
        if isinstance(recorded, list):
            recorded = recorded[0]  # a crash loop: its first launch
        if recorded is not None:
            return recorded["stdout"], recorded["exit_status"]
        launch = LAUNCH_TWIN[window]
    return _profile(profile).text(launch), _entry(profile, launch)["exit_status"]


def _device(
    toolchain: FakeToolchain,
    profile: str,
    launch: str | None,
    window: str,
    *,
    install: tuple[str, str] = ("emulator-api35", "adb_install_rt_replace"),
    replace: dict[str, Rule] | None = None,
    records: bytes | None = None,
    boot: tuple[Rule, ...] = (),
    devices: Rule | None = None,
) -> dict:
    """``adb`` answering one recorded run; ``replace`` swaps one answer for another recording.

    The reads before the launch are the window's own where its run made them
    (the ``-S`` runs); a window recorded before ``--run`` existed has its
    package's uid listing, and the user (0) and launcher component are this
    profile's ``-S`` run's.
    """
    recorded, entry = _profile(profile), _entry(profile, window)
    reads = _entry(profile, CLEAN[1])
    records = recorded.data(f"{window}.bin") if records is None else records
    install_entry = _entry(*install)
    uid_listing = entry.get("package_uid_listing_user") or entry["package_uid_listings"][PACKAGE]
    said, status = _launch_answer(profile, launch, window)
    answers = {
        "install": Rule(
            ("install",),
            stdout=_profile(install[0]).text(install[1]),
            stderr=(
                _profile(install[0]).text(f"{install[1]}_stderr")
                if install_entry.get("stderr_bytes")
                else ""
            ),
            exit=install_entry["exit_status"],
        ),
        "user": Rule(("am", "get-current-user"), stdout=reads["current_user"]["stdout"]),
        "uid": Rule(("list", "packages", "--user"), stdout=uid_listing["stdout"]),
        "launcher": Rule(("resolve-activity",), stdout=reads["resolve_launcher"]["stdout"]),
        "launch": Rule(("am", "start"), stdout=said, exit=status),
    }
    answers.update(replace or {})
    toolchain.install(
        "adb",
        [
            devices or Rule(("devices",), stdout=API35.text("adb_devices_single")),
            Rule(("get-state",), stdout=API35.text("adb_get_state")),
            *answers.values(),
            Rule(("getprop", "ro.build.version.sdk"), stdout=recorded.text("getprop_sdk")),
            *boot,
            Rule(("cat", dump_read.BOOT_ID_PATH), stdout=recorded.text("boot_id")),
            Rule(("pidof", "system_server"), stdout=entry["system_server_pid"] + "\n"),
            Rule(("logcat", "-d", "-T"), buffered=_opening(records), once=True),
            Rule(("logcat", "-d", "-T"), buffered=records),
        ],
    )
    return entry


def _run(toolchain, project, *argv, module: bool = True, json_mode: bool = True, **kwargs):
    return toolchain.run(
        "build_and_test.py",
        "--project",
        str(project),
        *(["--module", ":app"] if module else []),
        "--run",
        "--observe",
        "3",
        *argv,
        *(["--json"] if json_mode else []),
        timeout=120,
        **kwargs,
    )


def _answer(result) -> dict:
    assert result.stdout.strip(), result.stderr
    return json.loads(result.stdout)


def _tools_in_order(toolchain: FakeToolchain) -> list[tuple[str, list[str]]]:
    """Every stub call as ``(tool, argv)``, in the order made: the log's own lines."""
    lines = toolchain.log.read_text(encoding="utf-8").splitlines()
    return [(entry[0], entry[1:]) for entry in map(json.loads, filter(str.strip, lines))]


def _calls(toolchain: FakeToolchain, *tokens: str) -> list[list[str]]:
    return [call for call in toolchain.calls("adb") if all(t in call for t in tokens)]


def _fatal(profile: str, window: str):
    (record,) = runs._fatal(runs._records(profile, window))
    return record


# --- the two answers a run exists for -----------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_a_clean_launch_is_exit_0_and_says_what_it_did_not_assess(toolchain, tmp_path, profile):
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, profile, *CLEAN)
    (started,) = entry["started_pids"][PACKAGE]

    result = _run(toolchain, project)

    assert result.returncode == 0, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["success"], answer["stage"], answer["verdict"]) == (True, None, "clean")
    assert answer["application_id"] == PACKAGE
    assert answer["build_id"] and answer["cache_error"] is None
    observation = answer["observation"]
    assert observation["crashes"] == [] and observation["reasons"] == []
    assert observation["seconds"] == 3
    assert started in observation["pids"]
    assert "ANRs" in observation["not_assessed"] and "native crashes" in observation["not_assessed"]
    launch = answer["launch"]
    assert launch["attempted"] and launch["accepted"] and launch["stopped"]
    assert launch["requested"] == f"{PACKAGE}/.DefaultActivity" and launch["launcher"] is True
    (sent,) = _calls(toolchain, "am", "start")
    assert sent[sent.index("shell") :] == runs_launch_argv(profile, CLEAN[0])
    assert answer["target"] == {"user": 0, "uid": _uid(entry), "reason": None}
    apk = project / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
    assert answer["apk"]["apk"] == str(apk)
    assert _calls(toolchain, "install") == [[*_bound(), "install", "-r", "-t", str(apk)]]
    (gradle,) = toolchain.calls("gradlew")
    assert {":app:assembleDebug", ":app:properties"} <= set(gradle), gradle
    # The window opens on the buffer before `am start` is sent, not after.
    order = toolchain.calls("adb")
    first_read = next(i for i, call in enumerate(order) if "logcat" in call)
    assert first_read < order.index(sent), order


def runs_launch_argv(profile: str, name: str) -> list[str]:
    """The `adb shell am start ...` the recording was made with, from its manifest."""
    words = _entry(profile, name)["command"].split(";")[-1].split()
    return words[1:]


def _uid(entry: dict) -> int:
    return int(entry["package_uid_listing_user"]["stdout"].split("uid:")[1])


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("window", list(WINDOW_ACTIVITY))
def test_every_launch_window_gives_the_answer_its_recording_holds(
    toolchain, tmp_path, profile, window
):
    """Each recorded window, end to end: the crashes the observer's own tests find, or clean.

    The early crash, the crash loop, the long trace, a same-app crash before
    the window and another app's crash in it included; the oracle is
    test_crash_observer's (CRASH_WINDOWS) and the recording's started pids.
    """
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, profile, None, window)
    activity = WINDOW_ACTIVITY[window]

    result = _run(toolchain, project, *(["--activity", activity] if activity else []))

    answer = _answer(result)
    started = entry["started_pids"][PACKAGE]
    if window in observed.CRASH_WINDOWS:
        assert result.returncode == 1, result.stdout + result.stderr
        assert (answer["stage"], answer["verdict"]) == ("observe", "crashed")
        assert [crash["pid"] for crash in answer["observation"]["crashes"]] == started
        assert all(crash["trace_complete"] for crash in answer["observation"]["crashes"])
        assert [error["pid"] for error in answer["errors"]] == started
    else:
        assert window in observed.CLEAN_WINDOWS
        assert result.returncode == 0, result.stdout + result.stderr
        assert (answer["stage"], answer["verdict"]) == (None, "clean")
        assert answer["errors"] == []
    assert answer["observation"]["reasons"] == []


def test_the_clean_line_bounds_the_claim_and_names_the_build(toolchain, tmp_path):
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project, json_mode=False)

    assert result.returncode == 0, result.stdout + result.stderr
    (line,) = result.stdout.splitlines()
    assert line.startswith("Run: OK"), line
    assert f"no Java (AndroidRuntime) crash of {PACKAGE}'s default-named process" in line
    assert "ANRs and native crashes were not assessed" in line
    assert _serial() in line
    assert line.endswith("]") and "[build-" in line


@pytest.mark.parametrize("profile", PROFILES)
def test_a_crash_on_launch_is_exit_1_at_observe_with_its_evidence(toolchain, tmp_path, profile):
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, profile, *CRASH)
    (started,) = entry["started_pids"][PACKAGE]
    fatal = _fatal(profile, CRASH[1])

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["success"], answer["stage"], answer["verdict"]) == (False, "observe", "crashed")
    (crash,) = answer["observation"]["crashes"]
    assert crash["pid"] == started == str(fatal.pid)
    assert crash["exception"] in fatal.message
    assert crash["trace_complete"] is True and crash["ended_by"]["what"] == "died"
    assert answer["errors"][0]["kind"] == "java_crash"
    assert answer["errors"][0]["pid"] == started
    launch = answer["launch"]
    assert launch["accepted"] and launch["stopped"] and launch["launcher"] is False
    (sent,) = _calls(toolchain, "am", "start")
    assert sent[sent.index("shell") :] == runs_launch_argv(profile, CRASH[0])


def test_the_crash_line_names_the_exception_and_the_next_command(toolchain, tmp_path):
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, "emulator-api35", *CRASH)
    (started,) = entry["started_pids"][PACKAGE]

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, json_mode=False)

    assert result.returncode == 1, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[0].startswith("Run: CRASHED at observe"), lines
    assert f"pid {started}" in lines[0] and "RuntimeException" in lines[0]
    assert printed_command(lines[-1], "build_and_test.py")[0] == "--get-errors"


def test_a_crash_whose_end_was_not_read_says_the_trace_may_be_cut(toolchain, tmp_path):
    """The crash window cut after the FATAL record (a truncation of its recorded bytes)."""
    profile = "emulator-api35"
    recorded = _profile(profile)
    frames = logcat.parse_frames(recorded.data(f"{CRASH[1]}.bin"))
    fatal = _fatal(profile, CRASH[1])
    (at,) = [i for i, (_, r) in enumerate(frames) if r == fatal]
    cut = b"".join(raw for raw, _ in frames[: at + 1])
    project = _project(toolchain, tmp_path)
    _device(toolchain, profile, *CRASH, records=cut)

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, json_mode=False)

    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.startswith("Run: CRASHED at observe")
    assert "the process's end was not in the window" in result.stdout
    (build_id,) = re.findall(r"build-\d{8}-\d{6}-[0-9a-f]{8}", result.stdout.splitlines()[0])
    shown = toolchain.run("build_and_test.py", "--get-errors", build_id)
    assert "its end not read" in shown.stdout
    assert "the process's end was not in the window, so it may go on" in shown.stdout


# --- the device, chosen before Gradle -------------------------------------------


@pytest.mark.parametrize(
    ("listing", "status", "naming"),
    [
        ("adb_devices_multiple", 1, "more than one"),
        (None, 3, "no device is ready"),
    ],
)
def test_the_device_is_chosen_before_gradle_runs(toolchain, tmp_path, listing, status, naming):
    project = _project(toolchain, tmp_path)
    answer = API35.text(listing) if listing else API35.lines("adb_devices_single")[0] + "\n"
    toolchain.install("adb", [Rule(("devices",), stdout=answer)])

    result = _run(toolchain, project)

    assert_refusal(result, json_mode=True, naming=(naming,), status=status)
    assert toolchain.calls("gradlew") == []
    assert not (toolchain.home / ".android-emulator-skill").exists()


# --- usage: refused before anything runs or is made ------------------------------

USAGE = {
    "with --test": ["--run", "--test"],
    "with --instrumented": ["--run", "--instrumented"],
    "--activity alone": ["--activity", CRASH_ACTIVITY],
    "--observe alone": ["--observe", "5"],
    "--suite with --run": ["--run", "--suite", "com.example.T"],
    "--run beside --get-errors": ["--run", "--get-errors", "build-20251028-143052-1a2b3c4d"],
    "--observe beside --list-builds": ["--observe", "5", "--list-builds"],
    "--activity beside --get-log": ["--activity", ".X", "--get-log", "build-x"],
    "--run beside an empty --get-errors": ["--run", "--get-errors", ""],
    "--run beside an empty --get-warnings": ["--run", "--get-warnings", ""],
    "--run beside an empty --get-log": ["--run", "--get-log", ""],
    "--observe too short": ["--run", "--observe", "2"],
    "--observe too long": ["--run", "--observe", "601"],
    "--observe nan": ["--run", "--observe", "nan"],
    "--observe inf": ["--run", "--observe", "inf"],
    "--observe a word": ["--run", "--observe", "soon"],
}


@pytest.mark.parametrize("argv", list(USAGE.values()), ids=list(USAGE))
def test_usage_errors_are_exit_2_before_anything_runs_or_is_made(toolchain, tmp_path, argv):
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CLEAN)
    wrapper = project / "gradlew"
    wrapper.chmod(0o644)

    result = toolchain.run("build_and_test.py", "--project", str(project), *argv, "--json")

    assert_refusal(result, json_mode=True, naming=("--",), status=2)
    assert toolchain.calls("gradlew") == [] and toolchain.calls("adb") == []
    assert not (toolchain.home / ".android-emulator-skill").exists()
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o644


def test_a_serial_with_run_is_the_device_every_call_goes_to(toolchain, tmp_path):
    """Two emulators listed (recorded); the one named is the one every device call goes to,
    by the transport it was listed on."""
    project = _project(toolchain, tmp_path)
    listing = API35.lines("adb_devices_multiple")
    named = listing[2].split()[0]
    assert named != _serial() and listing[1].split()[0] == _serial()
    listed = Rule(("devices",), stdout=API35.text("adb_devices_multiple"))
    _device(toolchain, "emulator-api35", *CLEAN, devices=listed)

    result = _run(toolchain, project, "--serial", named)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _answer(result)["serial"] == named
    (transport,) = re.findall(
        rf"^{re.escape(named)}\s.*\btransport_id:(\d+)", "\n".join(listing), re.M
    )
    device_calls = [call for call in toolchain.calls("adb") if "devices" not in call]
    assert device_calls and all(
        call[:2] == ["-t", transport] for call in device_calls
    ), device_calls


# --- each stage's failure, from recorded results ------------------------------------


def test_an_install_android_refuses_is_stage_install_and_nothing_is_launched(toolchain, tmp_path):
    install = ("emulator-api35", "adb_install_rt_unsigned")
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CLEAN, install=install)
    said = _profile(install[0]).text(f"{install[1]}_stderr").strip().splitlines()[-1]

    result = _run(toolchain, project)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["stage"], answer["verdict"]) == ("install", None)
    assert answer["install"]["installed"] is False and answer["install"]["reason"] == said
    assert answer["launch"]["attempted"] is False
    assert _calls(toolchain, "am", "start") == [] and _calls(toolchain, "logcat") == []


def test_a_package_with_no_launcher_activity_is_stage_launch(toolchain, tmp_path):
    project = _project(toolchain, tmp_path)
    none = Rule(("resolve-activity",), stdout=API35.text("resolve_activity_no_launcher"))
    _device(toolchain, "emulator-api35", *CLEAN, replace={"launcher": none})

    result = _run(toolchain, project)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert answer["stage"] == "launch" and answer["launch"]["attempted"] is False
    assert "--activity" in answer["launch"]["problem"]
    assert _calls(toolchain, "am", "start") == [] and _calls(toolchain, "logcat") == []


def test_an_activity_of_another_package_is_refused_before_anything_is_installed(
    toolchain, tmp_path
):
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project, "--activity", "com.example.other/.Main")

    payload = assert_refusal(result, json_mode=True, naming=("com.example.other",), status=1)
    assert payload["stage"] == "launch" and payload["build_id"]
    assert _calls(toolchain, "install") == []


def test_no_uid_for_the_user_refuses_the_window_before_the_launch(toolchain, tmp_path):
    """The package not listed for the current user (a recorded empty listing): identity unknown."""
    project = _project(toolchain, tmp_path)
    empty = Rule(("list", "packages", "--user"), stdout=API35.text("package_list_uid_user_missing"))
    _device(toolchain, "emulator-api35", *CLEAN, replace={"uid": empty})

    result = _run(toolchain, project)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["stage"], answer["verdict"]) == ("observe", "unknown")
    assert answer["launch"]["attempted"] is False
    assert answer["target"]["uid"] is None and answer["target"]["reason"]
    assert _calls(toolchain, "am", "start") == []
    (line,) = _run(toolchain, project, json_mode=False).stdout.splitlines()
    assert line.startswith("Run: UNKNOWN at observe") and "; nothing was launched [" in line, line


def test_a_launch_android_refused_with_no_crash_is_stage_launch(toolchain, tmp_path):
    """`am start` answers as for a class that does not exist; the window holds no start."""
    profile = "emulator-api35"
    recorded = _profile(profile)
    records = _opening(recorded.data(f"{CLEAN[1]}.bin"))
    missing = Rule(
        ("am", "start"),
        stdout=API35.text("am_start_wait_missing"),
        exit=_entry("emulator-api35", "am_start_wait_missing")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, profile, *CLEAN, replace={"launch": missing}, records=records)

    result = _run(toolchain, project)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["stage"], answer["verdict"]) == ("launch", "unknown")
    assert answer["launch"]["attempted"] and answer["launch"]["accepted"] is False
    assert answer["launch"]["error"]


@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_a_launch_that_ended_as_a_lost_shell_is_not_said_refused(toolchain, tmp_path, json_mode):
    """`am start` ends 255 saying nothing, as adb ends a shell whose device went away
    (recorded): stage launch, exit 1, and whether Android accepted it is not known."""
    profile = "emulator-api35"
    records = _opening(_profile(profile).data(f"{CLEAN[1]}.bin"))
    lost = Rule(
        ("am", "start"),
        stdout=API35.text("adb_shell_lost_mid_command"),
        exit=_entry("emulator-api35", "adb_shell_lost_mid_command")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, profile, *CLEAN, replace={"launch": lost}, records=records)

    result = _run(toolchain, project, json_mode=json_mode)

    assert result.returncode == 1, result.stdout + result.stderr
    if json_mode:
        answer = _answer(result)
        assert (answer["stage"], answer["verdict"]) == ("launch", "unknown")
        launch = answer["launch"]
        assert launch["accepted"] is None and launch["timed_out"] is False
        assert launch["output"]["returncode"] == 255
    else:
        (line,) = result.stdout.splitlines()
        assert line.startswith("Run: FAILED at launch on "), line
        assert "exit 255" in line and "whether Android accepted the launch is not known" in line


@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_a_launch_android_accepted_before_its_device_went_away_is_not_said_refused(
    toolchain, tmp_path, json_mode
):
    """The clean run's own `Status: ok` answer, ending 255 as adb ends a shell whose device
    went away (both recorded): Android accepted it and the call failed. Stage launch."""
    profile = "emulator-api35"
    records = _opening(_profile(profile).data(f"{CLEAN[1]}.bin"))
    said = API35.text(CLEAN[0])
    assert "Status: ok" in said
    ok = Rule(
        ("am", "start"),
        stdout=said,
        exit=_entry(profile, "adb_shell_lost_mid_command")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, profile, *CLEAN, replace={"launch": ok}, records=records)

    result = _run(toolchain, project, json_mode=json_mode)

    assert result.returncode == 1, result.stdout + result.stderr
    if json_mode:
        answer = _answer(result)
        assert answer["stage"] == "launch"
        launch = answer["launch"]
        assert (launch["accepted"], launch["status"]) == (True, "ok")
        assert launch["output"]["returncode"] == 255
    else:
        (line,) = result.stdout.splitlines()
        assert line.startswith("Run: FAILED at launch on "), line
        assert "Android accepted the launch" in line and "exit 255" in line, line


@pytest.mark.parametrize(
    ("launch", "said"),
    [
        ("adb_shell_lost_mid_command", "whether Android accepted the launch is not known"),
        (CLEAN[0], "Android accepted the launch (Status: ok), but `am start` ended exit 255"),
    ],
    ids=["no-answer", "status-ok"],
)
def test_a_device_gone_after_a_launch_that_failed_says_how_the_launch_ended(
    toolchain, tmp_path, launch, said
):
    """`am start` ends 255 (saying nothing, or after `Status: ok`), then the window's next
    read finds the transport gone (all recorded): exit 3, and the text says what was known
    of the launch, as the JSON does."""
    profile = "emulator-api35"
    records = _profile(profile).data(CLEAN[1] + ".bin")
    ended = Rule(
        ("am", "start"),
        stdout=API35.text(launch),
        exit=_entry(profile, "adb_shell_lost_mid_command")["exit_status"],
    )
    window = (
        Rule(("logcat", "-d", "-T"), buffered=_opening(records), once=True),
        Rule(
            ("logcat", "-d", "-T"),
            stderr=API35.text("adb_shell_transport_not_found"),
            exit=_entry(profile, "adb_shell_transport_not_found")["exit_status"],
        ),
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, profile, *CLEAN, replace={"launch": ended}, boot=window)

    result = _run(toolchain, project, json_mode=False)

    assert result.returncode == 3, result.stdout + result.stderr
    assert said in result.stderr, result.stderr


def test_a_crash_beside_a_launch_with_no_known_answer_says_so(toolchain, tmp_path):
    lost = Rule(
        ("am", "start"),
        stdout=API35.text("adb_shell_lost_mid_command"),
        exit=_entry("emulator-api35", "adb_shell_lost_mid_command")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CRASH, replace={"launch": lost})

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, json_mode=False)

    assert result.returncode == 1, result.stdout + result.stderr
    first = result.stdout.splitlines()[0]
    assert first.startswith("Run: CRASHED at observe"), first
    assert "whether Android accepted the launch is not known" in first, first
    assert "not accepted" not in first, first


def test_a_crash_beside_a_launch_accepted_before_its_device_went_away_says_both(
    toolchain, tmp_path
):
    """The crash window's own `Status: ok` answer, ending 255 as adb ends a shell whose
    device went away (both recorded): the crash, and the launch's failed call."""
    said = API35.text(CRASH[0])
    assert "Status: ok" in said
    ok = Rule(
        ("am", "start"),
        stdout=said,
        exit=_entry("emulator-api35", "adb_shell_lost_mid_command")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CRASH, replace={"launch": ok})

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, json_mode=False)

    assert result.returncode == 1, result.stdout + result.stderr
    first = result.stdout.splitlines()[0]
    assert first.startswith("Run: CRASHED at observe"), first
    assert "Android accepted the launch (Status: ok), but `am start` ended exit 255" in first


def test_a_crash_beside_a_failed_launch_keeps_both(toolchain, tmp_path):
    """The crash window, with `am start`'s answer for a missing class: both are kept."""
    missing = Rule(
        ("am", "start"),
        stdout=API35.text("am_start_wait_missing"),
        exit=_entry("emulator-api35", "am_start_wait_missing")["exit_status"],
    )
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CRASH, replace={"launch": missing})

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["stage"], answer["verdict"]) == ("observe", "crashed")
    assert answer["launch"]["accepted"] is False and answer["launch"]["error"]


def test_another_boot_at_the_close_is_unknown(toolchain, tmp_path):
    """The boot id read at the close is the other profile's recording."""
    other = _profile("emulator-api33").text("boot_id")
    assert other != API35.text("boot_id")
    project = _project(toolchain, tmp_path)
    same = Rule(("cat", dump_read.BOOT_ID_PATH), stdout=API35.text("boot_id"), once=True)
    closed = Rule(("cat", dump_read.BOOT_ID_PATH), stdout=other, once=True)
    # Chosen before Gradle, again before the install, at the window's open; then the close.
    # Chosen, the install, the window's open, the launch, then the close.
    _device(toolchain, "emulator-api35", *CLEAN, boot=(same, same, same, same, closed))

    result = _run(toolchain, project)

    assert result.returncode == 1, result.stdout + result.stderr
    answer = _answer(result)
    assert (answer["stage"], answer["verdict"]) == ("observe", "unknown")
    assert [r["code"] for r in answer["observation"]["reasons"]] == ["rebooted"]


def test_another_device_on_the_serial_after_the_build_is_not_installed_on(toolchain, tmp_path):
    """The emulator chosen closed during the build and another took its serial: exit 3.

    Its boot id is read before Gradle starts and again before the install;
    the other profile's recording stands for the emulator that replaced it.
    """
    other = _profile("emulator-api33").text("boot_id")
    project = _project(toolchain, tmp_path)
    chosen = Rule(("cat", dump_read.BOOT_ID_PATH), stdout=API35.text("boot_id"), once=True)
    replaced = Rule(("cat", dump_read.BOOT_ID_PATH), stdout=other, once=True)
    _device(toolchain, "emulator-api35", *CLEAN, boot=(chosen, replaced))

    result = _run(toolchain, project)

    assert result.returncode == 3, result.stdout + result.stderr
    answer = _answer(result)
    assert answer["stage"] == "install"
    assert "another boot" in json.dumps(answer)
    assert _calls(toolchain, "install") == []
    assert _calls(toolchain, "am", "start") == []
    tools = _tools_in_order(toolchain)
    boots = [n for n, (tool, argv) in enumerate(tools) if dump_read.BOOT_ID_PATH in argv]
    gradle = [n for n, (tool, _) in enumerate(tools) if tool == "gradlew"]
    assert len(boots) == 2 and gradle and boots[0] < gradle[0] < boots[1]


def test_every_call_of_a_run_on_the_device_goes_by_its_transport(toolchain, tmp_path):
    """A device that reconnects, reboots or is replaced on the serial gets another transport
    id, so a call bound to the first one is answered by no device."""
    (transport,) = re.findall(r"\btransport_id:(\d+)", API35.text("adb_devices_single"))
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project)

    assert result.returncode == 0, result.stdout + result.stderr
    on_device = [argv for tool, argv in _tools_in_order(toolchain) if tool == "adb"]
    on_device = [argv for argv in on_device if argv[:1] != ["devices"]]
    assert on_device and all(argv[:2] == ["-t", transport] for argv in on_device), on_device


def test_a_device_gone_before_the_build_is_exit_3_and_nothing_is_built(toolchain, tmp_path):
    project = _project(toolchain, tmp_path)
    gone = Rule(
        ("cat", dump_read.BOOT_ID_PATH),
        stderr=API35.text("adb_shell_device_not_found"),
        exit=1,
    )
    _device(toolchain, "emulator-api35", *CLEAN, boot=(gone,))

    result = _run(toolchain, project)

    assert result.returncode == 3, result.stdout + result.stderr
    assert not toolchain.calls("gradlew")


def test_a_boot_that_changed_by_the_window_s_open_is_not_launched(monkeypatch):
    """Between the install and the launch: the observer's own read at its open is checked too."""
    ops = _Ops("emulator-api35", *CLEAN, boots=["another boot id", "another boot id"])

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("observe", 3)
    assert not record.launch_sent


def test_a_boot_that_changed_is_said_before_system_server_is_asked(monkeypatch):
    """A replacement whose system_server cannot be read is still another device: exit 3."""
    ops = _Ops("emulator-api35", *CLEAN, boots=["another boot id"], server_unread=True)

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("observe", 3)
    assert record.window_refused is None and not record.launch_sent


def test_a_boot_that_changed_after_the_window_opened_is_not_launched(monkeypatch):
    """The serial is read again right before ``am start -S``: a swap since the open is seen."""
    ops = _Ops("emulator-api35", *CLEAN, launch_boot="another boot id")

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("launch", 3)
    assert not record.launch_sent and record.launch is None
    assert ops.device_boot_reads == 2


def test_a_boot_that_changed_before_the_install_is_not_installed_on(monkeypatch):
    ops = _Ops("emulator-api35", *CLEAN, install_boot="another boot id")

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("install", 3)
    assert record.install is None and not record.launch_sent


# --- the record kept: the cache --------------------------------------------------


@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_a_failed_cache_write_keeps_the_answer_and_prints_no_id(toolchain, tmp_path, json_mode):
    """The cache directory read-only: the crash and exit 1 stand, with no id and no next step."""
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", *CRASH)
    cache = toolchain.home / ".android-emulator-skill" / "cache"
    cache.mkdir(parents=True)
    cache.chmod(0o500)
    try:
        result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, json_mode=json_mode)
    finally:
        cache.chmod(0o700)

    assert result.returncode == 1, result.stdout + result.stderr
    assert list(cache.iterdir()) == []
    assert "build-" not in result.stdout + result.stderr  # no id, not even a would-be one
    if json_mode:
        answer = _answer(result)
        assert answer["build_id"] is None and answer["cache_error"]
        assert (answer["stage"], answer["verdict"]) == ("observe", "crashed")
        return
    assert result.stdout.startswith("Run: CRASHED at observe")
    assert "not cached" in result.stdout and "build-" not in result.stdout
    assert "--get-errors" not in result.stdout


def test_both_gradle_runs_are_kept_under_one_id_when_the_resolver_asked_again(toolchain, tmp_path):
    """No --module: the plain build, then the resolver's own run, asked where :app builds."""
    project = _project(toolchain, tmp_path, located=False)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project, module=False)

    assert result.returncode == 0, result.stdout + result.stderr
    answer = _answer(result)
    assert [len(run["tasks"]) for run in answer["gradle"]["runs"]] == [1, 4]
    assert answer["gradle"]["apk_run"] == 1
    log = json.loads(
        toolchain.run("build_and_test.py", "--get-log", answer["build_id"], "--json").stdout
    )["log"]
    first, second = _gradle("assemble_debug.txt"), _gradle("assemble_debug_located_rerun.txt")
    assert first.strip() in log
    assert second.replace(SCAFFOLD, str(project)).strip() in log
    assert log.index(first.strip()) < log.index("buildDir:")


def test_no_cap_cuts_a_crash(toolchain, tmp_path):
    """The crash loop's three crashes under a cap of one error: all three, in the answer and the cache."""
    window = "launch_crash_loop_records"
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, "emulator-api35", None, window)
    started = entry["started_pids"][PACKAGE]
    assert len(started) == 3

    result = _run(toolchain, project, "--activity", CRASH_ACTIVITY, ANDROID_EMU_BUILD_JSON_CAP="1")

    answer = _answer(result)
    assert [error["pid"] for error in answer["errors"]] == started
    cached = toolchain.run(
        "build_and_test.py",
        "--get-errors",
        answer["build_id"],
        "--json",
        ANDROID_EMU_BUILD_JSON_CAP="1",
    )
    assert [error["pid"] for error in json.loads(cached.stdout)] == started
    shown = toolchain.run(
        "build_and_test.py", "--get-errors", answer["build_id"], ANDROID_EMU_BUILD_VERBOSE_CAP="1"
    )
    assert all(f"pid {pid} of {PACKAGE}" in shown.stdout for pid in started), shown.stdout


def test_get_errors_shows_the_crash_with_its_device_process_and_trace(toolchain, tmp_path):
    project = _project(toolchain, tmp_path)
    entry = _device(toolchain, "emulator-api35", *CRASH)
    (started,) = entry["started_pids"][PACKAGE]
    fatal = _fatal("emulator-api35", CRASH[1])
    run = _answer(_run(toolchain, project, "--activity", CRASH_ACTIVITY))

    shown = toolchain.run("build_and_test.py", "--get-errors", run["build_id"])

    assert shown.returncode == 0, shown.stdout + shown.stderr
    first = shown.stdout.split("\n\n")[1]
    assert run["observation"]["crashes"][0]["exception"] in first
    assert f"pid {started}" in first and _serial() in first
    top = run["observation"]["crashes"][0]["frames"][0]
    assert top in first and top.split("(")[0] in fatal.message
    # The trace as the record holds it, in its order: a cause before its own frames.
    at = 0
    for line in fatal.message.removesuffix("\n").split("\n"):
        at = first.index(line.replace("\t", "    "), at) + 1
    assert "Caused by: " in first


# --- in process: device loss, and the order outcomes are decided in ---------------


class _Ops:
    """The device operations, answering from recordings or raising a recorded device error."""

    def __init__(
        self,
        profile: str,
        launch: str,
        window: str,
        *,
        lost: str | None = None,
        error: Exception | None = None,
        timed_out: tuple[str, ...] = (),
        open_refused: Exception | None = None,
        read_refused: Exception | None = None,
        boots: list | None = None,
        install_boot: str = "boot",
        launch_boot: str = "boot",
        server_unread: bool = False,
    ):
        self.profile, self.window = profile, window
        self.install_boot = install_boot
        self.launch_boot = launch_boot
        self.device_boot_reads = 0
        self.server_unread = server_unread
        self.entry = _entry(profile, window)
        self.recorded = _profile(profile)
        self.launch_name = launch
        self.lost = lost
        self.error = error
        self.timed_out = timed_out
        self.open_refused = open_refused
        self.read_refused = read_refused
        self.boots = boots
        self.clock = observed.Clock()

    def _gone(self, step: str) -> None:
        if self.lost == step:
            if self.error is not None:
                raise self.error
            said = API35.text("adb_shell_device_not_found")
            error = adb_exec.classify_device_error(said, _serial())
            assert error is not None
            raise error

    def boot_id(self, serial):
        """The boot read before the install, then before the launch; the window's own
        reads are the observer's."""
        self.device_boot_reads += 1
        return self.install_boot if self.device_boot_reads == 1 else self.launch_boot

    def install(self, serial, apk, **_):
        self._gone("install")
        call = app_ops.AdbCall(["adb"], 0, API35.text("adb_install_rt_replace"))
        return app_ops.InstallResult(apk, call, installed=True)

    def target_user(self, serial, package):
        return app_ops.TargetUser(0, _uid(self.entry), None, ())

    def resolve_launcher(self, serial, package):
        if "launcher" in self.timed_out:
            call = app_ops.AdbCall(["adb", "shell", "cmd", "package"], None, timeout=10)
            return app_ops.LauncherResolution(package, None, call)
        stdout = self.entry["resolve_launcher"]["stdout"]
        call = app_ops.AdbCall(["adb"], 0, stdout)
        return app_ops.LauncherResolution(
            package, app_ops.parse_resolved_component(stdout, package), call
        )

    def launch(self, serial, component, *, user, stop, categories, timeout):
        self._gone("launch")
        if "launch" in self.timed_out:
            call = app_ops.AdbCall(["adb", "shell", "am", "start"], None, timeout=timeout)
            return app_ops.LaunchResult(component, user, call, app_ops.parse_am_start(""))
        text = self.recorded.text(self.launch_name)
        call = app_ops.AdbCall(["adb"], 0, text)
        return app_ops.LaunchResult(component, user, call, app_ops.parse_am_start(text))

    def observer(self, serial, package, uid):
        entry, records = observed._window(self.profile, self.window)
        script: list = [records]
        if self.lost == "observe":
            said = API35.text("adb_shell_device_not_found")
            script.append(dump_read.DeviceGoneError(adb_exec.classify_device_error(said, serial)))
        if self.read_refused is not None:
            script.append(self.read_refused)
        boots = {} if self.boots is None else {"boots": self.boots}
        if self.server_unread:
            boots["system_server_pid"] = lambda serial, **_: None
        if self.open_refused is not None:
            refused = dump_read.ReadRefusedError("the boot could not be read", "retry")
            refused.__cause__ = self.open_refused
            boots = {"boots": [refused, "boot"]}
        return observed._observer(
            entry, observed.Replay(self.clock, script, 0.0), self.clock, **boots
        )

    def now(self):
        return self.clock()


def _in_process(monkeypatch, ops: _Ops, *, activity: str | None = None, seconds: float = 5):
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: [])
    runner = _FakeRunner()
    device = run_mod.Device(
        boot_id=ops.boot_id,
        install=ops.install,
        target_user=ops.target_user,
        resolve_launcher=ops.resolve_launcher,
        launch=ops.launch,
        observer=ops.observer,
        clock=ops.now,
    )
    return run_mod.run_app(
        runner,
        _serial(),
        boot="boot",  # what the observer's own reads answer (test_crash_observer._observer)
        clean=False,
        activity=activity,
        observe=seconds,
        device=device,
    )


class _FakeRunner:
    """A runner whose one build and APK are the recorded located debug build's."""

    def build(self, clean=False, *, locate=False):
        return _built()

    def resolve_apk(self, result):
        apk = ResolvedApk(
            apk=Path("/proj/app/build/outputs/apk/debug/app-debug.apk"),
            application_id=PACKAGE,
            variant="debug",
            module=":app",
            build_dir=Path("/proj/app/build"),
            pointer=Path("/proj/redirect.txt"),
            metadata=Path("/proj/output-metadata.json"),
            element_type="SINGLE",
            filters=[],
            packaging_task=":app:packageDebug",
            reused=False,
        )
        return LocatedApk(apk, result)


def _built() -> BuildResult:
    return BuildResult(
        success=True,
        stdout=_gradle("assemble_debug_located.txt"),
        stderr="",
        errors=[],
        warnings=[],
        failed_tasks=[],
        test_results=None,
        variant="debug",
        module=":app",
        tasks=["assembleDebug"],
        duration=1.0,
        returncode=0,
    )


@pytest.mark.parametrize("step", ["install", "launch"])
def test_a_device_lost_at_a_step_is_exit_3_at_that_stage(monkeypatch, step):
    ops = _Ops("emulator-api35", *CRASH, lost=step)

    record = _in_process(monkeypatch, ops, activity=CRASH_ACTIVITY)

    assert run_mod.decide(record) == (step, 3)
    assert record.crashes == []


def test_a_device_lost_after_a_crash_was_read_keeps_the_crash_and_is_exit_3(monkeypatch):
    ops = _Ops("emulator-api35", *CRASH, lost="observe")

    record = _in_process(monkeypatch, ops, activity=CRASH_ACTIVITY)

    assert run_mod.decide(record) == ("observe", 3)
    (crash,) = record.crashes
    assert crash.pid in _entry("emulator-api35", CRASH[1])["started_pids"][PACKAGE]


# The precedence, as a table: each row a record's facts, and the stage and exit.
PRECEDENCE = [
    # device lost, crash verified, launch accepted, window verdict -> stage, exit
    (True, True, True, crash_observer.CRASHED, ("observe", 3)),
    (True, False, True, crash_observer.UNKNOWN, ("observe", 3)),
    (False, True, False, crash_observer.CRASHED, ("observe", 1)),
    (False, True, True, crash_observer.CRASHED, ("observe", 1)),
    (False, False, False, crash_observer.UNKNOWN, ("launch", 1)),
    (False, False, False, crash_observer.CLEAN, ("launch", 1)),
    (False, False, True, crash_observer.UNKNOWN, ("observe", 1)),
    (False, False, True, crash_observer.CLEAN, (None, 0)),
]


@pytest.mark.parametrize(("lost", "crashed", "accepted", "verdict", "expected"), PRECEDENCE)
def test_the_order_outcomes_are_decided_in(monkeypatch, lost, crashed, accepted, verdict, expected):
    window = CRASH if crashed else CLEAN
    ops = _Ops("emulator-api35", *window)
    record = _in_process(monkeypatch, ops, activity=None if not crashed else CRASH_ACTIVITY)
    assert (record.crashes != []) is crashed
    observation = dataclasses.replace(record.observation, verdict=verdict)
    if lost:
        said = API35.text("adb_shell_device_not_found")
        observation = dataclasses.replace(
            observation,
            device_lost=dump_read.DeviceGoneError(adb_exec.classify_device_error(said, _serial())),
        )
    launch = record.launch
    if not accepted:
        text = API35.text("am_start_wait_missing")
        launch = app_ops.LaunchResult(
            launch.requested, 0, app_ops.AdbCall(["adb"], 1, text), app_ops.parse_am_start(text)
        )
    record = dataclasses.replace(record, observation=observation, launch=launch)

    assert run_mod.decide(record) == expected


# --- round 1 of review: what a run must not lose or misname -------------------------


def test_an_artifact_refusal_keeps_the_run_answer_and_caches_why(toolchain, tmp_path):
    """The APK the build named, gone from disk: stage artifact, and the run's answer kept."""
    project = _project(toolchain, tmp_path)
    (project / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk").unlink()
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project)

    payload = assert_refusal(result, json_mode=True, naming=("stage artifact",), status=1)
    assert payload["stage"] == "artifact" and payload["build_id"]
    assert payload["serial"] == _serial() and payload["gradle"]["runs"]
    assert payload["artifact"]["reason"] == payload["reason"]
    cached = BuildResultCache(str(toolchain.home / ".android-emulator-skill" / "cache"))
    run = cached.get(payload["build_id"])["run"]
    assert run["stage"] == "artifact" and run["artifact"]["reason"] == payload["reason"]
    assert _calls(toolchain, "install") == []


def test_the_resolvers_failed_second_gradle_run_keeps_its_errors(toolchain, tmp_path):
    """The build passes; the run the resolver asked for fails (a recorded Kotlin error)."""
    failed = Rule((":app:properties",), stdout=_gradle("gradle_kotlin_compile_error.txt"), exit=1)
    project = _project(toolchain, tmp_path, located=False, rerun=failed)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project, module=False)

    payload = assert_refusal(result, json_mode=True, naming=("stage artifact",), status=1)
    assert [run["returncode"] for run in payload["gradle"]["runs"]] == [0, 1]
    shown = toolchain.run("build_and_test.py", "--get-errors", payload["build_id"], "--json")
    errors = json.loads(shown.stdout)
    failed_task = "Task :kotlin-error:compileKotlin FAILED"
    assert failed_task in _gradle("gradle_kotlin_compile_error.txt")
    assert failed_task in [error["message"] for error in errors], errors


def test_every_line_of_a_long_trace_is_shown_whatever_the_cap(toolchain, tmp_path):
    window = "launch_crash_long_trace_records"
    project = _project(toolchain, tmp_path)
    _device(toolchain, "emulator-api35", None, window)
    answer = _answer(_run(toolchain, project, "--activity", WINDOW_ACTIVITY[window]))
    (crash,) = answer["observation"]["crashes"]
    assert len(crash["trace"]) > 100

    for cap in ("50", "1"):
        shown = toolchain.run(
            "build_and_test.py",
            "--get-errors",
            answer["build_id"],
            ANDROID_EMU_BUILD_VERBOSE_CAP=cap,
        )
        printed = shown.stdout.splitlines()
        expected = [f"   {line.replace(chr(9), '    ')}" for line in crash["trace"]]
        at = printed.index(expected[0])
        assert printed[at : at + len(expected)] == expected
        assert len(set(expected)) < len(expected)  # the recursion's frames, each kept


@pytest.mark.parametrize(
    ("said", "status"),
    [("adb_more_than_one_device", 1), ("adb_shell_device_not_found", 3)],
)
def test_an_adb_error_at_install_has_the_exit_its_kind_has(monkeypatch, said, status):
    """Only a device that went is exit 3; adb saying it cannot choose one is 1, as everywhere."""
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: [])
    error = adb_exec.classify_device_error(API35.text(said), _serial())
    assert error is not None
    ops = _Ops("emulator-api35", *CLEAN, lost="install", error=error)

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("install", status)


def test_adb_gone_after_the_build_is_kept_at_its_stage(monkeypatch):
    """adb itself unavailable at install: stage install, exit 1, not raised past the save."""
    error = adb_exec.AdbNotInstalledError("adb not found on PATH")
    ops = _Ops("emulator-api35", *CLEAN, lost="install", error=error)

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("install", 1)
    assert run_mod.answer(record, error_cap=50)["adb_error"]["stage"] == "install"


def test_a_launcher_lookup_that_timed_out_is_not_called_no_launcher(monkeypatch):
    ops = _Ops("emulator-api35", *CLEAN, timed_out=("launcher",))

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("launch", 1)
    assert "did not answer" in record.launch_problem
    assert "has no activity" not in record.launch_problem
    launch = run_mod.answer(record, error_cap=50)["launch"]
    assert launch["lookup"]["timed_out"] is True


def test_a_launch_lost_after_it_was_sent_says_it_was_attempted(monkeypatch):
    ops = _Ops("emulator-api35", *CLEAN, lost="launch")

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("launch", 3)
    assert run_mod.answer(record, error_cap=50)["launch"]["attempted"] is True


def _main(monkeypatch, tmp_path, record, *argv, choose=None, home=True, lookups=0):
    """build_and_test.main over a run ``record`` made in process; HOME is ``tmp_path``.

    ``home=False``: HOME unset, and the account lookup for the uid answers ``tmp_path`` for
    its first ``lookups`` calls, then finds no entry -- with 0, there is no home at all, as
    for a container's arbitrary uid.
    """
    import pwd

    import build_and_test

    if home:
        monkeypatch.setenv("HOME", str(tmp_path))
    else:
        monkeypatch.delenv("HOME", raising=False)
        left = [lookups]

        def lookup(uid):
            if left[0] <= 0:
                raise KeyError(f"getpwuid(): uid not found: {uid}")
            left[0] -= 1
            # Made here, not read from the host: a host whose uid has no entry runs this too.
            return pwd.struct_passwd(("tester", "x", uid, 0, "", str(tmp_path), "/bin/sh"))

        monkeypatch.setattr(pwd, "getpwuid", lookup)
    monkeypatch.setattr(
        build_and_test, "resolve_run_device", choose or (lambda serial: record.serial)
    )
    monkeypatch.setattr(build_and_test.app_run, "chosen_boot", lambda serial: "boot")
    monkeypatch.setattr(build_and_test, "BuildRunner", lambda *a, **k: _FakeRunner())
    monkeypatch.setattr(build_and_test.app_run, "run_app", lambda *a, **k: record)
    return build_and_test.main(["--project", str(tmp_path), "--run", *argv])


@pytest.mark.parametrize(
    ("window", "lost", "status", "stage"),
    [(CLEAN, None, 0, None), (CRASH, None, 1, "observe"), (CRASH, "observe", 3, "observe")],
    ids=["clean", "crashed", "lost-after-a-crash"],
)
def test_a_run_with_no_home_to_cache_under_keeps_its_answer(
    monkeypatch, tmp_path, capsys, window, lost, status, stage
):
    """With no home, ``~`` names no directory and ``Path.expanduser`` raises RuntimeError, not
    the OSError of a save that failed. The run is over by then: its verdict and exit status
    stand, with no id and the reason said."""
    from common.cache_utils import default_cache_dir

    activity = CRASH_ACTIVITY if window == CRASH else None
    ops = _Ops("emulator-api35", *window, **({"lost": lost} if lost else {}))
    record = _in_process(monkeypatch, ops, activity=activity)
    argv = [*(["--activity", activity] if activity else []), "--json"]

    try:
        got = _main(monkeypatch, tmp_path, record, *argv, home=False)
    except cli.Failure as failure:
        got, answer = cli.exit_code_for(failure), failure.details
    else:
        answer = json.loads(capsys.readouterr().out)
    with pytest.raises(RuntimeError):
        default_cache_dir()  # what the run met: no home here

    assert (got, answer["stage"]) == (status, stage), answer
    assert answer["build_id"] is None and "home directory" in answer["cache_error"], answer
    crashes = len(record.crashes)
    assert crashes == (1 if window == CRASH else 0)
    assert len(answer["errors"]) >= crashes  # a crash read is kept in the answer


def test_a_run_s_save_resolves_its_cache_directory_once(monkeypatch, tmp_path, capsys):
    """The save resolves ``~`` once and caches there. Asked a second time, a lookup that
    stopped answering lost a run the first answer had a place for."""
    record = _in_process(monkeypatch, _Ops("emulator-api35", *CLEAN))

    status = _main(monkeypatch, tmp_path, record, "--json", home=False, lookups=1)

    answer = json.loads(capsys.readouterr().out)
    assert (status, answer["cache_error"]) == (0, None), answer
    assert answer["build_id"], answer
    assert (tmp_path / ".android-emulator-skill" / "cache").is_dir()


def test_a_device_lost_after_a_crash_still_gives_the_command_that_opens_it(
    monkeypatch, tmp_path, capsys
):
    record = _in_process(monkeypatch, _Ops("emulator-api35", *CRASH, lost="observe"))
    assert record.crashes

    with pytest.raises(cli.Failure) as raised:
        _main(monkeypatch, tmp_path, record, "--activity", CRASH_ACTIVITY)

    assert cli.exit_code_for(raised.value) == 3
    build_id = raised.value.details["build_id"]
    assert build_id and f"--get-errors {build_id}" in raised.value.remedy
    assert printed_command(raised.value.remedy, "build_and_test.py")[:2] == [
        "--get-errors",
        build_id,
    ]


def test_the_transport_a_run_was_bound_to_is_not_kept_after_it(monkeypatch, tmp_path, capsys):
    """A caller that runs the script in its own process keeps no binding, even when the
    run ends in a refusal: the next call for the serial names the serial again."""
    from common import adb_exec

    record = _in_process(monkeypatch, _Ops("emulator-api35", *CRASH, lost="observe"))

    def chosen(serial):
        adb_exec.bind_transport(record.serial, "7")
        return record.serial

    with pytest.raises(cli.Failure):
        _main(monkeypatch, tmp_path, record, "--activity", CRASH_ACTIVITY, choose=chosen)

    assert adb_exec.target_args(record.serial) == ["-s", record.serial]


@pytest.mark.parametrize("window", [CLEAN, CRASH])
def test_a_launch_that_timed_out_says_so_and_is_still_watched(
    monkeypatch, tmp_path, capsys, window
):
    crashed = window == CRASH
    activity = CRASH_ACTIVITY if crashed else None
    ops = _Ops("emulator-api35", *window, timed_out=("launch",))
    record = _in_process(monkeypatch, ops, activity=activity)

    status = _main(monkeypatch, tmp_path, record, *(["--activity", activity] if activity else []))

    lines = capsys.readouterr().out.splitlines()
    assert status == 1 and record.observation is not None and record.observation.reads > 0
    assert f"did not answer within {run_mod.LAUNCH_TIMEOUT}s" in lines[0], lines
    assert "None" not in lines[0] and "not accepted" not in lines[0], lines
    if crashed:
        (crash,) = record.crashes
        assert lines[0].startswith("Run: CRASHED at observe") and f"pid {crash.pid}" in lines[0]
        assert printed_command(lines[-1], "build_and_test.py")[0] == "--get-errors"
    else:
        assert lines[0].startswith("Run: FAILED at launch")
    answer = run_mod.answer(record, error_cap=50)["launch"]
    assert answer["timed_out"] is True and answer["accepted"] is None


def test_adb_missing_when_the_window_opens_is_an_adb_error_and_nothing_is_launched(monkeypatch):
    """The boot read refused because adb could not run: kept as the adb error at observe."""
    cause = adb_exec.AdbNotInstalledError("adb not found on PATH")
    ops = _Ops("emulator-api35", *CLEAN, open_refused=cause)

    record = _in_process(monkeypatch, ops)

    assert run_mod.decide(record) == ("observe", 1)
    assert record.stopped_by == ("observe", cause) and record.launch_sent is False
    assert run_mod.answer(record, error_cap=50)["adb_error"]["type"] == "AdbNotInstalledError"


def test_adb_failing_at_the_closing_boot_read_outranks_a_launch_not_accepted(monkeypatch):
    cause = adb_exec.AdbTimeoutError("adb shell cat timed out after 5s")
    refused = dump_read.ReadRefusedError("the boot could not be read", "retry")
    refused.__cause__ = cause
    ops = _Ops("emulator-api35", *CLEAN, boots=["boot", refused])
    record = _in_process(monkeypatch, ops)
    text = API35.text("am_start_wait_missing")
    launch = app_ops.LaunchResult(
        record.launch.requested, 0, app_ops.AdbCall(["adb"], 1, text), app_ops.parse_am_start(text)
    )
    record = dataclasses.replace(record, launch=launch)

    assert run_mod.decide(record) == ("observe", 1)
    assert run_mod.answer(record, error_cap=50)["adb_error"]["type"] == "AdbTimeoutError"


def test_adb_failing_mid_window_outranks_a_launch_not_accepted(monkeypatch):
    """A read refused for an adb error after the launch: the adb error, as a device lost would."""
    cause = adb_exec.AdbNotInstalledError("adb not found on PATH")
    refused = dump_read.ReadRefusedError("a read failed", "retry")
    refused.__cause__ = cause
    ops = _Ops("emulator-api35", *CLEAN, read_refused=refused)
    record = _in_process(monkeypatch, ops)
    text = API35.text("am_start_wait_missing")
    launch = app_ops.LaunchResult(
        record.launch.requested, 0, app_ops.AdbCall(["adb"], 1, text), app_ops.parse_am_start(text)
    )
    record = dataclasses.replace(record, launch=launch)

    assert run_mod.decide(record) == ("observe", 1)
    assert record.stopped_by == ("observe", cause)


def test_two_alike_diagnostics_of_one_build_are_both_kept(toolchain, tmp_path):
    """javac's two unresolved symbols on one line parse alike (recorded); each is an error."""
    log = _gradle("gradle_javac_compile_error.txt")
    failed = Rule((":app:properties",), stdout=log, exit=1)
    project = _project(toolchain, tmp_path, rerun=failed)
    _device(toolchain, "emulator-api35", *CLEAN)

    result = _run(toolchain, project)

    answer = _answer(result)
    assert answer["stage"] == "build" and result.returncode == 1
    parsed = parse_build_output(log, "")["errors"]
    assert len(parsed) == 4 and answer["errors"] == parsed
    symbols = [e for e in answer["errors"] if e["message"] == "cannot find symbol"]
    assert len(symbols) == 2 and symbols[0] == symbols[1]
    shown = toolchain.run("build_and_test.py", "--get-errors", answer["build_id"], "--json")
    assert json.loads(shown.stdout) == answer["errors"]
    text = _run(toolchain, project, json_mode=False)
    assert f"({len(answer['errors'])} errors," in text.stdout.splitlines()[0]
