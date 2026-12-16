"""Unit tests for app_launcher restart + intent-extra (``--args``) deltas.

These exercise pure arg->command mapping by mocking the ``subprocess.run``
that ``common.adb_exec`` calls, so no device or emulator is required. Every adb
call now goes through ``adb_exec.run_adb`` -- which is where the time bound and
the typed, remedy-naming errors live -- so the fakes below stand in for adb
itself rather than for a per-module ``subprocess``.
"""

from __future__ import annotations

import json as json_lib
import subprocess
import sys

import app_launcher
import pytest
from app_launcher import AppLauncher, parse_extras

from common import cli


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _am_start_ok(recorded) -> str:
    """The recorded stdout of a successful `am start -W`.

    A launch is confirmed by `Status: ok` in this report and by nothing else,
    so the fake adb has to produce the report. It used to produce an empty
    string and the launch was called a success -- which is the same "absence of
    a problem is a result" shape the whole increment is about, sitting in the
    test that was supposed to prove the opposite.
    """
    return recorded.text("am_start_wait_settings")


def _launch_aware(recorded, other: str = ""):
    """A fake `subprocess.run` that answers `am start` with the recorded report."""

    def fake_run(cmd, **kwargs):
        return _ok(_am_start_ok(recorded) if "start" in cmd else other)

    return fake_run


def _noop_sleep(_seconds: float) -> None:
    """No-op replacement for time.sleep so restart tests don't actually wait."""


SCAFFOLD = "com.example.composefixture"


# --- parse_extras (pure) ---------------------------------------------------


def test_parse_extras_none_returns_empty():
    assert parse_extras(None) == {}


def test_parse_extras_multiple_pairs():
    assert parse_extras(["mode=test", "env=ci"]) == {"mode": "test", "env": "ci"}


def test_parse_extras_value_with_equals_preserved():
    assert parse_extras(["url=http://x?a=b"]) == {"url": "http://x?a=b"}


def test_parse_extras_empty_value_allowed():
    assert parse_extras(["flag="]) == {"flag": ""}


@pytest.mark.parametrize("bad", ["noequals", "=value"])
def test_parse_extras_rejects_malformed(bad):
    with pytest.raises(ValueError):
        parse_extras([bad])


# --- launch with extras maps to --es KEY VALUE -----------------------------


def test_launch_appends_es_extras(monkeypatch, recorded):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _ok(_am_start_ok(recorded))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    launcher = AppLauncher(serial="emulator-5554")
    success, _message, _report = launcher.launch(
        "com.example.app", activity=".MainActivity", extras={"mode": "test", "env": "ci"}
    )

    assert success is True
    cmd = captured["cmd"]
    assert cmd[:3] == ["adb", "-s", "emulator-5554"]
    assert "am" in cmd and "start" in cmd
    assert "-n" in cmd and "com.example.app/.MainActivity" in cmd
    # Each extra rendered as the contiguous triple "--es KEY VALUE".
    i = cmd.index("--es")
    assert cmd[i : i + 3] == ["--es", "mode", "test"]
    j = cmd.index("--es", i + 3)
    assert cmd[j : j + 3] == ["--es", "env", "ci"]


def test_launch_without_extras_has_no_es(monkeypatch, recorded):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _ok(_am_start_ok(recorded))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    launcher = AppLauncher(serial="emulator-5554")
    launcher.launch("com.example.app", activity=".MainActivity")

    assert "--es" not in captured["cmd"]


# --- restart = terminate then launch with a sleep between ------------------


def test_restart_terminates_then_launches_with_delay(monkeypatch, recorded):
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        # force-stop is the terminate path; am start is the launch path.
        if "force-stop" in cmd:
            calls.append("terminate")
        elif "start" in cmd:
            calls.append("launch")
            return _ok(_am_start_ok(recorded))
        return _ok()

    sleeps: list[float] = []
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher.time, "sleep", sleeps.append)

    launcher = AppLauncher(serial="emulator-5554")
    success, message = launcher.restart(
        "com.example.app", activity=".MainActivity", extras={"mode": "test"}
    )

    assert success is True
    assert message == "Restarted: com.example.app"
    # Terminate must happen before launch, with exactly one sleep between.
    assert calls == ["terminate", "launch"]
    assert sleeps == [app_launcher.RELAUNCH_DELAY_SECONDS]


