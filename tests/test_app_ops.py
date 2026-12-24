"""The device operations `build_and_test --run` stands on, read against recordings.

PR 5b of v0.11.0: which device a run may use without ``--serial``, the
``-r -t`` install, the launch and its report, the launcher component, an
explicit ``--activity``, and the user a launch runs as with that user's uid.
Every adb answer here is a recording replayed with its recorded exit status
(``tests/fixtures/recorded/emulator-api3{3,5}/``), or rows and lines selected
from one; nothing is written from memory.
"""

from __future__ import annotations

import re
import subprocess

import pytest
import record_fixtures
from conftest import RECORDED_ROOT, RecordedFixtures

from common import adb_exec, app_ops, cli, device_utils

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
SERIAL = "emulator-5560"


def _profile(name: str) -> RecordedFixtures:
    return RecordedFixtures(RECORDED_ROOT / name)


def _entry(profile: str, name: str) -> dict:
    (entry,) = [e for e in _profile(profile).manifest["fixtures"] if e["name"] == name]
    return entry


def _replayed(profile: str, name: str) -> subprocess.CompletedProcess:
    """``name`` as its run left it: stdout, stderr (its ``_stderr`` twin) and exit status."""
    recorded, entry = _profile(profile), _entry(profile, name)
    assert entry.get("exit_status") is not None, f"{profile}/{name} recorded no exit status"
    if entry.get("stream") == "stderr":
        return subprocess.CompletedProcess([], entry["exit_status"], "", recorded.text(name))
    stdout = recorded.text(name)
    stderr = recorded.text(f"{name}_stderr") if entry.get("stderr_bytes") else ""
    return subprocess.CompletedProcess([], entry["exit_status"], stdout, stderr)


def _recorded_install_flags(profile: str, name: str, apk: str) -> list[str]:
    """The flags ``name`` was recorded with, read off its manifest command."""
    words = _entry(profile, name)["command"].split(",")[0].split()
    assert words[:2] == ["adb", "install"] and words[-1] == apk, words
    return words[2:-1]


class _Adb:
    """Answers each adb call with the next answer, in order, keeping every argv."""

    def __init__(self, *answers: subprocess.CompletedProcess | BaseException) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        assert kwargs.get("timeout"), f"unbounded adb call: {cmd}"
        self.calls.append(list(cmd))
        assert self.answers, f"no answer left for {cmd}"
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(cmd, answer.returncode, answer.stdout, answer.stderr)


@pytest.fixture
def adb(monkeypatch):
    def install(*answers):
        fake = _Adb(*answers)
        monkeypatch.setattr(adb_exec.subprocess, "run", fake)
        return fake

    return install


DEVICE_OPS_FIXTURES = (
    "adb_install_rt_fresh",
    "adb_install_rt_replace",
    "adb_install_rt_test_only",
    "adb_install_rt_unsigned",
    "adb_install_rt_unsigned_stderr",
    "am_get_current_user",
    "am_get_current_user_two_users",
    "am_start_w_user_current",
    "package_list_uid_user_missing",
    "package_list_uid_user_not_installed",
    "package_list_uid_user_owner",
    "package_list_uid_user_secondary",
    "resolve_activity_launcher_scaffold",
    "resolve_activity_no_launcher",
    "resolve_activity_component_scaffold",
    "resolve_activity_component_full_class",
    "resolve_activity_component_not_launcher",
    "resolve_activity_component_missing",
)


@pytest.mark.parametrize("profile", PROFILES)
def test_both_emulator_profiles_recorded_every_device_ops_fixture(profile):
    names = {e["name"] for e in _profile(profile).manifest["fixtures"]}

    assert not set(DEVICE_OPS_FIXTURES) - names


# --- which device: an exact serial, or the one ready emulator --------------
#
# Listings are rows of recorded `adb devices -l` output with exit 0:
# adb_devices_handset_first (a USB phone, then three emulators, all ready; the
# phone's serial redacted) and API 33's offline and unauthorized listings.


def _rows(profile: str, name: str) -> tuple[str, list[str]]:
    header, *rows = [line for line in _profile(profile).lines(name) if line.strip()]
    return header, rows


def _listing(*picks: int) -> subprocess.CompletedProcess:
    """The handset-first listing keeping only the rows at ``picks`` (0 is the phone)."""
    header, rows = _rows("emulator-api35", "adb_devices_handset_first")
    kept = [header, *(rows[i] for i in picks)]
    return subprocess.CompletedProcess([], 0, "\n".join(kept) + "\n\n", "")


def _serials(*picks: int) -> list[str]:
    _header, rows = _rows("emulator-api35", "adb_devices_handset_first")
    return [rows[i].split()[0] for i in picks]


# Every row: the phone (0), then the emulators. The recorder refuses a listing
# without at least two ready emulators after the phone.
EVERY_ROW = tuple(range(len(_rows("emulator-api35", "adb_devices_handset_first")[1])))


