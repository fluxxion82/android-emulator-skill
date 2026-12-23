"""What `build_and_test --run` will read, as recorded before any of it is parsed.

v0.11.0 builds `--run` (build, find the APK, install, launch, watch for a
crash) in stages, and its plan records each tool's answer first (PR 2) so the
resolver and the stages are written against ground truth. No parser exists yet
for any of this; these tests state what the recordings show and pin the facts
the later PRs rest on:

- which APK a build produced is what its ``output-metadata.json`` names, not
  what is on disk or how new it is;
- `adb install` and `am start -W` answer on both streams and in the exit
  status, and the recordings keep all three apart;
- a crash is the app's only by the lifecycle records system_server wrote for
  the app's own uid, inside the window -- the same package name in another
  app's process, or the same app's crash before the window, is not.

Gradle's half is in tests/fixtures/recorded/gradle-8.13 (record_gradle_fixtures.py);
the device half in each emulator profile (record_fixtures.py).
"""

from __future__ import annotations

import json
import posixpath
import re

import pytest
import record_fixtures as device_recorder
import record_gradle_fixtures as gradle_recorder
from conftest import RECORDED_ROOT, RecordedFixtures

from common import logcat
from common.device_utils import parse_package_uids

GRADLE = RECORDED_ROOT / "gradle-8.13"


def _gradle_entry(name: str) -> dict:
    manifest = json.loads((GRADLE / "MANIFEST.json").read_text(encoding="utf-8"))
    (entry,) = [e for e in manifest["fixtures"] if e["name"] == name]
    return entry


def _metadata(recorded_gradle, name: str) -> dict:
    return json.loads(recorded_gradle(f"{name}.json"))


def _tree(recorded_gradle, name: str) -> list[str]:
    return recorded_gradle(name).splitlines()


def _apks(tree: list[str]) -> list[str]:
    return [path for path in tree if path.endswith(".apk")]


# --- Which APK a build produced ---------------------------------------------


def test_a_debug_build_s_metadata_names_its_one_apk(recorded_gradle):
    metadata = _metadata(recorded_gradle, "output_metadata_debug")

    assert metadata["version"] == 3
    assert metadata["artifactType"]["type"] == "APK"
    assert metadata["applicationId"] == "com.example.composefixture"
    assert metadata["variantName"] == "debug"
    (element,) = metadata["elements"]
    assert element["type"] == "SINGLE"
    assert element["filters"] == []
    # outputFile is relative to the metadata file's own directory.
    assert _apks(_tree(recorded_gradle, "apk_outputs_debug_tree")) == [
        f"app/build/outputs/apk/debug/{element['outputFile']}"
    ]
    assert _gradle_entry("output_metadata_debug")["results_path"] == (
        "app/build/outputs/apk/debug/output-metadata.json"
    )


def test_an_unchanged_rerun_reuses_the_apk_and_says_so(recorded_gradle):
    log = recorded_gradle("assemble_debug_rerun").splitlines()

    assert "> Task :app:packageDebug UP-TO-DATE" in log
    assert any(line.startswith("BUILD SUCCESSFUL") for line in log)
    reused = _gradle_entry("assemble_debug_rerun")["unchanged_by_run"]
    assert reused == {
        "path": "app/build/outputs/apk/debug/app-debug.apk",
        "same_bytes": True,
        "same_mtime": True,
        "older_than_run": True,
    }
    assert _metadata(recorded_gradle, "output_metadata_debug_rerun") == _metadata(
        recorded_gradle, "output_metadata_debug"
    )


def test_how_old_an_apk_is_cannot_tell_the_build_s_output_from_a_leftover(recorded_gradle):
    """Both APKs predate the run that was asked for; only one is that run's.

    The rerun's APK is what its build stands behind (packaging UP-TO-DATE), and
    the debug APK beside a release build is a leftover of an earlier one. Both
    are older than the run that was asked for, so "older than the invocation"
    is not the rule for stale (v0.11.0's plan, round 2): the metadata of the
    variant that was built is.
    """
    reused = _gradle_entry("assemble_debug_rerun")["unchanged_by_run"]
    leftover = _gradle_entry("assemble_release_after_debug")["unchanged_by_run"]
    assert reused["older_than_run"] and leftover["older_than_run"]
    assert leftover["path"] == "app/build/outputs/apk/debug/app-debug.apk"

    apks = _apks(_tree(recorded_gradle, "apk_outputs_release_after_debug_tree"))
    assert apks == [
        "app/build/outputs/apk/debug/app-debug.apk",
        "app/build/outputs/apk/release/app-release-unsigned.apk",
    ]
    release = _metadata(recorded_gradle, "output_metadata_release")
    assert release["variantName"] == "release"
    assert [e["outputFile"] for e in release["elements"]] == ["app-release-unsigned.apk"]


def test_a_release_build_with_no_signing_names_an_unsigned_apk_and_baseline_profiles(
    recorded_gradle,
):
    release = _metadata(recorded_gradle, "output_metadata_release")

    assert release["elements"][0]["outputFile"].endswith("-unsigned.apk")
    # A key the debug metadata does not have: the elements are still the APKs.
    assert "baselineProfiles" in release
    assert "baselineProfiles" not in _metadata(recorded_gradle, "output_metadata_debug")


