"""Three shapes that were fixed in one file and left alive in another.

The dominant defect class in this repo is no longer "a wrong line". It is a
*shape*: a correct fix applied at the site somebody happened to be reading,
while every other site keeping the same shape stays wrong. The 2026-09-02
review counted eleven instances of it. Three are pinned here, each as an AST
invariant that enumerates every site rather than checking the one that was
noticed:

**Quoting (C3 / X2) -- green since Inc 1.** ``adb shell a b c`` joins its
arguments into one string and the *device's* ``sh -c`` re-parses the result --
``common/device_utils.py`` says so at :84-91, right above
``quote_for_device_shell``. Five files interpolated a package name, a URL, a
locale or a permission into a device-shell argv without it, so ``--open-url
'https://x/?a=1&b=2'`` opened ``?a=1`` and backgrounded ``am start``. All
nineteen sites are wrapped; the invariant no longer carries an xfail, and it is
enumerated from both sides -- see ``KNOWN_UNQUOTED`` (now empty) and
``KNOWN_QUOTED``.

**Emulator console (L7) -- green since v0.7.0.** ``common/emu_console.run_emu``
exists because the console answers ``KO`` at exit status 0, frames its replies
with ``OK``, and is absent on a physical device. Five scripts used to spell
``adb emu`` themselves, each with its own partial handling of those three
facts. Every call now goes through ``run_emu``, and ``KNOWN_CONSOLE_CALLS``
enumerates the remaining sites exactly.

**Bounds grammar (C5 / C7) -- green since v0.7.0.** uiautomator writes
``bounds="[l,t][r,b]"`` and those numbers go negative for a partially
off-screen view. The repo used to parse that string with three different
regexes in three files; two of them rejected a negative coordinate and
substituted ``(0,0,0,0)``, which navigator then offered as a tappable
rectangle. There is one grammar now, in ``common/hierarchy.py``.

All three invariants are green, so none carries an ``xfail`` today. When one
goes red again the convention is ``xfail(strict=True)`` naming its finding: the
guard states the defect without blocking the PR, and the fix must delete the
marker. What is *not* xfail is the evidence that each guard works -- every one
has a self-test that injects a synthetic violation and a self-test that
enumerates the real sites as an exact multiset of file, function, kind and what
was found there. A guard nobody has seen fail is a guard nobody has seen.

An emptied enumeration needs one more thing, because "no site reports a
violation" is also what a detector that has gone blind produces, and what
deleting the calls produces. So the fixed shape is enumerated *positively* as
well: the quoting scan reports the wrapped arguments on request, and
``KNOWN_QUOTED`` pins them. Removing one wrapper moves a site from one list to
the other and fails both.

Two failure modes of a guard like this are specifically defended against, both
found by review rather than by imagination:

* **Evasion by renaming.** Keying on the terminal spelling of a call means
  ``from common.adb_exec import run_adb as adb`` walks straight past. Import
  aliases are resolved per module, and a *census* test asserts the guards still
  see roughly as many device-shell and console calls as exist today -- so a
  refactor that empties the result set fails instead of reporting "all clear".
* **Evasion by counting.** Comparing sets keyed on file and function lets a
  second finding inside an already-listed function disappear silently. The
  enumerations are multisets, matched one-for-one.
* **False alarms from unrelated edits.** Line numbers are reported and never
  matched. A PR merging ahead of this one moved a console call fifteen lines
  and turned the enumeration red in CI while it was green on the branch --
  which says nothing about the code and trains people to loosen the guard.

**These guards parse; they do not grep.** That rule is written down because the
repo has been bitten by its opposite five times: a substring guard flags the
docstring that explains it, so the repair for the failure is to delete the
honest sentence. This module reads Python's own AST, and the one place a string
literal is examined at all -- the bounds grammar -- skips docstrings explicitly.
Every paragraph above may safely name ``adb emu``, ``quote_for_device_shell``
and ``[l,t][r,b]``.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from typing import NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "android-emulator-skill" / "skills" / "android-emulator-skill" / "scripts"


class Site(NamedTuple):
    """One place a shape occurs, as the guard found it.

    ``line`` is reported, never matched. It moved out of the identity after a
    PR that merged ahead of this one shifted ``emulator_shutdown``'s console
    call by fifteen lines: the guard reported the same call at a new line and
    the enumeration called it both missing and untriaged, which is a false
    alarm about the *test*, not a finding about the code. Line numbers are for
    the human reading the failure.
    """

    file: str
    function: str
    line: int
    kind: str
    detail: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.file, self.function, self.kind, self.detail)

    def __str__(self) -> str:
        suffix = f" {self.detail}" if self.detail else ""
        return f"{self.file}:{self.line} ({self.function}) [{self.kind}]{suffix}"


class Expectation(NamedTuple):
    """One site the guard is known to report, with no line number in it.

    Same four fields as :attr:`Site.key`. The line each one sits at today is
    kept as a trailing comment in the lists below -- useful when reading, and
    unable to break a build when an unrelated edit moves it.
    """

    file: str
    function: str
    kind: str
    detail: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.file, self.function, self.kind, self.detail)

    def __str__(self) -> str:
        suffix = f" {self.detail}" if self.detail else ""
        return f"{self.file} ({self.function}) [{self.kind}]{suffix}"


def _script_files() -> list[Path]:
    return sorted(SCRIPTS.rglob("*.py"))


def _relative(path: Path) -> str:
    return path.relative_to(SCRIPTS).as_posix()


def _called_name(node: ast.Call) -> str | None:
    """``foo(...)`` and ``x.foo(...)`` both answer ``foo``.

    Used for *method* dispatch (``self._demo_broadcast(...)``), where the
    spelling really is the identity. Module-level functions that build an adb
    argv are resolved through the import table instead -- see
    :func:`_sink_lookup`.
    """
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return getattr(node.func, "id", None)


def _functions_by_node(tree: ast.AST) -> dict[int, str]:
    """Map every node to the innermost function enclosing it.

    ``ast.walk`` reaches a function before any function nested in it, so the
    nested one, written later, is the one kept.
    """
    enclosing: dict[int, str] = {}
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(func):
                enclosing[id(node)] = func.name
    return enclosing


def _docstring_ids(tree: ast.AST) -> set[int]:
    """Ids of the string constants that are docstrings.

    Needed only by the bounds guard, which is the one guard that looks at
    string *contents*. Skipping them is what stops this file's own explanation
    of the bounds grammar from being reported as a violation of it.
    """
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            ids.add(id(body[0].value))
    return ids


# ---------------------------------------------------------------------------
# Which calls build an adb argv, whatever the local code calls them
# ---------------------------------------------------------------------------

# The functions that build an `adb <operation> ...` argv. All three take
# (operation, serial, *args), so the device-side argv starts at index 2.
SINK_FUNCTIONS = frozenset({"run_adb", "build_adb_command", "build_command"})

# The modules those live in, by tail name, so `from common import adb_exec`,
# `from .adb_exec import run_adb` and `import common.adb_exec as ax` all resolve.
SINK_MODULES = frozenset({"adb_exec", "device_utils"})


class SinkLookup(NamedTuple):
    """How one module spells the argv builders it imported."""

    direct: dict[str, str]  # local name -> canonical function
    modules: dict[str, str]  # local module alias -> module tail name

    def canonical(self, node: ast.Call) -> str | None:
        """The argv builder this call reaches, or None."""
        func = node.func
        if isinstance(func, ast.Name):
            return self.direct.get(func.id)
        if isinstance(func, ast.Attribute) and func.attr in SINK_FUNCTIONS:
            base = func.value
            if isinstance(base, ast.Name) and base.id in self.modules:
                return func.attr
            # An attribute spelled like a sink but reached through something
            # this module did not import -- kept rather than dropped, because
            # a missed site is a defect and a spurious one is a review comment.
            return func.attr
        return None


def _sink_lookup(tree: ast.Module) -> SinkLookup:
    """Resolve import aliases so a rename cannot walk past the guards.

    ``from common.adb_exec import run_adb as adb`` was confirmed by review to
    make the earlier version of this file report nothing at all. Four spellings
    are in use across the skill today -- a relative ``from .adb_exec import
    run_adb``, an absolute ``from common.adb_exec import ...``, a module import
    ``from common import adb_exec`` used as ``adb_exec.run_adb(...)``, and
    ``from common.device_utils import build_adb_command`` -- and all four, plus
    any ``as`` alias of them, resolve here.
    """
    direct: dict[str, str] = {}
    modules: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            tail = (node.module or "").rsplit(".", 1)[-1]
            for alias in node.names:
                if alias.name in SINK_FUNCTIONS and tail in SINK_MODULES:
                    direct[alias.asname or alias.name] = alias.name
                if alias.name in SINK_MODULES:
                    modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                tail = alias.name.rsplit(".", 1)[-1]
                if tail in SINK_MODULES:
                    modules[alias.asname or tail] = tail

    # A module that *defines* a sink calls it by bare name (adb_exec's own
    # build_command), with no import to resolve.
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in SINK_FUNCTIONS:
            direct.setdefault(node.name, node.name)

    return SinkLookup(direct=direct, modules=modules)


def _sink_calls(tree: ast.Module, operation: str) -> list[ast.Call]:
    """Every call building ``adb <operation> ...``, alias-resolved."""
    lookup = _sink_lookup(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if lookup.canonical(node) is None:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and first.value == operation:
            found.append(node)
    return found


def _census(operation: str) -> int:
    total = 0
    for path in _script_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        total += len(_sink_calls(tree, operation))
    return total


def _run_emu_names(tree: ast.Module) -> set[str]:
    """Every local spelling of ``run_emu`` in one module, ``as`` aliases included.

    Keying on the terminal name alone is the evasion the sink resolver was
    reviewed for: ``from common.emu_console import run_emu as console`` walks
    straight past a census that only looks for the word.
    """
    names = {"run_emu"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("emu_console"):
            for alias in node.names:
                if alias.name == "run_emu":
                    names.add(alias.asname or alias.name)
    return names


CONSOLE_CALL = "run-emu-call"


def run_emu_call_sites() -> list[Site]:
    """Every ``run_emu(...)`` call in the skill, alias-resolved.

    The positive counterpart to :func:`emu_console_bypasses`, and the reason it
    exists: after L7 the negative guard's answer is an empty list, and an empty
    list is also what a detector that has stopped working returns. This one
    names the sites that must be there.

    A count alone was not enough -- reviewed and rejected. A floor accepts
    sites vanishing silently, which is exactly the "a capability was migrated
    and then quietly dropped" case the enumeration style exists for. So this is
    compared as an exact multiset, like the bypass enumeration.

    The census is six sites, not the nine it was when this was written: R3
    collapsed four hand-rolled "which AVD is this serial?" resolvers into one
    ``identify_emulator``. KNOWN_CONSOLE_CALLS is the count that matters; a
    number in prose here goes stale silently, which this one did.
    """
    sites: list[Site] = []
    for path in _script_files():
        relative = _relative(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        local = _run_emu_names(tree)
        enclosing = _functions_by_node(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node) in local:
                sites.append(
                    Site(relative, enclosing.get(id(node), "<module>"), node.lineno, CONSOLE_CALL)
                )
    return sorted(sites, key=lambda site: (site.file, site.line))


# Every console call in the skill, by file and function. sms and snapshot were
# already correct before L7 and are the false-positive control: the fix must not
# look like the defect, and the sanctioned call must not go missing either.
#
# R3 removed four of these, and the removal is the point rather than a side
# effect. Each of the four asked the same question -- "which AVD is this
# serial?" -- with its own console call, its own timeout and its own idea of
# what a failure means:
#
#   emulator_boot.py       _get_avd_name_for_serial   caught AdbError    -> None
#   emulator_erase.py      is_avd_running             caught AdbCommandError/
#                                                     EmuConsoleError    -> False
#   emulator_selector.py   _avd_name_for_serial       caught EmuConsoleError only
#   emulator_shutdown.py   get_avd_name_for_serial    caught bare Exception -> None
#
# Four answers to one question, and every one of them collapsed "I could not
# ask" into "it is not that AVD" -- which authorised a wipe, a second instance
# of a live AVD, and a confident "nothing to shut down". They are now one
# `identify_emulator` whose failure is a value the caller has to look at.
KNOWN_CONSOLE_CALLS: tuple[Expectation, ...] = (
    Expectation("common/emu_console.py", "identify_emulator", CONSOLE_CALL),
    Expectation("common/emu_console.py", "console_available", CONSOLE_CALL),
    Expectation("emulator_shutdown.py", "shutdown", CONSOLE_CALL),
    Expectation("location.py", "_run_geo_fix", CONSOLE_CALL),
    Expectation("sms.py", "send", CONSOLE_CALL),
    Expectation("snapshot.py", "_console", CONSOLE_CALL),
)


# Measured today: 45 device-shell calls and 1 `adb emu` argv construction (in
# common/emu_console.py, the only file allowed one). That 45 is an observation,
# not a contract -- only the floors below are asserted, and the count moves
# whenever a call is added or removed. The shell floor sits well below it: the
# point is not to pin the number, it is that a refactor
# which renames the builder -- or an edit to this file that breaks resolution
# -- must not leave the guard reporting "all clear" over a corpus it can no
# longer see. The console side is pinned exactly instead, by
# KNOWN_CONSOLE_CALLS above.
SHELL_CALL_FLOOR = 40
EMU_CALL_FLOOR = 1


def test_the_guards_still_see_the_production_code():
    """Independent floor: a guard reading nothing passes every other test here.

    The enumeration tests below assert *which* sites are reported. They cannot
    tell "the defect was fixed" from "the detector went blind", because both
    look like an empty result. This can: it counts the calls the resolver
    finds, not the violations, so it stays meaningful after Inc 1 lands.
    """
    shell_calls = _census("shell")
    emu_calls = _census("emu")

    assert shell_calls >= SHELL_CALL_FLOOR, (
        f"the sink resolver finds only {shell_calls} `adb shell` argv "
        f"constructions across scripts/ (floor {SHELL_CALL_FLOOR}). Either the "
        f"skill was restructured, or _sink_lookup stopped resolving how it "
        f"imports run_adb / build_adb_command -- in which case the quoting "
        f"guard is now vacuous."
    )
    assert emu_calls >= EMU_CALL_FLOOR, (
        f"the sink resolver finds only {emu_calls} `adb emu` argv constructions "
        f"across scripts/ (floor {EMU_CALL_FLOOR}); the console guard cannot "
        f"see the code it is guarding. One is expected and required -- the call "
        f"inside common/emu_console.py that every other caller now goes "
        f"through. Zero means the resolver stopped resolving."
    )


def test_every_console_call_site_is_where_it_should_be():
    """The positive enumeration: the six `run_emu` calls, by file and function.

    An empty bypass list means "nobody speaks the console protocol by hand". It
    does NOT mean the console is still being spoken to -- deleting all six
    calls would satisfy it perfectly. This is the half that notices, and it is
    an exact multiset rather than a floor, because any floor set below the
    count accepts sites disappearing without a word.
    """
    _assert_enumeration(KNOWN_CONSOLE_CALLS, run_emu_call_sites(), "KNOWN_CONSOLE_CALLS")


def test_the_console_call_enumeration_resolves_an_alias():
    """The blind spot this enumeration could have: ``import run_emu as X``.

    Asserted on a synthetic module rather than on production code, so it keeps
    testing the resolver after the production spelling changes.
    """
    aliased = ast.parse(
        "from common.emu_console import run_emu as console\n"
        "def kill(serial):\n"
        "    return console('kill', serial=serial)\n"
    )
    assert _run_emu_names(aliased) == {"run_emu", "console"}
    calls = [
        node
        for node in ast.walk(aliased)
        if isinstance(node, ast.Call) and _called_name(node) in _run_emu_names(aliased)
    ]
    assert len(calls) == 1


def test_every_file_that_imports_run_emu_appears_in_the_enumeration():
    """Cross-check: importing the console entry point and calling nothing.

    A site can leave KNOWN_CONSOLE_CALLS two ways: deleted from the code, or
    spelled so the scan stops seeing it. The enumeration catches the first.
    This catches the second -- a file that imports run_emu and contributes no
    enumerated call is either dead code or evading the resolver.
    """
    importers = {
        _relative(path)
        for path in _script_files()
        if any(
            isinstance(node, ast.ImportFrom)
            and (node.module or "").endswith("emu_console")
            and any(alias.name == "run_emu" for alias in node.names)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }

    enumerated = {item.file for item in KNOWN_CONSOLE_CALLS}
    assert importers <= enumerated, (
        f"{sorted(importers - enumerated)} import run_emu but contribute no "
        f"enumerated call site; either the call was removed and the import left "
        f"behind, or the scan cannot see how it is spelled"
    )


# ---------------------------------------------------------------------------
# Enumeration: an exact multiset, not a set of keys
# ---------------------------------------------------------------------------


def _reconcile(
    expected: tuple[Expectation, ...], actual: list[Site]
) -> tuple[list[Expectation], list[Site]]:
    """Compare the two as multisets of (file, function, kind, detail).

    Counting, not set membership. A *set* comparison keyed on file and function
    -- what this file did before review -- accepts the removal of a second
    finding inside an already-listed function: delete the bounds regex in
    ``screen_mapper._bounds`` and the function finding in the same place still
    satisfies both entries. Here the count for
    ``(screen_mapper.py, _bounds, regex, unsigned)`` drops from one to zero and
    the entry is reported missing, whatever line anything sits at.

    Duplicates are the reason this counts rather than sets: two of the quoting
    sites are the same interpolation in the same function
    (``app_state_capture._get_app_info`` reads ``self.package`` twice), and
    losing one of them must be visible.
    """
    wanted = Counter(item.key for item in expected)

    # Expected more copies of a key than the guard found: report the shortfall,
    # one entry per missing copy.
    deficit = Counter(wanted)
    deficit.subtract(site.key for site in actual)
    missing: list[Expectation] = []
    for item in expected:
        if deficit[item.key] > 0:
            missing.append(item)
            deficit[item.key] -= 1

    # Found more copies of a key than expected: the first N are the matched
    # ones, anything after that is untriaged.
    seen: Counter[tuple[str, str, str, str]] = Counter()
    unexpected: list[Site] = []
    for site in actual:
        seen[site.key] += 1
        if seen[site.key] > wanted[site.key]:
            unexpected.append(site)

    return missing, unexpected


def _assert_enumeration(
    expected: tuple[Expectation, ...], actual: list[Site], listname: str
) -> None:
    missing, unexpected = _reconcile(expected, actual)
    assert not missing, (
        f"the guard no longer reports {[str(item) for item in missing]}.\n"
        f"Everything it did report, with the line it is on now: "
        f"{[str(site) for site in actual]}.\n"
        f"If the fix landed, delete those entries from {listname} and the xfail "
        f"marker in the same commit. If it did not, the detector stopped seeing them."
    )
    assert not unexpected, (
        f"the guard reports sites nobody has triaged: "
        f"{[str(site) for site in unexpected]}. Read each one, then add it to "
        f"{listname} or exempt it with a reason."
    )


# ===========================================================================
# (a) Quoting — C3 / X2
# ===========================================================================

QUOTER = "quote_for_device_shell"

UNQUOTED = "unquoted"

QUOTED = "quoted"

# Sites where a non-literal reaches the device shell unquoted and that is not a
# defect, keyed by file::function so a moved line does not silently re-open one.
# Every entry names the reason the value cannot carry a shell metacharacter.
# The fixture policy's standing rule applies: this is debt-with-a-reason, not permission.
QUOTING_EXEMPT: dict[str, str] = {
    "gesture.py::swipe_path": "str() of coordinates argparse already parsed as int",
    "gesture.py::long_press": "str() of coordinates argparse already parsed as int",
    "navigator.py::tap_at": "str() of coordinates argparse already parsed as int",
    "status_bar.py::set_battery": "str() of a battery level range-checked to 0-100",
    "status_bar.py::set_wifi": "str() of a signal level argparse parsed as int",
    "appearance.py::build_font_scale_command": "str() of a float argparse parsed",
    "keyboard.py::press_key": "keycode read out of the KEY_CODES table after a membership test",
    "common/screenshot_utils.py::capture_screenshot": (
        "device path is an f-string of uuid4().hex under /sdcard; no caller value reaches it"
    ),
    "sms.py::list_inbox": "URI and projection are module-level string constants",
    "appearance.py::_run_built": (
        "forwards the argv tail built by the build_*_command helpers, which are "
        "themselves checked above; quoting belongs there, not here"
    ),
}

# What the guard reports today. Empty since Inc 1 wrapped all nineteen sites
# C3 and X2 named; a site appearing here again is reported as untriaged rather
# than silently accepted. Codex's evidence for the finding cited, per file:
#   C3  app_launcher.py:103,147,251 · app_state_capture.py:231-260,351
#   X2  privacy_manager.py:123,159,199,268 · status_bar.py:284,341,395
#       · appearance.py:128-162
# Two of those citations name the line of the *argument* rather than of the
# call that carries it (status_bar :395 was `mobile_type` inside the call
# opened at :384; app_launcher :103 was the extras list built for the call at
# :108). The nineteen are now enumerated positively in KNOWN_QUOTED below --
# an empty negative list on its own would be satisfied by a detector that had
# gone blind, and by a fix that deleted the calls instead of quoting them.
KNOWN_UNQUOTED: tuple[Expectation, ...] = ()

# The five files C3/X2 named, enumerated the other way round: every argument
# that now *is* wrapped, as an exact multiset. Scoped to those five so a
# concurrent change to navigator or container -- other people's files, other
# findings -- cannot fail this test; the whole corpus is still covered by
# KNOWN_UNQUOTED and by the call-count floor above.
QUOTED_ENUMERATION_FILES = frozenset(
    {
        # app_launcher's launch and launcher lookup moved here in v0.11.0, with
        # the three device operations `build_and_test --run` stands on.
        "common/app_ops.py",
        "app_launcher.py",
        "app_state_capture.py",
        "appearance.py",
        "privacy_manager.py",
        "status_bar.py",
    }
)

# Read off the fixed tree, one entry per call. `str(level)` and friends are
# wrapped alongside the free-text argument they travel with: the exemption
# mechanism is per file::function, so exempting the number would have exempted
# `datatype` and `mobile_type` in the same call -- which is the user-supplied
# text this finding is about. status_bar's set_battery / set_wifi keep their
# numeric exemptions; nothing about them changed.
KNOWN_QUOTED: tuple[Expectation, ...] = (
    # launch_command builds the argv once, both to send and for lifecycle to
    # record what it sends; launch_activity sends it.
    Expectation(
        "common/app_ops.py",
        "launch_command",
        QUOTED,
        "*stopping, *pinned, quote_for_device_shell(component), *categorized, *extra_args",
    ),
    Expectation(
        "common/app_ops.py",
        "launch_activity",
        QUOTED,
        "*launch_command(component, user=user, stop=stop, categories=categories, extras=extras)",
    ),
    Expectation("common/app_ops.py", "resolve_launcher", QUOTED, "quote_for_device_shell(package)"),
    Expectation(
        "common/app_ops.py",
        "package_uid_for_user",
        QUOTED,
        "quote_for_device_shell(str(user)), quote_for_device_shell(package)",
    ),
    Expectation("app_launcher.py", "terminate", QUOTED, "quote_for_device_shell(package_name)"),
    Expectation("app_launcher.py", "open_url", QUOTED, "quote_for_device_shell(url)"),
    Expectation("app_launcher.py", "get_state", QUOTED, "quote_for_device_shell(package_name)"),
    # Twice in one function -- `dumpsys package <pkg>` and `pidof <pkg>`. The
    # comparison counts, so losing one of the pair is still reported.
    Expectation(
        "app_state_capture.py", "_get_app_info", QUOTED, "quote_for_device_shell(self.package)"
    ),
    Expectation(
        "app_state_capture.py", "_get_app_info", QUOTED, "quote_for_device_shell(self.package)"
    ),
    Expectation(
        "app_state_capture.py", "_capture_logs", QUOTED, "quote_for_device_shell(self.package)"
    ),
    Expectation("appearance.py", "build_locale_command", QUOTED, "quote_for_device_shell(locale)"),
    Expectation(
        "privacy_manager.py",
        "grant_permission",
        QUOTED,
        "quote_for_device_shell(str(self.user)), quote_for_device_shell(package), "
        "quote_for_device_shell(full_permission)",
    ),
    Expectation(
        "privacy_manager.py",
        "revoke_permission",
        QUOTED,
        "quote_for_device_shell(str(self.user)), quote_for_device_shell(package), "
        "quote_for_device_shell(full_permission)",
    ),
    Expectation(
        "privacy_manager.py", "confirm_permission", QUOTED, "quote_for_device_shell(package)"
    ),
    Expectation(
        "privacy_manager.py", "list_app_permissions", QUOTED, "quote_for_device_shell(package)"
    ),
    Expectation(
        "status_bar.py",
        "set_mobile_data",
        QUOTED,
        "quote_for_device_shell(str(level)), quote_for_device_shell(datatype)",
    ),
    # L2: the time travels as the padded hhmm demo_clock_hhmm returns, not as
    # the input with its colon stripped ("9:41" -> "941", which SystemUI drops).
    Expectation("status_bar.py", "set_time", QUOTED, "quote_for_device_shell(hhmm)"),
    Expectation("status_bar.py", "override", QUOTED, "quote_for_device_shell(hhmm)"),
    Expectation("status_bar.py", "override", QUOTED, "quote_for_device_shell(str(battery))"),
    Expectation("status_bar.py", "override", QUOTED, "quote_for_device_shell(str(wifi_level))"),
    Expectation(
        "status_bar.py",
        "override",
        QUOTED,
        "quote_for_device_shell(str(mobile_level)), quote_for_device_shell(mobile_type)",
    ),
)


# A function, lambda or class opens a scope of its own.
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own_nodes(func: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``func``'s own scope: none inside a function, lambda or class nested in it.

    A nested helper's returns and assignments are its own. Read as its
    enclosing function's, an unrelated helper unmade a builder, and a quoted
    one listed a part that was never sent.
    """
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _binding_counts(root: ast.AST) -> dict[str, int]:
    """How many times each name is bound anywhere under ``root``, in any form.

    An assignment of any kind (``=``, ``+=``, a loop or ``with`` target, ``:=``),
    a parameter, a ``def``, a class, an import, an ``except`` name, a ``match``
    capture, or a ``global``/``nonlocal`` declaration. Counted across nested scopes on
    purpose: a name bound twice anywhere is resolved as neither binding.
    """
    counts: Counter[str] = Counter()
    for node in ast.walk(root):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            counts[node.id] += 1
        elif isinstance(node, ast.arg):
            counts[node.arg] += 1
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            counts[node.name] += 1
        elif isinstance(node, ast.alias):
            counts[(node.asname or node.name).split(".")[0]] += 1
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            counts[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            counts[node.rest] += 1
        elif isinstance(node, ast.Global | ast.Nonlocal):
            counts.update(node.names)
    return dict(counts)


def _only_splatted(func: ast.AST, name: str) -> bool:
    """Whether every read of ``name`` anywhere in ``func`` is a splat (``*name``).

    A list can be changed after it is bound (``parts.append(raw)``,
    ``parts[0] = raw``, or handed to a function that does); a splat only reads it.
    """
    splats = {id(node.value) for node in ast.walk(func) if isinstance(node, ast.Starred)}
    return all(
        id(node) in splats
        for node in ast.walk(func)
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)
    )