def test_the_recorded_listing_puts_the_phone_first():
    serials = _serials(*EVERY_ROW)
    assert serials[0] == "SERIALREDACTED"
    assert len(serials) >= 3
    assert all(s.startswith("emulator-") for s in serials[1:])


def test_the_recorder_refuses_a_handset_listing_these_tests_cannot_use():
    """Review: it took a phone and one emulator, and EVERY_ROW needs two."""
    header, rows = _rows("emulator-api35", "adb_devices_handset_first")
    assert record_fixtures._handset_listed_first("\n".join([header, *rows]) + "\n")

    offline = _profile("emulator-api33").lines("adb_devices_offline")[1]
    assert offline.split()[1] == "offline"
    usb_named_like_an_emulator = _phone_as("emulator-5554", True, 0).stdout.split("\n")[1]
    for cut in (
        rows[:2],  # one emulator
        [rows[0], offline, *rows[1:]],  # an emulator that is not ready
        [rows[0], usb_named_like_an_emulator, *rows[1:]],  # a second phone, named so
        [rows[0], *rows],  # two phones
        rows[1:],  # no phone
    ):
        with pytest.raises(record_fixtures.CaptureError):
            record_fixtures._handset_listed_first("\n".join([header, *cut]) + "\n")


# Controls, not recordings: the recorded phone row renamed. Over TCP (`adb
# connect emulator-office:5555`) a row carries no `usb:` field; over USB it
# does, whatever the serial reads like.
PHONES_NAMED_LIKE_EMULATORS = [
    pytest.param("emulator-office:5555", False, id="tcp-host"),
    pytest.param("emulator-5554", True, id="usb-serial"),
]


def _phone_as(serial: str, usb: bool, *picks: int) -> subprocess.CompletedProcess:
    lines = _listing(*picks).stdout.split("\n")
    phone = lines[1]
    assert phone.startswith("SERIALREDACTED ") and " usb:" in phone
    renamed = phone.replace("SERIALREDACTED", serial, 1)
    if not usb:
        renamed = re.sub(r" usb:\S+", "", renamed)
    assert renamed != phone and (" usb:" in renamed) is usb
    lines[1] = renamed
    return subprocess.CompletedProcess([], 0, "\n".join(lines), "")


@pytest.mark.parametrize(("serial", "usb"), PHONES_NAMED_LIKE_EMULATORS)
def test_a_phone_named_like_an_emulator_is_typed_a_device(adb, serial, usb):
    adb(_phone_as(serial, usb, 0, 1))

    types = {d["serial"]: d["type"] for d in device_utils.get_connected_devices()}

    assert types == {serial: "device", _serials(1)[0]: "emulator"}


@pytest.mark.parametrize(("serial", "usb"), PHONES_NAMED_LIKE_EMULATORS)
def test_a_phone_named_like_an_emulator_is_not_chosen_alone(adb, serial, usb):
    adb(_phone_as(serial, usb, 0))

    with pytest.raises(adb_exec.SerialRequiredError):
        device_utils.resolve_run_device(None)


@pytest.mark.parametrize(("serial", "usb"), PHONES_NAMED_LIKE_EMULATORS)
def test_a_phone_named_like_an_emulator_is_passed_over(adb, serial, usb):
    adb(_phone_as(serial, usb, 0, 1))

    assert device_utils.resolve_run_device(None) == _serials(1)[0]


@pytest.mark.parametrize(("serial", "usb"), PHONES_NAMED_LIKE_EMULATORS)
def test_a_phone_named_like_an_emulator_is_used_by_its_serial(adb, serial, usb):
    adb(_phone_as(serial, usb, 0, 1))

    assert device_utils.resolve_run_device(serial) == serial


def test_the_device_chosen_for_a_run_is_bound_to_the_transport_it_was_listed_on(adb):
    """A device that reconnects, reboots or is replaced on the serial gets another transport
    id (seen: 145 before a reboot, 148 after), and a call bound to the old one is answered
    by no device (adb_shell_transport_not_found): so no other device answers the run."""
    fake = adb(_listing(0, 1))
    _header, rows = _rows("emulator-api35", "adb_devices_handset_first")
    (transport,) = re.findall(r"\btransport_id:(\d+)", rows[1])

    serial = device_utils.resolve_run_device(None)

    assert device_utils.build_adb_command("shell", serial, "true") == [
        "adb",
        "-t",
        transport,
        "shell",
        "true",
    ]
    assert adb_exec.build_command("shell", _serials(2)[0], "true")[1] == "-s"
    assert fake.calls == [["adb", "devices", "-l"]]


def test_a_device_listed_without_a_transport_id_is_not_run_on(adb):
    """An adb too old to print transport_id leaves a run's calls open to a replacement."""
    listing = _listing(0, 1)
    bare = re.sub(r" transport_id:\d+", "", listing.stdout)
    assert bare != listing.stdout
    adb(subprocess.CompletedProcess([], 0, bare, ""))

    with pytest.raises(adb_exec.AdbError) as raised:
        device_utils.resolve_run_device(None)

    assert "transport" in str(raised.value)


