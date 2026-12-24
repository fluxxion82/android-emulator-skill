#!/usr/bin/env python3
"""One way to capture the device's UI hierarchy.

Three implementations used to exist -- in ``device_utils``, ``screen_mapper``
and ``navigator`` -- each dumping to ``/sdcard/window_dump.xml`` and pulling to
its own fixed host path under ``/tmp``. Two concurrent invocations, or one run
against two devices, silently read each other's screen (defect R4); with
parallel agents that is the normal case. They also returned two different
shapes, so callers could not move between them.

Two things make this module the single implementation:

- **No files.** ``adb exec-out uiautomator dump /dev/tty`` returns the XML on
  stdout, so there is no path to collide on. The collision is removed rather
  than worked around with unique names.
- **``exec-out``, not ``shell``.** Over ``adb shell`` the device allocates a pty
  and uiautomator writes only its status line ("UI hierchary dumped to:
  /dev/tty" -- Android's typo, not ours); the XML never reaches the host. This
  was measured, and it is why the older implementations needed the file.

The dump also fails transiently while the screen is animating, with
``ERROR: could not get idle state``. Every script that reads the screen was
flaky because of it, so a bounded retry lives here instead of in each caller.

``navigator``'s waiter, which has a deadline of its own, uses
:func:`capture_hierarchy_within` instead: one dump, stopped ON THE DEVICE when
its time is up. Stopping it from the host -- which is what a subprocess timeout
does -- can leave the dump registered on the device for a moment, and the next
dump anyone asks for then answers ``Killed`` (recorded:
``uiautomator_dump_after_host_kill``; it depends on how far into the dump the
kill lands). The scroll search still bounds its dumps from the host.

Two questions every consumer of a dump asks -- *where is this node* and *can it
be operated* -- are answered here too, by :func:`parse_bounds` and
:func:`is_interactive`. They used to be answered three and two times
respectively, in navigator, screen_mapper and accessibility_audit, and the
copies disagreed: two of the three bounds grammars rejected the negative
coordinate a partially off-screen view reports and silently returned
``(0, 0, 0, 0)``, which is a tappable point at the top-left corner (C5/C7).
"""

from __future__ import annotations

import math
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping

from .adb_exec import AdbError, run_adb
from .env_config import env_int

# uiautomator waits for the UI to go idle before dumping, which on a busy screen
# takes considerably longer than an ordinary adb command.
CAPTURE_TIMEOUT = env_int("ANDROID_EMU_UI_DUMP_TIMEOUT", 60, min_value=5)

# Attempts, not retries: 1 means try once and do not retry.
CAPTURE_ATTEMPTS = env_int("ANDROID_EMU_UI_DUMP_ATTEMPTS", 3, min_value=1)

# Pause between attempts, long enough for a short animation to finish.
RETRY_DELAY_SECONDS = 0.5

_IDLE_ERROR = "could not get idle state"

# The other transient uiautomator failure, and the one that only showed up in
# CI: `ERROR: null root node returned by UiTestAutomationBridge.` It means no
# window was focused yet -- the app had been launched but had not drawn. A
# developer machine rarely produces it because the screen is already settled;
# a headless runner produces it readily. Retried for the same reason as the
# idle error: waiting a moment is the whole fix.
_NO_ROOT_ERROR = "null root node"

_TRANSIENT_ERRORS = (_IDLE_ERROR, _NO_ROOT_ERROR)

# The whole of what a dump prints when another UI automation session is already
# registered on the device: the process dies registering, and the shell reports
# that (recorded with a trailing space, at exit 0; logcat has "UiAutomationService
# ... already registered!"). Another dump still running does it, and so does one
# whose adb client was killed a moment ago, which is the case a retry fixes.
# Compared whole, not searched for: the word could appear in anything.
_BUSY_ANSWER = "Killed"

# How much longer than the device's own limit the host waits for the answer of
# a bounded dump. The device is meant to end it; the host's timeout is only for
# an adb that has stopped answering, and firing first would be the host kill
# this exists to avoid.
HOST_GRACE_SECONDS = 5

