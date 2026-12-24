"""Which APK a build produced, and the applicationId it installs as (v0.11.0, PR 4).

``build_and_test --run`` installs what the build it just ran produced. Nothing
on disk says which APK that is: an unchanged rerun reuses an old file, an
earlier build of another variant leaves its APK beside the new one, a module
can build somewhere other than ``<module>/build``, and AGP can put a variant's
APK somewhere other than ``outputs/apk`` while an older one stays there
(tests/test_run_recordings.py pins each). The resolver's rule is the build's
own account, read from the log of one Gradle invocation:

* the packaging task it completed -- ``> Task :app:packageDebug``, executed or
  ``UP-TO-DATE``;
* where the module builds, asked in that same invocation and printed under the
  question's own task header, in a block read line for line;
* AGP's pointer below that directory, written by a task in the same log, to
  the variant's ``output-metadata.json``, which names the one APK and the
  ``applicationId``.

Anything else is refused with a reason, never guessed among. Every log and
every file here is a recording (tests/fixtures/recorded/gradle-8.13). What a
located build left on disk is its ``apk_located_*`` snapshot, put back under a
temporary project: each recorded text as it was, and every other file (an APK
is recorded by name only) empty. A case no recording holds -- a second module,
a damaged file -- is made from a recording by one stated change, and the
change is checked before it is used.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fake_toolchain import printed_command

import gradle.builder as builder_mod
from common import cli
from gradle import BuildRunner
from gradle.artifacts import (
    ApkRequest,
    ArtifactRefusal,
    TaskLine,
    build_dir_question,
    is_located,
    task_lines,
)

METADATA = "output-metadata.json"
PACKAGE = "com.example.composefixture"
BUILD_ID = "build-20261214-101500-0a1b2c3d"
# What the recorder writes in place of the directory a build ran in.
SCAFFOLD = "/scaffold"
QUESTION = [":app:properties", "--property", "buildDir"]

# Located builds: asked, in the build's own invocation, where :app builds.
# build -> (its log, the snapshot of what it left on disk)
BUILDS = {
    "debug": ("assemble_debug_located", "apk_located_debug"),
    "rerun": ("assemble_debug_located_rerun", "apk_located_debug_rerun"),
    "release": ("assemble_release_located_after_debug", "apk_located_release_after_debug"),
    "flavored": ("assemble_flavored_debug_located", "apk_located_flavored_debug"),
    "splits": ("assemble_abi_splits_debug_located", "apk_located_abi_splits_debug"),
    "moved": ("assemble_debug_located_moved_build_dir", "apk_located_moved_build_dir"),
    "apk_location": ("assemble_debug_located_apk_location", "apk_located_apk_location"),
    "build_abi": ("assemble_debug_located_build_abi", "apk_located_build_abi"),
}
# The same builds as PR 2 recorded them: no question asked.
UNLOCATED = {
    "debug": "assemble_debug",
    "rerun": "assemble_debug_rerun",
    "release": "assemble_release_after_debug",
    "flavored": "assemble_flavored_debug",
    "splits": "assemble_abi_splits_debug",
}

OUTPUTS = Path("app", "build", "outputs", "apk")
# The rule Gradle prints above and below a report's banner.
RULE = "-" * 60


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An empty project directory, named as the resolver names paths: links followed."""
    path = tmp_path.resolve() / "proj"
    path.mkdir()
    return path


def _edited(text: str, old: str, new: str) -> str:
    """``text`` with its one ``old`` replaced by ``new``; the change is checked, not assumed."""
    assert text.count(old) == 1, f"{old!r} is in the recording {text.count(old)} times"
    changed = text.replace(old, new)
    assert changed != text
    assert not new or new in changed
    return changed


def _placed(log: str, project: Path) -> str:
    """A recorded log as if the build had run in ``project``."""
    assert f"buildDir: {SCAFFOLD}/app/" in log
    placed = log.replace(SCAFFOLD, str(project))
    assert f"buildDir: {project}/app/" in placed
    assert SCAFFOLD not in placed.replace(str(project), "")
    return placed


def _log(build: str, recorded_gradle, project: Path | None = None) -> str:
    """A located build's log; with ``project``, as if the build had run there."""
    log = recorded_gradle(BUILDS[build][0])
    return log if project is None else _placed(log, project)


def _built(log: str, project: Path, module: str = ":app") -> Path:
    return ApkRequest(variant="debug").build_directory(log, module, project)


def _left(build: str, recorded_gradle) -> dict[str, str | None]:
    """What a located build left on disk: each file's path to its text, or to None."""
    return json.loads(recorded_gradle(f"{BUILDS[build][1]}.json"))


def _materialize(project: Path, build: str, recorded_gradle) -> None:
    for relative, text in _left(build, recorded_gradle).items():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text or "", encoding="utf-8")


def _pointer(project: Path, variant: str = "debug", build_dir: str = "app/build") -> Path:
    task = f"create{variant[:1].upper()}{variant[1:]}ApkListingFileRedirect"
    return project.joinpath(
        build_dir, "intermediates", "apk_ide_redirect_file", variant, task, "redirect.txt"
    )


def _files(project: Path) -> dict[str, Path]:
    """The three files the located debug build's account leads through."""
    return {
        "pointer": _pointer(project),
        "metadata": project / OUTPUTS / "debug" / METADATA,
        "apk": project / OUTPUTS / "debug" / "app-debug.apk",
    }


def _rewrite(metadata: Path, change) -> None:
    """Apply ``change`` to a materialized metadata file."""
    document = json.loads(metadata.read_text(encoding="utf-8"))
    change(document)
    metadata.write_text(json.dumps(document), encoding="utf-8")


def _refused(reason: str, call) -> ArtifactRefusal:
    with pytest.raises(ArtifactRefusal) as caught:
        call()
    assert caught.value.reason == reason, f"{caught.value.reason}: {caught.value}"
    assert caught.value.remedy.strip(), "a refusal with nothing to do next"
    return caught.value


def _resolve(project: Path, build: str, recorded_gradle, variant: str, module: str | None = None):
    _materialize(project, build, recorded_gradle)
    request = ApkRequest(variant=variant, module=module)
    return request.resolve(_log(build, recorded_gradle, project), project)


def _debug(project: Path, recorded_gradle) -> tuple[ApkRequest, str]:
    """The located debug build put back under ``project``: the request and the log."""
    _materialize(project, "debug", recorded_gradle)
    return ApkRequest(variant="debug"), _log("debug", recorded_gradle, project)


# --- The build's log: which packaging task it completed ----------------------


@pytest.mark.parametrize(
    "name", sorted([log for log, _ in BUILDS.values()] + list(UNLOCATED.values()))
)
def test_every_task_line_of_a_recorded_build_is_read(name, recorded_gradle):
    log = recorded_gradle(name)

    tasks = task_lines(log)

    printed = [line for line in log.splitlines() if line.startswith("> Task ")]
    assert len(tasks) == len(printed) > 30
    assert {task.module for task in tasks} == {":app"}
    assert [f"> Task {task.path} {task.outcome}".rstrip() for task in tasks] == printed


def test_a_task_line_s_outcome_is_the_word_gradle_printed_after_it(recorded_gradle):
    first = {task.name: task.outcome for task in task_lines(_log("debug", recorded_gradle))}
    again = {task.name: task.outcome for task in task_lines(_log("rerun", recorded_gradle))}

    # Executed tasks print no word at all.
    assert first["packageDebug"] == ""
    assert again["packageDebug"] == "UP-TO-DATE"
    assert first["compileDebugShaders"] == "NO-SOURCE"
    assert first["checkKotlinGradlePluginConfigurationErrors"] == "SKIPPED"


def test_the_packaging_task_of_a_debug_build_is_found_without_a_module(recorded_gradle):
    task = ApkRequest(variant="debug").packaging_task(_log("debug", recorded_gradle))

    assert task == TaskLine(module=":app", name="packageDebug", outcome="")
    assert task.path == ":app:packageDebug"


@pytest.mark.parametrize("build", sorted(UNLOCATED))
def test_the_question_changes_nothing_about_which_task_packaged(build, recorded_gradle):
    variant = {"release": "release", "flavored": "proDebug"}.get(build, "debug")
    request = ApkRequest(variant=variant)

    asked = request.packaging_task(_log(build, recorded_gradle))

    assert asked == request.packaging_task(recorded_gradle(UNLOCATED[build]))


def test_resource_packaging_is_not_the_apk_s_packaging_task(recorded_gradle):
    log = _log("debug", recorded_gradle)
    assert "> Task :app:packageDebugResources" in log.splitlines()

    assert ApkRequest(variant="debug").packaging_task(log).name == "packageDebug"


def test_an_unchanged_rerun_s_up_to_date_packaging_task_counts(recorded_gradle):
    task = ApkRequest(variant="debug").packaging_task(_log("rerun", recorded_gradle))

    assert task == TaskLine(module=":app", name="packageDebug", outcome="UP-TO-DATE")


@pytest.mark.parametrize("module", [":app", "app"])
def test_a_named_module_s_packaging_task_is_the_one_read(module, recorded_gradle):
    """Two modules packaged the variant: the recorded line, and it again for ``:wear``."""
    line = "> Task :app:packageDebug\n"
    log = _edited(_log("debug", recorded_gradle), line, f"{line}\n> Task :wear:packageDebug\n")
    request = ApkRequest(variant="debug", module=module)

    assert request.module == ":app"
    assert request.packaging_task(log).path == ":app:packageDebug"