def test_each_flavored_variant_has_its_own_directory_apk_and_metadata(recorded_gradle):
    tree = _tree(recorded_gradle, "apk_outputs_flavored_debug_tree")

    assert [p for p in tree if p.endswith("output-metadata.json")] == [
        "app/build/outputs/apk/free/debug/output-metadata.json",
        "app/build/outputs/apk/pro/debug/output-metadata.json",
    ]
    assert _apks(tree) == [
        "app/build/outputs/apk/free/debug/app-free-debug.apk",
        "app/build/outputs/apk/pro/debug/app-pro-debug.apk",
    ]
    pro = _metadata(recorded_gradle, "output_metadata_flavored_pro_debug")
    assert pro["variantName"] == "proDebug"
    assert [e["outputFile"] for e in pro["elements"]] == ["app-pro-debug.apk"]


def test_abi_splits_are_several_elements_of_one_file(recorded_gradle):
    """One APK per listed ABI, each an element of the one metadata file.

    The scaffold's own code is all Kotlin; the one native library the split
    has to place is a Compose dependency's, which the build log names.
    """
    metadata = _metadata(recorded_gradle, "output_metadata_abi_splits")
    log = recorded_gradle("assemble_abi_splits_debug")

    assert "libandroidx.graphics.path.so" in log

    assert {e["type"] for e in metadata["elements"]} == {"ONE_OF_MANY"}
    assert sorted(
        (f["filterType"], f["value"]) for e in metadata["elements"] for f in e["filters"]
    ) == [("ABI", "arm64-v8a"), ("ABI", "x86_64")]
    apks = _apks(_tree(recorded_gradle, "apk_outputs_abi_splits_tree"))
    assert sorted(
        f"app/build/outputs/apk/debug/{e['outputFile']}" for e in metadata["elements"]
    ) == (apks)


# --- Located builds: the log says where the module builds, AGP where the APK is

# The located builds: each one's log, and the snapshot of what it left on disk.
LOCATED = {
    fixture.name: fixture.snapshot_fixture
    for fixture in gradle_recorder.FIXTURES
    if fixture.snapshot_fixture is not None
}
POINTERS = "intermediates/apk_ide_redirect_file"
ORDINARY = "app/build/outputs/apk/debug"


def _left(recorded_gradle, name: str) -> dict[str, str | None]:
    return json.loads(recorded_gradle(f"{LOCATED[name]}.json"))


def _answer(recorded_gradle, name: str) -> list[str]:
    """The eight lines below ``> Task :app:properties``, as Gradle printed them."""
    lines = recorded_gradle(name).split("\n")
    start = lines.index("> Task :app:properties")
    return lines[start + 1 : start + 9]


def _pointed(pointer: str, text: str) -> str:
    """The path a pointer's two lines name, read against the pointer's own directory."""
    header, listing = text.splitlines()
    assert header == "#- File Locator -"
    assert listing.startswith("listingFile=")
    return posixpath.normpath(
        posixpath.join(posixpath.dirname(pointer), listing.removeprefix("listingFile="))
    )


def test_eight_builds_are_recorded_located():
    assert len(LOCATED) == 8
    assert all(name.startswith("assemble_") for name in LOCATED)


@pytest.mark.parametrize("name", sorted(LOCATED))
def test_a_build_asked_in_its_own_invocation_says_where_the_module_builds(name, recorded_gradle):
    """One ``> Task :app:properties``, executed, and under it one block, line for line.

    A blank line, Gradle's banner for the project between two rules, a blank
    line, the answer, one blank line, and then something else: the next
    task's header, or the build's closing lines.
    """
    log = recorded_gradle(name).splitlines()
    assert _gradle_entry(name)["command"].endswith(" :app:properties --property buildDir")
    assert log.count("> Task :app:properties") == 1
    assert not [line for line in log if line.startswith("> Task :app:properties ")]
    assert any(line.startswith("BUILD SUCCESSFUL") for line in log)

    blank, rule, project, ruled, spaced, answer, closing, following = _answer(recorded_gradle, name)

    assert blank == spaced == closing == ""
    assert rule == ruled == "-" * 60
    assert project == "Project ':app'"
    assert following
    moved = name == "assemble_debug_located_moved_build_dir"
    assert answer == f"buildDir: /scaffold/app/{'out' if moved else 'build'}"
    assert [line for line in log if line.startswith("buildDir:")] == [answer]
    # Every file the build left is below the directory it named, bar the APK
    # an injected location put outside it.
    below = f"{answer.removeprefix('buildDir: /scaffold/')}/"
    outside = sorted(path for path in _left(recorded_gradle, name) if not path.startswith(below))
    assert all(path.startswith("apk-elsewhere/") for path in outside)
    assert bool(outside) is (name == "assemble_debug_located_apk_location")


