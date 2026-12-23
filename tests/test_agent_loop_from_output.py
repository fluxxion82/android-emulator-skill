"""The agent's documented path, driven end to end against recorded screens.

The thesis of the v0.7.0 plan, in one line: **the unit of verification is the
agent's documented path, not the function.**

v0.6.0 verified fixes at the line and capabilities at the function. Both stop
one layer short of where the agent stands. ``test_agent_task_e2e.py`` passes: it
reads ``screen_mapper --json``, checks that "Submit Order" is *among* the
reported labels, and then acts with ``--find-type EditText``. It never feeds a
printed label back into ``navigator --find-text --tap`` -- which is Quick Start
step 3, the thing SKILL.md actually tells the agent to do. The loop it certifies
therefore closes on a path the agent is not told to take.

This module drives the documented path instead:

    screen_mapper (the report an agent reads)
      -> a control name from that report
      -> navigator --find-text <name> --tap
      -> the `input tap x y` argv that actually reached adb

SKILL.md's loop section names a second handoff, and it is driven here too (the
last section of this module): a build id `build_and_test` printed goes back in
as `--get-errors <id>`. `test_skill_index.py` requires every command that
section shows to be run from this module.

The waiter closes the same loop in fewer calls, and both of its ends are driven
from printed output as well: a name the screen report printed goes to
`navigator --wait-for`, and the screen `navigator --tap --expect` prints after
its tap names the controls the next `navigator` call taps.

and asserts the tap landed inside the control that name belongs to. The expected
rectangle is a literal in the inventory below, checked against the recorded
hierarchy by ``test_the_case_inventory_matches_the_recorded_screen``, and never
read off navigator's own ``Tapped:`` line: a test that trusts the tool's report
of where it tapped is structurally unable to see the tool tapping the wrong
thing. That is the same mistake one layer up -- ``test_compose_visibility.py``
asserts the label is *produced*, never that it is *usable*.

Two recorded screens, because they fail differently. The Compose fixture carries
unlabelled controls whose captions are row-adjacent siblings; the Settings
fixture is View-based, with genuine ``text`` attributes and resource-id labels.

Everything runs in-process against ``tests/fixtures/recorded/``:
``capture_hierarchy`` is stubbed to the recorded XML and every adb call is
recorded rather than issued, so this belongs to the required mocked check and
touches no device. The emulator lane repeats the same walk live. Collection
parses no XML and runs no production code -- the case list is static, and the
fixture proves it right from inside the harness.

The C1, C2 and C4 cases were pinned ``xfail(strict=True)`` when this module was
written and are unmarked now: Inc 1 fixed all three, and ``strict`` is what made
the fix delete the markers rather than leave them claiming a defect that was
gone. The measurements they carried are kept as a comment below.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import navigator
import pytest
import screen_mapper
import test_build_and_test_run as run_tests
from fake_toolchain import FakeToolchain, Rule, printed_command

from common import adb_exec, cli

COMPOSE = "uiautomator_compose_default.xml"
SETTINGS = "uiautomator_settings_top.xml"
SCREENS = (COMPOSE, SETTINGS)

# Two screens of one flow, one tap apart: "Place order" on the first opens the
# second. Recorded by opening each directly, so neither depends on the tap.
CHECKOUT = "uiautomator_walk_4_checkout.xml"
CONFIRMATION = "uiautomator_walk_5_confirmation.xml"

# A screen an agent can act on names at least this many of its controls. The
# plan's floor for C4, applied to both toolkits.
MINIMUM_NAMED_CONTROLS = 5

# `elements_by_type` collects passive captions under this key; every other key
# holds a control the agent can operate. An interactive TextView does not land
# here -- `TextView` is absent from `KNOWN_WIDGET_CLASSES`, so it is bucketed as
# `Control` like any other unlabelled interactive node.
PASSIVE_BUCKET = "TextView"

# The four properties uiautomator uses to say an element can be operated, matching
# `screen_mapper.INTERACTIVE_ATTRIBUTES`. Re-stated rather than imported: this
# module is the independent second opinion, and importing the thing under test
# to compute the expectation is how a test comes to agree with a bug.
INTERACTIVE_ATTRIBUTES = ("clickable", "checkable", "long-clickable", "scrollable")

# Cap on the caption recovered from a control's subtree, matching
# `screen_mapper.MAX_RECOVERED_LABEL_PARTS`. Re-stated for the same reason.
MAX_CAPTION_PARTS = 3

_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_QUOTED = re.compile(r'"([^"]*)"')


# ---------------------------------------------------------------------------
# The case inventory.
# ---------------------------------------------------------------------------
#
# Each entry is a control name the screen report hands the agent, paired with
# the rectangle a tap for that name has to land in. Static and explicit, in the
# order the report produces them, so collection reads no XML and executes none
# of the code under test.
#
# It cannot rot: `test_the_case_inventory_matches_the_recorded_screen` drives
# `screen_mapper --json` against the recorded dump inside the harness and
# requires exactly these names in exactly this order, then re-derives every
# rectangle from the hierarchy.

COMPOSE_CONTROLS: tuple[tuple[str, tuple[int, int, int, int]], ...] = (
    ("Remember me", (33, 754, 159, 880)),
    ("Submit Order", (32, 217, 375, 343)),
    ("Order #4821 2 items Ships tomorrow", (32, 353, 1048, 584)),
    ("Dark theme", (32, 890, 169, 1016)),
    ("Company logo", (33, 1028, 159, 1154)),
    ("List item 0 List item 1 List item 2", (32, 1164, 1048, 1637)),
    ("Email address", (32, 595, 1048, 742)),
)

# The three resource-id names are the BARE form as of Inc 1: both scripts print
# `search_action_bar`, not `com.android.settings:id/search_action_bar`. That is
# a deliberate change to this spec, made because the two scripts printed
# different strings for one control and one of them had to give -- the bare form
# is what `--find-id` has always matched and what Compose's testTagsAsResourceId
# already emits. `_captions` below is changed to match, for the same reason.
SETTINGS_CONTROLS: tuple[tuple[str, tuple[int, int, int, int]], ...] = (
    ("settings_homepage_container", (0, 142, 1080, 2361)),
    ("Profile picture, double tap to open Google Account", (891, 289, 1017, 415)),
    ("search_action_bar", (42, 605, 1038, 742)),
    ("main_content_scrollable_container", (0, 784, 1080, 2361)),
    ("Network & internet Mobile, Wi‑Fi, hotspot", (0, 784, 1080, 1015)),
    ("Connected devices Bluetooth, pairing", (0, 1015, 1080, 1246)),
    ("Apps Assistant, recent apps, default apps", (0, 1246, 1080, 1477)),
    ("Notifications Notification history, conversations", (0, 1477, 1080, 1708)),
    ("Battery 100%", (0, 1708, 1080, 1939)),
    ("Storage 86% used - 1.08 GB free", (0, 1939, 1080, 2170)),
    ("Sound & vibration Volume, haptics, Do Not Disturb", (0, 2170, 1080, 2361)),
)

SCREEN_CONTROLS = {COMPOSE: COMPOSE_CONTROLS, SETTINGS: SETTINGS_CONTROLS}


# ---------------------------------------------------------------------------
# The defect register: empty, and here is what was in it.
# ---------------------------------------------------------------------------
#
# Inc 1 closed C1, C2 and C4, so no case above is pinned any more and the
# parametrisations below carry no marks. What the register recorded, measured by
# driving both CLIs against these recorded dumps before the fix:
#
#   C1 -- tap issued but outside the control
#     "Remember me"  -> (302, 816), the caption TextView; the CheckBox is
#                       [33,754][159,880], so the tap missed it by 143px.
#     "Dark theme"   -> (282, 953); the Switch is [32,890][169,1016].
#     "Company logo" -> (221, 1090); the icon button is [33,1028][159,1154].
#   C1 -- nothing found at all (exit 1, no argv issued)
#     both Compose recovered captions, all seven Settings row captions, and the
#     three Settings resource-id captions -- none of which exists as any single
#     node's `text` or `content-desc`.
#   C4 -- the default report named no control on either screen: the Compose
#     report was three lines (a header, an EditText count, a focusable count)
#     and the Settings report two.
#   C2 -- `--tap` with no criterion matched the `<hierarchy>` root and issued
#     `input tap 0 0` with exit status 0.
#
# `_find_in` now matches `recovered_label` and resolves a caption to the control
# that owns it; the default report names every interactive bucket; and an action
# with no criterion is a usage error before anything reaches the device.


# ---------------------------------------------------------------------------
# Driving a CLI in-process, with nothing reaching a device.
# ---------------------------------------------------------------------------


def _refuse_subprocess(*args, **kwargs):
    """Last line of defence: no test here may spawn adb."""
    raise AssertionError(
        f"a subprocess escaped the stubs and would have run against an attached "
        f"device: {args!r} {kwargs!r}"
    )


# `common.adb_exec` reaches the outside world only through its module-global
# `subprocess`. Replacing that binding (not `subprocess.run` itself, which is
# global to the interpreter) means every adb path in the package -- including
# `device_utils`, which binds `run_adb` directly and so is not covered by
# stubbing `adb_exec.run_adb` -- fails loudly instead of driving the phone.
_NO_SUBPROCESS = SimpleNamespace(
    run=_refuse_subprocess,
    Popen=_refuse_subprocess,
    SubprocessError=subprocess.SubprocessError,
    TimeoutExpired=subprocess.TimeoutExpired,
    CalledProcessError=subprocess.CalledProcessError,
    PIPE=subprocess.PIPE,
    DEVNULL=subprocess.DEVNULL,
    STDOUT=subprocess.STDOUT,
)


class _AdbRecorder:
    """Stands in for ``adb_exec.run_adb`` and keeps every argv it was handed.

    The point of the whole module is *what argv reached adb*, so the recording
    is the assertion surface. Nothing is executed.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, tuple[str, ...]]] = []

    def __call__(self, operation, serial=None, *args, timeout=None, check=False):
        self.calls.append((operation, serial, tuple(str(arg) for arg in args)))
        return SimpleNamespace(returncode=0, stdout="", stderr="", output="", ok=True)

    def shell_inputs(self, verb: str) -> list[tuple[str, ...]]:
        """Every ``adb shell input <verb> ...`` argv issued, in order."""
        return [
            args
            for operation, _serial, args in self.calls
            if operation == "shell" and args[:2] == ("input", verb)
        ]