class _QuotingScope:
    """What a name means inside one function of one module.

    Four resolutions, and each earns its place by removing a hand-written
    exemption that would otherwise have to be trusted:

    * a *literal* is a string constant, a conditional between two literals
      (``"grant" if granted else "revoke"``), a module-level constant, or a
      local assigned once from any of those;
    * a *quoter* is ``quote_for_device_shell`` or a same-module function whose
      every return is a call to it (``keyboard._escape_text``);
    * a value is *quoted* if it is a quoter call, or a local assigned once from
      one, or from a comprehension mapping one over a sequence
      (``[quote_for_device_shell(a) for a in argv]``) that is only ever splatted;
    * an *argv builder* (:func:`_builder_names`) is called inline and splatted,
      by its bare name: ``*launch_command(...)``. Its list is as safe as its
      parts. A name bound anywhere else in the module, a parameter of some
      function included, is no builder's.

    "Assigned once" counts every binding of the name anywhere in the function,
    nested scopes included, parameters too (:func:`_binding_counts`).
    """

    def __init__(
        self,
        module_literals: set[str],
        quoters: set[str],
        func: ast.AST | None,
        builders: dict[str, bool] | None = None,
    ) -> None:
        self._module_literals = module_literals
        self._quoters = quoters
        # Argv builders: name -> whether one of its parts is quoted, as against
        # all literal.
        self._builders = builders or {}
        self._local_literals: set[str] = set()
        self._local_quoted: set[str] = set()
        if func is None:
            return

        counts = _binding_counts(func)
        literals: set[str] = set()
        quoted: set[str] = set()
        for node in _own_nodes(func):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name) or counts.get(target.id) != 1:
                    continue
                if self._is_literal(node.value, locals_too=False):
                    literals.add(target.id)
                elif self._is_quoter_call(node.value):
                    if not isinstance(node.value, ast.Call) and not _only_splatted(func, target.id):
                        continue  # a list of quoted parts, changed or handed on after
                    quoted.add(target.id)
        self._local_literals = literals
        self._local_quoted = quoted

    def builder_of(self, node: ast.AST) -> str | None:
        """The argv builder this is an inline call to, by its bare name."""
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in self._builders:
                return name
        return None

    def _is_quoter_call(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Call):
            return _called_name(node) in self._quoters
        if isinstance(node, ast.ListComp | ast.GeneratorExp):
            return isinstance(node.elt, ast.Call) and _called_name(node.elt) in self._quoters
        return False

    def _is_literal(self, node: ast.AST, locals_too: bool = True) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.IfExp):
            return self._is_literal(node.body, locals_too) and self._is_literal(
                node.orelse, locals_too
            )
        if isinstance(node, ast.Name):
            if node.id in self._module_literals:
                return True
            return locals_too and node.id in self._local_literals
        return False

    def is_quoted(self, node: ast.AST) -> bool:
        """Whether this argument was *deliberately wrapped* for the device shell.

        Narrower than :meth:`is_safe` on purpose. A string literal is safe and
        is not quoted, and the difference is what lets the positive
        enumeration below say "this call still wraps its package name" rather
        than the far weaker "this call has nothing wrong with it".
        """
        if self._is_quoter_call(node):
            return True
        builder = self.builder_of(node)
        if builder is not None:
            return self._builders[builder]
        return isinstance(node, ast.Name) and node.id in self._local_quoted

    def is_safe(self, node: ast.AST) -> bool:
        """Whether this argument may cross the device shell as it stands."""
        return self._is_literal(node) or self.is_quoted(node) or self.builder_of(node) is not None