@pytest.mark.parametrize("name", sorted(LOCATED))
def test_agp_s_pointer_names_each_variant_s_metadata_wherever_it_is(name, recorded_gradle):
    """``redirect.txt``: two lines, the second the metadata's path from the pointer's directory.

    One per variant, at ``intermediates/apk_ide_redirect_file/<variant>/<the
    task that wrote it>/``; the metadata it names is in the snapshot and is
    that variant's.
    """
    left = _left(recorded_gradle, name)
    pointers = {path: text for path, text in left.items() if path.endswith("/redirect.txt")}
    assert pointers

    for pointer, text in pointers.items():
        build_dir, _, below = pointer.partition(f"/{POINTERS}/")
        variant, task, _file = below.split("/")
        assert task == f"create{variant[:1].upper()}{variant[1:]}ApkListingFileRedirect"
        metadata = _pointed(pointer, text)
        assert posixpath.basename(metadata) == "output-metadata.json"
        document = json.loads(left[metadata])
        assert document["variantName"] == variant
        assert document["version"] == 3
        for element in document["elements"]:
            apk = posixpath.join(posixpath.dirname(metadata), element["outputFile"])
            assert apk in left and left[apk] is None
        assert build_dir in ("app/build", "app/out")


def test_a_flavored_build_has_a_pointer_for_each_variant(recorded_gradle):
    left = _left(recorded_gradle, "assemble_flavored_debug_located")

    pointed = sorted(
        _pointed(path, text) for path, text in left.items() if path.endswith("/redirect.txt")
    )

    assert pointed == [
        "app/build/outputs/apk/free/debug/output-metadata.json",
        "app/build/outputs/apk/pro/debug/output-metadata.json",
    ]


def test_a_release_build_leaves_the_debug_pointer_metadata_and_apk_in_place(recorded_gradle):
    """Nothing on disk tells the leftover debug output from this build's release one."""
    name = "assemble_release_located_after_debug"
    left = _left(recorded_gradle, name)
    log = recorded_gradle(name).splitlines()

    assert f"app/build/{POINTERS}/debug/createDebugApkListingFileRedirect/redirect.txt" in left
    assert f"{ORDINARY}/output-metadata.json" in left
    assert f"{ORDINARY}/app-debug.apk" in left
    assert "> Task :app:packageRelease" in log
    assert "> Task :app:createReleaseApkListingFileRedirect" in log
    assert not [line for line in log if "packageDebug" in line or "createDebugApk" in line]
    assert "run first in the same copy" in _gradle_entry(name)["setup"]


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("assemble_debug_located_apk_location", "apk-elsewhere/debug"),
        ("assemble_debug_located_build_abi", "app/build/intermediates/apk/debug"),
    ],
)
def test_agp_can_write_the_apk_elsewhere_and_leave_an_earlier_one_in_the_ordinary_place(
    name, written, recorded_gradle
):
    """An ordinary debug build, then one with an option Android Studio injects.

    The second build's log names the same packaging task, executed, and the
    ordinary place still holds a debug APK with metadata that parses and names
    it: the earlier build's. Only the pointer says where this build's is.
    """
    left = _left(recorded_gradle, name)
    log = recorded_gradle(name).splitlines()
    entry = _gradle_entry(name)

    assert "-Pandroid.injected." in entry["command"]
    assert entry["setup"].endswith(
        "run first in the same copy: gradle --console=plain :app:assembleDebug"
    )
    assert "> Task :app:packageDebug" in log
    assert "> Task :app:createDebugApkListingFileRedirect" in log
    earlier = json.loads(left[f"{ORDINARY}/output-metadata.json"])
    assert earlier["variantName"] == "debug"
    assert f"{ORDINARY}/{earlier['elements'][0]['outputFile']}" in left
    (pointer,) = [path for path in left if path.endswith("/redirect.txt")]
    assert _pointed(pointer, left[pointer]) == f"{written}/output-metadata.json"
    assert left[f"{written}/output-metadata.json"] == left[f"{ORDINARY}/output-metadata.json"]
    assert f"{written}/app-debug.apk" in left


def test_a_described_module_s_banner_carries_the_description_after_its_name(recorded_gradle):
    name = "assemble_debug_located_described"
    assert "description = 'The scaffold application'" in _gradle_entry(name)["setup"]

    blank, rule, project, ruled, spaced, answer, closing, following = _answer(recorded_gradle, name)

    assert blank == spaced == closing == ""
    assert rule == ruled == "-" * 60
    assert project == "Project ':app' - The scaffold application"
    assert answer == "buildDir: /scaffold/app/build"
    assert following


def test_the_question_asked_after_a_build_finds_the_build_s_tasks_up_to_date(recorded_gradle):
    """What is run when no module was named: the same task again, with the question."""
    name = "assemble_debug_located_rerun"
    entry = _gradle_entry(name)
    log = recorded_gradle(name).splitlines()

    assert entry["command"] == (
        "gradle --console=plain assembleDebug :app:properties --property buildDir"
    )
    assert entry["setup"].endswith(
        "run first in the same copy: gradle --console=plain assembleDebug"
    )
    assert "> Task :app:packageDebug UP-TO-DATE" in log
    assert "> Task :app:createDebugApkListingFileRedirect UP-TO-DATE" in log
    # The one task that executed is the question's own, and it is the last header.
    headers = [line for line in log if line.startswith("> Task ")]
    executed = [line for line in headers if len(line.split()) == 3]
    assert executed == ["> Task :app:properties"] == headers[-1:]


@pytest.mark.parametrize(
    "name",
    [f.name for f in gradle_recorder.FIXTURES if f.name.startswith("assemble_")],
)
def test_every_apk_output_recording_names_the_agp_that_made_it(name):
    entry = _gradle_entry(name)

    assert entry["agp_version"] == gradle_recorder._agp_version(gradle_recorder.COMPOSE)
    assert entry["exit_code"] == 0