@dataclass
class _Run:
    """What one CLI invocation produced."""

    status: object
    stdout: str
    stderr: str
    adb: _AdbRecorder


def _run_cli(
    module,
    argv: list[str],
    screen: ET.Element,
    monkeypatch,
    following: tuple[ET.Element, ...] = (),
) -> _Run:
    """Run a script's ``main()`` against a recorded screen, recording adb.

    The seams are the ones the scripts genuinely use: both read the screen
    through the module-global ``capture_hierarchy`` they imported from
    ``common.hierarchy``, and both reach adb through ``adb_exec.run_adb``. No
    ``--serial`` is passed, so ``resolve_device_identifier(None)`` returns None
    without consulting adb at all.

    A wait reads through ``capture_hierarchy_within`` instead, once per look:
    it is handed ``screen`` and then each of ``following`` in turn, the last
    one for as long as it keeps asking.
    """
    adb = _AdbRecorder()
    monkeypatch.setattr(adb_exec, "run_adb", adb)
    monkeypatch.setattr(adb_exec, "subprocess", _NO_SUBPROCESS)
    monkeypatch.setattr(navigator, "capture_hierarchy", lambda serial=None, **kwargs: screen)
    monkeypatch.setattr(screen_mapper, "capture_hierarchy", lambda serial=None, **kwargs: screen)
    looks = [screen, *following]
    monkeypatch.setattr(
        navigator,
        "capture_hierarchy_within",
        lambda serial, seconds: looks.pop(0) if len(looks) > 1 else looks[0],
    )
    monkeypatch.setattr(navigator, "_pause", lambda seconds: None)
    # A real settle delay would add half a second per tap for no signal here.
    monkeypatch.setattr(navigator, "TAP_SETTLE_SECONDS", 0)
    monkeypatch.setattr(sys, "argv", list(argv))

    out, err = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        pytest.raises(SystemExit) as exit_info,
    ):
        module.main()

    code = exit_info.value.code
    return _Run(
        status=0 if code is None else code,
        stdout=out.getvalue(),
        stderr=err.getvalue(),
        adb=adb,
    )


