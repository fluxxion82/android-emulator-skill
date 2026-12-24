"""``build_and_test.py --run``: build the app, install it, launch it, and watch one bounded window.

The run goes through five stages, in order. Each is a name an answer gives
as the place the run stopped:

- ``build``: Gradle's ``assemble<Variant>``, asked where the module builds
  (:meth:`gradle.builder.BuildRunner.build` with ``locate``).
- ``artifact``: the APK that build produced, and the applicationId it
  installs as (:mod:`gradle.artifacts`). When Gradle has to be asked again,
  that second run is kept beside the first: the APK is the second run's.
- ``install``: ``adb install -r -t`` (:func:`common.app_ops.install_apk`).
- ``launch``: who the launch runs as and which component it starts, then
  ``am start -W -S --user U``. ``-S`` stops a running copy first, so the
  launch starts a new process; without it a running app is only brought
  forward and no new process is there to watch. The launcher component goes
  with the ``LAUNCHER`` category, as a launcher sends it; an ``--activity`` is
  sent without one.
- ``observe``: one window over the crash buffer, opened before the launch is
  sent and read until ``seconds`` after it came back
  (:class:`common.crash_observer.Observer`).

What the run decided is :func:`decide`'s, in this order: the device lost
(exit 3, keeping a crash already verified); a verified crash (``observe``,
with the launch's own result kept beside it); the first stage that failed,
an adb error there included (exit 1 unless the device went: adb unable to
choose between devices is not a device lost, here as at every CLI); a launch
Android did not accept; a window that could not decide; and clean.

The claim a clean run makes is bounded: no Java crash (``AndroidRuntime``)
of the app's default-named process was seen from just before the launch to
``seconds`` after it. ANRs, native crashes and the app's other processes are
not assessed, and a run started during a user switch can be refused or hang
(``am start --user 0`` was seen by hand waiting past 300 s; the launch's own
bound, ``ANDROID_EMU_RUN_LAUNCH_TIMEOUT``, ends it).
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from common import adb_exec, app_ops, cli, crash_observer, dump_read
from common.device_utils import confirm_transport
from common.env_config import env_int

from .artifacts import STAGE as ARTIFACT_STAGE
from .artifacts import ArtifactRefusal, ResolvedApk
from .builder import BuildResult, BuildRunner

BUILD, INSTALL, LAUNCH, OBSERVE = "build", "install", "launch", "observe"
STAGES = (BUILD, ARTIFACT_STAGE, INSTALL, LAUNCH, OBSERVE)

# `am start -W` waits for the activity to be drawn; past this it is given up
# on, and the window still runs to its end (a crash beside it still counts).
LAUNCH_TIMEOUT = env_int("ANDROID_EMU_RUN_LAUNCH_TIMEOUT", 60)

OBSERVE_DEFAULT = 30
OBSERVE_MIN = 3
OBSERVE_MAX = 600

NOT_ASSESSED = (
    "ANRs and native crashes were not assessed, nor any process of the app but its "
    "default-named one"
)

# What a window's answer does not establish, stated with every observation.
LIMITS = (
    "the window opens before the launch is sent, so it can hold records from just before it",
    "only the default-named process (named as the applicationId) is observed",
    "the device is probed between reads, so a reconnect between two probes can go unseen",
    "a launch during a user switch can be refused or hang until the launch's bound",
)


def observe_seconds(text: str) -> float:
    """``--observe``'s value: finite, from OBSERVE_MIN to OBSERVE_MAX seconds.

    Raises:
        ValueError: Anything else, ``nan`` and ``inf`` included.
    """
    try:
        seconds = float(text)
    except ValueError:
        raise ValueError(f"--observe takes seconds, not {text!r}") from None
    if not math.isfinite(seconds) or not OBSERVE_MIN <= seconds <= OBSERVE_MAX:
        raise ValueError(f"--observe takes {OBSERVE_MIN} to {OBSERVE_MAX} seconds, not {text!r}")
    return seconds


@dataclass(frozen=True)
class Device:
    """The device operations a run makes, in the order it makes them; each replaceable."""

    boot_id: Callable[[str], str] = dump_read.boot_id
    install: Callable[..., app_ops.InstallResult] = app_ops.install_apk
    target_user: Callable[[str, str], app_ops.TargetUser] = app_ops.target_user
    resolve_launcher: Callable[[str, str], app_ops.LauncherResolution] = app_ops.resolve_launcher
    launch: Callable[..., app_ops.LaunchResult] = app_ops.launch_activity
    observer: Callable[[str, str, int | None], crash_observer.Observer] = crash_observer.Observer
    clock: Callable[[], float] = time.monotonic


@dataclass
class RunRecord:
    """Everything one run did and was told, stage by stage; what was not reached is None.

    Attributes:
        builds: Every Gradle run, in order: the build, then the second run
            the APK was located from when Gradle had to be asked again.
        apk_run: Which of ``builds`` produced the APK.
        apk: The APK and its applicationId, or None (``refusal`` says why).
        refusal: Why no APK could be selected, when none was.
        launch_problem: Why no launch was sent though the APK installed (no
            launcher activity, or a lookup for one that failed), or why
            nothing was installed (an ``--activity`` of another package).
        window_refused: The window could not be opened, so nothing was launched.
        launch_sent: ``am start`` was handed to adb, whatever came back.
        adb_error: The adb error that ended the run, at ``adb_error_at``; a
            device lost (exit 3) or any other (exit 1).
    """

    serial: str
    activity: str | None
    seconds: float
    builds: list[BuildResult] = field(default_factory=list)
    apk_run: int | None = None
    apk: ResolvedApk | None = None
    refusal: ArtifactRefusal | None = None
    component: str | None = None
    install: app_ops.InstallResult | None = None
    target: app_ops.TargetUser | None = None
    launcher: app_ops.LauncherResolution | None = None
    launch_problem: str | None = None
    window_refused: dump_read.ReadRefusedError | None = None
    launch_sent: bool = False
    launch: app_ops.LaunchResult | None = None
    launched_at: float | None = None
    observation: crash_observer.Observation | None = None
    adb_error: adb_exec.AdbError | None = None
    adb_error_at: str | None = None

    @property
    def crashes(self) -> list[crash_observer.VerifiedCrash]:
        return self.observation.crashes if self.observation is not None else []

    @property
    def stopped_by(self) -> tuple[str, adb_exec.AdbError] | None:
        """The stage adb failed at and its error, the window's included; None if it never did.

        The window's own: a device error that ended it, or a read it refused
        because adb failed (the refusal's cause). A refusal for anything else
        -- no boot id in the answer, a read too late -- is the window's, not adb's.
        """
        if self.adb_error is not None:
            return self.adb_error_at or OBSERVE, self.adb_error
        observation = self.observation
        if observation is not None and observation.device_lost is not None:
            return OBSERVE, observation.device_lost.error
        if observation is not None and (cause := adb_cause(observation.failure)) is not None:
            return OBSERVE, cause
        return None

    @property
    def lost(self) -> tuple[str, adb_exec.AdbError] | None:
        """Where the device went, and adb's error saying so; None while it stayed.

        Gone is what every CLI here exits 3 for (:func:`common.cli.exit_code_for`):
        not found, offline, unauthorized. adb unable to choose between devices,
        or adb itself missing, stopped the run but is not a device lost.
        """
        stopped = self.stopped_by
        if stopped is None or cli.exit_code_for(stopped[1]) != cli.EXIT_DEVICE_UNAVAILABLE:
            return None
        return stopped

    @property
    def application_id(self) -> str | None:
        return self.apk.application_id if self.apk is not None else None


def run_app(
    runner: BuildRunner,
    serial: str,
    *,
    boot: str,
    clean: bool,
    activity: str | None,
    observe: float,
    device: Device | None = None,
) -> RunRecord:
    """Build, install, launch and watch, stopping at the first stage that fails.

    adb errors end the run where they happen and are kept, not raised: a
    crash read before the device went is part of the answer, and the build
    is saved whatever adb did after it.

    Args:
        runner: The project's runner.
        serial: The device, already resolved (``resolve_run_device``).
        boot: Its boot id, read before Gradle started (``chosen_boot``): a serial
            names whatever device has it now, so the device is checked to be
            the one chosen before the install and again at the window's open.
        clean: Clean before building.
        activity: The ``--activity`` asked for, or None for the launcher's.
        observe: The window after the launch, in seconds.
        device: The device operations (tests replace them).
    """
    ops = device or Device()
    record = RunRecord(serial=serial, activity=activity, seconds=observe)
    built = runner.build(clean, locate=True)
    record.builds.append(built)
    if built.returncode != 0:
        return record
    try:
        located = runner.resolve_apk(built)
    except ArtifactRefusal as refusal:
        record.refusal = refusal
        if isinstance(refusal.run, BuildResult) and refusal.run is not built:
            record.builds.append(refusal.run)
        return record
    if located.run is not built:
        record.builds.append(located.run)
    record.apk_run = len(record.builds) - 1
    record.apk = located.apk
    package = located.apk.application_id
    if activity is not None:
        try:
            record.component = app_ops.component_for(package, activity)
        except ValueError as error:
            record.launch_problem = str(error)
            return record
    changed = _not_the_device_chosen(ops, serial, boot, "the install")
    if changed is not None:
        return _stopped(record, INSTALL, changed)
    try:
        record.install = ops.install(
            serial, str(located.apk.apk), replace=True, allow_test_only=True
        )
    except adb_exec.AdbError as error:
        return _stopped(record, INSTALL, error)
    if not record.install.installed:
        return record
    try:
        record.target = ops.target_user(serial, package)
        if record.component is None:
            record.launcher = ops.resolve_launcher(serial, package)
            if record.launcher.component is None:
                record.launch_problem = no_launcher(record.launcher)
                return record
            record.component = record.launcher.component
    except adb_exec.AdbError as error:
        return _stopped(record, LAUNCH, error)
    observer = ops.observer(serial, package, record.target.uid)
    try:
        observer.open(boot)
    except dump_read.DeviceGoneError as error:
        return _stopped(record, OBSERVE, error.error)
    except dump_read.ReadRefusedError as error:
        if (cause := adb_cause(error)) is not None:
            return _stopped(record, OBSERVE, cause)
        record.window_refused = error
        return record
    changed = _not_the_device_chosen(ops, serial, boot, "the launch")
    if changed is not None:
        return _stopped(record, LAUNCH, changed)
    record.launch_sent = True
    try:
        record.launch = ops.launch(
            serial,
            record.component,
            user=record.target.user,
            stop=True,
            categories=(app_ops.LAUNCHER_CATEGORY,) if record.launcher is not None else (),
            timeout=LAUNCH_TIMEOUT,
        )
    except adb_exec.AdbError as error:
        return _stopped(record, LAUNCH, error)
    # When `am start` came back -- or gave up: the window runs either way.
    record.launched_at = ops.clock()
    record.observation = observer.watch(record.launched_at, observe)
    return record


def adb_cause(refusal: BaseException | None) -> adb_exec.AdbError | None:
    """The adb error a read refusal was raised from, or None: dump_read chains it as the cause."""
    cause = refusal.__cause__ if refusal is not None else None
    return cause if isinstance(cause, adb_exec.AdbError) else None


def chosen_boot(serial: str) -> str:
    """The boot id of the device just chosen, read before Gradle starts.

    Raises:
        adb_exec.DeviceError: The device went (exit 3).
        dump_read.ReadRefusedError: adb failed, or the answer is no boot id.
    """
    try:
        boot = dump_read.boot_id(serial)
    except dump_read.DeviceGoneError as error:
        raise error.error from error
    # The boot every later check compares with must be the chosen device's.
    confirm_transport(serial)
    return boot


def _replaced(serial: str, before: str) -> adb_exec.DeviceNotFoundError:
    return adb_exec.DeviceNotFoundError(
        f"The device chosen before the build is no longer on {serial}: {serial} is in another "
        f"boot now (the device rebooted, or another emulator took its serial during the "
        f"build), so {before} was not sent.",
        remedy=f"Check which device is {serial} now (`adb devices -l`), then run again.",
    )


def _not_the_device_chosen(
    ops: Device, serial: str, boot: str, before: str
) -> adb_exec.AdbError | None:
    """Why ``serial`` may not be the device chosen before the build, or None when it is."""
    try:
        now = ops.boot_id(serial)
    except dump_read.DeviceGoneError as error:
        return error.error
    except dump_read.ReadRefusedError as error:
        if (cause := adb_cause(error)) is not None:
            return cause
        return adb_exec.AdbError(
            f"{error} So whether {serial} is still the device chosen before the build is not "
            f"known, and {before} was not sent.",
            remedy=error.remedy,
        )
    return None if now == boot else _replaced(serial, before)


def _stopped(record: RunRecord, stage: str, error: adb_exec.AdbError) -> RunRecord:
    record.adb_error, record.adb_error_at = error, stage
    return record


def _last_line(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else None


def no_launcher(resolution: app_ops.LauncherResolution) -> str:
    """Why no launcher component was found: none declared, or a lookup that did not say.

    Only ``No activity found`` with exit 0 (``resolve_activity_no_launcher``)
    says the package has none; a lookup that timed out, failed or answered
    something else is reported as that, with what it printed.
    """
    call, package = resolution.call, resolution.package
    said = _last_line(call.stderr) or _last_line(call.stdout)
    if not call.came_back:
        return (
            f"the launcher lookup for {package} (cmd package resolve-activity) did not answer "
            f"within {call.timeout:g}s; run again, or pass --activity with the class to start"
        )
    if call.returncode != 0:
        return (
            f"the launcher lookup for {package} failed (exit {call.returncode}): "
            f"{said or 'it printed nothing'}; pass --activity with the class to start"
        )
    if said == "No activity found":
        return (
            f"{package} has no activity a launcher starts (MAIN with the LAUNCHER category), "
            "so there is nothing to launch by default; pass --activity with the class to start"
        )
    return (
        f"the launcher lookup for {package} named no component of it: "
        f"{said or 'it printed nothing'}; pass --activity with the class to start"
    )


def decide(record: RunRecord) -> tuple[str | None, int]:
    """The stage the run stopped at (None for clean) and its exit status.

    1. The device lost: exit 3 at the stage it went, a verified crash kept.
    2. A verified crash: ``observe``, exit 1, whatever the launch reported.
    3. The first stage that failed: the build, the APK, the install, a launch
       that could not be sent, the window that could not be opened.
    4. A launch Android did not accept (or gave up waiting on): ``launch``.
    5. A window that did not decide clean: ``observe``.
    6. Clean: exit 0.
    """
    lost = record.lost
    if lost is not None:
        return lost[0], cli.EXIT_DEVICE_UNAVAILABLE
    if record.crashes:
        return OBSERVE, 1
    if not record.builds or record.builds[0].returncode != 0:
        return BUILD, 1
    if record.apk is None:
        return ARTIFACT_STAGE, 1
    stopped = record.stopped_by
    if stopped is not None:
        return stopped[0], cli.exit_code_for(stopped[1])
    if record.install is None:
        # An --activity of another package, refused before anything was installed.
        return LAUNCH, 1
    if not record.install.installed:
        return INSTALL, 1
    if record.launch_problem is not None:
        return LAUNCH, 1
    if record.window_refused is not None or record.launch is None:
        return OBSERVE, 1
    if not record.launch.accepted:
        return LAUNCH, 1
    if record.observation is None or record.observation.verdict != crash_observer.CLEAN:
        return OBSERVE, 1
    return None, 0


def verdict(record: RunRecord) -> str | None:
    """The window's verdict; ``unknown`` for one refused before the launch; None if none ran."""
    if record.crashes:
        return crash_observer.CRASHED
    if record.observation is not None:
        return record.observation.verdict
    stopped = record.stopped_by
    if record.window_refused is not None or (stopped is not None and stopped[0] == OBSERVE):
        return crash_observer.UNKNOWN
    return None


# --- the answer -----------------------------------------------------------------


def frame_text(frame) -> str:
    return f"{frame.symbol}({frame.source})"


def crash_entry(record: RunRecord, crash: crash_observer.VerifiedCrash) -> dict:
    """A verified crash as an error entry: what was thrown, by which process, and why it is the app's."""
    found = crash.crash
    chosen = found.app_frame()
    thrown = found.exception_class or "an unnamed exception"
    return {
        "kind": "java_crash",
        "message": f"{thrown}: {found.message}" if found.message else thrown,
        "exception": found.exception_class,
        "exception_message": found.message,
        "serial": record.serial,
        "package": record.application_id,
        "pid": crash.pid,
        "uid": crash.uid,
        "thread": found.thread,
        "frames": [frame_text(frame) for frame in found.frames],
        "app_frame": frame_text(chosen.frame) if chosen.frame is not None else None,
        "app_frame_basis": chosen.basis,
        "extra_lines": list(found.extra_lines),
        "record_count": crash.record_count,
        "trace": list(crash.trace),
        "opened_by": _event(crash.opened_by),
        "ended_by": _event(crash.ended_by),
        "trace_complete": crash.ended_by is not None,
    }


def _event(event: crash_observer.LifecycleEvent | None) -> dict | None:
    return None if event is None else {"what": event.what, "pid": event.pid}


def _call(call: app_ops.AdbCall) -> dict:
    """A command as it came back: both streams and the status, or that it never did."""
    return {
        "command": call.command,
        "returncode": call.returncode,
        "stdout": call.stdout,
        "stderr": call.stderr,
        "timed_out": call.returncode is None,
    }


def _launch(record: RunRecord) -> dict:
    launch = record.launch
    data: dict[str, object] = {
        "attempted": record.launch_sent,
        "requested": record.component,
        "launcher": record.launcher is not None,
        "problem": record.launch_problem,
        "lookup": None if record.launcher is None else _call(record.launcher.call),
    }
    if launch is not None:
        timed_out = launch.call.returncode is None
        data.update(
            {
                "user": launch.user,
                "stopped": launch.stopped,
                # Android's answer, not adb's exit: null when it is not known (`am
                # start` never answered, or ended as adb ends a shell whose device
                # went away; the app may have started), true for a `Status: ok` from
                # a call that then failed.
                "accepted": launch.android_accepted,
                "status": launch.status,
                "reported": launch.reported,
                "error": launch.error,
                "timed_out": timed_out,
                "output": _call(launch.call),
            }
        )
    return data


def _observation(record: RunRecord) -> dict | None:
    observation = record.observation
    if observation is None:
        if record.window_refused is None:
            return None
        return {
            "verdict": crash_observer.UNKNOWN,
            "seconds": record.seconds,
            "crashes": [],
            "reasons": [{"code": "window_refused", "text": str(record.window_refused)}],
            "not_assessed": NOT_ASSESSED,
            "limits": list(LIMITS),
        }
    began = observation.last_read_began
    return {
        "verdict": verdict(record),
        "seconds": record.seconds,
        "crashes": [crash_entry(record, crash) for crash in observation.crashes],
        "reasons": [{"code": r.code, "text": r.text} for r in observation.reasons],
        "covered_after_launch": (
            None if began is None else round(began - observation.launched_at, 3)
        ),
        "reads": observation.reads,
        "pids": sorted(observation.pids, key=int),
        "lifecycle": [{"what": e.what, "pid": e.pid} for e in observation.lifecycle],
        "unresolved_crash_records": observation.unresolved_crash_records,
        "unresolved_lines": observation.unresolved_lines,
        "boot_id": observation.boot_id,
        "not_assessed": NOT_ASSESSED,
        "limits": list(LIMITS),
    }


def gradle_runs(record: RunRecord) -> list[dict]:
    return [
        {
            "tasks": build.tasks,
            "success": build.success,
            "returncode": build.returncode,
            "duration": build.duration,
            "timed_out": build.timed_out,
        }
        for build in record.builds
    ]


# Every Gradle run's, in order, as each parsed them. Not de-duplicated: two
# entries alike can be two diagnostics (javac's two unresolved symbols on one
# line, gradle_javac_compile_error), and a second run happens only after the
# first succeeded, so it does not repeat the first one's failures.


def build_errors(record: RunRecord) -> list[dict]:
    """Every Gradle run's errors: a resolver's second run can fail where the first did not."""
    return [error for build in record.builds for error in build.errors]


def build_warnings(record: RunRecord) -> list[dict]:
    return [warning for build in record.builds for warning in build.warnings]


def failed_tasks(record: RunRecord) -> list[str]:
    return [task for build in record.builds for task in build.failed_tasks]


def _artifact(record: RunRecord) -> dict | None:
    refusal = record.refusal
    if refusal is None:
        return None
    return {
        "refused": str(refusal),
        "reason": refusal.reason,
        "module": refusal.module,
        "variant": refusal.variant,
        "searched": refusal.searched,
        "candidates": refusal.candidates,
    }


def _adb_error(record: RunRecord) -> dict | None:
    stopped = record.stopped_by
    if stopped is None:
        return None
    stage, error = stopped
    return {
        "stage": stage,
        "type": type(error).__name__,
        "error": str(error),
        "device_lost": record.lost is not None,
    }


def answer(record: RunRecord, *, error_cap: int) -> dict:
    """The run as one object, for ``--json`` and for the cache: no id, which the save makes."""
    stage, status = decide(record)
    crashes = [crash_entry(record, crash) for crash in record.crashes]
    target = record.target
    return {
        "success": status == 0,
        "stage": stage,
        "verdict": verdict(record),
        "serial": record.serial,
        "application_id": record.application_id,
        "apk": record.apk.as_dict() if record.apk is not None else None,
        "artifact": _artifact(record),
        "gradle": {
            "success": bool(record.builds) and all(b.returncode == 0 for b in record.builds),
            "runs": gradle_runs(record),
            "apk_run": record.apk_run,
        },
        "install": (
            None
            if record.install is None
            else {
                "installed": record.install.installed,
                "reason": record.install.reason,
                "failure_code": record.install.failure_code,
                "output": _call(record.install.call),
            }
        ),
        "target": (
            None
            if target is None
            else {"user": target.user, "uid": target.uid, "reason": target.reason}
        ),
        "launch": _launch(record),
        "observation": _observation(record),
        "adb_error": _adb_error(record),
        # A crash ahead of everything, so no cap can cut it.
        "errors": (crashes + build_errors(record))[: max(error_cap, len(crashes))],
    }


def cached_errors(record: RunRecord) -> list[dict]:
    """What ``--get-errors`` reads: the verified crashes first, then every Gradle run's errors."""
    crashes = [crash_entry(record, crash) for crash in record.crashes]
    return crashes + build_errors(record)


def joined_log(record: RunRecord) -> tuple[str, str]:
    """Every Gradle run's stdout and stderr, in order; each headed when there is more than one."""
    if len(record.builds) == 1:
        return record.builds[0].stdout, record.builds[0].stderr
    out, err = [], []
    for number, build in enumerate(record.builds, 1):
        head = f"--- Gradle run {number} of {len(record.builds)}: {' '.join(build.tasks)} ---"
        out.append(f"{head}\n{build.stdout}")
        if build.stderr:
            err.append(f"{head}\n{build.stderr}")
    return "\n".join(out), "\n".join(err)
