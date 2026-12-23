"""The Gradle recorder's APK output fixtures: the AGP version, and ``unchanged_glob``.

No Gradle runs here: ``_run`` is faked and writes what a build would, into the
copy the recorder made, as in test_record_gradle_earlier_runs.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import record_gradle_fixtures as recorder

NOW = "2099-01-01T00:00:00Z"
APK = "out/app-debug.apk"
ASSEMBLE = [":app:assembleDebug"]


def _probe(**overrides) -> recorder.GradleFixture:
    fields = {
        "name": "probe",
        "args": ASSEMBLE,
        "description": "probe",
        "prime": True,
        "expect_success": True,
        "unchanged_glob": "out/*.apk",
    }
    return recorder.GradleFixture(**{**fields, **overrides})


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(recorder, "RECORDED_ROOT", tmp_path)
    monkeypatch.setattr(recorder, "_gradle_version", lambda _gradle: "8.13")
    monkeypatch.setattr(recorder, "_utc_stamp", lambda: NOW)
    return tmp_path / "gradle-8.13"


def _fake_gradle(monkeypatch, *, rewrite_on_rerun: bool) -> list[Path]:
    """A Gradle whose first run writes the APK and whose second may write it again."""
    copies: list[Path] = []

    def fake_run(_gradle, _fixture, cwd=None, env=None, args=None):
        apk = cwd / APK
        if not apk.exists():
            apk.parent.mkdir(parents=True, exist_ok=True)
            apk.write_bytes(b"first build")
        elif rewrite_on_rerun:
            apk.write_bytes(b"second build")
        copies.append(cwd)
        return "> Task :app:packageDebug\n", 0

    monkeypatch.setattr(recorder, "_run", fake_run)
    return copies


def _entry(corpus: Path, name: str) -> dict:
    manifest = json.loads((corpus / "MANIFEST.json").read_text(encoding="utf-8"))
    (entry,) = [e for e in manifest["fixtures"] if e["name"] == name]
    return entry


def test_an_output_the_rerun_reused_is_recorded_as_untouched_and_older(corpus, monkeypatch):
    copies = _fake_gradle(monkeypatch, rewrite_on_rerun=False)
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, _probe()])

    assert recorder.record("gradle", only={"probe"}) == 0

    assert len(copies) == 2 and len(set(copies)) == 1, "prime and record share one copy"
    assert _entry(corpus, "probe")["unchanged_by_run"] == {
        "path": APK,
        "same_bytes": True,
        "same_mtime": True,
        "older_than_run": True,
    }


def test_an_output_the_rerun_wrote_again_is_recorded_as_changed(corpus, monkeypatch):
    _fake_gradle(monkeypatch, rewrite_on_rerun=True)
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, _probe()])

    assert recorder.record("gradle", only={"probe"}) == 0

    measured = _entry(corpus, "probe")["unchanged_by_run"]
    assert measured["same_bytes"] is False
    assert measured["older_than_run"] is False


def test_a_watched_file_missing_before_the_run_records_nothing(corpus, monkeypatch, capsys):
    _fake_gradle(monkeypatch, rewrite_on_rerun=False)
    probe = _probe(unchanged_glob="out/*.aab")
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, probe])

    assert recorder.record("gradle", only={"probe"}) == 1

    assert not list(corpus.glob("probe*"))
    assert "before the run" in capsys.readouterr().err


def test_an_android_scaffold_s_entries_name_its_agp_version(corpus, monkeypatch):
    _fake_gradle(monkeypatch, rewrite_on_rerun=False)
    probe = _probe(scaffold=recorder.COMPOSE)
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, probe])
    monkeypatch.setenv("ANDROID_HOME", "/sdk")

    assert recorder.record("gradle", only={"probe"}) == 0

    assert _entry(corpus, "probe")["agp_version"] == recorder._agp_version(recorder.COMPOSE)


def test_a_plain_gradle_scaffold_s_entries_name_no_agp(corpus, monkeypatch):
    _fake_gradle(monkeypatch, rewrite_on_rerun=False)
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, _probe()])

    assert recorder.record("gradle", only={"probe"}) == 0

    assert "agp_version" not in _entry(corpus, "probe")


@pytest.mark.parametrize(
    ("plugins", "expected"),
    [
        ("plugins {\n    id 'com.android.application' version '8.13.2' apply false\n}\n", "8.13.2"),
        ("plugins {\n    id 'com.android.library' version '8.7.0' apply false\n}\n", "8.7.0"),
    ],
)
def test_the_agp_version_is_the_one_the_plugins_block_applies(tmp_path, plugins, expected):
    (tmp_path / "build.gradle").write_text(plugins, encoding="utf-8")

    assert recorder._agp_version(tmp_path) == expected


@pytest.mark.parametrize(
    "plugins",
    [
        "plugins {\n    id 'org.jetbrains.kotlin.android' version '2.4.0' apply false\n}\n",
        "plugins {\n"
        "    id 'com.android.application' version '8.13.2' apply false\n"
        "    id 'com.android.library' version '8.7.0' apply false\n"
        "}\n",
    ],
    ids=["no AGP", "two versions"],
)
def test_a_script_naming_no_agp_version_or_two_is_refused(tmp_path, plugins):
    (tmp_path / "build.gradle").write_text(plugins, encoding="utf-8")

    with pytest.raises(ValueError, match="AGP versions"):
        recorder._agp_version(tmp_path)


def _leaving(monkeypatch, files: dict[str, bytes]) -> None:
    """A Gradle that leaves ``files`` in the copy it ran in."""

    def fake_run(_gradle, _fixture, cwd=None, env=None, args=None):
        for relative, held in files.items():
            (cwd / relative).parent.mkdir(parents=True, exist_ok=True)
            (cwd / relative).write_bytes(held)
        return "> Task :app:packageDebug\n", 0

    monkeypatch.setattr(recorder, "_run", fake_run)


def test_a_snapshot_holds_each_matched_file_s_text_and_names_the_others(corpus, monkeypatch):
    _leaving(
        monkeypatch,
        {
            "out/apk/debug/app-debug.apk": b"\x00\xffnot text",
            "out/apk/debug/output-metadata.json": b'{"version": 3}\n',
            "out/pointer/redirect.txt": b"#- File Locator -\n",
            "out/unmatched/notes.txt": b"left out\n",
        },
    )
    probe = _probe(
        prime=False,
        unchanged_glob=None,
        fresh_copy=True,
        snapshot_globs=("out/apk/**/*", "out/pointer/**/*", "nothing/here/**/*"),
        snapshot_fixture="probe_left",
    )
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, probe])

    assert recorder.record("gradle", only={"probe"}) == 0

    assert json.loads((corpus / "probe_left.json").read_text(encoding="utf-8")) == {
        "out/apk/debug/app-debug.apk": None,
        "out/apk/debug/output-metadata.json": '{"version": 3}\n',
        "out/pointer/redirect.txt": "#- File Locator -\n",
    }
    entry = _entry(corpus, "probe_left")
    assert entry["produced_by"] == "probe"
    assert entry["snapshot_globs"] == list(probe.snapshot_globs)


def test_a_snapshot_asked_for_by_its_own_name_runs_the_build_that_writes_it(corpus, monkeypatch):
    """A later fixture is recorded first, so the manifest is merged, not started."""
    _leaving(monkeypatch, {"out/apk/debug/output-metadata.json": b'{"version": 3}\n'})
    probe = _probe(
        prime=False,
        unchanged_glob=None,
        fresh_copy=True,
        snapshot_globs=("out/apk/**/*",),
        snapshot_fixture="probe_left",
    )
    later = _probe(name="probe_later", prime=False, unchanged_glob=None, fresh_copy=True)
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, probe, later])
    assert recorder.record("gradle", only={"probe_later"}) == 0
    assert not (corpus / "probe.txt").exists()

    assert recorder.record("gradle", only={"probe_left"}) == 0

    assert (corpus / "probe.txt").is_file()
    assert (corpus / "probe_left.json").is_file()
    manifest = json.loads((corpus / "MANIFEST.json").read_text(encoding="utf-8"))
    names = [entry["name"] for entry in manifest["fixtures"]]
    # A sidecar comes right after the fixture that wrote it, wherever that sorts.
    assert names == ["probe", "probe_left", "probe_later"]


def test_every_sidecar_is_listed_under_the_fixture_that_writes_it(monkeypatch, capsys):
    monkeypatch.setattr(recorder.sys, "argv", ["record_gradle_fixtures.py", "--list"])

    recorder.main()

    listed = capsys.readouterr().out.splitlines()
    sidecars = [
        (sidecar, fixture.name)
        for fixture in recorder.FIXTURES
        for sidecar in (fixture.results_fixture, fixture.tree_fixture, fixture.snapshot_fixture)
        if sidecar is not None
    ]
    assert ("apk_located_debug", "assemble_debug_located") in sidecars
    for sidecar, parent in sidecars:
        assert f"  {sidecar}  (written by {parent})" in listed
    assert dict(sidecars) == recorder._sidecar_parents()


def test_a_snapshot_that_matches_no_file_records_nothing(corpus, monkeypatch, capsys):
    _leaving(monkeypatch, {"out/apk/debug/app-debug.apk": b""})
    probe = _probe(
        prime=False,
        unchanged_glob=None,
        fresh_copy=True,
        snapshot_globs=("elsewhere/**/*",),
        snapshot_fixture="probe_left",
    )
    monkeypatch.setattr(recorder, "FIXTURES", [*recorder.FIXTURES, probe])

    assert recorder.record("gradle", only={"probe"}) == 1

    assert not list(corpus.glob("probe*"))
    assert "matched no file" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("property_arg", "admitted"),
    [
        ("-Pandroid.injected.apk.location=../apk-elsewhere", True),
        ("-Pandroid.injected.build.abi=x86_64", True),
        ("-Pandroid.injected.invoked.from.ide=true", False),
        ("-Pandroid.injected.build.api=35", False),
    ],
)
def test_only_the_enumerated_injected_options_reach_gradle(property_arg, admitted):
    refusal = recorder._args_refusal(_probe(args=[*ASSEMBLE, property_arg]))

    assert (refusal is None) is admitted
    assert admitted or property_arg in refusal


def test_the_apk_fixtures_run_only_enumerated_args_and_reach_no_device():
    apk_fixtures = [f for f in recorder.FIXTURES if f.name.startswith("assemble_")]

    assert len(apk_fixtures) == 15
    assert recorder._args_refusals(apk_fixtures) == []
    for fixture in apk_fixtures:
        assert fixture.android_serial is None, fixture.name
        for run in (*fixture.earlier_runs, fixture.args):
            assert not set(run) & recorder.DEVICE_TASKS, fixture.name