# ---------------------------------------------------------------------------
# Reading the hierarchy independently of the scripts under test.
# ---------------------------------------------------------------------------


def _bounds(node: ET.Element) -> tuple[int, int, int, int] | None:
    """Parse ``bounds="[l,t][r,b]"``; None when absent or malformed."""
    match = _BOUNDS.match(node.get("bounds", ""))
    return tuple(int(group) for group in match.groups()) if match else None


def _is_interactive(node: ET.Element) -> bool:
    """Whether this node is a control an agent can operate.

    Enabled, non-zero area, and at least one of the four interaction
    properties. Area matters because uiautomator emits no visibility attribute,
    so a collapsed rectangle is the only signal that a flagged node cannot be
    touched -- the Settings fixture ends with exactly such a row,
    ``[0,2401][1080,2361]``.
    """
    box = _bounds(node)
    if box is None or box[2] <= box[0] or box[3] <= box[1]:
        return False
    if node.get("enabled", "true") != "true":
        return False
    return any(node.get(attribute) == "true" for attribute in INTERACTIVE_ATTRIBUTES)


def _text_of(node: ET.Element) -> str:
    """The caption a node carries in its own right."""
    return (node.get("text") or "").strip() or (node.get("content-desc") or "").strip()


def _captions(node: ET.Element, parent: ET.Element | None) -> set[str]:
    """Every name under which a control could be reported to the agent.

    Derived from the XML, in the order the evidence supports:

    1. Its own ``text`` / ``content-desc`` / ``resource-id``.
    2. Failing that, the captions of its subtree -- a Compose Button's "Submit
       Order", a Card's item lines -- joined, because uiautomator dumps the
       unmerged semantics tree and there is no folded label to read.
    3. Failing that, a **row-adjacent sibling**. This is the case a "nearest
       interactive ancestor" rule gets wrong: a Compose CheckBox's "Remember me"
       and a Switch's "Dark theme" are siblings of the control, not ancestors or
       descendants of it, so the row is resolved by vertical bounds overlap and
       not by parentage.
    """
    # The bare name of a resource id, matching what both scripts print since
    # Inc 1 (see SETTINGS_CONTROLS). Spelled out here rather than imported, so
    # this resolver still owes nothing to the code it checks.
    own = _text_of(node) or (node.get("resource-id") or "").strip().rsplit("/", maxsplit=1)[-1]
    if own:
        return {own}

    parts = [_text_of(descendant) for descendant in node.iter() if descendant is not node]
    parts = [part for part in parts if part]
    if parts:
        return {" ".join(parts[:MAX_CAPTION_PARTS])}

    if parent is None:
        return set()

    siblings = list(parent)
    position = siblings.index(node)
    box = _bounds(node)
    for offset in (1, -1):
        index = position + offset
        if not 0 <= index < len(siblings):
            continue
        sibling = siblings[index]
        sibling_box = _bounds(sibling)
        if box is not None and sibling_box is not None:
            # Same row: the vertical spans must overlap.
            if not (sibling_box[1] < box[3] and box[1] < sibling_box[3]):
                continue
        candidate = _text_of(sibling) or next(
            (_text_of(child) for child in sibling.iter() if _text_of(child)), ""
        )
        if candidate:
            return {candidate}
    return set()