# --- The device half: install, launch, the window ---------------------------

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
OTHER = "com.example.composefixture.other"
# system_server's start sentence, as the launch windows record it:
# `Start proc 15859:com.example.composefixture/u0a236 for next-top-activity {...}`.
START_PROC = re.compile(r"Start proc (?P<pid>\d+):(?P<package>[^/\s]+)/(?P<uid>\S+) ")

# The windows that hold a launch of the fixture app after the mark.
LAUNCH_WINDOWS = [
    "launch_fresh_install_records",
    "launch_crash_on_launch_records",
    "launch_crash_before_pidof_records",
    "launch_crash_loop_records",
    "launch_same_app_crash_before_window_records",
    "launch_other_app_crash_in_window_records",
    "launch_crash_long_trace_records",
    "launch_stop_running_records",
    "launch_stop_running_crash_records",
]
RUN_FIXTURES = sorted(
    f.name
    for f in device_recorder.FIXTURES
    if f.name.startswith(("adb_install_", "am_start_w_", "launch_", "pidof_after_crash"))
    and "echo" not in f.name
    and "missing_apk" not in f.name
)


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _device_entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _records(profile: str, name: str) -> list[logcat.LogRecord]:
    recorded = _profile(profile)
    return logcat.parse_records(recorded.data(f"{name}.bin"))


def _names_pid(message: str, pid: str) -> bool:
    """Whether a system_server sentence is about ``pid``'s life: a start, a kill or a death."""
    return (
        message.startswith((f"Start proc {pid}:", f"Killing {pid}:"))
        or re.match(rf"Process \S+ \(pid {pid}\) has died", message) is not None
    )


def _logged_before_start(
    entry: dict, records: list[logcat.LogRecord], package: str
) -> list[logcat.LogRecord]:
    """A started process's own records that come before system_server's `Start proc` for it.

    A new process can log a few milliseconds before system_server logs its
    start, and app_window opens a life at `Start proc`, so these lines are
    left unresolved: V11-A, pinned in tests/test_recorded_fixtures.py.

    The start must be ActivityManager's, from system_server, naming the
    package and one of its uids. A line counts only after the last thing
    system_server said about that pid before the start, and only when that
    was the end of a life (a kill or a death) or there was none: after a
    `Start proc` with no end, a previous owner may still be writing.
    """
    server = int(entry["system_server_pid"])
    uids = _uids(entry, package)
    early = []
    for pid in entry["started_pids"][package]:
        said = [
            i
            for i, r in enumerate(records)
            if r.pid == server and r.tag == "ActivityManager" and _names_pid(r.message, pid)
        ]
        starts = [
            i
            for i in said
            if (match := START_PROC.match(records[i].message))
            and match["pid"] == pid
            and match["package"] == package
            and logcat.uid_from_formatted(match["uid"]) in uids
        ]
        assert len(starts) <= 1, (pid, starts)
        # A pid started before ``records`` begin (before the mark) has no start here.
        for start in starts:
            before = max((i for i in said if i < start), default=-1)
            if before >= 0 and records[before].message.startswith("Start proc "):
                # Another life of this pid is still open: its lines are not V11-A's.
                continue
            early += [r for r in records[before + 1 : start] if str(r.pid) == pid and r.uid in uids]
    return early


def _v11a_is_all_that_is_unresolved(
    entry: dict, records: list[logcat.LogRecord], window: logcat.AppWindow, package: str
) -> bool:
    """The records app_window left out of the package's uid are exactly V11-A's early lines.

    When V11-A is fixed, a window with early lines leaves nothing out and this
    is False for it: replace each use with ``window.complete``.
    """
    early = _logged_before_start(entry, records, package)
    kept = {id(r) for r in window.records}
    omitted = [r for r in records if r.uid in _uids(entry, package) and id(r) not in kept]
    return [id(r) for r in omitted] == [id(r) for r in early] and window.unresolved_lines == sum(
        len(r.lines()) for r in early
    )


def v11a_inputs():
    """Every launch window in the corpus that holds V11-A's input, after the mark.

    The one selection both the corpus test here and the V11-A pin read, so the
    pin cannot look somewhere the corpus test does not.
    Yields ``(profile, name, entry, records, early)``.
    """
    for profile in PROFILES:
        for name in LAUNCH_WINDOWS:
            entry = _device_entry(profile, name)
            records = _after_mark(_records(profile, name))
            early = _logged_before_start(entry, records, PACKAGE)
            if early:
                yield profile, name, entry, records, early


def _uids(entry: dict, package: str) -> frozenset[int]:
    uids = parse_package_uids(entry["package_uid_listings"][package]["stdout"], package)
    assert uids, f"no uid for {package}"
    return uids


def _after_mark(records: list[logcat.LogRecord]) -> list[logcat.LogRecord]:
    """The records after the recorder's one run-window mark: where `--run` would read."""
    (mark,) = [
        i for i, r in enumerate(records) if (r.tag, r.message) == ("aes-recorder", "run-window")
    ]
    return records[mark + 1 :]


def _window(entry: dict, records: list[logcat.LogRecord], package: str) -> logcat.AppWindow:
    return logcat.app_window(
        records,
        package,
        system_server_pid=entry["system_server_pid"],
        package_uids=_uids(entry, package),
    )