def _listed_on(listing: subprocess.CompletedProcess, transport: str) -> subprocess.CompletedProcess:
    moved = re.sub(r"\btransport_id:\d+", f"transport_id:{transport}", listing.stdout)
    assert moved != listing.stdout
    return subprocess.CompletedProcess([], 0, moved, "")


def test_a_device_listed_on_another_transport_after_its_choice_is_refused(adb):
    """An adb server restarted after the choice numbers transports from 1 again, and a
    device listed first after it can hold the run's number: listed again, the chosen
    serial must be on the number it was chosen on."""
    first = _listing(0, 1)
    fake = adb(first, _listed_on(first, "999"))
    serial = device_utils.resolve_run_device(None)

    with pytest.raises(adb_exec.DeviceNotFoundError) as raised:
        device_utils.confirm_transport(serial)

    assert serial in str(raised.value) and "999" in str(raised.value)
    assert fake.calls == [["adb", "devices", "-l"]] * 2


def test_a_device_listed_on_its_transport_again_is_confirmed(adb):
    first = _listing(0, 1)
    adb(first, first)

    device_utils.confirm_transport(device_utils.resolve_run_device(None))


def test_the_first_boot_read_of_a_run_is_confirmed_as_the_chosen_device_s(adb, monkeypatch):
    from gradle import run as app_run

    first = _listing(0, 1)
    adb(first, _listed_on(first, "999"))
    monkeypatch.setattr(app_run.dump_read, "boot_id", lambda serial: "boot")
    serial = device_utils.resolve_run_device(None)

    with pytest.raises(adb_exec.DeviceNotFoundError):
        app_run.chosen_boot(serial)


def test_a_serial_two_devices_are_listed_under_is_not_chosen_between(adb):
    """Two rows under one serial (two phones sold with the same one; here the recorded
    phone's row renamed): adb refuses `-s` for it, and binding either row's transport
    would choose for the agent."""
    header, rows = _rows("emulator-api35", "adb_devices_handset_first")
    serial = rows[1].split()[0]
    twin = rows[0].replace(rows[0].split()[0], serial, 1)
    fake = adb(subprocess.CompletedProcess([], 0, "\n".join([header, twin, rows[1]]) + "\n\n", ""))

    with pytest.raises(adb_exec.MultipleDevicesError) as raised:
        device_utils.resolve_run_device(serial)

    assert serial in str(raised.value)
    assert adb_exec.target_args(serial) == ["-s", serial]
    assert fake.calls == [["adb", "devices", "-l"]]


def test_a_phone_listed_first_is_passed_over_for_the_one_ready_emulator(adb):
    fake = adb(_listing(0, 1))

    assert device_utils.resolve_run_device(None) == _serials(1)[0]
    assert fake.calls == [["adb", "devices", "-l"]]


def test_a_phone_alone_is_never_chosen_without_its_serial(adb):
    adb(_listing(0))

    with pytest.raises(adb_exec.SerialRequiredError) as raised:
        device_utils.resolve_run_device(None)
    assert "--serial SERIALREDACTED" in raised.value.remedy
    assert cli.exit_code_for(raised.value) == cli.EXIT_FAILURE


def test_several_ready_emulators_are_refused_and_named(adb):
    adb(_listing(*EVERY_ROW))

    with pytest.raises(adb_exec.MultipleDevicesError) as raised:
        device_utils.resolve_run_device(None)
    for serial in _serials(*EVERY_ROW):
        assert serial in raised.value.remedy
    assert cli.exit_code_for(raised.value) == cli.EXIT_FAILURE


def test_the_one_ready_emulator_is_used(adb):
    adb(_listing(2))

    assert device_utils.resolve_run_device(None) == _serials(2)[0]


def test_nothing_attached_is_device_unavailable(adb):
    adb(_listing())

    with pytest.raises(adb_exec.DeviceNotFoundError) as raised:
        device_utils.resolve_run_device(None)
    assert cli.exit_code_for(raised.value) == cli.EXIT_DEVICE_UNAVAILABLE


def test_an_unauthorized_emulator_beside_a_ready_one_does_not_count(adb):
    adb(_replayed("emulator-api33", "adb_devices_unauthorized"))

    assert device_utils.resolve_run_device(None) == "emulator-5556"


def test_no_ready_device_names_the_states_it_saw(adb):
    adb(_replayed("emulator-api33", "adb_devices_offline"))

    with pytest.raises(adb_exec.DeviceNotFoundError) as raised:
        device_utils.resolve_run_device(None)
    assert "emulator-5556 is offline" in str(raised.value)
    assert "emulator-5558 is unauthorized" in str(raised.value)
    assert cli.exit_code_for(raised.value) == cli.EXIT_DEVICE_UNAVAILABLE


