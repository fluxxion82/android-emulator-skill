"""The recorder refuses to change a device it cannot prove is an emulator.

`adb devices` lists a physical phone before `emulator-5554`, and the recorder's
serial is optional: with none given, adb uses $ANDROID_SERIAL or the only device
attached. Fixtures that change the device they run on -- launch, tap, grant,
broadcast, override the display, write files -- are marked ``emulator_only``,
and `record()` refuses the whole run, before any adb call, unless the target is
provably an emulator. The rule is the one tests/conftest.py's
``emulator_only_device`` applies to live tests: the serial starts `emulator-`.

Every adb call here is faked to raise, so a refusal that came too late -- after
the getprop that opens a run -- fails loudly instead of reaching a device. The
"phone" is a made-up serial in the shape of a USB one; no real device's serial
appears in this file.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from types import SimpleNamespace

import pytest
import record_fixtures as rf
from conftest import RECORDED_ROOT, RecordedFixtures
from test_android_health_check import (
    TOOL_OPTIONS_NOTICE,
    VERSION_IN_NOTICE,
    _tool_options_banner,
)

PHONE_SHAPED = "98ZZ1FFBA00000"
EMULATOR = "emulator-5554"

MUTATING = sorted(f.name for f in rf.FIXTURES if f.emulator_only)
READ_ONLY = "cmd_statusbar_help"

# Fixtures that run no device command at all: the throwaway-AVD lifecycle works
# on the host, in a private AVD home, and the Java sdkmanager listings read the
# host's SDK. Named so the rule below cannot be satisfied by hiding a device
# call inside a capture callable.
HOST_ONLY = frozenset(
    {
        "avdmanager_create",
        "avd_config_ini",
        "avdmanager_delete",
        "avdmanager_delete_missing",
        "sdkmanager_java_list_installed",
        "sdkmanager_java_list",
        # Host adb aimed at a serial that is not attached: it reaches no device.
        "adb_waiting_for_device",
        # Host adb with no target, run only while two or more devices are
        # attached and with ANDROID_SERIAL removed: adb refuses it unaddressed.
        "adb_more_than_one_device",
        # Host adb aimed at a transport id past every id the host lists: no
        # device holds it, so adb refuses it before any device is reached.
        "adb_shell_transport_not_found",
        "adb_transport_not_found",
    }
)

# Token sequences that change a device. A `wm size` / `wm density` with a
# further argument (a value, or `reset`) is handled separately: the bare
# command only reads.
CHANGES_THE_DEVICE = (
    ("am", "start"),
    ("am", "broadcast"),
    ("am", "profile"),
    ("am", "force-stop"),
    ("am", "kill"),
    ("pm", "grant"),
    ("pm", "revoke"),
    ("pm", "clear"),
    ("settings", "put"),
    ("logcat", "-c"),
    ("emu", "sms", "send"),
    ("emu", "avd", "snapshot", "load"),
    ("emu", "avd", "snapshot", "save"),
    ("emu", "avd", "snapshot", "delete"),
    ("cmd", "notification", "post"),
    ("input",),
    ("install",),
    ("uninstall",),
    ("mkdir",),
    ("ln",),
    ("rm",),
    ("touch",),
)


class _AdbReachedError(Exception):
    """Raised by the fake adb: the run got as far as talking to a device."""


@pytest.fixture
def adb_calls(monkeypatch, tmp_path):
    """Fake every subprocess call to raise, and keep the recorder off the real corpus."""
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        raise _AdbReachedError(cmd)

    monkeypatch.setattr(rf.subprocess, "run", fake_run)
    monkeypatch.setattr(rf, "RECORDED_ROOT", tmp_path)
    monkeypatch.delenv("ANDROID_SERIAL", raising=False)
    return calls


@pytest.mark.parametrize("name", MUTATING)
def test_a_fixture_that_changes_the_device_is_refused_for_a_phone(adb_calls, tmp_path, name):
    assert rf.record(PHONE_SHAPED, {name}, "guard") == 2
    assert adb_calls == [], f"{name}: adb was called before the refusal"
    assert list(tmp_path.iterdir()) == [], "the refused run created a profile directory"


def test_the_refusal_says_why_and_what_to_do(adb_calls, capsys):
    rf.record(PHONE_SHAPED, {"run_as_ls_symlink_space"}, "guard")
    err = capsys.readouterr().err
    assert repr(PHONE_SHAPED) in err
    assert "not an emulator" in err
    assert "--serial emulator-" in err


def test_no_serial_is_not_proof_of_an_emulator(adb_calls):
    """adb would pick the only device attached -- which may be a phone."""
    assert rf.record(None, {"am_profile_hang"}, "guard") == 2
    assert adb_calls == []


def test_android_serial_naming_a_phone_is_refused(adb_calls, monkeypatch):
    """With no --serial, adb uses $ANDROID_SERIAL, so that is what is checked."""
    monkeypatch.setenv("ANDROID_SERIAL", PHONE_SHAPED)
    assert rf.record(None, {"am_profile_hang"}, "guard") == 2
    assert adb_calls == []


def test_a_mixed_selection_is_refused_whole(adb_calls):
    """One mutating fixture in the selection stops the read-only ones too."""
    assert rf.record(PHONE_SHAPED, {READ_ONLY, "input_text_nonascii"}, "guard") == 2
    assert adb_calls == []


def test_an_emulator_serial_gets_past_the_guard(adb_calls):
    with pytest.raises(_AdbReachedError):
        rf.record(EMULATOR, {"run_as_ls_symlink_space"}, "guard")
    assert adb_calls[0][:3] == ["adb", "-s", EMULATOR]


@pytest.mark.parametrize("serial", ["emulator-office:5555", "emulator-5554x", "emulator-"])
def test_a_serial_that_only_starts_like_an_emulator_is_refused(adb_calls, serial):
    """`adb connect emulator-office:5555` names a phone `emulator-office:5555`."""
    assert rf.record(serial, {"run_as_ls_symlink_space"}, "guard") == 2
    assert adb_calls == []


@pytest.mark.parametrize("serial", ["emulator-office:5555", "emulator-5554x", PHONE_SHAPED])
def test_the_gradle_recorder_refuses_the_same_serials(serial):
    import record_gradle_fixtures as rg

    needing = [f for f in rg.FIXTURES if f.android_serial == rg.SERIAL_FROM_ARGS]
    assert needing, "no Gradle fixture needs --serial any more; pick another control"
    assert rg._serial_refusal(serial, needing[:1]) is not None
    assert rg._serial_refusal(EMULATOR, needing[:1]) is None


def test_the_live_tests_take_only_emulator_port_serials():
    from conftest import emulator_serials

    assert emulator_serials([EMULATOR, "emulator-office:5555", PHONE_SHAPED]) == [EMULATOR]


def test_android_serial_naming_an_emulator_gets_past_the_guard(adb_calls, monkeypatch):
    monkeypatch.setenv("ANDROID_SERIAL", EMULATOR)
    with pytest.raises(_AdbReachedError):
        rf.record(None, {"run_as_ls_symlink_space"}, "guard")
    # The env var is resolved into the argv, not left for adb to read.
    assert adb_calls[0][:3] == ["adb", "-s", EMULATOR]


def test_no_serial_at_all_is_refused_even_for_a_read_only_fixture(adb_calls, capsys):
    """Every run reads getprop first; with no serial adb would pick the device."""
    assert rf.record(None, {READ_ONLY}, "guard") == 2
    assert adb_calls == []
    assert "no target serial" in capsys.readouterr().err


def test_a_device_argv_cannot_be_built_without_a_serial():
    for missing in (None, ""):
        with pytest.raises(ValueError):
            rf._adb_argv(missing, ["shell", "true"])
    with pytest.raises(ValueError):
        rf._run_host(["adb", "shell", "true"])
    with pytest.raises(ValueError):
        rf._run_host_adb(["shell", "true"])


class _FakeClock:
    """``time`` for the recorder: sleeping advances the clock, so polls end at once."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