def _controls(root: ET.Element) -> list[tuple[ET.Element, set[str]]]:
    """Every operable control on a screen, with the names it answers to."""
    found: list[tuple[ET.Element, set[str]]] = []

    def walk(node: ET.Element, parent: ET.Element | None) -> None:
        if _is_interactive(node):
            found.append((node, _captions(node, parent)))
        for child in node:
            walk(child, node)

    walk(root, None)
    return found


def _expected_rect(root: ET.Element, label: str) -> tuple[int, int, int, int]:
    """The rectangle a tap for ``label`` has to land in, re-derived from the XML.

    Ambiguity fails loudly rather than picking one: two controls answering to
    the same name is a finding in its own right, not something to average over.
    """
    matches = [node for node, captions in _controls(root) if label in captions]
    if not matches:
        pytest.fail(
            f"no interactive node on this screen is named {label!r}, so the "
            f"expectation cannot be computed. Either the screen report is "
            f"naming something that is not a control, or this resolver and the "
            f"report disagree about captions."
        )
    if len(matches) > 1:
        pytest.fail(
            f"{len(matches)} controls answer to {label!r} "
            f"({[_bounds(node) for node in matches]}); an agent handed that "
            f"name has no way to say which one it meant."
        )
    box = _bounds(matches[0])
    assert box is not None
    return box


def _inside(rect: tuple[int, int, int, int], x: int, y: int) -> bool:
    left, top, right, bottom = rect
    return left <= x <= right and top <= y <= bottom


# ---------------------------------------------------------------------------
# Reading the report.
# ---------------------------------------------------------------------------


def _interactive_labels(analysis: dict) -> list[str]:
    """Control names the report offers, in the order and number it offers them.

    Capped per bucket at ``BUTTONS_PREVIEW``, which is what the summary line is
    allowed to elide; a name beyond the cap is deliberately not shown and must
    not be demanded of the text output.
    """
    return [
        label
        for bucket, labels in sorted(analysis["elements_by_type"].items())
        if bucket != PASSIVE_BUCKET
        for label in labels[: screen_mapper.BUTTONS_PREVIEW]
    ]


def _names_printed(report: str) -> list[str]:
    """Control names the report puts in front of the agent, parsed from it.

    The report's grammar is ``Section: "name", "name"``; the header line carries
    counts rather than names, so it is excluded. Quoted names are read wherever
    they appear, so a new ``Controls:`` line satisfies this without the parser
    needing to learn about it.
    """
    return [
        name
        for line in report.splitlines()
        if not line.startswith("Screen:")
        for name in _QUOTED.findall(line)
        if name and not name.startswith("...")
    ]


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "empty"


def _screen_id(screen_name: str) -> str:
    return screen_name.removeprefix("uiautomator_").removesuffix(".xml")


def _c1_params() -> list:
    """One case per inventory entry: the name, and the rectangle it must hit."""
    return [
        pytest.param(
            screen_name,
            label,
            rect,
            id=f"{_screen_id(screen_name)}-{_slug(label)}",
        )
        for screen_name in SCREENS
        for label, rect in SCREEN_CONTROLS[screen_name]
    ]


def _c4_params() -> list:
    return [pytest.param(screen_name, id=_screen_id(screen_name)) for screen_name in SCREENS]


_SCREEN_IDS = [_screen_id(name) for name in SCREENS]


# ---------------------------------------------------------------------------
# Step 2 of Quick Start: see the screen.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("screen_name", _c4_params())
def test_the_default_screen_report_names_the_controls_it_counts(recorded, monkeypatch, screen_name):
    """Counting seven controls and naming none of them leaves the agent blind.

    Quick Start step 2 runs ``screen_mapper.py`` with no flags, and step 3 asks
    the agent to feed a name from it into ``--find-text``. A report that says
    "7 interactive" without saying which seven cannot serve step 3, whatever
    ``--json`` happens to contain.
    """
    screen = ET.fromstring(recorded.text(screen_name))

    report = _run_cli(screen_mapper, ["screen_mapper.py"], screen, monkeypatch)
    assert report.status == 0, f"screen_mapper failed: {report.stderr.strip()}"

    printed = _names_printed(report.stdout)
    assert len(printed) >= MINIMUM_NAMED_CONTROLS, (
        f"the default report names {len(printed)} controls, below the floor of "
        f"{MINIMUM_NAMED_CONTROLS}. An agent following Quick Start reads this "
        f"and has nothing to hand step 3:\n{report.stdout.strip()}"
    )

    payload = json.loads(
        _run_cli(screen_mapper, ["screen_mapper.py", "--json"], screen, monkeypatch).stdout
    )
    missing = [label for label in _interactive_labels(payload) if label not in printed]
    assert not missing, (
        f"--json reports these controls but the default report does not name "
        f"them, so they are reachable only by an agent that knew to ask for "
        f"JSON: {missing}\nDefault report was:\n{report.stdout.strip()}"
    )


