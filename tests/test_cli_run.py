"""``common.cli.run`` -- the one failure shape, exercised in-process.

Each test hands ``run`` a small ``main`` and reads what reached the process
boundary: the exit status, stdout and stderr. The errors that come from adb are
built the way adb_exec builds them -- from recorded adb stderr, or by running
``run_adb`` with no adb on PATH -- so the remedy is checked against the messages
the skill really produces, not against sentences written here.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import anr_watcher
import pytest
from conftest import RECORDED_ROOT, RecordedFixtures
from fake_toolchain import answering_the_api_level

from common import adb_exec, cli
from common.device_utils import resolve_device_identifier
from common.hierarchy import HierarchyError
from common.sdk_tools import missing_emulator_error

KEYS = {"success", "error", "remedy"}


def _raising(error: BaseException):
    def main(argv):
        raise error

    return main


def _run(main, argv, capsys) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exc:
        cli.run(main, argv)
    captured = capsys.readouterr()
    code = exc.value.code
    return (0 if code is None else code), captured.out, captured.err


# ---------------------------------------------------------------------------
# What main returns, and what it raises on purpose
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("returned", "status"), [(None, 0), (0, 0), (1, 1), (4, 4)])
def test_the_exit_status_is_what_main_returns(returned, status, capsys):
    code, out, err = _run(lambda argv: returned, [], capsys)
    assert code == status
    assert out == err == ""


def test_main_is_handed_the_argv(capsys):
    seen = []
    _run(lambda argv: seen.append(argv), ["--serial", "emulator-5554"], capsys)
    assert seen == [["--serial", "emulator-5554"]]


def test_argv_defaults_to_the_command_line(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr("sys.argv", ["prog.py", "--json", "--list"])
    with pytest.raises(SystemExit):
        cli.run(lambda argv: seen.append(argv))
    assert seen == [["--json", "--list"]]


@pytest.mark.parametrize("status", [0, 1, 2])
def test_system_exit_passes_through_untouched(status, capsys):
    """A script's own sys.exit -- success, its own failure, usage -- is not ours."""
    code, out, err = _run(_raising(SystemExit(status)), ["--json"], capsys)
    assert code == status
    assert out == err == "", "the boundary added output to an exit it does not own"


def test_an_argparse_usage_error_keeps_argparses_exit_2(capsys):
    def main(argv):
        parser = argparse.ArgumentParser(prog="script.py")
        parser.add_argument("--count", type=int)
        parser.parse_args(argv)

    code, out, err = _run(main, ["--count", "many"], capsys)
    assert code == 2
    assert out == ""
    assert "invalid int value" in err


# ---------------------------------------------------------------------------
# cli.parser: a usage error in the same shape
# ---------------------------------------------------------------------------


def _parsing_main(build=None, **parser_kwargs):
    """A main whose whole job is to parse: ``--count`` is an int, ``files`` free."""

    def main(argv):
        parser = cli.parser(prog="script.py", **parser_kwargs)
        parser.add_argument("--count", type=int)
        parser.add_argument("--json", action="store_true")
        parser.add_argument("files", nargs="*")
        if build is not None:
            build(parser)
        parser.parse_args(argv)
        return 0

    return main


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--count", "many", "--json"], "argument --count: invalid int value: 'many'"),
        (["--json", "--bogus"], "unrecognized arguments: --bogus"),
    ],
)
def test_a_usage_error_under_json_is_one_object_at_exit_2(argv, message, capsys):
    code, out, err = _run(_parsing_main(), argv, capsys)
    assert code == 2
    assert err == ""
    assert out.count("\n") == 1, f"not one line: {out!r}"
    payload = json.loads(out)
    assert set(payload) == KEYS
    assert payload["success"] is False
    assert payload["error"] == message
    assert payload["remedy"].startswith("usage: script.py"), payload["remedy"]


def test_without_json_a_usage_error_is_argparses_prose(capsys):
    code, out, err = _run(_parsing_main(), ["--count", "many"], capsys)
    assert code == 2
    assert out == ""
    assert err.startswith("usage: script.py")
    assert "script.py: error: argument --count: invalid int value: 'many'" in err


@pytest.mark.parametrize("argv", [["--bogus", "--", "--json"], ["--count", "x", "--", "--json"]])
def test_json_after_the_end_of_options_does_not_ask_for_the_object(argv, capsys):
    """``--`` ends the options: ``--json`` after it is a file name, so the error is prose."""
    code, out, err = _run(_parsing_main(), argv, capsys)
    assert code == 2
    assert out == "", f"`-- --json` was taken for the flag: {out!r}"
    assert "script.py: error:" in err


def test_help_is_unchanged_by_json(capsys):
    code, out, err = _run(_parsing_main(), ["--json", "--help"], capsys)
    assert code == 0
    assert out.startswith("usage: script.py")
    assert err == ""


