#!/usr/bin/env python3
"""What changed on one app's screen between two hierarchy dumps.

Read from the raw dictionary hierarchy (:func:`common.hierarchy.element_to_dict`:
every value a string under ``node["attributes"]``), not from screen_mapper's
analysis, which keeps neither a node's identity nor its ``checked`` and
``selected``. Only the nodes of one package are compared, and of those only
the *controls*: a node with text, a description, a checkbox's state or a
resource id of the app's own. The window's frame (``android:id/content``, the
bar backgrounds API 33 adds) carries the app's package and nothing else, so
it is not one.

How two controls are matched:

- **By resource id**, where the app gave one: certain while each id names one
  control on each screen. An id that names several is matched in order and
  marked uncertain, with both counts said; what is left over is added or
  removed.
- **By structure** otherwise: the class and the chain of ``index`` attributes
  from the root. Always uncertain, because a control added above it moves
  what follows. A resource id is never matched with a structural place, even
  one it spells.

Every control of both screens is matched; the bound, :data:`MAX_CONTROLS`, is
on what is listed. When a list is cut, the matched controls that changed are
kept before the rest; what is listed stays in the first screen's order, and
what is past the bound is counted.

What is compared: the text, ``checked`` and ``selected``. A boolean is read
from the literal ``"true"`` or ``"false"`` and is None otherwise. A password
field's text and description (``password="true"`` on either screen) are never
kept: only whether the text changed. A password field is a control even when
empty, so a field that comes back empty as one is matched, not listed removed
with the text it had. A password field on either screen withholds, on both,
every control that shares its class or its id: which control is which is a
guess, and an id, a class or a place can change between the two.

The difference says what a dump shows. It is not a verdict on the app's
state: what is off screen, not exposed to accessibility, or kept somewhere no
control shows, is not in it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

# Entries listed per list (matched, added, removed); beyond this they are counted.
MAX_CONTROLS = 400

_FRAMEWORK_ID = "android:id/"
_COMPARED = ("text", "checked", "selected")


def _flag(value: str | None) -> bool | None:
    return {"true": True, "false": False}.get(value or "")


@dataclass(frozen=True)
class Control:
    """One control as one dump shows it.

    Attributes:
        resource_id: The app's own resource id, or None.
        class_name: The node's class.
        path: The chain of ``index`` attributes from the root, ``/``-joined.
        text: The text, or None when withheld.
        withheld: Whether the control is a password field (its text and description dropped).
        description: The content description, or None when withheld.
        checked: ``checked``, or None when it is neither literal.
        selected: ``selected``, or None when it is neither literal.
        dumped_id: The ``resource-id`` as dumped, framework ids included (``""``
            when none): what the password rule ties controls by. Matching uses
            ``resource_id`` alone.
    """

    resource_id: str | None
    class_name: str
    path: str
    text: str | None
    withheld: bool
    description: str | None
    checked: bool | None
    selected: bool | None
    _digest: str = field(default="", repr=False, compare=False)
    dumped_id: str = field(default="", repr=False, compare=False)

    @property
    def key(self) -> str:
        """The resource id, or ``class@path`` for a control without one: for printing."""
        return self.resource_id or f"{self.class_name}@{self.path}"

    @property
    def group(self) -> tuple[str, ...]:
        """What it is matched by; a resource id and a structural place never compare equal."""
        if self.resource_id is not None:
            return ("resource-id", self.resource_id)
        return ("structure", self.class_name, self.path)

    def withhold(self) -> Control:
        """This control with its text and description dropped."""
        return Control(
            self.resource_id,
            self.class_name,
            self.path,
            None,
            True,
            None,
            self.checked,
            self.selected,
            self._digest,
            self.dumped_id,
        )

    def to_json(self) -> dict:
        return {
            "key": self.key,
            "resource_id": self.resource_id,
            "class": self.class_name,
            "text": self.text,
            "withheld": self.withheld,
            "description": self.description,
            "checked": self.checked,
            "selected": self.selected,
        }


def _walk(node: Mapping, path: tuple[str, ...]) -> Iterator[tuple[Mapping, tuple[str, ...]]]:
    for child in node.get("children", ()):
        here = (*path, child.get("attributes", {}).get("index", "?"))
        yield child, here
        yield from _walk(child, here)


def _is_control(attributes: Mapping[str, str]) -> bool:
    resource_id = attributes.get("resource-id", "")
    return bool(
        attributes.get("text")
        or attributes.get("password") == "true"
        or attributes.get("content-desc")
        or attributes.get("checkable") == "true"
        or (resource_id and not resource_id.startswith(_FRAMEWORK_ID))
    )


def _all_controls(hierarchy: Mapping, package: str) -> list[Control]:
    found = []
    for node, path in _walk(hierarchy, ()):
        attributes = node.get("attributes", {})
        if attributes.get("package") != package or not _is_control(attributes):
            continue
        resource_id = attributes.get("resource-id", "")
        text = attributes.get("text", "")
        control = Control(
            resource_id if resource_id and not resource_id.startswith(_FRAMEWORK_ID) else None,
            attributes.get("class", ""),
            "/".join(path),
            text,
            False,
            attributes.get("content-desc", ""),
            _flag(attributes.get("checked")),
            _flag(attributes.get("selected")),
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
            resource_id,
        )
        found.append(control.withhold() if attributes.get("password") == "true" else control)
    return found


def controls(hierarchy: Mapping, package: str) -> list[Control]:
    """``package``'s controls in document order, at most :data:`MAX_CONTROLS`."""
    return _all_controls(hierarchy, package)[:MAX_CONTROLS]