@pytest.mark.parametrize("pick", [0, 1, EVERY_ROW[-1]])
def test_an_exact_serial_is_used_phone_or_emulator(adb, pick):
    adb(_listing(*EVERY_ROW))
    (serial,) = _serials(pick)

    assert device_utils.resolve_run_device(serial) == serial


@pytest.mark.parametrize("spelling", ["emulator", "device", "emulator-556", "5560", "", "SERIAL"])
def test_a_serial_is_matched_exactly_never_by_type_or_part(adb, spelling):
    """A7: resolve_device_identifier answers emulator-5554 for `emulator`, `emulator-555`, ``""``."""
    adb(_listing(*EVERY_ROW))

    with pytest.raises(adb_exec.DeviceNotFoundError) as raised:
        device_utils.resolve_run_device(spelling)
    assert repr(spelling) in str(raised.value)
    for serial in _serials(*EVERY_ROW):
        assert serial in raised.value.remedy


@pytest.mark.parametrize(
    ("serial", "error"),
    [
        ("emulator-5556", adb_exec.DeviceOfflineError),
        ("emulator-5558", adb_exec.DeviceUnauthorizedError),
    ],
)
def test_an_exact_serial_that_is_not_ready_says_its_state(adb, serial, error):
    adb(_replayed("emulator-api33", "adb_devices_offline"))

    with pytest.raises(error) as raised:
        device_utils.resolve_run_device(serial)
    assert serial in str(raised.value)
    assert cli.exit_code_for(raised.value) == cli.EXIT_DEVICE_UNAVAILABLE


# --- install: `adb install -r -t`, the recorded shape of success -----------


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "apk"),
    [
        ("adb_install_rt_fresh", "app-debug.apk"),
        ("adb_install_rt_replace", "app-debug.apk"),
        ("adb_install_rt_test_only", "app-debug-test-only.apk"),
    ],
)
def test_the_run_install_succeeds_as_recorded(adb, profile, name, apk):
    fake = adb(_replayed(profile, name))

    result = app_ops.install_apk(SERIAL, apk, replace=True, allow_test_only=True)

    assert result.installed is True
    assert result.reason is None and result.failure_code is None
    assert fake.calls == [["adb", "-s", SERIAL, "install", "-r", "-t", apk]]
    assert (result.call.returncode, result.call.came_back) == (0, True)
    assert result.call.stdout == _profile(profile).text(name)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "apk", "code"),
    [
        (
            "adb_install_rt_unsigned",
            "app-release-unsigned.apk",
            "INSTALL_PARSE_FAILED_NO_CERTIFICATES",
        ),
        ("adb_install_test_only_without_t", "app-debug-test-only.apk", "INSTALL_FAILED_TEST_ONLY"),
        (
            "adb_install_other_signer",
            "app-debug-other-signer.apk",
            "INSTALL_FAILED_UPDATE_INCOMPATIBLE",
        ),
        ("adb_install_downgrade", "app-debug.apk", "INSTALL_FAILED_VERSION_DOWNGRADE"),
    ],
)
def test_a_refused_install_keeps_both_streams_and_names_its_reason(adb, profile, name, apk, code):
    flags = _recorded_install_flags(profile, name, apk)
    fake = adb(_replayed(profile, name))
    stderr = _profile(profile).text(f"{name}_stderr")

    result = app_ops.install_apk(SERIAL, apk, replace="-r" in flags, allow_test_only="-t" in flags)

    assert fake.calls == [["adb", "-s", SERIAL, "install", *flags, apk]]

    assert result.installed is False
    assert result.failure_code == code
    assert result.reason == [line for line in stderr.splitlines() if line.strip()][-1]
    assert result.call.returncode == 1
    assert (result.call.stdout, result.call.stderr) == (_profile(profile).text(name), stderr)


@pytest.mark.parametrize("profile", PROFILES)
def test_success_is_the_recorded_shape_not_a_status_alone(adb, profile):
    """Exit 0 without the `Success` line, or the line with a failing status, is not installed."""
    success = _replayed(profile, "adb_install_rt_fresh")
    cut = success.stdout.replace("Success\n", "")
    assert cut != success.stdout

    adb(subprocess.CompletedProcess([], 0, cut, ""))
    without_line = app_ops.install_apk(SERIAL, "app-debug.apk")
    adb(subprocess.CompletedProcess([], 1, success.stdout, ""))
    failing_status = app_ops.install_apk(SERIAL, "app-debug.apk")

    assert without_line.installed is False and "Success" in without_line.reason
    assert failing_status.installed is False and "exited 1" in failing_status.reason