def test_the_parser_honours_an_alias_for_json(capsys):
    def _alias(parser):
        parser.add_argument("--details", dest="json", action="store_true")

    main = _parsing_main(build=_alias, json_flags=("--json", "--details"))
    code, out, _ = _run(main, ["--details", "-x"], capsys)
    assert code == 2
    assert json.loads(out)["error"] == "unrecognized arguments: -x"


def test_a_parser_handed_no_argv_reads_the_command_line(monkeypatch, capsys):
    """What a router does: it sets sys.argv and calls the delegate's main()."""
    monkeypatch.setattr(sys, "argv", ["avd.py list", "--bogus", "--json"])

    def main():
        parser = cli.parser(prog="avd.py list")
        parser.add_argument("--json", action="store_true")
        parser.parse_args()

    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert json.loads(capsys.readouterr().out)["error"] == "unrecognized arguments: --bogus"


def _with_a_subcommand(parser):
    sub = parser.add_subparsers(dest="verb")
    child = sub.add_parser("go")
    child.add_argument("--speed", type=int)


@pytest.mark.parametrize(
    "argv", [["go", "--speed", "fast", "--json"], ["--json", "go", "--speed", "fast"]]
)
def test_a_subparser_inherits_the_object(argv, capsys):
    """Wherever --json sits, an error in the subcommand is still the object."""
    code, out, err = _run(_parsing_main(build=_with_a_subcommand), argv, capsys)
    assert code == 2, err
    payload = json.loads(out)
    assert payload["error"] == "argument --speed: invalid int value: 'fast'"
    # The subcommand's own usage line, not the root's.
    assert payload["remedy"].endswith("go [-h] [--speed SPEED]"), payload["remedy"]


def test_a_subparser_class_that_is_not_the_factorys_is_refused():
    """A plain ArgumentParser child would answer its usage errors in prose under --json."""
    with pytest.raises(TypeError, match="parser_class"):
        cli.parser(prog="script.py").add_subparsers(parser_class=argparse.ArgumentParser)


def _intermixed_parser():
    parser = cli.parser(prog="script.py")
    parser.add_argument("--count", type=int)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("files", nargs="*")
    return parser


def _exit_of(call) -> int:
    with pytest.raises(SystemExit) as exc:
        call()
    return exc.value.code


def test_intermixed_parsing_reads_the_argv_it_was_handed(monkeypatch, capsys):
    """Not the ambient command line: an explicit ``--json`` there asks for the object."""
    monkeypatch.setattr(sys, "argv", ["pytest"])
    parser = _intermixed_parser()
    assert _exit_of(lambda: parser.parse_intermixed_args(["--json", "--bogus"])) == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["error"] == "unrecognized arguments: --bogus"


def test_each_parse_records_its_own_argv_so_nothing_is_stale(monkeypatch, capsys):
    """A second parse without --json answers in prose, whatever the first one asked."""
    monkeypatch.setattr(sys, "argv", ["pytest"])
    parser = _intermixed_parser()
    parser.parse_args(["--json"])
    capsys.readouterr()
    assert _exit_of(lambda: parser.parse_intermixed_args(["--bogus"])) == 2
    captured = capsys.readouterr()
    assert captured.out == "", f"the earlier parse's --json answered this one: {captured.out!r}"
    assert "script.py: error: unrecognized arguments: --bogus" in captured.err


@pytest.mark.parametrize(
    "parse",
    ["parse_args", "parse_known_args", "parse_intermixed_args", "parse_known_intermixed_args"],
)
def test_an_ambient_json_does_not_override_an_explicit_end_of_options(parse, monkeypatch, capsys):
    """``-- --json`` handed to the parser is a file name, even when sys.argv says --json."""
    monkeypatch.setattr(sys, "argv", ["script.py", "--json"])
    parser = _intermixed_parser()
    assert _exit_of(lambda: getattr(parser, parse)(["--count", "x", "--", "--json"])) == 2
    captured = capsys.readouterr()
    assert captured.out == "", f"{parse} took the ambient --json: {captured.out!r}"
    assert "invalid int value: 'x'" in captured.err


def test_a_scripts_own_parser_error_call_is_the_object_too(capsys):
    """``parser.error(...)`` after parsing -- a cross-flag check -- takes the same path."""

    def main(argv):
        parser = cli.parser(prog="script.py")
        parser.add_argument("--json", action="store_true")
        parser.parse_args(argv)
        parser.error("--abandon goes with --stop SESSION_ID")

    code, out, _ = _run(main, ["--json"], capsys)
    assert code == 2
    assert json.loads(out)["error"] == "--abandon goes with --stop SESSION_ID"


def test_keyboard_interrupt_exits_130_and_prints_nothing_on_stdout(capsys):
    code, out, err = _run(_raising(KeyboardInterrupt()), ["--json"], capsys)
    assert code == 130
    assert out == ""
    assert err.strip() == "Interrupted."


# ---------------------------------------------------------------------------
# The typed family: one shape, and the exit status that says which kind
# ---------------------------------------------------------------------------

