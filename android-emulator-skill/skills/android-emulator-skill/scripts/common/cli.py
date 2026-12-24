#!/usr/bin/env python3
"""The one place a script's failure becomes an exit status and a message.

Why this exists
---------------
Every script used to own its own error boundary, and 32 copies of one idea
drifted into four shapes: ``Error: ...`` on stderr with an empty stdout under
``--json``, ``{"error": ...}``, ``{"success": false, "message": ...}``, and a
bare traceback where nobody caught anything. "Fixed in one file, alive in
another" was the dominant defect class in two consecutive retrospectives, and
this was its generator. :mod:`common.adb_exec` made an unbounded adb call
impossible by giving every call one place to go; this does the same for a
failure. ``tests/test_cli_boundary.py`` holds every script to it.

The contract
------------
Every script ends ``if __name__ == "__main__": cli.run(main)``. :func:`run`
calls ``main(argv)`` and exits with what it returns. When ``main`` raises one of
the typed family -- the failures this skill expects, each with a message that
names what went wrong -- or calls :func:`fail`, it is reported in one shape:

- ``--json`` requested: one line on stdout,
  ``{"success": false, "error": <str>, "remedy": <str>}``.
- otherwise, two lines on stderr: ``Error: <str>`` then ``Remedy: <str>``.

``error`` is the whole message, as every other caller sees it; ``remedy`` is
what to do. Many messages already end in their remedy, so the remedy can appear
in both -- accepted, because cutting it out of ``error`` is presentation logic
that can empty the field or disagree with the message.

A refusal that found something on the way -- the screens a search covered, the
entries a listing could read -- may carry it: ``fail(error, remedy,
details={...})`` adds those keys to the JSON object after the three above,
which they can never replace. The text form stays two lines; what a detail
says that matters belongs in ``error`` as well.

**What stdout holds under --json.** For a non-streaming mode (almost all of
them) the refusal object is the whole of stdout; a question for the user, such
as ``emulator_delete``'s confirmation prompt, goes to stderr. A streaming mode --
``log_monitor --follow``, ``anr_watcher --watch`` -- may already have printed
records when the failure arrives, and nothing can retract them; there the
contract is that the refusal object is the *last line* of stdout and parses on
its own. That is why it is one line rather than indented.

Exit status
-----------
``1`` failure. ``2`` a usage error. ``3`` the device is unavailable: not
found, offline or unauthorized, whether device resolution noticed or adb did
mid-run. (Several devices and no ``--serial`` is ``1``: nothing is
unavailable, the caller has to choose.) ``130`` interrupted.

A usage error never reaches :func:`run` as an exception: argparse reports it
while parsing. So every script builds its parser with :func:`parser`, whose
error path is the same object under ``--json`` -- ``error`` is argparse's
message, ``remedy`` the usage line -- at exit 2, and argparse's own prose on
stderr otherwise. :func:`run` lets that ``SystemExit(2)`` through untouched.

Everything else a script exits with itself passes through untouched too,
including the statuses that mean a *finding*: ``crash_triage --fail-on-crash``
and ``localization_audit --strict`` exit ``2`` when they find something, and
``accessibility_audit`` exits ``1`` when a critical issue is present. So ``2``
is not always a usage error, and ``1`` is not always a failure.

Where a device error deliberately does NOT reach this boundary
----------------------------------------------------------------
A single-target operation lets ``adb_exec.DeviceError`` through; a batch
decides at the loop whether to go on, in :mod:`common.batch`: a one-device
batch stops there and is reported with its items (:class:`BatchFailure`, exit
3 for an unavailable device), a batch over several emulators records that
item's failure and goes on. Besides the batch runner, these six catch it on
purpose and are the only ones that may:

- ``emulator_boot.EmulatorBooter._is_boot_completed`` -- polls a booting
  emulator, for which "offline" and "not found yet" are the expected states.
- ``snapshot.SnapshotManager._await_listing`` -- the save/delete verify poll.
  An emulator busy writing or dropping a snapshot can drop off adb for a
  moment, so a device error means "ask again" until the deadline; still
  unavailable then, the last one is raised and this boundary says exit 3.
- ``common.device_utils.get_current_activity`` (unless ``strict=True``) -- an
  optional label; screen mapping and recording go on without it.
- ``common.emu_console.identify_emulator`` / ``survey_emulators`` /
  ``console_available`` -- survey predicates: an emulator that will not answer
  is a fact about the survey (an unknown probe, an unavailable listing), not a
  failure of it.
- ``test_recorder.TestRecorder._capture_screenshot`` / ``_capture_hierarchy``
  -- a step records what it could capture, and says what it could not.
- ``app_state_capture.AppStateCapture.capture`` -- X8's partial capture: what
  arrived before a component failed is kept and handed over.

Known limitation: ``--json`` is detected by scanning argv, not by parsing. It
has to be -- the failure may have happened *during* parsing, or before the
script got that far. The scan stops at ``--`` (after it, ``--json`` is a
positional value, e.g. a file name), and a script with an alias for ``--json``
names it (``cli.run(main, json_flags=("--json", "--details"))``, and the same
``json_flags=`` to :func:`parser`). An argparse abbreviation such as ``--js``
is not recognised and gets the text form.
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import functools
import io
import json
import os
import shlex
import subprocess
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from typing import NoReturn

from . import adb_exec
from .hierarchy import HierarchyError
from .sdk_tools import SdkToolError

EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_DEVICE_UNAVAILABLE = 3
EXIT_INTERRUPTED = 130

JSON_FLAGS: tuple[str, ...] = ("--json",)


class Failure(Exception):  # noqa: N818 -- reads as `cli.Failure` at the call site
    """A failure a script detected itself, raised by :func:`fail`.

    Deliberately not a ``RuntimeError``: a script's own ``except RuntimeError``
    around a library call must not swallow it on its way to :func:`run`.

    Attributes:
        remedy: What the caller should do about it.
        details: Extra keys for the ``--json`` object (see :func:`fail`).
        exit_status: The status this failure was raised with: 1 unless said.
            A script that has to add to another error's account -- "the tap
            was sent, and then the device went away" -- raises with that
            error's status (3) while saying the rest. It is the stored status,
            not always the one exited with: :func:`exit_code_for` exits 3 for
            a failure that is itself one of ``DEVICE_UNAVAILABLE``, whatever
            is stored here.
    """

    def __init__(
        self,
        error: str,
        remedy: str,
        details: Mapping[str, object] | None = None,
        *,
        exit_status: int = EXIT_FAILURE,
    ):
        super().__init__(error)
        self.remedy = remedy
        self.details = dict(details or {})
        self.exit_status = exit_status


class BatchFailure(Failure):
    """A batch in which an item failed: the refusal object, carrying every item.

    Raised by :meth:`common.batch.Batch.finish`, reported by :func:`run` like
    any :class:`Failure` -- ``success`` / ``error`` / ``remedy`` first, then the
    batch's own keys and ``items`` -- at :attr:`exit_status`.

    Attributes:
        exit_status: 1 when items failed and the batch ran to its end; the
            stopping device error's own status (3 for an unavailable device)
            when one ended it.
    """

    def __init__(
        self,
        error: str,
        remedy: str,
        details: Mapping[str, object] | None = None,
        *,
        exit_status: int = EXIT_FAILURE,
    ):
        super().__init__(error, remedy, details, exit_status=exit_status)


def invocation(script: str, *arguments: str) -> str:
    """One of this skill's scripts as a command line, written the way SKILL.md writes one.

    ``python3 "$SKILL_DIR/scripts/<script>" <arguments>`` (``bash`` for a shell
    script), each argument quoted for the shell. For a command a script
    PRINTS for the agent to run next -- a hint, a drill line, a routing
    table's example: a bare ``navigator.py --find-text ...`` is a
    file-not-found from a project directory, which is where an installed
    skill is used. A script's name inside a sentence of a remedy
    ("`keyboard.py --button back`") is a pointer, not a line to run, and is
    left as it is.
    """
    interpreter = "bash" if script.endswith(".sh") else "python3"
    words = "".join(f" {shlex.quote(argument)}" for argument in arguments)
    return f'{interpreter} "$SKILL_DIR/scripts/{script}"{words}'


def fail(
    error: str,
    remedy: str,
    *,
    details: Mapping[str, object] | None = None,
    exit_status: int = EXIT_FAILURE,
) -> NoReturn:
    """Raise a failure the script detected itself, for :func:`run` to report.

    Exit 1, unless ``exit_status`` says otherwise.

    For the shape this skill keeps finding: a script notices the lookup failed,
    prints an empty result, and exits 0. Raise instead, and :func:`run` reports
    it -- JSON on stdout under ``--json``, two lines on stderr otherwise. This
    function neither prints nor exits; it raises :class:`Failure`.

    Args:
        error: What went wrong, as a sentence.
        remedy: What the caller should do next.
        details: What the failed operation found before it failed, for a JSON
            caller: added to the refusal object after ``success`` / ``error`` /
            ``remedy``, none of which a detail can replace. Not printed in the
            text form, so nothing an agent needs may live only here.
        exit_status: The status to exit with, when it is not 1: for a failure
            that restates a typed error with more to say and must keep that
            error's status (:func:`exit_code_for` gives it).

    Example:
        >>> if not packages and result.returncode != 0:
        ...     cli.fail(
        ...         f"`pm list packages` exited {result.returncode}",
        ...         "Check the device is booted (`adb shell getprop sys.boot_completed`).",
        ...     )
    """
    raise Failure(error, remedy, details, exit_status=exit_status)


# What the skill expects to fail with. Everything raised under RuntimeError
# counts -- AdbError, HierarchyError, SdkToolError and the scripts' own errors all
# subclass it deliberately -- as does an OSError from a tool that will not run.
TYPED_FAMILY: tuple[type[BaseException], ...] = (
    Failure,
    RuntimeError,
    OSError,
    subprocess.TimeoutExpired,
)

# RuntimeErrors that are never an expected failure: something in the skill is
# wrong, and saying so -- with the traceback -- is the honest report.
_DEFECTS: tuple[type[BaseException], ...] = (NotImplementedError, RecursionError)
# Public for common.batch, whose per-item catch must let these through too.
DEFECTS = _DEFECTS

# The device the command needed is not available. A separate exit status
# because the agent's next move differs: boot, reconnect or re-select a device,
# rather than change the command.
DEVICE_UNAVAILABLE: tuple[type[BaseException], ...] = (
    adb_exec.DeviceNotFoundError,
    adb_exec.DeviceOfflineError,
    adb_exec.DeviceUnauthorizedError,
)

DEFECT_REMEDY = "this is a defect in the skill; report the command line"

# Used only when an error carries no ``remedy`` of its own, looked up along the
# error's MRO so the most specific entry wins.
DEFAULT_REMEDIES: dict[type[BaseException], str] = {
    adb_exec.DeviceError: (
        "Run `adb devices` to see what is attached, then pass --serial with a device "
        "in state `device`."
    ),
    adb_exec.AdbCommandError: (
        "adb reached the device and the command failed there; the error quotes the "
        "device's answer. Fix what it names and retry."
    ),
    adb_exec.AdbTimeoutError: (
        "Retry; if it repeats, reset the adb connection with "
        "`adb kill-server && adb start-server`."
    ),
    adb_exec.AdbError: "Check that `adb devices` lists the target in state `device`, then retry.",
    HierarchyError: "Retry once the screen has settled; check an app is in the foreground.",
    SdkToolError: "Check the Android SDK installation ($ANDROID_HOME) and retry.",
    subprocess.TimeoutExpired: (
        "The tool did not answer in time. Check the device responds (`adb devices`) and retry."
    ),
    OSError: "A file or tool the command needs could not be used; check the path in the error.",
    RuntimeError: "Fix the cause the error names, then re-run the same command.",
}


def _one_line(text: str) -> str:
    """Fold a message onto one line, so the text form really is two lines."""
    return " ".join(text.split())


def wants_json(argv: Sequence[str], flags: Sequence[str] = JSON_FLAGS) -> bool:
    """Whether argv asks for JSON, scanning only up to ``--``.

    Args:
        argv: The argument list, without the program name.
        flags: The spellings that mean "answer in JSON" for this script.
    """
    for arg in argv:
        if arg == "--":
            return False
        if arg in flags:
            return True
    return False


def describe(error: BaseException) -> tuple[str, str]:
    """What went wrong, and what to do about it.

    Args:
        error: The exception ``main`` raised.

    Returns:
        ``(error, remedy)``, both single-line. ``error`` is the whole message;
        ``remedy`` is the error's own when it carries one, else the default for
        the nearest class in its MRO.
    """
    message = _one_line(str(error)) or type(error).__name__
    remedy = getattr(error, "remedy", None)
    if isinstance(remedy, str) and remedy.strip():
        remedy = _one_line(remedy)
        # A remedy that is the tail of its sentence ("...wedged; try `adb
        # kill-server` and retry.") starts lower-case; as a field it starts one.
        return message, remedy[:1].upper() + remedy[1:]
    for cls in type(error).__mro__:
        if cls in DEFAULT_REMEDIES:
            return message, DEFAULT_REMEDIES[cls]
    return message, DEFAULT_REMEDIES[RuntimeError]


def report(
    error: str,
    remedy: str,
    *,
    json_mode: bool,
    details: Mapping[str, object] | None = None,
) -> None:
    """Emit the one failure shape.

    Args:
        error: What went wrong, one line.
        remedy: What to do about it, one line.
        json_mode: Write the JSON object to stdout instead of two lines to stderr.
        details: Extra keys for the JSON object; never one of the three above.
    """
    if json_mode:
        payload: dict[str, object] = {"success": False, "error": error, "remedy": remedy}
        for key, value in (details or {}).items():
            payload.setdefault(key, value)
        # default=str: a detail that is not JSON must not turn the refusal
        # into a TypeError traceback with nothing on stdout.
        try:
            document = json.dumps(payload, default=str)
        except ValueError:
            # A detail that contains itself: the three keys still go out.
            document = json.dumps({"success": False, "error": error, "remedy": remedy})
        _emit(sys.stdout, document)
    else:
        _emit(sys.stderr, f"Error: {error}", f"Remedy: {remedy}")
    # Whatever main printed before it failed may still be in stdout's buffer.
    _emit(sys.stdout)


def _emit(stream, *lines: str) -> None:
    """Write ``lines`` to ``stream`` and flush it; a reader that has gone is nobody to tell.

    Raising here would replace the exit status with a traceback, so a stream
    that cannot be written is given up: one already closed (ValueError, "I/O
    operation on closed file") as it is, one whose write failed -- a broken
    pipe -- pointed at the null device (:func:`_neutralize`). Each stream is
    written, and neutralised, on its own: the refusal goes to stderr in text
    mode, and neutralising stdout after stderr broke left stderr's unwritten
    bytes for the interpreter's last flush, which failed and exited 120
    (final review of v0.8.0: a text device-offline refusal, exit 3, did).
    """
    if stream is None:
        # A caller's None (the interpreter's own is the null device by now,
        # _standard_streams): print(file=None) would write to stdout instead,
        # and None.flush() raised.
        return
    try:
        for line in lines:
            print(line, file=stream)
        stream.flush()
    except ValueError:
        pass
    except OSError:
        _neutralize(stream)


def _neutralize(stream) -> None:
    """Point ``stream``'s file descriptor at the null device after a failed write.

    Catching ``BrokenPipeError`` is not enough: the buffered stream retries its
    failed flush during interpreter finalization and replaces the intended exit
    status with 120. Replacing the descriptor lets that final flush complete.
    """
    try:
        stream_fd = stream.fileno()
        null_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null_fd, stream_fd)
        finally:
            os.close(null_fd)
    except (AttributeError, OSError, ValueError):
        pass


def exit_code_for(error: BaseException) -> int:
    """The exit status for a typed failure: 3 when the device is unavailable, else 1.

    Asked in this order:

    - a :class:`BatchFailure` exits with its own ``exit_status`` (the stopping
      device error's, or 1);
    - anything that is one of ``DEVICE_UNAVAILABLE`` -- not found, offline,
      unauthorized -- exits 3. That includes a :class:`Failure` that is also
      one of them, whose stored ``exit_status`` (1) is overridden:
      ``dump_read`` and ``app_state_capture`` build such refusals so a device
      lost mid-read is exit 3 and still carries ``details``. A
      ``MultipleDevicesError`` is a device error and is not among them: 1;
    - any other :class:`Failure` exits with its own ``exit_status``;
    - everything else exits 1.
    """
    if isinstance(error, BatchFailure):
        return error.exit_status
    if isinstance(error, DEVICE_UNAVAILABLE):
        return EXIT_DEVICE_UNAVAILABLE
    if isinstance(error, Failure):
        return error.exit_status
    return EXIT_FAILURE


USAGE_HELP_REMEDY = "run with --help"


class _UsageParser(argparse.ArgumentParser):
    """An ``ArgumentParser`` whose usage error is the refusal object under ``--json``.

    Built by :func:`parser`; see there. ``--json`` is read from the argv this
    parser was handed (or ``sys.argv[1:]`` when it was handed none, as a router's
    delegate is), because the error happens *during* parsing, when there are no
    parsed arguments to ask. A subparser asks its root's argv, so ``--json``
    before the subcommand counts as well as after it.
    """

    def __init__(
        self,
        *args,
        json_flags: Sequence[str] = JSON_FLAGS,
        usage_root: _UsageParser | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.json_flags = tuple(json_flags)
        self._usage_root = usage_root
        self._argv: list[str] | None = None
        self._parsing = False

    # Every public entry point records the argv it was handed, because they do
    # not all route through one another: on 3.12.10 parse_intermixed_args never
    # reaches parse_known_args. The outermost call wins -- an entry point that
    # argparse calls from inside another (with the remaining args) is not a new
    # command line -- and each new call replaces the last, so nothing is stale.
    # Recording is all this does: one parser, one pass.

    @contextlib.contextmanager
    def _recording(self, args):
        if self._parsing:
            yield
            return
        self._argv = list(sys.argv[1:] if args is None else args)
        self._parsing = True
        try:
            yield
        finally:
            self._parsing = False

    def parse_args(self, args=None, namespace=None):
        with self._recording(args):
            return super().parse_args(args, namespace)

    def parse_known_args(self, args=None, namespace=None):
        with self._recording(args):
            return super().parse_known_args(args, namespace)

    def parse_intermixed_args(self, args=None, namespace=None):
        with self._recording(args):
            return super().parse_intermixed_args(args, namespace)

    def parse_known_intermixed_args(self, args=None, namespace=None):
        with self._recording(args):
            return super().parse_known_intermixed_args(args, namespace)

    def add_subparsers(self, **kwargs):
        # A child built from any other class would answer its usage errors in
        # prose under --json, so only this class (or a subclass) may build one.
        parser_class = kwargs.get("parser_class", _UsageParser)
        if not (isinstance(parser_class, type) and issubclass(parser_class, _UsageParser)):
            raise TypeError(
                f"parser_class={parser_class!r}: a cli.parser's subparsers must be built "
                "by cli's own parser class, or their usage errors bypass --json"
            )
        kwargs["parser_class"] = functools.partial(
            parser_class, json_flags=self.json_flags, usage_root=self._usage_root or self
        )
        return super().add_subparsers(**kwargs)

    def _command_line(self) -> list[str]:
        root = self._usage_root or self
        return sys.argv[1:] if root._argv is None else root._argv

    def error(self, message: str) -> NoReturn:
        if not wants_json(self._command_line(), self.json_flags):
            super().error(message)
        usage = _one_line(self.format_usage())
        report(_one_line(message), usage or USAGE_HELP_REMEDY, json_mode=True)
        self.exit(EXIT_USAGE)


def parser(*args, json_flags: Sequence[str] = JSON_FLAGS, **kwargs) -> argparse.ArgumentParser:
    """The ``argparse`` parser every script builds its command line with.

    It takes exactly ``argparse.ArgumentParser``'s arguments and behaves the
    same in every respect but one: a usage error -- an unknown flag, a bad value
    for a typed flag, a missing required argument, or the script's own
    ``parser.error(...)`` -- when ``--json`` was asked for prints ONE line on
    stdout, ``{"success": false, "error": <argparse's message>, "remedy": <the
    usage line>}``, and exits 2. Without ``--json`` it is argparse's prose on
    stderr at exit 2, as before; ``--help`` is unchanged. ``--json`` is found
    by :func:`wants_json` (it stops at ``--``), and a subparser inherits all
    of this. ``tests/test_cli_boundary.py`` holds every script to it.

    Args:
        *args: Passed to ``argparse.ArgumentParser``.
        json_flags: The spellings of "answer in JSON" for this script -- the
            same ``json_flags`` it hands :func:`run`.
        **kwargs: Passed to ``argparse.ArgumentParser``.
    """
    return _UsageParser(*args, json_flags=json_flags, **kwargs)


def run(
    main: Callable[[list[str] | None], int | None],
    argv: list[str] | None = None,
    *,
    json_flags: Sequence[str] = JSON_FLAGS,
) -> NoReturn:
    """Run a script's ``main`` and turn its outcome into the process exit.

    ``SystemExit`` is not caught: a usage error's exit 2 (already reported by
    the :func:`parser`) and every script's own
    ``sys.exit`` on its success and ordinary-failure paths pass straight through.

    An exception outside the typed family is a bug in the skill. It is still
    reported in the same shape -- an agent parsing stdout must not get a
    traceback where it expects JSON -- but the traceback is *also* written to
    stderr. It is kept rather than hidden because it is the only evidence of
    where the defect is: dropping it would turn a bug into an unexplained
    failure that nobody can fix, and stderr is the stream nothing parses.

    Args:
        main: The script's entry point. Takes the argument list (without the
            program name) and returns an exit status, or None for 0.
        argv: Arguments to hand to ``main``. Defaults to ``sys.argv[1:]``.
        json_flags: The spellings of "answer in JSON" for this script, when it
            has an alias for ``--json``.

    Raises:
        SystemExit: Always -- this function ends the process.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    json_mode = wants_json(args, json_flags)
    _standard_streams()
    try:
        sys.exit(main(args))
    except KeyboardInterrupt:
        _emit(sys.stderr, "Interrupted.")
        sys.exit(EXIT_INTERRUPTED)
    except _DEFECTS as error:
        _report_defect(error, json_mode=json_mode)
    except TYPED_FAMILY as error:
        try:
            what, remedy = describe(error)
        except Exception as broken:
            # str(error), or a `remedy` property, raised while being read. That
            # is a defect in the error class, and it must not escape as a bare
            # traceback with nothing on stdout: report it as one, keeping both
            # tracebacks (the original is this exception's __context__).
            _report_defect(broken, json_mode=json_mode)
        # Only a Failure carries details: another error's `details` attribute,
        # if it had one, would be its own business rather than this contract's.
        details = error.details if isinstance(error, Failure) else None
        report(what, remedy, json_mode=json_mode, details=details)
        sys.exit(exit_code_for(error))
    except Exception as error:
        _report_defect(error, json_mode=json_mode)


