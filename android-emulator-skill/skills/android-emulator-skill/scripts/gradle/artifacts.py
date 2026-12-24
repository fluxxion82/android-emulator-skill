#!/usr/bin/env python3
"""
Which APK a build produced, and the applicationId it installs as.

Reads one build's log and the files that log leads to; starts no subprocess and
touches no device. ``BuildRunner.resolve_apk`` supplies the log.

Nothing on disk says which APK a build produced. Recorded (gradle-8.13, AGP
8.13.2, ``assemble_*`` and ``apk_located_*``):

* an unchanged rerun reuses the APK it wrote before -- same bytes, same
  modification time, older than the run (``assemble_debug_rerun``);
* a release build leaves an earlier debug build's APK, metadata and pointer
  where they were (``apk_located_release_after_debug``);
* a module can build somewhere other than ``<module>/build``
  (``apk_located_moved_build_dir``);
* AGP can put a variant's APK somewhere other than ``outputs/apk``, and what
  an earlier build wrote there stays (``apk_located_apk_location``,
  ``apk_located_build_abi``).

So neither the newest file, nor a file's age, nor a conventional path is the
rule. The rule is the build's own account: every step is read from the log of
one Gradle invocation, or from a file that log leads to.

1. **The log names the packaging task the build completed.** ``> Task
   :app:packageDebug``, executed (no word after it) or ``UP-TO-DATE``. A
   variant whose packaging task is not in the log is not this build's output,
   whatever is on disk for it.
2. **The same log says where the module builds.** The invocation carries the
   question (:func:`build_dir_question`), and Gradle prints the answer under
   that task's own header, in a block whose every line is recorded. It is
   asked in the invocation that built, not in one made afterwards: a second
   invocation configures the build again, and nothing makes a build script
   configure it the same way.
3. **AGP's pointer names the variant's metadata.** The task that writes it,
   ``create<Variant>ApkListingFileRedirect``, must have completed in the same
   log. Its ``redirect.txt``, below the build directory, holds the path of the
   variant's ``output-metadata.json`` wherever AGP put it. AGP writes it for
   the IDE, at a place that stays the same wherever a build puts its APK
   (``ListingFileRedirectTask`` in AGP's sources says as much).
4. **The metadata names the APK and the applicationId.** Its ``variantName``
   must be the variant of step 1; its one element must be of type ``SINGLE``
   with no filters, and its ``outputFile`` is read against the directory the
   pointer named the metadata in, as AGP reads it.

From the project's directory down, a path is read only where following its
links changes nothing: the build directory as Gradle prints it, inside the
project, and below it the pointer, the metadata and the APK, each with its
``..`` folded. One that a link takes anywhere else is refused, whether or not
that is outside the build directory, and so is one the file system cannot open
as spelled (``a/../`` folds away an ``a`` that is a file, or missing; a ``/``
after a file's name stops it). Gradle prints a build directory as it is
configured, a link not followed, and AGP writes the pointer's path from that
spelling (both seen by hand); read from where the link leads, the same path
can name what an earlier build left. And where the two readings of ``..``
differ, AGP's own readers do not agree on which is meant (its pointer reader
leaves ``..`` to the file system, its metadata loader folds it first). The
project's own directory may be reached through links: Gradle prints it with
them followed (seen by hand). A path that cannot be followed is refused too.

Anything else is refused (:class:`ArtifactRefusal`) with a reason, where it
looked and what it found: several modules or several APKs are listed, never
chosen among. What is read is held to the shape the recordings have -- the
log's lines, the pointer's two lines, the metadata fields used here -- and
nothing is concluded from a shape they do not.

**What it assumes.** The resolver reads a log and then the disk. Four things
it cannot see are taken as given, and where one does not hold it can return
an APK the build did not produce:

* *The packaging task and the pointer's task do what AGP's do.* A header says
  that a task ran, not what it did. Gradle prints the same header for a task
  with no actions (``assembleDebug``, in ``assemble_debug_located``), so a
  plugin that empties ``packageDebug`` leaves an accepted header over what an
  earlier build wrote.
* *The pointer is where AGP 8.13.2 was recorded writing it.* Step 3 does not
  ask the task where it wrote; Gradle's command line has no way to. AGP's
  sources call that location one that never changes, and do not lock it: a
  plugin or script that moves the task's output leaves any older pointer at
  the recorded place to be read.
* *Nothing else writes the build's output until the APK has been used.* The
  log is of one invocation; the files are read when
  :meth:`ApkRequest.resolve` is called, and the APK later still. A build run
  in between, by anything, can have rewritten them.
* *Names reach it as they are on disk.* The build directory comes through
  Gradle's console, read in this process's locale encoding, and the
  metadata's path through AGP's pointer, read as UTF-8. A line feed in a name
  spreads it over lines; a carriage return at a name's end is read as part
  of the line's end; a letter the daemon's charset cannot write, or one read
  back in another encoding, arrives as another (AGP writes the pointer in
  Java's default charset). Each way the name passes for a different one.
  UTF-8 throughout, and names without line breaks, are what is supported.

Nor is it a defence against the build itself: a build script runs code of its
own, and can print the lines Gradle prints or put another file where a task
wrote one.
"""

import dataclasses
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from common import cli

# The stage of ``build_and_test --run`` these refusals belong to.
STAGE = "artifact"

# The task that answers where a project builds, and the property asked for.
QUESTION_TASK = "properties"
BUILD_DIR_PROPERTY = "buildDir"
# From a module's build directory to AGP's pointers, one per variant:
# intermediates/apk_ide_redirect_file/<variant>/<the task that wrote it>/redirect.txt
POINTERS = ("intermediates", "apk_ide_redirect_file")
POINTER_NAME = "redirect.txt"
# The pointer's two lines (every ``apk_located_*`` snapshot): this comment,
# then the metadata's path, relative to the pointer's own directory.
POINTER_HEADER = "#- File Locator -"
POINTER_KEY = "listingFile="
METADATA_NAME = "output-metadata.json"
# The only format version recorded (every ``output_metadata_*`` fixture).
METADATA_VERSION = 3
# The artifact type and the lone element's type of every installable recording.
ARTIFACT_TYPE = "APK"
SINGLE = "SINGLE"

