"""Pytest bootstrap.

`pythonpath` is configured in pyproject.toml so tests can `import common.*`
without sys.path mangling. Fixtures here mock adb/subprocess so unit tests run
without a connected device or emulator.

Two conventions this file enforces:

1. **Parser tests read recorded tool output, never inline literals.** Use the
   ``recorded`` fixture. See ``tests/record_fixtures.py`` for why: the repo's
   defining bug class is code and tests both written against *imagined* adb and
   gradle output, which keeps the suite green while the script does nothing.

2. **Tests needing a real device are marked ``@pytest.mark.emulator``** and are
   deselected by default (see ``addopts`` in pyproject.toml). Run them with
   ``pytest -m emulator``.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "android-emulator-skill" / "skills" / "android-emulator-skill" / "scripts"
RECORDED_ROOT = Path(__file__).resolve().parent / "fixtures" / "recorded"

# The profile carrying the complete fixture set. Other profiles hold whatever
# subset was safe or practical to capture on that device — a personal phone, for
# instance, should never have its logcat or screen contents committed.
PRIMARY_PROFILE = "emulator-api35"

RECORDED_DIR = RECORDED_ROOT / PRIMARY_PROFILE


def _available_profiles() -> list[str]:
    """Device profiles that have been recorded, primary first.

    ``recorded/`` also holds non-device profiles (Gradle output, keyed by Gradle
    version). Those are identified by their manifest — a device profile records
    a ``device`` block — so a tool profile is not parameterised into tests that
    only make sense for a device.
    """
    names = []
    for path in sorted(RECORDED_ROOT.iterdir()):
        manifest = path / "MANIFEST.json"
        if not path.is_dir() or not manifest.exists():
            continue
        if "device" in json.loads(manifest.read_text(encoding="utf-8")):
            names.append(path.name)
    return sorted(names, key=lambda n: (n != PRIMARY_PROFILE, n))


@pytest.fixture
def scripts_dir() -> Path:
    """Absolute path to the skill's scripts directory."""
    return SCRIPTS_DIR


class RecordedFixtures:
    """Accessor for verbatim tool output under ``tests/fixtures/recorded/``.

    Deliberately fails loudly on a missing fixture, naming the exact command
    needed to record it. A test that silently skips because ground truth is
    absent is the same failure mode as a test that asserts imagined output.
    """

    def __init__(self, root: Path) -> None:
        self._root = root

    def text(self, name: str) -> str:
        """Return one recorded fixture verbatim.

        Args:
            name: Fixture name with or without extension, e.g. ``logcat_threadtime``.

        Raises:
            pytest.fail: if the fixture has not been recorded.
        """
        candidates = (
            [self._root / name]
            if "." in name
            else [self._root / f"{name}.txt", self._root / f"{name}.xml"]
        )
        for path in candidates:
            if path.exists():
                return path.read_text(encoding="utf-8")
        pytest.fail(
            f"Recorded fixture '{name}' is missing.\n"
            f"Boot an emulator and run:\n"
            f"    python tests/record_fixtures.py --only {name.split('.', maxsplit=1)[0]}\n"
            f"Do not substitute a hand-written literal — that is the bug class "
            f"this directory exists to prevent."
        )

    def data(self, name: str) -> bytes:
        """Return one recorded BINARY fixture, byte for byte.

        For artifacts that are not text -- ``am_profile_hang.trace`` is an ART
        method trace whose record stream is little-endian integers -- so no
        decoding and no newline handling may touch them.

        Args:
            name: File name including its extension, e.g. ``am_profile_hang.trace``.

        Raises:
            pytest.fail: if the fixture has not been recorded.
        """
        path = self._root / name
        if path.exists():
            return path.read_bytes()
        pytest.fail(
            f"Recorded fixture '{name}' is missing.\n"
            f"Boot an emulator and run:\n"
            f"    python tests/record_fixtures.py --only {name.split('.', maxsplit=1)[0]}"
        )

    def lines(self, name: str) -> list[str]:
        """Return a recorded fixture split into lines, trailing blank removed."""
        return self.text(name).splitlines()

    def has(self, name: str) -> bool:
        """Whether this profile recorded that fixture.

        Profiles legitimately differ: a personal phone should not have its
        logcat or screen contents committed, so those exist only for the
        emulator profile.
        """
        stem = name.split(".", maxsplit=1)[0]
        return any((self._root / f"{stem}{ext}").exists() for ext in (".txt", ".xml"))

    @property
    def name(self) -> str:
        """Profile directory name, e.g. ``pixel4xl-api33``."""
        return self._root.name

    @property
    def manifest(self) -> dict:
        """Provenance for the recorded set: device, API level, per-fixture command."""
        path = self._root / "MANIFEST.json"
        if not path.exists():
            pytest.fail(
                "tests/fixtures/recorded/MANIFEST.json is missing. "
                "Run `python tests/record_fixtures.py` against a booted device."
            )
        return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def recorded() -> RecordedFixtures:
    """Verbatim tool output from the primary (complete) device profile.

    Example:
        def test_parser_handles_real_logcat(recorded):
            parsed = [parse_logcat_line(ln) for ln in recorded.lines("logcat_threadtime")]
            assert any(p for p in parsed), "parser matched nothing against real output"
    """
    return RecordedFixtures(RECORDED_DIR)