TYPED = [
    HierarchyError("uiautomator could not get an idle state after 3 attempts."),
    RuntimeError("the session store is unreadable"),
    FileNotFoundError(2, "No such file or directory", "missing.png"),
    subprocess.TimeoutExpired(["adb", "shell", "true"], 30),
    adb_exec.AdbCommandError("`adb shell pm grant x y` exited 255: SecurityException"),
    missing_emulator_error(),
]


@pytest.mark.parametrize("error", TYPED, ids=lambda e: type(e).__name__)
def test_json_mode_puts_the_shape_and_nothing_else_on_stdout(error, capsys):
    code, out, err = _run(_raising(error), ["--list", "--json"], capsys)

    assert code == 1
    payload = json.loads(out)  # the whole of stdout parses: nothing before or after
    # One line, so a streaming mode's refusal is its last line and parses alone.
    assert out.count("\n") == 1 and out.endswith("\n")
    assert set(payload) == KEYS
    assert payload["success"] is False
    assert payload["error"]
    assert payload["remedy"]
    assert err == "", "a JSON caller's failure leaked onto stderr as well"
    assert "Traceback" not in out + err


@pytest.mark.parametrize("error", TYPED, ids=lambda e: type(e).__name__)
def test_text_mode_is_exactly_two_lines_on_stderr(error, capsys):
    code, out, err = _run(_raising(error), ["--list"], capsys)

    assert code == 1
    assert out == ""
    lines = err.splitlines()
    assert len(lines) == 2, f"expected Error/Remedy, got {lines}"
    assert lines[0].startswith("Error: ")
    assert lines[1].startswith("Remedy: ")


def test_a_multi_line_message_still_reports_two_lines(monkeypatch, capsys):
    """resolve_device_identifier lists the attached devices one per line."""
    monkeypatch.setattr(
        "common.device_utils.get_connected_devices",
        lambda: [{"serial": "emulator-5554", "state": "device", "type": "emulator"}],
    )

    def main(argv):
        resolve_device_identifier("no-such-serial")

    code, _, err = _run(main, [], capsys)
    assert code == 3
    assert len(err.splitlines()) == 2
    assert "no-such-serial" in err and "emulator-5554" in err


def test_device_resolution_kept_its_message_and_gained_a_type(monkeypatch):
    """str(error) is what every existing caller prints; only the class is new.

    The expected text is the message this function raised before the boundary
    existed, written out so a rewording fails here rather than in an agent's
    retry prompt.
    """
    monkeypatch.setattr("common.device_utils.get_connected_devices", lambda: [])

    with pytest.raises(adb_exec.DeviceNotFoundError) as raised:
        resolve_device_identifier("emulator-5556")

    assert str(raised.value) == (
        "Device 'emulator-5556' was requested, but no devices are connected. "
        "Start an emulator or connect a device:\n"
        "  emulator -avd <device-name>\n"
        "  adb devices"
    )
    assert raised.value.remedy and "adb devices" in raised.value.remedy


@pytest.mark.parametrize(
    "error",
    [
        adb_exec.DeviceNotFoundError("Device 'emulator-5556' is not attached."),
        adb_exec.DeviceOfflineError("Device emulator-5554 is attached but offline."),
        adb_exec.DeviceUnauthorizedError("Device emulator-5554 has not authorized this computer."),
    ],
    ids=lambda e: type(e).__name__,
)
@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_an_unavailable_device_exits_3(error, json_mode, capsys):
    """The agent's next move is a different device, not a different command."""
    code, out, _ = _run(_raising(error), ["--json"] if json_mode else [], capsys)
    assert code == 3
    if json_mode:
        assert json.loads(out)["success"] is False


def test_a_main_that_raises_device_not_found_exits_3(monkeypatch, capsys, recorded_anywhere):
    """The real message, from adb's real words: adb_exec classifies it, run maps it."""
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: [])
    error = adb_exec._classify(recorded_anywhere("adb_shell_device_not_found"), "emulator-5556")
    assert isinstance(error, adb_exec.DeviceNotFoundError)

    code, out, _ = _run(_raising(error), ["--json"], capsys)
    assert code == 3
    payload = json.loads(out)
    assert "emulator-5556" in payload["error"]
    assert "adb devices" in payload["remedy"]


def test_several_devices_is_a_failure_not_an_unavailable_device(
    monkeypatch, capsys, recorded_anywhere
):
    """Nothing was lost; the caller has to choose. Exit 1, and say which serials."""
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: ["emulator-5554", "emulator-5556"])
    error = adb_exec._classify(recorded_anywhere("adb_more_than_one_device"), None)
    assert isinstance(error, adb_exec.MultipleDevicesError)

    code, out, _ = _run(_raising(error), ["--json"], capsys)
    assert code == 1
    assert "emulator-5556" in json.loads(out)["remedy"]


# ---------------------------------------------------------------------------
# The remedy: the error's own when it has one
# ---------------------------------------------------------------------------


