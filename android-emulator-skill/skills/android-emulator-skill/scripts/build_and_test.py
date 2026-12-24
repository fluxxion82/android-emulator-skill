#!/usr/bin/env python3
"""
Build and Test Automation for Android Gradle Projects.

Ultra token-efficient build automation with progressive disclosure. The default
output is one summary line plus a result ID; drill into details on demand with
``--get-errors`` / ``--get-warnings`` / ``--get-log <ID>``.

Architecture mirrors the iOS ``xcode/`` subpackage but uses Gradle-native
mechanics (gradlew tasks, JUnit XML, console parsing). See ``scripts/gradle/``.

Usage Examples:
    # Build (minimal output)
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project /path/to/project
    # Output: Build: SUCCESS (0 errors, 3 warnings) [1:32] [build-20251028-143052-1a2b3c4d]

    # Build a specific module + variant, clean first
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --module :app --variant release --clean

    # Run unit tests (parses JUnit XML for pass/fail + failed names)
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --test

    # Filter tests
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --test --suite "com.example.MyTest"

    # Run instrumented tests (connectedDebugAndroidTest) on one device
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --instrumented --serial emulator-5554 \
        --suite com.example.MyInstrumentedTest

    # Build, install and launch the app on the one emulator, then watch 30s for a Java crash
    python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --module :app --run
    # Output: Run: OK on emulator-5554: no Java (AndroidRuntime) crash of ... [build-...]

    # Drill into a previous build's details
    python3 "$SKILL_DIR/scripts/build_and_test.py" --get-errors build-20251028-143052-1a2b3c4d
    python3 "$SKILL_DIR/scripts/build_and_test.py" --get-warnings build-20251028-143052-1a2b3c4d
    python3 "$SKILL_DIR/scripts/build_and_test.py" --get-log build-20251028-143052-1a2b3c4d

    # List recent builds
    python3 "$SKILL_DIR/scripts/build_and_test.py" --list-builds
"""

import argparse
import json
from typing import NoReturn

from common import adb_exec, cli, dump_read
from common.adb_exec import DeviceNotFoundError
from common.cache_utils import default_cache_dir
from common.device_utils import resolve_one_device, resolve_run_device
from common.env_config import env_int
from gradle import BuildResultCache, BuildRunner, OutputFormatter
from gradle import run as app_run
from gradle.reporter import BUILD_SUMMARY_CAP, BUILD_VERBOSE_CAP

BUILD_JSON_CAP = env_int("ANDROID_EMU_BUILD_JSON_CAP", 50)


def _get_log(build_id: str) -> str:
    """The command that prints a cached build's log, as a line to run from anywhere.

    Rooted (``common.cli.invocation``): a bare ``build_and_test.py --get-log``
    is a file-not-found from a project directory, where an installed skill is
    used.
    """
    return cli.invocation("build_and_test.py", "--get-log", build_id)


def _print_get_errors(payload: dict, as_json: bool) -> int:
    """Print cached errors for a build ID."""
    errors = payload.get("errors", [])
    # A --run's verified crashes lead the list, and no cap cuts them.
    crashes = sum(1 for error in errors if error.get("kind") == "java_crash")
    if as_json:
        print(json.dumps(errors[: max(BUILD_JSON_CAP, crashes)], indent=2))
    else:
        print(OutputFormatter.format_errors(errors, limit=max(BUILD_VERBOSE_CAP, crashes)))
    return 0


def _print_get_warnings(payload: dict, as_json: bool) -> int:
    """Print cached warnings for a build ID."""
    warnings = payload.get("warnings", [])
    if as_json:
        print(json.dumps(warnings[:BUILD_JSON_CAP], indent=2))
    else:
        print(OutputFormatter.format_warnings(warnings))
    return 0


