"""``lifecycle.py --process-death`` against a real emulator: what the scaffold's state screen keeps.

The mocked specs (test_lifecycle.py) replay recorded answers. This runs the
real thing on the compose scaffold's ``StateActivity``: the screen is opened
in a fresh task, filled in through ``navigator.py`` the way an agent would,
and handed to ``lifecycle.py``. Of its two fields one keeps its text in
``remember`` and one in ``rememberSaveable``, and its checkbox's state is in
``remember``: a process death must empty the first, keep the second and
untick the third. That is read from the script's JSON, every matched control.

``emulator_only_device``: it force-stops the app, taps, types and kills a
process. ``--serial`` is passed to every script, so the device the fixture
chose is the one each step uses.

When ``EMULATOR_LANE_LIFECYCLE_REPORT`` names a file (the lane script sets
it), the outcome observed is appended there for the lane's step summary.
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
SCRIPTS = REPO_ROOT / "android-emulator-skill" / "skills" / "android-emulator-skill" / "scripts"
PACKAGE = "com.example.composefixture"
LAUNCHER = f"{PACKAGE}/.DefaultActivity"
STATE = f"{PACKAGE}/.StateActivity"
TYPED = {"state_remember_field": "remembered", "state_saveable_field": "saved"}
CHECKBOX = "state_remember_checkbox"
STEP_TIMEOUT = 120
REPORT = os.environ.get("EMULATOR_LANE_LIFECYCLE_REPORT")


def _adb() -> str:
    found = shutil.which("adb")
    if found is None:
        pytest.skip("adb is not on PATH")
    return found


def _skill(device: str, script: str, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), "--serial", device, *argv],
        capture_output=True,
        text=True,
        timeout=STEP_TIMEOUT,
        check=False,
    )


def _shown(result: subprocess.CompletedProcess) -> str:
    return f"exit {result.returncode}\nstdout: {result.stdout[-3000:]}\nstderr: {result.stderr[-2000:]}"


@pytest.fixture
def state_screen(emulator_only_device: str) -> str:
    """The state screen in a fresh task, both fields typed into and the box ticked."""
    adb = _adb()
    device = emulator_only_device
    installed = subprocess.run(
        [adb, "-s", device, "shell", "pm", "path", PACKAGE],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if installed.returncode != 0:
        pytest.skip(f"{PACKAGE} is not installed on {device}")
    # -S: a new process and a new task, so nothing typed by an earlier test is on the screen.
    started = subprocess.run(
        [adb, "-s", device, "shell", "am", "start", "-W", "-S", "-n", LAUNCHER]
        + ["-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER"]
        + ["--ez", "open_state", "true"],
        capture_output=True,
        text=True,
        timeout=STEP_TIMEOUT,
        check=False,
    )
    assert "Status: ok" in started.stdout, _shown(started)
    shown = _skill(device, "navigator.py", "--wait-for", "State Screen", "--timeout", "20")
    assert shown.returncode == 0, _shown(shown)
    for resource_id, text in TYPED.items():
        typed = _skill(device, "navigator.py", "--find-id", resource_id, "--enter-text", text)
        assert typed.returncode == 0, _shown(typed)
    ticked = _skill(device, "navigator.py", "--find-id", CHECKBOX, "--tap")
    assert ticked.returncode == 0, _shown(ticked)
    return device


def _observe(line: str) -> None:
    """Print ``line`` and append it to the lane's report; never raise over the report."""
    with contextlib.suppress(OSError, ValueError):
        print(line)
    if REPORT:
        with contextlib.suppress(OSError), open(REPORT, "a", encoding="utf-8") as handle:
            handle.write(f"- {line}\n")


def test_a_process_death_empties_remember_and_keeps_remember_saveable(state_screen: str):
    result = _skill(state_screen, "lifecycle.py", "--process-death", PACKAGE, "--json")
    assert result.stdout.strip().startswith("{"), _shown(result)
    answer = json.loads(result.stdout)
    why = json.dumps({key: answer.get(key) for key in ("stage", "error", "remedy")}, default=str)

    assert result.returncode == 0 and answer["success"] is True, why
    assert answer["serial"] == state_screen and answer["package"] == PACKAGE
    assert answer["focus"]["before"]["component"] == STATE
    assert answer["focus"]["after"]["component"] == STATE
    process = answer["process"]
    assert process["disappeared"] == "gone", process
    assert process["after"] and not set(process["after"]) & set(process["before"]), process
    assert answer["stopped"]["state"] == "STOPPED", answer["stopped"]
    # The task was still there; the start brought it forward rather than starting a new one.
    assert answer["route"]["brought_to_front"] is True, answer["route"]

    matched = {item["key"]: item for item in answer["difference"]["matched"]}
    remember, saveable, box = (matched[key] for key in (*TYPED, CHECKBOX))
    assert (remember["before"]["text"], remember["after"]["text"]) == ("remembered", ""), remember
    assert remember["changed"] == ["text"] and remember["match"] == "resource-id"
    assert (saveable["before"]["text"], saveable["after"]["text"]) == ("saved", "saved"), saveable
    assert saveable["changed"] == []
    assert (box["before"]["checked"], box["after"]["checked"]) == (True, False), box
    assert box["changed"] == ["checked"]
    assert not any(item["uncertain"] for item in (remember, saveable, box))

    _observe(
        f"process death of {STATE}: pid {process['before']} -> {process['after']}, "
        f"came back {answer['came_back']}; remember field 'remembered' -> '', "
        f"rememberSaveable field 'saved' kept, checkbox true -> false; "
        f"{answer['difference']['changed']} of {len(matched)} controls changed on {state_screen} (live)"
    )
