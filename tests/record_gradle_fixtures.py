#!/usr/bin/env python3
"""Record verbatim Gradle output into tests/fixtures/recorded/gradle-<version>/.

Companion to ``record_fixtures.py`` (which records adb output). Same rule:
**parser tests consume these files; they never inline Gradle output as a string
literal.**

Gradle failure text is the thing the skill most needs to parse and currently
does not — ``gradle/results.py`` defines ``_BUILD_FAILED_RE`` and never uses it,
so a configuration or task-lookup failure is reported as
``Build: FAILED (0 errors, 0 warnings)`` with no diagnostic at all.

Most fixtures come from two checked-in scaffolds, neither of which needs AGP or
an Android SDK:

* ``tests/fixtures/scaffold/flavored`` — task names that mimic AGP's
  ``buildType x productFlavor`` camelCase (``assembleProStagingDebug``). The
  failures recorded from it come from Gradle's own task lookup and error
  reporting, so plain Gradle reproduces them exactly.
* ``tests/fixtures/scaffold/compile`` — one subproject per compiler diagnostic,
  because AGP only *runs* kotlinc and javac; the diagnostic text belongs to the
  compilers. Recording these found that the shape ``gradle/results.py`` parses
  is Kotlin 1.x's (``e: /path.kt: (10, 5): message``) while K2 emits
  ``e: file:///path.kt:10:5 Message.`` — so a Kotlin error has parsed to no
  location at all since Kotlin 2.0.

Usage
-----
    python tests/record_gradle_fixtures.py --list
    python tests/record_gradle_fixtures.py
    python tests/record_gradle_fixtures.py --gradle /path/to/gradle
    python tests/record_gradle_fixtures.py --gradle /path/to/gradle-7.5.1 \
        --only gradle_rerun_unknown_option

Room schema fixtures
--------------------
The ``room_schema_*`` fixtures are the JSON Room's compiler EXPORTS
(``model_inspector.py --schema`` reads it), from
``tests/fixtures/scaffold/room``: an Android library with the Room Gradle
plugin's ``schemaDirectory`` set, built as far as ``:db:kspDebugKotlin`` -- AGP,
so ANDROID_HOME must be set, but nothing is installed or run and no device is
involved::

    ANDROID_HOME=~/Library/Android/sdk python tests/record_gradle_fixtures.py \
        --only room_schema_export_v1 --only room_schema_export_v2

``--only`` records the named fixtures and merges them into that Gradle
version's existing manifest instead of replacing it. A fixture with
``gradle_below`` set is about an OLDER Gradle's answer; a full recording skips
it unless the Gradle being run is older than that version.

APK output fixtures
-------------------
The ``assemble_*`` fixtures build the compose scaffold's APK (AGP, so
ANDROID_HOME must be set; no device) and record what ``build_and_test --run``
reads to find the APK a build produced: ``output-metadata.json`` and the listing
of ``app/build/outputs/apk`` -- for the plain debug variant, two product
flavors, ABI splits, an unchanged rerun, and a release build in a copy that
already holds a debug APK::

    ANDROID_HOME=~/Library/Android/sdk python tests/record_gradle_fixtures.py \
        --only assemble_debug --only assemble_debug_rerun

Each entry recorded from an Android scaffold carries the AGP version that
scaffold's build script applies (``agp_version``).

Connected (instrumented) fixtures
---------------------------------
The ``connected_android_test_*`` fixtures run ``connectedDebugAndroidTest`` in
a fresh copy of ``tests/fixtures/scaffold/compose`` (AGP, so ANDROID_HOME must
be set) and need a running emulator, named with ``--serial``::

    ANDROID_HOME=~/Library/Android/sdk python tests/record_gradle_fixtures.py \
        --serial emulator-5554 --only connected_android_test_success

The serial reaches Gradle as ``ANDROID_SERIAL`` in the child's environment,
set here rather than inherited from the shell, and anything that is not an
``emulator-NNNN`` is refused: with several devices attached a connected task
without ANDROID_SERIAL runs on EVERY one of them -- a plugged-in phone
included -- and uninstalls the APKs from each when it finishes.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCAFFOLDS = Path(__file__).resolve().parent / "fixtures" / "scaffold"
FLAVORED = SCAFFOLDS / "flavored"
COMPILE = SCAFFOLDS / "compile"
WHERE_BLOCK = SCAFFOLDS / "where-block"
COMPOSE = SCAFFOLDS / "compose"
ROOM = SCAFFOLDS / "room"
ALL_SCAFFOLDS = (FLAVORED, COMPILE, WHERE_BLOCK, COMPOSE, ROOM)
# The scaffolds that apply an Android Gradle plugin, which needs the SDK.
AGP_SCAFFOLDS = (COMPOSE, ROOM)
RECORDED_ROOT = Path(__file__).resolve().parent / "fixtures" / "recorded"

GRADLE_TIMEOUT = 300
# A connected run in a fresh copy compiles the Compose app and its test APK,
# installs both and runs instrumentation: minutes, not seconds.
CONNECTED_TIMEOUT = 1800

# ``GradleFixture.android_serial`` value meaning "the emulator named by
# --serial". Any other value is passed to Gradle verbatim.
SERIAL_FROM_ARGS = "<--serial>"

_INSTRUMENTED_CLASS_ARG = "-Pandroid.testInstrumentationRunnerArguments.class="
_INSTRUMENTED_PACKAGE = "com.example.composefixture"
# Which of the room scaffold's two database sources is compiled (db/build.gradle).
_ROOM_SCHEMA_VERSION_ARG = "-ProomSchemaVersion="
# Runs Room's compiler, and with it the Room Gradle plugin's copyRoomSchemas.
# It stops at generated sources: nothing is packaged, installed or run.
_ROOM_EXPORT_TASK = ":db:kspDebugKotlin"
# Two product flavors in one dimension, appended to a copy of the compose
# scaffold's app/build.gradle. The flavored/ scaffold applies no Android plugin
# (its task names only mimic AGP's), so it cannot host androidTest; this is
# real AGP declaring a real flavored variant.
_FLAVORS = """
android {
    flavorDimensions 'tier'
    productFlavors {
        free { dimension 'tier' }
        pro { dimension 'tier' }
    }
}
"""
# Builds the APK and nothing else: no device, no install.
_ASSEMBLE_DEBUG = ":app:assembleDebug"
_ASSEMBLE_RELEASE = ":app:assembleRelease"
_APK_OUTPUTS = "app/build/outputs/apk"
# What build_and_test runs with no --module: the task in every project that has it.
_ASSEMBLE_DEBUG_ANYWHERE = "assembleDebug"
# The question build_and_test puts into the build's own invocation, so the log
# that names the packaging task also says where the module builds.
_BUILD_DIR_QUESTION = [":app:properties", "--property", "buildDir"]
# A module's build directory put somewhere else, appended to a copy's
# app/build.gradle.
_MOVED_BUILD_DIR = "\nlayout.buildDirectory = file('out')\n"
# Gradle prints a project's description after its name in the banner above a
# report, so above the answer to the build-directory question too.
_DESCRIBED = "\ndescription = 'The scaffold application'\n"
# A listener that prints when the build finishes, appended to a copy's
# settings.gradle: what an init script such as GitHub's setup-gradle does
# (it printed `gradle/actions: Writing build results to ...` in the emulator
# lane). In a rerun the question's task is the last, so its line follows the
# answer.
_BUILD_FINISHED_LINE = "build-finished listener: the build is over"
_BUILD_FINISHED = f"\ngradle.buildFinished {{ println('{_BUILD_FINISHED_LINE}') }}\n"
# Two of the options Android Studio injects, as project properties: each moves
# a variant's APK without moving the build directory. The location is read
# against the module's directory, so this one is beside app/, outside its
# build directory.
_APK_LOCATION_ARG = "-Pandroid.injected.apk.location="
_BUILD_ABI_ARG = "-Pandroid.injected.build.abi="
_APK_ELSEWHERE = f"{_APK_LOCATION_ARG}../apk-elsewhere"
_BUILD_FOR_ABI = f"{_BUILD_ABI_ARG}x86_64"
# What a located build's snapshot holds: AGP's pointer to each variant's
# output-metadata.json, and every place the three builds above put an APK. The
# same globs for every build, so a place a build left empty shows as absent.
_APK_SNAPSHOT = (
    "app/*/intermediates/apk_ide_redirect_file/**/*",
    "app/*/intermediates/apk/**/*",
    "app/*/outputs/apk/**/*",
    "apk-elsewhere/**/*",
)
_REDIRECT_TASK = "> Task :app:createDebugApkListingFileRedirect"
# ABI splits, appended to a copy of the compose scaffold's app/build.gradle:
# one APK per listed ABI instead of one for all, described by one
# output-metadata.json. The scaffold's own code is all Kotlin; its one native
# library, libandroidx.graphics.path.so, comes from a Compose dependency, and the
# build log names it.
_ABI_SPLITS = """
android {
    splits {
        abi {
            enable true
            reset()
            include 'arm64-v8a', 'x86_64'
            universalApk false
        }
    }
}
"""

# What a fixture's ``args`` may contain, enumerated rather than screened.
# Gradle expands camelCase abbreviations (``cDAT`` is connectedDebugAndroidTest)
# and resolves miscased names, so no pattern over task names can say which ones
# reach a device; a closed list can. _args_refusal() refuses, quoting it, any
# element not listed here, before Gradle runs at all. A new fixture adds its
# task here, fully spelled, exactly as it appears in args.
#
# Some entries are deliberately not real tasks -- a missing variant, an
# ambiguous abbreviation, a miscased name -- because Gradle's answer to them is
# the recording. They run against the flavored scaffold, which applies no
# Android plugin and so has no task that can reach a device.
KNOWN_TASKS = frozenset(
    {
        ":app:assembleNoSuchVariantAtAll",
        ":app:assembleProstaging",
        ":app:assembleProstagingdebug",
        ":app:assembleProStagingDebug",
        ":kotlin-error:compileKotlin",
        ":kotlin-warning:compileKotlin",
        ":java-error:compileJava",
        ":java-warning:compileJava",
        ":junit-error:test",
        "help",
        ":app:testProStagingDebugUnitTest",
        ":app:properties",
        ":nope:properties",
        ":app:connectedDebugAndroidTest",
        ":app:connectedProDebugAndroidTest",
        _ROOM_EXPORT_TASK,
        _ASSEMBLE_DEBUG,
        _ASSEMBLE_RELEASE,
        _ASSEMBLE_DEBUG_ANYWHERE,
    }
)
# The known tasks that install on or run against a device: a fixture running
# one MUST pin ANDROID_SERIAL.
DEVICE_TASKS = frozenset({":app:connectedDebugAndroidTest", ":app:connectedProDebugAndroidTest"})
# Flags taking no value, and flags whose NEXT element is their value. The
# recorder's own --console=plain and --rerun-tasks are added by _run(), not
# taken from args.
KNOWN_FLAGS = frozenset({"-q", "--rerun"})
KNOWN_VALUE_FLAGS = frozenset({"--property"})
# -P project properties, by the text up to and including '='. A property cannot
# select a task, but "-P..." would also admit AGP's injected options, some of
# which change what a device run does, so these are enumerated too.
# The two injected options listed only move where an assemble task writes its
# APK.
KNOWN_PROPERTY_PREFIXES = (
    _INSTRUMENTED_CLASS_ARG,
    _ROOM_SCHEMA_VERSION_ARG,
    _APK_LOCATION_ARG,
    _BUILD_ABI_ARG,
)
assert DEVICE_TASKS <= KNOWN_TASKS


@dataclass(frozen=True)
class GradleFixture:
    """One recorded Gradle invocation.

    Attributes:
        name: Basename written under ``recorded/gradle-<version>/``.
        args: Arguments after ``gradle --console=plain``.
        description: What a parser test uses this for.
        catches: Defect IDs this fixture would have caught.
        scaffold: Project to run in. Defaults to the flavored scaffold.
        rerun: Pass ``--rerun-tasks``. Mandatory for anything whose point is
            compiler output: an UP-TO-DATE task recompiles nothing and so
            prints no diagnostic, and a fixture recorded from that run would
            be an empty file that looks like a clean build.
        artifact: Optional path, relative to ``scaffold``, of a file the build
            *produces*. When set, that file is recorded instead of the build
            log. Needed because the JUnit XML a results parser consumes is
            written to disk by the test runner and never printed, so no amount
            of capturing stdout can reach it.
        requires_in_log: Text that must appear in the build output for the
            capture to count. For an artifact fixture this is the proof the
            producing task actually ran: without it, a build that failed during
            configuration leaves the PREVIOUS run's file on disk and the
            recorder would happily publish it as this run's output.
        ext: Extension for the recorded file. ``xml`` for produced artifacts.
        gradle_below: Only a Gradle older than this version produces the
            output this fixture is about (``"7.6"`` for an option 7.6 added).
            Skipped by a recording made with a newer Gradle.
        settings_append: Text appended to ``settings.gradle`` before the run.
            When set (or ``make_dirs`` is), the run happens in a throwaway COPY
            of the scaffold -- the checked-in scaffold is never edited -- and
            the copy's path is scrubbed to ``/scaffold`` like the scaffold's.
        make_dirs: Directories, relative to the copy, created before the run.
        app_build_append: Text appended to the copy's ``app/build.gradle``
            before the run (a fresh copy is implied) -- for a variant layout,
            such as product flavors, that only a build script can declare.
        prime: Run the same invocation once first, in the same copy, and
            record the SECOND run: what an identical rerun prints (is the
            task UP-TO-DATE?). The first run must exit as ``expect_success``
            says, so a primed recording cannot hide a broken first build.
        earlier_runs: Invocations (each the arguments after ``gradle
            --console=plain``) run first, in order, in the same throwaway copy
            (one is implied); each must exit 0. For a file a project only
            holds because of its history: Room writes one schema per database
            version, each by the build of its day, so version 2 beside
            version 1 takes two builds. The log recorded is the last run's.
        fresh_copy: Run in a throwaway copy even with no settings edit, so
            nothing a previous build left in the scaffold (a results file, an
            up-to-date task) can stand in for this run's output.
        android_serial: ``ANDROID_SERIAL`` for the run, set in the child's
            environment. ``SERIAL_FROM_ARGS`` takes the recorder's ``--serial``
            (refused unless an ``emulator-NNNN``); any other value is used
            verbatim. Mandatory for a task that reaches a device.
        timeout: Seconds before the run is killed.
        expect_success: When not None, the exit status the run must have for
            the capture to count -- a "passing" run that failed because the
            emulator went away is not a recording of a passing run.
        results_glob: Glob, relative to the copy, for the file the run wrote
            (the JUnit XML, an exported schema). Deliberately a search, not a
            path: where the build writes it is part of what is being recorded.
            Exactly one match is required; it is recorded as
            ``results_fixture``, under its own extension, and its relative
            path goes into the manifest as ``results_path``.
        results_fixture: Name the ``results_glob`` match is recorded under.
        results_description: The manifest's description of that file. Defaults
            to the JUnit XML's.
        tree_root: Directory, relative to the copy, whose listing is recorded
            as ``tree_fixture`` so the output layout is ground truth too.
        tree_fixture: Name the ``tree_root`` listing is recorded under.
        tree_description: The manifest's description of that listing. Defaults
            to one naming AGP as what laid the directory out.
        snapshot_globs: Globs, relative to the copy, for what the run left
            on disk. Every file they match is recorded in one JSON object as
            ``snapshot_fixture``, keyed by its path relative to the copy: the
            text of a ``.json`` or ``.txt`` file, null for any other (an APK
            is recorded by name, not by bytes). At least one file must match.
        snapshot_fixture: Name the snapshot is recorded under.
        snapshot_description: The manifest's description of the snapshot.
        unchanged_glob: Glob, relative to the copy, for one file that exists
            before the recorded run (made by ``prime`` or ``earlier_runs``).
            Whether the recorded run left its bytes and its modification time
            as they were, and whether that time is older than the run's start,
            go into the manifest as ``unchanged_by_run``: how an output Gradle
            reused differs from one it wrote, measured rather than assumed.
    """

    name: str
    args: list[str]
    description: str
    catches: tuple[str, ...] = ()
    scaffold: Path = FLAVORED
    rerun: bool = False
    artifact: str | None = None
    requires_in_log: str | None = None
    ext: str = "txt"
    gradle_below: str | None = None
    settings_append: str | None = None
    make_dirs: tuple[str, ...] = ()
    app_build_append: str | None = None
    prime: bool = False
    earlier_runs: tuple[tuple[str, ...], ...] = ()
    fresh_copy: bool = False
    android_serial: str | None = None
    timeout: int = GRADLE_TIMEOUT
    expect_success: bool | None = None
    results_glob: str | None = None
    results_fixture: str | None = None
    results_description: str | None = None
    tree_root: str | None = None
    tree_fixture: str | None = None
    tree_description: str | None = None
    snapshot_globs: tuple[str, ...] = ()
    snapshot_fixture: str | None = None
    snapshot_description: str | None = None
    unchanged_glob: str | None = None


# build_and_test asks Gradle where a --module lives instead of reading the
# settings script (a scanner lost to Groovy/Kotlin syntax four rounds running).
# These record the one question it asks, as the builder asks it (``-q``), in
# every shape the answer comes in.
_PROJECT_DIR_QUERY = ["-q", ":app:properties", "--property", "projectDir"]

FIXTURES: list[GradleFixture] = [
    GradleFixture(
        name="gradle_task_not_found",
        args=[":app:assembleNoSuchVariantAtAll"],
        description=(
            "A task that genuinely does not exist. Produces Gradle's "
            "'FAILURE: Build failed with an exception.' / '* What went wrong:' "
            "block. Nothing in gradle/results.py parses this, so the skill "
            "reports 'Build: FAILED (0 errors, 0 warnings)' with no diagnostic."
        ),
        catches=("A6",),
    ),
    GradleFixture(
        name="gradle_task_ambiguous",
        args=[":app:assembleProstaging"],
        description=(
            "An abbreviated task name matching more than one task. Gradle lists "
            "the candidates in the '* What went wrong:' block — exactly the "
            "detail an agent needs and currently never sees."
        ),
        catches=("A6",),
    ),
    GradleFixture(
        name="gradle_miscased_variant_resolves",
        args=[":app:assembleProstagingdebug"],
        description=(
            "Evidence that S2 is NOT build-breaking. str.capitalize() turns "
            "'proStagingDebug' into 'Prostagingdebug', but Gradle's name "
            "abbreviation matching is case-insensitive and resolves it to "
            "assembleProStagingDebug. BUILD SUCCESSFUL, no deprecation warning. "
            "The generated name is still wrong and should be fixed, but it does "
            "not fail the build."
        ),
        catches=("S2",),
    ),
    GradleFixture(
        name="gradle_build_successful",
        args=[":app:assembleProStagingDebug"],
        description="Baseline success output, for asserting the parser does not cry wolf.",
    ),
    GradleFixture(
        name="gradle_kotlin_compile_error",
        args=[":kotlin-error:compileKotlin"],
        scaffold=COMPILE,
        rerun=True,
        description=(
            "A real Kotlin compile error, and the reason this fixture had to "
            "exist. K2 prints "
            "`e: file:///abs/path/Broken.kt:5:13 Unresolved reference 'x'.` — a "
            "file:// URI, colon-separated line:column, no parentheses, no colon "
            "before the message, and a trailing full stop. results.py's "
            "_split_kotlin_body matches Kotlin 1.x's "
            "`e: /path.kt: (5, 13): unresolved reference: x` instead, so on any "
            "Kotlin 2.x build the error is reported with file, line and column "
            "all None. Note too that the `> Task ... FAILED` marker and the "
            "`e:` line both appear, so one mistake yields two errors."
        ),
    ),
    GradleFixture(
        name="gradle_kotlin_compile_warning",
        args=[":kotlin-warning:compileKotlin"],
        scaffold=COMPILE,
        rerun=True,
        description=(
            "A real Kotlin warning, in the same K2 shape as the error: "
            "`w: file:///abs/path.kt:7:21 'fun retired(): Int' is deprecated. …`. "
            "Recorded separately from the error because a compiler that has "
            "errored stops reporting warnings — measured: a module holding both "
            "prints only the error — so 'errors and warnings in one log' is not "
            "a shape either compiler produces from one module. This capture also "
            "carries the Kotlin Gradle plugin's own multi-line `w:` block, whose "
            "body is prose rather than a location and whose continuation lines "
            "carry no `w:` prefix at all."
        ),
    ),
    GradleFixture(
        name="gradle_javac_compile_error",
        args=[":java-error:compileJava"],
        scaffold=COMPILE,
        rerun=True,
        description=(
            "A real javac error. The `path.java:LINE: error: message` shape is "
            "the one thing the hand-written sample got right, but it omits "
            "everything around it: the source line and caret, the indented "
            "`symbol:`/`location:` continuation lines, a trailing `N errors` "
            "count, one mistake reported TWICE by javac itself, and then the "
            "whole block repeated a third and fourth time — indented by two "
            "spaces — inside Gradle's `* What went wrong:` section. "
            "_JAVAC_ERROR_RE's `[^:]+` file group matches leading spaces, so it "
            "re-matches the indented copies and one missing type is counted "
            "four times."
        ),
    ),
    GradleFixture(
        name="gradle_javac_compile_warning",
        args=[":java-warning:compileJava"],
        scaffold=COMPILE,
        rerun=True,
        description=(
            "A real javac warning: "
            "`path.java:6: warning: [deprecation] retired() in Retired has been "
            "deprecated`, followed by the source line, a caret and `1 warning`. "
            "The `[deprecation]` lint-category tag rides inside the message, "
            "which no hand-written sample had. Requires `-Xlint:deprecation` and "
            "a caller in a different class — javac says nothing when a class "
            "deprecates and calls its own method."
        ),
    ),
    GradleFixture(
        name="gradle_junit_error_ignorefailures",
        requires_in_log="> Task :junit-error:test",
        args=[":junit-error:test"],
        scaffold=COMPILE,
        rerun=True,
        description=(
            "A test run with three failing tests, one skipped and one passing, "
            "under `test { ignoreFailures = true }`. The log says "
            "'5 tests completed, 3 failed, 1 skipped' and then "
            "**BUILD SUCCESSFUL**, and "
            "gradle exits 0. That pairing is the fixture's point: a caller that "
            "reads the exit status, or greps for 'BUILD FAILED', concludes the "
            "suite passed. Only the JUnit XML (junit_xml_error_case.xml, "
            "recorded from the same run) carries the truth."
        ),
        catches=("X7", "D2"),
    ),
    GradleFixture(
        name="junit_xml_error_case",
        requires_in_log="> Task :junit-error:test",
        args=[":junit-error:test"],
        scaffold=COMPILE,
        rerun=True,
        artifact="junit-error/build/test-results/test/TEST-com.example.BeforeThrowsTest.xml",
        ext="xml",
        description=(
            "The JUnit XML for a class whose @Before throws — the real thing, "
            "which no test in this repo had. Measured shape, and it contradicts "
            'the obvious guess: the suite carries failures="2" errors="0" and '
            'each testcase holds a <failure type="java.lang.IllegalStateException"> '
            "element. There is no <error> element, even though the exception came "
            "from setup rather than from an assertion, so a parser keying on "
            "<error> to find setup failures finds none. Both testcases are still "
            "listed by name although neither body ran, and each carries the same "
            "stack trace rooted at setUp. hostname/timestamp/time are normalised "
            "by the recorder (see _scrub): Gradle writes the recording machine's "
            "hostname into every testsuite element."
        ),
        catches=("X7", "D2"),
    ),
    GradleFixture(
        name="junit_xml_passing_case",
        requires_in_log="> Task :junit-error:test",
        args=[":junit-error:test"],
        scaffold=COMPILE,
        rerun=True,
        artifact="junit-error/build/test-results/test/TEST-com.example.PassingTest.xml",
        ext="xml",
        description=(
            'The green half of the same run: tests="1" skipped="0" '
            'failures="0" errors="0" and a bare self-closing <testcase>. '
            "Recorded because a parser that reports everything as failed and a "
            "parser that reports nothing at all look identical against a corpus "
            "in which everything failed. Also the second document that "
            "aggregate_test_results merges."
        ),
        catches=("X7", "D2"),
    ),
    GradleFixture(
        name="junit_xml_skipped_case",
        requires_in_log="> Task :junit-error:test",
        args=[":junit-error:test"],
        scaffold=COMPILE,
        rerun=True,
        artifact="junit-error/build/test-results/test/TEST-com.example.SkippedAndErrorTest.xml",
        ext="xml",
        description=(
            "A real <skipped/> child, from an @Ignore'd test -- the only way a "
            "Gradle report gets one, and parse_junit_xml counts them. The suite "
            'reads tests="2" skipped="1" failures="1" errors="0". '
            "The second method exists to answer the obvious question about the "
            "<error> element and settles it: it throws an "
            "UnsupportedOperationException, which is NOT an AssertionError, and "
            'Gradle still writes <failure type="...">. Taken with '
            "junit_xml_error_case (an exception from @Before, also <failure>), "
            "no route tried here makes Gradle's writer emit <error> at all."
        ),
        catches=("X7", "D2"),
    ),
    GradleFixture(
        name="gradle_where_block",
        args=["help"],
        scaffold=WHERE_BLOCK,
        description=(
            "A configuration-time failure, which is the only Gradle failure "
            "shape that reports a LOCATION. `implementaion` (a typo for "
            "`implementation`) makes Gradle emit a `* Where:` section naming the "
            "build file and the line number, above the usual `* What went "
            "wrong:` block. Every other recorded failure here has no `* Where:` "
            "at all, so a parser that only knows the `* What went wrong:` shape "
            "throws away the file and line on precisely the failures that have "
            "one."
        ),
        catches=("D8",),
    ),
    GradleFixture(
        name="gradle_rerun_unknown_option",
        args=[":app:testProStagingDebugUnitTest", "--rerun"],
        requires_in_log="Unknown command-line option '--rerun'",
        gradle_below="7.6",
        description=(
            "Gradle older than 7.6 asked for a task's --rerun, which build_and_test "
            "passes to every test task so that an UP-TO-DATE task cannot leave "
            "an older run's reports to be read as this run's (N6). The option "
            "arrived in 7.6; before it Gradle stops in the '* What went wrong:' "
            "block with 'Problem configuring task ... from command line.' and "
            "'> Unknown command-line option '--rerun'.', exit 1. Recorded so the "
            "skill can say why, instead of a bare Build: FAILED."
        ),
        catches=("N6",),
    ),
    GradleFixture(
        name="gradle_properties_project_dir",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        description=(
            "The module-directory question build_and_test asks for --module, against "
            "a settings script with no projectDir override. Even under -q Gradle "
            "prints a dashed `Project ':app'` banner first, then exactly one "
            "`projectDir: <absolute path>` line -- the conventional app/ directory."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_project_dir_remapped",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        settings_append="project(':app').projectDir = file('mobile')\n",
        make_dirs=("mobile",),
        description=(
            "The same question on a copy of the scaffold whose settings.gradle ends "
            "with `project(':app').projectDir = file('mobile')` and has a mobile/ "
            "directory. Gradle answers mobile/: the directory the test task writes "
            "its reports under, and so the one cleanup and collection must use."
        ),
        catches=("W5-G",),
    ),
    # The four settings constructs the PR #41 review used to defeat the static
    # scanner, each appended to a copy of the scaffold. Gradle's answer is the
    # ground truth a scanner kept getting wrong.
    GradleFixture(
        name="gradle_properties_slashy_dead_branch",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        settings_append=(
            "if (false) {\n"
            "    def ignored = /}/\n"
            "    project(':app').projectDir = file('mobile')\n"
            "}\n"
        ),
        make_dirs=("mobile",),
        description=(
            "A remap inside `if (false) { ... }` behind a slashy string `/}/` that "
            "desynchronised the scanner's brace depth. Never executed: Gradle "
            "answers app/."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_unbraced_dead_branch",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        settings_append="if (false)\n    project(':app').projectDir = file('mobile')\n",
        make_dirs=("mobile",),
        description=(
            "A remap as the unbraced body of `if (false)`: at brace depth zero, "
            "yet never executed. Gradle answers app/."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_interpolated_module",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        settings_append='def name = \'app\'\nproject(":$name").projectDir = file("mobile")\n',
        make_dirs=("mobile",),
        description=(
            'A remap whose module path is a GString, `project(":$name")` with '
            "name = 'app'. The scanner stored ':$name' and kept app/; Gradle "
            "answers mobile/."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_set_project_dir",
        args=_PROJECT_DIR_QUERY,
        requires_in_log="projectDir: ",
        settings_append="project(':app').setProjectDir(file('mobile'))\n",
        make_dirs=("mobile",),
        description=(
            "A remap through the setter, `setProjectDir(...)`, which has no "
            "`projectDir` token for a scanner to find. Gradle answers mobile/."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_unknown_project",
        args=["-q", ":nope:properties", "--property", "projectDir"],
        requires_in_log="not found in root project",
        description=(
            "The question asked about a module the build does not have: exit 1 and "
            "a '* What went wrong:' block, no projectDir line. The wording differs "
            'by version -- 8.13 says "Cannot locate tasks that match '
            "':nope:properties' as project 'nope' not found in root project ...\", "
            "7.5.1 says \"Project 'nope' not found in root project ...\"."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="gradle_properties_no_such_property",
        args=["-q", ":app:properties", "--property", "noSuchPropertyAnywhere"],
        requires_in_log="noSuchPropertyAnywhere: null",
        description=(
            "A property filter that matches nothing still exits 0, prints the "
            "banner and `noSuchPropertyAnywhere: null` -- an honest successful "
            "answer with no projectDir line in it, which the builder must refuse "
            "rather than fall back to a guessed directory."
        ),
        catches=("W5-G",),
    ),
    GradleFixture(
        name="connected_android_test_success",
        args=[
            ":app:connectedDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.PassingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        fresh_copy=True,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=True,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        results_glob="app/build/**/TEST-*.xml",
        results_fixture="junit_xml_instrumented_passing",
        tree_root="app/build/outputs/androidTest-results",
        tree_fixture="instrumented_results_tree",
        description=(
            "connectedDebugAndroidTest on one emulator, filtered by the AGP "
            "runner argument to the one-test passing class. The console output "
            "of a green instrumented run, from a cold build of the scaffold."
        ),
    ),
    GradleFixture(
        name="connected_android_test_failure",
        args=[
            ":app:connectedDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.FailingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        fresh_copy=True,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=False,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        results_glob="app/build/**/TEST-*.xml",
        results_fixture="junit_xml_instrumented_failing",
        description=(
            "connectedDebugAndroidTest filtered to the mixed class: one test "
            'passes, one calls fail("recorded failure"). The console output '
            "of a red instrumented run."
        ),
    ),
    GradleFixture(
        name="connected_android_test_no_device",
        args=[
            ":app:connectedDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.PassingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        fresh_copy=True,
        android_serial="no-such-serial-xyz",
        timeout=CONNECTED_TIMEOUT,
        expect_success=False,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        description=(
            "The same task with ANDROID_SERIAL naming a device that does not "
            "exist: what an agent sees when the emulator it asked for is gone. "
            "Needs no emulator."
        ),
    ),
    GradleFixture(
        name="connected_android_test_no_match",
        args=[
            ":app:connectedDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.NoSuchTest",
        ],
        scaffold=COMPOSE,
        fresh_copy=True,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=False,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        results_glob="app/build/**/TEST-*.xml",
        results_fixture="junit_xml_instrumented_no_match",
        tree_root="app/build/outputs/androidTest-results",
        tree_fixture="instrumented_no_match_tree",
        description=(
            "connectedDebugAndroidTest with the runner's class filter naming a "
            "class that does not exist: what AGP prints, exits with and leaves "
            "under androidTest-results when the filter matches no test -- the "
            "instrumented shape of 'no test results'. Measured: not an empty "
            "suite and not a missing report. The runner reports ONE failing "
            "test, '<class>.initializationError', whose failure is "
            "\"Failed loading specified test class '<class>'\", Gradle exits 1, "
            "and the XML holds that one testcase."
        ),
    ),
    GradleFixture(
        name="connected_android_test_repeat",
        args=[
            ":app:connectedDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.PassingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        prime=True,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=True,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        description=(
            "The passing run, run twice in one copy with nothing changed and "
            "no --rerun; this is the second run. Whether its task line says "
            "UP-TO-DATE is the measurement build_and_test's --rerun rests on."
        ),
    ),
    GradleFixture(
        name="connected_android_test_rerun",
        args=[
            ":app:connectedDebugAndroidTest",
            "--rerun",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.PassingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        prime=True,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=True,
        requires_in_log="> Task :app:connectedDebugAndroidTest",
        description=(
            "The argv build_and_test --instrumented sends -- the task, --rerun "
            "bound to it, then the runner's class filter -- run twice in one "
            "copy; this is the second run. Gradle accepts --rerun on the "
            "connected task and the tests run again."
        ),
    ),
    GradleFixture(
        name="connected_android_test_flavored",
        args=[
            ":app:connectedProDebugAndroidTest",
            f"{_INSTRUMENTED_CLASS_ARG}{_INSTRUMENTED_PACKAGE}.PassingInstrumentedTest",
        ],
        scaffold=COMPOSE,
        app_build_append=_FLAVORS,
        android_serial=SERIAL_FROM_ARGS,
        timeout=CONNECTED_TIMEOUT,
        expect_success=True,
        requires_in_log="> Task :app:connectedProDebugAndroidTest",
        results_glob="app/build/**/TEST-*.xml",
        results_fixture="junit_xml_instrumented_flavored",
        tree_root="app/build/outputs/androidTest-results",
        tree_fixture="instrumented_flavored_results_tree",
        description=(
            "The passing class through a FLAVORED variant's connected task "
            "(proDebug: product flavor 'pro' of dimension 'tier', build type "
            "debug), in a copy of the compose scaffold with two flavors "
            "appended to app/build.gradle. Where AGP writes a flavored "
            "variant's JUnit XML is the second half of the instrumented "
            "results root's directory rule."
        ),
    ),
    GradleFixture(
        name="room_schema_export_v1",
        args=[f"{_ROOM_SCHEMA_VERSION_ARG}1", _ROOM_EXPORT_TASK],
        scaffold=ROOM,
        fresh_copy=True,
        expect_success=True,
        requires_in_log="> Task :db:copyRoomSchemas",
        results_glob="db/schemas/**/*.json",
        results_fixture="room_schema_v1",
        results_description=(
            "The schema Room's compiler exported for version 1 of the room "
            "scaffold's database (two entities, a unique index, a foreign key), "
            "byte for byte; the Room version is the one pinned in the "
            "scaffold's build.gradle. The glob matched one file, so this build "
            "wrote nothing else under the schema directory. What Room omits is "
            "as much the recording as what it writes: a nullable field carries "
            "no `notNull` key, an entity without foreign keys no `foreignKeys` "
            "key, and no entity names its Kotlin class anywhere -- `entityName`, "
            "which model_inspector read and its hand-written test document "
            "supplied, is not a key Room writes."
        ),
        description=(
            "Building the room scaffold's version 1 database as far as KSP, "
            "from a fresh copy: the log shows which task exports the schema "
            "(copyRoomSchemas, the Room Gradle plugin's, after kspDebugKotlin). "
            "No device is involved."
        ),
        catches=("S4",),
    ),
    GradleFixture(
        name="room_schema_export_v2",
        args=[f"{_ROOM_SCHEMA_VERSION_ARG}2", _ROOM_EXPORT_TASK],
        earlier_runs=((f"{_ROOM_SCHEMA_VERSION_ARG}1", _ROOM_EXPORT_TASK),),
        scaffold=ROOM,
        expect_success=True,
        requires_in_log="> Task :db:copyRoomSchemas",
        results_glob="db/schemas/**/2.json",
        results_fixture="room_schema_v2",
        results_description=(
            "The schema Room's compiler exported for version 2, built in the "
            "project that had already exported version 1. Adds what version 1 "
            "has none of: a `views` array (a @DatabaseView is not an entity), a "
            "field with `defaultValue`, an @Embedded object's dotted "
            "`fieldPath`, a composite primary key and a named composite index, "
            "and an FTS4 entity -- `ftsVersion`/`ftsOptions`, no `indices` key, "
            "and a primary key column (`rowid`) that is not among its fields."
        ),
        tree_root="db/schemas",
        tree_fixture="room_schema_tree",
        tree_description=(
            "Every path under db/schemas/ after both builds: the Room Gradle "
            "plugin's schemaDirectory holds one directory per database, named "
            "by the database class's qualified name, and in it one "
            "<version>.json per version built. Version 1's file is still there "
            "after version 2 was exported."
        ),
        description=(
            "The same project one database version later: version 1 is built "
            "first, then version 2, in one copy. The log of the second build."
        ),
        catches=("S4",),
    ),
    GradleFixture(
        name="assemble_debug",
        args=[_ASSEMBLE_DEBUG],
        scaffold=COMPOSE,
        fresh_copy=True,
        expect_success=True,
        requires_in_log="> Task :app:packageDebug",
        results_glob=f"{_APK_OUTPUTS}/debug/output-metadata.json",
        results_fixture="output_metadata_debug",
        results_description=(
            "The output-metadata.json AGP wrote beside the debug APK of the "
            "compose scaffold: the file that names the APK a variant's build "
            "produced, with the applicationId and the variant name."
        ),
        tree_root=_APK_OUTPUTS,
        tree_fixture="apk_outputs_debug_tree",
        description=(
            "Building the compose scaffold's debug APK from a fresh copy. " "No device is involved."
        ),
    ),
    GradleFixture(
        name="assemble_debug_rerun",
        args=[_ASSEMBLE_DEBUG],
        scaffold=COMPOSE,
        prime=True,
        expect_success=True,
        requires_in_log="> Task :app:packageDebug",
        results_glob=f"{_APK_OUTPUTS}/debug/output-metadata.json",
        results_fixture="output_metadata_debug_rerun",
        results_description=(
            "output-metadata.json after the unchanged rerun: what a resolver "
            "reads when Gradle reused the APK instead of writing it."
        ),
        unchanged_glob=f"{_APK_OUTPUTS}/debug/*.apk",
        description=(
            "The same build run twice in one copy with nothing changed; this "
            "is the second run. Whether the packaging task says UP-TO-DATE, "
            "and whether the APK it reused is older than the run "
            "(unchanged_by_run), is what tells an APK the completed build "
            "stands behind from one merely left on disk."
        ),
    ),
    GradleFixture(
        name="assemble_release_after_debug",
        args=[_ASSEMBLE_RELEASE],
        earlier_runs=((_ASSEMBLE_DEBUG,),),
        scaffold=COMPOSE,
        expect_success=True,
        requires_in_log="> Task :app:packageRelease",
        results_glob=f"{_APK_OUTPUTS}/release/output-metadata.json",
        results_fixture="output_metadata_release",
        results_description=(
            "The release variant's output-metadata.json. The scaffold "
            "configures no release signing, so the APK it names is what AGP "
            "calls an unsigned release APK."
        ),
        tree_root=_APK_OUTPUTS,
        tree_fixture="apk_outputs_release_after_debug_tree",
        tree_description=(
            "Every path under app/build/outputs/apk/ after a debug build and "
            "then a release build in one copy: the debug APK the earlier build "
            "wrote is still there beside the release one, so an APK found on "
            "disk is not by that alone the one the last build produced."
        ),
        unchanged_glob=f"{_APK_OUTPUTS}/debug/*.apk",
        description=(
            "A release build in a copy that already holds a debug APK from an "
            "earlier build: the stale-output counterexample. unchanged_by_run "
            "is about the debug APK, which the release build did not touch."
        ),
    ),
    GradleFixture(
        name="assemble_flavored_debug",
        args=[_ASSEMBLE_DEBUG],
        scaffold=COMPOSE,
        app_build_append=_FLAVORS,
        expect_success=True,
        requires_in_log="> Task :app:packageProDebug",
        results_glob=f"{_APK_OUTPUTS}/pro/debug/output-metadata.json",
        results_fixture="output_metadata_flavored_pro_debug",
        results_description=(
            "output-metadata.json of the proDebug variant (product flavor "
            "'pro' of dimension 'tier', build type debug): its variantName, "
            "and the directory AGP puts a flavored variant's metadata in."
        ),
        tree_root=_APK_OUTPUTS,
        tree_fixture="apk_outputs_flavored_debug_tree",
        tree_description=(
            "Every path under app/build/outputs/apk/ after assembleDebug with "
            "two product flavors: one directory per variant, each with its own "
            "APK and its own output-metadata.json."
        ),
        description=(
            "assembleDebug in a copy of the compose scaffold with two product "
            "flavors appended to app/build.gradle, which builds both flavors' "
            "debug variants."
        ),
    ),
    GradleFixture(
        name="assemble_abi_splits_debug",
        args=[_ASSEMBLE_DEBUG],
        scaffold=COMPOSE,
        app_build_append=_ABI_SPLITS,
        expect_success=True,
        requires_in_log="> Task :app:packageDebug",
        results_glob=f"{_APK_OUTPUTS}/debug/output-metadata.json",
        results_fixture="output_metadata_abi_splits",
        results_description=(
            "output-metadata.json of a debug build with ABI splits for "
            "arm64-v8a and x86_64: how one file describes several APKs, and "
            "what each element carries to tell them apart."
        ),
        tree_root=_APK_OUTPUTS,
        tree_fixture="apk_outputs_abi_splits_tree",
        tree_description=(
            "Every path under app/build/outputs/apk/ after the ABI-split debug "
            "build: which APKs AGP wrote for a scaffold whose one native library "
            "comes from a Compose dependency."
        ),
        description=(
            "assembleDebug in a copy of the compose scaffold with ABI splits "
            "appended to app/build.gradle."
        ),
    ),
    # --- Located builds: the build is also asked, in the same invocation, where
    # the module builds, and what it left is recorded with AGP's own pointer to
    # each variant's output-metadata.json (redirect.txt). Together they are what
    # a resolver follows from a build's log to its APK without assuming a path.
    GradleFixture(
        name="assemble_debug_located",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        fresh_copy=True,
        expect_success=True,
        requires_in_log=_REDIRECT_TASK,
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_debug",
        description=(
            "The debug build with the build-directory question in the same "
            "invocation: the log names the packaging task, the task that wrote "
            "the pointer, and under ':app:properties' the module's buildDir."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_rerun",
        args=[_ASSEMBLE_DEBUG_ANYWHERE, *_BUILD_DIR_QUESTION],
        earlier_runs=((_ASSEMBLE_DEBUG_ANYWHERE,),),
        scaffold=COMPOSE,
        expect_success=True,
        requires_in_log=f"{_REDIRECT_TASK} UP-TO-DATE",
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_debug_rerun",
        description=(
            "What BuildRunner.resolve_apk runs when no --module was given: "
            "the build first, as it is run then (assembleDebug in every "
            "project), and then the same task again with the question, once "
            "the first log has named the module. This is the second run: the "
            "packaging task and the pointer's task UP-TO-DATE, and the "
            "question's own task, executed, the last one in the log."
        ),
    ),
    GradleFixture(
        name="assemble_release_located_after_debug",
        args=[_ASSEMBLE_RELEASE, *_BUILD_DIR_QUESTION],
        earlier_runs=((_ASSEMBLE_DEBUG,),),
        scaffold=COMPOSE,
        expect_success=True,
        requires_in_log="> Task :app:createReleaseApkListingFileRedirect",
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_release_after_debug",
        description=(
            "The stale-output counterexample, located: a release build in a "
            "copy that holds an earlier debug build. The debug variant's "
            "pointer, metadata and APK are all still on disk; only the log "
            "says this build did not produce them."
        ),
    ),
    GradleFixture(
        name="assemble_flavored_debug_located",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        app_build_append=_FLAVORS,
        expect_success=True,
        requires_in_log="> Task :app:createProDebugApkListingFileRedirect",
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_flavored_debug",
        description=(
            "assembleDebug with two product flavors, located: one pointer per "
            "variant, each naming that variant's own output-metadata.json."
        ),
    ),
    GradleFixture(
        name="assemble_abi_splits_debug_located",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        app_build_append=_ABI_SPLITS,
        expect_success=True,
        requires_in_log=_REDIRECT_TASK,
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_abi_splits_debug",
        description=(
            "The ABI-split debug build, located: one pointer, one "
            "output-metadata.json, several APKs."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_moved_build_dir",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        app_build_append=_MOVED_BUILD_DIR,
        expect_success=True,
        requires_in_log=_REDIRECT_TASK,
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_moved_build_dir",
        description=(
            "The debug build of a module whose build directory is moved to "
            "out/: the answer names it, and the pointer and the APK are below "
            "it, so <module>/build is not where a build's output has to be."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_apk_location",
        args=[_ASSEMBLE_DEBUG, _APK_ELSEWHERE, *_BUILD_DIR_QUESTION],
        earlier_runs=((_ASSEMBLE_DEBUG,),),
        scaffold=COMPOSE,
        expect_success=True,
        requires_in_log=_REDIRECT_TASK,
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_apk_location",
        description=(
            "A debug build with android.injected.apk.location set, in a copy "
            "that holds an ordinary debug build: AGP writes the APK and its "
            "metadata to the location, outside the build directory, and the "
            "pointer follows. The earlier build's APK and metadata are still "
            "under outputs/apk, and the log reads as the ordinary build's "
            "does, so only the pointer says which APK is this build's."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_build_abi",
        args=[_ASSEMBLE_DEBUG, _BUILD_FOR_ABI, *_BUILD_DIR_QUESTION],
        earlier_runs=((_ASSEMBLE_DEBUG,),),
        scaffold=COMPOSE,
        expect_success=True,
        requires_in_log=_REDIRECT_TASK,
        snapshot_globs=_APK_SNAPSHOT,
        snapshot_fixture="apk_located_build_abi",
        description=(
            "A debug build with android.injected.build.abi set, as Android "
            "Studio sets it for the device it deploys to, in a copy that holds "
            "an ordinary debug build: AGP writes the APK under "
            "intermediates/apk, inside the build directory, and the pointer "
            "follows. The earlier build's APK is still under outputs/apk."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_described",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        app_build_append=_DESCRIBED,
        expect_success=True,
        requires_in_log="Project ':app' - The scaffold application",
        description=(
            "The located debug build of a module that has a description: the "
            "banner above the answer carries it after the project's name."
        ),
    ),
    GradleFixture(
        name="assemble_debug_located_build_finished",
        args=[_ASSEMBLE_DEBUG, *_BUILD_DIR_QUESTION],
        scaffold=COMPOSE,
        settings_append=_BUILD_FINISHED,
        prime=True,
        expect_success=True,
        requires_in_log=_BUILD_FINISHED_LINE,
        description=(
            "The located debug build run a second time, unchanged, in a copy "
            "whose settings.gradle registers a listener that prints when the "
            "build finishes, as setup-gradle's init script does in CI. The "
            "question's task is the last to run, and the listener's line is "
            "printed directly under the answer, before the blank line that "
            "otherwise closes the block."
        ),
    ),
]


def _version_tuple(version: str) -> tuple[int, ...]:
    """'7.5.1' -> (7, 5, 1); a suffix such as '-rc-1' is ignored."""
    return tuple(int(part) for part in re.findall(r"\d+", version.split("-", maxsplit=1)[0]))


def _gradle_version(gradle: str) -> str:
    """Return the Gradle version string, e.g. '8.13'."""
    result = subprocess.run(
        [gradle, "--version"], capture_output=True, text=True, timeout=120, check=False
    )
    match = re.search(r"^Gradle\s+(\S+)", result.stdout, re.MULTILINE)
    if not match:
        raise RuntimeError(f"could not determine Gradle version from: {result.stdout[:200]!r}")
    return match.group(1)


# The plugins block line that applies AGP in a scaffold's root build.gradle.
_AGP_PLUGIN_RE = re.compile(
    r"^\s*id\s+'com\.android\.(?:application|library)'\s+version\s+'([^']+)'", re.MULTILINE
)


def _agp_version(scaffold: Path) -> str:
    """The AGP version a scaffold's root build.gradle applies.

    Raises:
        ValueError: The script names no AGP version, or more than one.
    """
    found = set(_AGP_PLUGIN_RE.findall((scaffold / "build.gradle").read_text(encoding="utf-8")))
    if len(found) != 1:
        raise ValueError(f"{scaffold.name}/build.gradle names AGP versions {sorted(found)}")
    return found.pop()


def _one_file(copy: Path, pattern: str) -> Path:
    """The one file ``pattern`` matches under ``copy``.

    Raises:
        ValueError: It matches none, or more than one.
    """
    found = sorted(path for path in copy.glob(pattern) if path.is_file())
    if len(found) != 1:
        listed = [path.relative_to(copy).as_posix() for path in found]
        raise ValueError(f"{pattern} matched {len(found)} file(s): {listed}")
    return found[0]


def _file_state(path: Path) -> tuple[bytes, int]:
    """A file's bytes and its modification time in nanoseconds."""
    return path.read_bytes(), path.stat().st_mtime_ns