def test_a_missing_adb_is_reported_with_its_remedy_and_without_a_traceback(
    monkeypatch, tmp_path, capsys
):
    """The real path: run_adb with nothing on PATH, so no device can be reached."""
    monkeypatch.setenv("PATH", str(tmp_path))

    def main(argv):
        adb_exec.run_adb("devices")

    code, out, err = _run(main, ["--json"], capsys)
    assert code == 1
    payload = json.loads(out)
    assert payload["error"].startswith("adb could not be run")
    assert "platform-tools" in payload["remedy"]
    assert err == ""


def test_the_error_is_the_whole_message_and_the_remedy_is_the_errors_own(
    monkeypatch, recorded_anywhere
):
    """``error`` is what every other caller sees; ``remedy`` is the error's own.

    The remedy is usually the tail of the message too, and it is accepted that
    it appears in both: cutting it out of ``error`` could empty the field.
    """
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: ["emulator-5554"])
    errors = [
        adb_exec._classify(recorded_anywhere("adb_shell_device_not_found"), "emulator-5556"),
        adb_exec._classify(recorded_anywhere("adb_more_than_one_device"), None),
        missing_emulator_error(),
    ]
    for error in errors:
        what, remedy = cli.describe(error)
        assert error.remedy, f"{type(error).__name__} carries no remedy"
        assert what == " ".join(str(error).split())
        assert remedy.lower() == " ".join(error.remedy.split()).lower()


def test_the_serial_list_is_read_once_for_message_and_remedy(monkeypatch, recorded_anywhere):
    """Two reads of the inventory could disagree, and so would message and remedy."""
    inventories = iter([["emulator-5554"], ["emulator-5554", "emulator-5556"]])
    monkeypatch.setattr(adb_exec, "_attached_serials", lambda: next(inventories))
    error = adb_exec._classify(recorded_anywhere("adb_more_than_one_device"), None)
    assert error.remedy in str(error)


def test_an_error_without_a_remedy_gets_its_class_default():
    what, remedy = cli.describe(adb_exec.AdbCommandError("`adb shell x` exited 1: boom"))
    assert what == "`adb shell x` exited 1: boom"
    assert remedy == cli.DEFAULT_REMEDIES[adb_exec.AdbCommandError]


# ---------------------------------------------------------------------------
# cli.fail: a failure the script detected itself
# ---------------------------------------------------------------------------


def test_fail_is_reported_in_the_shape_with_its_remedy(capsys):
    def main(argv):
        cli.fail("pm list packages printed nothing", "Check the device is booted.")

    code, out, err = _run(main, ["--json"], capsys)
    assert code == 1
    assert json.loads(out) == {
        "success": False,
        "error": "pm list packages printed nothing",
        "remedy": "Check the device is booted.",
    }
    assert err == ""


def test_fail_neither_prints_nor_exits_on_its_own(capsys):
    with pytest.raises(cli.Failure) as raised:
        cli.fail("nothing listed", "look again")
    assert raised.value.remedy == "look again"
    assert capsys.readouterr() == ("", "")


def test_a_scripts_own_runtime_error_handler_does_not_swallow_fail(capsys):
    """Failure is not a RuntimeError, so `except RuntimeError` lets it through."""

    def main(argv):
        try:
            cli.fail("detected", "Look again.")
        except RuntimeError:
            return 0
        return 0

    code, _, err = _run(main, [], capsys)
    assert code == 1
    assert err.splitlines() == ["Error: detected", "Remedy: Look again."]


def test_details_ride_after_the_contract_keys_and_never_replace_them(capsys):
    """A refusal can carry what it found (a search's screens, a listing's
    entries); a detail named like a contract key is dropped, not obeyed."""

    def main(argv):
        cli.fail(
            "Not found: text='x'",
            "Map the screen first.",
            details={"search": {"scrolls": 2}, "success": True, "error": "", "remedy": ""},
        )

    code, out, err = _run(main, ["--json"], capsys)
    assert code == 1
    assert out.count("\n") == 1, "the refusal is one line, details and all"
    assert json.loads(out) == {
        "success": False,
        "error": "Not found: text='x'",
        "remedy": "Map the screen first.",
        "search": {"scrolls": 2},
    }
    assert err == ""


def test_details_are_not_printed_in_text_mode(capsys):
    def main(argv):
        cli.fail("detected", "Look again.", details={"search": {"scrolls": 2}})

    code, out, err = _run(main, [], capsys)
    assert code == 1
    assert out == ""
    assert err.splitlines() == ["Error: detected", "Remedy: Look again."]


def test_a_detail_that_is_not_json_still_leaves_one_object(capsys):
    """json.dumps would raise TypeError on a Path; the refusal must still parse."""

    def main(argv):
        cli.fail("detected", "Look again.", details={"where": os.path.curdir.encode()})

    code, out, _ = _run(main, ["--json"], capsys)
    assert code == 1
    assert json.loads(out)["where"] == str(os.path.curdir.encode())