@pytest.mark.parametrize(
    "header",
    [
        "> Task :wear app:packageDebug",
        "> Task :wear:packageDebug UP-TO-DATE extra",
        "> Task :wear app:packageFreeDebug",
        "> Task :wear app:packageCaféDebug",
    ],
)
def test_a_packaging_header_this_does_not_read_is_refused_not_passed_over(header, recorded_gradle):
    """``> Task :wear app:packageDebug`` once read as ``:wear`` with an outcome of
    ``app:packageDebug``, so ``:app`` was chosen alone. A header is a task path and one of
    Gradle's outcomes, or it is not read, and one that names the packaging task is refused."""
    line = "> Task :app:packageDebug\n"
    log = _edited(_log("debug", recorded_gradle), line, f"{line}\n{header}\n")

    refusal = _refused(
        "several_candidates", lambda: ApkRequest(variant="debug").packaging_task(log)
    )

    assert ":app:packageDebug" in refusal.candidates


@pytest.mark.parametrize("module", [None, ":app"])
def test_an_unread_header_that_packages_no_application_is_passed_over(module, recorded_gradle):
    """``packageDebugResources`` packages a library's resources, not an APK: a header naming
    it is no candidate, read or not, with or without --module."""
    line = "> Task :app:packageDebug\n"
    log = _edited(
        _log("debug", recorded_gradle), line, f"{line}> Task :my lib:packageDebugResources\n"
    )

    task = ApkRequest(variant="debug", module=module).packaging_task(log)

    assert task.path == ":app:packageDebug"


def test_an_unread_header_of_another_module_is_passed_over_when_the_module_is_named(
    recorded_gradle,
):
    line = "> Task :app:packageDebug\n"
    log = _edited(_log("debug", recorded_gradle), line, f"{line}> Task :wear app:packageDebug\n")

    task = ApkRequest(variant="debug", module=":app").packaging_task(log)

    assert task.path == ":app:packageDebug"


def test_an_unread_header_of_the_named_module_is_still_refused(recorded_gradle):
    """Caught before --module was respected, and still: the named module's own packaging
    task, printed in a shape this does not read, is not passed over."""
    line = "> Task :app:packageDebug\n"
    header = "> Task :app:packageDebug UP-TO-DATE extra"
    log = _edited(_log("debug", recorded_gradle), line, f"{line}{header}\n")

    _refused(
        "several_candidates",
        lambda: ApkRequest(variant="debug", module=":app").packaging_task(log),
    )


def test_one_module_s_build_type_beside_another_s_flavors_is_not_chosen_between(recorded_gradle):
    """Without --module, `:wear:packageDebug` beside `:app`'s flavors is two applications.

    No recording builds two applications; the second module's line is added to
    the recorded flavored build's. The exact name must not win by being exact:
    `:app` packaged debug too, once per flavor.
    """
    line = "> Task :app:packageFreeDebug\n"
    both = _edited(_log("flavored", recorded_gradle), line, f"{line}\n> Task :wear:packageDebug\n")

    refusal = _refused(
        "several_candidates", lambda: ApkRequest(variant="debug").packaging_task(both)
    )

    assert refusal.candidates == [
        ":app:packageFreeDebug",
        ":app:packageProDebug",
        ":wear:packageDebug",
    ]
    assert "--module :app" in refusal.remedy and "--module :wear" in refusal.remedy
    # Naming the module is the remedy: :wear's task is read, :app's flavors are named.
    named = ApkRequest(variant="debug", module=":wear").packaging_task(both)
    assert named.path == ":wear:packageDebug"
    flavors = _refused(
        "several_candidates",
        lambda: ApkRequest(variant="debug", module=":app").packaging_task(both),
    )
    assert "--variant freeDebug" in flavors.remedy


def test_another_module_s_packaging_task_does_not_stand_in_for_the_named_one(recorded_gradle):
    request = ApkRequest(variant="debug", module=":wear")

    refusal = _refused(
        "unverified_provenance", lambda: request.packaging_task(_log("debug", recorded_gradle))
    )

    assert ":wear:packageDebug" in str(refusal)
    assert refusal.candidates == [":app:packageDebug"]


def test_a_build_of_another_variant_does_not_vouch_for_a_leftover_apk(project, recorded_gradle):
    """The recorded stale counterexample: a release build beside an older debug build.

    Everything the debug variant needs is on disk -- its pointer, its metadata,
    its APK. Only the log says this build produced none of it.
    """
    _materialize(project, "release", recorded_gradle)
    log = _log("release", recorded_gradle, project)
    assert "> Task :app:packageRelease" in log.splitlines()
    assert _pointer(project).is_file()
    assert (project / OUTPUTS / "debug" / METADATA).is_file()
    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()

    refusal = _refused(
        "unverified_provenance", lambda: ApkRequest(variant="debug").resolve(log, project)
    )

    assert "packageDebug" in str(refusal)


def test_a_build_type_of_a_flavored_project_is_refused_with_its_variants(recorded_gradle):
    """``assembleDebug`` with two flavors packages both; neither is ``debug``."""
    log = _log("flavored", recorded_gradle)

    refusal = _refused(
        "several_candidates", lambda: ApkRequest(variant="debug").packaging_task(log)
    )

    assert refusal.candidates == [":app:packageFreeDebug", ":app:packageProDebug"]
    assert "--variant freeDebug" in refusal.remedy
    assert "--variant proDebug" in refusal.remedy


@pytest.mark.parametrize("variant", ["proDebug", "ProDebug", "prodebug"])
def test_a_flavored_variant_has_its_own_packaging_task_however_it_is_cased(
    variant, recorded_gradle
):
    """Gradle resolves a miscased task name (gradle_miscased_variant_resolves)."""
    task = ApkRequest(variant=variant).packaging_task(_log("flavored", recorded_gradle))

    assert task.path == ":app:packageProDebug"


def test_a_flavor_that_could_not_be_decoded_is_not_offered_as_a_variant(recorded_gradle):
    """A suggested `--variant` must be one the next build can be matched by."""
    log = _log("flavored", recorded_gradle)
    lossy = _edited(log, "> Task :app:packageFreeDebug\n", "> Task :app:packageFr\ufffdeDebug\n")

    refusal = _refused(
        "unverified_provenance", lambda: ApkRequest(variant="debug").packaging_task(lossy)
    )

    assert "could not be decoded" in str(refusal)
    assert "\ufffd" not in refusal.remedy


@pytest.mark.parametrize("outcome", ["NO-SOURCE", "SKIPPED", "FAILED", "FROM-CACHE"])
def test_a_packaging_outcome_no_recording_vouches_for_is_refused(outcome, recorded_gradle):
    line = "> Task :app:packageDebug UP-TO-DATE\n"
    changed = _edited(_log("rerun", recorded_gradle), line, line.replace("UP-TO-DATE", outcome))

    refusal = _refused(
        "unverified_provenance", lambda: ApkRequest(variant="debug").packaging_task(changed)
    )

    assert outcome in str(refusal)


def test_a_packaging_task_printed_twice_is_refused(recorded_gradle):
    line = "> Task :app:packageDebug\n"
    twice = _edited(_log("debug", recorded_gradle), line, line * 2)
    assert twice.splitlines().count(line.strip()) == 2

    refusal = _refused(
        "unverified_provenance", lambda: ApkRequest(variant="debug").packaging_task(twice)
    )

    assert "2" in str(refusal)


def test_several_modules_packaging_the_variant_are_refused_by_name(recorded_gradle):
    """No recording builds two applications; the second module's line is the first's, renamed."""
    line = "> Task :app:packageDebug\n"
    other = line.replace(":app:", ":feature:wear:")
    both = _edited(_log("debug", recorded_gradle), line, line + other)

    refusal = _refused(
        "several_candidates", lambda: ApkRequest(variant="debug").packaging_task(both)
    )

    assert refusal.candidates == [":app:packageDebug", ":feature:wear:packageDebug"]
    assert "--module :app" in refusal.remedy
    assert "--module :feature:wear" in refusal.remedy
    # Naming one of them is the remedy, and it works.
    named = ApkRequest(variant="debug", module=":feature:wear").packaging_task(both)
    assert named == TaskLine(module=":feature:wear", name="packageDebug", outcome="")


def test_an_application_that_is_the_root_project_is_refused(recorded_gradle):
    """No recording has one, and ``--module`` cannot name the root: refused, not assumed."""
    log = _log("debug", recorded_gradle).replace("> Task :app:", "> Task :")
    assert "> Task :packageDebug" in log.splitlines()

    refusal = _refused(
        "root_project_application", lambda: ApkRequest(variant="debug").packaging_task(log)
    )

    assert ":packageDebug" in str(refusal)


def test_a_log_with_no_task_lines_vouches_for_nothing(recorded_gradle):
    """What ``-q`` leaves: recorded as the module-directory question's answer."""
    quiet = recorded_gradle("gradle_properties_project_dir")
    assert task_lines(quiet) == []

    _refused("unverified_provenance", lambda: ApkRequest(variant="debug").packaging_task(quiet))


# --- The same log: where the module builds ------------------------------------


def test_the_question_is_one_task_and_one_property():
    assert build_dir_question(":app") == QUESTION
    assert build_dir_question(":feature:login")[0] == ":feature:login:properties"


@pytest.mark.parametrize("build", sorted(BUILDS))
def test_the_build_s_own_log_says_where_the_module_builds(build, project, recorded_gradle):
    log = _log(build, recorded_gradle, project)

    assert is_located(log, ":app")
    assert _built(log, project) == project / "app" / ("out" if build == "moved" else "build")


def test_a_described_module_s_banner_carries_its_description(project, recorded_gradle):
    """Recorded with ``description = ...`` in the module's build script."""
    log = _placed(recorded_gradle("assemble_debug_located_described"), project)
    assert "Project ':app' - The scaffold application" in log.splitlines()

    assert _built(log, project) == project / "app" / "build"


