"""No unit test reaches a device: the guard in conftest.

Three specs of ``build_and_test --run`` passed locally only because an
attached emulator answered their boot read, and 25 more read an attached
device's window or listing; in CI, where none answers, they took another
path. The guard makes every machine answer as CI does.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import conftest
import pytest
from conftest import (
    NO_ADB_MESSAGE,
    device_fixture_refusal,
    make_tripwire,
    system_path_refusal,
    tripwire_refusal,
)


def test_the_adb_a_unit_test_finds_refuses_and_is_recorded(no_adb: Path):
    found = shutil.which("adb")
    assert found is not None and Path(found).parent == no_adb.parent

    refused = subprocess.run(
        ["adb", "-s", "no-such-serial-xyz", "shell", "true"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert refused.returncode == 1 and NO_ADB_MESSAGE in refused.stderr
    assert no_adb.read_text(encoding="utf-8") == "-s no-such-serial-xyz shell true\n"
    no_adb.unlink()  # said here, so this spec's own teardown does not fail it


def test_each_test_has_a_record_of_its_own(no_adb: Path):
    """A child that outlives its test cannot blame the next one: the record is the test's."""
    assert os.environ["NO_ADB_RECORD"] == str(no_adb)
    assert no_adb.name.startswith("ran-") and not no_adb.exists()


def test_undoing_the_test_s_monkeypatch_keeps_the_guard(monkeypatch, no_adb: Path):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.undo()

    assert Path(shutil.which("adb") or "").parent == no_adb.parent


def test_a_tripwire_that_cannot_run_is_refused_before_any_test(tmp_path: Path):
    """A noexec mount takes the chmod; PATH lookup would then reach the real adb."""
    script = make_tripwire(tmp_path)
    assert tripwire_refusal(tmp_path) is None

    script.chmod(0o644)

    assert tripwire_refusal(tmp_path) is not None


def _item(*, marked: bool, **fixtures: str) -> SimpleNamespace:
    """A collected test using ``fixtures``, each defined in the module named."""

    def made_in(module: str) -> SimpleNamespace:
        def func():
            return None

        func.__module__ = module
        return SimpleNamespace(func=func)

    return SimpleNamespace(
        nodeid="tests/test_x.py::test_y",
        get_closest_marker=lambda name: object() if marked and name == "emulator" else None,
        _fixtureinfo=SimpleNamespace(
            name2fixturedefs={name: [made_in(module)] for name, module in fixtures.items()}
        ),
    )


def test_a_tripwire_whose_path_holds_the_path_separator_is_refused(tmp_path: Path):
    """PATH splits at os.pathsep, so a tripwire made under TMPDIR=/tmp/build:temp is not on
    it, though running it by its absolute path works."""
    directory = tmp_path / f"build{os.pathsep}temp"
    directory.mkdir()
    make_tripwire(directory)

    why = tripwire_refusal(directory)

    assert why is not None and repr(os.pathsep) in why


def test_a_device_fixture_is_refused_to_an_unmarked_test():
    refusal = device_fixture_refusal(_item(marked=False, live_device="conftest", adb="conftest"))

    assert refusal is not None and "adb, live_device" in refusal


def test_a_device_fixture_is_a_marked_test_s_and_a_local_adb_is_no_device():
    assert device_fixture_refusal(_item(marked=True, live_device="conftest")) is None
    assert device_fixture_refusal(_item(marked=False, adb="test_app_ops")) is None


def _device_tool(directory: Path) -> Path:
    tool = directory / "adb"
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)
    return tool


def test_a_device_tool_where_unit_tests_run_scripts_is_refused(tmp_path: Path):
    """Some tests run a script with PATH set to /usr/bin:/bin alone, past the tripwire: a
    distribution's adb there (apt's /usr/bin/adb) would reach the device."""
    tool = _device_tool(tmp_path)
    unit = _item(marked=False)

    refusal = system_path_refusal([unit], [tmp_path])

    assert refusal is not None and str(tool) in refusal
    assert system_path_refusal([unit], [tmp_path / "none"]) is None
    assert system_path_refusal([_item(marked=True)], [tmp_path]) is None


def test_the_system_path_is_checked_on_the_tests_collected(monkeypatch, tmp_path: Path):
    _device_tool(tmp_path)
    monkeypatch.setattr(conftest, "SYSTEM_PATH", (str(tmp_path),))

    with pytest.raises(pytest.UsageError, match="can reach a device"):
        conftest.pytest_collection_modifyitems(None, [_item(marked=False)])


def test_the_tripwire_outlives_the_session():
    """A child that outlives the session still finds the tripwire first on its PATH, so the
    end of the session leaves it in place: the rest of that PATH is never reached."""
    (directory,) = conftest.TRIPWIRE
    getattr(conftest, "pytest_unconfigure", lambda config: None)(None)

    assert tripwire_refusal(directory) is None


@pytest.mark.emulator
def test_a_test_marked_emulator_gets_the_real_adb(no_adb):
    found = shutil.which("adb")
    if found is None:
        pytest.skip("adb is not on PATH")
    assert no_adb is None and Path(found).parent not in conftest.TRIPWIRE
