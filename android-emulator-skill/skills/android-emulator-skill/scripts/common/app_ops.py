#!/usr/bin/env python3
"""Install, launch and target-user reads for one app on one device.

Each operation is one bounded adb call through :mod:`common.adb_exec` (two for
the target user), and each answers with what was sent and what came back:
both streams, the exit status, and whether a result came back at all. A call
that timed out has no status, which is not the same answer as a command that
ran and printed nothing. A device that could not be reached still raises the
typed :class:`~common.adb_exec.DeviceError`, as every other adb call does: the
command never ran.

Ground truth, recorded on emulator-api33 and emulator-api35:

- ``adb install -r -t``: success is exit 0 with ``Success`` as stdout's last
  line (``adb_install_rt_*``, ``adb_install_fresh``); a refusal exits 1 and
  puts its reason, ``adb: failed to install <apk>: Failure [<CODE>...``, as
  stderr's last line (``adb_install_*_stderr``). No refused install prints
  ``Success`` anywhere, but a substring is still not the shape.
- ``am start -W``: ``Status: ok`` means Android accepted the launch. Both
  crash-on-launch recordings say ``ok``, with ``LaunchState: UNKNOWN (0)`` and
  no ``TotalTime``; whether the app survived is not in the report. An alias
  reports a component other than the one asked for
  (``am_start_wait_settings``); a class that does not exist exits 1 with its
  diagnostic on stdout and stderr empty (``am_start_wait_missing``).
- ``am start -W -S``: ``Stopping: <package>`` as stdout's first line, then the
  same report. Over a running app the window holds the old process killed and
  a new pid started (``am_start_w_stop_running``, ``_crash``); the report says
  ``LaunchState: COLD`` for the launcher activity and ``UNKNOWN (0)`` for the
  one that crashes on launch, so the new process is the window's evidence, not
  the report's. Without ``-S`` the running process is brought forward, WARM,
  the same pid (seen by hand).
- ``cmd package resolve-activity --brief -c LAUNCHER <package>``: the
  component on stdout's last line, or ``No activity found`` with exit 0.
- ``am get-current-user``: the user id and a newline.
- ``cmd package list packages -U --user <id> <package>``: one row naming the
  package with that user's uid alone (``package_list_uid_user_owner``,
  ``_secondary``); nothing at all, exit 0, both for a user without the package
  and for a user id that does not exist (``_not_installed``, ``_missing``).
  Without ``--user`` the row names every user's uid, comma-separated
  (``package_list_uid_two_users``).

Never ``adb install -d`` and never an uninstall: a downgrade or a signature
mismatch is reported with adb's own reason, for the caller to act on.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from . import adb_exec
from .device_utils import parse_package_uids, quote_for_device_shell

# Streaming and verifying an APK routinely outlasts adb_exec's 30 s default.
INSTALL_TIMEOUT_SECONDS = 300

# Android's UserHandle.PER_USER_RANGE: a uid is ``user * 100000 + appId``. The
# recordings agree on both API levels: package_list_uid_user_owner and
# package_list_uid_user_secondary, with the secondary user's id in their
# manifest entry.
PER_USER_RANGE = 100000

LAUNCHER_CATEGORY = "android.intent.category.LAUNCHER"
_MAIN_ACTION = "android.intent.action.MAIN"

# The keys ``am start -W`` reports, lowercased.
_AM_START_KEYS = ("status", "activity", "totaltime", "waittime", "launchstate")
_AM_START_ERROR_PREFIX = "error"

# A Java class name as an activity is written: dotted identifiers, an optional
# leading dot (relative to the package), ``$`` allowed for nested classes.
_CLASS_NAME = re.compile(r"\.?[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_PACKAGE_NAME = re.compile(r"[A-Za-z][\w]*(?:\.[A-Za-z][\w]*)+")
_COMPONENT = re.compile(r"[\w.]+/[\w.$]+")
_FAILURE_CODE = re.compile(r"Failure \[([A-Z][A-Z0-9_]*)")


@dataclass(frozen=True)
class AdbCall:
    """One adb call as it went: the argv sent, and what came back.

    Attributes:
        command: The argv.
        returncode: The exit status, or None when no result came back (the
            call did not finish within ``timeout`` seconds).
        stdout: Standard output; empty when no result came back.
        stderr: Standard error; empty when no result came back.
        timeout: The seconds the call was allowed.
        error: The timeout adb_exec raised when no result came back, kept so a
            caller that reports a timeout as one (app_launcher) can raise it.
    """

    command: list[str]
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timeout: float | None = None
    error: adb_exec.AdbTimeoutError | None = None

    @property
    def came_back(self) -> bool:
        """Whether adb answered at all, as against timing out."""
        return self.returncode is not None

    def raise_if_no_answer(self) -> None:
        """Raise the timeout adb_exec raised, when no result came back."""
        if self.error is not None:
            raise self.error


def _answer(result: adb_exec.AdbResult, budget: float) -> AdbCall:
    return AdbCall(result.command, result.returncode, result.stdout, result.stderr, budget)


def _shell(*args: object, serial: str, timeout: float | None = None) -> AdbCall:
    """``adb -s <serial> shell <args>``; a timeout becomes an :class:`AdbCall` with no status.

    ``args`` reach the device's ``sh -c`` joined into one string, so each one
    that is not a literal is quoted at the call site (tests/test_shape_guards.py
    follows this forwarder to its callers). The serial is a keyword so that it
    is not taken for one of them.
    """
    budget = adb_exec.DEFAULT_TIMEOUT if timeout is None else timeout
    try:
        result = adb_exec.run_adb("shell", serial, *args, timeout=budget, check=False)
    except adb_exec.AdbTimeoutError as exc:
        command = adb_exec.build_command("shell", serial, *args)
        return AdbCall(command, None, timeout=budget, error=exc)
    return _answer(result, budget)


def _last_line(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else None


# --- install ---------------------------------------------------------------


@dataclass(frozen=True)
class InstallResult:
    """What ``adb install`` did with one APK.

    Attributes:
        apk: The path handed to adb.
        call: The call, both streams and the status.
        installed: Exit 0 and ``Success`` as stdout's last line.
        reason: Why not, when not: stderr's last line (where adb puts the
            refusal), else stdout's, else what the status says.
        failure_code: The ``Failure [CODE`` in ``reason``, when there is one.
    """

    apk: str
    call: AdbCall
    installed: bool
    reason: str | None = None
    failure_code: str | None = None


def install_apk(
    serial: str,
    apk: str,
    *,
    replace: bool = True,
    allow_test_only: bool = False,
    timeout: float = INSTALL_TIMEOUT_SECONDS,
) -> InstallResult:
    """``adb install [-r] [-t] <apk>``, read as the recordings show it.

    Args:
        serial: The device.
        apk: The APK path, as adb should see it.
        replace: Pass ``-r`` (replace an installed app, keeping its data).
        allow_test_only: Pass ``-t`` (install an APK marked android:testOnly).
        timeout: Seconds to allow.

    Raises:
        adb_exec.DeviceError: The device could not be reached. adb names the
            path on stderr (``adb: failed to stat <path>``), so a path that
            reads like "device ... not found" is put to one ``get-state``
            before it is believed (adb_install_missing_apk_echo).
        adb_exec.AdbNotInstalledError: adb could not be run.
    """
    flags = [*(["-r"] if replace else []), *(["-t"] if allow_test_only else [])]
    try:
        result = adb_exec.run_adb(
            "install",
            serial,
            *flags,
            apk,
            timeout=timeout,
            check=False,
            confirm_device_errors=True,
        )
    except adb_exec.AdbTimeoutError as exc:
        command = adb_exec.build_command("install", serial, *flags, apk)
        call = AdbCall(command, None, timeout=timeout, error=exc)
    else:
        call = _answer(result, timeout)
    if not call.came_back:
        reason = f"adb install did not finish within {call.timeout:g}s; no result came back"
        return InstallResult(apk, call, installed=False, reason=reason)
    if call.returncode == 0 and _last_line(call.stdout) == "Success":
        return InstallResult(apk, call, installed=True)
    if call.returncode == 0:
        reason = _last_line(call.stderr) or "adb install exited 0 without a `Success` line"
    else:
        reason = (
            _last_line(call.stderr)
            or _last_line(call.stdout)
            or f"adb install exited {call.returncode} and printed nothing"
        )
        if not reason.startswith("adb"):
            reason = f"adb install exited {call.returncode}: {reason}"
    code = _FAILURE_CODE.search(reason)
    return InstallResult(
        apk, call, installed=False, reason=reason, failure_code=code.group(1) if code else None
    )


# --- launch ----------------------------------------------------------------


def parse_am_start(output: str) -> dict[str, str]:
    """Read the ``Key: value`` report ``am start -W`` prints when it returns.

    Backed by recordings, which carry two traps for a parser written from
    memory:

    - On success ``Activity:`` names the component that actually came up, which
      is **not** the one requested when the request named an alias: asking for
      ``com.android.settings/.Settings`` reports
      ``com.android.settings/.homepage.SettingsHomepageActivity``
      (``am_start_wait_settings``).
    - On failure there is **no ``Status:`` line at all** -- ``Error type 3`` and
      an ``Error:`` line, on stdout (``am_start_wait_missing``). Absence of a
      status is evidence of failure, never of success, which is why
      :func:`am_start_error` exists beside this.

    Args:
        output: stdout from ``am start -W``.

    Returns:
        The recognised keys, lowercased, mapped to their values.
    """
    report: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.strip().partition(":")
        if not separator:
            continue
        name = key.strip().lower()
        if name in _AM_START_KEYS:
            report[name] = value.strip()
    return report


def am_start_error(output: str) -> str | None:
    """The ``Error:`` line ``am start`` printed, if it printed one.

    On stdout, because that is where the recording puts it: the missing-activity
    capture has 172 bytes on stdout and zero on stderr.

    Args:
        output: stdout from ``am start``.

    Returns:
        The first ``Error:`` line's text, stripped, or None.
    """
    for line in output.splitlines():
        key, separator, value = line.strip().partition(":")
        if separator and key.strip().lower() == _AM_START_ERROR_PREFIX:
            return value.strip()
    return None


@dataclass(frozen=True)
class LaunchResult:
    """One ``am start -W``: what was asked for and what Android reported.

    Attributes:
        requested: The component asked for (``package/class``).
        user: The user the launch was pinned to with ``--user``, or None when
            ``am start`` chose (the current user).
        call: The call, both streams and the status.
        report: :func:`parse_am_start` of stdout.
    """

    requested: str
    user: int | None
    call: AdbCall
    report: dict[str, str] = field(default_factory=dict)

    @property
    def status(self) -> str | None:
        """The ``Status:`` value, or None when there is none."""
        return self.report.get("status")

    @property
    def reported(self) -> str | None:
        """The component ``Activity:`` names, which an alias makes differ from ``requested``."""
        return self.report.get("activity")

    @property
    def error(self) -> str | None:
        """The ``Error:`` line, kept from stdout."""
        return am_start_error(self.call.stdout)

    @property
    def answered(self) -> bool:
        """Whether Android's answer is known: adb answered, and not as it ends a lost shell.

        A shell whose device goes away ends 255 with nothing said
        (``adb_shell_lost_mid_command``); ``am start`` refuses with an
        ``Error:`` line and exit 1 (``am_start_wait_missing``). So exit 255
        with neither a ``Status:`` nor an ``Error:`` line says nothing of what
        Android did: the launch may have gone through.
        """
        call = self.call
        if not call.came_back:
            return False
        return not (call.returncode == 255 and self.status is None and self.error is None)

    @property
    def android_accepted(self) -> bool | None:
        """Android's own answer: ``Status: ok`` or not; None when it is not :attr:`answered`.

        Not adb's: adb's client writes a shell's output before its exit status,
        so a call whose device went away after ``Status: ok`` was printed ends
        255 with Android's answer in it.
        """
        if not self.answered:
            return None
        return (self.status or "").lower() == "ok"

    @property
    def accepted(self) -> bool:
        """Android said ``Status: ok`` and adb's call ended 0. Not that the app survived it."""
        return self.android_accepted is True and self.call.returncode == 0

    @property
    def stopped(self) -> bool:
        """Whether ``am`` said it stopped the package first (``-S``): ``Stopping: <package>``."""
        lines = self.call.stdout.splitlines()
        return bool(lines) and lines[0].strip() == f"Stopping: {self.requested.partition('/')[0]}"


def launch_command(
    component: str,
    *,
    user: int | None = None,
    stop: bool = False,
    categories: Sequence[str] = (),
    extras: dict[str, str] | None = None,
) -> list[str]:
    """What :func:`launch_activity` runs after ``adb shell``, each part quoted for the device."""
    stopping = [quote_for_device_shell(flag) for flag in ("-S",) if stop]
    pinned = [
        quote_for_device_shell(part) for part in (("--user", str(user)) if user is not None else ())
    ]
    categorized = [quote_for_device_shell(part) for name in categories for part in ("-c", name)]
    extra_args = [
        quote_for_device_shell(part)
        for key, value in (extras or {}).items()
        for part in ("--es", key, value)
    ]
    return [
        "am",
        "start",
        "-W",
        *stopping,
        *pinned,
        "-n",
        quote_for_device_shell(component),
        "-a",
        _MAIN_ACTION,
        *categorized,
        *extra_args,
    ]


def launch_activity(
    serial: str,
    component: str,
    *,
    user: int | None = None,
    stop: bool = False,
    categories: Sequence[str] = (),
    extras: dict[str, str] | None = None,
    timeout: float | None = None,
) -> LaunchResult:
    """``am start -W [-S] [--user U] -n <component> -a MAIN [-c CATEGORY ...] [--es K V ...]``.

    Every part is quoted for the shell running on the device: adb joins the
    argv into one string and the device's ``sh -c`` re-parses it.

    Args:
        serial: The device.
        component: ``package/class``.
        user: Pin the launch to this user, so the user whose uid the caller
            read is the user the launch runs as.
        stop: Pass ``-S``: force-stop the package first, so the launch starts
            a new process rather than bringing a running one forward.
        categories: Intent categories, sent as ``-c CATEGORY`` after the
            action: :data:`LAUNCHER_CATEGORY` for the launcher component, as
            a launcher sends it.
        extras: Intent string extras, sent as ``--es KEY VALUE``.
        timeout: Seconds to allow; adb_exec's default when None.

    Raises:
        adb_exec.DeviceError: The device could not be reached.
    """
    # Splatted where it is built, so tests/test_shape_guards.py reads launch_command's
    # quoting as what is sent: a list bound to a name could be changed first.
    call = _shell(
        *launch_command(component, user=user, stop=stop, categories=categories, extras=extras),
        serial=serial,
        timeout=timeout,
    )
    return LaunchResult(component, user, call, parse_am_start(call.stdout))


# --- which activity ----------------------------------------------------------


def parse_resolved_component(output: str, package: str) -> str | None:
    """The ``package/class`` ``resolve-activity --brief`` printed for ``package``.

    The answer is stdout's last non-blank line (``resolve_activity_launcher``,
    ``resolve_activity_launcher_scaffold``). ``No activity found``
    (``resolve_activity_no_launcher``), a line that is not a component, or a
    component of another package is None.

    ``package`` may be a whole ``package/class``: the package manager then
    names that class whatever its category, in short form, or ``No activity
    found`` (``resolve_activity_component_*``). Its package is the one compared.
    """
    line = _last_line(output)
    if line is None or not _COMPONENT.fullmatch(line):
        return None
    return line if line.partition("/")[0] == package.partition("/")[0] else None


@dataclass(frozen=True)
class LauncherResolution:
    """The launcher component the package manager resolved for a package, or None."""

    package: str
    component: str | None
    call: AdbCall


def resolve_launcher(serial: str, package: str) -> LauncherResolution:
    """``cmd package resolve-activity --brief -c LAUNCHER <package>``.

    ``package`` may be a whole ``package/class``, as ``app_launcher --launch``
    takes one; see :func:`parse_resolved_component`.

    Raises:
        adb_exec.DeviceError: The device could not be reached.
    """
    call = _shell(
        "cmd",
        "package",
        "resolve-activity",
        "--brief",
        "-c",
        LAUNCHER_CATEGORY,
        quote_for_device_shell(package),
        serial=serial,
    )
    component = parse_resolved_component(call.stdout, package) if call.returncode == 0 else None
    return LauncherResolution(package, component, call)


def component_for(application_id: str, activity: str) -> str:
    """The component an explicit ``--activity`` names in the built package.

    ``activity`` is a class (``.Main``, ``com.example.app.Main``, or one in
    another Java package: a class need not start with the applicationId) or a
    whole ``package/class``, whose package must be ``application_id``.

    Raises:
        ValueError: The package is another one, or a part is not a name.
    """
    package, separator, name = activity.partition("/")
    if separator:
        if package != application_id:
            raise ValueError(
                f"--activity {activity!r} names package {package!r}, but the APK built is "
                f"{application_id!r}; pass the class alone or {application_id}/<class>."
            )
    else:
        name = activity
    if not _PACKAGE_NAME.fullmatch(application_id):
        raise ValueError(f"{application_id!r} is not a package name")
    if "/" in name or not _CLASS_NAME.fullmatch(name):
        raise ValueError(
            f"--activity {activity!r} is not a class name: give `.Main`, a full class name, "
            f"or {application_id}/<class>."
        )
    return f"{application_id}/{name}"


# --- the user a launch runs as ----------------------------------------------


def parse_current_user(call: AdbCall) -> int | None:
    """The user id ``am get-current-user`` printed, or None for anything else."""
    if call.returncode != 0:
        return None
    match = re.fullmatch(r"(\d+)\r?\n?", call.stdout)
    return int(match.group(1)) if match else None


def current_user(serial: str) -> tuple[int | None, AdbCall]:
    """``am get-current-user``: the user in front, whom ``am start`` targets by default.

    Raises:
        adb_exec.DeviceError: The device could not be reached.
    """
    call = _shell("am", "get-current-user", serial=serial)
    return parse_current_user(call), call


def parse_user_uid(output: str, package: str, user: int) -> int | None:
    """The one uid ``list packages -U --user <user>`` names for exactly ``package``.

    None when no row names the package (not installed for that user, or no such
    user: both print nothing), when the row names several uids (no evidence of
    which is this user's, so never the union), or when the uid is not in
    ``user``'s range.
    """
    uids = parse_package_uids(output, package)
    if uids is None or len(uids) != 1:
        return None
    (uid,) = uids
    return uid if uid // PER_USER_RANGE == user else None


def package_uid_for_user(serial: str, package: str, user: int) -> tuple[int | None, AdbCall]:
    """``cmd package list packages -U --user <user> <package>``, read for one uid.

    Raises:
        adb_exec.DeviceError: The device could not be reached.
    """
    call = _shell(
        "cmd",
        "package",
        "list",
        "packages",
        "-U",
        "--user",
        quote_for_device_shell(str(user)),
        quote_for_device_shell(package),
        serial=serial,
    )
    uid = parse_user_uid(call.stdout, package, user) if call.returncode == 0 else None
    return uid, call


@dataclass(frozen=True)
class TargetUser:
    """The user a launch will run as and the package's uid for that user.

    Attributes:
        user: The current user, or None when it could not be read.
        uid: The package's uid for ``user``, or None when it is not known.
        reason: Why either is None.
        calls: The reads, in order.
    """

    user: int | None
    uid: int | None
    reason: str | None
    calls: tuple[AdbCall, ...]


def target_user(serial: str, package: str) -> TargetUser:
    """The current user, and ``package``'s uid for that user alone.

    A caller pins its launch to :attr:`TargetUser.user` (``launch_activity(...,
    user=...)``): read without the pin, a launch during a user switch can run
    as a user other than the one read (seen by hand on API 35, not recorded).

    Raises:
        adb_exec.DeviceError: The device could not be reached.
    """
    user, user_call = current_user(serial)
    if user is None:
        answer = user_call.stdout.strip() or user_call.stderr.strip()
        reason = (
            _no_answer("am get-current-user", user_call)
            if not user_call.came_back
            else f"am get-current-user answered {answer!r} (exit {user_call.returncode})"
        )
        return TargetUser(None, None, reason, (user_call,))
    uid, uid_call = package_uid_for_user(serial, package, user)
    reason = None
    if uid is None:
        asked = f"the uid listing of {package} for user {user}"
        listed = uid_call.stdout.strip()
        if not uid_call.came_back:
            reason = _no_answer(asked, uid_call)
        elif uid_call.returncode != 0:
            said = uid_call.stderr.strip() or listed
            reason = f"{asked} exited {uid_call.returncode}: {said!r}"
        elif not listed:
            reason = f"the package manager lists no uid of {package} for user {user}"
        else:
            reason = (
                f"the package manager's answer for {package} and user {user} names no one "
                f"uid of that user: {listed!r}"
            )
    return TargetUser(user, uid, reason, (user_call, uid_call))


def _no_answer(what: str, call: AdbCall) -> str:
    return f"{what} did not finish within {call.timeout:g}s; no result came back"