class _FakeChild:
    """A Popen child that never exits on its own, like `input` into a stalled window."""

    def __init__(self, argv, calls, **kwargs):
        calls.append((list(argv), kwargs.get("env")))
        self.argv = argv
        self.text = kwargs.get("text", False)
        self.stopped = False
        self.returncode = 0

    def _stop(self) -> None:
        self.stopped = True

    def poll(self):
        return 0 if self.stopped else None

    kill = terminate = _stop

    def wait(self, timeout=None):
        if not self.stopped:
            raise rf.subprocess.TimeoutExpired(self.argv, timeout)
        return 0

    def communicate(self, timeout=None):
        self.wait(timeout)
        return ("", "") if self.text else (b"", b"")


# A run names no device but the resolved one, except these, each by design:
# host-scope adb (no device at all), and adb_waiting_for_device, whose
# ANDROID_SERIAL pins a serial that is not attached.
NOT_ATTACHED = "no-such-serial-xyz"


def test_every_adb_call_of_a_full_run_names_the_resolved_serial(monkeypatch, tmp_path):
    """R1: the whole recorder, every device fixture, the serial from $ANDROID_SERIAL alone.

    Each subprocess answers exit 0 with empty output (getprop says 33, so the run
    starts, and `pm list users` gives its API 33 recording, so a throwaway user
    can be made); most captures then fail, after issuing the commands that lead
    up to them -- which is what is checked. The steps that write (reboot,
    create-user, the key event, the window mark) are required to appear, so a
    run that died early cannot pass by issuing nothing.
    """
    calls: list[tuple[list[str], dict | None]] = []
    users = RecordedFixtures(RECORDED_ROOT / "emulator-api33").text("pm_list_users")
    # The host lists the emulator (recorded), so a recorder that reboots it finds
    # the transport it reboots by; a transport recorder picks one past it.
    listing = RecordedFixtures(RECORDED_ROOT / "emulator-api35").text("adb_devices_single")
    (row,) = [line.split() for line in listing.splitlines()[1:] if line.strip()]
    (transport,) = [field.split(":", 1)[1] for field in row if field.startswith("transport_id:")]
    assert row[0] == EMULATOR
    named = (["-s", EMULATOR], ["-t", transport], ["-t", str(int(transport) + 100000)])

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("env")))
        out = "33\n" if "getprop" in argv else ""
        if argv[-3:] == ["pm", "list", "users"]:
            out = users
        if argv[1:] == ["devices", "-l"]:
            out = listing
        if not kwargs.get("text"):
            return rf.subprocess.CompletedProcess(argv, 0, out.encode(), b"")
        return rf.subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(rf.subprocess, "run", fake_run)
    monkeypatch.setattr(rf.subprocess, "Popen", lambda argv, **kw: _FakeChild(argv, calls, **kw))
    monkeypatch.setattr(rf, "time", _FakeClock())
    monkeypatch.setattr(rf, "RECORDED_ROOT", tmp_path)
    monkeypatch.setenv("ANDROID_SERIAL", EMULATOR)

    # Every fixture but the SDK-tool ones, which run no adb and read real files
    # off the host; the two host adb ones stay in, to hold their exemptions.
    sdk_tools = HOST_ONLY - {
        "adb_waiting_for_device",
        "adb_more_than_one_device",
        "adb_shell_transport_not_found",
        "adb_transport_not_found",
    }
    rf.record(None, rf._known_names() - sdk_tools, "full")

    adb = [(argv, env) for argv, env in calls if argv and argv[0] == "adb"]
    unnamed = [
        argv
        for argv, env in adb
        if argv[1:3] not in named
        and argv[1] not in rf._HOST_ADB_SUBCOMMANDS
        and not (env and env.get("ANDROID_SERIAL") == NOT_ATTACHED)
    ]
    assert not unnamed, f"adb argv without -s {EMULATOR}: {unnamed}"

    issued = [" ".join(argv) for argv, _env in adb]
    for step in (
        f"adb -t {transport} reboot",
        f"adb -s {EMULATOR} shell pm create-user",
        f"adb -s {EMULATOR} shell input keyevent",
        f"adb -s {EMULATOR} shell log -t aes-recorder",
    ):
        assert any(line.startswith(step) for line in issued), f"never issued: {step}"