def test_restart_forwards_extras_to_launch(monkeypatch, recorded):
    launch_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if "start" in cmd:
            launch_cmds.append(cmd)
            return _ok(_am_start_ok(recorded))
        return _ok()

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher.time, "sleep", _noop_sleep)

    launcher = AppLauncher(serial="emulator-5554")
    launcher.restart("com.example.app", activity=".MainActivity", extras={"k": "v"})

    assert len(launch_cmds) == 1
    cmd = launch_cmds[0]
    i = cmd.index("--es")
    assert cmd[i : i + 3] == ["--es", "k", "v"]


def test_restart_aborts_when_terminate_fails(monkeypatch):
    started = {"launch": False}

    def fake_run(cmd, **kwargs):
        if "force-stop" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        if "start" in cmd:
            started["launch"] = True
        return _ok()

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher.time, "sleep", _noop_sleep)

    launcher = AppLauncher(serial="emulator-5554")
    success, message = launcher.restart("com.example.app")

    assert success is False
    assert "boom" in message
    assert started["launch"] is False


# --- bounding: no adb call may go out unbounded ----------------------------


def test_every_lifecycle_call_is_bounded(monkeypatch, recorded):
    """An unbounded adb call wedges the connection for whatever runs next."""
    seen: list[dict] = []
    installed = recorded.text("adb_install_replace")

    def fake_run(cmd, **kwargs):
        seen.append(kwargs)
        return _ok(installed)

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    launcher = AppLauncher(serial="emulator-5554")
    launcher.launch("com.example.app", activity=".MainActivity")
    launcher.terminate("com.example.app")
    launcher.install("/tmp/app.apk")
    launcher.uninstall("com.example.app")
    launcher.open_url("myapp://main")

    assert len(seen) == 5
    assert all(kwargs.get("timeout") for kwargs in seen), "an adb call went out unbounded"


def test_install_gets_its_own_budget_rather_than_the_default(monkeypatch, recorded):
    """Streaming and verifying an APK routinely outlasts the 30s default."""
    seen: list[dict] = []
    installed = recorded.text("adb_install_replace")

    def fake_run(cmd, **kwargs):
        seen.append(kwargs)
        return _ok(installed)

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    AppLauncher(serial="emulator-5554").install("/tmp/app.apk")

    assert seen[0]["timeout"] == app_launcher.INSTALL_TIMEOUT_SECONDS
    assert app_launcher.INSTALL_TIMEOUT_SECONDS > app_launcher.adb_exec.DEFAULT_TIMEOUT


# --- launcher activity resolution ------------------------------------------


def test_launcher_activity_asks_the_package_manager_not_pm_dump(monkeypatch, recorded):
    captured: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        captured.append(cmd)
        return _ok(recorded.text("resolve_activity_launcher_scaffold"))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    activity = AppLauncher(serial="emulator-5554")._get_launcher_activity(SCAFFOLD)

    assert activity == f"{SCAFFOLD}/.DefaultActivity"
    cmd = captured[0]
    assert "resolve-activity" in cmd and "--brief" in cmd
    assert "android.intent.category.LAUNCHER" in cmd
    assert "dump" not in cmd, "reverted to grepping `pm dump`"


def test_launcher_lookup_does_not_take_another_package_s_activity(monkeypatch, recorded):
    monkeypatch.setattr(
        app_launcher.adb_exec.subprocess,
        "run",
        lambda cmd, **kwargs: _ok(recorded.text("resolve_activity_launcher_scaffold")),
    )

    assert AppLauncher(serial="emulator-5554")._get_launcher_activity("com.example.app") is None


def test_launch_takes_a_whole_component_and_starts_the_class_resolved(monkeypatch, recorded):
    """`--launch <package>/<class>`, the emulator lane's form: resolved, then started."""
    answers = iter([recorded.text("resolve_activity_component_full_class"), _am_start_ok(recorded)])
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _ok(next(answers))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message, _report = AppLauncher(serial="emulator-5554").launch(
        f"{SCAFFOLD}/{SCAFFOLD}.DefaultActivity"
    )

    assert success is True, message
    assert calls[1][calls[1].index("-n") + 1] == f"{SCAFFOLD}/.DefaultActivity"