def _module_literal_names(tree: ast.Module) -> set[str]:
    """Module-level names assigned a constant, and bound nowhere else in the module."""
    counts = _binding_counts(tree)
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            names.update(
                t.id for t in node.targets if isinstance(t, ast.Name) and counts.get(t.id) == 1
            )
    return names


def _returns(func: ast.AST) -> list[ast.Return]:
    """``func``'s own returns, none of a function nested in it."""
    return [node for node in _own_nodes(func) if isinstance(node, ast.Return)]


def _quoter_names(tree: ast.AST) -> set[str]:
    """``quote_for_device_shell`` plus any local alias that only returns it."""
    names = {QUOTER}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == QUOTER:
                    names.add(alias.asname or alias.name)
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        returns = [node for node in _returns(func) if node.value is not None]
        if returns and all(
            isinstance(r.value, ast.Call) and _called_name(r.value) in names for r in returns
        ):
            names.add(func.name)
    return names


def _unstarred(node: ast.expr) -> ast.expr:
    return node.value if isinstance(node, ast.Starred) else node


def _builder_names(
    tree: ast.Module, module_literals: set[str], quoters: set[str]
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Module-level functions that only return a list whose every part may cross the device shell.

    A part is a literal, a quoter call, or a splat of a name the function bound
    once to one. ``app_ops.launch_command`` builds the argv once, both to send
    and for lifecycle to record what it sends. A builder is one ``def`` of a
    name bound nowhere else in the module, and its returns are its own
    (:func:`_returns`). A call that splats one inline is resolved as its list
    is (:meth:`_QuotingScope.builder_of`); a list bound to a name first is not,
    since it can be changed before it is sent. A builder that leaves one part
    unquoted is no builder, and the call that sends it is flagged. A method is
    never one: ``x.name(...)`` may be any function of that name.
    """
    counts = _binding_counts(tree)
    builders: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for func in tree.body:
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if counts.get(func.name) != 1:
            continue
        returns = _returns(func)
        if not returns or not all(isinstance(node.value, ast.List) for node in returns):
            continue
        scope = _QuotingScope(module_literals, quoters, func)
        parts = [_unstarred(part) for node in returns for part in node.value.elts]
        if all(scope.is_safe(part) for part in parts):
            builders[func.name] = func
    return builders


def scan_quoting(filename: str, source: str, *, report: str = UNQUOTED) -> list[Site]:
    """Device-shell arguments that are neither literal nor quoted.

    A ``*args`` splat is a forwarder, not an interpolation: the values came
    from the caller. So a function that splats its own ``*args`` straight into
    a sink (``status_bar._demo_broadcast``, ``push_notification._shell``) is
    resolved one level out and its *call sites* are checked instead. Without
    that, three quarters of the status-bar defect is invisible.

    With ``report=QUOTED`` the same walk reports the opposite population: the
    arguments that *are* wrapped. One traversal answers both questions, so the
    two enumerations below cannot drift into disagreeing about which calls
    reach the device shell at all -- and removing a wrapper moves a site from
    one list to the other, failing both.
    """
    tree = ast.parse(source, filename=filename)
    module_literals = _module_literal_names(tree)
    quoters = _quoter_names(tree)
    builders = _builder_names(tree, module_literals, quoters)
    quotes_a_part = {
        name: any(
            _QuotingScope(module_literals, quoters, func).is_quoted(_unstarred(part))
            for node in _returns(func)
            for part in node.value.elts
        )
        for name, func in builders.items()
    }
    sent_builders: set[str] = set()
    enclosing = _functions_by_node(tree)
    owner: dict[int, ast.AST] = {}
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(func):
                owner[id(node)] = func  # the innermost, as _functions_by_node

    forwarders: set[str] = set()
    sites: list[Site] = []

    def classify(args: list[ast.expr], func: ast.AST | None) -> list[str]:
        """The arguments of one call that fall into the population asked for."""
        scope = _QuotingScope(module_literals, quoters, func, quotes_a_part)
        found: list[str] = []
        for arg in args:
            value = arg.value if isinstance(arg, ast.Starred) else arg
            if isinstance(arg, ast.Starred):
                vararg = getattr(getattr(func, "args", None), "vararg", None)
                if isinstance(value, ast.Name) and vararg is not None and value.id == vararg.arg:
                    forwarders.add(func.name)
                    continue
            if not isinstance(arg, ast.Starred) and scope.builder_of(value) is not None:
                # A builder's list sent unsplatted is one argv element.
                if report != QUOTED:
                    found.append(ast.unparse(arg))
                continue
            if report == QUOTED:
                if scope.is_quoted(value):
                    found.append(ast.unparse(arg))
                    builder = scope.builder_of(value)
                    if builder is not None:
                        sent_builders.add(builder)
                continue
            if not scope.is_safe(value):
                found.append(ast.unparse(arg))
        return found

    def record(node: ast.Call, detail: list[str]) -> None:
        sites.append(
            Site(
                filename,
                enclosing.get(id(node), "<module>"),
                node.lineno,
                report,
                ", ".join(detail),
            )
        )

    # Direct sinks: run_adb("shell", serial, ...) and friends, under whatever
    # name this module imported them.
    for node in _sink_calls(tree, "shell"):
        detail = classify(node.args[2:], owner.get(id(node)))
        if detail:
            record(node, detail)

    # Call sites of the forwarders discovered above.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _called_name(node) not in forwarders:
            continue
        func = owner.get(id(node))
        if func is not None and func.name in forwarders:
            continue  # the definition forwarding to itself
        detail = classify(node.args, func)
        if detail:
            record(node, detail)

    # A builder whose list was sent: its own quoted parts, where it builds them.
    for name in sorted(sent_builders):
        func = builders[name]
        scope = _QuotingScope(module_literals, quoters, func)
        for node in _returns(func):
            detail = [
                ast.unparse(part) for part in node.value.elts if scope.is_quoted(_unstarred(part))
            ]
            if detail:
                sites.append(Site(filename, name, node.lineno, report, ", ".join(detail)))

    return sorted(sites, key=lambda site: site.line)


def unquoted_device_shell_arguments(*, apply_exemptions: bool = True) -> list[Site]:
    found: list[Site] = []
    for path in _script_files():
        for site in scan_quoting(_relative(path), path.read_text(encoding="utf-8")):
            if apply_exemptions and f"{site.file}::{site.function}" in QUOTING_EXEMPT:
                continue
            found.append(site)
    return found


def quoted_device_shell_arguments() -> list[Site]:
    """The wrapped arguments in the five files C3/X2 named."""
    found: list[Site] = []
    for path in _script_files():
        name = _relative(path)
        if name not in QUOTED_ENUMERATION_FILES:
            continue
        found.extend(scan_quoting(name, path.read_text(encoding="utf-8"), report=QUOTED))
    return found


def test_every_device_shell_argument_is_quoted():
    """A value crossing into ``sh -c`` on the device must be quoted for it.

    Not "must be safe" -- must be *quoted*. The judgement "this particular
    value cannot contain a semicolon" is the reasoning that produced the
    defect: ``--open-url`` was written by somebody who knew a URL is a URL, and
    a query string truncates the command at its first ``&``.
    """
    offenders = unquoted_device_shell_arguments()
    assert not offenders, (
        "these arguments reach the device shell without quote_for_device_shell:\n  "
        + "\n  ".join(str(site) for site in offenders)
        + "\ncommon/device_utils.py:84-91 explains why adb's separate host argv "
        "elements do not survive as separate device argv elements. Wrap each "
        "value, or -- if it provably cannot carry a metacharacter -- add the "
        "file::function to QUOTING_EXEMPT with the reason."
    )


_SYNTHETIC_UNQUOTED = """
from common.adb_exec import run_adb


def wipe(serial, package):
    return run_adb("shell", serial, "pm", "clear", package)
"""

_SYNTHETIC_QUOTED = """
from common.adb_exec import run_adb
from common.device_utils import quote_for_device_shell


def wipe(serial, package):
    return run_adb("shell", serial, "pm", "clear", quote_for_device_shell(package))
"""

_SYNTHETIC_FORWARDER = """
from common.adb_exec import run_adb


def _shell(self, *args):
    return run_adb("shell", self.serial, *args)


def clear(self, package):
    return self._shell("pm", "clear", package)
"""

# The evasion review found: an alias the earlier version of this guard could
# not follow, so it reported nothing at all for the whole module.
_SYNTHETIC_ALIASED = """
from common.adb_exec import run_adb as adb


def wipe(serial, package):
    return adb("shell", serial, "pm", "clear", package)
"""

_SYNTHETIC_MODULE_ALIASED = """
from common import adb_exec as ax


def wipe(serial, package):
    return ax.run_adb("shell", serial, "pm", "clear", package)
"""


# app_ops.launch_command's shape: the argv is built by one function and splatted,
# inline, where another sends it.
_SYNTHETIC_BUILT = """
from common.adb_exec import run_adb
from common.device_utils import quote_for_device_shell


def clear_command(package):
    return ["pm", "clear", quote_for_device_shell(package)]


def wipe(serial, package):
    return run_adb("shell", serial, *clear_command(package))
"""

_SENT_INLINE = '    return run_adb("shell", serial, *clear_command(package))\n'


def test_the_quoting_guard_resolves_an_argv_builder():
    """The call is quoted where it is sent, and the builder's parts where it builds them."""
    assert scan_quoting("synthetic.py", _SYNTHETIC_BUILT) == []
    found = scan_quoting("synthetic.py", _SYNTHETIC_BUILT, report=QUOTED)
    assert [(site.function, site.detail) for site in found] == [
        ("clear_command", "quote_for_device_shell(package)"),
        ("wipe", "*clear_command(package)"),
    ], found


def test_an_argv_builder_that_leaves_a_value_unquoted_is_flagged_where_it_is_sent():
    """The was-caught control: a builder that drops its quoting is no builder."""
    source = _SYNTHETIC_BUILT.replace("quote_for_device_shell(package)]", "package]")
    assert '"clear", package]' in source

    found = scan_quoting("synthetic.py", source)

    assert [(site.function, site.detail) for site in found] == [
        ("wipe", "*clear_command(package)")
    ], found


@pytest.mark.parametrize(
    ("old", "new", "flagged"),
    [
        (
            _SENT_INLINE,
            "    argv = clear_command(package)\n    argv.append(package)\n"
            '    return run_adb("shell", serial, *argv)\n',
            "*argv",
        ),
        (
            _SENT_INLINE,
            _SENT_INLINE.replace("*clear_command", "*other.clear_command"),
            "*other.clear_command(package)",
        ),
        (
            "def wipe(serial, package):\n",
            "def wipe(serial, package, clear_command=None):\n",
            "*clear_command(package)",
        ),
        (
            "\n\ndef wipe(",
            "\n\ndef clear_command(package):\n    return [package]\n\n\ndef wipe(",
            "*clear_command(package)",
        ),
    ],
    ids=["bound-then-changed", "another-module-s", "a-parameter-of-its-name", "defined-twice"],
)
def test_an_argv_builder_is_resolved_only_where_it_is_the_one_sent(old, new, flagged):
    """Each is a call whose list may not be the builder's as it built it."""
    assert _SYNTHETIC_BUILT.count(old) == 1
    source = _SYNTHETIC_BUILT.replace(old, new)

    found = scan_quoting("synthetic.py", source)

    assert [(site.function, site.detail) for site in found] == [("wipe", flagged)], found


def test_an_argv_builder_s_list_sent_as_one_argument_is_flagged_and_not_credited():
    """Sent unsplatted, the list is one argv element, whatever its parts are."""
    source = _SYNTHETIC_BUILT.replace("*clear_command(package)", "clear_command(package)")
    assert "*clear_command" not in source

    found = scan_quoting("synthetic.py", source)

    assert [(site.function, site.detail) for site in found] == [
        ("wipe", "clear_command(package)")
    ], found
    assert scan_quoting("synthetic.py", source, report=QUOTED) == []


def test_a_helper_nested_in_an_argv_builder_is_its_own():
    """One returning a string leaves the builder one; one returning a quoted list adds
    nothing to the parts listed as sent."""
    built = '    return ["pm", "clear", quote_for_device_shell(package)]\n'
    helpers = (
        '    def note():\n        return "unused"\n\n'
        "    def listed():\n        return [quote_for_device_shell(package)]\n\n"
    )
    assert _SYNTHETIC_BUILT.count(built) == 1
    source = _SYNTHETIC_BUILT.replace(built, helpers + built)

    assert scan_quoting("synthetic.py", source) == []
    found = scan_quoting("synthetic.py", source, report=QUOTED)
    assert [(site.function, site.detail) for site in found] == [
        ("clear_command", "quote_for_device_shell(package)"),
        ("wipe", "*clear_command(package)"),
    ], found


_HEADER = """
from common.adb_exec import run_adb
from common.device_utils import quote_for_device_shell
"""


@pytest.mark.parametrize(
    ("source", "function", "flagged"),
    [
        (
            _HEADER + "\n\ndef wipe(serial, packages, raw):\n"
            "    parts = [quote_for_device_shell(p) for p in packages]\n"
            "    parts.append(raw)\n"
            '    return run_adb("shell", serial, "pm", *parts)\n',
            "wipe",
            "*parts",
        ),
        (
            _HEADER + "\n\ndef wipe(serial, raw):\n"
            "    name = quote_for_device_shell(raw)\n"
            "    name += raw\n"
            '    return run_adb("shell", serial, "pm", "clear", name)\n',
            "wipe",
            "name",
        ),
        (
            _HEADER + '\nMODE = "clear"\n\n\ndef reset(value):\n    global MODE\n'
            "    MODE = value\n\n\ndef wipe(serial):\n"
            '    return run_adb("shell", serial, "pm", MODE)\n',
            "wipe",
            "MODE",
        ),
        (
            _HEADER + "\n\ndef outer(serial, package):\n"
            "    quoted = quote_for_device_shell(package)\n\n"
            "    def inner(quoted):\n"
            '        return run_adb("shell", serial, "pm", "clear", quoted)\n\n'
            "    return inner(package)\n",
            "inner",
            "quoted",
        ),
        (
            _HEADER + "\n\ndef wipe(serial, raw, pair):\n"
            "    name = quote_for_device_shell(raw)\n"
            "    match pair:\n"
            "        case [name, *_rest]:\n"
            "            pass\n"
            '    return run_adb("shell", serial, "pm", "clear", name)\n',
            "wipe",
            "name",
        ),
    ],
    ids=[
        "a-quoted-list-changed-after",
        "a-quoted-value-added-to",
        "a-constant-rebound",
        "a-name-of-the-enclosing-function",
        "a-quoted-value-rebound-by-a-match",
    ],
)
def test_a_name_resolves_only_while_it_holds_what_was_resolved(source, function, flagged):
    """A name is read as what it was bound to only if nothing binds it again, and a list
    only if it is only ever splatted; a call is read in the function it is in."""
    found = scan_quoting("synthetic.py", source)

    assert [(site.function, site.detail) for site in found] == [(function, flagged)], found


def test_a_call_in_a_nested_function_is_read_in_its_own_scope():
    """The negative control: what the nested function quoted itself is quoted."""
    source = (
        _HEADER + "\n\ndef outer(serial, raw):\n"
        "    def inner(package):\n"
        "        quoted = quote_for_device_shell(package)\n"
        '        return run_adb("shell", serial, "pm", "clear", quoted)\n\n'
        "    return inner(raw)\n"
    )

    assert scan_quoting("synthetic.py", source) == []


def test_the_quoting_guard_flags_a_synthetic_violation():
    """Anti-vacuity: prove the detector fires before trusting that it is quiet."""
    found = scan_quoting("synthetic.py", _SYNTHETIC_UNQUOTED)
    assert [site.function for site in found] == ["wipe"], found
    assert found[0].detail == "package"


def test_the_quoting_guard_accepts_a_quoted_call():
    """The negative control: a guard that flags everything proves nothing."""
    assert scan_quoting("synthetic.py", _SYNTHETIC_QUOTED) == []


def test_the_quoting_guard_follows_a_vararg_forwarder():
    """The status-bar shape: the sink is one call away from the interpolation."""
    found = scan_quoting("synthetic.py", _SYNTHETIC_FORWARDER)
    assert [site.function for site in found] == ["clear"], found


@pytest.mark.parametrize(
    ("label", "source"),
    [("import alias", _SYNTHETIC_ALIASED), ("module alias", _SYNTHETIC_MODULE_ALIASED)],
)
def test_the_quoting_guard_is_not_evaded_by_renaming(label: str, source: str):
    """Keying on the call's spelling made `run_adb as adb` invisible.

    Confirmed by review against the previous version of this file: it returned
    an empty list for a module doing exactly this, which reads as "clean".
    """
    found = scan_quoting("synthetic.py", source)
    assert [site.function for site in found] == ["wipe"], f"{label} evaded the guard: {found}"


def test_the_quoting_guard_enumerates_todays_sites():
    """The evidence that the guard is reading the real code, not agreeing with itself.

    Matched as a multiset of (file, function, kind, argument text), so the
    *count* inside a function is asserted too and a rename cannot pass as the
    same site. Lines appear in the failure message and in the comments beside
    each entry; they are not compared. ``KNOWN_UNQUOTED`` is empty since Inc 1,
    so this now says "nothing untriaged reaches the device shell"; the claim
    that the nineteen were *fixed* rather than *lost* is the next test.
    """
    _assert_enumeration(KNOWN_UNQUOTED, unquoted_device_shell_arguments(), "KNOWN_UNQUOTED")


def test_the_five_named_files_wrap_every_value_they_interpolate():
    """The positive half, and the one an emptied negative list cannot supply.

    "No unquoted arguments" is satisfied three ways: the values are wrapped,
    the detector went blind, or the calls were deleted. Only the first is the
    fix, so the nineteen sites are enumerated again from the other side --
    same traversal, same multiset comparison, reporting the arguments that
    *are* wrapped. Deleting one ``quote_for_device_shell`` makes this test
    report it missing and the test above report it untriaged.
    """
    _assert_enumeration(KNOWN_QUOTED, quoted_device_shell_arguments(), "KNOWN_QUOTED")


def test_the_quoting_exemptions_do_not_rot():
    """An exemption that no longer exempts anything is a door left open.

    Same failure as a stale ``KNOWN_VIOLATIONS`` entry in
    ``test_fixture_policy``: the code was fixed or deleted, the exemption
    outlived it, and it now silently blesses whatever takes that name next.
    """
    all_keys = {
        f"{site.file}::{site.function}"
        for site in unquoted_device_shell_arguments(apply_exemptions=False)
    }
    stale = sorted(set(QUOTING_EXEMPT) - all_keys)
    assert not stale, (
        f"{stale} are exempted from the quoting guard but no longer reach the "
        f"device shell with a non-literal at all. Delete them."
    )


# ===========================================================================
# (a2) adb's output is read as UTF-8, whatever the host's locale
# ===========================================================================

ADB_DECODING = "adb-decoding"

# The subprocess calls that run an argv and can decode what it prints.
_SUBPROCESS_CALLS = frozenset({"run", "Popen", "check_output", "check_call", "call"})

_TEXT_KEYWORDS = ("text", "universal_newlines", "encoding", "errors")

# Parameters that hold an adb argv by contract rather than by construction:
# (file, function, parameter). run_argv runs what its callers built.
ADB_ARGV_PARAMETERS = frozenset({("common/adb_exec.py", "run_argv", "cmd")})

_PINNED = object()
_UNKNOWN = object()


class _AdbArgvs:
    """Which expressions in one module are an adb argv.

    One is built by an argv builder (an import of one under any alias, or a
    function in the scripts that returns an adb argv -- ``build_logcat_command``
    on a class, say), is a literal list or tuple whose first item is ``"adb"``
    (or a splat of one), adds to one, or is a name bound to one in the
    innermost scope that binds it, a nested function reading its enclosing
    function's included. A parameter is an adb argv only where
    ``ADB_ARGV_PARAMETERS`` says so.
    """

    def __init__(self, filename: str, tree: ast.Module, builders: frozenset[str]):
        self.lookup = _sink_lookup(tree)
        self.builders = builders
        self.tree = tree
        self.owner: dict[int, ast.AST] = {}
        self.bindings: dict[int, dict[str, list[object]]] = {}
        for scope in [tree, *(node for node in ast.walk(tree) if isinstance(node, _SCOPES))]:
            names = self.bindings.setdefault(id(scope), {})
            if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                arguments = scope.args
                for arg in [
                    *arguments.posonlyargs,
                    *arguments.args,
                    *arguments.kwonlyargs,
                    *(a for a in (arguments.vararg, arguments.kwarg) if a is not None),
                ]:
                    pinned = (filename, getattr(scope, "name", None), arg.arg)
                    names.setdefault(arg.arg, []).append(
                        _PINNED if pinned in ADB_ARGV_PARAMETERS else None
                    )
            for node in _own_nodes(scope):
                self.owner[id(node)] = scope
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    names.setdefault(node.id, [])
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            names.setdefault(target.id, []).append(node.value)
                elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                    if isinstance(node.target, ast.Name):
                        names.setdefault(node.target.id, []).append(node.value)

    def _chain(self, scope: ast.AST) -> Iterator[ast.AST]:
        """``scope`` and the scopes its names resolve in, innermost first; no class body."""
        first = True
        while scope is not None:
            if first or not isinstance(scope, ast.ClassDef):
                yield scope
            first = False
            scope = self.owner.get(id(scope))

    def is_adb(self, node: ast.AST, resolving: frozenset[tuple[int, str]] = frozenset()) -> bool:
        if isinstance(node, ast.Call):
            return self.lookup.canonical(node) is not None or _called_name(node) in self.builders
        if isinstance(node, ast.List | ast.Tuple) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Starred):
                return self.is_adb(first.value, resolving)
            return isinstance(first, ast.Constant) and first.value == "adb"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.is_adb(node.left, resolving)
        if isinstance(node, ast.Name):
            for scope in self._chain(self.owner.get(id(node), self.tree)):
                values = self.bindings[id(scope)].get(node.id)
                if values is None:
                    continue
                key = (id(scope), node.id)
                if key in resolving:
                    return False
                return any(
                    value is _PINNED
                    or (isinstance(value, ast.AST) and self.is_adb(value, resolving | {key}))
                    for value in values
                )
        return False