def test_the_java_version_selector_runs_no_adb_of_its_own(monkeypatch, tmp_path, recorded):
    """`--only java_version` is host-only: past the run's getprop, no adb at all.

    No java_home here and one java on PATH, answering with the recorded JDK 17
    banner. What the manifest says about the file must be what
    ``recorder_text`` says, with the host's path kept out of it.
    """
    banner = recorded.text("java_version_17")
    java = "/opt/jdk-17/bin/java"
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        if argv[0] == "adb":
            return rf.subprocess.CompletedProcess(argv, 0, "35\n", "")
        return rf.subprocess.CompletedProcess(argv, 0, "", banner)

    which = rf.shutil.which
    monkeypatch.setattr(rf.subprocess, "run", fake_run)
    monkeypatch.setattr(rf, "RECORDED_ROOT", tmp_path)
    monkeypatch.setattr(rf, "_JAVA_HOME_TOOL", tmp_path / "no-java_home")
    monkeypatch.setattr(rf.shutil, "which", lambda name: java if name == "java" else which(name))

    assert rf.record(EMULATOR, {rf.JAVA_VERSION_FIXTURE}, "host") == 0

    adb = [argv for argv in calls if argv[0] == "adb"]
    assert adb and all(argv[:5] == ["adb", "-s", EMULATOR, "shell", "getprop"] for argv in adb)
    assert [argv for argv in calls if argv[0] != "adb"] == [[java, "-version"]]
    (entry,) = json.loads((tmp_path / "host" / "MANIFEST.json").read_text("utf-8"))["fixtures"]
    assert entry["name"] == "java_version_17" and entry["java"] == java
    assert (entry["command"], entry["description"]) == rf.recorder_text(entry["name"])
    assert (tmp_path / "host" / "java_version_17.txt").read_text("utf-8") == banner