def _print_get_log(cache: BuildResultCache, build_id: str, as_json: bool) -> int:
    """Print the cached combined log for a build ID."""
    log = cache.get_log(build_id)
    if log is None:
        # A sentence on stderr and exit 1, nothing under --json: the shared
        # refusal now.
        cli.fail(
            f"no build log is cached for build {build_id}",
            "Use --list-builds to see the builds that are cached, then pass one of their ids.",
        )
    if as_json:
        print(json.dumps({"build_id": build_id, "log": log}, indent=2))
    else:
        print(OutputFormatter.format_log(log))
    return 0


def _handle_disclosure(args: argparse.Namespace, cache: BuildResultCache) -> int | None:
    """
    Handle progressive-disclosure / list flags.

    Returns an exit code if a disclosure flag was handled, else None.
    """
    if args.list_builds:
        builds = cache.list()
        if args.json:
            print(json.dumps(builds, indent=2))
        elif not builds:
            print("No cached builds found")
        else:
            print(f"Recent builds ({len(builds)}):")
            for entry in builds:
                print(f"  {entry['id']}  ({entry['age_seconds']}s ago)")
        return 0

    build_id = args.get_errors or args.get_warnings or args.get_log
    if not build_id:
        return None

    if args.get_log:
        return _print_get_log(cache, build_id, args.json)

    payload = cache.get(build_id)
    if payload is None:
        # `Error:` and a hint on stderr, nothing under --json: the shared refusal now.
        cli.fail(
            f"build result not found: {build_id}",
            "Use --list-builds to see the builds that are cached, then pass one of their ids.",
        )

    if args.get_errors:
        return _print_get_errors(payload, args.json)
    return _print_get_warnings(payload, args.json)


def _emit_result(args: argparse.Namespace, result, build_id: str) -> None:
    """Format and print a build/test result per the selected output mode."""
    status = "SUCCESS" if result.success else "FAILED"
    error_count = len(result.errors)
    warning_count = len(result.warnings)

    test_info = result.test_results
    failed_tests = test_info.get("failed_tests") if test_info else None
    device = result.serial

    if args.verbose:
        print(
            OutputFormatter.format_verbose(
                status=status,
                error_count=error_count,
                warning_count=warning_count,
                build_id=build_id,
                duration=result.duration,
                errors=result.errors or None,
                warnings=result.warnings or None,
                test_info=test_info,
                failed_tests=failed_tests or None,
                device=device,
            )
        )
    elif args.json:
        data = {
            "success": result.success,
            "build_id": build_id,
            "duration": result.duration,
            "error_count": error_count,
            "warning_count": warning_count,
            "variant": result.variant,
            "module": result.module,
            "tasks": result.tasks,
        }
        if device is not None:
            # The device the run was pinned to, and the task that reached it.
            data["serial"] = device
            data["device_task"] = result.tasks[0]
        if test_info:
            data["test_results"] = {
                "total": test_info.get("total", 0),
                "passed": test_info.get("passed", 0),
                "failed": test_info.get("failed", 0),
                # <error> testcases fail the verdict too; without the count a
                # `success: false` beside "0 failed" would be unexplained.
                "errors": test_info.get("errors", 0),
                "skipped": test_info.get("skipped", 0),
            }
        if not result.success:
            if result.errors:
                data["errors"] = result.errors[:BUILD_JSON_CAP]
            if failed_tests:
                data["failed_tests"] = failed_tests[:BUILD_JSON_CAP]
        print(json.dumps(data, indent=2))
    else:
        print(
            OutputFormatter.format_minimal(
                status=status,
                error_count=error_count,
                warning_count=warning_count,
                build_id=build_id,
                duration=result.duration,
                test_info=test_info,
                errors=result.errors if not result.success else None,
                failed_tests=failed_tests if failed_tests else None,
                device=device,
            )
        )