def _value(node: ast.AST | None, env: dict[str, bool]) -> object:
    """What a keyword's expression is when each name in it holds ``env``'s value."""
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = _value(node.operand, env)
        return _UNKNOWN if operand is _UNKNOWN else not operand
    if isinstance(node, ast.IfExp):
        test = _value(node.test, env)
        if test is _UNKNOWN:
            return _UNKNOWN
        return _value(node.body if test else node.orelse, env)
    return _UNKNOWN


def _decodes_by_locale(call: ast.Call) -> bool:
    """Whether the call can decode in text mode with other than UTF-8 and ``replace``.

    Each name the decoding keywords use is taken as True and as False in turn
    (``text=not raw_text, encoding=None if raw_text else "utf-8"`` is the
    shape in use), so a condition that picks the locale for the text branch is
    seen, not just a ``"utf-8"`` somewhere in it. Text mode is any of the four
    keywords that is not None or False; an expression it cannot evaluate is
    taken as text mode, and as not ``"utf-8"``.
    """
    keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
    exprs = [keywords.get(name) for name in _TEXT_KEYWORDS]
    names = sorted(
        {
            node.id
            for expr in exprs
            if expr is not None
            for node in ast.walk(expr)
            if isinstance(node, ast.Name)
        }
    )
    for values in product((False, True), repeat=len(names)):
        text, newlines, encoding, errors = (
            _value(e, dict(zip(names, values, strict=True))) for e in exprs
        )
        textual = any(v is _UNKNOWN or v not in (None, False) for v in (text, newlines)) or any(
            v is not None for v in (encoding, errors)
        )
        if textual and (encoding != "utf-8" or errors != "replace"):
            return True
    return False