@pytest.fixture(scope="session")
def recorded_anywhere():
    """Look a fixture up in whichever profile recorded it.

    For output produced by the *host* adb client rather than by a device --
    "error: device 'x' not found", for instance -- which is identical whatever
    is attached and so has no natural device profile. Still fails loudly when
    the fixture exists nowhere, rather than skipping.
    """

    def _find(name: str) -> str:
        for profile in _available_profiles():
            accessor = RecordedFixtures(RECORDED_ROOT / profile)
            if accessor.has(name):
                return accessor.text(name)
        pytest.fail(
            f"Recorded fixture '{name}' is missing from every profile.\n"
            f"Record it with: python tests/record_fixtures.py --only {name}"
        )

    return _find


@pytest.fixture(scope="session")
def recorded_gradle():
    """Verbatim Gradle output, by fixture name.

    The Gradle corpus is keyed by Gradle version rather than by device, so it
    is not a device profile and ``recorded`` does not reach it. Same rule
    though: a parser test consumes these files and never a literal. Recorded by
    ``tests/record_gradle_fixtures.py`` from the checked-in scaffolds under
    ``tests/fixtures/scaffold/``.

    ``version`` reaches another Gradle's corpus -- for output only an older
    Gradle prints, such as 7.5.1 refusing ``--rerun``.
    """

    def _load(name: str, version: str = "8.13") -> str:
        root = RECORDED_ROOT / f"gradle-{version}"
        # Not every Gradle fixture is a build log: the JUnit XML is a file the
        # build *writes*, so the corpus holds .xml as well as .txt.
        candidates = [root / name] if "." in name else [root / f"{name}.txt", root / f"{name}.xml"]
        for path in candidates:
            if path.exists():
                return path.read_text(encoding="utf-8")
        pytest.fail(
            f"Gradle fixture '{name}' is missing.\n"
            f"Run: python tests/record_gradle_fixtures.py\n"
            f"Do not substitute a hand-written literal — that is the bug "
            f"class this directory exists to prevent."
        )

    return _load


@pytest.fixture(scope="session")
def recorded_gpx():
    """A GPX document gpxpy wrote, verbatim, by file name.

    For input this skill READS but nothing in the Android toolchain produces:
    the GPX ``location.py --gpx`` replays. Recorded by
    ``tests/record_gpx_fixtures.py`` (run through uvx; ``gpxpy-<version>/
    MANIFEST.json`` holds the command, the version and the route). Like
    ``recorded_gradle``, a tool corpus rather than a device profile.
    """

    def _load(name: str, version: str = "1.6.2") -> str:
        return RecordedFixtures(RECORDED_ROOT / f"gpxpy-{version}").text(name)

    return _load


@pytest.fixture(params=_available_profiles())
def any_profile(request) -> RecordedFixtures:
    """Each recorded device profile in turn.

    For invariants that must hold on *every* Android version we have evidence
    for — chiefly "this command does not exist". A subcommand absent on one API
    level but present on another is exactly the kind of drift that a
    single-device fixture set hides.

    Profiles hold different subsets, so use ``has()`` to skip cleanly rather
    than failing on a fixture that device never recorded.
    """
    return RecordedFixtures(RECORDED_ROOT / request.param)


NO_ADB_MESSAGE = "unit tests run without adb (tests/conftest.py, no_adb)"

# The fixtures here that reach a real device. Only a test marked `emulator`
# may use one, directly or through another fixture: a session fixture is set
# up before the guard below begins, so the refusal is at collection.
DEVICE_FIXTURES = ("adb", "live_device", "emulator_only_device")

_REAL_PATH = os.environ.get("PATH", "")
_RECORD = pytest.StashKey[Path]()
_RECORDS = itertools.count()
# The tripwire's directory, once pytest_configure has made and run it.
TRIPWIRE: list[Path] = []

# The directories some unit tests hand a script as its whole PATH, and the
# tools that reach a device from them (system_path_refusal).
SYSTEM_PATH = ("/usr/bin", "/bin")
DEVICE_TOOLS = ("adb", "fastboot", "emulator")