def test_asked_after_a_build_the_question_is_the_last_task_and_only_its_block_is_read(
    project, recorded_gradle
):
    """Recorded (assemble_debug_located_rerun): Gradle's closing lines follow the answer.

    No header parts them from the block, and a ``buildDir:`` line among them
    is not an answer: the answer is read by its place under the header.
    """
    log = _log("rerun", recorded_gradle, project)
    assert [line for line in log.splitlines() if line.startswith("> Task ")][-1] == (
        "> Task :app:properties"
    )
    closing = "BUILD SUCCESSFUL in "
    stray = _edited(log, closing, f"buildDir: {project}/elsewhere\n{closing}")

    assert _built(log, project) == project / "app" / "build"
    assert _built(stray, project) == project / "app" / "build"


@pytest.mark.parametrize("outcome", ["SKIPPED", "UP-TO-DATE", "FAILED"])
def test_the_question_s_task_must_have_executed(outcome, project, recorded_gradle):
    """The block is whole under the header; the header is not an executed task's."""
    header = "> Task :app:properties\n"
    log = _edited(
        _log("debug", recorded_gradle, project), header, header.replace("\n", f" {outcome}\n")
    )
    assert f"buildDir: {project}/app/build" in log.splitlines()

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert f"`> Task :app:properties {outcome}`" in str(refusal)
    # Asked, so not asked again: the answer is refused, not fetched a second time.
    assert is_located(log, ":app")


def test_the_question_s_header_must_be_in_the_log_once(project, recorded_gradle):
    """The recorded header and its whole block, and the header once more further down."""
    later = "> Task :app:packageDebug\n"
    log = _edited(
        _log("debug", recorded_gradle, project), later, f"> Task :app:properties\n\n{later}"
    )
    headers = [line for line in log.splitlines() if line.startswith("> Task ")]
    assert headers.count("> Task :app:properties") == 2
    assert headers.index("> Task :app:properties") < headers.index(later.strip())

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "only one such header" in str(refusal)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("> Task :app:properties\n", "> Task :app:properties\nnote\n"),
        (f"{RULE}\nProject", f"{RULE[1:]}\nProject"),
        ("Project ':app'\n", "Project ':lib'\n"),
        ("Project ':app'\n", "Project ':app' and more\n"),
        ("Project ':app'\n", "Project ':app'\nnote\n"),
        ("{answer}\n", ""),
        ("{answer}\n", "buildDir: \n"),
        ("buildDir: ", "projectDir: "),
        ("{answer}\n", "{answer}\n{answer}\n"),
        ("{answer}\n\n", "{answer}\n\n\n"),
        ("{answer}\n\n", "{answer}\nnote\n"),
        ("{answer}\n\n", "{answer}\n> Task :app:help\n"),
    ],
    ids=[
        "a-line-before-the-banner",
        "a-shorter-rule",
        "another-project",
        "more-after-the-project-s-name",
        "a-line-after-the-banner",
        "no-answer",
        "an-empty-answer",
        "another-property-s-line",
        "two-answers",
        "two-blank-lines-after",
        "no-blank-line-after",
        "a-header-right-under-the-answer",
    ],
)
def test_an_answer_block_no_recording_holds_is_refused(old, new, project, recorded_gradle):
    answer = f"buildDir: {project}/app/build"
    log = _edited(
        _log("debug", recorded_gradle, project),
        old.replace("{answer}", answer),
        new.replace("{answer}", answer),
    )

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "is not the block" in str(refusal)


# What the recorded listener printed (assemble_debug_located_build_finished).
LISTENER = "build-finished listener: the build is over"


def _finished(recorded_gradle, project: Path) -> str:
    """The rerun whose build-finished listener printed under the answer, placed in ``project``."""
    return _placed(recorded_gradle("assemble_debug_located_build_finished"), project)


def test_what_a_build_finished_listener_prints_under_the_answer_is_not_part_of_it(
    project, recorded_gradle
):
    """Recorded (assemble_debug_located_build_finished): the question's task ran last.

    The emulator lane met this shape under setup-gradle, whose init script
    printed ``gradle/actions: Writing build results to ...`` in the same place.
    """
    log = _finished(recorded_gradle, project)
    lines = log.split("\n")
    at = lines.index(f"buildDir: {project}/app/build")
    assert lines[at + 1 : at + 3] == [LISTENER, ""]
    assert [line for line in lines if line.startswith("> Task ")][-1] == "> Task :app:properties"
    (project / "app" / "build").mkdir(parents=True)

    assert _built(log, project) == project / "app" / "build"


def test_two_lines_under_the_answer_are_read_the_same_way(project, recorded_gradle):
    log = _edited(_finished(recorded_gradle, project), f"{LISTENER}\n", f"{LISTENER}\nmore\n")
    (project / "app" / "build").mkdir(parents=True)

    assert _built(log, project) == project / "app" / "build"


def _entry(parent: Path, name: str, kind: str, outside: Path) -> None:
    """Make ``parent / name`` as ``kind``: a directory, a file, a dangling link, a link out."""
    path = parent / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dir":
        path.mkdir()
    elif kind == "file":
        path.write_text("", encoding="utf-8")
    elif kind == "dangling-link":
        path.symlink_to(outside / "nothing-here")
    else:
        # Nothing behind the link: a check that followed it would find no
        # continued name and accept.
        outside.mkdir(parents=True)
        path.symlink_to(outside)
    assert os.path.lexists(path), path


@pytest.mark.parametrize(
    ("under", "entries"),
    [
        ([LISTENER], {}),
        ([LISTENER], {f"build\n{LISTENER}": "dir"}),
        ([LISTENER], {"build": "dir", f"build\n{LISTENER}": "dir"}),
        ([LISTENER, "more"], {"build": "dir", f"build\n{LISTENER}\nmore": "dir"}),
        ([LISTENER, "more"], {"build": "dir", f"build\n{LISTENER}": "dir"}),
        ([LISTENER], {"build": "dir", f"build\n{LISTENER}": "file"}),
        ([LISTENER], {"build": "dir", f"build\n{LISTENER}": "dangling-link"}),
        (["extra/sub"], {"build": "dir", "build\nextra/sub": "dir"}),
        (["extra/sub"], {"build": "dir", "build\nextra": "link-out"}),
        ([LISTENER], {"build": "dir", f"BUILD\n{LISTENER}": "dir"}),
        ([LISTENER], {"build": "dir", f"build\r{LISTENER}": "dir"}),
        ([LISTENER], {"build": "dir", f"build\r\n{LISTENER}": "dir"}),
    ],
    ids=[
        "no-directory-where-the-answer-says",
        "only-the-continued-reading-is-there",
        "both-readings-are-there",
        "the-reading-through-both-lines-is-there",
        "the-reading-through-the-first-line-is-there",
        "a-file-is-the-continued-reading",
        "a-dangling-link-is-the-continued-reading",
        "a-slash-in-the-line-under-it",
        "a-link-out-of-the-project-on-the-continued-reading",
        "the-continued-reading-in-another-case",
        "a-carriage-return-read-as-a-line-break",
        "a-carriage-return-and-line-feed",
    ],
)
def test_lines_under_the_answer_that_may_be_the_rest_of_its_name_are_refused(
    under, entries, project, recorded_gradle, tmp_path
):
    """A build directory whose name holds a line feed prints as the answer and lines under it.

    Only the disk tells that from a listener's line: the answer must be a
    directory, and its parent may hold no entry whose name holds a line feed
    or carriage return -- whatever kind of entry, whatever the name is.
    """
    log = _finished(recorded_gradle, project)
    if under != [LISTENER]:
        log = _edited(log, f"{LISTENER}\n", "\n".join(under) + "\n")
    (project / "app").mkdir()
    for name, kind in entries.items():
        _entry(project / "app", name, kind, tmp_path / "outside")

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "line feed" in str(refusal)


@pytest.mark.parametrize(
    ("printed", "real"),
    [
        ("build\nextra\n\n{listener}\n", "build\nextra\n"),
        ("build\nextra\n\nmore\n", "build\nextra\n\nmore"),
    ],
    ids=["a-trailing-line-feed-then-the-listener", "a-blank-line-inside-the-name"],
)
def test_a_name_with_a_blank_line_in_it_is_refused_with_lines_under_the_answer(
    printed, real, project, recorded_gradle
):
    """The blank line Gradle closes the block with can be inside the name."""
    answer = f"buildDir: {project}/app/"
    log = _edited(
        _finished(recorded_gradle, project),
        f"{answer}build\n{LISTENER}\n",
        answer + printed.replace("{listener}", LISTENER),
    )
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / real).mkdir()

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "line feed" in str(refusal)


def test_a_name_with_a_blank_line_in_it_is_refused_with_nothing_under_the_answer(
    project, recorded_gradle
):
    """``build`` + LF LF ``more`` prints as the answer, a blank line, and a line after it."""
    answer = f"buildDir: {project}/app/build\n"
    log = _edited(_log("debug", recorded_gradle, project), f"{answer}\n", f"{answer}\nmore\n\n")
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / "build\n\nmore").mkdir()

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "line feed" in str(refusal)


@pytest.mark.parametrize("continued", [False, True])
def test_a_relative_answer_is_read_against_the_project(continued, project, recorded_gradle):
    log = _edited(
        _finished(recorded_gradle, project),
        f"buildDir: {project}/app/build\n",
        "buildDir: app/build\n",
    )
    (project / "app" / "build").mkdir(parents=True)
    if continued:
        (project / "app" / f"build\n{LISTENER}").mkdir()
        refusal = _refused("unknown_build_directory", lambda: _built(log, project))
        assert "line feed" in str(refusal)
    else:
        assert _built(log, project) == project / "app" / "build"