def _fatal(records) -> list[logcat.LogRecord]:
    return [
        r for r in records if r.tag == "AndroidRuntime" and r.message.startswith("FATAL EXCEPTION")
    ]


def test_both_emulator_profiles_recorded_every_run_fixture():
    # 18 from PR 2; PR 5b added the `-r -t` installs (five, with the unsigned
    # refusal's stderr) and the launch pinned to the current user; PR 5c the
    # launch whose trace outgrows a record, and its window; PR 5d the two
    # launches `--run` sends over a running app (-S), and their windows.
    assert len(RUN_FIXTURES) == 30
    for profile in PROFILES:
        names = {e["name"] for e in _profile(profile).manifest["fixtures"]}
        assert not set(RUN_FIXTURES) - names, profile


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    "name",
    [
        "adb_install_fresh",
        "adb_install_replace",
        "adb_install_test_only_with_t",
        "adb_install_rt_fresh",
        "adb_install_rt_replace",
        "adb_install_rt_test_only",
    ],
)
def test_a_successful_install_says_success_on_stdout_alone(profile, name):
    entry = _device_entry(profile, name)

    assert entry["exit_status"] == 0
    assert entry["stream"] == "stdout"
    assert entry["stderr_bytes"] == 0
    assert _profile(profile).lines(name)[-1] == "Success"


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "apk", "code"),
    [
        ("adb_install_test_only_without_t", "app-debug-test-only.apk", "INSTALL_FAILED_TEST_ONLY"),
        (
            "adb_install_other_signer",
            "app-debug-other-signer.apk",
            "INSTALL_FAILED_UPDATE_INCOMPATIBLE",
        ),
        ("adb_install_downgrade", "app-debug.apk", "INSTALL_FAILED_VERSION_DOWNGRADE"),
        (
            "adb_install_rt_unsigned",
            "app-release-unsigned.apk",
            "INSTALL_PARSE_FAILED_NO_CERTIFICATES",
        ),
    ],
)
def test_a_refused_install_names_its_reason_on_stderr_and_exits_1(profile, name, apk, code):
    """Both streams carry text; the reason's own line is on stderr; neither says Success.

    `--run`'s install stage reports both streams and the status (the plan's
    staged contract), and app_launcher's install decides by a "Success"
    substring: no refused install here prints one.
    """
    recorded = _profile(profile)
    entry = _device_entry(profile, name)
    stdout, stderr = recorded.text(name), recorded.text(f"{name}_stderr")

    assert entry["exit_status"] == 1
    assert entry["stdout_bytes"] > 0 and entry["stderr_bytes"] > 0
    reason = f"adb: failed to install {apk}: Failure [{code}"
    assert any(line.startswith(reason) for line in stderr.splitlines())
    assert "Success" not in stdout and "Success" not in stderr
    assert _device_entry(profile, f"{name}_stderr")["exit_status"] == 1


def test_a_refused_install_s_stdout_changes_between_api_levels_and_its_reason_does_not():
    """adb tries an incremental install first; what that attempt prints depends on the release.

    On API 33 the attempt echoes the refusal itself (a `Failure [...]` line);
    on API 35 it prints a truncated Java exception instead. Both then fall
    back to a streamed install, and the reason is the last line of stderr on
    both, so stderr is where a reader takes the reason from.
    """
    name, code = "adb_install_other_signer", "INSTALL_FAILED_UPDATE_INCOMPATIBLE"
    reason = f"adb: failed to install app-debug-other-signer.apk: Failure [{code}"
    old, new = (_profile(p) for p in ("emulator-api33", "emulator-api35"))

    assert f"Failure [{code}" in old.text(name)
    assert "Failure [" not in new.text(name)
    assert "Exception occurred while executing 'install-incremental':" in new.lines(name)
    for recorded in (old, new):
        assert recorded.lines(name)[-1] == "Performing Streamed Install"
        assert [line for line in recorded.lines(f"{name}_stderr") if line][-1].startswith(reason)


@pytest.mark.parametrize("profile", PROFILES)
def test_a_cold_launch_after_a_fresh_install_waits_and_says_ok(profile):
    entry = _device_entry(profile, "am_start_w_fresh_install")
    lines = _profile(profile).lines("am_start_w_fresh_install")

    assert entry["exit_status"] == 0
    assert "Status: ok" in lines
    assert "LaunchState: COLD" in lines
    assert f"Activity: {PACKAGE}/.DefaultActivity" in lines


@pytest.mark.parametrize("profile", PROFILES)
def test_am_start_w_says_ok_for_an_activity_that_throws(profile):
    """A launch status is not survival: `--run` must read the log, not `Status: ok`."""
    entry = _device_entry(profile, "am_start_w_crash_on_launch")
    lines = _profile(profile).lines("am_start_w_crash_on_launch")

    assert entry["exit_status"] == 0
    assert "Status: ok" in lines
    assert not any(line.startswith("TotalTime:") for line in lines)
    window = _after_mark(_records(profile, "launch_crash_on_launch_records"))
    (crash,) = _fatal(window)
    assert (
        str(crash.pid)
        in _device_entry(profile, "launch_crash_on_launch_records")["started_pids"][PACKAGE]
    )