def test_launch_of_a_missing_class_says_so_before_starting_anything(monkeypatch, recorded):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _ok(recorded.text("resolve_activity_component_missing"))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message, _report = AppLauncher(serial="emulator-5554").launch(
        f"{SCAFFOLD}/.NoSuchActivity"
    )

    assert success is False and "Could not find" in message
    assert len(calls) == 1 and "am" not in calls[0]


# --- install: the recorded shape, both streams kept -------------------------


def _install_answer(recorded, name: str):
    entry = next(e for e in recorded.manifest["fixtures"] if e["name"] == name)
    stderr = recorded.text(f"{name}_stderr") if entry["stderr_bytes"] else ""
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, entry["exit_status"], recorded.text(name), stderr)

    return fake_run, calls


def test_install_reads_the_recorded_success(monkeypatch, recorded):
    fake_run, calls = _install_answer(recorded, "adb_install_replace")
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message = AppLauncher(serial="emulator-5554").install("app-debug.apk")

    assert (success, message) == (True, "Installed: app-debug.apk")
    assert calls == [["adb", "-s", "emulator-5554", "install", "-r", "app-debug.apk"]]


def test_a_refused_install_names_adb_s_own_reason(monkeypatch, recorded):
    fake_run, _calls = _install_answer(recorded, "adb_install_other_signer")
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    reason = [ln for ln in recorded.lines("adb_install_other_signer_stderr") if ln.strip()][-1]

    success, message = AppLauncher(serial="emulator-5554").install("app-debug-other-signer.apk")

    assert success is False
    assert message == f"Install failed: {reason.strip()}"


def _timing_out(cmd, **kwargs):
    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])


@pytest.mark.parametrize(
    ("call", "budget"),
    [
        (lambda launcher: launcher.install("app-debug.apk"), "300"),
        (lambda launcher: launcher.launch(SCAFFOLD, activity=".DefaultActivity"), "30"),
        (lambda launcher: launcher.launch(SCAFFOLD), "30"),
    ],
    ids=["install", "launch", "launcher-lookup"],
)
def test_a_call_that_timed_out_raises_the_timeout_for_main_to_report(monkeypatch, call, budget):
    """As before the move: a stalled package manager is not "no launcher" or "install failed"."""
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", _timing_out)

    with pytest.raises(app_launcher.adb_exec.AdbTimeoutError) as raised:
        call(AppLauncher(serial="emulator-5554"))
    assert f"did not finish within {budget}" in str(raised.value)


def test_a_launch_that_exits_nonzero_fails_whatever_its_report_says(monkeypatch, recorded):
    """Control: the recorded pinned launch with its exit status changed to 1 (not recorded)."""
    report = recorded.text("am_start_w_user_current")
    assert "Status: ok" in report
    monkeypatch.setattr(
        app_launcher.adb_exec.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, report, ""),
    )

    success, message, _report = AppLauncher(serial="emulator-5554").launch(
        SCAFFOLD, activity=".DefaultActivity"
    )

    assert success is False
    assert "exited 1" in message


def test_a_launch_says_android_accepted_it_not_that_it_was_displayed(monkeypatch, recorded):
    """`Status: ok` is Android accepting the launch: a crash on launch reports it too (A6)."""
    crashed = recorded.text("am_start_w_crash_on_launch")
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", lambda cmd, **kwargs: _ok(crashed))

    success, message, report = AppLauncher(serial="emulator-5554").launch(
        SCAFFOLD, activity=".CrashOnLaunchActivity"
    )

    assert success is True and report["status"] == "ok"
    assert "displayed" not in message
    assert "accepted" in message and "no TotalTime" in message


# --- device-level failures reach the CLI boundary, not the user's terminal --