# What Gradle prints after a task that reused its previous output.
REUSED = "UP-TO-DATE"
# The packaging outcomes a recording shows standing behind the APK: executed
# (Gradle prints no word) and UP-TO-DATE. NO-SOURCE, SKIPPED and FAILED are
# recorded on other tasks and vouch for nothing; FROM-CACHE is not recorded.
VERIFIED_OUTCOMES = ("", REUSED)

REASONS = (
    "no_metadata",
    "unsupported_metadata",
    "several_candidates",
    "missing_apk",
    "path_outside_build_directory",
    "unsupported_build_directory",
    "unverified_provenance",
    "root_project_application",
    "unknown_build_directory",
)

# A task's header under --console=plain: "> Task :app:packageDebug", with one
# of Gradle's outcomes after it unless the task executed ("> Task
# :app:packageDebug UP-TO-DATE"). Recorded logs print these four and no
# other; FROM-CACHE is the build cache's. A `> Task ` line of any other shape
# is no header this reads (:func:`unread_headers`).
_OUTCOMES = ("UP-TO-DATE", "NO-SOURCE", "SKIPPED", "FROM-CACHE", "FAILED")
_TASK_LINE = re.compile(
    rf"> Task (?P<path>(?::[^:\s]+)+)(?: (?P<outcome>{'|'.join(map(re.escape, _OUTCOMES))}))?"
)

# An applicationId as Android defines one: two or more dot-separated segments,
# each starting with a letter, of letters, digits and underscores. It goes on
# to `adb shell` command lines, so nothing else is let through.
_APPLICATION_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


@dataclass(frozen=True)
class TaskLine:
    """One ``> Task`` header of a build's log.

    Attributes:
        module: The Gradle path of the task's project (``:app``,
            ``:feature:login``); empty for the root project.
        name: The task's name (``packageDebug``).
        outcome: The word Gradle printed after it (``UP-TO-DATE``,
            ``NO-SOURCE``, ``SKIPPED``, ``FAILED``); empty when the task
            executed, which prints none.
    """

    module: str
    name: str
    outcome: str

    @property
    def path(self) -> str:
        """The task's full Gradle path, ``:app:packageDebug``."""
        return f"{self.module}:{self.name}"


# What ``properties --property buildDir`` prints below its header (every
# ``assemble_*_located*`` log): a blank line, Gradle's banner for the project
# between two rules, a blank line, the answer, one blank line, and then
# something else. A project with a description has it after its name
# (``assemble_debug_located_described``). When the question's task is the
# build's last, what a build-finished listener prints comes between the answer
# and that blank line (``assemble_debug_located_build_finished``; setup-gradle's
# init script prints there in CI).
_RULE = "-" * 60
_ANSWER = f"{BUILD_DIR_PROPERTY}: "
# The lines from the header's next one to the answer's, and the block as shown
# in a refusal.
_ANSWER_HEAD = 6
_ANSWER_BLOCK = 8
# The lines under the answer a refusal quotes.
_UNDER_SHOWN = 3


def _headers(log: str) -> list[tuple[int, TaskLine]]:
    """Each ``> Task`` header of a log with the number of its line, counted from 0.

    Lines end at a line feed and nowhere else, so that a line is read as
    Gradle printed it.
    """
    headers = []
    for number, line in enumerate(log.split("\n")):
        match = _TASK_LINE.fullmatch(line.rstrip())
        if match:
            module, _, name = match.group("path").rpartition(":")
            headers.append((number, TaskLine(module, name, match.group("outcome") or "")))
    return headers


def _flavored(tasks: Sequence[TaskLine], wanted: str) -> list[TaskLine]:
    """The packaging tasks of a flavor's variant of ``wanted``'s build type, ``wanted`` aside.

    ``wanted`` is ``package<variant>`` casefolded: ``packageFreeDebug`` is one
    of ``packagedebug``'s.
    """
    suffix = wanted.removeprefix("package")
    return [
        task
        for task in tasks
        if task.name.startswith("package")
        and task.name.casefold().endswith(suffix)
        and task.name.casefold() != wanted
    ]


def unread_headers(log: str) -> list[str]:
    """Each line that starts as a ``> Task`` header and is not one this reads, as printed."""
    return [
        line.rstrip()
        for line in log.split("\n")
        if line.startswith("> Task ") and _TASK_LINE.fullmatch(line.rstrip()) is None
    ]


# In a header this does not read, a task word: ``:package...`` up to a blank
# or the end of the line, in any letters a flavor's name can have.
_UNREAD_TASK = re.compile(r":(?P<name>package[^\s:]*)(?=\s|$)")


def unread_packaging(log: str, wanted: str, module: str | None) -> list[str]:
    """The unread headers (:func:`unread_headers`) that may package an application.

    A header counts when a ``:package...`` word in it is ``wanted`` or a
    flavor's variant of it, by :func:`_flavored`'s rule, so
    ``packageDebugResources`` is none. With ``module`` named, only a header
    whose text before that word is the module counts: another module's is no
    candidate for it.
    """
    suffix = wanted.removeprefix("package")
    found = []
    for header in unread_headers(log):
        body = header.removeprefix("> Task ")
        if any(
            match.group("name").casefold().endswith(suffix)
            and module in (None, body[: match.start()])
            for match in _UNREAD_TASK.finditer(body)
        ):
            found.append(header)
    return found


def task_lines(log: str) -> list[TaskLine]:
    """Every ``> Task`` header in a build's log, in the order Gradle printed them."""
    return [task for _, task in _headers(log)]