def test_an_install_that_never_came_back_is_told_apart_from_an_empty_answer(adb):
    adb(subprocess.TimeoutExpired(["adb"], 300))

    result = app_ops.install_apk(SERIAL, "app-debug.apk")

    assert result.installed is False
    assert result.call.came_back is False and result.call.returncode is None
    assert "300" in result.reason and "no result" in result.reason
    with pytest.raises(adb_exec.AdbTimeoutError) as raised:
        result.call.raise_if_no_answer()
    assert raised.value is result.call.error


def test_a_call_that_came_back_raises_nothing(adb, recorded):
    adb(subprocess.CompletedProcess([], 0, recorded.text("adb_install_replace"), ""))

    result = app_ops.install_apk(SERIAL, "app-debug.apk")

    assert result.call.error is None
    result.call.raise_if_no_answer()


def test_an_install_path_that_says_device_not_found_is_confirmed_before_it_is_believed(adb):
    """adb echoes the path on stderr (adb_install_missing_apk_echo): one get-state decides."""
    echo = _replayed("emulator-api33", "adb_install_missing_apk_echo")
    # The not-found message lists what is attached (`adb devices`) before the probe.
    fake = adb(echo, _listing(1), _replayed("emulator-api35", "adb_get_state"))

    result = app_ops.install_apk(SERIAL, "/nonexistent/device 'aes-spoof' not found.apk")

    assert result.installed is False
    assert result.reason == echo.stderr.strip()
    assert [call[-1] for call in fake.calls[1:]] == ["devices", "get-state"]


def test_the_install_never_downgrades_or_uninstalls(adb):
    fake = adb(*(_replayed("emulator-api35", "adb_install_downgrade") for _ in range(4)))

    for replace in (True, False):
        for allow_test_only in (True, False):
            app_ops.install_apk(
                SERIAL, "app-debug.apk", replace=replace, allow_test_only=allow_test_only
            )

    assert all("-d" not in call and "uninstall" not in call for call in fake.calls)
    assert [call[4:] for call in fake.calls] == [
        ["-r", "-t", "app-debug.apk"],
        ["-r", "app-debug.apk"],
        ["-t", "app-debug.apk"],
        ["app-debug.apk"],
    ]


# --- launch: what was asked for, what Android reported ---------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_the_run_launch_pins_the_user_and_reads_the_report(adb, profile):
    fake = adb(_replayed(profile, "am_start_w_user_current"))
    component = f"{PACKAGE}/.DefaultActivity"

    result = app_ops.launch_activity(SERIAL, component, user=0)

    assert fake.calls == [
        [
            "adb", "-s", SERIAL, "shell", "am", "start", "-W", "--user", "0",
            "-n", component, "-a", "android.intent.action.MAIN",
        ]
    ]  # fmt: skip
    assert result.accepted is True
    assert (result.requested, result.reported) == (component, component)
    assert result.report["launchstate"] == "COLD"
    assert result.error is None


def _recorded_launch(profile: str, name: str) -> list[str]:
    """The `am start` argv ``name`` was recorded with: the last command of its manifest line."""
    words = _entry(profile, name)["command"].split(";")[-1].split()
    assert words[:5] == ["adb", "shell", "am", "start", "-W"], words
    return words[1:]


RUN_LAUNCHES = [
    # (recording, component asked for, whether the launcher's category is sent)
    ("am_start_w_stop_running", f"{PACKAGE}/.DefaultActivity", True),
    ("am_start_w_stop_running_crash", f"{PACKAGE}/.CrashOnLaunchActivity", False),
]


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(("name", "component", "launcher"), RUN_LAUNCHES)
def test_a_stopping_launch_sends_what_was_recorded_and_reads_its_report(
    adb, profile, name, component, launcher
):
    """`--run`'s launch: -S first, the user pinned, the LAUNCHER category for the launcher alone.

    The argv is compared with the one the recording was made with, read off
    its manifest; the report's extra `Stopping:` line is not a key.
    """
    fake = adb(_replayed(profile, name))

    result = app_ops.launch_activity(
        SERIAL,
        component,
        user=0,
        stop=True,
        categories=(app_ops.LAUNCHER_CATEGORY,) if launcher else (),
    )

    (call,) = fake.calls
    assert call[:3] == ["adb", "-s", SERIAL]
    assert call[3:] == _recorded_launch(profile, name)
    assert result.accepted is True
    assert (result.requested, result.reported) == (component, component)
    assert result.stopped is True
    assert "stopping" not in result.report


def test_a_launch_that_does_not_stop_says_so(adb):
    adb(_replayed("emulator-api35", "am_start_w_user_current"))

    result = app_ops.launch_activity(SERIAL, f"{PACKAGE}/.DefaultActivity", user=0)

    assert result.stopped is False


def test_an_alias_is_reported_apart_from_what_was_asked(adb):
    adb(_replayed("emulator-api35", "am_start_wait_settings"))

    result = app_ops.launch_activity(SERIAL, "com.android.settings/.Settings")

    assert result.accepted is True
    assert result.requested == "com.android.settings/.Settings"
    assert result.reported == "com.android.settings/.homepage.SettingsHomepageActivity"