def test_device_error_is_not_reported_as_a_failed_launch(monkeypatch):
    """ "more than one device" means the command never ran at all."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "adb: more than one device/emulator\n")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    with pytest.raises(app_launcher.adb_exec.MultipleDevicesError):
        AppLauncher().launch("com.example.app", activity=".MainActivity")


def test_unknown_serial_exits_3_with_an_actionable_message(monkeypatch, capsys, recorded_anywhere):
    """A wrong --serial must yield a remedy and exit 3 (device unavailable), never a
    traceback -- reported by common.cli, as for every script."""
    fixture = recorded_anywhere("adb_device_not_found")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", fixture)

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher, "resolve_device_identifier", lambda value: value)
    monkeypatch.setattr(
        sys,
        "argv",
        ["app_launcher.py", "--serial", "no-such-serial-xyz", "--terminate", "com.example.app"],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli.run(app_launcher.main)

    assert excinfo.value.code == 3
    captured = capsys.readouterr()
    assert captured.err.startswith("Error: ")
    assert "no-such-serial-xyz" in captured.err
    assert "adb devices" in captured.err, "the error does not say how to see what is attached"
    assert "Traceback" not in captured.err


def test_ambiguous_device_tells_the_agent_which_flag_to_pass(monkeypatch, capsys):
    """For an agent, stderr is the retry prompt: it must name --serial."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "adb: more than one device/emulator\n")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher, "resolve_device_identifier", lambda value: value)
    monkeypatch.setattr(sys, "argv", ["app_launcher.py", "--open-url", "myapp://main"])

    with pytest.raises(SystemExit) as excinfo:
        cli.run(app_launcher.main)

    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: "), err
    assert "--serial" in err


# --- C6: every mode reports a failure the same way -------------------------
#
# Six modes answered `{"success": false, "message": ...}` while --list and
# --state answered `{"error": ...}`. The runtime sweep cannot see the
# difference: it breaks adb at the device level, which main() maps before any
# of these branches decides anything. So the failed *command* is injected here.


ACTION_MODES = [
    ("launch", ["--launch", "com.example.app", "--activity", ".MainActivity"]),
    ("restart", ["--restart", "com.example.app", "--activity", ".MainActivity"]),
    ("terminate", ["--terminate", "com.example.app"]),
    ("install", ["--install", "/tmp/app.apk"]),
    ("uninstall", ["--uninstall", "com.example.app"]),
    ("open_url", ["--open-url", "myapp://main"]),
]


@pytest.mark.parametrize(("action", "argv"), ACTION_MODES, ids=[m[0] for m in ACTION_MODES])
@pytest.mark.parametrize("json_mode", [False, True])
def test_every_action_mode_reports_a_failed_command_the_same_way(
    monkeypatch, capsys, action, argv, json_mode
):
    """adb ran, the command failed: exit 1, and common.cli's refusal under --json.

    It was `{"error": ...}` alone -- no `success`, no remedy -- until N5's
    payload check.
    """

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(app_launcher.time, "sleep", _noop_sleep)

    code = _run_cli(monkeypatch, [*argv, *(["--json"] if json_mode else [])])
    captured = capsys.readouterr()

    assert code == 1, f"{action} reported success after the command failed"
    assert "Traceback" not in captured.err
    if json_mode:
        payload = json_lib.loads(captured.out)
        assert set(payload) == {"success", "error", "remedy"}, f"{action} answered {payload}"
        assert payload["success"] is False and payload["remedy"], payload
        assert payload["error"], "the error payload is empty"
    else:
        assert captured.out == "", f"{action} printed an answer on failure: {captured.out!r}"
        assert captured.err.startswith("Error: ")


@pytest.mark.parametrize(("action", "argv"), ACTION_MODES, ids=[m[0] for m in ACTION_MODES])
def test_the_success_shape_of_every_action_mode_is_unchanged(
    monkeypatch, capsys, recorded, action, argv
):
    """The negative control: the JSON a working run prints must not have moved."""
    monkeypatch.setattr(
        app_launcher.adb_exec.subprocess,
        "run",
        _launch_aware(recorded, other=recorded.text("adb_install_replace")),
    )
    monkeypatch.setattr(app_launcher.time, "sleep", _noop_sleep)

    code = _run_cli(monkeypatch, [*argv, "--json"])
    payload = json_lib.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["success"] is True
    assert payload["action"] == action
    assert payload["message"]


# --- E1: a launch is confirmed by the report, not by the absence of trouble --


def test_a_launch_is_confirmed_by_status_ok_and_reports_the_resolved_activity(
    monkeypatch, recorded
):
    """The success capture, and the alias trap it carries.

    `am start -W -n com.android.settings/.Settings` answers
    `Activity: com.android.settings/.homepage.SettingsHomepageActivity` -- the
    alias resolves, so the component that comes up is NOT the string that was
    asked for. A launcher that confirmed the launch by comparing those two
    would call every alias a failure; the confirmation is `Status: ok`, and the
    resolved component is information to hand on.
    """
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", _launch_aware(recorded))

    success, message, report = AppLauncher(serial="emulator-5554").launch(
        "com.android.settings", activity=".Settings"
    )

    assert success is True, message
    assert report["status"] == "ok"
    assert report["activity"] == "com.android.settings/.homepage.SettingsHomepageActivity"
    assert report["activity"] in message, "the resolved activity is not reported"
    assert "575" in message, f"the launch time is not reported: {message}"