@pytest.mark.parametrize("profile", PROFILES)
def test_pidof_finds_nothing_once_the_crashed_process_is_gone(profile):
    """A reader that looks for the pid after the fact finds none; the log still has it all.

    The recorder polled until the crash buffer named a new crash of the app
    and `pidof` then found no process; every earlier poll is in the manifest.
    """
    entry = _device_entry(profile, "pidof_after_crash_on_launch")
    records = _records(profile, "launch_crash_before_pidof_records")
    window_entry = _device_entry(profile, "launch_crash_before_pidof_records")
    started = window_entry["started_pids"][PACKAGE]

    assert entry["exit_status"] == 1 and entry["stream"] == "empty"
    assert _profile(profile).text("pidof_after_crash_on_launch") == ""
    assert window_entry["poll_answers"] == entry["poll_answers"]
    *earlier, last = entry["poll_answers"]
    assert last == {"crashed_pids": started, "pidof_exit": 1, "pidof_stdout": ""}
    assert all(not poll["crashed_pids"] or poll["pidof_exit"] == 0 for poll in earlier)
    window_records = _after_mark(records)
    window = _window(window_entry, window_records, PACKAGE)
    (crash,) = _fatal(window.records)
    assert window.pids == {str(crash.pid)} == set(window_entry["started_pids"][PACKAGE])
    assert _v11a_is_all_that_is_unresolved(window_entry, window_records, window, PACKAGE)


def test_pidof_came_back_empty_before_the_crash_too():
    """Before the process existed `pidof` was already empty, so empty alone proves no crash.

    That is the answer the recorder must not stop on, and the reason it waits
    for the crash buffer to name a new crash first.
    """
    early_empties = [
        (profile, poll)
        for profile in PROFILES
        for poll in _device_entry(profile, "pidof_after_crash_on_launch")["poll_answers"][:-1]
        if poll == {"crashed_pids": [], "pidof_exit": 1, "pidof_stdout": ""}
    ]

    assert early_empties


@pytest.mark.parametrize("profile", PROFILES)
def test_a_clean_launch_s_window_holds_its_process_and_no_crash(profile):
    entry = _device_entry(profile, "launch_fresh_install_records")
    records = _after_mark(_records(profile, "launch_fresh_install_records"))
    window = _window(entry, records, PACKAGE)

    assert window.pids == set(entry["started_pids"][PACKAGE])
    assert window.pids == {entry["pidof_after"]["stdout"].strip()}
    assert window.records and not _fatal(window.records)
    assert _v11a_is_all_that_is_unresolved(entry, records, window, PACKAGE)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("name", LAUNCH_WINDOWS)
def test_no_window_leaves_anything_unresolved_but_v11a_s_early_lines(profile, name):
    entry = _device_entry(profile, name)
    records = _after_mark(_records(profile, name))

    assert _v11a_is_all_that_is_unresolved(
        entry, records, _window(entry, records, PACKAGE), PACKAGE
    )


def test_a_process_can_log_before_system_server_logs_its_start():
    """The recordings hold V11-A's input: a process line ahead of its own `Start proc`.

    Whether a launch wins that race is not the recorder's choice; this pins
    that the corpus still holds one, so the V11-A pin cannot pass vacuously.
    """
    assert list(v11a_inputs())


@pytest.mark.parametrize("profile", PROFILES)
def test_a_crash_loop_is_three_processes_each_crashing_once(profile):
    entry = _device_entry(profile, "launch_crash_loop_records")
    window = _window(entry, _after_mark(_records(profile, "launch_crash_loop_records")), PACKAGE)

    started = entry["started_pids"][PACKAGE]
    assert len(set(started)) == 3
    assert [str(r.pid) for r in _fatal(window.records)] == started
    assert window.pids == set(started)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "package"),
    [
        ("launch_crash_on_launch_records", PACKAGE),
        ("launch_crash_before_pidof_records", PACKAGE),
        ("launch_crash_loop_records", PACKAGE),
        ("launch_same_app_crash_before_window_records", PACKAGE),
        ("launch_other_app_crash_in_window_records", OTHER),
        ("launch_crash_long_trace_records", PACKAGE),
        ("launch_stop_running_crash_records", PACKAGE),
    ],
)
def test_every_crashed_process_s_death_is_a_later_system_server_record(profile, name, package):
    """A FATAL EXCEPTION is not the process's death; system_server logs that afterwards.

    The death comes in one of two shapes. Usually it is `Process <package>
    (pid N) has died`, a moment after the crash. When the crash dialog keeps
    the process alive, it is `Killing N:<package>/...` once something ends it
    (seen while recording on the API 35 emulator: a force-stop, and once the
    system itself, 15 s after the crash). A reader
    that took the FATAL record for the end of the process, or `pidof` coming
    back empty for proof of a crash, would be wrong in both directions.
    """
    entry = _device_entry(profile, name)
    records = _records(profile, name)
    server = int(entry["system_server_pid"])
    crashes = [(i, r) for i, r in enumerate(records) if r in _fatal(records)]

    assert crashes
    for index, crash in crashes:
        assert f"Process: {package}, PID: {crash.pid}" in crash.message
        deaths = [
            r
            for r in records[index + 1 :]
            if r.pid == server
            and r.tag == "ActivityManager"
            and (
                r.message.startswith(f"Process {package} (pid {crash.pid}) has died")
                or r.message.startswith(f"Killing {crash.pid}:{package}/")
            )
        ]
        assert len(deaths) == 1, (crash.pid, [r.message for r in deaths])


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "activity", "crashes"),
    [
        ("launch_fresh_install_records", "DefaultActivity", [False]),
        ("launch_crash_on_launch_records", "CrashOnLaunchActivity", [True]),
        ("launch_crash_before_pidof_records", "CrashOnLaunchActivity", [True]),
        ("launch_crash_loop_records", "CrashOnLaunchActivity", [True, True, True]),
        ("launch_crash_long_trace_records", "CrashLongTraceActivity", [True]),
        ("launch_stop_running_records", "DefaultActivity", [False]),
        ("launch_stop_running_crash_records", "CrashOnLaunchActivity", [True]),
    ],
)
def test_the_recorder_s_launch_check_reads_its_own_recordings(profile, name, activity, crashes):
    """What the captures demand of a window, read back from the windows they kept."""
    entry = _device_entry(profile, name)
    recorded = _profile(profile)

    launches = device_recorder._launches_after_mark(
        recorded.data(f"{name}.bin"), entry["system_server_pid"], activity
    )
    assert launches == list(zip(entry["started_pids"][PACKAGE], crashes, strict=True))