def _unchanged_by_run(
    copy: Path, target: Path, before: tuple[bytes, int], started_ns: int
) -> dict[str, object]:
    """What the recorded run did to ``target``, which existed before it."""
    after = _file_state(target)
    return {
        "path": target.relative_to(copy).as_posix(),
        "same_bytes": after[0] == before[0],
        "same_mtime": after[1] == before[1],
        "older_than_run": after[1] < started_ns,
    }


def _artifact_path(fixture: GradleFixture) -> pathlib.Path | None:
    """Absolute path of the file this fixture records, if it records one."""
    return None if fixture.artifact is None else fixture.scaffold / fixture.artifact


def _prepare_copy(fixture: GradleFixture, workdir: Path) -> Path:
    """Copy the scaffold into ``workdir`` and apply the fixture's settings edit."""
    copy = workdir / fixture.scaffold.name
    # "schemas" is Room's export directory: one left by a build run by hand
    # would be an earlier version's file this recording never produced.
    shutil.copytree(
        fixture.scaffold,
        copy,
        ignore=shutil.ignore_patterns(".gradle", "build", ".kotlin", "schemas"),
    )
    if fixture.settings_append is not None:
        settings = copy / "settings.gradle"
        settings.write_text(
            settings.read_text(encoding="utf-8") + fixture.settings_append, encoding="utf-8"
        )
    if fixture.app_build_append is not None:
        build = copy / "app" / "build.gradle"
        build.write_text(
            build.read_text(encoding="utf-8") + fixture.app_build_append, encoding="utf-8"
        )
    for directory in fixture.make_dirs:
        (copy / directory).mkdir(parents=True, exist_ok=True)
    return copy