def test_a_launch_that_did_not_start_is_a_failure_naming_the_remedy(monkeypatch, recorded):
    """The failure capture: exit 1, everything on stdout, and NO `Status:` line.

    This is why "no Status line" cannot mean success. The whole diagnostic --
    `Error type 3`, `Error: Activity class {...} does not exist.` -- is on
    stdout, with stderr empty (stderr_bytes: 0 in the manifest), so a launcher
    reading stderr for the reason finds nothing and one waiting for a non-`ok`
    status finds nothing either.
    """
    failure = recorded.text("am_start_wait_missing")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=failure, stderr="")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message, _report = AppLauncher(serial="emulator-5554").launch(
        "com.android.settings", activity=".NoSuchActivity"
    )

    assert success is False
    assert "does not exist" in message, message
    assert "resolve-activity" in message, f"the failure names no remedy: {message}"


def test_a_report_with_no_status_line_is_not_a_launch(monkeypatch, recorded):
    """The same rule where adb itself exits 0: the report decides, not the status code.

    Derived from the recorded failure by dropping the exit status to 0, which is
    the one thing about it that cannot be recorded on demand -- some devices
    answer a bad component with `Error:` and exit 0. Every byte of the output is
    the device's.
    """

    def fake_run(cmd, **kwargs):
        return _ok(recorded.text("am_start_wait_missing"))

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message, _report = AppLauncher(serial="emulator-5554").launch(
        "com.android.settings", activity=".NoSuchActivity"
    )

    assert success is False, "a launch with no `Status: ok` was reported as one"
    assert "does not exist" in message, message


def test_parse_am_start_reads_the_recorded_report(recorded):
    """The parser against both captures, as they were written to stdout."""
    ok = app_launcher.parse_am_start(recorded.text("am_start_wait_settings"))
    assert ok["status"] == "ok"
    assert ok["launchstate"] == "COLD"
    assert ok["totaltime"] == "575"
    assert app_launcher.am_start_error(recorded.text("am_start_wait_settings")) is None

    failed = app_launcher.parse_am_start(recorded.text("am_start_wait_missing"))
    assert "status" not in failed, "the failure capture has no Status line to read"
    assert app_launcher.am_start_error(recorded.text("am_start_wait_missing")) == (
        "Activity class {com.android.settings/com.android.settings.NoSuchActivity} "
        "does not exist."
    )


def _view_unresolved(recorded) -> tuple[str, int]:
    """The recorded `am start -W -a VIEW -d <url>` that nothing handles, and its exit."""
    for entry in recorded.manifest["fixtures"]:
        if entry["name"] == "am_start_wait_view_unresolved":
            return recorded.text("am_start_wait_view_unresolved"), entry["exit_status"]
    pytest.fail("am_start_wait_view_unresolved has no manifest entry")


def test_a_deep_link_that_resolves_to_nothing_is_not_reported_as_opened(monkeypatch, recorded):
    """`--open-url` was the last place inferring success from a missing error.

    It ran a bare `am start` and answered "Opened URL" unless the word "Error"
    appeared, so an intent that resolved to nothing -- a typo in the scheme, an
    app that does not declare the filter -- was reported as a link the agent had
    followed. It now waits (`-W`) and reads `Status: ok` like every other launch.

    The stdout is the recording of the command `open_url` itself runs,
    `am start -W -a android.intent.action.VIEW -d <url>`, for a scheme nothing
    handles. It used to borrow `am_start_wait_missing` -- a `-n <component>`
    failure -- because no deep-link failure was recorded, and the two are not
    the same shape: this one has no `Error type` line, and its error is
    "unable to resolve Intent", not "does not exist".

    This half feeds it at exit 0, the path where the report rather than the
    status code has to decide (the test below uses the recorded exit 1).
    """
    failure, _exit = _view_unresolved(recorded)

    def fake_run(cmd, **kwargs):
        return _ok(failure)

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message = AppLauncher(serial="emulator-5554").open_url("aes-nothing-handles://x")

    assert success is False, "a link that opened nothing was reported as opened"
    assert "unable to resolve Intent" in message, message
    assert "aes-nothing-handles://x" in message
    assert "intent filters" in message, f"the failure names no remedy: {message}"