def adb_argv_builders(trees: dict[str, ast.Module]) -> frozenset[str]:
    """Names of the functions in ``trees`` that return an adb argv, to a fixpoint."""
    names: frozenset[str] = frozenset()
    while True:
        found = set(names)
        for filename, tree in trees.items():
            argvs = _AdbArgvs(filename, tree, names)
            for func in ast.walk(tree):
                if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                    ret.value is not None and argvs.is_adb(ret.value) for ret in _returns(func)
                ):
                    found.add(func.name)
        if found == names:
            return names
        names = frozenset(found)


def scan_adb_decoding(
    filename: str, source: str, builders: frozenset[str] | None = None
) -> list[Site]:
    """Every subprocess call that runs an adb argv and decodes it other than as UTF-8.

    Android writes UTF-8 whatever the host's locale is; a text-mode call with
    no ``encoding`` decodes it in the locale's, so under ``LC_ALL=C`` a
    multilingual answer raised or read as replacement characters. Such a call
    must say ``encoding="utf-8"`` and ``errors="replace"`` wherever it is in
    text mode (a stream cut inside a character is read with it replaced).
    ``builders`` defaults to the functions this one module defines.
    """
    tree = ast.parse(source, filename=filename)
    if builders is None:
        builders = adb_argv_builders({filename: tree})
    argvs = _AdbArgvs(filename, tree, builders)
    enclosing = _functions_by_node(tree)
    sites: list[Site] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _called_name(node) not in _SUBPROCESS_CALLS:
            continue
        if not node.args or not argvs.is_adb(node.args[0]) or not _decodes_by_locale(node):
            continue
        sites.append(
            Site(filename, enclosing.get(id(node), "<module>"), node.lineno, ADB_DECODING, "")
        )
    return sorted(sites, key=lambda site: site.line)