@dataclass(frozen=True)
class Matched:
    """One control found on both screens.

    Attributes:
        before: As the first dump shows it.
        after: As the second dump shows it.
        match: ``resource-id``, ``resource-id, N before and M after`` or ``structure``.
        uncertain: Whether the match could pair the wrong two controls.
        changed: The compared fields that differ, in the order text, checked, selected.
    """

    before: Control
    after: Control
    match: str
    uncertain: bool
    changed: tuple[str, ...]

    @property
    def key(self) -> str:
        return self.before.key

    @property
    def resource_id(self) -> str | None:
        return self.before.resource_id

    def to_json(self) -> dict:
        return {
            "key": self.key,
            "match": self.match,
            "uncertain": self.uncertain,
            "changed": list(self.changed),
            "before": self.before.to_json(),
            "after": self.after.to_json(),
        }


def _pair(before: Control, after: Control, match: str, uncertain: bool) -> Matched:
    # A password on either side was withheld on both before pairing (compare).
    changed = []
    if before._digest != after._digest:
        changed.append("text")
    if before.checked != after.checked:
        changed.append("checked")
    if before.selected != after.selected:
        changed.append("selected")
    return Matched(before, after, match, uncertain, tuple(changed))


@dataclass(frozen=True)
class ScreenDifference:
    """Every control matched, added or removed between two dumps, listed up to a bound.

    Attributes:
        matched: Controls on both screens, in the first screen's order; at most
            :data:`MAX_CONTROLS`, changed ones picked first when the list is cut.
        added: Controls only the second screen shows, at most the bound.
        removed: Controls only the first screen shows, at most the bound.
        truncated: Per list, the entries past the bound, not listed.
        counts: Every one counted, listed or not: ``matched``, ``changed``,
            ``added``, ``removed``, ``structure`` (matched by structure) and
            ``shared`` (matched by an id several controls share).
    """

    matched: tuple[Matched, ...]
    added: tuple[Control, ...]
    removed: tuple[Control, ...]
    truncated: dict[str, int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def changes(self) -> tuple[Matched, ...]:
        """The listed matched controls whose text, ``checked`` or ``selected`` differ."""
        return tuple(matched for matched in self.matched if matched.changed)

    def to_json(self) -> dict:
        return {
            "matched": [matched.to_json() for matched in self.matched],
            "changed": self.counts.get("changed", 0),
            "added": [control.to_json() for control in self.added],
            "removed": [control.to_json() for control in self.removed],
            "uncertain": self.counts.get("structure", 0) + self.counts.get("shared", 0),
            "counts": {name: self.counts.get(name, 0) for name in ("matched", "added", "removed")},
            "truncated": dict(self.truncated),
        }


def _grouped(found: list[Control]) -> dict[tuple[str, ...], list[Control]]:
    groups: dict[tuple[str, ...], list[Control]] = {}
    for control in found:
        groups.setdefault(control.group, []).append(control)
    return groups


def _bounded(matched: list[Matched], added: list[Control], removed: list[Control]):
    """The difference with each list cut at the bound: changed ones picked first, order kept."""
    limit = MAX_CONTROLS
    counts = {
        "matched": len(matched),
        "changed": sum(1 for m in matched if m.changed),
        "added": len(added),
        "removed": len(removed),
        "structure": sum(1 for m in matched if m.match == "structure"),
        "shared": sum(1 for m in matched if m.uncertain and m.match != "structure"),
    }
    order = sorted(range(len(matched)), key=lambda number: not matched[number].changed)
    listed = [matched[number] for number in sorted(order[:limit])]
    truncated = {
        name: len(every) - limit
        for name, every in (("matched", matched), ("added", added), ("removed", removed))
        if len(every) > limit
    }
    return ScreenDifference(
        tuple(listed), tuple(added[:limit]), tuple(removed[:limit]), truncated, counts
    )


def _secret(control: Control, classes: set[str], ids: set[str]) -> bool:
    return control.class_name in classes or control.dumped_id in ids


def compare(before: Mapping, after: Mapping, package: str) -> ScreenDifference:
    """Match every one of ``package``'s controls on two dumps and say what changed."""
    first, second = _all_controls(before, package), _all_controls(after, package)
    # Which control is which is a guess: an id can change, a place moves when a
    # control is put before it. A password field on either screen withholds,
    # on both, every control that could be taken for it: each one sharing its
    # class (all a place is matched by, and what an id that changed leaves)
    # and each one sharing its id (what a class that changed leaves) -- the id
    # as dumped: a framework id is not matched by, but still names both halves.
    passwords = [c for c in (*first, *second) if c.withheld]
    classes = {c.class_name for c in passwords}
    ids = {c.dumped_id for c in passwords if c.dumped_id}
    first = [c.withhold() if _secret(c, classes, ids) else c for c in first]
    second = [c.withhold() if _secret(c, classes, ids) else c for c in second]
    earlier, later = _grouped(first), _grouped(second)
    place = {
        id(control): number for group in earlier.values() for number, control in enumerate(group)
    }
    matched: list[Matched] = []
    removed: list[Control] = []
    paired: set[int] = set()
    for control in first:
        group, others = earlier[control.group], later.get(control.group, [])
        number = place[id(control)]
        if number >= len(others):
            removed.append(control)
            continue
        counts = (len(group), len(others))
        if control.resource_id is None:
            match, uncertain = "structure", True
        elif counts == (1, 1):
            match, uncertain = "resource-id", False
        else:
            match, uncertain = f"resource-id, {counts[0]} before and {counts[1]} after", True
        matched.append(_pair(control, others[number], match, uncertain))
        paired.add(id(others[number]))
    added = [control for control in second if id(control) not in paired]
    return _bounded(matched, added, removed)


def shows_package(hierarchy: Mapping, package: str) -> bool:
    """Whether any node of the dump is ``package``'s."""
    return any(
        node.get("attributes", {}).get("package") == package for node, _ in _walk(hierarchy, ())
    )


__all__ = [
    "MAX_CONTROLS",
    "Control",
    "Matched",
    "ScreenDifference",
    "compare",
    "controls",
    "shows_package",
]