# ---------------------------------------------------------------------------
# Which argv asks for JSON
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--json"], True),
        (["--list", "--json"], True),
        (["--", "--json"], False),  # after `--`, --json is a value (a file name)
        (["a.png", "--", "--json", "b.png"], False),
        (["--jsonx"], False),
        ([], False),
    ],
)
def test_json_is_detected_up_to_the_end_of_options(argv, expected):
    assert cli.wants_json(argv) is expected


def test_a_script_names_its_alias_for_json(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.run(
            _raising(RuntimeError("cannot read baseline.png")),
            ["--details"],
            json_flags=("--json", "--details"),
        )
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"] == "cannot read baseline.png"


def test_every_default_remedy_belongs_to_the_family():
    """A default for a class the boundary does not catch would never be used."""
    for cls in cli.DEFAULT_REMEDIES:
        assert issubclass(cls, cli.TYPED_FAMILY), cls


# ---------------------------------------------------------------------------
# Anything else is a defect: still the shape, and the traceback on stderr
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [KeyError("serial"), NotImplementedError("not yet"), AttributeError("no attribute x")],
    ids=lambda e: type(e).__name__,
)
def test_an_unexpected_exception_is_a_defect_in_the_same_shape(error, capsys):
    code, out, err = _run(_raising(error), ["--json"], capsys)

    assert code == 1
    payload = json.loads(out)  # still parseable: the traceback went elsewhere
    assert set(payload) == KEYS
    assert payload["error"].startswith(f"{type(error).__name__}: ")
    assert payload["remedy"] == cli.DEFECT_REMEDY
    assert "Traceback" in err, "the traceback is the only evidence of where the defect is"
    assert "Traceback" not in out


class _RemedyThatRaisesError(RuntimeError):
    """A typed error whose `remedy` getter is itself broken."""

    @property
    def remedy(self):
        raise ValueError("remedy lookup broke")


class _MessageThatRaisesError(RuntimeError):
    """A typed error whose message cannot be produced."""

    def __str__(self):
        raise ValueError("message formatting broke")


@pytest.mark.parametrize("error", [_RemedyThatRaisesError("x"), _MessageThatRaisesError("x")])
def test_an_error_that_breaks_while_being_described_is_reported_as_a_defect(error, capsys):
    """describe() reading str(error) or error.remedy must not let the failure
    escape without an object: the code review reproduced a ValueError from a
    remedy property doing exactly that."""
    code, out, err = _run(_raising(error), ["--json"], capsys)

    assert code == 1
    payload = json.loads(out)
    assert set(payload) == KEYS
    assert payload["remedy"] == cli.DEFECT_REMEDY
    assert payload["error"].startswith("ValueError: ")
    assert "Traceback" in err
    assert "Traceback" not in out


def test_a_defect_whose_message_cannot_be_read_still_gets_the_shape(capsys):
    class _UnprintableError(Exception):
        def __str__(self):
            raise ValueError("nope")

    code, out, _ = _run(_raising(_UnprintableError()), ["--json"], capsys)

    assert code == 1
    assert json.loads(out)["error"] == "_UnprintableError: <the message could not be read>"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize(
    "error",
    [KeyError("serial"), adb_exec.AdbError("device offline")],
    ids=["defect", "typed"],
)
@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_a_closed_stream_still_exits_with_the_status(stream, error, json_mode, monkeypatch):
    """A closed stdout raised ValueError out of _report_defect (the review
    reproduced it): the report could not be written, and the exit status went
    with it. Nobody is reading -- the status is the one thing left to say."""
    import io

    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, stream, closed)

    with pytest.raises(SystemExit) as exc:
        cli.run(_raising(error), ["--json"] if json_mode else [])

    assert exc.value.code == 1


def test_a_real_closed_stdout_pipe_keeps_the_device_exit_status():
    """Interpreter finalization must not replace exit 3 with its broken-pipe status 120."""
    scripts = Path(cli.__file__).resolve().parents[1]
    program = f"""
import sys
sys.path.insert(0, {str(scripts)!r})
from common import adb_exec, cli

def main(argv):
    raise adb_exec.DeviceOfflineError("device offline")

cli.run(main, ["--json"])
"""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", program],
            stdout=write_end,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
    finally:
        os.close(write_end)

    assert completed.returncode == 3, completed.stderr


def _buffered_env() -> dict[str, str]:
    """This process's environment without ``PYTHONUNBUFFERED``: a child that must hold its
    output in stdout's buffer has to be told nothing that turns the buffer off."""
    return {name: value for name, value in os.environ.items() if name != "PYTHONUNBUFFERED"}