# `bounds="[left,top][right,bottom]"`, with SIGNED coordinates.
#
# Not because a negative bound was observed: on API 35 uiautomator clips every
# node's rectangle to the display, and eight recipes aimed at producing one
# (mid-fling dumps, a half-pulled shade, the task switcher mid-animation)
# returned min_left=0 and max_right=1080 every time. The grammar is signed
# because `accessibility_audit`'s already was, because older API levels are not
# known to clip, and because it costs nothing -- what matters is the other half:
# an unparseable value yields None instead of `(0, 0, 0, 0)`, which the two
# `\d+` grammars this replaces returned for anything they did not match. That is
# a rectangle whose centre is a real, tappable pixel (C5).
_BOUNDS_PATTERN = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# The properties by which uiautomator says an element can be OPERATED AT ALL --
# the eligibility question, used for enumeration. `focusable` is deliberately
# absent: focusable containers are everywhere, and including it reports the
# whole screen as interactive.
INTERACTIVE_ATTRIBUTES = ("clickable", "long-clickable", "checkable", "scrollable")

# The subset that answers a narrower question: can this element be operated by a
# TAP. `scrollable` is the difference, and it matters in one place -- resolving a
# caption to the control it names. A ScrollView or RecyclerView is legitimately
# interactive (an agent scrolls it), but it is not what any caption inside it
# describes, and treating it as one turns "tap the row labelled Battery" into a
# tap on the middle of the screen, reported as a success naming the row.
ACTION_ATTRIBUTES = ("clickable", "long-clickable", "checkable")


def _is_busy(payload: str) -> bool:
    """Whether the dump died because another UI automation session is registered."""
    return payload.strip() == _BUSY_ANSWER


def _is_transient(payload: str) -> bool:
    """Whether a failed dump is worth retrying."""
    lowered = payload.lower()
    return _is_busy(payload) or any(marker in lowered for marker in _TRANSIENT_ERRORS)


class HierarchyError(RuntimeError):
    """The UI hierarchy could not be captured or parsed.

    Subclasses RuntimeError so the CLI boundaries that already catch it keep
    working, as :class:`common.adb_exec.AdbError` does.
    """


class CaptureCutOff(HierarchyError):  # noqa: N818 -- an outcome a caller branches on
    """A bounded dump was stopped at its limit before it answered.

    Not a statement about the screen: nothing was read, because the time given
    was not enough. A caller with a deadline tells this apart from a dump that
    answered and was not a screen.
    """


def parse_bounds(value: str | None) -> tuple[int, int, int, int] | None:
    """Parse a uiautomator ``bounds`` string into ``(left, top, right, bottom)``.

    The one grammar. Signed (see :data:`_BOUNDS_PATTERN` for why that is
    precaution rather than observation), and returning None rather than a zero
    rectangle, because ``(0, 0, 0, 0)`` is indistinguishable from a real element
    in the corner: every caller that treated it as one issued ``input tap 0 0``.

    Args:
        value: The raw ``bounds`` attribute, e.g. ``"[0,142][1080,2361]"``.

    Returns:
        The four coordinates, or None when the value is absent or malformed.
        None means "unknown", and a caller that cannot act without coordinates
        must refuse rather than substitute any.

    The whole value must be a rectangle, not merely start with one:
    ``re.match`` accepted ``"[1,2][3,4]junk"`` and returned the numbers in
    front of the junk, which is a confident answer to a value nobody wrote.

    Example:
        >>> parse_bounds("[-12,50][200,150]")
        (-12, 50, 200, 150)
        >>> parse_bounds("not-bounds") is None
        True
    """
    match = _BOUNDS_PATTERN.fullmatch((value or "").strip())
    if match is None:
        return None
    left, top, right, bottom = (int(group) for group in match.groups())
    return (left, top, right, bottom)