def _answer(lines: list[str], module: str) -> tuple[str, list[str]] | None:
    """The answer in the lines below the question's header, and the lines printed under it.

    Read by position, not searched for: a ``buildDir:`` line anywhere else,
    whoever printed it, is not an answer. The answer itself is taken as
    printed, trailing blanks included -- they are part of a directory's name.

    Under the answer, before the blank line that closes the block, are the
    lines a build-finished listener printed when the question's task was the
    build's last; none of them is blank, a task header or another answer.
    They are returned for the caller to tell from the rest of a name that
    holds a line feed.

    Returns:
        The answer and the lines under it, or None if the lines are not the block.
    """
    banner = f"Project '{module}'"
    if len(lines) < _ANSWER_HEAD:
        return None
    blank, rule, project, ruled, spaced, answer = lines[:_ANSWER_HEAD]
    shaped = (
        blank == spaced == ""
        and rule == ruled == _RULE
        and (project == banner or project.startswith(f"{banner} - "))
        and answer.startswith(_ANSWER)
        and len(answer) > len(_ANSWER)
    )
    if not shaped:
        return None
    under = []
    for line in lines[_ANSWER_HEAD:]:
        if line.startswith(_ANSWER):
            return None
        if line == "" or _TASK_LINE.fullmatch(line.rstrip()):
            break
        under.append(line)
    closing = lines[_ANSWER_HEAD + len(under) : _ANSWER_HEAD + len(under) + 2]
    if len(closing) < 2 or closing[0] != "" or closing[1] == "":
        return None
    return answer.removeprefix(_ANSWER), under


def build_dir_question(module: str) -> list[str]:
    """The Gradle arguments that make a build's own log say where ``module`` builds.

    Added to the build's tasks, not run on their own: recorded as
    ``assemble_debug_located``. One property a task -- Gradle refuses a second
    ``--property``. It is one more task in the build: Gradle orders it among
    the others (recorded before packaging, though named after assemble), and a
    project whose ``properties`` task fails fails the build with it.
    """
    return [f"{module}:{QUESTION_TASK}", "--property", BUILD_DIR_PROPERTY]


def is_located(log: str, module: str) -> bool:
    """Whether ``log`` is of a build that was asked where ``module`` builds.

    Asked, not answered: a log that holds the question's header is not asked
    again, whatever is under it.
    """
    return any(task.module == module and task.name == QUESTION_TASK for task in task_lines(log))


@dataclass(frozen=True)
class ResolvedApk:
    """The APK a build produced, and what its metadata says of it.

    ``build_dir`` and each path below it lead where they say, their links
    followed or not; the project's own directory has its links followed.

    Attributes:
        apk: The APK file.
        application_id: The package it installs as.
        variant: The variant, as AGP spells it (``proDebug``).
        module: The Gradle path of the module that packaged it.
        build_dir: The module's build directory, as the build's log gave it.
        pointer: AGP's ``redirect.txt`` that named the metadata.
        metadata: The ``output-metadata.json`` that named the APK.
        element_type: The metadata element's type; ``SINGLE``.
        filters: The element's filters; empty, as a ``SINGLE`` element's are.
        packaging_task: The task in the build's log that stands behind it.
        reused: Whether that task was ``UP-TO-DATE``: the build reused an APK
            written by an earlier one rather than writing it.
        rerun: Whether the build's own log did not say where the module
            builds, so that the same task was run once more with the question.
            Every other field then describes that second run, ``reused``
            included: it is the build whose APK this is.
    """

    apk: Path
    application_id: str
    variant: str
    module: str
    build_dir: Path
    pointer: Path
    metadata: Path
    element_type: str
    filters: list[dict[str, str]]
    packaging_task: str
    reused: bool
    rerun: bool = False

    def as_dict(self) -> dict[str, object]:
        """The same, as JSON types."""
        held = dataclasses.asdict(self)
        return {
            key: str(value) if isinstance(value, Path) else value for key, value in held.items()
        }


class ArtifactRefusal(Exception):  # noqa: N818 -- reads as a refusal at the call site
    """No supported, verified APK can be selected for a build.

    Raised with what was asked for and what was found; :meth:`failure` words
    it for the caller once the build's id is known.

    Attributes:
        reason: One of :data:`REASONS`.
        remedy: What to do about it.
        variant: The variant asked for.
        module: The module asked for, or None when ``--module`` was not passed.
        searched: Where it looked.
        candidates: What it found and would not choose among.
        run: The Gradle run whose log it read, when that was not the build's
            own: the second run ``BuildRunner.resolve_apk`` made (a
            ``BuildResult``), set by it -- so a caller keeps that run's log,
            errors and timeout beside the build's. None otherwise.
    """

    def __init__(
        self,
        reason: str,
        problem: str,
        remedy: str,
        *,
        variant: str,
        module: str | None = None,
        searched: Sequence[str] = (),
        candidates: Sequence[object] = (),
    ):
        if reason not in REASONS:
            raise ValueError(f"not a reason an artifact is refused for: {reason!r}")
        super().__init__(problem)
        self.reason = reason
        self.remedy = remedy
        self.variant = variant
        self.module = module
        self.searched = list(searched)
        self.candidates = list(candidates)
        self.run: object | None = None

    def failure(self, build_id: str | None) -> cli.Failure:
        """The refusal as the shared failure, naming the stage and the build.

        The text carries everything -- the stage, the build, the module and
        variant asked for, the reason, where it looked: ``details`` reach only
        a ``--json`` caller.

        Args:
            build_id: The id the build was cached under, or None when it was not.
        """
        build = f"build {build_id}" if build_id else "build not cached"
        asked = f"module {self.module}" if self.module else "no --module"
        looked = f"; looked in {', '.join(self.searched)}" if self.searched else ""
        error = (
            f"no supported, verified APK can be selected (stage {STAGE}, {build}; "
            f"{asked}, variant {self.variant}): {self}{looked}"
        )
        remedy = self.remedy
        if build_id:
            log = cli.invocation("build_and_test.py", "--get-log", build_id)
            remedy = f"{remedy} The Gradle log: `{log}`."
        details = {
            "stage": STAGE,
            "build_id": build_id,
            "reason": self.reason,
            "module": self.module,
            "variant": self.variant,
            "searched": self.searched,
            "candidates": self.candidates,
        }
        return cli.Failure(error, remedy, details)