def test_a_failed_launch_keeps_the_diagnostic_on_stdout(adb):
    recorded = _replayed("emulator-api35", "am_start_wait_missing")
    adb(recorded)

    result = app_ops.launch_activity(SERIAL, "com.android.settings/.NoSuchActivity")

    assert result.accepted is False
    assert result.call.returncode == 1 and result.call.stdout == recorded.stdout
    assert result.error.startswith("Activity class {com.android.settings/")
    assert result.answered is True and result.android_accepted is False


@pytest.mark.parametrize("profile", PROFILES)
def test_a_launch_that_ended_as_adb_ends_a_lost_shell_has_no_known_answer(adb, profile):
    """Exit 255 with nothing said is how adb ends a shell whose device went away
    (recorded); `am start` refuses with an `Error:` line and exit 1, so this is no refusal."""
    adb(_replayed(profile, "adb_shell_lost_mid_command"))

    result = app_ops.launch_activity(SERIAL, "com.android.settings/.Settings")

    assert result.call.returncode == 255 and result.answered is False
    assert result.accepted is False and result.android_accepted is None


@pytest.mark.parametrize("profile", PROFILES)
def test_status_ok_before_a_lost_shell_s_exit_is_android_accepting_and_adb_failing(adb, profile):
    """A recorded `Status: ok` answer with the exit adb gives a shell whose device went
    away (both recorded): adb's client writes a shell's output before its exit status, so
    Android's answer can come back in a call that failed."""
    ok = _replayed(profile, "am_start_w_stop_running")
    assert "Status: ok" in ok.stdout
    lost = _entry(profile, "adb_shell_lost_mid_command")["exit_status"]
    adb(subprocess.CompletedProcess([], lost, ok.stdout, ok.stderr))

    result = app_ops.launch_activity(SERIAL, "com.android.settings/.Settings")

    assert result.answered is True and result.android_accepted is True
    assert result.accepted is False


def test_a_launch_that_got_no_result_has_no_known_answer():
    call = app_ops.AdbCall(["adb"], None, timeout=15.0)

    result = app_ops.LaunchResult("com.android.settings/.Settings", 0, call)

    assert result.answered is False and result.android_accepted is None


@pytest.mark.parametrize("profile", PROFILES)
def test_status_ok_is_android_accepting_the_launch_not_the_app_surviving(adb, profile):
    """Both crash-on-launch recordings say `Status: ok`, with no TotalTime (A6)."""
    adb(_replayed(profile, "am_start_w_crash_on_launch"))

    result = app_ops.launch_activity(SERIAL, f"{PACKAGE}/.CrashOnLaunchActivity")

    assert result.accepted is True
    assert result.report["launchstate"] == "UNKNOWN (0)"
    assert "totaltime" not in result.report


def test_status_ok_with_a_nonzero_exit_is_not_accepted(adb):
    """Control: the recorded pinned launch with its exit status changed to 1 (not recorded)."""
    answer = _replayed("emulator-api35", "am_start_w_user_current")
    assert answer.returncode == 0 and "Status: ok" in answer.stdout
    answer.returncode = 1
    adb(answer)

    result = app_ops.launch_activity(SERIAL, f"{PACKAGE}/.DefaultActivity", user=0)

    assert result.status == "ok"
    assert result.accepted is False


def test_an_exit_0_without_status_ok_is_not_accepted(adb):
    """Control: the recorded missing-activity answer with its exit status changed to 0."""
    answer = _replayed("emulator-api35", "am_start_wait_missing")
    assert answer.returncode == 1 and "Status:" not in answer.stdout
    answer.returncode = 0
    adb(answer)

    result = app_ops.launch_activity(SERIAL, "com.android.settings/.NoSuchActivity")

    assert result.status is None
    assert result.accepted is False


def test_a_launch_that_never_came_back_is_not_accepted(adb):
    adb(subprocess.TimeoutExpired(["adb"], 60))

    result = app_ops.launch_activity(SERIAL, f"{PACKAGE}/.DefaultActivity", user=0, timeout=60)

    assert result.call.came_back is False
    assert result.accepted is False and result.status is None


# --- the launcher component ------------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_the_scaffold_resolves_to_its_launcher_activity(adb, profile):
    fake = adb(_replayed(profile, "resolve_activity_launcher_scaffold"))

    resolution = app_ops.resolve_launcher(SERIAL, PACKAGE)

    assert resolution.component == f"{PACKAGE}/.DefaultActivity"
    assert fake.calls[0][3:] == [
        "shell", "cmd", "package", "resolve-activity", "--brief",
        "-c", "android.intent.category.LAUNCHER", PACKAGE,
    ]  # fmt: skip