# ---------------------------------------------------------------------------
# Step 3 of Quick Start: act on what step 2 printed.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("screen_name", "label", "expected"), _c1_params())
def test_a_reported_name_taps_the_control_it_names(
    recorded, monkeypatch, screen_name, label, expected
):
    """The loop, closed: a name the screen report produced goes back in as a tap.

    The expected rectangle comes from the inventory, which the fixture-backed
    inventory test holds to the hierarchy. So a tap on the caption beside a
    checkbox fails here even though navigator reports it as a success naming the
    right thing.
    """
    screen = ET.fromstring(recorded.text(screen_name))

    run = _run_cli(navigator, ["navigator.py", "--find-text", label, "--tap"], screen, monkeypatch)
    taps = run.adb.shell_inputs("tap")

    assert len(taps) == 1, (
        f"a name the screen report printed produced {len(taps)} taps, not one.\n"
        f"  name:     {label!r}\n"
        f"  control:  {expected}\n"
        f"  exit:     {run.status}\n"
        f"  said:     {run.stdout.strip()!r}"
    )

    x, y = int(taps[0][2]), int(taps[0][3])
    assert _inside(expected, x, y), (
        f"the tap landed outside the control the name belongs to.\n"
        f"  name:     {label!r}\n"
        f"  tapped:   ({x}, {y})\n"
        f"  control:  {expected}\n"
        f"  said:     {run.stdout.strip()!r}"
    )


@pytest.mark.parametrize("screen_name", SCREENS, ids=_SCREEN_IDS)
@pytest.mark.parametrize("action", [["--tap"], ["--enter-text", "x"]], ids=["tap", "enter-text"])
def test_an_action_with_no_criterion_is_refused(recorded, monkeypatch, screen_name, action):
    """Acting on nothing must fail, and must not touch the screen on its way.

    With no ``--find-*`` every enabled node matches, and the first of those is
    the ``<hierarchy>`` root, whose bounds are ``[0,0][0,0]``. The agent gets a
    zero exit status and a message naming a real on-screen element that was
    never touched -- the worst available answer, because it is indistinguishable
    from success.
    """
    screen = ET.fromstring(recorded.text(screen_name))

    run = _run_cli(navigator, ["navigator.py", *action], screen, monkeypatch)

    issued = run.adb.shell_inputs("tap") + run.adb.shell_inputs("text")
    assert run.status != 0, (
        f"navigator {' '.join(action)} with no --find-* reported success "
        f"(exit {run.status}) and said: {run.stdout.strip()!r}"
    )
    assert not issued, f"an action with no criterion still drove the screen: {issued}"


# ---------------------------------------------------------------------------
# The same loop through `--hints`: the report prints the command itself.
# ---------------------------------------------------------------------------

_HINTS_HEADER = "--- Navigation Hints ---"
_HINT_COMMAND = 'python3 "$SKILL_DIR/scripts/navigator.py" '


def _hint_lines(report: str) -> list[str]:
    """The lines `screen_mapper --hints` prints under its hints header."""
    _, found, hints = report.partition(_HINTS_HEADER)
    assert found, f"the report has no hints section:\n{report}"
    return [line.strip() for line in hints.splitlines() if line.strip()]


@pytest.mark.parametrize("screen_name", SCREENS, ids=_SCREEN_IDS)
def test_a_printed_hint_is_a_command_that_acts_on_the_control_it_names(
    recorded, monkeypatch, screen_name
):
    """`--hints` says it prints the next command to run; so run it, as printed.

    It printed `navigator.py --find-text "..." --tap`: no interpreter and no
    path, a file-not-found from any project directory, with the label pasted
    between double quotes whatever it held. Each hint line is now split as a
    shell would split it, must start with the rooted invocation SKILL.md
    writes, and its arguments -- nothing else -- are handed to navigator. The
    tap has to land in the control the label names, by the inventory's
    rectangle, so a label the quoting mangled fails here.
    """
    screen = ET.fromstring(recorded.text(screen_name))
    rectangles = dict(SCREEN_CONTROLS[screen_name])

    report = _run_cli(screen_mapper, ["screen_mapper.py", "--hints"], screen, monkeypatch)
    hints = _hint_lines(report.stdout)
    assert hints, report.stdout

    for hint in hints:
        assert hint.startswith(_HINT_COMMAND), f"not a rooted navigator command: {hint!r}"
        words = shlex.split(hint)
        assert words[:2] == ["python3", "$SKILL_DIR/scripts/navigator.py"], words
        label = words[words.index("--find-text") + 1]

        run = _run_cli(navigator, ["navigator.py", *words[2:]], screen, monkeypatch)
        taps = run.adb.shell_inputs("tap")

        assert run.status == 0, f"{hint!r} failed: {run.stdout.strip()} {run.stderr.strip()}"
        assert len(taps) == 1, f"{hint!r} produced {len(taps)} taps"
        assert _inside(rectangles[label], int(taps[0][2]), int(taps[0][3])), (hint, taps[0])