def _script_trees() -> dict[str, ast.Module]:
    return {
        _relative(path): ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for path in _script_files()
    }


def _script_builders() -> frozenset[str]:
    return adb_argv_builders(_script_trees())


def adb_decoding_by_locale() -> list[Site]:
    builders = _script_builders()
    found: list[Site] = []
    for path in _script_files():
        source = path.read_text(encoding="utf-8")
        found.extend(scan_adb_decoding(_relative(path), source, builders))
    return found


def test_every_adb_call_in_text_mode_reads_utf8():
    offenders = adb_decoding_by_locale()
    assert not offenders, (
        "these run adb in text mode in the host's locale:\n  "
        + "\n  ".join(str(site) for site in offenders)
        + '\nPass encoding="utf-8" and errors="replace", as common/adb_exec.py does.'
    )


_DECODED_BY_LOCALE = """
import subprocess
from common.device_utils import build_adb_command as argv


def listed(serial):
    cmd = argv("shell", serial, "cmd", "notification", "list")
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def inline(serial):
    return subprocess.run(argv("shell", serial, "ls"), text=True, check=False)


def literal():
    return subprocess.run(["adb", "devices"], universal_newlines=True, check=False)


def bound_literal(serial):
    cmd = ["adb", "-s", serial, "shell", "ls"]
    return subprocess.check_output(cmd, text=True)


def errors_only(serial):
    return subprocess.run(argv("shell", serial, "ls"), text=True, encoding="utf-8", check=False)


def inverted(serial, raw_text):
    return subprocess.run(
        argv("shell", serial, "ls"),
        text=not raw_text,
        encoding="utf-8" if raw_text else None,
        errors="replace",
        check=False,
    )


class Reader:
    def build(self):
        return argv("logcat", self.serial, "-d")

    def read(self):
        return subprocess.run(self.build(), text=True, check=False)


def spawned(serial):
    cmd = Reader().build()

    def spawn():
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)

    return spawn()
"""

_DECODED_AS_UTF8 = """
import subprocess
from common.device_utils import build_adb_command


def listed(serial):
    cmd = build_adb_command("shell", serial, "cmd", "notification", "list")
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )


def raw(serial):
    return subprocess.run(build_adb_command("exec-out", serial, "cat", "f"), check=False)


def raw_said(serial, raw_text):
    return subprocess.run(
        build_adb_command("shell", serial, "ls"),
        text=not raw_text,
        encoding=None if raw_text else "utf-8",
        errors=None if raw_text else "replace",
        check=False,
    )


def gradle():
    return subprocess.run(["./gradlew", "tasks"], text=True, check=False)


def elsewhere(serial):
    cmd = ["ls"]
    return subprocess.run(cmd, text=True, check=False)


def shadowed(serial):
    cmd = build_adb_command("shell", serial, "ls")

    def run(cmd):
        return subprocess.run(cmd, text=True, check=False)

    return run(["ls"]), cmd
"""


def test_the_decoding_guard_flags_each_way_adb_is_decoded_by_locale():
    found = scan_adb_decoding("synthetic.py", _DECODED_BY_LOCALE)
    assert [site.function for site in found] == [
        "listed",
        "inline",
        "literal",
        "bound_literal",
        "errors_only",
        "inverted",
        "read",
        "spawn",
    ]


def test_the_decoding_guard_accepts_utf8_binary_and_other_tools():
    assert scan_adb_decoding("synthetic.py", _DECODED_AS_UTF8) == []


def test_the_decoding_guard_reads_a_name_in_its_own_function():
    """A name bound to an adb argv in one function says nothing of that name in another."""
    source = _DECODED_AS_UTF8.replace('    cmd = ["ls"]\n', "")
    assert source != _DECODED_AS_UTF8
    assert scan_adb_decoding("synthetic.py", source) == []
    bound = source.replace(
        "def elsewhere(serial):\n",
        'def elsewhere(serial):\n    cmd = build_adb_command("shell", serial, "ls")\n',
    )
    assert bound != source
    found = scan_adb_decoding("synthetic.py", bound)
    assert [site.function for site in found] == ["elsewhere"]


# Each adb subprocess call in the scripts that decodes right today, and one way
# of making it decode by locale: the guard must report the mutated call.
_TODAY_S_ADB_CALLS = [
    (
        "common/adb_exec.py",
        '            encoding="utf-8" if text else None,\n',
        "",
    ),
    (
        "common/adb_exec.py",
        '            encoding=None if raw_text else "utf-8",\n',
        '            encoding="utf-8" if raw_text else None,\n',
    ),
    (
        "log_monitor.py",
        "            self.log_process = subprocess.Popen(\n                cmd,\n",
        "            self.log_process = subprocess.Popen(\n                cmd,\n"
        "                text=True,\n",
    ),
    (
        "anr_watcher.py",
        "                self._process = subprocess.Popen(\n                    cmd,\n",
        "                self._process = subprocess.Popen(\n                    cmd,\n"
        "                    text=True,\n",
    ),
    (
        "anr_watcher.py",
        "                return subprocess.Popen(\n                    cmd,\n",
        "                return subprocess.Popen(\n                    cmd,\n"
        "                    text=True,\n",
    ),
]