NOTICES = [
    pytest.param(TOOL_OPTIONS_NOTICE, id="plain-notice"),
    pytest.param(VERSION_IN_NOTICE, id="notice-saying-version-21"),
]


@pytest.mark.parametrize("notice", NOTICES)
def test_the_recorder_finds_the_version_line_past_a_startup_notice(recorded, notice):
    banner = _tool_options_banner(recorded.text("java_version_11"), notice)

    assert rf._java_version_line(banner) == recorded.lines("java_version_11")[0]


@pytest.mark.parametrize("notice", NOTICES)
def test_a_banner_recorded_under_java_tool_options_is_refused(monkeypatch, recorded, notice):
    """The committed banners are what a plain `java -version` prints, verbatim.

    A capture with a notice ahead of the version line is refused rather than
    committed with it, whatever the notice says -- one that echoes
    ``version "21"`` must not be taken for a JDK 21's banner. The notice case
    is the health check's to handle, and its test derives that input from
    these recordings.
    """
    java = rf.Path("/opt/jdk-11/bin/java")
    banner = _tool_options_banner(recorded.text("java_version_11"), notice)
    monkeypatch.setattr(rf, "_host_java_binaries", lambda: [("PATH", java)])
    monkeypatch.setattr(rf, "_run_host", lambda _argv: rf.Capture("", banner, 0))

    with pytest.raises(rf.CaptureError, match="before its banner") as refused:
        rf._capture_java_versions()
    assert "unset JAVA_TOOL_OPTIONS" in str(refused.value)


def test_a_read_only_fixture_is_not_refused(adb_calls):
    """The guard is about changing a device, not about reading one."""
    assert not rf.FIXTURES[[f.name for f in rf.FIXTURES].index(READ_ONLY)].emulator_only
    with pytest.raises(_AdbReachedError):
        rf.record(PHONE_SHAPED, {READ_ONLY}, "guard")