def _refuse_no_results(args: argparse.Namespace, result, build_id: str) -> None:
    """Refuse a test run that produced no test result, with the remedy for its kind.

    Cached first, so the remedy can point at the log that says why.
    """
    log = f"read the Gradle log with `{_get_log(build_id)}`."
    if not args.instrumented:
        # Gradle exited 0 and this run wrote no test result. Reporting it the
        # usual way read "0 tests, 0 failed" -- a pass no test produced (N6).
        cli.fail(
            f"the build produced no test results: {result.tasks[0]} exited 0 "
            f"and wrote no JUnit XML with a test case under {result.results_dir}",
            "Check the module has unit tests under src/test (the log says NO-SOURCE "
            f"when it has none) and that --suite matches one; {log}",
        )
    unloaded = result.unloaded_test_classes
    if unloaded:
        # Measured: AGP reports a class filter that matched nothing as one red
        # `initializationError`. "1 failed" would read as a failing test.
        cli.fail(
            f"the build produced no test results: {result.tasks[0]} ran no test on "
            f"{result.serial} -- the runner could not load the class --suite named "
            f"({', '.join(unloaded)})",
            "Pass --suite the fully qualified name of a test class under src/androidTest "
            f"(or leave it out to run them all); {log}",
        )
    if result.aggregate_variants:
        # A build type of a flavored project: its reports are the flavors',
        # whether Gradle exited 0 or failed on one of them.
        passes = " or ".join(f"--variant {variant}" for variant in result.aggregate_variants)
        cli.fail(
            f"the build produced no test results: {result.tasks[0]} wrote no report of its "
            f"own under {result.results_dir}; {args.variant!r} is a build type of a flavored "
            f"project, and the reports below it are the flavored variants' "
            f"({', '.join(result.aggregate_variants)})",
            f"Run one flavored variant at a time: pass {passes}; {log}",
        )
    cli.fail(
        f"the build produced no test results: {result.tasks[0]} exited 0 on "
        f"{result.serial} and wrote no JUnit XML with a test case under "
        f"{result.results_dir}",
        "Check the module has instrumented tests under src/androidTest, that "
        "android.defaultConfig.testInstrumentationRunner is set (e.g. "
        "androidx.test.runner.AndroidJUnitRunner), that --suite names a test class "
        f"that exists, and that the device is still attached (`adb devices`); {log}",
    )