@pytest.mark.parametrize(
    ("ending", "status"),
    [
        ("return 0", 120),
        ("raise KeyboardInterrupt()", 120),
        ('raise adb_exec.DeviceOfflineError("device offline")', 3),
    ],
    ids=["returned", "interrupted", "typed"],
)
def test_output_still_buffered_for_a_reader_that_went_is_the_known_gap(ending, status):
    """references/known-gaps.md: output still in stdout's buffer when the script ends, for a
    pipe whose reader has gone, fails the interpreter's own last flush and exits 120. A
    refusal is flushed as it is written, and keeps its status."""
    scripts = Path(cli.__file__).resolve().parents[1]
    program = f"""
import sys
sys.path.insert(0, {str(scripts)!r})
from common import adb_exec, cli

def main(argv):
    print("kept")
    {ending}

cli.run(main, [])
"""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", program],
            stdout=write_end,
            stderr=subprocess.PIPE,
            text=True,
            env=_buffered_env(),
            timeout=10,
            check=False,
        )
    finally:
        os.close(write_end)

    assert completed.returncode == status, completed.stderr


@pytest.mark.parametrize(
    ("raised", "argv", "status"),
    [
        ('adb_exec.DeviceOfflineError("device offline")', [], 3),
        ('KeyError("serial")', [], 1),
        ('KeyError("serial")', ["--json"], 1),
        ("KeyboardInterrupt()", [], 130),
    ],
    ids=["typed-text", "defect-text", "defect-json", "interrupt"],
)
def test_a_real_closed_stderr_pipe_keeps_the_exit_status(raised, argv, status):
    """The stream that broke is the one neutralised (final review, W4-D item 4).

    A text refusal goes to stderr, a defect's traceback does in either mode,
    and so does "Interrupted.". Written to a real stderr pipe nobody reads,
    each failed, the handler pointed STDOUT at the null device, and the
    interpreter's final flush of stderr's pending bytes failed again and
    exited 120 -- for the reviewer's case, a device-offline refusal that is 3.
    """
    scripts = Path(cli.__file__).resolve().parents[1]
    program = f"""
import sys
sys.path.insert(0, {str(scripts)!r})
from common import adb_exec, cli

def main(argv):
    raise {raised}

cli.run(main, {argv!r})
"""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", program],
            stdout=subprocess.PIPE,
            stderr=write_end,
            text=True,
            timeout=10,
            check=False,
        )
    finally:
        os.close(write_end)

    assert completed.returncode == status, completed.stdout
    if "--json" in argv:
        assert json.loads(completed.stdout)["success"] is False, completed.stdout


def test_an_interrupt_with_a_closed_stderr_still_exits_130(monkeypatch):
    import io

    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", closed)

    with pytest.raises(SystemExit) as exc:
        cli.run(_raising(KeyboardInterrupt()), [])

    assert exc.value.code == 130


def test_a_defect_in_text_mode_ends_with_the_two_lines(capsys):
    code, out, err = _run(_raising(KeyError("serial")), [], capsys)
    assert code == 1
    assert out == ""
    lines = err.splitlines()
    assert lines[0].startswith("Traceback")
    assert lines[-2] == "Error: KeyError: 'serial'"
    assert lines[-1] == f"Remedy: {cli.DEFECT_REMEDY}"


# ---------------------------------------------------------------------------
# A streaming mode: the refusal is the last line, and parses on its own
# ---------------------------------------------------------------------------


def test_a_streaming_failure_ends_stdout_with_the_refusal_on_its_own_line(
    monkeypatch, capsys, recorded
):
    """``anr_watcher --watch --json`` prints one JSON record per event as it goes.

    A failure after some have gone out cannot retract them, so the single-object
    promise does not apply to a streaming mode. What does: every line before the
    last is a record, and the last line is the refusal, parseable on its own --
    which is why cli.report writes it on one line.

    The stream is the recorded broadcast ANR as logd's records (`logcat -B`),
    one event. The failure is the pipe from adb breaking after them (EIO on
    read), the one mid-stream failure ``watch`` can meet that is not the
    stream simply ending. Before this change ``watch`` caught it, printed a
    sentence on stderr and returned False: exit 1, and no refusal on stdout at
    all.

    The pipe is a real one: since PR #26 ``watch`` reads the descriptor itself
    (``anr_watcher._FdRecords``, records since PR #34) rather than calling
    ``readline()`` on the file, so the break is injected where that reader
    reports the end of the stream.
    """
    name = "logcat_anr_broadcast_records"
    stream = recorded.data(f"{name}.bin")
    entry = next(e for e in recorded.manifest["fixtures"] if e["name"] == name)

    read_end, write_end = os.pipe()
    os.write(write_end, stream)
    os.close(write_end)
    pipe = os.fdopen(read_end, "rb", buffering=0)
    real_read = anr_watcher._FdRecords.read

    def read_until_the_pipe_breaks(self, timeout):
        records = real_read(self, timeout)
        if records is None:
            raise OSError(5, "Input/output error")
        return records

    monkeypatch.setattr(anr_watcher._FdRecords, "read", read_until_the_pipe_breaks)

    class _Logcat:
        def __init__(self, cmd, **kwargs):
            self.stdout = pipe

        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

    # The API level the watch asks first: the recorded API 35 emulator's, a
    # level that streams.
    level = RecordedFixtures(RECORDED_ROOT / "emulator-api35").text("getprop_sdk")
    monkeypatch.setattr(anr_watcher.subprocess, "Popen", answering_the_api_level(_Logcat, level))
    # --watch asks `adb get-state` before streaming (B4): the device is up. And
    # an ANR report counts only as system_server wrote it: its pid as `pidof`
    # answered in the recording's own run.
    monkeypatch.setattr(
        anr_watcher,
        "run_adb",
        lambda *_a, **_k: adb_exec.AdbResult(0, recorded.text("adb_get_state"), ""),
    )
    system_server = str(entry["system_server_pid"])
    monkeypatch.setattr(anr_watcher, "get_system_server_pid", lambda *_a, **_k: system_server)

    try:
        code, out, _ = _run(anr_watcher.main, ["--watch", "--json"], capsys)
    finally:
        pipe.close()

    assert code == 1
    lines = out.splitlines()
    records, refusal = lines[:-1], json.loads(lines[-1])
    assert len(records) == 1, "the event streamed before the failure is kept"
    assert all(json.loads(record)["kind"] for record in records)
    assert refusal["success"] is False
    assert set(refusal) == KEYS
    assert "Input/output error" in refusal["error"]


