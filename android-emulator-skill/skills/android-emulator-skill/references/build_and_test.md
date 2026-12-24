# build_and_test.py

Gradle build/test automation with progressive disclosure (backed by the `gradle/` subpackage)

Its flags and its one-line entry are in [SKILL.md](../SKILL.md); this file is the
detail: what each mode does, what it prints, and how it fails.

- One-line summary + a result ID by default; drill in on demand
- Parses JUnit XML for pass/fail counts + failed test names; extracts Gradle/Kotlin/Java errors & warnings
- A Gradle failure's `location` (`file`, `line`) is its `* Where:` line, in the one form recorded
  (`Build file '<path>' line: N`, a build script that failed to evaluate). A failure without one,
  or with a form not recorded (a settings file, an applied script, an init script), has a null
  location
- For `--module ... --test`, the module's report directory is Gradle's own answer: it runs
  `./gradlew -q <module>:properties --property projectDir` first (one extra configuration of the
  build per such run; a build without `--test` does not ask) and never reads the settings script
  itself, so any `projectDir`/`setProjectDir`/`includeFlat`/settings-plugin mapping is honoured.
  A module Gradle does not know, a Gradle failure or timeout (`ANDROID_EMU_BUILD_TIMEOUT`), an
  answer without exactly one `projectDir:` line, and a directory that is missing or outside
  `--project` are refused by name before any report is deleted or the test task starts
- `--test` reads only the reports *this* run wrote: it deletes the test task's old `TEST-*.xml` reports
  first, after proving their resolved paths stay inside the selected module and exact task directory,
  and reruns the task (`--rerun`, Gradle 7.6+; an older wrapper is refused by name). It passes only
  if Gradle exits 0 **and** they hold no failure or error — `ignoreFailures = true` cannot turn failing
  tests into a pass. An unreadable or malformed report refuses the partial verdict. A well-formed empty
  suite contributes no tests alongside nonempty reports; if every collected report has zero testcases,
  the existing no-results rule refuses the run. A run that wrote no test results is a failure, not "0 tests
  passed". If Gradle times out, its partial log is cached and the command refuses with a remedy to raise
  `ANDROID_EMU_BUILD_TIMEOUT`, `ANDROID_EMU_TEST_TIMEOUT` or `ANDROID_EMU_INSTRUMENTED_TEST_TIMEOUT` for the
  active mode, or inspect the stuck task
- Build ids look like `build-20251028-143052-1a2b3c4d` (time plus a random 8-hex-digit suffix, so two
  builds in one second cannot practically share one); pass the whole id back. An id another script
  cached (a `container --cat` id) is not a build: refused as not found (exit 1), never an empty list.
  `--get-errors`/`--get-warnings`/`--get-log` on an
  entry whose cache file cannot be read refuse with one error naming the file as corrupt, not expired
  (exit 1); the file is kept for inspection, not deleted. `--list-builds` skips such a file
- `--instrumented` (not with `--test`) runs `connected<Variant>AndroidTest` (module-qualified with
  `--module`) on **one** device, under the same verdict rules: Gradle exit 0, results this run wrote, no
  failure or error. The device is resolved *before* Gradle starts — `--serial` as everywhere else, or
  the one attached device — and pinned with `ANDROID_SERIAL` in Gradle's environment, because a
  connected task without it runs on every attached device. No device attached exits **3**, several
  and no `--serial` exits **1**, and Gradle is not started for either. AGP's own "Connected device with
  serial '…' not found!" (the device left between the resolve and the run) is the same device error,
  exit 3, with the log cached -- read only from a failed run that wrote no report at all (a
  zero-testcase or flavored one counts as written): AGP raises it
  while choosing the device, before any test runs, so a run with a report of its own had its device
  and is judged by that report whatever its log says. The task always gets `--rerun`; measured on AGP 8.13.2 an identical
  second run was not UP-TO-DATE anyway. AGP uninstalls the app and test APKs when the run ends.
  Timeout: `ANDROID_EMU_INSTRUMENTED_TEST_TIMEOUT` (default 3600s; recorded runs took 8–36 s on a warm
  local arm64 daemon, and a cold one builds two APKs first)
- `--suite` is Gradle's `--tests` filter for `--test`, and for `--instrumented` a fully qualified test
  class passed as the runner's argument (`-Pandroid.testInstrumentationRunnerArguments.class=<suite>`),
  never `--tests`