def node_attributes(node: ET.Element | Mapping) -> Mapping[str, str]:
    """The raw attribute mapping of a hierarchy node, whatever shape it arrives in.

    Three shapes are in use across the skill and all three reach these
    predicates: the parsed ``ET.Element`` (navigator, screen_mapper), the
    documented dict shape ``{"tag", "attributes", "children"}`` that
    ``get_ui_hierarchy`` returns (accessibility_audit), and a bare attribute
    mapping. Normalising here is what lets one eligibility rule serve all of
    them.

    Args:
        node: An element, a hierarchy dict, or an attribute mapping.

    Returns:
        The node's attributes, with uiautomator's string values unchanged.
    """
    if isinstance(node, ET.Element):
        return node.attrib
    if isinstance(node, Mapping):
        attributes = node.get("attributes")
        return attributes if isinstance(attributes, Mapping) else node
    raise TypeError(f"not a hierarchy node: {type(node).__name__}")


def _operable(node: ET.Element | Mapping, properties: tuple[str, ...]) -> bool:
    """The one eligibility rule, asked about one set of properties.

    Both public predicates below are this function; they differ only in which
    properties count as operating the element. Keeping the enabled check and the
    rectangle check in a single place is the point -- they are the two conditions
    that were answered differently in three files (C7).

    Args:
        node: An element, a hierarchy dict, or an attribute mapping.
        properties: The attributes that count as "can be operated".

    Returns:
        True when the node is enabled, has a readable rectangle with positive
        area, and advertises at least one of ``properties``.
    """
    attributes = node_attributes(node)
    if attributes.get("enabled", "true") != "true":
        return False

    box = parse_bounds(attributes.get("bounds"))
    if box is None or box[2] <= box[0] or box[3] <= box[1]:
        return False

    return any(attributes.get(name, "false") == "true" for name in properties)


def is_actionable(node: ET.Element | Mapping) -> bool:
    """Whether this node can be operated BY A TAP.

    :func:`is_interactive` minus ``scrollable``. The distinction exists for one
    caller -- ``navigator._owning_control``, which turns a caption into the
    control that caption names. Scroll containers enclose most of a screen, so
    the first interactive ancestor of a passive label is very often a
    ScrollView or a RecyclerView; resolving to it sends the tap to the centre of
    the screen and reports it as a success naming the label. A container is
    something the agent acts on by scrolling, never something a caption inside
    it stands for.

    Args:
        node: An element, a hierarchy dict, or an attribute mapping.

    Returns:
        True when the node is enabled, has a usable rectangle, and advertises
        one of :data:`ACTION_ATTRIBUTES`.
    """
    return _operable(node, ACTION_ATTRIBUTES)


def is_interactive(node: ET.Element | Mapping) -> bool:
    """Whether an agent can operate this node.

    The one eligibility rule, and it is decided by PROPERTIES, not class names:
    Jetpack Compose renders its controls as plain ``android.view.View``, so a
    whitelist of widget classes matches almost nothing on a Compose screen
    (defect R11).

    Three conditions, all required:

    - ``enabled`` -- a disabled control does nothing when tapped.
    - a rectangle this skill can read, with positive area. uiautomator emits no
      visibility attribute, so a zero or negative area is the only signal that a
      flagged node cannot be touched; the recorded Settings dump ends with
      exactly such a row, ``[0,2401][1080,2361]``. A node whose bounds do not
      parse fails this too: "operable" means an agent can act on it, and nothing
      can act on a rectangle nobody can read. Treating a missing signal as
      permission is how an element with no usable position was offered as
      tappable in the first place.
    - at least one of :data:`INTERACTIVE_ATTRIBUTES`.

    This is the ELIGIBILITY question -- what gets enumerated, counted and listed
    -- and it includes ``scrollable``, because a list an agent can scroll is
    something an agent can act on. See :func:`is_actionable` for the narrower
    question a tap has to ask.

    Args:
        node: An element, a hierarchy dict, or an attribute mapping.

    Returns:
        True when the node is a control an agent can act on.
    """
    return _operable(node, INTERACTIVE_ATTRIBUTES)


def bare_resource_id(value: str | None) -> str | None:
    """The name half of a resource id: ``com.x:id/submit`` -> ``submit``.

    One rule, because two scripts print this name and an agent copies it from
    one into the other. navigator rendered the bare name while screen_mapper
    printed the qualified one, so a name the screen report showed was not a name
    the navigator answered to (C1).

    The bare form is the one that is chosen, for two reasons: it is what
    ``--find-id`` has always matched, and Compose's ``testTagsAsResourceId``
    already emits an unqualified tag, so the qualified form would have made the
    two toolkits print names of different shapes for the same thing.

    Args:
        value: A ``resource-id`` attribute, qualified or not.

    Returns:
        The name after the last ``/``, or None when there is no id.
    """
    if not value:
        return None
    return value.rsplit("/", maxsplit=1)[-1] or None