def _capitalized(name: str) -> str:
    """The first letter upper-cased and the rest left alone, as AGP names tasks."""
    return f"{name[:1].upper()}{name[1:]}"


def _packaged_variant(task_name: str) -> str:
    """The variant a ``package<Variant>`` task packages: ``packageProDebug`` -> ``proDebug``."""
    variant = task_name.removeprefix("package")
    return f"{variant[:1].lower()}{variant[1:]}"


def _filters(element: dict) -> list[str]:
    """An element's filters as ``ABI=x86_64`` words."""
    return [f"{item['filterType']}={item['value']}" for item in element["filters"]]


@dataclass(frozen=True)
class ApkRequest:
    """The variant, and the module if one was named, whose APK is asked for.

    Attributes:
        variant: The variant as the caller spelled it. Compared without case:
            Gradle resolves a miscased task name (recorded:
            gradle_miscased_variant_resolves), so the build may have run.
        module: The module's Gradle path (``:app``), or None when ``--module``
            was not passed. Stored with its leading colon.
    """

    variant: str
    module: str | None = None

    def __post_init__(self) -> None:
        if self.module is not None and not self.module.startswith(":"):
            object.__setattr__(self, "module", f":{self.module}")

    def refuse(
        self,
        reason: str,
        problem: str,
        remedy: str,
        *,
        searched: Sequence[str] = (),
        candidates: Sequence[object] = (),
    ) -> NoReturn:
        """Raise an :class:`ArtifactRefusal` carrying this request."""
        raise ArtifactRefusal(
            reason,
            problem,
            remedy,
            variant=self.variant,
            module=self.module,
            searched=searched,
            candidates=candidates,
        )

    def packaging_task(self, log: str) -> TaskLine:
        """The packaging task a build's log shows it completed for this request.

        ``package<Variant>`` in the named module; without one, in the single
        module that has it. This is the provenance of everything read
        afterwards: a variant this returns no task for was not packaged by the
        build, and what is in its directory is a leftover.

        Args:
            log: The build's standard output, as ``--console=plain`` printed it.

        Returns:
            The one task line, executed or ``UP-TO-DATE``.

        Raises:
            ArtifactRefusal: No such task; several modules have one; the name
                is a build type of a flavored project; the task is printed
                more than once; it ended some other way; or it belongs to the
                root project.
        """
        wanted = f"package{self.variant}".casefold()
        searched = ["the `> Task` lines of the build's log"]
        tasks = task_lines(log)
        named = [task for task in tasks if task.name.casefold() == wanted]
        ours = [task for task in named if self.module in (None, task.module)]

        if not ours:
            self._refuse_unpackaged(tasks, named, wanted, searched)
        # Every later match (pointer task, question, banner, a second run) is
        # against the one chosen here, so no lossy name is chosen.
        self._refuse_lossy(ours, searched)

        paths = sorted({task.path for task in ours})
        modules = sorted({task.module for task in ours})
        # A header naming a packaging task of the variant in a shape this does
        # not read (a module name with a space, words after the outcome) may be
        # another application: it is refused, not passed over.
        unread = unread_packaging(log, wanted, self.module)
        if unread:
            self.refuse(
                "several_candidates",
                f"{len(unread)} `> Task` line(s) name a packaging task of variant "
                f"{self.variant} in a shape this does not read ({'; '.join(unread)}), beside "
                f"{', '.join(paths)}",
                (
                    "Name the application module with --module."
                    if self.module is None
                    else f"Check how the build prints {self.module}'s tasks: one `> Task` line "
                    "is in a shape this does not read."
                ),
                searched=searched,
                candidates=[*paths, *(h.removeprefix("> Task ") for h in unread)],
            )
        if self.module is None:
            # A module packaging the build type by name beside another module's
            # flavors of it is two applications; the exact name does not win.
            beside = [t for t in _flavored(tasks, wanted) if t.module not in modules]
            self._refuse_lossy(beside, searched)
            paths = sorted({*paths, *(task.path for task in beside)})
            modules = sorted({*modules, *(task.module for task in beside)})
        if len(modules) > 1:
            passes = " or ".join(f"--module {module}" for module in modules if module)
            self.refuse(
                "several_candidates",
                f"{len(modules)} modules packaged variant {self.variant}: {', '.join(paths)}",
                f"Name the application module: pass {passes}.",
                searched=searched,
                candidates=paths,
            )
        if len(paths) > 1:
            self.refuse(
                "several_candidates",
                f"{len(paths)} packaging tasks read back as variant {self.variant} without "
                f"case: {', '.join(paths)}",
                "Pass --variant spelled exactly as the variant you mean.",
                searched=searched,
                candidates=paths,
            )
        task = ours[0]
        if len(ours) > 1:
            self.refuse(
                "unverified_provenance",
                f"the build's log names {task.path} {len(ours)} times; a build runs a task "
                "once, so the lines cannot all be Gradle's",
                "Read the log for what else prints `> Task` lines (a build script, a "
                "plugin), then rerun.",
                searched=searched,
            )
        if not task.module:
            self.refuse(
                "root_project_application",
                f"the application is the build's root project ({task.path}); only an "
                "application in a subproject, such as :app, is supported",
                "Install the APK yourself (`adb install`): no recording covers a root-project "
                "application, so its output is not resolved.",
                searched=searched,
            )
        if task.outcome not in VERIFIED_OUTCOMES:
            self.refuse(
                "unverified_provenance",
                f"{task.path} ended {task.outcome}; only a packaging task that executed or "
                f"was {REUSED} is known to stand behind its APK",
                "Rerun the build; if the task ends the same way, the log says why.",
                searched=searched,
            )
        return task

    def _refuse_unpackaged(
        self, tasks: list[TaskLine], named: list[TaskLine], wanted: str, searched: list[str]
    ) -> NoReturn:
        """Refuse a log with no packaging task for the request, saying what it has instead."""
        expected = f"package{_capitalized(self.variant)}"
        if self.module:
            expected = f"{self.module}:{expected}"
        # `assembleDebug` in a flavored project packages each flavor's variant
        # and none called debug (recorded: assemble_flavored_debug). Named, the
        # module's own flavors are the answer before another module's task.
        flavors = [task for task in _flavored(tasks, wanted) if self.module in (None, task.module)]
        self._refuse_lossy(flavors, searched)
        flavored = {task.path: _packaged_variant(task.name) for task in flavors}
        if flavored:
            listed = sorted(flavored)
            passes = " or ".join(
                f"--variant {variant}" for variant in sorted(set(flavored.values()))
            )
            self.refuse(
                "several_candidates",
                f"the build packaged no variant {self.variant}: its log names "
                f"{', '.join(listed)}, so {self.variant!r} is a build type of a flavored "
                "project and each flavor has an APK of its own",
                f"Build one variant: pass {passes}.",
                searched=searched,
                candidates=listed,
            )
        if named:
            # Only with --module, and after the module's own flavors: the variant
            # was packaged, in other modules.
            self._refuse_lossy(named, searched)
            elsewhere = sorted({task.path for task in named})
            self.refuse(
                "unverified_provenance",
                f"the build's log names no packaging task {expected}; the variant was "
                f"packaged by {', '.join(elsewhere)}",
                "Pass --module the application module the build packaged.",
                searched=searched,
                candidates=elsewhere,
            )
        self.refuse(
            "unverified_provenance",
            f"the build's log names no packaging task {expected}, so nothing says this "
            f"build produced an APK for variant {self.variant}",
            "Check --variant names a variant of an application module (and --module that "
            "module). The task lines are Gradle's plain console output: a build that "
            "prints none, as under org.gradle.logging.level=quiet, cannot be verified.",
            searched=searched,
        )

    def _refuse_lossy(self, tasks: list[TaskLine], searched: list[str]) -> None:
        """Refuse when a task the request would be matched to has a name that did not decode.

        The build's log is decoded with replacement, so a stray byte cannot
        lose the run; two modules' or flavors' names can then read the same,
        and a name offered as ``--module`` or ``--variant`` would not match
        the next build's.
        """
        lossy = sorted({task.path for task in tasks if "\ufffd" in task.path})
        if lossy:
            self.refuse(
                "unverified_provenance",
                f"the build's log names {', '.join(lossy)}, part of which could not be "
                "decoded (U+FFFD stands in for it), so which task packaged variant "
                f"{self.variant} is not known",
                "Run Gradle with an encoding this process reads (UTF-8), or install the APK "
                "yourself with `adb install`.",
                searched=searched,
            )

    def resolve(self, log: str, project_dir: Path) -> ResolvedApk:
        """The APK the build that printed ``log`` produced for this request.

        Args:
            log: The standard output of one successful Gradle invocation that
                built the variant and was asked where the module builds
                (:func:`build_dir_question`), as ``--console=plain`` printed it.
            project_dir: The Gradle project the build ran in.

        Returns:
            The one APK the variant's metadata names.

        Raises:
            ArtifactRefusal: Any step of the module's account does not hold;
                see :data:`REASONS`.
        """
        task = self.packaging_task(log)
        pointer_task = self._pointer_task(log, task)
        build_dir = self.build_directory(log, task.module, project_dir)

        where = build_dir.joinpath(
            *POINTERS, _packaged_variant(task.name), pointer_task.name, POINTER_NAME
        )
        searched = [str(where)]
        pointer = self._inside(where, build_dir, "AGP's pointer", searched)
        if not self._is_file(pointer, "no_metadata", searched):
            self.refuse(
                "no_metadata",
                f"{pointer_task.path} completed, but there is no {pointer}",
                f"AGP's pointer to a variant's {METADATA_NAME} is read only where AGP "
                "8.13.2 was recorded writing it; with another AGP, install the APK yourself "
                "with `adb install`.",
                searched=searched,
            )
        listing = self._listing(pointer, searched)
        metadata = self._inside(
            pointer.parent / listing,
            build_dir,
            f"the {METADATA_NAME} that {pointer} names",
            searched,
        )
        searched.append(str(metadata))
        if metadata.name != METADATA_NAME:
            self.refuse(
                "unsupported_metadata",
                f"{pointer} names {metadata}, which is not an {METADATA_NAME}",
                f"Only AGP's {METADATA_NAME} is read, as recorded with AGP 8.13.2.",
                searched=searched,
            )
        if not self._is_file(metadata, "no_metadata", searched):
            self.refuse(
                "no_metadata",
                f"{pointer} names {metadata}, and there is no such file",
                "Rerun the build with --clean.",
                searched=searched,
            )
        self._opens_as_spelled(
            pointer.parent, listing, "no_metadata", f"{pointer} names {listing!r}", searched
        )

        document = self._read(metadata, searched)
        element = self._element(document, metadata, task, searched)

        output_file = element["outputFile"]
        apk = self._inside(
            metadata.parent / output_file,
            build_dir,
            f"the APK {output_file!r} that {metadata} names",
            searched,
        )
        if not self._is_file(apk, "missing_apk", searched):
            self.refuse(
                "missing_apk",
                f"{metadata} names {apk} as its APK, and there is no such file",
                "Rerun the build with --clean.",
                searched=searched,
            )
        self._opens_as_spelled(
            metadata.parent,
            output_file,
            "missing_apk",
            f"{metadata} names {output_file!r} as its APK",
            searched,
        )
        return ResolvedApk(
            apk=apk,
            application_id=document["applicationId"],
            variant=document["variantName"],
            module=task.module,
            build_dir=build_dir,
            pointer=pointer,
            metadata=metadata,
            element_type=element["type"],
            filters=[dict(item) for item in element["filters"]],
            packaging_task=task.path,
            reused=task.outcome == REUSED,
        )

    def _pointer_task(self, log: str, packaging: TaskLine) -> TaskLine:
        """The task that wrote the variant's pointer, completed in the same log."""
        name = f"create{packaging.name.removeprefix('package')}ApkListingFileRedirect"
        found = [
            task
            for task in task_lines(log)
            if task.module == packaging.module and task.name == name
        ]
        vouched = [task for task in found if task.outcome in VERIFIED_OUTCOMES]
        if len(found) != 1 or not vouched:
            printed = ", ".join(f"{task.path} {task.outcome}".strip() for task in found)
            self.refuse(
                "unverified_provenance",
                f"the build's log does not show {packaging.module}:{name} completed once "
                f"({printed or 'no such line'}), so the pointer on disk to the variant's "
                f"{METADATA_NAME} is not known to be this build's",
                "Only a build whose log names that task, as AGP 8.13.2 was recorded "
                "doing, is resolved; with another AGP, install the APK yourself with "
                "`adb install`.",
                searched=["the `> Task` lines of the build's log"],
            )
        return vouched[0]

    def build_directory(self, log: str, module: str, project_dir: Path) -> Path:
        """Where ``module`` builds, as the build's own log answered; no link on the way.

        Raises:
            ArtifactRefusal: The log does not hold the question's header once,
                executed, with the recorded block under it; Gradle has no such
                property; the directory cannot be followed or is outside the
                project.
        """
        header = f"> Task {module}:{QUESTION_TASK}"
        searched = [f"what `{header}` printed in the build's log"]
        asked = [
            (number, task)
            for number, task in _headers(log)
            if task.module == module and task.name == QUESTION_TASK
        ]
        if not asked:
            self.refuse(
                "unknown_build_directory",
                f"the build's log has no `{header}`, so it does not say where module "
                f"{module} builds",
                "The answer is read from Gradle's plain console output: a build that "
                "prints no task headers, as under org.gradle.logging.level=quiet, cannot "
                "be verified.",
                searched=searched,
            )
        number, task = asked[0]
        if len(asked) > 1 or task.outcome:
            printed = ", ".join(
                "`" + f"{header} {found.outcome}".rstrip() + "`" for _, found in asked
            )
            self.refuse(
                "unknown_build_directory",
                f"the build's log holds {printed}; only one such header, of a task that "
                "executed, is known to have the answer under it",
                "Read the log for why the task did not run once (a build script that "
                "replaces or skips it, output Gradle printed in two parts), then rerun.",
                searched=searched,
            )
        below = log.split("\n")[number + 1 :]
        read = _answer(below, module)
        if read is None:
            block = below[:_ANSWER_BLOCK]
            self.refuse(
                "unknown_build_directory",
                f"what `{header}` printed is not the block Gradle 8.13 was recorded "
                f"printing (a blank line, a rule, `Project '{module}'`, a rule, a blank "
                f"line, `{_ANSWER}<path>`, any lines a listener printed under it, one "
                f"blank line): {block!r}",
                "Read the log for what else printed there. The block is read as Gradle "
                "8.13 prints it at its default log level, for a project whose description, "
                "if it has one, is a single line; otherwise install the APK yourself with "
                "`adb install`.",
                searched=searched,
            )
        answer, under = read
        if answer == "null":
            # What Gradle prints for a property it does not have (recorded:
            # gradle_properties_no_such_property): `<name>: null`.
            self.refuse(
                "unknown_build_directory",
                f"Gradle reports no {BUILD_DIR_PROPERTY} property for module {module}",
                "This Gradle does not answer the question asked of it; install the APK "
                "yourself with `adb install`.",
                searched=searched,
            )
        if "\ufffd" in answer:
            # The build's log is decoded with replacement, so a stray byte
            # cannot lose the run; a path holding one is not the directory.
            self.refuse(
                "unsupported_build_directory",
                f"module {module} builds in {answer!r}: part of it could not be decoded "
                "from the build's log (U+FFFD stands in for it), so it does not name the "
                "directory Gradle meant",
                "Run Gradle with an encoding this process reads (UTF-8), or install the APK "
                "yourself with `adb install`.",
                searched=searched,
            )
        try:
            root = project_dir.resolve()
            printed = Path(os.path.normpath(root / answer))
            build_dir = (root / answer).resolve()
        except (OSError, ValueError, RuntimeError) as error:
            self.refuse(
                "unsupported_build_directory",
                f"module {module} builds in {answer!r}, which cannot be followed ({error})",
                "Install the APK yourself with `adb install`.",
                searched=searched,
            )
        if not build_dir.is_relative_to(root):
            self.refuse(
                "unsupported_build_directory",
                f"module {module} builds outside the project, in {build_dir}",
                "An APK is only read from a build directory under the selected --project "
                "root; install this one yourself with `adb install`.",
                searched=[*searched, str(build_dir)],
            )
        # Gradle prints the directory as configured and AGP writes its pointer's
        # path from that spelling, so one a link leads on from is not read at all.
        if build_dir != printed:
            self.refuse(
                "unsupported_build_directory",
                f"module {module} builds in {printed}, and a link leads on from there to "
                f"{build_dir}. AGP's pointer is written for the first and can name "
                "another file when read from the second",
                "Build in a directory no link is on the way to, or install the APK "
                "yourself with `adb install`.",
                searched=[*searched, str(build_dir)],
            )
        # And as spelled, as written: `missing/../build` folds to a build
        # directory the file system does not reach by that spelling, and a
        # `Path` drops `/.`. `os.path` answers False where `Path` would raise
        # (a name too long, a directory this user cannot search).
        spelling = os.path.join(root, answer)  # noqa: PTH118 -- a Path drops `/.`
        folded = os.path.isdir(build_dir)  # noqa: PTH112 -- False where is_dir raises
        reached = os.path.isdir(spelling)  # noqa: PTH112 -- a Path drops `/.`
        if folded and not reached:
            self.refuse(
                "unsupported_build_directory",
                f"module {module} builds in {answer!r}, which folds to {build_dir} but "
                "cannot be opened as spelled: a name before a `..` in it is not a "
                "directory, or the path is too long to open",
                "Install the APK yourself with `adb install`.",
                searched=[*searched, str(build_dir)],
            )
        # A build directory whose name holds a line break prints as the answer
        # and more: lines under it, blank ones among them (the log is read
        # with universal newlines, so a carriage return breaks a line too).
        # So does the answer with what a build-finished listener printed when
        # the question's task ran last (recorded:
        # assemble_debug_located_build_finished). The rest of such a name is
        # beside the answer's last name, in the directory the answer is
        # spelled in -- which is the build directory's own parent only for an
        # answer spelled as it folds (``build/`` and LF LF ``more`` prints as
        # ``build/``, a blank line and ``more``), and is inside the project
        # only for a build directory below the project's own. Gradle prints
        # the directory as it resolved it, folded.
        if spelling != str(printed):
            why = (
                f"the answer is not spelled as it folds ({printed}), so the rest of such a "
                f"name could be in a directory other than {printed.parent}"
            )
        elif build_dir == root:
            why = "the answer is the project's own directory, and what is beside it is not read"
        elif under and not reached:
            why = f"no directory is at {spelling!r}"
        else:
            why = None
        if why is not None:
            shown = f"{under[:_UNDER_SHOWN]!r}" + (
                f" and {len(under) - _UNDER_SHOWN} more" if len(under) > _UNDER_SHOWN else ""
            )
            printed_under = f" with {shown} under it" if under else ""
            self.refuse(
                "unknown_build_directory",
                f"the log answers `{_ANSWER}{answer}`{printed_under}; a build directory whose "
                "name holds a line feed prints as its first line and more, and a listener that "
                f"printed when the build finished puts its lines under the answer. {why}, so "
                "the log does not say which Gradle meant",
                "Read the log for what printed under the answer, or install the APK "
                "yourself with `adb install`.",
                searched=[*searched, spelling],
            )
        # That directory -- the verified one's parent: inside the project, no
        # link on the way -- is listed once, and a name there with a line break
        # in it refuses the answer. No name is compared: the file system may
        # have matched the printed spelling in another case or normalization.
        parent = build_dir.parent
        try:
            entries = os.listdir(parent)  # noqa: PTH208 -- the names as they are
        except (FileNotFoundError, NotADirectoryError):
            entries = []
        except OSError as error:
            self.refuse(
                "unknown_build_directory",
                f"module {module} builds in {build_dir}, and the directory that holds it "
                f"cannot be listed ({error}), so a name there that continues it past a line "
                "feed cannot be ruled out",
                "Install the APK yourself with `adb install`.",
                searched=[*searched, str(parent)],
            )
        broken = sorted(entry for entry in entries if "\n" in entry or "\r" in entry)
        if broken:
            more = f" (and {len(broken) - 1} more)" if len(broken) > 1 else ""
            self.refuse(
                "unknown_build_directory",
                f"{str(parent / broken[0])!r} is beside the build directory{more}: a build "
                "directory whose name holds a line feed or carriage return prints as its "
                "first line and more, so the log does not say which Gradle meant",
                "Read the log for what printed under the answer, or install the APK "
                "yourself with `adb install`.",
                searched=[*searched, str(parent)],
            )
        return build_dir

    def _listing(self, pointer: Path, searched: list[str]) -> str:
        """The path a pointer holds, as written: relative to the pointer's directory."""
        try:
            lines = pointer.read_text(encoding="utf-8").split("\n")
        except (OSError, ValueError) as error:
            lines = [f"unreadable: {error}"]
        # Two lines, each ended by a line feed (ListingFileRedirect.writeRedirect
        # in AGP's sources prints both with println; read_text hands a carriage
        # return and line feed over as a line feed). AGP reads the file back as
        # Java properties, which is the path as written unless it starts with a
        # blank or holds a backslash; AGP writes neither, and neither is read.
        path = lines[1].removeprefix(POINTER_KEY) if len(lines) > 1 else ""
        if (
            len(lines) != 3
            or lines[0] != POINTER_HEADER
            or not lines[1].startswith(POINTER_KEY)
            or not path
            or path[0].isspace()
            or "\\" in path
            or lines[2] != ""
        ):
            self.refuse(
                "unsupported_metadata",
                f"{pointer} is not the two lines AGP was recorded writing "
                f"(`{POINTER_HEADER}`, then `{POINTER_KEY}<path>`): {lines!r}",
                "Rerun the build with --clean; with another AGP, install the APK yourself "
                "with `adb install`.",
                searched=searched,
            )
        return path

    def _inside(self, path: Path, build_dir: Path, what: str, searched: list[str]) -> Path:
        """``path`` with its ``..`` folded, refused unless following it leads there too.

        And unless that is inside ``build_dir``. Folding ``..`` first and
        following links first then name one file, whichever a reader does. A
        link whose effect cancels out (``alias/../``) passes: it changes
        nothing that is read.
        """
        remedy = (
            "An APK is only taken from the build directory of the module that packaged "
            "it. If the project moves its APKs elsewhere (AGP's "
            "android.injected.apk.location does), install the APK yourself with "
            "`adb install`."
        )
        try:
            plain = Path(os.path.normpath(path))
            resolved = path.resolve()
        except (OSError, ValueError, RuntimeError) as error:
            # A NUL in a name, a link that leads back to itself.
            self.refuse(
                "path_outside_build_directory",
                f"{what} cannot be followed ({error}), so it is not known to be inside "
                f"the module's build directory {build_dir}: {str(path)!r}",
                remedy,
                searched=searched,
            )
        if not resolved.is_relative_to(build_dir):
            self.refuse(
                "path_outside_build_directory",
                f"{what} is outside the module's build directory {build_dir}: {resolved}",
                remedy,
                searched=[*searched, str(resolved)],
            )
        # Inside with its links followed, and the same path with none followed:
        # so the folded path is inside too, and is the file that is read.
        if resolved != plain:
            self.refuse(
                "unsupported_build_directory",
                f"a link is on the way to {what}: {plain} leads to {resolved}. Below a "
                "build directory a path is read only where following its links changes "
                "nothing",
                "Rerun the build with --clean; if the link is the project's own, install "
                "the APK yourself with `adb install`.",
                searched=[*searched, str(resolved)],
            )
        return plain

    def _opens_as_spelled(
        self, base: Path, spelled: str, reason: str, named: str, searched: list[str]
    ) -> None:
        """Refuse a file reached by folding a path that its own spelling does not reach.

        ``a/../x`` folds to ``x`` whatever ``a`` is; the file system goes into
        ``a`` first, and a file or a missing ``a`` stops it there. A trailing
        ``/`` or ``/.`` after a file's name stops it too. Asked through
        ``os.path`` on the text as written, since a ``Path`` drops a trailing
        ``/`` and ``/.``, and once the folded path is known to be a file, so
        what it refuses is the spelling (derived in review; not seen from AGP).
        """
        spelling = os.path.join(base, spelled)  # noqa: PTH118 -- a Path drops a trailing / and /.
        if not os.path.isfile(spelling):  # noqa: PTH113 -- so does Path.is_file
            self.refuse(
                reason,
                f"{named}, which folds to a file but cannot be opened as spelled: a name "
                "before a `..` in it is not a directory, a `/` follows the file's name, or "
                "the path is too long to open",
                "Rerun the build with --clean.",
                searched=searched,
            )

    def _is_file(self, path: Path, reason: str, searched: list[str]) -> bool:
        """Whether ``path`` is a file; one that cannot be examined is refused, not raised."""
        try:
            return path.is_file()
        except (OSError, ValueError) as error:
            self.refuse(
                reason,
                f"{path} cannot be examined ({error})",
                "Check that this user can read the build's output, then rerun the build.",
                searched=searched,
            )

    def _read(self, metadata: Path, searched: list[str]) -> dict:
        """The metadata file as a JSON object in the recorded format version."""

        def unsupported(problem: str) -> NoReturn:
            self.refuse(
                "unsupported_metadata",
                f"{metadata} {problem}",
                f"Only AGP's {METADATA_NAME} format version {METADATA_VERSION} for an "
                f"{ARTIFACT_TYPE} is read, as recorded with AGP 8.13.2; rerun the build with "
                "--clean if the file is damaged.",
                searched=searched,
            )

        try:
            document = json.loads(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as error:
            unsupported(f"could not be read as JSON ({error})")
        if not isinstance(document, dict):
            unsupported("is not a JSON object")
        version = document.get("version")
        if type(version) is not int or version != METADATA_VERSION:
            unsupported(
                f"has format version {version!r}; only version {METADATA_VERSION} is recorded"
            )
        artifact = document.get("artifactType")
        if not isinstance(artifact, dict) or artifact.get("type") != ARTIFACT_TYPE:
            unsupported(
                f"describes an artifactType of {artifact!r}, not one of type {ARTIFACT_TYPE}"
            )
        if not isinstance(document.get("variantName"), str):
            unsupported("has no variantName")
        application_id = document.get("applicationId")
        if not isinstance(application_id, str) or not _APPLICATION_ID.fullmatch(application_id):
            unsupported(f"has an applicationId that is not a package name: {application_id!r}")
        elements = document.get("elements")
        if not isinstance(elements, list) or not elements:
            unsupported(f"has no elements to name an APK: {elements!r}")
        for element in elements:
            if not isinstance(element, dict) or not isinstance(element.get("type"), str):
                unsupported(f"has an element of elements with no type: {element!r}")
            output_file = element.get("outputFile")
            if not isinstance(output_file, str) or not output_file:
                unsupported(f"has an element with no outputFile: {element!r}")
            filters = element.get("filters")
            well_formed = isinstance(filters, list) and all(
                isinstance(item, dict)
                and isinstance(item.get("filterType"), str)
                and isinstance(item.get("value"), str)
                for item in filters
            )
            if not well_formed:
                unsupported(f"has an element whose filters are not a list of filters: {element!r}")
        return document

    def _element(self, document: dict, metadata: Path, task: TaskLine, searched: list[str]) -> dict:
        """The one ``SINGLE`` element of this build's variant, or a refusal."""
        named = document["variantName"]
        if f"package{_capitalized(named)}" != task.name:
            self.refuse(
                "unverified_provenance",
                f"{metadata} describes variant {named!r}, which is not the variant of the "
                f"{task.path} this build completed",
                "Rerun the build with --clean: the pointer leads to another variant's output.",
                searched=searched,
            )
        elements = document["elements"]
        described = [
            f"{element['outputFile']} ({', '.join([element['type'], *_filters(element)])})"
            for element in elements
        ]
        if len(elements) > 1:
            self.refuse(
                "several_candidates",
                f"variant {named} has {len(elements)} APKs and none is chosen among them: "
                f"{'; '.join(described)}",
                "Build a variant with one APK (without splits), or install the one for "
                "your device yourself with `adb install`.",
                searched=searched,
                candidates=[
                    {
                        "outputFile": element["outputFile"],
                        "type": element["type"],
                        "filters": _filters(element),
                    }
                    for element in elements
                ],
            )
        (element,) = elements
        if element["type"] != SINGLE or element["filters"]:
            self.refuse(
                "unsupported_metadata",
                f"{metadata} names one APK that is not a {SINGLE} element with no filters: "
                f"{described[0]}",
                f"Only a variant whose one APK is of type {SINGLE}, for every device, is "
                "resolved, as recorded; install this one yourself with `adb install` if it "
                "suits your device.",
                searched=searched,
            )
        return element