def _under_a_c_locale(program: str) -> subprocess.CompletedProcess:
    """``program`` in a Python whose locale is C, with UTF-8 mode and locale coercion off."""
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
    }
    return subprocess.run(
        [sys.executable, "-c", program], env=env, capture_output=True, timeout=60, check=False
    )


def _a_character_c_cannot_encode() -> str:
    """The first character past ASCII in the recorded Settings dump."""
    dump = RecordedFixtures(RECORDED_ROOT / "emulator-api35").data("uiautomator_settings_top.xml")
    return next(char for char in dump.decode("utf-8") if ord(char) > 0x7F)


def test_device_text_is_printed_as_utf8_under_a_c_locale_by_any_script():
    """Every script's main runs under cli.run: what it prints of the device's text, under a
    locale whose encoding cannot hold it, is written as UTF-8, as it was read."""
    char = _a_character_c_cannot_encode()
    program = (
        "from common import cli\n"
        f"def main(argv):\n    print('kept', chr({ord(char)}))\n    return 0\n"
        "cli.run(main, [])\n"
    )

    result = _under_a_c_locale(program)

    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout == f"kept {char}\n".encode()


def test_a_refusal_holding_device_text_is_written_as_utf8_under_a_c_locale():
    """A refusal is written to stderr by cli.report: in UTF-8 too, not as an escape."""
    char = _a_character_c_cannot_encode()
    program = (
        "from common import cli\n"
        f"def main(argv):\n    raise cli.Failure('no ' + chr({ord(char)}), 'try again')\n"
        "cli.run(main, [])\n"
    )

    result = _under_a_c_locale(program)

    assert result.returncode == 1, result.stderr.decode("utf-8", errors="replace")
    assert f"Error: no {char}\n".encode() in result.stderr, result.stderr


def _exits(main) -> int:
    with pytest.raises(SystemExit) as exited:
        cli.run(main, [])
    return exited.value.code


def test_a_stream_the_caller_installed_is_left_as_it_is(monkeypatch):
    """A stream installed in place of the interpreter's (a test's capture, in process) is
    the caller's: not switched while the run uses it, or after."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    seen = []

    def main(argv):
        seen.append((sys.stdout.encoding, sys.stdout.errors))
        print("kept")
        return 0

    assert _exits(main) == 0
    stream.flush()

    assert seen == [("ascii", "strict")]
    assert (stream.encoding, stream.errors) == ("ascii", "strict")
    assert raw.getvalue() == b"kept\n"


def test_the_interpreter_s_own_stream_writes_utf8_with_its_handler_for_good(monkeypatch):
    """The interpreter's stdout as the C locale opens it (ASCII, ``surrogateescape``) is
    switched to UTF-8 with its own handler -- an undecodable filename byte goes out as it
    came in -- and stays so, as Python's UTF-8 mode would have opened it."""
    char = _a_character_c_cannot_encode()
    name = b"\xff".decode("utf-8", "surrogateescape")
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", errors="surrogateescape")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "__stdout__", stream)

    def main(argv):
        print(char, name)
        return 0

    assert _exits(main) == 0
    stream.flush()

    assert raw.getvalue() == char.encode() + b" \xff\n"
    assert (stream.encoding, stream.errors) == ("utf-8", "surrogateescape")