def _args_refusal(fixture: GradleFixture) -> str | None:
    """Why this fixture's ``args`` must not reach Gradle, or None when they may.

    Every element must be a known flag, the value following a known value flag,
    a known ``-P`` property, or a task in ``KNOWN_TASKS``; a task in
    ``DEVICE_TASKS`` additionally needs ``android_serial``. Anything else is
    refused with its text quoted -- an abbreviation of a known task included,
    which Gradle would otherwise expand and run. ``earlier_runs`` reach Gradle
    too, so each is held to the same list.
    """
    for run in (*fixture.earlier_runs, fixture.args):
        why = _run_refusal(fixture, list(run))
        if why is not None:
            return why
    return None


def _run_refusal(fixture: GradleFixture, args: list[str]) -> str | None:
    """``_args_refusal`` for one invocation of the fixture's."""
    awaiting_value_of: str | None = None
    for arg in args:
        if awaiting_value_of is not None:
            awaiting_value_of = None
        elif arg in KNOWN_VALUE_FLAGS:
            awaiting_value_of = arg
        elif arg in KNOWN_FLAGS or arg.startswith(KNOWN_PROPERTY_PREFIXES):
            continue
        elif arg not in KNOWN_TASKS:
            return (
                f"{fixture.name}: {arg!r} is not a known task, flag or property "
                f"(a new task goes into KNOWN_TASKS, fully spelled)"
            )
        elif arg in DEVICE_TASKS and fixture.android_serial is None:
            return (
                f"{fixture.name}: {arg!r} reaches a device and no android_serial "
                f"is pinned, so it would run on every attached device"
            )
    if awaiting_value_of is not None:
        return f"{fixture.name}: {awaiting_value_of!r} is missing its value"
    return None