- Where each mode reads its JUnit XML: `--test` from `<module>/build/test-results/<task>/TEST-*.xml`;
  `--instrumented` from AGP's `<module>/build/outputs/androidTest-results/connected/<variant>/TEST-*.xml`,
  or `connected/<buildType>/flavors/<flavor>/` for a flavored variant (both layouts recorded with AGP
  8.13.2). Only the `TEST-*.xml` directly in that directory is deleted before the run and read after
  it — not the per-device UTP directory or `.pb` files beside it — with the same symlink and
  containment refusals as the unit root. The `TEST-*.xml` in that directory's own `flavors/<flavor>/`
  directories are deleted and checked the same way, so any there afterwards are this run's, but they
  are never read as its verdict (a flavored `proDebug` run leaves its sibling `flavors/free/` alone)
- An instrumented run that produced no test result is refused, never "0 passed", with an
  instrumented remedy (tests under `src/androidTest`, a `testInstrumentationRunner`, a `--suite` that
  exists, the device attached). That includes a `--suite` naming a class the test APK does not have:
  AGP reports it as one failing `initializationError` and exits 1, and it is refused as no test
  results, not reported as a failing test. A red run names the failing test in every mode;
  `--variant` naming a build type of a flavored project (`debug` where the variants are `freeDebug`
  and `proDebug`) leaves reports only under `connected/debug/flavors/<flavor>/`, none of its own: it
  is refused as no test results, whether Gradle exited 0 or failed, with a remedy naming the
  variants to pass instead (`--variant freeDebug` or `--variant proDebug`), one per invocation;
  `--json` adds `serial` and `device_task` to a unit run's keys

## `--run`: did the app survive its launch?

`--run` (not with `--test` or `--instrumented`, nor `--suite`) builds the debug variant (or
`--variant`), installs it, launches it and watches the crash buffer for a bounded window. It
answers one question: was a Java crash (`AndroidRuntime`) of the app's default-named process
observed from just before the launch through the window's last read, which begins at or after
`--observe` seconds after the launch came back or gave up (default 30, 3 to 600)? A crash that
read takes in counts.

```bash
python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --module :app --run
python3 "$SKILL_DIR/scripts/build_and_test.py" --project . --run --activity .Main --observe 10
```

The device is chosen before Gradle starts: `--serial` exactly as `adb devices` prints it, or the
one ready emulator. A phone is used only when named; several emulators and no `--serial` exit
**1**, none ready exits **3**. A usage error (`--activity` or `--observe` without `--run`, a run
flag beside `--get-errors`/`--get-warnings`/`--get-log`/`--list-builds`, an `--observe` out of
range) exits **2** before anything runs or the cache directory is made. The device's boot id is
read then, before Gradle starts, and again before the install, at the window's open and right
before the launch: a different boot (the device rebooted, or another emulator took its serial
during the build) stops the run before the install or the launch, exit **3**. Every call on the
device goes by the transport `adb devices -l` listed it on when it was chosen (`adb -t N`), so a
device that leaves adb and is listed again, rebooted (seen on an emulator) or replaced on its
serial, answers none of the run's calls (exit **3**). Several devices listed under the serial
named exit **1**, and an adb too old to list a transport is refused. Two limits: a network
device (`adb connect`) that adb reconnects by itself keeps its transport, and an adb server
restarted during the run numbers transports from 1 again, so a device listed first after it can
be given the run's. There only the boot checks tell another device apart: the first boot read is
confirmed by listing the device again on its transport, and nothing is checked in the moment
between a check and the command after it. A device that goes away while a command runs can be
said as that command's failure, exit **1** ([known-gaps.md](known-gaps.md)).

A stage runs only once the ones before it succeeded, except that the window runs to its end
whatever Android answered the launch, or when it gave no answer in time. The stage the answer
names (`stage`) is the one that decided it, in the order given below the table:

| Stage | What it does | Fails when |
|---|---|---|
| `build` | `assemble<Variant>`, with `--module` also asked where the module builds | Gradle fails, or times out (refused, exit 1, naming `ANDROID_EMU_BUILD_TIMEOUT` and the command that prints the partial log) |
| `artifact` | without `--module`, a second Gradle run asked where the module builds; the APK that build produced and its `applicationId` | that second run fails or times out, or no supported, verified APK (refused, exit 1, with the build id) |
| `install` | `adb install -r -t` | the tool's own reason, both streams kept |
| `launch` | the user the launch runs as, the launcher activity (or `--activity`), then `am start -W -S --user U` | no launcher activity (or its lookup failed), Android did not accept the launch, Android accepted it but `am start`'s call did not end 0 (`accepted: true`, with its exit), or whether Android accepted it is not known: `am start` did not answer in time, or ended 255 with no `Status:` or `Error:` line, as adb ends a shell whose device went away (`accepted: null`; the window still runs) |
| `observe` | one window over the crash buffer, opened before the launch is sent | a Java crash (exit 1), the window could not be opened (nothing is launched), or it could not decide ("unknown") |

- `-S` force-stops the app first, so the launch starts a new process; without it a running app is
  only brought forward and there is no new process to watch. The launcher activity is sent with
  the `LAUNCHER` category, as a launcher sends it; an `--activity` (`.Main`, a full class name or
  `<applicationId>/<class>`; another package is refused before anything is installed) without one.
- In what is decided, the order is: the device lost (exit **3**, any crash already read kept); a
  Java crash (stage `observe`, exit 1, the launch's own result kept beside it, since an activity
  that throws can still be `Status: ok`, or not be accepted at all); then the first failed stage,
  an adb error there included (exit 1: adb unable to choose between devices, or not found, is not
  a device lost); then a launch Android did not accept; then a window that could not decide. A launch that timed
  out (`ANDROID_EMU_RUN_LAUNCH_TIMEOUT`, default 60s) is still watched to its end.
- A crash counts only when the window ties its process to the app: system_server's `Start proc` of
  that pid under the app's uid for the launch's user, or a uid-checked kill after it (which is how
  a process that began before the window is tied). With no crash verified, a crash neither ties,
  an unreadable crash record, a read that failed, a different boot at the close, or a final read
  that came too late make the window "unknown", never clean; a verified crash stays `crashed`
  with those kept as reasons. The answer gives the reasons and when its last read began, in
  seconds after the launch came back (`covered_after_launch`).
- Clean prints `Run: OK on <serial>: no Java (AndroidRuntime) crash of <app>'s default-named process
  observed from just before the launch to Ns after it; ANRs and native crashes were not assessed
  [build-…]`. That is the whole claim: other processes of the app (`:remote`, custom names) are not
  watched, the device is probed between reads so a reconnect between two probes can go unseen, and
  a run during a user switch can hang until the launch's bound.
- A crash prints `Run: CRASHED at observe on <serial>: <Exception> in <app> (pid N) at <frame>:
  <message> [build-…]` and `Next:` with the `--get-errors` command. That shows each crash with its
  device, pid, uid, thread, what system_server said that ties it to the app (its start, its end),
  and its whole trace as read. When the process's end was not in the window the trace may go on
  past what was read, and it says so. If the device goes after a crash was read, the refusal's
  remedy carries the same `--get-errors` command.
- One save at the end keeps the whole run under one build id: every Gradle run's log
  (`--get-log`), the crashes ahead of the build's errors (`--get-errors`; no cap cuts a crash), and
  the answer. If that save fails, the answer and its exit stand; it says `not cached` and prints no
  id and no next step.
- `--json`: `success`, `stage`, `verdict` (`crashed`/`clean`/`unknown`; `unknown` too for a window
  that could not be opened; null when no window was read: the run stopped before it opened,
  or between its open and the launch), `build_id`, `cache_error`, `serial`, `application_id`, `apk`, `artifact` (why no APK was
  selected), `gradle` (`success`, `runs`, `apk_run`), `install`, `target` (`user`, `uid`), `launch`
  (`attempted`, `requested`, `launcher`, `lookup`, `stopped`, `accepted`, `status`, `reported`,
  `error`, `output`), `observation` (`crashes`, `reasons`, `covered_after_launch`, `pids`,
  `lifecycle`, `not_assessed`, `limits`), `adb_error` (`stage`, `type`, `error`, `device_lost`),
  `errors`. A refusal after the build (no APK, an `--activity` of another package, adb failing)
  carries all of these beside `error` and `remedy`.

## Where the code is

The build system lives in the `gradle/` subpackage (`builder`, `results`, `cache`,
`config`, `reporter`, and `run` for `--run`'s stages), used by `build_and_test.py`.