def _answered(recorded_gradle, project: Path, answer: str, listener: bool) -> str:
    """A located log whose answer is ``answer``: the listener's rerun, or the plain build's."""
    log = (
        _finished(recorded_gradle, project) if listener else _log("debug", recorded_gradle, project)
    )
    return _edited(log, f"buildDir: {project}/app/build\n", f"buildDir: {answer}\n")


@pytest.mark.parametrize(
    "listener", [True, False], ids=["a-listener-s-line-under-it", "nothing-under-it"]
)
@pytest.mark.parametrize(
    ("spelled", "links"),
    [
        ("{project}/app/build/", {}),
        ("{project}/app/build/.", {}),
        ("app/build/", {}),
        ("{project}/app/missing/../build", {}),
        ("{project}/app/alias/../build", {"app/alias": "app/other"}),
    ],
    ids=[
        "a-trailing-slash",
        "a-trailing-dot",
        "relative-and-a-trailing-slash",
        "a-dot-dot",
        "a-dot-dot-that-cancels-a-link",
    ],
)
def test_an_answer_not_spelled_as_it_folds_is_refused(
    spelled, links, listener, project, recorded_gradle
):
    """The rest of a name holding a line break could be in a directory the answer does not fold to.

    ``build/`` then LF LF ``more`` prints as ``buildDir: .../build/``, a blank
    line and ``more``: nothing under the answer, and the rest of the name is
    inside ``build``, not beside it.
    """
    log = _answered(recorded_gradle, project, spelled.replace("{project}", str(project)), listener)
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / "build" / "\n\nmore").mkdir()
    (project / "app" / "missing").mkdir()
    for link, target in links.items():
        (project / target).mkdir(parents=True)
        (project / link).symlink_to(project / target)

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "as it folds" in str(refusal)


@pytest.mark.parametrize(
    "listener", [True, False], ids=["a-listener-s-line-under-it", "nothing-under-it"]
)
def test_an_answer_that_is_the_project_itself_is_refused(listener, project, recorded_gradle):
    """The rest of a name that starts with the project's would be beside it, outside the project."""
    log = _answered(recorded_gradle, project, str(project), listener)

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "project's own directory" in str(refusal)


def test_ordinary_entries_beside_the_build_directory_are_not_a_continued_name(
    project, recorded_gradle
):
    log = _finished(recorded_gradle, project)
    for name in ("build", "build-cache", "build.old", "src", "BUILD"):
        (project / "app" / name).mkdir(parents=True, exist_ok=True)
    (project / "app" / "build.gradle").write_text("", encoding="utf-8")

    assert _built(log, project) == project / "app" / "build"


def test_with_nothing_under_the_answer_a_line_break_beside_it_is_refused_too(
    project, recorded_gradle
):
    """Whatever the entry's name starts with: the file system may match it in another case."""
    log = _log("debug", recorded_gradle, project)
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / "Build\rmore").mkdir()

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "line feed or carriage return" in str(refusal)


def test_any_name_with_a_line_break_beside_the_build_directory_is_refused(project, recorded_gradle):
    """Not only one that starts like the answer: no name is compared, so none can be missed."""
    log = _log("debug", recorded_gradle, project)
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / "notes\narchive").write_text("", encoding="utf-8")

    refusal = _refused("unknown_build_directory", lambda: _built(log, project))

    assert "line feed or carriage return" in str(refusal)


def test_a_module_path_that_is_a_file_has_nothing_beside_its_build_directory_to_read(
    project, recorded_gradle
):
    """``app`` a file: no build directory can be there, and the pointer's check says so later."""
    log = _log("debug", recorded_gradle, project)
    (project / "app").write_text("", encoding="utf-8")

    assert _built(log, project) == project / "app" / "build"


def test_a_parent_that_cannot_be_listed_is_refused(project, recorded_gradle):
    """Searchable but not readable: the answer is a directory, and what is beside it unknown."""
    log = _finished(recorded_gradle, project)
    (project / "app" / "build").mkdir(parents=True)
    (project / "app").chmod(0o300)
    try:
        if os.access(project / "app", os.R_OK):
            pytest.skip("this user reads a directory without the read bit (root)")
        refusal = _refused("unknown_build_directory", lambda: _built(log, project))
    finally:
        (project / "app").chmod(0o700)

    assert "cannot be listed" in str(refusal)


def test_many_lines_under_the_answer_are_read_once_and_shown_in_part(project, recorded_gradle):
    many = [f"{LISTENER} {number}" for number in range(1024)]
    log = _edited(_finished(recorded_gradle, project), f"{LISTENER}\n", "\n".join(many) + "\n")
    (project / "app" / "build").mkdir(parents=True)

    assert _built(log, project) == project / "app" / "build"

    (project / "app" / "build").rmdir()
    refusal = _refused("unknown_build_directory", lambda: _built(log, project))
    assert "line feed" in str(refusal)
    assert many[3] not in str(refusal) and "1021 more" in str(refusal)


def test_the_answer_is_taken_as_printed_a_trailing_blank_and_all(project, recorded_gradle):
    """``app/build `` is another directory than ``app/build``, and both are there."""
    answer = f"buildDir: {project}/app/build\n"
    log = _edited(_log("debug", recorded_gradle, project), answer, answer.replace("\n", " \n"))
    (project / "app" / "build").mkdir(parents=True)
    (project / "app" / "build ").mkdir()

    built = _built(log, project)

    assert built.name == "build "
    assert built != project / "app" / "build"


@pytest.mark.parametrize("build", sorted(UNLOCATED))
def test_a_build_that_was_not_asked_does_not_say_where_the_module_builds(
    build, project, recorded_gradle
):
    log = recorded_gradle(UNLOCATED[build])

    assert not is_located(log, ":app")
    refusal = _refused(
        "unknown_build_directory",
        lambda: ApkRequest(variant="debug").build_directory(log, ":app", project),
    )
    assert ":app:properties" in str(refusal)


def test_another_project_s_answer_is_not_the_module_s(project, recorded_gradle):
    """The recorded answer under another project's header, then with its banner too."""
    located = _log("debug", recorded_gradle, project)
    renamed = _edited(located, "> Task :app:properties\n", "> Task :lib:properties\n")

    assert not is_located(renamed, ":app")
    _refused("unknown_build_directory", lambda: _built(renamed, project))
    # Under :lib's header the banner still names :app: not :lib's block either.
    _refused("unknown_build_directory", lambda: _built(renamed, project, ":lib"))
    whole = _edited(renamed, "Project ':app'\n", "Project ':lib'\n")
    assert _built(whole, project, ":lib") == project / "app" / "build"


def test_a_build_dir_line_another_task_printed_is_not_an_answer(project, recorded_gradle):
    """The answer's own line, printed a second time under the packaging task's header."""
    task = "> Task :app:packageDebug\n"
    stray = f"buildDir: {project}/elsewhere\n"
    log = _edited(_log("debug", recorded_gradle, project), task, task + stray)
    assert stray.strip() in log.splitlines()

    assert _built(log, project) == project / "app" / "build"


def test_a_gradle_with_no_build_dir_property_is_refused(project, recorded_gradle):
    """``<name>: null`` is what Gradle prints for a property it does not have.

    Recorded for another name (gradle_properties_no_such_property). Without the
    check, ``null`` would be read as a directory of that name in the project.
    """
    assert (
        "noSuchPropertyAnywhere: null"
        in recorded_gradle("gradle_properties_no_such_property").splitlines()
    )
    (project / "null").mkdir()
    answer = f"buildDir: {project}/app/build\n"
    log = _edited(_log("debug", recorded_gradle, project), answer, "buildDir: null\n")

    refusal = _refused(
        "unknown_build_directory",
        lambda: ApkRequest(variant="debug").build_directory(log, ":app", project),
    )

    assert "no buildDir property" in str(refusal)


def test_a_build_directory_outside_the_project_is_refused(project, recorded_gradle):
    outside = project.parent / "elsewhere" / "build"
    answer = f"buildDir: {project}/app/build\n"
    log = _edited(_log("debug", recorded_gradle, project), answer, f"buildDir: {outside}\n")

    refusal = _refused(
        "unsupported_build_directory",
        lambda: ApkRequest(variant="debug").build_directory(log, ":app", project),
    )

    assert str(outside) in str(refusal)


def test_a_build_directory_that_cannot_be_followed_is_refused_not_raised(project, recorded_gradle):
    """A NUL in the answer: no path at all."""
    answer = f"buildDir: {project}/app/build\n"
    unfollowable = f"buildDir: {project}/app/bu\x00ild\n"
    log = _edited(_log("debug", recorded_gradle, project), answer, unfollowable)

    refusal = _refused("unsupported_build_directory", lambda: _built(log, project))

    assert "cannot be followed" in str(refusal)


def test_a_build_directory_that_is_a_link_out_of_the_project_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    outside = project.parent / "elsewhere"
    (project / "app" / "build").rename(outside)
    (project / "app" / "build").symlink_to(outside, target_is_directory=True)
    # Followed, the link still reaches everything the build left.
    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(log, project))

    assert str(outside) in str(refusal)


def test_a_build_directory_that_is_a_link_inside_the_project_is_refused(project, recorded_gradle):
    """Gradle prints the directory as it is configured, the link not followed (seen by hand)."""
    request, log = _debug(project, recorded_gradle)
    real = project / "build-cache" / "app"
    real.parent.mkdir()
    (project / "app" / "build").rename(real)
    (project / "app" / "build").symlink_to(real, target_is_directory=True)
    # Followed, the link still reaches everything the build left.
    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(log, project))

    assert str(project / "app" / "build") in str(refusal)
    assert str(real) in str(refusal)


