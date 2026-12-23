"""``build_and_test.py --run`` against a real emulator: a clean launch and a crash, live.

The mocked specs (test_build_and_test_run.py) replay recorded runs. These run
the real thing -- the real script, the Gradle wrapper and AGP, ``adb install``,
``am start -W -S`` and the crash buffer -- in a temporary copy of the compose
scaffold, and assert what an agent reads: the exit status, the stage, the
verdict and the crash's evidence.

``emulator_only_device`` and never ``live_device``: ``--run`` installs the
app, force-stops it and launches it. ``--serial`` is always passed, so the
device the fixture chose is the one the run uses; nothing inherited picks one.

The crash is the scaffold's own: ``CrashOnLaunchActivity`` throws an
``IllegalStateException`` from ``onCreate``, which the framework reports as a
``RuntimeException`` caused by it (tests/fixtures/scaffold/compose).

When ``EMULATOR_LANE_RUN_REPORT`` names a file (the lane script sets it), each
outcome observed is appended there for the lane's step summary.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.emulator

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "android-emulator-skill" / "skills" / "android-emulator-skill" / "scripts"
COMPOSE = REPO_ROOT / "tests" / "fixtures" / "scaffold" / "compose"
PACKAGE = "com.example.composefixture"
CRASH_SOURCE = COMPOSE / "app" / "src" / "main" / "java" / "com" / "example" / "composefixture"
# A cold first run builds the app; the skill's own bound (ANDROID_EMU_BUILD_TIMEOUT) is longer.
RUN_TIMEOUT = 1800
OBSERVE = "5"
REPORT = os.environ.get("EMULATOR_LANE_RUN_REPORT")


@pytest.fixture(scope="module")
def compose_copy(tmp_path_factory, emulator_only_device: str) -> Path:
    """A throwaway copy of the compose scaffold, without its build outputs."""
    if not (os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")):
        pytest.skip("the compose scaffold builds with AGP: set ANDROID_HOME")
    copy = tmp_path_factory.mktemp("run") / COMPOSE.name
    shutil.copytree(COMPOSE, copy, ignore=shutil.ignore_patterns(".gradle", "build", ".kotlin"))
    return copy


def _run(copy: Path, device: str, *argv: str) -> tuple[subprocess.CompletedProcess, dict]:
    env = {key: value for key, value in os.environ.items() if key != "ANDROID_SERIAL"}
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT / "build_and_test.py"),
            "--project",
            str(copy),
            "--module",
            ":app",
            "--run",
            "--serial",
            device,
            "--observe",
            OBSERVE,
            *argv,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT,
        check=False,
        env=env,
    )
    shown = f"exit {result.returncode}\nstdout: {result.stdout[-3000:]}\nstderr: {result.stderr[-2000:]}"
    assert result.stdout.strip().startswith("{"), shown
    return result, json.loads(result.stdout)


def _why(answer: dict) -> str:
    """The parts of a --run answer that say why it ended where it did, for a failed assertion."""
    keys = ("stage", "verdict", "error", "remedy", "artifact", "adb_error", "launch")
    return json.dumps({key: answer.get(key) for key in keys}, indent=1, default=str)


def _observe(line: str) -> None:
    """Print ``line`` and append it to the lane's report; never raise over the report."""
    with contextlib.suppress(OSError, ValueError):
        print(line)
    if REPORT:
        with contextlib.suppress(OSError), open(REPORT, "a", encoding="utf-8") as handle:
            handle.write(f"- {line}\n")


def test_a_clean_launch_is_exit_0_with_its_process_in_the_window(
    compose_copy: Path, emulator_only_device: str
):
    result, answer = _run(compose_copy, emulator_only_device)

    assert result.returncode == 0, _why(answer)
    assert (answer["success"], answer["stage"], answer["verdict"]) == (True, None, "clean"), _why(
        answer
    )
    assert answer["serial"] == emulator_only_device
    assert answer["application_id"] == PACKAGE
    launch = answer["launch"]
    assert launch["launcher"] and launch["accepted"] and launch["stopped"], launch
    observation = answer["observation"]
    assert observation["crashes"] == [] and observation["reasons"] == [], observation
    started = [event["pid"] for event in observation["lifecycle"] if event["what"] == "started"]
    assert started and started[-1] in observation["pids"], observation
    assert observation["covered_after_launch"] >= float(OBSERVE)
    assert answer["build_id"], answer
    _observe(
        f"clean launch ({launch['requested']}): exit 0, verdict clean, pid {started[-1]}, "
        f"read to {observation['covered_after_launch']}s after the launch on "
        f"{emulator_only_device} (live)"
    )


def test_a_crash_on_launch_is_exit_1_at_observe_with_its_evidence(
    compose_copy: Path, emulator_only_device: str
):
    thrown = "CrashOnLaunchActivity throws in onCreate on purpose"
    assert thrown in (CRASH_SOURCE / "CrashOnLaunchActivity.kt").read_text(encoding="utf-8")

    result, answer = _run(
        compose_copy, emulator_only_device, "--activity", ".CrashOnLaunchActivity"
    )

    assert result.returncode == 1, _why(answer)
    assert (answer["success"], answer["stage"], answer["verdict"]) == (
        False,
        "observe",
        "crashed",
    ), _why(answer)
    crash, *_ = answer["observation"]["crashes"]
    assert crash["serial"] == emulator_only_device and crash["package"] == PACKAGE
    assert crash["exception"] == "java.lang.RuntimeException", crash
    assert thrown in crash["exception_message"], crash
    assert any(
        line.startswith("Caused by: java.lang.IllegalStateException") for line in crash["trace"]
    )
    assert crash["opened_by"] == {"what": "started", "pid": crash["pid"]}, crash
    assert answer["errors"][0]["pid"] == crash["pid"]
    shown = subprocess.run(
        [sys.executable, str(SCRIPT / "build_and_test.py"), "--get-errors", answer["build_id"]],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert shown.returncode == 0 and f"pid {crash['pid']}" in shown.stdout, shown
    _observe(
        f"crash on launch (.CrashOnLaunchActivity): exit 1, stage observe, "
        f"{crash['exception']} in pid {crash['pid']}, ended by "
        f"{(crash['ended_by'] or {}).get('what')} on {emulator_only_device} (live)"
    )