def _args_refusals(fixtures: list[GradleFixture]) -> list[str]:
    """``_args_refusal`` for every fixture that has one."""
    return [why for why in map(_args_refusal, fixtures) if why is not None]


def _serial_refusal(serial: str | None, selected: list[GradleFixture]) -> str | None:
    """Why this run must not start, or None when it may.

    Mirrors ``record_fixtures._physical_target_refusal`` but is stricter in
    one respect: an ``ANDROID_SERIAL`` already in the shell does not count.
    The serial is required on the command line, so what a run targets is in
    the command that started it rather than in whatever terminal it came from.
    Like it, it reads the serial alone (``emulator-<port>``, nothing else).
    """
    needing = sorted(f.name for f in selected if f.android_serial == SERIAL_FROM_ARGS)
    if not needing:
        return None
    if serial and re.fullmatch(r"emulator-\d+", serial):
        return None
    shown = repr(serial) if serial else "not given"
    return (
        f"Refusing to record: --serial is {shown}, not an emulator, and "
        f"{len(needing)} selected fixture(s) install APKs on the device and run "
        f"instrumentation there ({', '.join(needing)}). Pass --serial "
        f"emulator-NNNN, or select only fixtures that need no device with --only."
    )


def _environment(fixture: GradleFixture, serial: str | None) -> dict[str, str] | None:
    """The child's environment: inherited, plus ANDROID_SERIAL when pinned."""
    if fixture.android_serial is None:
        return None
    value = serial if fixture.android_serial == SERIAL_FROM_ARGS else fixture.android_serial
    if not value:
        raise RuntimeError(f"{fixture.name}: no serial to pin (refusal check skipped?)")
    return {**os.environ, "ANDROID_SERIAL": value}