def test_a_utf8_stream_is_left_as_it_is(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    char = _a_character_c_cannot_encode()

    def main(argv):
        print(char)
        return 0

    assert _exits(main) == 0
    stream.flush()

    assert raw.getvalue() == char.encode() + b"\n"
    assert (stream.encoding, stream.errors) == ("utf-8", "strict")


def test_overlapping_runs_on_the_interpreter_s_stream_both_write_utf8(monkeypatch):
    """Two runs in one process share the interpreter's ASCII stdout. The one still running
    when the other ends keeps writing UTF-8: switching is for good, so neither undoes it."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", errors="surrogateescape")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "__stdout__", stream)
    char = _a_character_c_cannot_encode()
    first_in, second_in, first_out = threading.Event(), threading.Event(), threading.Event()
    codes: dict[str, int] = {}

    def first(argv):
        first_in.set()
        assert second_in.wait(10)
        return 0

    def second(argv):
        second_in.set()
        assert first_out.wait(10)
        print(char)
        return 0

    def running(name, main):
        try:
            cli.run(main, [])
        except SystemExit as exited:
            codes[name] = exited.code
        finally:
            if name == "first":
                first_out.set()

    one = threading.Thread(target=running, args=("first", first))
    two = threading.Thread(target=running, args=("second", second))
    one.start()
    assert first_in.wait(10)
    two.start()
    one.join(20)
    two.join(20)
    stream.flush()

    assert codes == {"first": 0, "second": 0}
    assert raw.getvalue() == char.encode() + b"\n"
    assert (stream.encoding, stream.errors) == ("utf-8", "surrogateescape")


def _child(program: str) -> str:
    scripts = Path(cli.__file__).resolve().parents[1]
    return f"import sys\nsys.path.insert(0, {str(scripts)!r})\n" + program


_USAGE = (
    "p = cli.parser(prog='x')\n    p.add_argument('--n', type=int)\n"
    "    p.parse_args(argv)\n    return 0"
)


@pytest.mark.parametrize(
    ("ending", "argv", "status", "out"),
    [
        ('print("usage: kept")\n    return 0', [], 0, b"usage: kept\n"),
        ('raise adb_exec.DeviceOfflineError("device offline")', [], 3, b""),
        (_USAGE, ["--n", "q"], 2, b""),
        (_USAGE, [b"\xff".decode("utf-8", "surrogateescape")], 2, b""),
        ('raise KeyError("serial")', ["--json"], 1, None),
    ],
    ids=["returned", "typed", "usage-text", "usage-undecodable", "defect-json"],
)
def test_a_script_whose_stderr_was_closed_before_it_started_keeps_its_status(
    ending, argv, status, out
):
    """``2>&-``: Python starts with ``sys.stderr`` None, and what was meant for it -- a
    refusal, a usage line, a defect's traceback -- is not written to stdout instead. Under
    ``--json``, stdout is the one answer."""
    program = _child(
        "from common import adb_exec, cli\n"
        f"def main(argv):\n    {ending}\n"
        f"cli.run(main, {argv!r})\n"
    )

    completed = subprocess.run(
        ["/bin/sh", "-c", 'exec "$0" -c "$1" 2>&-', sys.executable, program],
        stdout=subprocess.PIPE,
        timeout=20,
        check=False,
    )

    assert completed.returncode == status, completed.stdout
    if out is None:
        assert json.loads(completed.stdout)["success"] is False, completed.stdout
    else:
        assert completed.stdout == out


def test_an_import_time_warning_with_stderr_closed_is_not_written_to_stdout():
    """A bad ``ANDROID_EMU_`` value is warned of while the script is imported, before
    cli.run. With ``2>&-`` that warning went to stdout, ahead of the ``--json`` answer."""
    script = Path(cli.__file__).resolve().parents[1] / "build_and_test.py"
    env = {**_buffered_env(), "ANDROID_EMU_RUN_LAUNCH_TIMEOUT": "bad"}

    completed = subprocess.run(
        [
            "/bin/sh",
            "-c",
            'exec "$0" "$1" --run --json --observe 1 2>&-',
            sys.executable,
            str(script),
        ],
        stdout=subprocess.PIPE,
        env=env,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 2, completed.stdout
    assert json.loads(completed.stdout)["success"] is False, completed.stdout


def test_a_write_that_failed_with_its_reader_still_there_is_not_a_success():
    """A full non-blocking pipe whose reader is still open: the output cannot be written,
    and that is not a reader that went. The run may not end 0 with the output dropped."""
    program = _child(
        "from common import cli\n"
        "def main(argv):\n    print('kept')\n    return 0\n"
        "cli.run(main, [])\n"
    )
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(write_end, b"x" * 65536)
        completed = subprocess.run(
            [sys.executable, "-c", program],
            stdout=write_end,
            stderr=subprocess.PIPE,
            env=_buffered_env(),
            timeout=20,
            check=False,
        )
    finally:
        os.close(write_end)
        os.close(read_end)

    assert completed.returncode != 0, completed.stderr


def test_a_stream_a_caller_set_to_none_is_no_reason_to_lose_the_status(monkeypatch):
    """In process, a caller's ``sys.stderr = None`` is the caller's: the refusal has nowhere
    to go, and the run still exits with its status."""
    monkeypatch.setattr(sys, "stderr", None)

    def main(argv):
        raise adb_exec.DeviceOfflineError("device offline")

    assert _exits(main) == 3