@pytest.mark.parametrize("profile", PROFILES)
def test_a_package_with_no_launcher_activity_resolves_to_none(adb, profile):
    adb(_replayed(profile, "resolve_activity_no_launcher"))

    resolution = app_ops.resolve_launcher(SERIAL, "com.android.localtransport")

    assert resolution.component is None
    assert resolution.call.stdout == _profile(profile).text("resolve_activity_no_launcher")


def test_a_component_of_another_package_is_not_taken_as_the_launcher(adb):
    adb(_replayed("emulator-api35", "resolve_activity_launcher_scaffold"))

    assert app_ops.resolve_launcher(SERIAL, f"{PACKAGE}.other").component is None


# A whole component in place of a package, as `app_launcher --launch pkg/.Class`
# passes it: the package manager resolves that class whatever its category and
# answers in short form, or `No activity found`.
COMPONENT_CASES = (
    ("resolve_activity_component_scaffold", f"{PACKAGE}/.DefaultActivity", ".DefaultActivity"),
    (
        "resolve_activity_component_full_class",
        f"{PACKAGE}/{PACKAGE}.DefaultActivity",
        ".DefaultActivity",
    ),
    (
        "resolve_activity_component_not_launcher",
        f"{PACKAGE}/.TestTagsActivity",
        ".TestTagsActivity",
    ),
    ("resolve_activity_component_missing", f"{PACKAGE}/.NoSuchActivity", None),
)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(("name", "asked", "short_class"), COMPONENT_CASES)
def test_a_whole_component_resolves_to_the_class_the_package_manager_names(
    adb, profile, name, asked, short_class
):
    assert _entry(profile, name)["command"].endswith(f" {asked}")
    fake = adb(_replayed(profile, name))

    resolution = app_ops.resolve_launcher(SERIAL, asked)

    assert resolution.component == (f"{PACKAGE}/{short_class}" if short_class else None)
    assert fake.calls[0][-1] == asked


def test_a_whole_component_answered_in_another_package_is_not_taken(adb):
    """Control: the recorded answer, asked for under another package's name."""
    adb(_replayed("emulator-api35", "resolve_activity_component_scaffold"))

    assert app_ops.resolve_launcher(SERIAL, f"{PACKAGE}.other/.DefaultActivity").component is None


def test_the_header_line_alone_is_not_a_component(recorded):
    header = recorded.lines("resolve_activity_launcher")[0]
    assert header.startswith("priority=")

    assert app_ops.parse_resolved_component(header + "\n", "com.android.settings") is None
    assert app_ops.parse_resolved_component("", "com.android.settings") is None


def test_the_settings_recording_still_resolves(recorded):
    output = recorded.text("resolve_activity_launcher")

    assert app_ops.parse_resolved_component(output, "com.android.settings") == (
        "com.android.settings/.Settings"
    )


# --- an explicit --activity -------------------------------------------------


@pytest.mark.parametrize(
    ("application_id", "activity", "component"),
    [
        (PACKAGE, ".DefaultActivity", f"{PACKAGE}/.DefaultActivity"),
        (PACKAGE, f"{PACKAGE}.DefaultActivity", f"{PACKAGE}/{PACKAGE}.DefaultActivity"),
        (PACKAGE, f"{PACKAGE}/.DefaultActivity", f"{PACKAGE}/.DefaultActivity"),
        # The class need not start with the package: the other-app recording
        # launches com.example.composefixture.other/com.example.composefixture.CrashOnLaunchActivity.
        (
            f"{PACKAGE}.other",
            f"{PACKAGE}.other/{PACKAGE}.CrashOnLaunchActivity",
            f"{PACKAGE}.other/{PACKAGE}.CrashOnLaunchActivity",
        ),
        (PACKAGE, "Outer$Inner", f"{PACKAGE}/Outer$Inner"),
    ],
)
def test_an_explicit_activity_becomes_a_component_of_the_built_package(
    application_id, activity, component
):
    assert app_ops.component_for(application_id, activity) == component


def test_an_activity_of_another_package_is_refused():
    with pytest.raises(ValueError) as raised:
        app_ops.component_for(PACKAGE, "com.android.settings/.Settings")
    assert "com.android.settings" in str(raised.value) and PACKAGE in str(raised.value)


@pytest.mark.parametrize(
    "activity",
    ["", "/", f"{PACKAGE}/", "/.Main", ".", "..Main", "a b", ".Main;id", "a/b/c", "1Main"],
)
def test_an_activity_that_is_not_a_class_name_is_refused(activity):
    with pytest.raises(ValueError):
        app_ops.component_for(PACKAGE, activity)


# --- the user a launch runs as, and that user's uid ------------------------


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("name", ["am_get_current_user", "am_get_current_user_two_users"])
def test_the_current_user_is_read(adb, profile, name):
    fake = adb(_replayed(profile, name))

    user, call = app_ops.current_user(SERIAL)

    assert user == 0
    assert fake.calls[0][3:] == ["shell", "am", "get-current-user"]
    assert call.came_back