def _tokens(argv: list[str]) -> list[str]:
    """Shell words in ``argv``, with quoted inner commands (`sh -c '...'`) split too."""
    out: list[str] = []
    for arg in argv:
        words = shlex.split(arg) if any(c.isspace() for c in arg) else [arg]
        for word in words:
            out.extend(_tokens([word]) if any(c.isspace() for c in word) else [word])
    return out


def _changes_the_device(argv: list[str]) -> bool:
    words = _tokens(argv)
    for at in range(len(words)):
        for sequence in CHANGES_THE_DEVICE:
            if tuple(words[at : at + len(sequence)]) == sequence:
                return True
        if words[at] == "wm" and at + 2 < len(words) and words[at + 1] in ("size", "density"):
            return True
    return False


def test_every_fixture_that_changes_the_device_is_marked_emulator_only():
    """The ratchet: a new fixture that changes the device must say so.

    A fixture changes the device if it has setup or teardown steps (they exist
    to put the device into a state and back), runs a capture callable that
    drives it, or its own command contains one of CHANGES_THE_DEVICE.
    """
    unmarked = []
    for fixture in rf.FIXTURES:
        if fixture.emulator_only or fixture.name in HOST_ONLY:
            continue
        callable_capture = fixture.capture_with or fixture.capture_bytes
        if (
            fixture.setup
            or fixture.teardown
            or callable_capture
            or _changes_the_device(fixture.args)
        ):
            unmarked.append(fixture.name)
    assert not unmarked, f"these change the device but are not emulator_only: {unmarked}"


def test_the_host_only_exemptions_run_no_device_command():
    for fixture in rf.FIXTURES:
        if fixture.name in HOST_ONLY:
            assert not (fixture.args or fixture.setup or fixture.teardown), fixture.name


def test_the_word_rule_sees_into_quoted_inner_commands():
    """`run-as <pkg> sh -c 'mkdir ... && ln -s ...'` is one argv entry to adb."""
    inner = "run-as com.example.composefixture sh -c 'mkdir -p d && ln -s a b && ls -la'"
    assert _changes_the_device(["shell", inner])
    assert not _changes_the_device(["shell", "run-as com.example.composefixture ls -la"])
    assert not _changes_the_device(["shell", "wm", "size"])
    assert _changes_the_device(["shell", "wm", "size", "reset"])
    assert not _changes_the_device(["shell", "dumpsys", "input_method"])


def test_am_kill_changes_the_device():
    """`am kill` removes a process; a recorder that sends it is emulator-only."""
    kill = ["shell", "am", "kill", "com.example.composefixture"]
    assert _changes_the_device(kill)
    assert not _changes_the_device(["shell", "pidof", "com.example.composefixture"])
    sent_by = [fixture for fixture in rf.FIXTURES if fixture.args == kill]
    assert sent_by and all(fixture.emulator_only for fixture in sent_by)


# --- a recorder that reboots its target reboots a listed emulator's transport ------

REBOOTING = [
    ("adb_devices_offline", rf._offline_window),
    ("adb_shell_lost_mid_command", rf._lost_mid_command),
]