@pytest.mark.parametrize(
    ("filename", "old", "new"),
    _TODAY_S_ADB_CALLS,
    ids=["run_argv", "run_adb-inverted", "log_monitor", "anr_watcher-watch", "anr_watcher-spawn"],
)
def test_the_decoding_guard_sees_each_of_today_s_adb_calls(filename, old, new):
    """Anti-vacuity, per site: each call is reached, and decoding it by locale is reported."""
    source = (SCRIPTS / filename).read_text(encoding="utf-8")
    assert source.count(old) == 1
    mutated = source.replace(old, new)
    assert mutated != source
    builders = _script_builders()

    before = scan_adb_decoding(filename, source, builders)
    after = scan_adb_decoding(filename, mutated, builders)

    assert before == []
    assert len(after) == 1, after


def test_each_pinned_adb_argv_parameter_is_still_run():
    """An entry of ADB_ARGV_PARAMETERS names a parameter that a subprocess call still runs."""
    for filename, function, parameter in ADB_ARGV_PARAMETERS:
        tree = ast.parse((SCRIPTS / filename).read_text(encoding="utf-8"))
        funcs = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == function
        ]
        assert len(funcs) == 1, (filename, function)
        assert parameter in {arg.arg for arg in funcs[0].args.args}, (function, parameter)
        assert any(
            isinstance(node, ast.Call)
            and _called_name(node) in _SUBPROCESS_CALLS
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == parameter
            for node in _own_nodes(funcs[0])
        ), (function, parameter)


# ===========================================================================
# (b) Emulator console — L7
# ===========================================================================

# The one module allowed to speak the console protocol.
EMU_CONSOLE = "common/emu_console.py"

EMU_ARGV = "emu-argv"

# Empty since L7: every one of the six sites below now calls
# common.emu_console.run_emu, and the guard reports nothing outside
# common/emu_console.py. Kept as a comment rather than deleted, because the
# list is the record of what the fix had to reach -- three of the six were in
# files nobody had connected to the finding, which is the whole reason the
# guard enumerates rather than spot-checks:
#
#   emulator_boot.py      _get_avd_name_for_serial   run_adb            (:211)
#   emulator_erase.py     is_avd_running             run_adb            (:108)
#   emulator_selector.py  _avd_name_for_serial       run_adb            (:333)
#   emulator_shutdown.py  shutdown                   build_adb_command  (:81)
#   emulator_shutdown.py  get_avd_name_for_serial    build_adb_command  (:156)
#   location.py           build_geo_fix_command      build_adb_command  (:144)
#
# The line numbers are why lines are not matched data: PR #8 landed the L1
# physical-device refusal above the shutdown call and moved it from :66 to :81,
# which failed the enumeration in CI while passing on the branch. The plan cites
# location.py:273, which is `_run_geo_fix` -- it executed an argv it did not
# build; the literal "emu" was in `build_geo_fix_command`, now
# `build_geo_fix_args`, which builds console arguments and no adb argv at all.
KNOWN_EMU_BYPASSES: tuple[Expectation, ...] = ()

# Scripts that reach the console the sanctioned way. Named here so the guard
# is checked for false positives as well as false negatives: run_emu() must
# never be reported, or the fix would look like the defect.
EMU_CONSOLE_CLIENTS = ("sms.py", "snapshot.py")


def scan_emu_console(filename: str, source: str) -> list[Site]:
    """Every place an ``adb emu`` argv is constructed.

    Two shapes, because the second is how the first gets around a guard that
    only knows the first: the operation passed to an argv builder (under
    whatever name the module imported it), and a literal argv list handed to
    ``subprocess``.
    """
    tree = ast.parse(source, filename=filename)
    enclosing = _functions_by_node(tree)
    lookup = _sink_lookup(tree)
    sites: list[Site] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        detail = None

        canonical = lookup.canonical(node)
        if canonical and isinstance(first, ast.Constant) and first.value == "emu":
            detail = canonical
        elif _called_name(node) in ("run", "Popen") and isinstance(first, ast.List | ast.Tuple):
            values = [e.value for e in first.elts if isinstance(e, ast.Constant)]
            if "emu" in values and "adb" in values:
                detail = "subprocess"

        if detail:
            sites.append(
                Site(filename, enclosing.get(id(node), "<module>"), node.lineno, EMU_ARGV, detail)
            )

    return sorted(sites, key=lambda site: site.line)


def emu_console_bypasses() -> list[Site]:
    found: list[Site] = []
    for path in _script_files():
        relative = _relative(path)
        if relative == EMU_CONSOLE:
            continue
        found.extend(scan_emu_console(relative, path.read_text(encoding="utf-8")))
    return found


def test_only_emu_console_speaks_to_the_emulator_console():
    """``adb emu`` is not an adb command; it is a protocol with three traps.

    The console answers ``KO`` and *exits 0*, so a caller reading the exit
    status reports a rejection as a success. It frames every reply with a
    trailing ``OK``, so ``adb emu avd name`` yields ``"Pixel_9\\r\\nOK\\r\\n"``
    and a name comparison fails against the AVD that is running (defect S5).
    And a physical device has no console at all. ``run_emu`` handles all three,
    measured rather than guessed; a hand-rolled call site handles whichever the
    author remembered.
    """
    offenders = emu_console_bypasses()
    assert not offenders, (
        "these build an `adb emu` argv outside common/emu_console.py:\n  "
        + "\n  ".join(str(site) for site in offenders)
        + "\nCall common.emu_console.run_emu instead; it strips the OK framing, "
        "raises on KO, and reports a physical device as having no console."
    )


_SYNTHETIC_EMU = """
from common.adb_exec import run_adb


def avd_name(serial):
    return run_adb("emu", serial, "avd", "name").stdout
"""

_SYNTHETIC_EMU_ALIASED = """
from common.adb_exec import run_adb as adb


def avd_name(serial):
    return adb("emu", serial, "avd", "name").stdout
"""

_SYNTHETIC_EMU_SUBPROCESS = """
import subprocess


def kill(serial):
    return subprocess.run(["adb", "-s", serial, "emu", "kill"], check=False)
"""

_SYNTHETIC_RUN_EMU = """
from common.emu_console import run_emu


def avd_name(serial):
    return run_emu("avd", "name", serial=serial).payload
"""


@pytest.mark.parametrize(
    ("label", "source"),
    [
        ("plain", _SYNTHETIC_EMU),
        ("aliased", _SYNTHETIC_EMU_ALIASED),
    ],
)
def test_the_emu_guard_flags_a_synthetic_builder_call(label: str, source: str):
    """Anti-vacuity, and the same alias evasion the quoting guard had."""
    found = scan_emu_console("synthetic.py", source)
    assert [site.function for site in found] == ["avd_name"], f"{label}: {found}"


def test_the_emu_guard_flags_a_raw_subprocess_argv():
    """The second shape: never build the argv by hand either."""
    found = scan_emu_console("synthetic.py", _SYNTHETIC_EMU_SUBPROCESS)
    assert [site.function for site in found] == ["kill"], found


def test_the_emu_guard_does_not_flag_run_emu():
    """The negative control -- and the shape the fix will take."""
    assert scan_emu_console("synthetic.py", _SYNTHETIC_RUN_EMU) == []


def test_the_emu_guard_enumerates_todays_sites():
    """Nobody bypasses `run_emu` today: KNOWN_EMU_BYPASSES is empty.

    It listed five scripts, each with its own partial handling of the console
    protocol, until L7 routed them all through `run_emu`. The enumeration stays
    so a new bypass has to be added here deliberately rather than appearing.
    """
    _assert_enumeration(KNOWN_EMU_BYPASSES, emu_console_bypasses(), "KNOWN_EMU_BYPASSES")


@pytest.mark.parametrize("script", EMU_CONSOLE_CLIENTS)
def test_scripts_using_run_emu_are_not_reported(script: str):
    """False-positive check: the correct call must not look like the defect."""
    source = (SCRIPTS / script).read_text(encoding="utf-8")
    assert "run_emu" in source, f"{script} no longer uses run_emu; pick another witness"
    assert scan_emu_console(script, source) == []


# ===========================================================================
# (c) Bounds grammar — C5 / C7
# ===========================================================================

# The module that should own the single parser. Inc 1 puts parse_bounds() here;
# this guard asserts its ABSENCE everywhere else, which is checkable today.
HIERARCHY = "common/hierarchy.py"

BOUNDS_FUNCTION = "function"
BOUNDS_REGEX = "regex"

# A regex literal that takes apart uiautomator's bounds string: an escaped
# opening bracket, then a digit class (optionally signed) before the comma.
# Matched against the literal's *text*, so `\[(\d+),` and `\[(-?\d+),` both
# answer, and `flags=\[\s*(?P<flags>[^\]]*?)\]` -- the one other bracket regex
# in the skill -- does not. This is the general net; the name rule below is
# only the belt to its braces.
_BOUNDS_GRAMMAR = re.compile(r"\\\[[^\]]*-?\\d")

# Exact names, not a suffix rule. `bounds$` after underscore-stripping would
# also flag `get_bounds` and `calculate_bounds`, which read a rectangle rather
# than parse the attribute -- and a guard that fires on correct code gets
# repaired by weakening it.
_BOUNDS_PARSER_NAMES = frozenset({"_parse_bounds", "_bounds"})

# Empty, and that is the finished state of C5/C7: one `parse_bounds()` in
# common/hierarchy.py and no grammar, and no parser named after one, anywhere
# else. What it used to hold, before Inc 1:
#
#     accessibility_audit.py  _parse_bounds  function        :70
#     accessibility_audit.py  _parse_bounds  regex, signed   :72
#     navigator.py            _parse_bounds  function        :290
#     navigator.py            _parse_bounds  regex, unsigned :301
#     screen_mapper.py        _bounds        function        :268
#     screen_mapper.py        _bounds        regex, unsigned :270
#
# An empty enumeration proves nothing about the detector on its own, which is
# what `test_the_bounds_guard_flags_a_synthetic_violation` and
# `test_the_bounds_guard_ignores_docstrings` are for: they keep the scanner
# honest without a live violation to point at.
KNOWN_BOUNDS_SITES: tuple[Expectation, ...] = ()

# ...and exactly one INSIDE it. Enumerating the shared parser is what makes the
# guard say "one grammar" rather than "none of them here": with only the
# negative half, deleting `parse_bounds` altogether -- or growing a second
# grammar beside it, which is how three of them appeared in the first place --
# passes. `parse_bounds` itself is not matched by the name rule
# (`_parse_bounds`/`_bounds`), so the single expected site is its regex.
KNOWN_SHARED_BOUNDS_SITES: tuple[Expectation, ...] = (
    Expectation(HIERARCHY, "<module>", BOUNDS_REGEX, "signed"),
)