def _extract_xml(payload: str) -> str | None:
    """Pull the XML document out of uiautomator's stdout (the status line comes too)."""
    start = payload.find("<?xml")
    if start == -1:
        start = payload.find("<hierarchy")
    if start == -1:
        return None
    end = payload.rfind("</hierarchy>")
    if end == -1:
        return None
    return payload[start : end + len("</hierarchy>")]


def capture_hierarchy(
    serial: str | None = None,
    *,
    timeout: int | None = None,
    retries: int | None = None,
) -> ET.Element:
    """Capture the current screen's UI hierarchy.

    Args:
        serial: Device serial; the default device is used when None.
        timeout: Seconds to allow per attempt. Defaults to
            ``ANDROID_EMU_UI_DUMP_TIMEOUT`` (60).
        retries: Total attempts, not retries. Defaults to
            ``ANDROID_EMU_UI_DUMP_ATTEMPTS`` (3). A dump fails transiently while
            the screen is animating.

    Returns:
        The parsed ``<hierarchy>`` root element.

    Raises:
        HierarchyError: If no dump could be obtained or it could not be parsed.
        AdbError: For device-level failures, which carry their own remedy.

    Example:
        >>> root = capture_hierarchy("emulator-5554")
        >>> root.tag
        'hierarchy'
    """
    attempts = CAPTURE_ATTEMPTS if retries is None else max(1, retries)
    budget = CAPTURE_TIMEOUT if timeout is None else timeout

    # No `--display`: the parameter existed, was never passed by any caller, and
    # was never recorded against a device, so the one thing nobody could say was
    # whether it worked (C11). Deleted rather than left as an untested option.
    args: list[object] = ["uiautomator", "dump", "/dev/tty"]

    last_payload = ""
    made = 0
    for attempt in range(attempts):
        made = attempt + 1
        result = run_adb("exec-out", serial, *args, timeout=budget)
        last_payload = result.output

        document = _extract_xml(last_payload)
        if document is not None:
            try:
                return ET.fromstring(document)
            except ET.ParseError as exc:
                raise HierarchyError(
                    f"uiautomator returned a document that would not parse: {exc}"
                ) from exc

        # Only a failure that can pass by itself is worth retrying; anything
        # else will not fix itself and retrying just delays the error.
        if not _is_transient(last_payload):
            break
        if attempt < attempts - 1:
            time.sleep(RETRY_DELAY_SECONDS)

    raise _not_a_screen(last_payload, made)


def _not_a_screen(payload: str, attempts: int) -> HierarchyError:
    """The error for a dump that answered with something other than a hierarchy.

    Args:
        payload: What uiautomator printed.
        attempts: How many dumps were made before giving up.
    """
    tried = f"{attempts} attempt" + ("" if attempts == 1 else "s")
    lowered = payload.lower()
    if _NO_ROOT_ERROR in lowered:
        return HierarchyError(
            f"uiautomator found no focused window after {tried} "
            f'("null root node returned by UiTestAutomationBridge"). Nothing is '
            f"drawn yet, or the display is off: launch the app first, and check "
            f"`adb shell dumpsys window | grep mCurrentFocus`."
        )
    if _IDLE_ERROR in lowered:
        # Not "disable animations": on the recorded screen that fails this way
        # nothing animates -- a TextView's text changes ten times a second --
        # and with all three animation scales at 0 it fails the same (V10-A).
        return HierarchyError(
            f"uiautomator could not get an idle state after {tried}: the screen never "
            f"went a second without changing. Either it is still animating, which "
            f"passes, or its content keeps changing by itself (a timer, a counter, a "
            f"progress readout), which does not, and setting the animation scales to 0 "
            f"does not stop that. Wait and retry; a screen that never settles cannot be "
            f"dumped at all and has to be read from a screenshot."
        )
    if _is_busy(payload):
        return HierarchyError(
            f'uiautomator was killed as it started ("Killed") after {tried}: another UI '
            f"automation session is already registered on the device. A dump that is still "
            f"running holds it, so does one that was cut off a moment ago, and so does an "
            f"instrumented UI test; retry when that has finished."
        )
    if "<hierarchy" in payload or "<node" in payload:
        # A document that started holds what the screen holds, a password
        # field's text among it: how much arrived is said, none of it quoted.
        return HierarchyError(
            f"uiautomator's document ended before </hierarchy> after {tried} "
            f"({len(payload)} characters arrived): the dump was cut off. Retry; its "
            f"content is not shown."
        )
    return HierarchyError(f"No UI hierarchy in uiautomator output: {payload.strip()[:200]!r}")