def test_a_linked_build_directory_is_not_read_where_the_link_leads(project, recorded_gradle):
    """Seen by hand, Gradle 8.13 and AGP 8.13.2: ``app/build`` a link, the APK location moved.

    AGP writes the pointer's path from the build directory as configured: six
    ``..`` reach the project. Read from where the link leads, one directory
    deeper, the same six stop in ``app/`` and name what an earlier build left
    below the link's target. The recorded build's files are arranged that way.
    """
    _materialize(project, "apk_location", recorded_gradle)
    log = _log("apk_location", recorded_gradle, project)
    real = project / "app" / "cache" / "real"
    real.parent.mkdir()
    (project / "app" / "build").rename(real)
    (project / "app" / "build").symlink_to(real, target_is_directory=True)
    written = project / "cache" / "real" / "outputs" / "apk"
    written.parent.mkdir(parents=True)
    (project / "apk-elsewhere").rename(written)
    pointer = _pointer(project)
    named = _edited(pointer.read_text(encoding="utf-8"), "apk-elsewhere", "cache/real/outputs/apk")
    pointer.write_text(named, encoding="utf-8")
    climb = named.splitlines()[1].removeprefix("listingFile=")
    leftover = real / "outputs" / "apk" / "debug"
    assert (leftover / "app-debug.apk").is_file()
    assert (written / "debug" / "app-debug.apk").is_file()
    assert (pointer.parent / climb).resolve() == (leftover / METADATA).resolve()

    refusal = _refused(
        "unsupported_build_directory", lambda: ApkRequest(variant="debug").resolve(log, project)
    )

    assert str(real) in str(refusal)


# --- AGP's pointer: where the variant's metadata is ----------------------------