def _host(monkeypatch, listing: str | list[str], *, running: bool = True) -> list[list[str]]:
    """adb as a rebooting recorder meets it: ``listing`` for `devices -l` (a list: the next
    one each time, the last kept), every other call kept and refused, and a shell that is
    started, never reaches a device, and is still running unless ``running`` is false."""
    calls: list[list[str]] = []
    listings = [listing] if isinstance(listing, str) else list(listing)

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[1:] == ["devices", "-l"]:
            text = listings.pop(0) if len(listings) > 1 else listings[0]
            return subprocess.CompletedProcess(cmd, 0, text, "")
        raise _AdbReachedError(cmd)

    def fake_popen(cmd, **_kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(
            poll=lambda: None if running else 255,
            kill=lambda: None,
            wait=lambda **_k: 255,
            returncode=255,
        )

    monkeypatch.setattr(rf.subprocess, "run", fake_run)
    monkeypatch.setattr(rf.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rf.time, "sleep", lambda _seconds: None)
    return calls


@pytest.mark.parametrize(("name", "capture"), REBOOTING, ids=[n for n, _ in REBOOTING])
def test_a_usb_device_listed_as_an_emulator_is_not_rebooted(monkeypatch, tmp_path, name, capture):
    """The serial guard reads the name alone: a USB row named `emulator-5560` is no
    emulator, and nothing past the listing is sent to it."""
    header, phone, *_rest = [
        line
        for line in RecordedFixtures(RECORDED_ROOT / "emulator-api35").lines(
            "adb_devices_handset_first"
        )
        if line.strip()
    ]
    assert "usb:" in phone
    renamed = phone.replace(phone.split()[0], "emulator-5560", 1)
    calls = _host(monkeypatch, f"{header}\n{renamed}\n\n")

    with pytest.raises(rf.CaptureError):
        capture(tmp_path, "emulator-5560", {})

    assert calls and all(call[1:] == ["devices", "-l"] for call in calls), calls


def test_a_recorder_that_waits_before_its_reboot_reboots_by_the_transport(monkeypatch, tmp_path):
    """adb_shell_lost_mid_command reboots 4 s after it looked: by the transport it was
    listed on, not its serial, so another emulator that takes the serial meanwhile is not
    the one rebooted. adb_devices_offline reboots right after its check, by serial, as its
    manifest says."""
    capture = rf._lost_mid_command
    listing = RecordedFixtures(RECORDED_ROOT / "emulator-api35").text("adb_devices_single")
    found = re.search(r"^(\S+)\s+device .*\btransport_id:(\d+)", listing, re.M)
    assert found is not None
    serial, transport = found.groups()
    calls = _host(monkeypatch, listing)

    with pytest.raises(_AdbReachedError):
        capture(tmp_path, serial, {})

    reboots = [call for call in calls if "reboot" in call]
    assert reboots == [["adb", "-t", transport, "reboot"]], calls


def _single() -> tuple[str, str, str]:
    """The recorded one-emulator listing, its serial and its transport id."""
    listing = RecordedFixtures(RECORDED_ROOT / "emulator-api35").text("adb_devices_single")
    found = re.search(r"^(\S+)\s+device .*\btransport_id:(\d+)", listing, re.M)
    assert found is not None
    return listing, *found.groups()


def test_a_shell_that_ended_in_the_wait_is_no_reason_to_reboot(monkeypatch, tmp_path):
    """A shell that ended before the reboot has lost its device already, or its adb server
    restarted, which numbers transports from 1 again: nothing is rebooted."""
    listing, serial, _transport = _single()
    calls = _host(monkeypatch, listing, running=False)

    with pytest.raises(rf.CaptureError, match="ended before the reboot"):
        rf._lost_mid_command(tmp_path, serial, {})

    sent = [call for call in calls if "reboot" in call or "wait-for-device" in call]
    assert sent == [], calls


def test_an_emulator_on_another_transport_after_the_wait_is_not_rebooted(monkeypatch, tmp_path):
    """After the wait the serial is on another transport and a USB device holds the one
    it was listed on, as a restarted adb server can leave them: nothing is rebooted."""
    listing, serial, transport = _single()
    header, phone, *_rest = [
        line
        for line in RecordedFixtures(RECORDED_ROOT / "emulator-api35").lines(
            "adb_devices_handset_first"
        )
        if line.strip()
    ]
    (row,) = [line for line in listing.splitlines() if line.startswith(f"{serial} ")]
    phone = re.sub(r"transport_id:\d+", f"transport_id:{transport}", phone)
    moved = re.sub(r"transport_id:\d+", f"transport_id:{int(transport) + 1}", row)
    calls = _host(monkeypatch, [listing, f"{header}\n{phone}\n{moved}\n\n"])

    with pytest.raises(rf.CaptureError, match="no longer listed on transport"):
        rf._lost_mid_command(tmp_path, serial, {})

    sent = [call for call in calls if "reboot" in call or "wait-for-device" in call]
    assert sent == [], calls