def _observe_seconds(text: str) -> float:
    """``--observe``'s type: a bad value is argparse's usage error, exit 2."""
    try:
        return app_run.observe_seconds(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _seconds(value: float) -> str:
    return f"{value:g}s"


def _save_run(record: app_run.RunRecord, answer: dict) -> tuple[str | None, str | None]:
    """The one save of a run: its id, or why there is none. Nothing else is said about it."""
    build = record.builds[0]
    stdout, stderr = app_run.joined_log(record)
    try:
        where = default_cache_dir()
    except RuntimeError as error:
        # No home to resolve `~` against (HOME unset, no account entry for the
        # uid). The run is over: its answer stands without an id.
        return None, f"the cache directory could not be resolved: {error}"
    try:
        # Resolved once: the cache is told where, rather than asking again.
        cache = BuildResultCache(cache_dir=str(where))
        build_id = cache.save(
            success=answer["success"],
            stdout=stdout,
            stderr=stderr,
            errors=app_run.cached_errors(record),
            warnings=app_run.build_warnings(record),
            failed_tasks=app_run.failed_tasks(record),
            test_results=None,
            variant=build.variant,
            module=build.module,
            tasks=build.tasks,
            duration=sum(run.duration for run in record.builds),
            serial=record.serial,
            run=answer,
        )
    except OSError as error:
        # Not the error's own text: it names the temp file, and so an id that was never saved.
        return None, f"{error.strerror or type(error).__name__} under {where}"
    return build_id, None


def _crash_line(crash: dict, more: int) -> str:
    """The first crash: what was thrown, by which process, where in the app."""
    thrown = (crash["exception"] or "an unnamed exception").rsplit(".", maxsplit=1)[-1]
    where = f" at {crash['app_frame']}" if crash["app_frame"] else ""
    said = f": {crash['exception_message']}" if crash["exception_message"] else ""
    others = f" (and {more} more crash{'es' if more > 1 else ''})" if more else ""
    cut = (
        ""
        if crash["trace_complete"]
        else "; trace as read, the process's end was not in the window, so it may go on"
    )
    return f"{thrown} in {crash['package']} (pid {crash['pid']}){where}{said}{others}{cut}"


def _launch_said(launch: dict) -> str:
    """What `am start` said when it was not accepted; a timeout, or an end that says
    nothing of Android's answer, is said as one."""
    if launch.get("error"):
        return launch["error"]
    if launch.get("timed_out"):
        return f"`am start` did not answer within {app_run.LAUNCH_TIMEOUT}s"
    code = (launch.get("output") or {}).get("returncode")
    if _not_known(launch):
        return f"`am start` ended exit {code} with no Status or Error line"
    if launch.get("accepted"):
        return f"Android accepted the launch (Status: ok), but `am start` ended exit {code}"
    if launch.get("status"):
        return f"status {launch['status']}"
    return "`am start` printed no status"


def _not_known(launch: dict) -> bool:
    """A launch was sent and whether Android accepted it is not known (``accepted: null``)."""
    return "accepted" in launch and launch["accepted"] is None


def _launch_note(launch: dict) -> str:
    """What a line says of the launch beside its headline: nothing when it went well."""
    if _not_known(launch):
        return f"; {_launch_said(launch)}, so whether Android accepted the launch is not known"
    if launch.get("accepted") is False:
        return f"; the launch itself was not accepted: {_launch_said(launch)}"
    if launch.get("accepted") and (launch.get("output") or {}).get("returncode"):
        return f"; {_launch_said(launch)}"
    return ""


def _run_lines(record: app_run.RunRecord, answer: dict, build_id: str | None, lost: str | None):
    """The text answer: one line, the build's errors under a failed build, a next step on a crash."""
    tag = f"[{build_id}]" if build_id else f"(not cached: {lost})"
    stage, serial = answer["stage"], record.serial
    observation = answer["observation"] or {}
    crashes = observation.get("crashes") or []
    if crashes:
        line = f"Run: CRASHED at observe on {serial}: {_crash_line(crashes[0], len(crashes) - 1)}"
        line += _launch_note(answer["launch"])
        lines = [f"{line} {tag}"]
        if build_id:
            get_errors = cli.invocation("build_and_test.py", "--get-errors", build_id)
            lines.append(f"Next: `{get_errors}`")
        return lines
    if stage is None:
        return [
            f"Run: OK on {serial}: no Java (AndroidRuntime) crash of "
            f"{record.application_id}'s default-named process observed from just before the "
            f"launch to {_seconds(record.seconds)} after it; ANRs and native crashes were not "
            f"assessed {tag}"
        ]
    if stage == app_run.BUILD:
        build = record.builds[0]
        lines = [
            f"Run: FAILED at build ({len(build.errors)} errors, {len(build.warnings)} "
            f"warnings) {tag}"
        ]
        if build.errors:
            lines += ["", OutputFormatter.format_errors(build.errors, limit=BUILD_SUMMARY_CAP)]
        return lines
    if stage == app_run.INSTALL:
        return [f"Run: FAILED at install on {serial}: {record.install.reason} {tag}"]
    if stage == app_run.LAUNCH:
        launch = answer["launch"]
        why = launch["problem"] or _launch_said(launch)
        if not launch["problem"] and _not_known(launch):
            why += ", so whether Android accepted the launch is not known"
        return [f"Run: FAILED at launch on {serial}: {why} {tag}"]
    reasons = "; ".join(reason["text"] for reason in observation.get("reasons") or [])
    covered = observation.get("covered_after_launch")
    if not answer["launch"]["attempted"]:
        span = "nothing was launched"
    elif covered is not None:
        span = f"read from just before the launch to {_seconds(covered)} after it"
    else:
        span = "no read of the window after the launch"
    return [f"Run: UNKNOWN at observe on {serial}: {reasons or 'not decided'}; {span} {tag}"]


def _gradle_timed_out(
    seconds: int | None,
    variable: str,
    build_id: str | None,
    *,
    lost: str | None = None,
    details: dict | None = None,
) -> NoReturn:
    """The refusal for a Gradle run that timed out: a build's, a test run's, ``--run``'s build.

    ``--run`` caches the whole run, so its id can be None (``lost`` says why).
    """
    if build_id:
        kept = f"the partial log is cached as {build_id}"
        read = f"; read the partial log with `{_get_log(build_id)}`"
    else:
        kept = f"the partial log was not cached: {lost}"
        read = ""
    cli.fail(
        f"Gradle timed out after {seconds}s; {kept}",
        f"Raise {variable} or check the build for a stuck Gradle task{read}.",
        details=details,
    )


def _run(args: argparse.Namespace) -> int:
    """``--run``: the device, then the build, install, launch and window; one answer, one save."""
    # Before Gradle: no device is exit 3, several emulators and no --serial is 1.
    serial = resolve_run_device(args.serial)
    try:
        runner = BuildRunner(args.project, module=args.module, variant=args.variant)
    except ValueError as e:
        cli.fail(
            str(e),
            "Pass --project the Android project's root -- the directory that holds gradlew.",
        )
    try:
        boot = app_run.chosen_boot(serial)
    except dump_read.ReadRefusedError as e:
        cli.fail(str(e), e.remedy)
    seconds = app_run.OBSERVE_DEFAULT if args.observe is None else args.observe
    record = app_run.run_app(
        runner, serial, boot=boot, clean=args.clean, activity=args.activity, observe=seconds
    )
    answer = app_run.answer(record, error_cap=BUILD_JSON_CAP)
    build_id, lost = _save_run(record, answer)
    answer = {**answer, "build_id": build_id, "cache_error": lost}
    stage, status = app_run.decide(record)
    details = {key: value for key, value in answer.items() if key != "success"}

    stopped = record.stopped_by
    if stopped is not None:
        where, error = stopped
        gone = record.lost is not None
        crashes = answer["errors"][: len(record.crashes)]
        kept = (
            f"; a crash was read before that: {_crash_line(crashes[0], len(crashes) - 1)}"
            if crashes
            else ""
        )
        build = f"build {build_id}" if build_id else f"not cached: {lost}"
        said = (
            f"the device {serial} went during the run"
            if gone
            else f"adb failed during the run on {serial}"
        )
        remedy = (
            "Check the device is attached (`adb devices`), then run again."
            if gone
            else cli.describe(error)[1]
        )
        if crashes and build_id:
            get_errors = cli.invocation("build_and_test.py", "--get-errors", build_id)
            remedy = f"The crash is cached: `{get_errors}`. {remedy}"
        noted = _launch_note(answer["launch"])
        raise cli.Failure(
            f"{said} (stage {where}, {build}): {error}{noted}{kept}",
            remedy,
            details,
            exit_status=cli.exit_code_for(error),
        )
    if stage == app_run.BUILD and record.builds and record.builds[0].timed_out:
        _gradle_timed_out(
            record.builds[0].timeout_seconds,
            "ANDROID_EMU_BUILD_TIMEOUT",
            build_id,
            lost=lost,
            details=details,
        )
    if record.refusal is not None:
        refused = record.refusal.failure(build_id)
        raise cli.Failure(str(refused), refused.remedy, {**details, **refused.details})
    if stage == app_run.LAUNCH and record.install is None:
        build = f"build {build_id}" if build_id else f"not cached: {lost}"
        cli.fail(
            f"nothing was installed (stage launch, {build}): {record.launch_problem}",
            "Pass --activity a class of the app that was built, then run again.",
            details=details,
        )

    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        print("\n".join(_run_lines(record, answer, build_id, lost)))
    return status


def main(argv: list[str] | None = None) -> int:
    """Main entry point."""
    parser = cli.parser(
        description="Build and test Android Gradle projects with progressive disclosure",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Build (minimal output)
  python3 "$SKILL_DIR/scripts/build_and_test.py" --project /path/to/project

  # Build a module + variant, clean first
  python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --module :app --variant release --clean

  # Run tests (parses JUnit XML)
  python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --test --suite com.example.MyTest

  # Run instrumented tests on one device (connected<Variant>AndroidTest)
  python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --instrumented --serial emulator-5554

  # Build, install, launch on the one emulator, and watch 30s for a Java crash
  python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --module :app --run

  # Drill into a previous build
  python3 "$SKILL_DIR/scripts/build_and_test.py" --get-errors build-20251028-143052-1a2b3c4d
  python3 "$SKILL_DIR/scripts/build_and_test.py" --get-log build-20251028-143052-1a2b3c4d

  # List recent builds
  python3 "$SKILL_DIR/scripts/build_and_test.py" --list-builds
        """,
    )

    build_group = parser.add_argument_group("Build/Test Options")
    build_group.add_argument("--project", help="Path to the Android project directory")
    build_group.add_argument(
        "--module", "-p", help="Gradle module path to scope tasks (e.g., :app)"
    )
    build_group.add_argument("--variant", default="debug", help="Build variant (default: debug)")
    build_group.add_argument("--clean", action="store_true", help="Clean before building")
    mode = build_group.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="Run unit tests")
    mode.add_argument(
        "--instrumented",
        action="store_true",
        help="Run instrumented tests (connected<Variant>AndroidTest) on one device",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help=(
            "Build, install (-r -t) and launch the app (am start -W -S), then watch the crash "
            "buffer for a Java crash of its default-named process"
        ),
    )
    build_group.add_argument(
        "--suite",
        help=(
            "Test filter: Gradle's --tests for --test; the runner's class argument "
            "(a fully qualified test class) for --instrumented"
        ),
    )
    build_group.add_argument(
        "--serial",
        help=(
            "Device for --instrumented (default: the one attached device) or --run "
            "(default: the one ready emulator; a phone only by its serial)"
        ),
    )
    build_group.add_argument(
        "--activity",
        help=(
            "With --run: the activity to launch (.Main, a full class name, or "
            "<applicationId>/<class>); default: the launcher's"
        ),
    )
    build_group.add_argument(
        "--observe",
        metavar="SECONDS",
        type=_observe_seconds,
        help=(
            f"With --run: how long to watch after the launch, {app_run.OBSERVE_MIN} to "
            f"{app_run.OBSERVE_MAX} seconds (default: {app_run.OBSERVE_DEFAULT})"
        ),
    )

    disclosure_group = parser.add_argument_group("Progressive Disclosure Options")
    disclosure_group.add_argument(
        "--get-errors", metavar="BUILD_ID", help="Get error details from a cached build"
    )
    disclosure_group.add_argument(
        "--get-warnings", metavar="BUILD_ID", help="Get warning details from a cached build"
    )
    disclosure_group.add_argument(
        "--get-log", metavar="BUILD_ID", help="Get the full log from a cached build"
    )
    disclosure_group.add_argument(
        "--list-builds", action="store_true", help="List recent cached builds"
    )

    output_group = parser.add_argument_group("Output Options")
    output_group.add_argument("--verbose", action="store_true", help="Show detailed output")
    output_group.add_argument("--json", action="store_true", help="Output as JSON")

    args = parser.parse_args(argv)

    # Usage first: nothing is run, made or changed for a command line refused.
    run_only = [
        flag
        for flag, given in (
            ("--run", args.run),
            ("--activity", args.activity is not None),
            ("--observe", args.observe is not None),
        )
        if given
    ]
    disclosure = [
        flag
        for flag, given in (
            ("--get-errors", args.get_errors),
            ("--get-warnings", args.get_warnings),
            ("--get-log", args.get_log),
            ("--list-builds", args.list_builds),
        )
        if given
    ]
    # Given, not truthy: `--run --get-errors "$UNSET"` must not install and launch.
    asked_to_read = [
        flag
        for flag, value in (
            ("--get-errors", args.get_errors),
            ("--get-warnings", args.get_warnings),
            ("--get-log", args.get_log),
        )
        if value is not None
    ] + (["--list-builds"] if args.list_builds else [])
    if run_only and asked_to_read:
        parser.error(
            f"{run_only[0]} runs the app and {asked_to_read[0]} reads a cached build; "
            "pass one or the other"
        )
    if not args.run and run_only:
        parser.error(f"{run_only[0]} goes with --run; pass --run")
    if args.run and args.suite is not None:
        parser.error("--suite filters tests; --run launches the app and runs none")

    if disclosure:
        disclosure_exit = _handle_disclosure(args, BuildResultCache())
        if disclosure_exit is not None:
            return disclosure_exit

    if not args.project:
        parser.error("--project is required (or use --get-* / --list-builds)")
    if args.serial is not None and not (args.instrumented or args.run):
        parser.error("--serial selects the device for --instrumented or --run; pass one of them")

    if args.run:
        with adb_exec.transport_scope():
            return _run(args)

    cache = BuildResultCache()

    try:
        runner = BuildRunner(args.project, module=args.module, variant=args.variant)
    except ValueError as e:
        # A project that is not one (no directory, no gradlew). Reported by
        # common.cli: this printed prose to stderr and returned 1, leaving a
        # --json caller an empty stdout.
        cli.fail(
            str(e),
            "Pass --project the Android project's root -- the directory that holds gradlew.",
        )

    if args.instrumented:
        # Before Gradle: no device is exit 3, several and no --serial is 1, and
        # a connected task is never started without the one it will run on.
        serial = resolve_one_device(args.serial)
        result = runner.instrumented_test(serial, clean=args.clean, suite=args.suite)
    elif args.test:
        result = runner.test(clean=args.clean, suite=args.suite)
    else:
        result = runner.build(clean=args.clean)

    build_id = cache.save(
        success=result.success,
        stdout=result.stdout,
        stderr=result.stderr,
        errors=result.errors,
        warnings=result.warnings,
        failed_tasks=result.failed_tasks,
        test_results=result.test_results,
        variant=result.variant,
        module=result.module,
        tasks=result.tasks,
        duration=result.duration,
        serial=result.serial,
    )

    if result.timed_out:
        if args.instrumented:
            timeout_variable = "ANDROID_EMU_INSTRUMENTED_TEST_TIMEOUT"
        elif args.test:
            timeout_variable = "ANDROID_EMU_TEST_TIMEOUT"
        else:
            timeout_variable = "ANDROID_EMU_BUILD_TIMEOUT"
        _gradle_timed_out(result.timeout_seconds, timeout_variable, build_id)

    if result.rerun_unsupported:
        # --rerun (Gradle 7.6+) is what makes "this run's results" true; an
        # older Gradle rejects it before any test runs. Said plainly rather
        # than as a bare "Build: FAILED".
        cli.fail(
            "Gradle 7.6+ is required to run tests (the --rerun option); "
            "this project's wrapper is older",
            "Upgrade the wrapper (`./gradlew wrapper --gradle-version <7.6 or later>`), "
            f"or run {result.tasks[0]} yourself with ./gradlew; the Gradle log: "
            f"`{_get_log(build_id)}`.",
        )

    missing = result.missing_device
    if missing is not None:
        # Resolved before Gradle started, gone when AGP looked: a device error
        # (exit 3), not a failing build.
        remedy = (
            "Check the device is attached (`adb devices`) and rerun; the Gradle log: "
            f"`{_get_log(build_id)}`."
        )
        raise DeviceNotFoundError(
            f"Device {missing!r} was not found when Gradle ran {result.tasks[0]}: AGP said "
            f"\"Connected device with serial '{missing}' not found!\" (build {build_id})",
            remedy=remedy,
        )

    if result.no_test_results or result.unloaded_test_classes or result.aggregate_variants:
        _refuse_no_results(args, result, build_id)

    _emit_result(args, result, build_id)
    return 0 if result.success else 1


if __name__ == "__main__":
    cli.run(main)