@pytest.mark.parametrize(
    "label",
    ['Say "hi"', "Bob's $HOME & co", "search_action_bar", "a `b` c", "-5 °C", "--tap", "#1", "~"],
)
def test_a_hint_carries_its_label_to_navigator_whatever_the_label_holds(
    recorded, monkeypatch, label
):
    """The printed line, split as a shell splits it, is parsed by navigator as that label.

    A quote, a `$` or an `&` must not split or expand it, and a label that
    starts with a dash must not be read as an option. Checked on navigator's
    own parser: the lookup refuses (nothing on the Compose screen has these
    names) and its refusal names the text it searched for. `main()` is called
    without the boundary `cli.run` puts around it, so the refusal arrives as
    the exception it is raised as.
    """
    command = screen_mapper._navigator_command(label, "--tap")
    assert command is not None and "\n" not in command
    words = shlex.split(command)
    assert words[:2] == ["python3", "$SKILL_DIR/scripts/navigator.py"]

    screen = ET.fromstring(recorded.text(COMPOSE))
    adb = _AdbRecorder()
    monkeypatch.setattr(adb_exec, "run_adb", adb)
    monkeypatch.setattr(adb_exec, "subprocess", _NO_SUBPROCESS)
    monkeypatch.setattr(navigator, "capture_hierarchy", lambda serial=None, **kwargs: screen)
    monkeypatch.setattr(sys, "argv", ["navigator.py", *words[2:]])

    with pytest.raises(cli.Failure) as refusal:
        navigator.main()

    assert f"text='{label}'" in str(refusal.value), str(refusal.value)
    assert not adb.shell_inputs("tap")


@pytest.mark.parametrize(
    "label",
    ["", "two\nlines", "a\rb", "bell\x07", "tab\there", "nel\x85x", "sep\u2028x", "par\u2029x"],
)
def test_no_hint_is_printed_for_a_label_one_line_cannot_carry(label):
    assert screen_mapper._navigator_command(label, "--tap") is None


# ---------------------------------------------------------------------------
# The inventory and the register cannot rot.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("screen_name", SCREENS, ids=_SCREEN_IDS)
def test_the_case_inventory_matches_the_recorded_screen(recorded, monkeypatch, screen_name):
    """The static case list is exactly what the recorded screen produces.

    This is what lets the cases above be literals. Both halves are checked:
    the names, read off the DEFAULT text report -- the one Quick Start step 2
    tells the agent to run, with no ``--json`` and no ``--verbose`` -- and the
    rectangles, re-derived from the recorded hierarchy. A re-recorded fixture
    that moves a control, or a mapper that starts reporting a different set,
    fails here rather than quietly making every case above assert against a
    stale rectangle.

    The seed is the default report and not ``--json`` deliberately: JSON always
    exposed the ``Control`` names, so seeding from it is how a loop test passes
    with C4 unfixed while the agent following the documented path sees nothing.
    """
    inventory = SCREEN_CONTROLS[screen_name]
    assert (
        len(inventory) >= MINIMUM_NAMED_CONTROLS
    ), f"{screen_name} has only {len(inventory)} cases; the loop tests would be near-vacuous"

    screen = ET.fromstring(recorded.text(screen_name))
    report = _run_cli(screen_mapper, ["screen_mapper.py"], screen, monkeypatch)
    assert report.status == 0, f"screen_mapper failed: {report.stderr.strip()}"

    assert _names_printed(report.stdout) == [label for label, _ in inventory], (
        f"the names screen_mapper prints for {screen_name} are no longer the "
        f"names this module has cases for. Update the inventory deliberately.\n"
        f"{report.stdout.strip()}"
    )

    drifted = {
        label: (rect, _expected_rect(screen, label))
        for label, rect in inventory
        if _expected_rect(screen, label) != rect
    }
    assert not drifted, (
        f"inventory rectangles disagree with the recorded hierarchy "
        f"(name: inventory vs hierarchy): {drifted}"
    )


def test_the_expectation_is_not_read_from_the_tool_under_test(recorded):
    """Guard on this module's own method.

    The resolver has to disagree with navigator somewhere, or it is only
    restating what navigator did. On the Compose fixture it does: the caption
    "Remember me" resolves to the CheckBox, while navigator taps the TextView.
    """
    screen = ET.fromstring(recorded.text(COMPOSE))
    assert _expected_rect(screen, "Remember me") == (33, 754, 159, 880)
    assert _expected_rect(screen, "Dark theme") == (32, 890, 169, 1016)
    assert _expected_rect(screen, "Submit Order") == (32, 217, 375, 343)