def test_the_pointer_s_task_must_have_completed_in_the_same_log(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    unpointed = _edited(log, "> Task :app:createDebugApkListingFileRedirect\n", "")
    assert _pointer(project).is_file()

    refusal = _refused("unverified_provenance", lambda: request.resolve(unpointed, project))

    assert ":app:createDebugApkListingFileRedirect" in str(refusal)


@pytest.mark.parametrize("change", ["SKIPPED", "twice"])
def test_a_pointer_task_that_did_not_complete_once_is_refused(change, project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    line = "> Task :app:createDebugApkListingFileRedirect\n"
    changed = _edited(
        log, line, line * 2 if change == "twice" else line.replace("\n", " SKIPPED\n")
    )

    _refused("unverified_provenance", lambda: request.resolve(changed, project))


def test_a_build_directory_with_no_pointer_is_refused_saying_where_it_looked(
    project, recorded_gradle
):
    request, log = _debug(project, recorded_gradle)
    _pointer(project).unlink()
    # The conventional place still holds an APK and its metadata; it is not read.
    assert (project / OUTPUTS / "debug" / METADATA).is_file()

    refusal = _refused("no_metadata", lambda: request.resolve(log, project))

    assert refusal.searched == [str(_pointer(project))]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("#- File Locator -\n", ""),
        ("#- File Locator -\n", "#- Another Locator -\n"),
        ("listingFile=", "listing="),
        ("listingFile=../../../../outputs/apk/debug/output-metadata.json\n", "listingFile=\n"),
        (".json\n", ".json\nlistingFile=../elsewhere.json\n"),
        (".json\n", ".json\n\nlistingFile=../elsewhere.json\n"),
        (".json\n", ".json"),
        ("listingFile=", "listingFile= "),
        ("outputs/apk", "outputs\\apk"),
    ],
    ids=[
        "no-header",
        "another-header",
        "another-key",
        "no-path",
        "a-third-line",
        "a-line-after-a-blank-one",
        "no-final-line-feed",
        "a-blank-before-the-path",
        "a-backslash",
    ],
)
def test_a_pointer_in_a_shape_no_recording_holds_is_refused(old, new, project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    pointer = _pointer(project)
    pointer.write_text(_edited(pointer.read_text(encoding="utf-8"), old, new), encoding="utf-8")

    refusal = _refused("unsupported_metadata", lambda: request.resolve(log, project))

    assert str(pointer) in str(refusal)
    assert "is not the two lines" in str(refusal)


def test_a_pointer_to_a_file_that_is_not_the_metadata_is_refused(project, recorded_gradle):
    """The recorded metadata under another name, and the pointer naming that."""
    request, log = _debug(project, recorded_gradle)
    metadata = project / OUTPUTS / "debug" / METADATA
    renamed = metadata.with_name("listing.json")
    metadata.rename(renamed)
    pointer = _pointer(project)
    pointer.write_text(
        _edited(pointer.read_text(encoding="utf-8"), METADATA, renamed.name), encoding="utf-8"
    )

    refusal = _refused("unsupported_metadata", lambda: request.resolve(log, project))

    assert str(renamed) in str(refusal)


def test_a_pointer_to_metadata_that_is_not_there_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    metadata = project / OUTPUTS / "debug" / METADATA
    metadata.unlink()

    refusal = _refused("no_metadata", lambda: request.resolve(log, project))

    assert refusal.searched == [str(_pointer(project)), str(metadata)]
    # The APK is still there; a file on disk is not by that alone the build's output.
    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()


def test_an_apk_location_outside_the_build_directory_is_refused_not_the_leftover_read(
    project, recorded_gradle
):
    """Recorded: ``android.injected.apk.location`` after an ordinary debug build.

    The log reads as an ordinary build's and the ordinary place holds an APK
    with valid metadata -- the earlier build's. Only the pointer says this
    build's APK is elsewhere, and elsewhere is outside the build directory.
    """
    _materialize(project, "apk_location", recorded_gradle)
    log = _log("apk_location", recorded_gradle, project)
    leftover = project / OUTPUTS / "debug"
    assert json.loads((leftover / METADATA).read_text())["variantName"] == "debug"
    assert (leftover / "app-debug.apk").is_file()
    assert (project / "apk-elsewhere" / "debug" / "app-debug.apk").is_file()
    assert "> Task :app:packageDebug" in log.splitlines()

    refusal = _refused(
        "path_outside_build_directory", lambda: ApkRequest(variant="debug").resolve(log, project)
    )

    assert str(project / "apk-elsewhere" / "debug" / METADATA) in str(refusal)
    assert "android.injected.apk.location" in refusal.remedy


def test_an_apk_location_inside_the_build_directory_is_followed_not_the_leftover_read(
    project, recorded_gradle
):
    """Recorded: ``android.injected.build.abi`` after an ordinary debug build.

    AGP writes this build's APK under ``intermediates/apk``; the earlier
    build's is still under ``outputs/apk``.
    """
    resolved = _resolve(project, "build_abi", recorded_gradle, "debug")

    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()
    written = project / "app" / "build" / "intermediates" / "apk" / "debug"
    assert resolved.apk == written / "app-debug.apk"
    assert resolved.metadata == written / METADATA
    assert resolved.application_id == PACKAGE


def test_a_moved_build_directory_is_read_and_a_leftover_in_build_is_not(project, recorded_gradle):
    """Recorded with ``layout.buildDirectory = file('out')``, beside an older ``build/``.

    The leftover is the ordinary debug build's whole recorded output: pointer,
    metadata and APK, all valid.
    """
    _materialize(project, "debug", recorded_gradle)
    assert _pointer(project).is_file()

    resolved = _resolve(project, "moved", recorded_gradle, "debug")

    assert resolved.build_dir == project / "app" / "out"
    assert resolved.pointer == _pointer(project, build_dir="app/out")
    assert resolved.apk == project / "app" / "out" / "outputs" / "apk" / "debug" / "app-debug.apk"


def test_a_pointer_that_is_a_link_out_of_the_build_directory_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    pointer = _pointer(project)
    outside = project / "redirect.txt"
    pointer.rename(outside)
    pointer.symlink_to(outside)

    _refused("path_outside_build_directory", lambda: request.resolve(log, project))


# --- The variant's output: metadata, APK, applicationId -----------------------


def test_a_debug_build_resolves_to_its_one_apk_and_application_id(project, recorded_gradle):
    resolved = _resolve(project, "debug", recorded_gradle, "debug")

    assert resolved.apk == project / OUTPUTS / "debug" / "app-debug.apk"
    assert resolved.apk.is_file()
    assert resolved.metadata == project / OUTPUTS / "debug" / METADATA
    assert resolved.pointer == _pointer(project)
    assert resolved.build_dir == project / "app" / "build"
    assert resolved.application_id == PACKAGE
    assert resolved.variant == "debug"
    assert resolved.module == ":app"
    assert resolved.element_type == "SINGLE"
    assert resolved.filters == []
    assert resolved.packaging_task == ":app:packageDebug"
    assert resolved.reused is False


def test_an_unchanged_rerun_resolves_to_the_reused_apk_and_says_it_was_reused(
    project, recorded_gradle
):
    resolved = _resolve(project, "rerun", recorded_gradle, "debug")

    assert resolved.apk.name == "app-debug.apk"
    assert resolved.application_id == PACKAGE
    assert resolved.reused is True


def test_a_release_build_resolves_to_the_release_apk_beside_the_leftover_debug_one(
    project, recorded_gradle
):
    resolved = _resolve(project, "release", recorded_gradle, "release")

    assert resolved.apk == project / OUTPUTS / "release" / "app-release-unsigned.apk"
    assert resolved.variant == "release"
    assert (project / OUTPUTS / "debug" / "app-debug.apk").is_file()


@pytest.mark.parametrize(
    ("variant", "flavor", "apk"),
    [
        ("proDebug", "pro", "app-pro-debug.apk"),
        ("prodebug", "pro", "app-pro-debug.apk"),
        ("freeDebug", "free", "app-free-debug.apk"),
    ],
)
def test_a_flavored_variant_resolves_through_its_own_pointer(
    variant, flavor, apk, project, recorded_gradle
):
    """``outputs/apk/pro/debug/``: a layout the pointer gives, not one worked out here."""
    resolved = _resolve(project, "flavored", recorded_gradle, variant)

    named = f"{flavor}Debug"
    assert resolved.pointer == _pointer(project, named)
    assert resolved.apk == project / OUTPUTS / flavor / "debug" / apk
    assert resolved.variant == named
    assert resolved.packaging_task == f":app:package{flavor.capitalize()}Debug"


def test_abi_splits_are_refused_with_every_element_s_filters(project, recorded_gradle):
    refusal = _refused(
        "several_candidates", lambda: _resolve(project, "splits", recorded_gradle, "debug")
    )

    assert sorted(refusal.candidates, key=lambda candidate: candidate["outputFile"]) == [
        {
            "outputFile": "app-arm64-v8a-debug.apk",
            "type": "ONE_OF_MANY",
            "filters": ["ABI=arm64-v8a"],
        },
        {"outputFile": "app-x86_64-debug.apk", "type": "ONE_OF_MANY", "filters": ["ABI=x86_64"]},
    ]
    assert "ABI=arm64-v8a" in str(refusal)
    assert "ABI=x86_64" in str(refusal)


def test_the_resolved_apk_serialises_for_a_json_answer(project, recorded_gradle):
    resolved = _resolve(project, "debug", recorded_gradle, "debug")

    assert json.loads(json.dumps(resolved.as_dict())) == {
        "apk": str(resolved.apk),
        "application_id": PACKAGE,
        "variant": "debug",
        "module": ":app",
        "build_dir": str(project / "app" / "build"),
        "pointer": str(_pointer(project)),
        "metadata": str(resolved.metadata),
        "element_type": "SINGLE",
        "filters": [],
        "packaging_task": ":app:packageDebug",
        "reused": False,
        "rerun": False,
    }


# --- Refusals: what the metadata says is not something to install ---------------


def test_metadata_that_is_not_json_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    metadata = project / OUTPUTS / "debug" / METADATA
    assert json.loads(metadata.read_text(encoding="utf-8"))["version"] == 3
    metadata.write_text("", encoding="utf-8")

    _refused("unsupported_metadata", lambda: request.resolve(log, project))


def _set(key: str, value):
    def change(document: dict) -> None:
        assert document[key] != value
        document[key] = value

    return change


def _set_element(key: str, value):
    def change(document: dict) -> None:
        (element,) = document["elements"]
        assert element[key] != value
        element[key] = value

    return change


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_set("version", 4), "4"),
        (_set("version", "3"), "version"),
        (_set("artifactType", {"type": "BUNDLE", "kind": "File"}), "BUNDLE"),
        (_set("artifactType", "APK"), "artifactType"),
        (_set("applicationId", ""), "applicationId"),
        (_set("applicationId", "com.example;reboot"), "applicationId"),
        (_set("applicationId", "nodots"), "applicationId"),
        (_set("elements", []), "elements"),
        (_set("elements", "app-debug.apk"), "elements"),
        (_set_element("type", "UNIVERSAL"), "UNIVERSAL"),
        (_set_element("outputFile", ""), "outputFile"),
        (_set_element("filters", "ABI"), "filters"),
        (_set_element("filters", [{"filterType": "ABI", "value": "x86_64"}]), "ABI=x86_64"),
    ],
    ids=[
        "version-4",
        "version-as-text",
        "not-an-apk",
        "artifact-type-as-text",
        "empty-application-id",
        "application-id-with-shell-characters",
        "application-id-of-one-segment",
        "no-elements",
        "elements-not-a-list",
        "element-type-not-recorded",
        "empty-output-file",
        "filters-not-a-list",
        "a-single-element-with-a-filter",
    ],
)
def test_metadata_in_a_shape_no_recording_holds_is_refused(change, named, project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    metadata = project / OUTPUTS / "debug" / METADATA
    _rewrite(metadata, change)

    refusal = _refused("unsupported_metadata", lambda: request.resolve(log, project))

    assert named in str(refusal)
    assert refusal.searched == [str(_pointer(project)), str(metadata)]


def test_one_split_s_element_alone_is_refused_with_its_filter(project, recorded_gradle):
    """A lone ``ONE_OF_MANY`` element is not the ``SINGLE`` the recordings resolve."""
    _materialize(project, "splits", recorded_gradle)

    def keep_one(document: dict) -> None:
        assert len(document["elements"]) == 2
        del document["elements"][1:]

    _rewrite(project / OUTPUTS / "debug" / METADATA, keep_one)
    log = _log("splits", recorded_gradle, project)

    refusal = _refused(
        "unsupported_metadata", lambda: ApkRequest(variant="debug").resolve(log, project)
    )

    assert "ONE_OF_MANY" in str(refusal)
    assert "ABI=" in str(refusal)


def test_metadata_naming_another_variant_is_not_this_build_s(project, recorded_gradle):
    """The debug pointer leading to the release variant's recorded metadata."""
    request, log = _debug(project, recorded_gradle)
    metadata = project / OUTPUTS / "debug" / METADATA
    release = _left("release", recorded_gradle)[(OUTPUTS / "release" / METADATA).as_posix()]
    assert json.loads(metadata.read_text(encoding="utf-8"))["variantName"] == "debug"
    assert json.loads(release)["variantName"] == "release"
    metadata.write_text(release, encoding="utf-8")

    refusal = _refused("unverified_provenance", lambda: request.resolve(log, project))

    assert "release" in str(refusal)
    assert ":app:packageDebug" in str(refusal)


def test_a_named_apk_that_is_not_there_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    apk = project / OUTPUTS / "debug" / "app-debug.apk"
    apk.unlink()

    refusal = _refused("missing_apk", lambda: request.resolve(log, project))

    assert str(apk) in str(refusal)


def test_a_directory_where_the_apk_should_be_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    apk = project / OUTPUTS / "debug" / "app-debug.apk"
    apk.unlink()
    apk.mkdir()

    _refused("missing_apk", lambda: request.resolve(log, project))


def test_an_output_file_that_climbs_out_of_the_build_directory_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    elsewhere = project / "app" / "elsewhere.apk"
    elsewhere.touch()
    climbing = "../../../../elsewhere.apk"
    assert (project / OUTPUTS / "debug" / climbing).resolve() == elsewhere
    _rewrite(project / OUTPUTS / "debug" / METADATA, _set_element("outputFile", climbing))

    refusal = _refused("path_outside_build_directory", lambda: request.resolve(log, project))

    assert climbing in str(refusal)
    assert str(elsewhere) in str(refusal)


def test_an_absolute_output_file_outside_the_build_directory_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    elsewhere = project / "elsewhere.apk"
    elsewhere.touch()
    _rewrite(project / OUTPUTS / "debug" / METADATA, _set_element("outputFile", str(elsewhere)))

    _refused("path_outside_build_directory", lambda: request.resolve(log, project))


def test_an_apk_that_is_a_link_out_of_the_build_directory_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    elsewhere = project / "elsewhere.apk"
    elsewhere.touch()
    apk = project / OUTPUTS / "debug" / "app-debug.apk"
    apk.unlink()
    apk.symlink_to(elsewhere)

    _refused("path_outside_build_directory", lambda: request.resolve(log, project))


# A `..` folds away whatever is before it, so `redirect.txt/../x` and
# `nothere/../x` fold to `x`: a file that exists, named by a spelling the file
# system cannot open (a file is no directory; a missing one has no parent to
# return to). A `/` or `/.` after a file's name stops it too, and a `Path`
# drops both. Not seen from AGP -- derived in review -- and each spelling is
# edited into the recorded value. The recorded pointer's own four `..` through
# real directories are the control: every located resolution above reads them.
_UNTRAVERSABLE = {
    "a file before ..": lambda value, file: f"{file}/../{value}",
    "nothing before ..": lambda value, file: f"nothere/../{value}",
    "a trailing /": lambda value, file: f"{value}/",
    "a trailing /.": lambda value, file: f"{value}/.",
}


@pytest.mark.parametrize("spelling", sorted(_UNTRAVERSABLE))
def test_a_metadata_path_the_file_system_cannot_open_as_spelled_is_refused(
    spelling, project, recorded_gradle
):
    request, log = _debug(project, recorded_gradle)
    pointer = _files(project)["pointer"]
    text = pointer.read_text(encoding="utf-8")
    (value,) = [line[len("listingFile=") :] for line in text.split("\n") if "listingFile=" in line]
    spelled = _UNTRAVERSABLE[spelling](value, pointer.name)
    pointer.write_text(_edited(text, value, spelled), encoding="utf-8")
    folded = _files(project)["metadata"]
    assert folded.is_file(), "the folded path must be the real metadata for this to mean anything"

    refusal = _refused("no_metadata", lambda: request.resolve(log, project))

    assert repr(spelled) in str(refusal)


@pytest.mark.parametrize("spelling", sorted(_UNTRAVERSABLE))
def test_an_apk_path_the_file_system_cannot_open_as_spelled_is_refused(
    spelling, project, recorded_gradle
):
    request, log = _debug(project, recorded_gradle)
    metadata = _files(project)["metadata"]
    spelled = []

    def spell(document):
        (element,) = document["elements"]
        element["outputFile"] = _UNTRAVERSABLE[spelling](element["outputFile"], metadata.name)
        spelled.append(element["outputFile"])

    _rewrite(metadata, spell)
    assert _files(project)["apk"].is_file()

    refusal = _refused("missing_apk", lambda: request.resolve(log, project))

    assert repr(spelled[0]) in str(refusal)


# Each folds to the real build directory; none reaches it as spelled. A name
# longer than any file system takes fails as ENAMETOOLONG, which `Path.is_dir`
# raises rather than answers; and `Path` drops `/.`, so a spelling longer than
# PATH_MAX (4096 on Linux, 1024 on macOS) reads as the short one through it.
_UNREACHED_BUILD_DIRS = {
    "nothing before ..": "app/nothere/../build",
    "a name too long before ..": "app/" + "x" * 1100 + "/../build",
    "a path too long": "app/build" + "/." * 2100,
}


@pytest.mark.parametrize("spelling", sorted(_UNREACHED_BUILD_DIRS))
def test_a_build_directory_the_file_system_cannot_open_as_spelled_is_refused(
    spelling, project, recorded_gradle
):
    """Gradle's answer, edited to fold to the real build directory."""
    request, log = _debug(project, recorded_gradle)
    answer = f"buildDir: {project}/app/build"
    spelled = f"{project}/{_UNREACHED_BUILD_DIRS[spelling]}"
    edited = _edited(log, answer, f"buildDir: {spelled}")
    assert (project / "app" / "build").is_dir()

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(edited, project))

    assert repr(spelled) in str(refusal)