def make_tripwire(directory: Path) -> Path:
    """An ``adb`` in ``directory`` that refuses, after appending its argv to $NO_ADB_RECORD.

    It runs only shell builtins, so it records whatever PATH its caller left
    it. A call with no $NO_ADB_RECORD goes to ``directory/stray``, which the
    end of the session checks.
    """
    stray = directory / "stray"
    script = directory / "adb"
    script.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "$*" >> "${{NO_ADB_RECORD:-{stray}}}"\n'
        f"echo 'error: {NO_ADB_MESSAGE}; mark the test emulator to reach a device' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def tripwire_refusal(directory: Path) -> str | None:
    """Why the tripwire in ``directory`` cannot guard, or None once it ran and recorded a call.

    A directory mounted noexec takes the chmod and refuses the run, and a
    PATH lookup then goes on to the real adb. So it is run once, by absolute
    path and with no PATH at all, before any test. A directory whose path
    holds the PATH separator is split on PATH, so it is refused first.
    """
    if os.pathsep in str(directory):
        return f"its path holds {os.pathsep!r}, which PATH splits at"
    probe = directory / "probe"
    probe.unlink(missing_ok=True)
    try:
        ran = subprocess.run(
            [str(directory / "adb"), "probe"],
            env={"NO_ADB_RECORD": str(probe)},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"it could not be run ({error})"
    recorded = probe.read_text(encoding="utf-8") if probe.exists() else ""
    probe.unlink(missing_ok=True)
    if ran.returncode != 1 or recorded != "probe\n" or NO_ADB_MESSAGE not in ran.stderr:
        return f"it exited {ran.returncode} and recorded {recorded!r}"
    return None


def device_fixture_refusal(item) -> str | None:
    """Why ``item`` may not run: it uses a device fixture of this file, unmarked."""
    if item.get_closest_marker("emulator") is not None:
        return None
    defs = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", {})
    used = [
        name
        for name in DEVICE_FIXTURES
        if any(getattr(d.func, "__module__", None) == __name__ for d in defs.get(name, ())[-1:])
    ]
    if not used:
        return None
    return (
        f"{item.nodeid} uses {', '.join(used)}, which reach a real device, without "
        "@pytest.mark.emulator"
    )


def system_path_refusal(items, directories) -> str | None:
    """Why the unit tests among ``items`` cannot run here: a device tool in ``directories``.

    Some unit tests run a script with PATH set to those directories alone
    (``/usr/bin:/bin``), past the tripwire, so a distribution's adb there
    (apt's ``/usr/bin/adb``) would reach the device.
    """
    if all(item.get_closest_marker("emulator") is not None for item in items):
        return None
    found = [
        str(Path(directory) / tool)
        for directory in directories
        for tool in DEVICE_TOOLS
        if (Path(directory) / tool).is_file() and os.access(Path(directory) / tool, os.X_OK)
    ]
    if not found:
        return None
    return (
        f"{', '.join(found)} can reach a device, and unit tests run scripts with PATH set to "
        f"{os.pathsep.join(map(str, directories))} alone, past the adb tripwire. Run them where "
        "no device tool is installed in those directories."
    )


def pytest_configure(config):
    # Never removed: a child that outlives the session still finds it first on
    # its PATH, ahead of the real adb. The system's temp cleaner takes it.
    directory = Path(tempfile.mkdtemp(prefix="no-adb-"))
    make_tripwire(directory)
    why = tripwire_refusal(directory)
    if why is not None:
        raise pytest.UsageError(
            f"the adb tripwire in {directory} cannot keep unit tests off a device: {why}. "
            "Point TMPDIR at a directory that allows running files."
        )
    TRIPWIRE[:] = [directory]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """After -m and -k have deselected: what is left is what runs."""
    refused = [why for item in items if (why := device_fixture_refusal(item))]
    if (why := system_path_refusal(items, SYSTEM_PATH)) is not None:
        refused.append(why)
    if refused:
        raise pytest.UsageError("\n".join(refused))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    """A unit test runs as CI runs it, where no device answers: its adb is a tripwire.

    The scripts run ``adb`` from PATH, in process and in a child alike, so an
    ``adb`` first on PATH that refuses, and records what it was asked, keeps
    an unmarked test off whatever device is attached. It is set here rather
    than through the test's own monkeypatch, which a test may undo, and
    before the test's fixtures, so a fixture's call is the test's too. Three
    specs once passed only because an emulator answered their boot read, and
    25 more read an attached device's window or listing.
    """
    if item.get_closest_marker("emulator") is None and TRIPWIRE:
        (directory,) = TRIPWIRE
        record = directory / f"ran-{next(_RECORDS)}"
        item.stash[_RECORD] = record
        os.environ["NO_ADB_RECORD"] = str(record)
        os.environ["PATH"] = f"{directory}{os.pathsep}{_REAL_PATH}"
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """The test fails if its tripwire was run; a device's transport is no later test's."""
    try:
        return (yield)
    finally:
        os.environ["PATH"] = _REAL_PATH
        os.environ.pop("NO_ADB_RECORD", None)
        bound = sys.modules.get("common.adb_exec")
        if bound is not None:
            bound.unbind_transports()
        record = item.stash.get(_RECORD, None)
        if record is not None and record.exists():
            calls = record.read_text(encoding="utf-8").splitlines()
            record.unlink()
            pytest.fail(
                f"this unit test ran adb {calls}, which reaches a real device when one is "
                "attached; mock the call, or mark the test emulator",
                pytrace=False,
            )


def pytest_sessionfinish(session, exitstatus):
    """A call after its test ended (a process that outlived it) fails the session."""
    for directory in TRIPWIRE:
        late = sorted(path.name for path in directory.glob("ran-*"))
        late += ["stray"] if (directory / "stray").exists() else []
        if late:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(
                    f"adb was run after its test ended ({', '.join(late)} in {directory}): a "
                    "process outlived the test that started it",
                    red=True,
                )


@pytest.fixture
def no_adb(request) -> Path | None:
    """This test's record of adb calls (the tripwire's), or None for a test marked emulator."""
    return request.node.stash.get(_RECORD, None)


@pytest.fixture(scope="session")
def adb() -> str:
    """Path to a working `adb`, skipping the test if none is on PATH."""
    path = shutil.which("adb")
    if not path:
        pytest.skip("adb not on PATH")
    return path


def booted_serials(listing: str) -> list[str]:
    """Serials `adb devices` reports in the `device` state, in its order."""
    # The state is the second column in both shapes: `adb devices` stops
    # there, `adb devices -l` goes on to product, model and transport id.
    rows = [line.split() for line in listing.splitlines()[1:]]
    return [row[0] for row in rows if len(row) >= 2 and row[1] == "device"]


def emulator_serials(serials: list[str]) -> list[str]:
    """The serials that are provably emulators: the ones adb names `emulator-<port>`.

    By serial alone; device_utils.is_emulator states the limit that leaves.
    """
    return [serial for serial in serials if re.fullmatch(r"emulator-\d+", serial)]


def emulator_with_package(adb: str, listing: str, package: str, run=subprocess.run) -> str | None:
    """The first booted EMULATOR that has ``package`` installed, or None.

    For a live test that needs an app and will then drive it. Only emulators
    are asked: a phone listed first, with the same package on it, is neither
    queried nor returned, so its serial never reaches an adb command line.
    """
    for serial in emulator_serials(booted_serials(listing)):
        packages = run(
            [adb, "-s", serial, "shell", "pm", "list", "packages", package],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if package in packages.stdout:
            return serial
    return None


@pytest.fixture(scope="session")
def live_device(adb: str) -> str:
    """Serial of a booted device, or skip.

    Only for tests marked ``@pytest.mark.emulator``. Every call here is bounded:
    an unbounded adb call wedges the connection for every later test, which is
    the same defect class the skill itself ships.
    """
    try:
        result = subprocess.run(
            [adb, "devices"], capture_output=True, text=True, timeout=20, check=False
        )
    except subprocess.TimeoutExpired:
        pytest.skip("adb devices timed out")

    serials = booted_serials(result.stdout)
    if not serials:
        pytest.skip("no booted device; start one and re-run with -m emulator")

    # Prefer an emulator, always. These tests tap, swipe, press keys, take
    # screenshots and send SMS, and `adb devices` lists a physical phone before
    # `emulator-5554`, so taking serials[0] pointed the whole lane at whatever
    # handset a developer happened to have plugged in. That has already
    # happened once in this project.
    #
    # A physical device is used only when it is the ONLY thing attached, which
    # is a deliberate choice by whoever attached it.
    emulators = emulator_serials(serials)
    if emulators:
        return emulators[0]

    return serials[0]


@pytest.fixture(scope="session")
def emulator_only_device(live_device: str) -> str:
    """A booted EMULATOR, skipping rather than falling back to a phone.

    For tests whose side effects must never reach a real handset -- sending an
    SMS into someone's inbox, loading a snapshot, wiping state -- and for
    anything going through the emulator console, which a physical device does
    not have at all (`adb emu` there exits 1 and prints nothing).
    """
    if not emulator_serials([live_device]):
        pytest.skip(
            f"only a physical device ({live_device}) is attached. This test has "
            f"side effects that must not reach a real handset; boot an emulator."
        )
    return live_device