# ---------------------------------------------------------------------------
# The waiter: both ends from printed output.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "screen_name", (*SCREENS, CONFIRMATION), ids=[*_SCREEN_IDS, _screen_id(CONFIRMATION)]
)
def test_a_reported_name_is_text_the_waiter_finds(recorded, monkeypatch, screen_name):
    """Every name the screen report prints can be handed to ``--wait-for``, as printed.

    Three kinds of name are among them, and a waiter that matched only a
    node's own text would find one: a text or content description (Settings'
    profile picture), a caption recovered for a control with no name of its
    own (every Compose control on the first screen), and a bare resource id
    (the tagged buttons of the confirmation screen).
    """
    screen = ET.fromstring(recorded.text(screen_name))

    report = _run_cli(screen_mapper, ["screen_mapper.py"], screen, monkeypatch)
    names = _names_printed(report.stdout)
    assert names, report.stdout

    for name in names:
        run = _run_cli(navigator, ["navigator.py", "--wait-for", name], screen, monkeypatch)

        assert run.status == 0, f"{name!r}: {run.stdout.strip()} {run.stderr.strip()}"
        assert run.stdout.startswith(f"Found: text='{name}' after "), run.stdout
        assert run.adb.calls == [], f"waiting for {name!r} sent the device {run.adb.calls}"


def test_the_screen_a_tap_then_expect_prints_names_what_the_next_call_taps(recorded, monkeypatch):
    """screen_mapper -> a printed name -> ``--tap --expect`` -> a printed name -> ``--tap``.

    The middle command taps once, waits for a text of the screen the tap
    opens, and prints that screen. Nothing maps the second screen: its control
    names are read off what the command printed and each is handed to the
    next ``navigator`` call, whose tap has to land in the control that name
    belongs to -- by the rectangle this module derives from the recording.
    """
    checkout = ET.fromstring(recorded.text(CHECKOUT))
    confirmation = ET.fromstring(recorded.text(CONFIRMATION))

    report = _run_cli(screen_mapper, ["screen_mapper.py"], checkout, monkeypatch)
    assert "place_order_button" in _names_printed(report.stdout), report.stdout
    button = "place_order_button"

    acted = _run_cli(
        navigator,
        ["navigator.py", "--find-text", button, "--tap", "--expect", "Order placed"],
        checkout,
        monkeypatch,
        following=(confirmation,),
    )

    assert acted.status == 0, f"{acted.stdout.strip()} {acted.stderr.strip()}"
    (tap,) = acted.adb.shell_inputs("tap")
    assert _inside(_expected_rect(checkout, button), int(tap[2]), int(tap[3])), tap
    _before, header, summary = acted.stdout.partition("Screen: ")
    assert header, f"no screen was printed after the tap:\n{acted.stdout}"
    names = _names_printed(header + summary)
    assert set(names) == {"open_settings_button", "back_to_catalog_button"}, acted.stdout

    for name in names:
        run = _run_cli(
            navigator, ["navigator.py", "--find-text", name, "--tap"], confirmation, monkeypatch
        )
        taps = run.adb.shell_inputs("tap")

        assert run.status == 0, f"{name!r}: {run.stdout.strip()} {run.stderr.strip()}"
        assert len(taps) == 1, f"{name!r} produced {len(taps)} taps"
        assert _inside(_expected_rect(confirmation, name), int(taps[0][2]), int(taps[0][3]))


# ---------------------------------------------------------------------------
# The second handoff: a printed build id opens that build's errors.
# ---------------------------------------------------------------------------

# The shape SKILL.md shows for an id. Read off the build's printed summary line,
# never off its --json: the loop section tells the agent to pass back what was
# printed.
_BUILD_ID = re.compile(r"build-\d{8}-\d{6}-[0-9a-f]{8}")

# K2's own error line in the recording: `e: file:///...Broken.kt:5:13 <message>`.
_KOTLIN_ERROR = re.compile(r"^e: \S+ (.+)$", re.MULTILINE)


def test_a_printed_build_id_opens_that_builds_errors(tmp_path, recorded_gradle):
    """SKILL.md's second handoff: build, then pass the printed id to --get-errors.

    The build is a recorded Kotlin compile failure answered by a stub gradlew;
    the skill script runs as a subprocess with nothing else on PATH. The id is
    parsed from the text the build printed and fed to the second command, and
    the compiler's message expected there is read from the recording, so
    nothing comes from this test's own idea of the output.
    """
    recording = recorded_gradle("gradle_kotlin_compile_error")
    (message,) = _KOTLIN_ERROR.findall(recording)
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()
    project = tmp_path / "proj"
    project.mkdir()
    chain.install(
        "gradlew", [Rule(("assembleDebug",), stdout=recording, exit=1)], directory=project
    )

    build = chain.run("build_and_test.py", "--project", str(project))

    assert build.returncode == 1, build.stdout + build.stderr
    summary = build.stdout.splitlines()[0]
    assert summary.startswith("Build: FAILED"), build.stdout
    (build_id,) = _BUILD_ID.findall(summary)

    errors = chain.run("build_and_test.py", "--get-errors", build_id)

    assert errors.returncode == 0, errors.stdout + errors.stderr
    assert message in errors.stdout, errors.stdout
    assert len(chain.calls("gradlew")) == 1, "reading a build's errors ran the build again"