def _standard_streams() -> None:
    """Give the run a stdout and a stderr it can write to, in UTF-8.

    A stream closed before Python started (``2>&-``) is None, and writing to
    None is not writing nowhere: ``print(file=None)``, a traceback and
    argparse's usage line all fall back to stdout. With stderr closed, a
    refusal went to stdout and exited 1, a defect's traceback went to stdout
    ahead of its ``--json`` answer, and a usage error's usage line went to
    stdout. Such a stream is the null device for the run, which is what
    closing it asked for. Then :func:`_write_utf8`.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None and getattr(sys, f"__{name}__") is None:
            # An undecodable filename byte in an argument, said back in a usage
            # error, must not fail the write nobody will read (exit 1, not 2).
            null = io.TextIOWrapper(
                io.FileIO(os.devnull, "w"), encoding="utf-8", errors="backslashreplace"
            )
            setattr(sys, name, null)
    _write_utf8()


def _write_utf8() -> None:
    """Switch the interpreter's own stdout and stderr to UTF-8 where they are not, for good.

    Device text is decoded as UTF-8 whatever the host's locale (adb_exec).
    Under a locale whose encoding is not UTF-8 -- C with Python's UTF-8 mode
    and locale coercion off -- stdout raised on a screen's `猫` after every
    device action was done, and the run ended as a defect; escaping it instead
    broke ``container.py --get-cached``'s exact content. So the stream is
    switched to UTF-8, as Python's UTF-8 mode would have opened it (PEP 540),
    keeping its error handler: ``surrogateescape`` still writes a filename's
    undecodable byte as it came in.

    Only ``sys.__stdout__`` and ``sys.__stderr__`` are switched, and they are
    not switched back: the process writes UTF-8 from here on. A stream a
    caller installed in their place (a test's capture, in process) is the
    caller's, and is left as it is. Putting a switched stream back after the
    run was tried and dropped: it needed a registry, a lock and a count for
    runs that overlap in one process, and each review found another way for
    the restore to block or fail (v0.11.0 review, rounds 13-15). Switching is
    idempotent, so two runs that overlap need nothing of each other.
    """
    for stream, own in ((sys.stdout, sys.__stdout__), (sys.stderr, sys.__stderr__)):
        if stream is None or stream is not own:
            continue
        encoding = getattr(stream, "encoding", None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None or not isinstance(encoding, str) or _is_utf8(encoding):
            continue
        errors = getattr(stream, "errors", None) or "strict"
        with contextlib.suppress(OSError, ValueError):
            reconfigure(encoding="utf-8", errors=errors)


def _is_utf8(encoding: str) -> bool:
    try:
        return codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return False


def _safe_str(error: BaseException) -> str:
    """``str(error)``, or a placeholder when even that raises."""
    try:
        return str(error)
    except Exception:
        return "<the message could not be read>"


def _report_defect(error: BaseException, *, json_mode: bool) -> NoReturn:
    """Report an exception the skill did not expect, keeping its traceback on stderr.

    This is the last stop, so nothing from the error itself may escape: an
    unreadable message becomes a placeholder, and a traceback that cannot be
    printed does not stop the report. If stdout or stderr is closed or its reader
    has gone, the report is dropped -- there is no one to report to -- and the
    process still exits 1. (A failure inside the interpreter's own machinery is
    beyond what any handler here can promise.)
    """
    # The traceback is evidence, not the report: if printing it fails, the
    # report still goes out -- and stderr, if it was the write that failed, is
    # neutralised, or its unwritten bytes would fail the exit's flush (120).
    with contextlib.suppress(Exception):
        try:
            traceback.print_exception(error, file=sys.stderr)
            sys.stderr.flush()
        except OSError:
            _neutralize(sys.stderr)
    report(
        _one_line(f"{type(error).__name__}: {_safe_str(error)}"),
        DEFECT_REMEDY,
        json_mode=json_mode,
    )
    sys.exit(EXIT_FAILURE)