def test_a_deep_link_nothing_handles_fails_at_its_recorded_exit_status(monkeypatch, recorded):
    """The same recording at the exit status the device really returned: 1.

    With `check=True` that arrives as an `AdbCommandError`, a different branch
    of `open_url` from the one above; the error line has to be read out of the
    exception's stdout there, because stderr is empty (stderr_bytes: 0).
    """
    failure, exit_status = _view_unresolved(recorded)
    assert exit_status == 1, "the recording no longer exits 1; this test's premise moved"

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            args=cmd, returncode=exit_status, stdout=failure, stderr=""
        )

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    success, message = AppLauncher(serial="emulator-5554").open_url("aes-nothing-handles://x")

    assert success is False
    assert "unable to resolve Intent" in message, message
    assert "aes-nothing-handles://x" in message
    assert "intent filters" in message, f"the failure names no remedy: {message}"


def test_a_deep_link_that_opens_reports_where_it_landed(monkeypatch, recorded):
    """The control: `Status: ok` is what success means, and the report is passed on."""
    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", _launch_aware(recorded))

    success, message = AppLauncher(serial="emulator-5554").open_url("https://example.com/")

    assert success is True, message
    assert "https://example.com/" in message
    assert "com.android.settings/.homepage.SettingsHomepageActivity" in message


# --- C6: a failed lookup is not an empty answer ----------------------------
#
# `--list` used to catch every exception, answer `[]`, print
# "Installed packages (0):" and exit 0. "Nothing is installed" and "I could
# not look" are different answers and the agent has no second signal.


def _run_cli(monkeypatch, argv: list[str]):
    """Run main() with argv, returning the SystemExit code."""
    monkeypatch.setattr(app_launcher, "resolve_device_identifier", lambda value: value)
    monkeypatch.setattr(sys, "argv", ["app_launcher.py", *argv])
    with pytest.raises(SystemExit) as excinfo:
        cli.run(app_launcher.main)
    return excinfo.value.code


def test_list_packages_raises_rather_than_answering_with_an_empty_list(monkeypatch):
    """The method-level half of C6: the failure must reach the caller."""

    def boom(_serial):
        raise app_launcher.adb_exec.DeviceNotFoundError("adb: device 'x' not found")

    monkeypatch.setattr(app_launcher, "list_installed_packages", boom)

    with pytest.raises(app_launcher.adb_exec.DeviceNotFoundError):
        AppLauncher(serial="emulator-5554").list_packages()


@pytest.mark.parametrize("json_mode", [False, True])
def test_list_exits_non_zero_when_the_device_cannot_be_reached(monkeypatch, capsys, json_mode):
    """Both output modes, because C6 was one contract kept in neither."""

    def boom(_serial):
        raise app_launcher.adb_exec.DeviceNotFoundError(
            "device 'no-such-serial-xyz' not found; run `adb devices` to see what is attached"
        )

    monkeypatch.setattr(app_launcher, "list_installed_packages", boom)

    code = _run_cli(monkeypatch, ["--list", *(["--json"] if json_mode else [])])
    captured = capsys.readouterr()

    assert code == 3, "an unavailable device is exit 3 at the boundary"
    assert "Traceback" not in captured.err
    assert "Installed packages" not in captured.out, "a failed lookup printed an answer"
    if json_mode:
        payload = json_lib.loads(captured.out)
        assert set(payload) == {"success", "error", "remedy"}, payload
        assert "adb devices" in payload["error"], "the error does not name its remedy"
    else:
        assert "adb devices" in captured.err, "the error does not name its remedy"


def test_a_failed_pm_list_is_not_a_traceback(monkeypatch, capsys):
    """`list_installed_packages` re-raises a non-zero `pm list packages` as a
    plain RuntimeError, not an AdbError.

    Catching only ``adb_exec.AdbError`` at the CLI boundary was survivable
    while ``list_packages`` swallowed everything; the moment it stopped, this
    became the traceback path.
    """

    def boom(_serial):
        raise RuntimeError("Failed to list packages: pm exited 1; check the device is unlocked")

    monkeypatch.setattr(app_launcher, "list_installed_packages", boom)

    code = _run_cli(monkeypatch, ["--list"])
    captured = capsys.readouterr()

    assert code == 1
    assert "Traceback" not in captured.err
    assert captured.err.startswith("Error: ")
    assert "pm exited 1" in captured.err