STOP_RUNNING = [
    ("am_start_w_stop_running", "launch_stop_running_records", True),
    ("am_start_w_stop_running_crash", "launch_stop_running_crash_records", False),
]


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(("launch", "name", "launcher"), STOP_RUNNING)
def test_a_stopping_launch_kills_the_running_process_before_it_starts_a_new_one(
    profile, launch, name, launcher
):
    """`am start -W -S` over a running app: said first, then the old pid's uid-checked end.

    `Stopping: <package>` heads stdout, and the intent echoed carries the
    LAUNCHER category only where it was sent. In the window, system_server
    logs `Force stopping`, then `Killing <old pid>:<package>/<uid>` for the
    stop, then a `Start proc` of a new pid: the launch is a fresh process,
    never the old one brought forward (seen by hand without -S: `LaunchState:
    WARM` and the same pid).
    """
    text = _profile(profile).text(f"{launch}.txt")
    entry = _device_entry(profile, name)
    records = _after_mark(_records(profile, name))
    server = int(entry["system_server_pid"])
    old = entry["old_pid"]
    (new,) = entry["started_pids"][PACKAGE]
    said = [r.message.strip() for r in records if r.pid == server and r.tag == "ActivityManager"]

    assert text.splitlines()[0] == f"Stopping: {PACKAGE}"
    assert ("cat=[android.intent.category.LAUNCHER]" in text) is launcher
    assert new != old
    stopping = next(i for i, m in enumerate(said) if m.startswith(f"Force stopping {PACKAGE} "))
    killed = said.index(entry["old_pid_killed"])
    started = next(i for i, m in enumerate(said) if m.startswith(f"Start proc {new}:{PACKAGE}/"))
    assert stopping < killed < started
    assert re.match(rf"Killing {old}:{re.escape(PACKAGE)}/u0a\d+ ", said[killed])


@pytest.mark.parametrize("profile", PROFILES)
def test_a_trace_longer_than_a_record_is_one_threads_crash_records_cut_at_line_breaks(profile):
    """The runtime's Log.printlns cuts a trace into records of one logger payload, at line breaks.

    One FATAL EXCEPTION, then crash-buffer records of the same pid and thread
    that do not start one, all before system_server says the process died. No
    frame is cut across two records: every `at` line in every record is whole.
    """
    entry = _device_entry(profile, "launch_crash_long_trace_records")
    records = _after_mark(_records(profile, "launch_crash_long_trace_records"))
    (head,) = _fatal(records)
    parts = [r for r in records if r.log_id == 4 and r.uid == head.uid]
    server = int(entry["system_server_pid"])
    (death,) = [
        i
        for i, r in enumerate(records)
        if r.pid == server and r.message.startswith(f"Process {PACKAGE} (pid {head.pid}) has died")
    ]

    assert len(parts) == entry["crash_records"] > 1
    assert parts[0] is head
    assert {(r.pid, r.tid, r.tag, r.priority) for r in parts} == {
        (head.pid, head.tid, "AndroidRuntime", head.priority)
    }
    assert not any(r.message.startswith("FATAL EXCEPTION") for r in parts[1:])
    assert all(records.index(r) < death for r in parts)
    # logd's payload bound (LOGGER_ENTRY_MAX_PAYLOAD, 4068 bytes) holds each.
    assert all(len(r.message.encode()) < 4068 for r in parts)
    frames = [line for r in parts for line in r.message.split("\n") if line.startswith("\tat ")]
    assert frames and all(line.endswith(")") for line in frames)


def test_the_recorder_s_launch_check_refuses_a_start_for_another_activity():
    """The crash window, checked as if the clean activity had been launched: refused."""
    recorded = _profile("emulator-api33")
    entry = _device_entry("emulator-api33", "launch_crash_on_launch_records")

    with pytest.raises(device_recorder.CaptureError, match="another component"):
        device_recorder._launches_after_mark(
            recorded.data("launch_crash_on_launch_records.bin"),
            entry["system_server_pid"],
            "DefaultActivity",
        )