# `:caf\xe9` and `:caf\xf1` are two modules; a log decoded with replacement
# prints both as `:caf\ufffd`, so the packaging task, the pointer task and the
# question's answer would match by a name neither has. Here every `:app` in
# the recorded log reads so, as one module's bytes and another's would.
_LOSSY_MODULE = ":caf\ufffd"


def test_a_packaging_task_whose_module_could_not_be_decoded_is_refused(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    lossy = log.replace(":app", _LOSSY_MODULE)
    assert f"> Task {_LOSSY_MODULE}:packageDebug" in lossy
    assert (
        f"Project '{_LOSSY_MODULE}'" in lossy
    ), "the banner reads the same, so only the name refuses"

    refusal = _refused("unverified_provenance", lambda: request.resolve(lossy, project))

    assert "could not be decoded" in str(refusal)


def test_a_module_that_could_not_be_decoded_is_not_asked_where_it_builds(
    project, monkeypatch, recorded_gradle
):
    """No second run is made for a module named by a replacement character."""
    _materialize(project, "debug", recorded_gradle)
    started = _gradle(
        monkeypatch, project, recorded_gradle(UNLOCATED["debug"]).replace(":app", _LOSSY_MODULE)
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unverified_provenance", lambda: runner.resolve_apk(runner.build()))

    assert len(started) == 1, started
    assert refusal.run is None


def test_a_build_directory_printed_in_another_encoding_is_refused(project, recorded_gradle):
    """A byte the log could not be decoded by reads as U+FFFD, so the name is not the directory's.

    The build's log is decoded with replacement so a stray byte cannot lose the
    run; the path in it is then not trusted. A directory of that decoded name
    exists here, so nothing but the replacement character refuses it.
    """
    request, log = _debug(project, recorded_gradle)
    answer = f"buildDir: {project}/app/build"
    decoded = project / "app" / "b\ufffdild"
    decoded.mkdir()
    edited = _edited(log, answer, f"buildDir: {decoded}")

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(edited, project))

    assert "could not be decoded" in str(refusal)


def test_metadata_nested_past_what_the_json_reader_can_read_is_a_refusal(project, recorded_gradle):
    """Not AGP's output: a damaged file. Its RecursionError escaped the typed refusal."""
    request, log = _debug(project, recorded_gradle)
    _files(project)["metadata"].write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")

    refusal = _refused("unsupported_metadata", lambda: request.resolve(log, project))

    assert "JSON" in str(refusal)


@pytest.mark.parametrize("linked", ["pointer", "metadata", "apk"])
def test_a_link_below_the_build_directory_is_refused_though_it_stays_inside(
    linked, project, recorded_gradle
):
    """Each file in turn moved elsewhere in the build directory, a link left in its place."""
    request, log = _debug(project, recorded_gradle)
    file = _files(project)[linked]
    kept = project / "app" / "build" / "kept"
    kept.mkdir()
    file.rename(kept / file.name)
    file.symlink_to(kept / file.name)
    assert file.is_file()

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(log, project))

    assert str(file) in str(refusal)
    assert str(kept / file.name) in str(refusal)


def test_a_linked_directory_that_changes_where_dot_dot_leads_is_refused(project, recorded_gradle):
    """The pointer's directory is a link to a deeper one, so ``..`` from it reads two ways.

    Folded first, the pointer's path names the build's own metadata; followed
    first, it names a copy below the link's target. Neither is chosen.
    """
    request, log = _debug(project, recorded_gradle)
    build = project / "app" / "build"
    directory = _pointer(project).parent
    deep = build / "kept" / "a" / "b" / "c"
    deep.mkdir(parents=True)
    directory.rename(deep / directory.name)
    directory.symlink_to(deep / directory.name, target_is_directory=True)
    other = build / "kept" / "outputs" / "apk" / "debug"
    shutil.copytree(build / "outputs" / "apk" / "debug", other)
    climbing = directory / "../../../../outputs/apk/debug" / METADATA
    assert climbing.resolve() == other / METADATA

    refusal = _refused("unsupported_build_directory", lambda: request.resolve(log, project))

    assert "a link is on the way" in str(refusal)


@pytest.mark.parametrize(
    ("examined", "reason"),
    [("pointer", "no_metadata"), ("metadata", "no_metadata"), ("apk", "missing_apk")],
)
def test_a_file_that_cannot_be_examined_is_refused_not_raised(
    examined, reason, project, monkeypatch, recorded_gradle
):
    request, log = _debug(project, recorded_gradle)
    denied = _files(project)[examined]
    is_file = Path.is_file

    def refusing(self, **kwargs):
        if self == denied:
            raise PermissionError(13, "Permission denied", str(self))
        return is_file(self, **kwargs)

    monkeypatch.setattr(Path, "is_file", refusing)

    refusal = _refused(reason, lambda: request.resolve(log, project))

    assert "cannot be examined" in str(refusal)
    assert "Permission denied" in str(refusal)


@pytest.mark.parametrize("holder", ["pointer", "metadata"])
def test_a_path_that_cannot_be_followed_is_refused_not_raised(holder, project, recorded_gradle):
    """A NUL in a name the pointer or the metadata holds: no path at all."""
    request, log = _debug(project, recorded_gradle)
    if holder == "pointer":
        pointer = _pointer(project)
        text = _edited(pointer.read_text(encoding="utf-8"), "outputs", "out\x00puts")
        pointer.write_text(text, encoding="utf-8")
    else:
        _rewrite(project / OUTPUTS / "debug" / METADATA, _set_element("outputFile", "a\x00.apk"))

    refusal = _refused("path_outside_build_directory", lambda: request.resolve(log, project))

    assert "cannot be followed" in str(refusal)


def test_a_link_that_leads_back_to_itself_is_refused_not_raised(project, recorded_gradle):
    request, log = _debug(project, recorded_gradle)
    apk = project / OUTPUTS / "debug" / "app-debug.apk"
    apk.unlink()
    apk.symlink_to(apk)

    with pytest.raises(ArtifactRefusal) as caught:
        request.resolve(log, project)

    # Python 3.12 cannot follow the loop; a later one follows it to no file.
    assert caught.value.reason in ("path_outside_build_directory", "missing_apk")


# --- The refusal an agent reads -------------------------------------------------


@pytest.mark.parametrize("module", [None, ":app"])
def test_a_refusal_carries_the_stage_the_build_the_request_where_it_looked_and_why(
    module, project, recorded_gradle
):
    refusal = _refused(
        "several_candidates",
        lambda: _resolve(project, "splits", recorded_gradle, "debug", module),
    )
    looked = [str(_pointer(project)), str(project / OUTPUTS / "debug" / METADATA)]

    failure = refusal.failure(BUILD_ID)

    assert isinstance(failure, cli.Failure)
    assert failure.exit_status == cli.EXIT_FAILURE
    text = str(failure)
    for said in ("artifact", BUILD_ID, "variant debug", *looked, "ABI=arm64-v8a"):
        assert said in text, f"{said!r} is not in the refusal's text: {text}"
    assert ("module :app" in text) is (module is not None)
    assert ("no --module" in text) is (module is None)
    assert printed_command(failure.remedy, "build_and_test.py") == ["--get-log", BUILD_ID]
    assert failure.details == {
        "stage": "artifact",
        "build_id": BUILD_ID,
        "reason": "several_candidates",
        "module": module,
        "variant": "debug",
        "searched": looked,
        "candidates": refusal.candidates,
    }
    json.dumps(failure.details)


def test_a_refusal_for_a_build_that_was_not_cached_says_so(recorded_gradle):
    refusal = _refused(
        "unverified_provenance",
        lambda: ApkRequest(variant="debug").packaging_task(_log("release", recorded_gradle)),
    )

    failure = refusal.failure(None)

    assert "not cached" in str(failure)
    assert "--get-log" not in failure.remedy
    assert failure.details["build_id"] is None


def test_a_reason_that_is_not_one_is_a_programming_error():
    with pytest.raises(ValueError, match="not a reason"):
        ArtifactRefusal("looks_fine", "problem", "remedy", variant="debug")


# --- From a finished build to its APK: the runner -------------------------------