def test_state_text_mode_does_not_index_an_error_dict(monkeypatch, capsys):
    """`--state` printed `state['package']` on whatever get_state returned.

    Reported as a failure, that dict has no ``package`` key, so the CLI died
    with a KeyError traceback. get_state now raises instead of returning one,
    and this pins the branch that keeps a future failure return off the
    indexing path.
    """
    monkeypatch.setattr(
        AppLauncher,
        "get_state",
        lambda self, package: (False, {"error": "could not read app state; run `adb devices`"}),
    )

    code = _run_cli(monkeypatch, ["--state", "com.example.app"])
    captured = capsys.readouterr()

    assert code == 1
    assert "Traceback" not in captured.err
    assert "adb devices" in captured.err


def test_state_json_mode_reports_the_error_and_exits_non_zero(monkeypatch, capsys):
    """The other half: `--state --json` printed the error dict and exited 0."""
    monkeypatch.setattr(
        AppLauncher,
        "get_state",
        lambda self, package: (False, {"error": "could not read app state; run `adb devices`"}),
    )

    code = _run_cli(monkeypatch, ["--state", "com.example.app", "--json"])
    payload = json_lib.loads(capsys.readouterr().out)

    assert code == 1
    assert set(payload) == {"success", "error", "remedy"}, payload
    assert payload["success"] is False, payload


@pytest.mark.parametrize("json_mode", [False, True])
def test_state_fails_when_only_the_activity_lookup_cannot_reach_the_device(
    monkeypatch, capsys, recorded_anywhere, json_mode
):
    """The staged failure: the package and PID probes answer, `dumpsys window` does not.

    `get_current_activity` maps an adb failure to None by default, so
    `foreground` came back None and `--state` reported success having never
    learned the answer. get_state now asks in strict mode, so the device error
    reaches the CLI boundary with its remedy.
    """
    not_found = recorded_anywhere("adb_shell_device_not_found")

    def fake_run(cmd, **kwargs):
        if "dumpsys" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", not_found)
        if "pidof" in cmd:
            return _ok("4242\n")
        return _ok("package:com.example.app\n")

    monkeypatch.setattr(app_launcher.adb_exec.subprocess, "run", fake_run)

    argv = ["--serial", "no-such-serial-xyz", "--state", "com.example.app"]
    code = _run_cli(monkeypatch, [*argv, *(["--json"] if json_mode else [])])
    captured = capsys.readouterr()

    assert code == 3, "an unavailable device is exit 3 at the boundary"
    assert "Traceback" not in captured.err
    if json_mode:
        payload = json_lib.loads(captured.out)
        assert set(payload) == {"success", "error", "remedy"}, payload
        assert "no-such-serial-xyz" in payload["error"]
    else:
        assert "Foreground" not in captured.out, "reported a foreground it never read"
        assert "no-such-serial-xyz" in captured.err


def test_the_default_activity_lookup_still_tolerates_a_failure(monkeypatch, recorded_anywhere):
    """The negative control, and the reason strict is a parameter.

    `test_recorder` labels a recording with whatever activity it can see and
    must not fail the recording over it. Changing the default would have
    changed that caller silently.
    """
    from common import device_utils

    monkeypatch.setattr(
        app_launcher.adb_exec.subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 1, "", recorded_anywhere("adb_shell_device_not_found")
        ),
    )

    assert device_utils.get_current_activity("no-such-serial-xyz") is None
    with pytest.raises(device_utils.AdbError):
        device_utils.get_current_activity("no-such-serial-xyz", strict=True)


def test_state_still_answers_for_an_uninstalled_package(monkeypatch, capsys):
    """The negative control: "not installed" is an answer, not a failure."""
    monkeypatch.setattr(app_launcher, "list_installed_packages", lambda _serial: ["com.other"])

    code = _run_cli(monkeypatch, ["--state", "com.example.app"])
    captured = capsys.readouterr()

    assert code == 0
    assert "Installed: No" in captured.out