def scan_bounds(filename: str, source: str) -> list[Site]:
    """Bounds grammars and bounds parsers, wherever they are spelled.

    Docstrings are excluded before any string is examined. That is not a
    nicety: the docstring of the shared parser will describe the very grammar
    this looks for, and a guard whose repair is "delete the explanation" is
    worse than no guard.
    """
    tree = ast.parse(source, filename=filename)
    enclosing = _functions_by_node(tree)
    docstrings = _docstring_ids(tree)
    sites: list[Site] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name in _BOUNDS_PARSER_NAMES:
                sites.append(Site(filename, node.name, node.lineno, BOUNDS_FUNCTION))
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and "," in node.value
            and _BOUNDS_GRAMMAR.search(node.value)
        ):
            sites.append(
                Site(
                    filename,
                    enclosing.get(id(node), "<module>"),
                    node.lineno,
                    BOUNDS_REGEX,
                    "signed" if "-?" in node.value else "unsigned",
                )
            )

    return sorted(sites, key=lambda site: site.line)


def bounds_grammars_outside_hierarchy() -> list[Site]:
    found: list[Site] = []
    for path in _script_files():
        relative = _relative(path)
        if relative == HIERARCHY:
            continue
        found.extend(scan_bounds(relative, path.read_text(encoding="utf-8")))
    return found


def bounds_grammars_inside_hierarchy() -> list[Site]:
    """What the shared module itself spells. Exactly one grammar is correct."""
    path = SCRIPTS / HIERARCHY
    return scan_bounds(HIERARCHY, path.read_text(encoding="utf-8"))


def test_bounds_are_parsed_in_one_place():
    """One grammar, or the three disagree about the same element.

    ``navigator._parse_bounds`` and ``screen_mapper._bounds`` both matched
    ``\\d+`` and ``accessibility_audit._parse_bounds`` matched ``-?\\d+``, so the
    three did not answer alike -- and the two unsigned ones did not fail
    loudly: navigator returned ``(0, 0, 0, 0)`` for anything its grammar missed
    and offered the element as tappable at the top-left corner of the screen,
    while screen_mapper read None and its area check said "do not exclude on a
    missing signal", so the same element counted as interactive.

    (The disagreement is provable from the grammars themselves. The scenario
    originally given for it -- a partially scrolled-off view -- turns out not to
    arise on API 35, where uiautomator clips every rectangle to the display;
    eight recipes for an off-screen node all came back clipped. The single
    parser is signed anyway, and `parse_bounds` returning None where it cannot
    read a value is what removes the corner tap.)
    """
    offenders = bounds_grammars_outside_hierarchy()
    assert not offenders, (
        "bounds is parsed outside common/hierarchy.py:\n  "
        + "\n  ".join(str(site) for site in offenders)
        + "\nCall the shared parse_bounds() instead. Three grammars means three "
        "answers for the same element."
    )


_SYNTHETIC_BOUNDS = r'''
import re


def _parse_bounds(text):
    """Parse the bounds attribute."""
    match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", text)
    return match.groups() if match else None
'''

_SYNTHETIC_BOUNDS_DOCSTRING_ONLY = r'''
r"""Bounds look like ``[l,t][r,b]`` and are parsed by ``\[(-?\d+),(-?\d+)\]``.

This module only talks about them; it does not parse them.
"""


def describe():
    r"""Explain the ``\[(\d+),(\d+)\]`` grammar without using it."""
    return "see common/hierarchy.py"
'''

_SYNTHETIC_OTHER_BRACKET_REGEX = r"""
import re

PERMISSION = re.compile(r"^(?P<name>\S+?):\s*granted=(?:true|false)(?:,\s*flags=\[\s*(?P<f>[^\]]*?)\s*\])?$")
"""

# Reading a rectangle is not parsing the attribute. A suffix rule flagged both.
_SYNTHETIC_BOUNDS_LOOKALIKE_NAMES = """
def get_bounds(element):
    return element.rect


def calculate_bounds(nodes):
    return [get_bounds(node) for node in nodes]
"""


def test_the_bounds_guard_flags_a_synthetic_violation():
    """Anti-vacuity: both the regex and the function name are reported."""
    found = scan_bounds("synthetic.py", _SYNTHETIC_BOUNDS)
    assert [site.kind for site in found] == [BOUNDS_FUNCTION, BOUNDS_REGEX], found


def test_the_bounds_guard_ignores_docstrings():
    """The rule this repo has broken five times, pinned as a test.

    A module that only *describes* the grammar -- including the shared parser's
    own docstring, and the ones in this file -- must not be reported. A guard
    whose repair is deleting the sentence that explains it is a guard that
    makes the codebase worse.
    """
    assert scan_bounds("synthetic.py", _SYNTHETIC_BOUNDS_DOCSTRING_ONLY) == []


def test_the_bounds_guard_ignores_unrelated_bracket_regexes():
    """The negative control: `flags=\\[...\\]` in device_utils is not bounds."""
    assert scan_bounds("synthetic.py", _SYNTHETIC_OTHER_BRACKET_REGEX) == []


def test_the_bounds_guard_ignores_functions_that_only_read_a_rectangle():
    """`get_bounds` and `calculate_bounds` are not copies of the parser."""
    assert scan_bounds("synthetic.py", _SYNTHETIC_BOUNDS_LOOKALIKE_NAMES) == []


def test_the_bounds_guard_enumerates_todays_sites():
    """No bounds grammar outside the shared module: KNOWN_BOUNDS_SITES is empty.

    It held three files with three grammars until C5/C7 collapsed them into
    `common/hierarchy.py`. The companion test below is what stops "none out
    here" from being satisfied by a skill with no parser at all.
    """
    _assert_enumeration(
        KNOWN_BOUNDS_SITES, bounds_grammars_outside_hierarchy(), "KNOWN_BOUNDS_SITES"
    )


def test_exactly_one_bounds_grammar_lives_in_the_shared_module():
    """Zero elsewhere is only half the rule; one HERE is the other half.

    "No grammar outside common/hierarchy.py" is satisfied by a skill with no
    parser at all, and by one whose shared module holds two of them -- which is
    the precise failure this whole guard exists to prevent, moved one directory
    over. So the shared module is enumerated positively, and its single site is
    named.
    """
    assert (SCRIPTS / HIERARCHY).exists(), "the intended home for the shared parser is gone"
    _assert_enumeration(
        KNOWN_SHARED_BOUNDS_SITES, bounds_grammars_inside_hierarchy(), "KNOWN_SHARED_BOUNDS_SITES"
    )

    from common import hierarchy

    assert callable(hierarchy.parse_bounds), "the shared parser is not callable"


# ===========================================================================
# Shared plumbing
# ===========================================================================


def test_the_enumeration_comparison_counts_rather_than_keys():
    """The set-versus-multiset bug this file shipped with, pinned -- without lines.

    Deleting the bounds regex from ``screen_mapper._bounds`` used to leave the
    enumeration green, because the function finding in the same place satisfied
    a set keyed on file and function. ``_reconcile`` compares counts per
    (file, function, kind, detail), so the regex entry has nothing to match and
    is reported missing. No line number takes part: the survivor is placed at a
    line neither expected entry ever carried, and the answer is the same.
    """
    expected = (
        Expectation("screen_mapper.py", "_bounds", BOUNDS_FUNCTION),
        Expectation("screen_mapper.py", "_bounds", BOUNDS_REGEX, "unsigned"),
    )

    survivor = [Site("screen_mapper.py", "_bounds", 999, BOUNDS_FUNCTION)]
    missing, unexpected = _reconcile(expected, survivor)
    assert [item.kind for item in missing] == [BOUNDS_REGEX]
    assert unexpected == []

    # An extra finding of an already-listed kind is reported, again regardless
    # of where it sits.
    extra = [*survivor, Site("screen_mapper.py", "_bounds", 12, BOUNDS_FUNCTION)]
    missing, unexpected = _reconcile(expected, extra)
    assert [item.kind for item in missing] == [BOUNDS_REGEX]
    assert [site.line for site in unexpected] == [12]

    # Both present, at lines nothing predicted: clean.
    complete = [
        Site("screen_mapper.py", "_bounds", 1, BOUNDS_FUNCTION),
        Site("screen_mapper.py", "_bounds", 2, BOUNDS_REGEX, "unsigned"),
    ]
    assert _reconcile(expected, complete) == ([], [])


def test_the_enumeration_counts_duplicate_findings_in_one_function():
    """Two identical interpolations in one function are two entries, not one.

    ``app_state_capture._get_app_info`` reads ``self.package`` into two separate
    device-shell commands. A comparison that deduplicated would accept a fix to
    one of them as a fix to both.
    """
    expected = (
        Expectation("app_state_capture.py", "_get_app_info", UNQUOTED, "self.package"),
        Expectation("app_state_capture.py", "_get_app_info", UNQUOTED, "self.package"),
    )
    one_fixed = [Site("app_state_capture.py", "_get_app_info", 248, UNQUOTED, "self.package")]

    missing, unexpected = _reconcile(expected, one_fixed)
    assert len(missing) == 1
    assert unexpected == []


def test_a_moved_call_is_not_reported_as_a_change():
    """The CI failure that produced this design, as a test.

    PR #8 inserted the physical-device refusal above ``emulator_shutdown``'s
    console call and moved it from line 66 to line 81. The guard reported the
    same call in the same function; only the line differed. That must be
    silent.
    """
    expected = (Expectation("emulator_shutdown.py", "shutdown", EMU_ARGV, "build_adb_command"),)
    before = [Site("emulator_shutdown.py", "shutdown", 66, EMU_ARGV, "build_adb_command")]
    after = [Site("emulator_shutdown.py", "shutdown", 81, EMU_ARGV, "build_adb_command")]

    assert _reconcile(expected, before) == ([], [])
    assert _reconcile(expected, after) == ([], [])


def test_every_script_basename_is_unique_enough_to_key_on():
    """The site keys are paths relative to scripts/, so `common/` never collides."""
    relatives = [_relative(path) for path in _script_files()]
    assert len(relatives) == len(set(relatives))
    assert EMU_CONSOLE in relatives
    assert HIERARCHY in relatives