def _gradle(monkeypatch, project: Path, *runs):
    """Mock gradlew: each run in turn prints its log and exits with its status.

    A run is a log, a ``(log, exit status)`` pair, or an exception to raise.
    Returns the commands started, the arguments after ``-p <project>`` only.
    """
    (project / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
    pending = list(runs)
    started: list[list[str]] = []

    def run(cmd, cwd, **kwargs):
        assert cmd[:4] == [str(project / "gradlew"), "--console=plain", "-p", str(project)]
        started.append(cmd[4:])
        assert pending, f"Gradle was started once more than expected: {cmd[4:]}"
        answer = pending.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        log, status = answer if isinstance(answer, tuple) else (answer, 0)
        return subprocess.CompletedProcess(cmd, status, stdout=log, stderr="")

    monkeypatch.setattr(builder_mod.subprocess, "run", run)
    return started


def test_a_build_is_asked_where_its_module_builds_only_when_told_to(
    project, monkeypatch, recorded_gradle
):
    started = _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        _log("debug", recorded_gradle, project),
    )
    runner = BuildRunner(str(project), module=":app", variant="debug")

    plain = runner.build()
    located = runner.build(locate=True)

    assert started == [[":app:assembleDebug"], [":app:assembleDebug", *QUESTION]]
    assert (plain.success, located.success) == (True, True)
    # The answer's lines are no error or warning of the build's.
    assert located.errors == plain.errors == []
    assert not [warning for warning in located.warnings if "buildDir" in str(warning)]
    assert not [warning for warning in located.warnings if "Project ':app'" in str(warning)]


def test_a_located_build_resolves_to_its_apk_from_its_own_log(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "debug", recorded_gradle)
    started = _gradle(monkeypatch, project, _log("debug", recorded_gradle, project))
    runner = BuildRunner(str(project), module="app", variant="debug")

    built = runner.build(locate=True)
    located = runner.resolve_apk(built)
    resolved = located.apk

    assert resolved.apk == project / OUTPUTS / "debug" / "app-debug.apk"
    assert resolved.application_id == PACKAGE
    assert resolved.module == ":app"
    assert (resolved.reused, resolved.rerun) == (False, False)
    # One invocation: the build's own, and it is the run handed back.
    assert started == [[":app:assembleDebug", *QUESTION]]
    assert located.run is built


@pytest.mark.parametrize("first", ["debug", "rerun"])
def test_without_a_module_the_log_names_it_and_the_same_task_is_run_again_with_the_question(
    first, project, monkeypatch, recorded_gradle
):
    """``assembleDebug`` in every project, then the same with ``:app``'s question.

    The second run is recorded as just that (assemble_debug_located_rerun):
    packaging ``UP-TO-DATE``. It is the build whose APK this is, so whether
    the APK was reused is its to say, whatever the first build did.
    """
    _materialize(project, "rerun", recorded_gradle)
    started = _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED[first]),
        _log("rerun", recorded_gradle, project),
    )
    runner = BuildRunner(str(project), variant="debug")
    built = runner.build(locate=True)

    located = runner.resolve_apk(built)
    resolved = located.apk

    assert started == [["assembleDebug"], ["assembleDebug", *QUESTION]]
    assert resolved.apk == project / OUTPUTS / "debug" / "app-debug.apk"
    assert resolved.module == ":app"
    assert resolved.packaging_task == ":app:packageDebug"
    assert (resolved.reused, resolved.rerun) == (True, True)
    # The second run is handed back whole, so its log can be kept beside the
    # first's: the APK is its, and a build id holding only the first run's
    # log would show another invocation's account.
    assert located.run is not built
    assert located.run.stdout == _log("rerun", recorded_gradle, project)
    assert located.run.tasks == ["assembleDebug", *QUESTION]
    assert located.run.success is True


def test_a_second_run_that_builds_elsewhere_is_the_build_whose_apk_is_returned(
    project, monkeypatch, recorded_gradle
):
    """Nothing makes a project configure two invocations alike.

    The first run reused its APK in ``app/build`` (assemble_debug_rerun); the
    second, recorded with the build directory moved, packaged one in
    ``app/out``. Every field is the second run's: no half of the answer is
    one build's and the other half another's.
    """
    _materialize(project, "debug", recorded_gradle)
    _materialize(project, "moved", recorded_gradle)
    first = recorded_gradle(UNLOCATED["rerun"])
    assert "> Task :app:packageDebug UP-TO-DATE" in first.splitlines()
    _gradle(monkeypatch, project, first, _log("moved", recorded_gradle, project))
    runner = BuildRunner(str(project), variant="debug")

    located = runner.resolve_apk(runner.build())
    resolved = located.apk

    assert located.run.stdout == _log("moved", recorded_gradle, project)
    assert resolved.build_dir == project / "app" / "out"
    assert resolved.apk.is_relative_to(project / "app" / "out")
    assert (resolved.reused, resolved.rerun) == (False, True)


def test_a_build_made_without_the_question_is_asked_once_its_log_is_read(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "debug", recorded_gradle)
    started = _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        _log("debug", recorded_gradle, project),
    )
    runner = BuildRunner(str(project), module=":app", variant="debug")

    resolved = runner.resolve_apk(runner.build()).apk

    assert started == [[":app:assembleDebug"], [":app:assembleDebug", *QUESTION]]
    assert resolved.apk.name == "app-debug.apk"
    assert resolved.rerun is True


def test_the_run_that_answers_must_itself_stand_behind_the_apk(
    project, monkeypatch, recorded_gradle
):
    """The second run's log is the one read: here it is a release build's."""
    _materialize(project, "release", recorded_gradle)
    _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        _log("release", recorded_gradle, project),
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unverified_provenance", lambda: runner.resolve_apk(runner.build()))

    assert "packageDebug" in str(refusal)
    # The run whose log refused is handed back with the refusal.
    assert refusal.run.stdout == _log("release", recorded_gradle, project)


def test_a_question_gradle_fails_to_answer_is_an_artifact_refusal(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "debug", recorded_gradle)
    _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        (recorded_gradle("gradle_kotlin_compile_error"), 1),
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unknown_build_directory", lambda: runner.resolve_apk(runner.build()))

    assert "exited 1" in str(refusal)
    assert "assembleDebug :app:properties --property buildDir" in str(refusal)
    assert refusal.variant == "debug"
    assert refusal.module is None
    # Reduced to a reason before; now the failing run itself, so its errors
    # can be cached and read back (`--get-errors`) instead of lost.
    assert refusal.run.stdout == recorded_gradle("gradle_kotlin_compile_error")
    assert refusal.run.returncode == 1
    assert refusal.run.errors


def test_a_question_gradle_does_not_answer_in_time_is_an_artifact_refusal(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "debug", recorded_gradle)
    _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        subprocess.TimeoutExpired(["gradlew"], builder_mod.BUILD_TIMEOUT),
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unknown_build_directory", lambda: runner.resolve_apk(runner.build()))

    assert f"timed out after {builder_mod.BUILD_TIMEOUT}s" in str(refusal)
    assert refusal.run.timed_out is True


def test_a_second_run_cut_off_inside_a_character_is_still_handed_back(
    project, monkeypatch, recorded_gradle
):
    """A timeout's output is raw bytes, and can end part-way through a character.

    The recorded log's first lines, then the first byte of a two-byte UTF-8
    character: decoded strictly, that raised before the run existed, and the
    second run's log was lost with it.
    """
    _materialize(project, "debug", recorded_gradle)
    prefix = "".join(recorded_gradle(UNLOCATED["debug"]).splitlines(keepends=True)[:5])
    # Printed with CRLF, as on Windows: text mode reads either as `\n`.
    cut = prefix.replace("\n", "\r\n").encode("utf-8") + "\u00e9".encode("utf-8")[:1]
    _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        subprocess.TimeoutExpired(["gradlew"], builder_mod.BUILD_TIMEOUT, output=cut, stderr=b""),
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unknown_build_directory", lambda: runner.resolve_apk(runner.build()))

    assert refusal.run.timed_out is True
    assert refusal.run.stdout.startswith(prefix), refusal.run.stdout


def test_a_question_gradle_cannot_be_started_for_is_an_artifact_refusal(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "debug", recorded_gradle)
    _gradle(
        monkeypatch,
        project,
        recorded_gradle(UNLOCATED["debug"]),
        OSError(8, "Exec format error"),
    )
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unknown_build_directory", lambda: runner.resolve_apk(runner.build()))

    assert "could not start" in str(refusal)
    assert "Exec format error" in str(refusal)
    assert refusal.run is None


def test_a_failed_build_s_output_is_never_resolved(project, monkeypatch, recorded_gradle):
    """Everything an earlier good build left is on disk; this build failed."""
    _materialize(project, "debug", recorded_gradle)
    started = _gradle(monkeypatch, project, (recorded_gradle("gradle_kotlin_compile_error"), 1))
    runner = BuildRunner(str(project), variant="debug")
    result = runner.build(locate=True)
    assert result.success is False

    refusal = _refused("unverified_provenance", lambda: runner.resolve_apk(result))

    assert "did not succeed" in str(refusal)
    assert started == [["assembleDebug"]]


def test_gradle_is_not_run_again_when_the_log_already_refuses(
    project, monkeypatch, recorded_gradle
):
    _materialize(project, "release", recorded_gradle)
    started = _gradle(monkeypatch, project, recorded_gradle(UNLOCATED["release"]))
    runner = BuildRunner(str(project), variant="debug")

    refusal = _refused("unverified_provenance", lambda: runner.resolve_apk(runner.build()))

    assert started == [["assembleDebug"]]
    assert refusal.variant == "debug"
    assert refusal.module is None
    assert refusal.run is None