def test_a_crashed_runs_printed_next_step_opens_the_crash(tmp_path):
    """The run's handoff: --run crashes, and the id its Next line prints shows the crash.

    The run is the recorded crash-on-launch over the running scaffold (API 35:
    build, install, the launch with -S, its window), answered by the fake
    toolchain. The id and the command are read from the text the run printed;
    the exception and the pid expected from the second command are read from
    the recording, so nothing comes from this test's own idea of the output.
    """
    runs = run_tests
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()
    project = runs._project(chain, tmp_path)
    entry = runs._device(chain, "emulator-api35", *runs.CRASH)
    (pid,) = entry["started_pids"][runs.PACKAGE]
    fatal = runs._fatal("emulator-api35", runs.CRASH[1])
    thrown = next(line for line in fatal.message.splitlines() if line.startswith("java."))

    run = chain.run(
        "build_and_test.py",
        "--project",
        str(project),
        "--module",
        ":app",
        "--run",
        "--activity",
        ".CrashOnLaunchActivity",
        "--observe",
        "3",
        timeout=120,
    )

    assert run.returncode == 1, run.stdout + run.stderr
    summary, *_, next_step = run.stdout.splitlines()
    assert summary.startswith("Run: CRASHED at observe"), run.stdout
    (build_id,) = _BUILD_ID.findall(summary)
    printed = printed_command(next_step, "build_and_test.py")
    assert printed == ["--get-errors", build_id], next_step

    errors = chain.run("build_and_test.py", "--get-errors", printed[1])

    assert errors.returncode == 0, errors.stdout + errors.stderr
    assert thrown in errors.stdout, errors.stdout
    assert f"pid {pid}" in errors.stdout, errors.stdout
    assert len(chain.calls("gradlew")) == 1, "reading the run's errors ran the build again"
    assert len([call for call in chain.calls("adb") if "install" in call]) == 1


@pytest.mark.parametrize(
    "spelling",
    ["proj/gradlew/..", "proj" + "/." * 2100],
    ids=["a file before ..", "longer than PATH_MAX"],
)
def test_a_project_spelling_the_file_system_cannot_open_is_refused_before_gradle(
    spelling, tmp_path
):
    """Each folds to `proj`, and neither reaches it as spelled: no directory is named.

    `gradlew` is a file, and `/.` repeated past PATH_MAX is too long to open.
    Resolving the path folds the first and `Path` drops the second, so the
    spelling itself is asked; both are refused, and gradlew never runs.
    """
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()
    project = tmp_path / "proj"
    project.mkdir()
    chain.install("gradlew", [], directory=project)

    build = chain.run("build_and_test.py", "--project", spelling, cwd=tmp_path)

    assert build.returncode == 1, build.stdout + build.stderr
    assert f"Project directory not found: {spelling[:20]}" in build.stderr, build.stderr[:300]
    assert chain.calls("gradlew") == []


# How SKILL.md teaches the build: `--project .`, run from the project. Every
# test before this one passed an absolute path, and `.` failed before Gradle
# started: the wrapper was run as `gradlew`, by PATH lookup, with the working
# directory already the project (and a relative `proj` as `proj/proj/gradlew`).
_PROJECT_SPELLINGS = ["dot", "relative", "absolute", "through a link"]


@pytest.mark.parametrize("spelling", _PROJECT_SPELLINGS)
def test_the_project_spellings_an_agent_types_all_build(tmp_path, recorded_gradle, spelling):
    """`--project .`, a relative path, an absolute one and one through a link all reach gradlew.

    The stub wrapper replays a recorded successful build. What is asserted is
    what an agent sees -- exit 0 and the success line -- and that the wrapper
    was given the project as one absolute directory, the one the agent named.
    """
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()
    project = tmp_path / "proj"
    project.mkdir()
    chain.install(
        "gradlew",
        [Rule(("assembleDebug",), stdout=recorded_gradle("assemble_debug"))],
        directory=project,
    )
    (tmp_path / "link").symlink_to(project, target_is_directory=True)
    argument, cwd = {
        "dot": (".", project),
        "relative": ("proj", tmp_path),
        "absolute": (str(project), tmp_path / "toolchain"),
        "through a link": ("link", tmp_path),
    }[spelling]

    build = chain.run("build_and_test.py", "--project", argument, cwd=cwd)

    assert build.returncode == 0, build.stdout + build.stderr
    assert build.stdout.startswith("Build: SUCCESS"), build.stdout
    (call,) = chain.calls("gradlew")
    given = Path(call[call.index("-p") + 1])
    assert given.is_absolute(), call
    assert given.samefile(project), call


def test_an_id_no_build_printed_opens_nothing(tmp_path):
    """The control for the test above: --get-errors answers for a real id only."""
    chain = FakeToolchain(tmp_path / "toolchain")
    chain.assert_isolated()

    errors = chain.run("build_and_test.py", "--get-errors", "build-20251028-143052-1a2b3c4d")

    assert errors.returncode == 1, errors.stdout + errors.stderr
    assert "Errors (" not in errors.stdout