def _run(
    gradle: str,
    fixture: GradleFixture,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> tuple[str, int]:
    """Run one fixture's Gradle invocation; return combined output and exit code.

    ``args`` replaces ``fixture.args``, for one of its ``earlier_runs``.

    Failure output is the point of most of these fixtures, so a non-zero exit is
    expected and not an error. ``--console=plain`` matches what the skill itself
    passes, so the recorded text is what the parser would really see.
    """
    flags = ["--console=plain"]
    if fixture.rerun:
        flags.append("--rerun-tasks")
    result = subprocess.run(
        [gradle, *flags, *(fixture.args if args is None else args)],
        cwd=cwd or fixture.scaffold,
        env=env,
        capture_output=True,
        text=True,
        timeout=fixture.timeout,
        check=False,
    )
    return result.stdout + result.stderr, result.returncode


def _tree_listing(copy: Path, root: Path) -> str:
    """Every path under ``root``, relative to ``copy``; directories end in '/'."""
    lines = [f"{root.relative_to(copy).as_posix()}/"]
    for path in sorted(root.rglob("*")):
        suffix = "/" if path.is_dir() else ""
        lines.append(f"{path.relative_to(copy).as_posix()}{suffix}")
    return "\n".join(lines) + "\n"


# The files a snapshot keeps the text of; any other is recorded by name.
_SNAPSHOT_TEXT = frozenset({".json", ".txt"})


def _snapshot(copy: Path, globs: tuple[str, ...]) -> str:
    """Every file ``globs`` match under ``copy``, as JSON: its path to its text, or null."""
    found = sorted({path for pattern in globs for path in copy.glob(pattern) if path.is_file()})
    if not found:
        raise ValueError(f"{', '.join(globs)} matched no file")
    held = {
        path.relative_to(copy).as_posix(): (
            path.read_text(encoding="utf-8") if path.suffix in _SNAPSHOT_TEXT else None
        )
        for path in found
    }
    return json.dumps(held, indent=2) + "\n"


def _collect_outputs(fixture: GradleFixture, copy: Path) -> dict[str, tuple[str, str]]:
    """Files the run wrote that are recorded alongside its log.

    Returns ``{"results": (relative path, text), "tree": (root, listing),
    "snapshot": (globs, JSON)}``, a key absent when the fixture does not ask
    for it. Raises ValueError when what was asked for is not there, or (for
    ``results``) is not exactly one file.
    """
    outputs: dict[str, tuple[str, str]] = {}
    if fixture.results_glob is not None:
        found = sorted(path for path in copy.glob(fixture.results_glob) if path.is_file())
        if len(found) != 1:
            listed = [path.relative_to(copy).as_posix() for path in found]
            raise ValueError(f"{fixture.results_glob} matched {len(found)} file(s): {listed}")
        outputs["results"] = (
            found[0].relative_to(copy).as_posix(),
            found[0].read_text(encoding="utf-8"),
        )
    if fixture.tree_root is not None:
        root = copy / fixture.tree_root
        if not root.is_dir():
            raise ValueError(f"{fixture.tree_root} was not created")
        outputs["tree"] = (fixture.tree_root, _tree_listing(copy, root))
    if fixture.snapshot_globs:
        outputs["snapshot"] = (
            ", ".join(fixture.snapshot_globs),
            _snapshot(copy, fixture.snapshot_globs),
        )
    return outputs


def _scrub(text: str, extra_roots: tuple[Path, ...] = ()) -> str:
    """Remove machine-specific and run-specific detail.

    Durations and absolute paths change every run and would make every
    re-record a noisy diff, hiding the format changes that actually matter.
    Every scaffold root is replaced, which also normalises the ``file://`` URI
    K2 emits — ``file:///Users/<someone>/…`` becomes ``file:///scaffold/…`` —
    so a developer's account name never reaches this public repository.

    The JUnit XML added three more that MUST be scrubbed, and the first is not
    cosmetic: Gradle stamps every ``<testsuite>`` with
    ``hostname="<machine>.local"``, which on a personal laptop is the owner's
    name. It is written into the file by the test runner, so the package-name
    redaction that guards the adb corpus never sees it. ``timestamp`` and the
    per-test ``time`` are wall-clock values that would otherwise change on
    every re-record.

    A connected run is the first to take over a minute (``in 2m 5s``) and the
    first to print paths outside the scaffold (the Android SDK's), so any
    remaining home-directory prefix is reduced to ``~`` last of all.
    """
    text = re.sub(r"in \d+m \d+s\b", "in 0s", text)
    text = re.sub(r"in \d+m?s\b", "in 0s", text)
    text = re.sub(r"\d+ actionable task", "1 actionable task", text)
    text = re.sub(r'hostname="[^"]*"', 'hostname="build-host"', text)
    text = re.sub(r'timestamp="[^"]*"', 'timestamp="2020-01-01T00:00:00Z"', text)
    text = re.sub(r'time="[\d.]+"', 'time="0.0"', text)
    # A throwaway copy is scrubbed under both spellings: Gradle prints the
    # canonical path, which on macOS is /private/var/... for a /var/... tempdir.
    # Longest first, so /var/... cannot rewrite the middle of /private/var/...
    roots = {str(root) for root in extra_roots} | {str(root.resolve()) for root in extra_roots}
    for root in (*sorted(roots, key=len, reverse=True), *map(str, ALL_SCAFFOLDS)):
        text = text.replace(root, "/scaffold")
    return text.replace(str(Path.home()), "~")


def _sidecars(fixture: GradleFixture) -> list[str]:
    """The names a fixture's run records beside its own, in the order it writes them."""
    named = (fixture.results_fixture, fixture.tree_fixture, fixture.snapshot_fixture)
    return [name for name in named if name is not None]


def _sidecar_parents() -> dict[str, str]:
    """Recorded names that are written by another fixture's run, to that fixture."""
    return {sidecar: fixture.name for fixture in FIXTURES for sidecar in _sidecars(fixture)}


def _ordered_names() -> list[str]:
    """Manifest order: FIXTURES order, each run's sidecars right after it."""
    order = []
    for fixture in FIXTURES:
        order.append(fixture.name)
        order.extend(_sidecars(fixture))
    return order


def _fail(name: str, why: str, log: str) -> int:
    print(f"  FAIL  {name}: {why}. The build printed:\n{log[-2000:]}", file=sys.stderr)
    return 1


def record(gradle: str, only: set[str] | None = None, serial: str | None = None) -> int:
    """Record the Gradle fixtures (all, or ``only`` those) and write the manifest."""
    for scaffold in ALL_SCAFFOLDS:
        if not scaffold.exists():
            print(f"scaffold missing: {scaffold}", file=sys.stderr)
            return 1

    parents = _sidecar_parents()
    known = {fixture.name for fixture in FIXTURES} | set(parents)
    if only is not None and only - known:
        print(f"unknown fixture(s): {sorted(only - known)}", file=sys.stderr)
        return 1
    if only is not None:
        # A sidecar is written by its parent's run, so asking for one runs that.
        only = {parents.get(name, name) for name in only}

    # Every fixture, not only the selected ones: a bad entry is a bug in this
    # file whichever fixture is asked for. Nothing has been run yet.
    refusals = _args_refusals(FIXTURES)
    if refusals:
        print("Refusing to record:\n  " + "\n  ".join(refusals), file=sys.stderr)
        return 2

    version = _gradle_version(gradle)
    out_dir = RECORDED_ROOT / f"gradle-{version}"
    out_dir.mkdir(parents=True, exist_ok=True)

    selected = []
    for fixture in FIXTURES:
        if only is not None and fixture.name not in only:
            continue
        if fixture.gradle_below is not None and _version_tuple(version) >= _version_tuple(
            fixture.gradle_below
        ):
            if only is not None:
                print(
                    f"  FAIL  {fixture.name} needs a Gradle older than "
                    f"{fixture.gradle_below}; this is {version}",
                    file=sys.stderr,
                )
                return 1
            print(f"  skip  {fixture.name} (needs Gradle < {fixture.gradle_below})")
            continue
        selected.append(fixture)

    refusal = _serial_refusal(serial, selected)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    needs_sdk = sorted({f.scaffold.name for f in selected if f.scaffold in AGP_SCAFFOLDS})
    if needs_sdk and not (os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")):
        print(
            f"The {' and '.join(needs_sdk)} scaffold(s) build with AGP: set ANDROID_HOME.",
            file=sys.stderr,
        )
        return 1

    entries = []
    for fixture in selected:
        unchanged: dict[str, object] | None = None
        produced = _artifact_path(fixture)
        # Delete the target BEFORE the build. Otherwise a build that dies during
        # configuration leaves the previous run's file in place and this
        # recorder publishes stale bytes as if the run had just written them --
        # a fixture that looks like ground truth and is not, which is the one
        # thing this tool exists to prevent.
        if produced is not None and produced.exists():
            produced.unlink()
        env = _environment(fixture, serial)
        started_at = time.time()
        copies: tuple[Path, ...] = ()
        outputs: dict[str, tuple[str, str]] = {}
        collect_error: str | None = None
        if (
            fixture.settings_append is not None
            or fixture.make_dirs
            or fixture.fresh_copy
            or fixture.app_build_append is not None
            or fixture.prime
            or fixture.earlier_runs
            or fixture.unchanged_glob is not None
        ):
            with tempfile.TemporaryDirectory(prefix="gradle-fixture-") as workdir:
                copy = _prepare_copy(fixture, Path(workdir))
                copies = (copy,)
                for earlier in fixture.earlier_runs:
                    before, before_exit = _run(
                        gradle, fixture, cwd=copy, env=env, args=list(earlier)
                    )
                    if before_exit != 0:
                        return _fail(
                            fixture.name,
                            f"the earlier run {' '.join(earlier)!r} exited {before_exit}",
                            _scrub(before, copies),
                        )
                started_at = time.time()
                if fixture.prime:
                    primed, primed_exit = _run(gradle, fixture, cwd=copy, env=env)
                    if (
                        fixture.expect_success is not None
                        and (primed_exit == 0) != fixture.expect_success
                    ):
                        return _fail(
                            fixture.name,
                            f"the priming run exited {primed_exit}",
                            _scrub(primed, copies),
                        )
                    started_at = time.time()
                watched: tuple[Path, tuple[bytes, int]] | None = None
                if fixture.unchanged_glob is not None:
                    try:
                        target = _one_file(copy, fixture.unchanged_glob)
                    except ValueError as exc:
                        return _fail(fixture.name, f"before the run: {exc}", "")
                    watched = (target, _file_state(target))
                started_ns = time.time_ns()
                raw, exit_code = _run(gradle, fixture, cwd=copy, env=env)
                wall_seconds = round(time.time() - started_at, 1)
                log = _scrub(raw, copies)
                if watched is not None:
                    unchanged = _unchanged_by_run(copy, watched[0], watched[1], started_ns)
                # Read before the copy is deleted; judged after the log is.
                try:
                    outputs = _collect_outputs(fixture, copy)
                except ValueError as exc:
                    collect_error = str(exc)
        else:
            log, exit_code = _run(gradle, fixture, env=env)
            wall_seconds = round(time.time() - started_at, 1)

        if fixture.requires_in_log is not None and fixture.requires_in_log not in log:
            return _fail(
                fixture.name,
                f"the build output does not contain {fixture.requires_in_log!r}, "
                f"so the producing task did not run",
                log,
            )
        if fixture.expect_success is not None and (exit_code == 0) != fixture.expect_success:
            wanted = "succeed" if fixture.expect_success else "fail"
            return _fail(fixture.name, f"expected the run to {wanted}, exit {exit_code}", log)
        if collect_error is not None:
            return _fail(fixture.name, collect_error, log)

        if produced is None:
            text = _scrub(log, copies)
        else:
            # The build had to run to produce it, but what gets recorded is the
            # file the build WROTE, not what it printed.
            if not produced.exists():
                return _fail(fixture.name, f"{fixture.artifact} was not produced", log)
            # Belt and braces after the pre-delete: the file must also be newer
            # than the invocation that was supposed to create it.
            if produced.stat().st_mtime < started_at:
                print(
                    f"  FAIL  {fixture.name}: {fixture.artifact} predates this "
                    f"build, so it is a leftover rather than this run's output.",
                    file=sys.stderr,
                )
                return 1
            text = _scrub(produced.read_text(encoding="utf-8"))
        path = out_dir / f"{fixture.name}.{fixture.ext}"
        path.write_text(text, encoding="utf-8")
        common = {
            # Per entry: a partial run must not re-date what it did not record.
            "recorded_at": _utc_stamp(),
            "command": (
                "gradle --console=plain "
                + ("--rerun-tasks " if fixture.rerun else "")
                + " ".join(fixture.args)
            ),
            "scaffold": f"tests/fixtures/scaffold/{fixture.scaffold.name}",
            **(
                {"agp_version": _agp_version(fixture.scaffold)}
                if fixture.scaffold in AGP_SCAFFOLDS
                else {}
            ),
            **(
                {
                    "setup": (
                        "run in a temporary copy of the scaffold"
                        + (
                            f"; appended to settings.gradle: {fixture.settings_append!r}"
                            if fixture.settings_append is not None
                            else ""
                        )
                        + (
                            f"; created: {', '.join(fixture.make_dirs)}"
                            if fixture.make_dirs
                            else ""
                        )
                        + (
                            f"; appended to app/build.gradle: {fixture.app_build_append!r}"
                            if fixture.app_build_append is not None
                            else ""
                        )
                        + "".join(
                            f"; run first in the same copy: gradle --console=plain "
                            f"{' '.join(earlier)}"
                            for earlier in fixture.earlier_runs
                        )
                        + (
                            "; the same command was run once first in the same copy, "
                            "and this is the second run"
                            if fixture.prime
                            else ""
                        )
                    )
                }
                if copies
                else {}
            ),
            # The lane budget for a device run is set from this, so only those
            # carry it; elsewhere it would only make every re-record a diff.
            **(
                {
                    "environment": {"ANDROID_SERIAL": env["ANDROID_SERIAL"]},
                    "wall_seconds": wall_seconds,
                }
                if env is not None
                else {}
            ),
        }
        entries.append(
            {
                "name": fixture.name,
                "file": path.name,
                **common,
                "exit_code": exit_code,
                "produced_artifact": fixture.artifact,
                **({"results_path": outputs["results"][0]} if "results" in outputs else {}),
                **({"unchanged_by_run": unchanged} if unchanged is not None else {}),
                "description": fixture.description,
                "catches": list(fixture.catches),
                "bytes": len(text.encode("utf-8")),
            }
        )
        print(f"  ok    {path.name} ({len(text.encode('utf-8'))} bytes, exit {exit_code})")

        sidecars = []
        if "results" in outputs:
            results_path, written = outputs["results"]
            sidecars.append(
                (
                    fixture.results_fixture,
                    Path(results_path).suffix.lstrip(".") or "txt",
                    _scrub(written, copies),
                    {"results_path": results_path},
                    fixture.results_description
                    or f"The JUnit XML {fixture.name} wrote. Found by searching "
                    f"{fixture.results_glob!r} after the run, not by assuming a "
                    f"path: results_path is where AGP put it.",
                )
            )
        if "tree" in outputs:
            tree_root, listing = outputs["tree"]
            sidecars.append(
                (
                    fixture.tree_fixture,
                    "txt",
                    listing,
                    {"tree_root": tree_root},
                    fixture.tree_description
                    or f"Every path under {tree_root}/ after {fixture.name}, so the "
                    f"layout AGP writes is ground truth rather than an assumption.",
                )
            )
        if "snapshot" in outputs:
            globs, held = outputs["snapshot"]
            sidecars.append(
                (
                    fixture.snapshot_fixture,
                    "json",
                    _scrub(held, copies),
                    {"snapshot_globs": list(fixture.snapshot_globs)},
                    fixture.snapshot_description
                    or f"What {fixture.name} left on disk under {globs}: each "
                    f"file's path to its text, or to null for a file recorded by "
                    f"name only.",
                )
            )
        for name, ext, body, extra, description in sidecars:
            side_path = out_dir / f"{name}.{ext}"
            side_path.write_text(body, encoding="utf-8")
            entries.append(
                {
                    "name": name,
                    "file": side_path.name,
                    **common,
                    "produced_by": fixture.name,
                    **extra,
                    "description": description,
                    "catches": [],
                    "bytes": len(body.encode("utf-8")),
                }
            )
            print(f"  ok    {side_path.name} ({len(body.encode('utf-8'))} bytes)")

    manifest_path = out_dir / "MANIFEST.json"
    previous = None
    if only is not None and manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = _merged_manifest(previous, entries, version=version, now=_utc_stamp())
    manifest_path.write_text(_manifest_text(manifest), encoding="utf-8")
    print(f"\n{len(manifest['fixtures'])} fixture(s) -> {out_dir}")
    return 0


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _manifest_text(manifest: dict) -> str:
    return json.dumps(manifest, indent=2) + "\n"


def _merged_manifest(previous: dict | None, entries: list[dict], *, version: str, now: str) -> dict:
    """The manifest to write after recording ``entries``.

    ``previous`` is the existing manifest on a partial (``--only``) run, None on
    a full one. A partial run replaces only the entries it recorded -- each of
    which carries its own ``recorded_at`` -- and keeps every other entry as it
    was, in FIXTURES order, together with the profile-level ``recorded_at``:
    re-dating the whole profile would claim every untouched fixture was
    recorded today. ``gradle_version`` is the profile's key, so it cannot
    differ; ``scaffolds`` and ``note`` are this recorder's constants and only
    change when the recorder does.
    """
    if previous is None:
        recorded_at, fixtures = now, entries
    else:
        recorded_at = previous.get("recorded_at", now)
        recorded = {entry["name"]: entry for entry in previous.get("fixtures", [])}
        recorded.update({entry["name"]: entry for entry in entries})
        order = _ordered_names()
        fixtures = sorted(
            recorded.values(),
            key=lambda e: order.index(e["name"]) if e["name"] in order else len(order),
        )
    return {
        "profile": f"gradle-{version}",
        "recorded_at": recorded_at,
        "gradle_version": version,
        "scaffolds": [f"tests/fixtures/scaffold/{s.name}" for s in ALL_SCAFFOLDS],
        "note": (
            "Durations and absolute paths are normalised so a re-record diffs "
            "only on real format changes. The JUnit XML additionally has its "
            "hostname, timestamp and per-test time normalised: Gradle writes "
            "the recording machine's hostname into every testsuite element."
        ),
        "fixtures": fixtures,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Record verbatim Gradle output as test fixtures.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--gradle", default="gradle", help="Gradle executable (default: gradle)")
    parser.add_argument("--list", action="store_true", help="List fixtures and exit")
    parser.add_argument(
        "--only",
        action="append",
        metavar="NAME",
        help="Record only this fixture (repeatable); merges into the existing manifest",
    )
    parser.add_argument(
        "--serial",
        help=(
            "Emulator for the connected fixtures (emulator-NNNN; anything else is "
            "refused). Passed to Gradle as ANDROID_SERIAL."
        ),
    )
    args = parser.parse_args()

    if args.list:
        width = max(len(f.name) for f in FIXTURES)
        for fixture in FIXTURES:
            catches = f"  [catches {', '.join(fixture.catches)}]" if fixture.catches else ""
            device = "  [needs --serial]" if fixture.android_serial == SERIAL_FROM_ARGS else ""
            print(f"{fixture.name:<{width}}  gradle {' '.join(fixture.args)}{catches}{device}")
            for sidecar in _sidecars(fixture):
                print(f"  {sidecar}  (written by {fixture.name})")
        return

    sys.exit(record(args.gradle, set(args.only) if args.only else None, args.serial))


if __name__ == "__main__":
    main()