def test_an_answer_that_is_not_a_user_id_is_unknown(adb):
    adb(_replayed("emulator-api35", "resolve_activity_no_launcher"))

    assert app_ops.current_user(SERIAL)[0] is None


@pytest.mark.parametrize("profile", PROFILES)
def test_each_user_s_uid_is_read_for_that_user_alone(adb, profile):
    owner = _replayed(profile, "package_list_uid_user_owner")
    secondary = _replayed(profile, "package_list_uid_user_secondary")
    user = int(_entry(profile, "package_list_uid_user_owner")["secondary_user"])
    listed = _entry(profile, "package_list_uid_user_owner")["all_users_listing"]
    fake = adb(owner, secondary)

    owner_uid, _ = app_ops.package_uid_for_user(SERIAL, PACKAGE, 0)
    secondary_uid, _ = app_ops.package_uid_for_user(SERIAL, PACKAGE, user)

    assert listed.endswith(f"uid:{owner_uid},{secondary_uid}")
    assert owner_uid < app_ops.PER_USER_RANGE
    assert secondary_uid // app_ops.PER_USER_RANGE == user
    assert fake.calls[1][3:] == [
        "shell", "cmd", "package", "list", "packages", "-U", "--user", str(user), PACKAGE,
    ]  # fmt: skip


@pytest.mark.parametrize("profile", PROFILES)
def test_a_uid_listed_for_another_user_is_not_taken(adb, profile):
    adb(_replayed(profile, "package_list_uid_user_secondary"))

    assert app_ops.package_uid_for_user(SERIAL, PACKAGE, 0)[0] is None


@pytest.mark.parametrize("profile", PROFILES)
def test_two_uids_and_no_evidence_of_which_is_unknown_never_the_union(adb, profile):
    adb(_replayed(profile, "package_list_uid_two_users"))

    assert app_ops.package_uid_for_user(SERIAL, PACKAGE, 0)[0] is None


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("name", "package", "user_key"),
    [
        ("package_list_uid_user_not_installed", PACKAGE, "secondary_user"),
        ("package_list_uid_user_missing", "com.android.settings", "missing_user"),
    ],
)
def test_nothing_listed_for_the_user_is_unknown(adb, profile, name, package, user_key):
    user = int(_entry(profile, name)[user_key])
    fake = adb(_replayed(profile, name))

    uid, call = app_ops.package_uid_for_user(SERIAL, package, user)

    assert uid is None and call.returncode == 0 and not call.stdout.strip()
    assert fake.calls[0][-4:] == ["-U", "--user", str(user), package]


@pytest.mark.parametrize("profile", PROFILES)
def test_the_target_user_is_the_current_user_and_its_uid(adb, profile):
    adb(
        _replayed(profile, "am_get_current_user"), _replayed(profile, "package_list_uid_user_owner")
    )
    uid = int(_profile(profile).text("package_list_uid_user_owner").split("uid:")[1])

    target = app_ops.target_user(SERIAL, PACKAGE)

    assert (target.user, target.uid, target.reason) == (0, uid, None)
    assert len(target.calls) == 2


@pytest.mark.parametrize("profile", PROFILES)
def test_a_package_not_installed_for_the_current_user_leaves_the_uid_unknown(adb, profile):
    """Control: the empty answer recorded for a secondary user without the package, given for 0.

    No recording has the package missing for the current user: the run
    installs it first.
    """
    adb(
        _replayed(profile, "am_get_current_user"),
        _replayed(profile, "package_list_uid_user_not_installed"),
    )

    target = app_ops.target_user(SERIAL, PACKAGE)

    assert (target.user, target.uid) == (0, None)
    assert "user 0" in target.reason


def test_a_uid_listing_that_never_came_back_says_so(adb):
    adb(_replayed("emulator-api35", "am_get_current_user"), subprocess.TimeoutExpired(["adb"], 30))

    target = app_ops.target_user(SERIAL, PACKAGE)

    assert (target.user, target.uid) == (0, None)
    assert "no result came back" in target.reason
    assert "lists no uid" not in target.reason


def test_a_uid_listing_that_failed_says_how(adb):
    """Control: `pm path`'s recorded exit 1 with nothing printed, as the listing's answer."""
    failed = _replayed("emulator-api35", "pm_path_absent")
    assert failed.returncode == 1 and not (failed.stdout or failed.stderr)
    adb(_replayed("emulator-api35", "am_get_current_user"), failed)

    target = app_ops.target_user(SERIAL, PACKAGE)

    assert (target.user, target.uid) == (0, None)
    assert "exited" in target.reason and "lists no uid" not in target.reason


def test_an_unknown_current_user_asks_for_no_uid(adb):
    fake = adb(_replayed("emulator-api35", "resolve_activity_no_launcher"))

    target = app_ops.target_user(SERIAL, PACKAGE)

    assert (target.user, target.uid) == (None, None) and target.reason
    assert len(fake.calls) == 1