def test_the_recorder_s_launch_check_refuses_a_start_from_before_the_mark():
    """The same window with its mark moved past the `Start proc`: no launch after the mark."""
    name = "launch_crash_on_launch_records"
    entry = _device_entry("emulator-api33", name)
    recorded = _profile("emulator-api33")
    raws = [raw for _, raw in device_recorder._split_records(recorded.data(f"{name}.bin"))]
    records = _records("emulator-api33", name)
    (mark,) = [
        i for i, r in enumerate(records) if (r.tag, r.message) == ("aes-recorder", "run-window")
    ]
    (start,) = [i for i, r in enumerate(records) if START_PROC.match(r.message)]
    fatal = records.index(_fatal(records)[0])
    assert mark < start < fatal
    moved = [*raws[:mark], *raws[mark + 1 : start + 1], raws[mark], *raws[start + 1 :]]

    launches = device_recorder._launches_after_mark(
        b"".join(moved), entry["system_server_pid"], "CrashOnLaunchActivity"
    )
    assert launches == []
    assert device_recorder._fatal_pids_after_mark(b"".join(moved)) == entry["started_pids"][PACKAGE]


def test_the_corpus_holds_a_crash_the_dialog_kept_alive():
    """A crash whose process lived on behind the crash dialog until a force-stop killed it.

    In one process's lifetime, exactly these, in this order: its FATAL
    EXCEPTION, the dialog for the package, the force-stop, and the kill of that
    pid naming the force-stop's caller -- and no `has died`. The recorder does
    not choose when the dialog appears; this pins that the recordings still
    hold an example, so a re-record that loses it fails here instead of
    leaving the case for a survival reader untested.
    """
    found = []
    for profile in PROFILES:
        entry = _device_entry(profile, "launch_crash_loop_records")
        records = _records(profile, "launch_crash_loop_records")
        server = int(entry["system_server_pid"])
        started = entry["started_pids"][PACKAGE]
        starts = [
            i
            for i, r in enumerate(records)
            if r.pid == server
            and r.message.startswith("Start proc ")
            and f":{PACKAGE}/" in r.message
        ]
        assert len(starts) == len(started) == 3
        for pid, begin, end in zip(started, starts, [*starts[1:], len(records)], strict=True):
            events = []
            for r in records[begin:end]:
                ours = r.pid == server and r.tag == "ActivityManager"
                if str(r.pid) == pid and r in _fatal(records):
                    events.append("fatal")
                elif ours and r.message.startswith(f"Showing crash dialog for package {PACKAGE} "):
                    events.append("dialog")
                elif ours and r.message.startswith(f"Force stopping {PACKAGE} "):
                    events.append(("stop", r.message.rsplit("from pid ", 1)[1]))
                elif ours and r.message.startswith(f"Killing {pid}:{PACKAGE}/"):
                    reason = f": stop {PACKAGE} due to from pid "
                    events.append(
                        ("kill", r.message.split(reason)[1] if reason in r.message else None)
                    )
                elif ours and r.message.startswith(f"Process {PACKAGE} (pid {pid}) has died"):
                    events.append("died")
            callers = [e[1] for e in events if isinstance(e, tuple) and e[0] == "stop"]
            if callers and events == [
                "fatal",
                "dialog",
                ("stop", callers[0]),
                ("kill", callers[0]),
            ]:
                found.append((profile, pid))

    assert found


@pytest.mark.parametrize("profile", PROFILES)
def test_the_same_app_s_crash_before_the_window_is_not_in_it(profile):
    """The buffer holds the app's own earlier crash; the window opened after it does not."""
    entry = _device_entry(profile, "launch_same_app_crash_before_window_records")
    records = _records(profile, "launch_same_app_crash_before_window_records")
    earlier, launched = entry["started_pids"][PACKAGE]

    whole = _window(entry, records, PACKAGE)
    assert [str(r.pid) for r in _fatal(whole.records)] == [earlier]
    window = _window(entry, _after_mark(records), PACKAGE)
    assert not _fatal(window.records)
    assert window.pids == {launched} == {entry["pidof_after"]["stdout"].strip()}


@pytest.mark.parametrize("profile", PROFILES)
def test_another_package_s_crash_in_the_window_is_not_the_app_s(profile):
    """Its package name starts with the app's, and its crash names it: its uid decides."""
    entry = _device_entry(profile, "launch_other_app_crash_in_window_records")
    window = _after_mark(_records(profile, "launch_other_app_crash_in_window_records"))

    (crash,) = _fatal(window)
    assert f"Process: {OTHER}, PID: {crash.pid}" in crash.message
    assert crash.uid in _uids(entry, OTHER) and crash.uid not in _uids(entry, PACKAGE)
    ours = _window(entry, window, PACKAGE)
    assert not _fatal(ours.records)
    assert ours.pids == set(entry["started_pids"][PACKAGE])
    theirs = _window(entry, window, OTHER)
    assert _fatal(theirs.records) == [crash]


@pytest.mark.parametrize("profile", PROFILES)
def test_the_uid_listing_filters_by_substring_and_the_exact_row_is_read(profile):
    """Asked for the app, `list packages -U` also lists the package its name prefixes."""
    entry = _device_entry(profile, "launch_other_app_crash_in_window_records")
    listing = entry["package_uid_listings"][PACKAGE]["stdout"]

    rows = [line.split()[0] for line in listing.splitlines()]
    assert sorted(rows) == [f"package:{PACKAGE}", f"package:{OTHER}"]
    assert _uids(entry, PACKAGE).isdisjoint(_uids(entry, OTHER))