def capture_hierarchy_within(serial: str | None, seconds: float) -> ET.Element:
    """Capture the screen with ONE dump that the device stops after ``seconds``.

    For a caller that has a deadline of its own and makes its own retries. The
    dump runs under the device's ``timeout`` (toybox; measured on API 33 and
    35), so when the time is up it is ended there and the next dump finds
    nothing in its way -- which is not true of a dump whose adb client the host
    killed (see the module docstring).

    Args:
        serial: Device serial; the default device is used when None.
        seconds: How long the dump may take. Given to the device in tenths of
            a second, rounded DOWN, so it does not run past what was asked --
            except that the least it is given is a tenth of a second.

    Returns:
        The parsed ``<hierarchy>`` root element.

    Raises:
        CaptureCutOff: The device stopped the dump at the limit. It answers
            with no output at all then, at exit 0.
        HierarchyError: The dump answered and was not a screen.
        AdbError: For device-level failures, which carry their own remedy.
            That includes :class:`common.adb_exec.AdbTimeoutError` when adb
            itself did not answer ``HOST_GRACE_SECONDS`` after the limit (the
            limit rounded up to a whole second first, so up to one more).
    """
    limit = max(math.floor(seconds * 10) / 10, 0.1)
    result = run_adb(
        "exec-out",
        serial,
        "timeout",
        f"{limit:.1f}",
        "uiautomator",
        "dump",
        "/dev/tty",
        timeout=math.ceil(limit) + HOST_GRACE_SECONDS,
    )
    payload = result.output

    document = _extract_xml(payload)
    if document is not None:
        try:
            return ET.fromstring(document)
        except ET.ParseError as exc:
            raise HierarchyError(
                f"uiautomator returned a document that would not parse: {exc}"
            ) from exc
    if not payload.strip():
        raise CaptureCutOff(
            f"uiautomator had not answered after {limit:.1f}s and was stopped on the device"
        )
    raise _not_a_screen(payload, 1)


def element_to_dict(element: ET.Element) -> dict:
    """Convert a hierarchy element to the documented dict shape.

    The contract, per AGENTS.md: ``{"tag": str, "attributes": {...}, "children":
    [...]}``, with every attribute value left as the string uiautomator emitted.
    Consumers parse their own types -- ``bounds`` is ``"[l,t][r,b]"``, booleans
    are ``"true"``/``"false"``.

    Args:
        element: A parsed hierarchy element.

    Returns:
        The nested dict form.
    """
    return {
        "tag": element.tag,
        "attributes": dict(element.attrib),
        "children": [element_to_dict(child) for child in element],
    }


def capture_hierarchy_dict(serial: str | None = None, **kwargs) -> dict:
    """Capture the hierarchy and return it in the documented dict shape.

    Args:
        serial: Device serial; the default device is used when None.
        **kwargs: Passed through to :func:`capture_hierarchy`.

    Returns:
        The hierarchy as nested dicts.
    """
    return element_to_dict(capture_hierarchy(serial, **kwargs))


__all__ = [
    "ACTION_ATTRIBUTES",
    "INTERACTIVE_ATTRIBUTES",
    "AdbError",
    "CaptureCutOff",
    "HierarchyError",
    "bare_resource_id",
    "capture_hierarchy",
    "capture_hierarchy_dict",
    "capture_hierarchy_within",
    "element_to_dict",
    "is_actionable",
    "is_interactive",
    "node_attributes",
    "parse_bounds",
]
