"""The difference between two screens of one app, read off recorded dumps.

`lifecycle.py --process-death` compares the state screen before the kill with
the one after the return. The recordings (``lifecycle_state_screen_*``, both
API levels) hold the answer the feature exists to give: the field held by
``remember`` comes back empty, the one held by ``rememberSaveable`` keeps its
text, the checkbox held by ``remember`` comes back unticked. Every other case
here is one of those dumps with one node changed in the test.
"""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET

import pytest
from conftest import RECORDED_ROOT, RecordedFixtures

from common import screen_diff
from common.hierarchy import element_to_dict

PROFILES = ("emulator-api35", "emulator-api33")
PACKAGE = "com.example.composefixture"
REMEMBER, SAVEABLE, CHECKBOX = (
    "state_remember_field",
    "state_saveable_field",
    "state_remember_checkbox",
)
BEFORE = "lifecycle_state_screen_before"
RETURNS = [
    "lifecycle_state_screen_after_launcher_return",
    "lifecycle_state_screen_after_recents_return",
]


def _root(profile: str, name: str) -> ET.Element:
    return ET.fromstring(RecordedFixtures(RECORDED_ROOT / profile).text(name))


def _tree(root: ET.Element) -> dict:
    return element_to_dict(root)


def _node(root: ET.Element, resource_id: str) -> ET.Element:
    (node,) = [n for n in root.iter("node") if n.get("resource-id") == resource_id]
    return node


def _diff(before: ET.Element, after: ET.Element) -> screen_diff.ScreenDifference:
    return screen_diff.compare(_tree(before), _tree(after), PACKAGE)


def _by_key(difference: screen_diff.ScreenDifference) -> dict[str, screen_diff.Matched]:
    return {matched.key: matched for matched in difference.matched}


@pytest.mark.parametrize("after", RETURNS)
@pytest.mark.parametrize("profile", PROFILES)
def test_process_death_empties_what_remember_held_and_keeps_what_was_saved(profile, after):
    difference = _diff(_root(profile, BEFORE), _root(profile, after))
    by_key = _by_key(difference)

    assert {m.key: m.changed for m in difference.changes} == {
        REMEMBER: ("text",),
        CHECKBOX: ("checked",),
    }
    assert (by_key[REMEMBER].before.text, by_key[REMEMBER].after.text) == ("remembered", "")
    assert (by_key[CHECKBOX].before.checked, by_key[CHECKBOX].after.checked) == (True, False)
    assert by_key[SAVEABLE].changed == ()
    assert by_key[SAVEABLE].before.text == by_key[SAVEABLE].after.text == "saved"
    assert (difference.added, difference.removed) == ((), ())


@pytest.mark.parametrize("profile", PROFILES)
def test_a_control_with_its_own_id_is_matched_by_it_and_the_rest_by_structure(profile):
    difference = _diff(_root(profile, BEFORE), _root(profile, RETURNS[0]))
    by_key = _by_key(difference)

    for resource_id in ("state_title", REMEMBER, SAVEABLE, CHECKBOX):
        assert by_key[resource_id].match == "resource-id"
        assert not by_key[resource_id].uncertain
    labels = [m for m in difference.matched if m.resource_id is None]
    assert {m.before.text for m in labels} == {
        "Held by remember",
        "Held by rememberSaveable",
        "Ticked, held by remember",
    }
    assert all(m.match == "structure" and m.uncertain for m in labels)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_window_s_own_frame_is_not_a_control(profile):
    """``android:id/content`` and API 33's bar backgrounds carry the app's package, nothing else."""
    root = _root(profile, RETURNS[0])
    assert any(n.get("resource-id") == "android:id/content" for n in root.iter("node"))

    controls = screen_diff.controls(_tree(root), PACKAGE)

    assert not [c for c in controls if (c.resource_id or "").startswith("android:id/")]
    assert len(controls) == 7


@pytest.mark.parametrize("profile", PROFILES)
def test_a_screen_against_itself_matches_every_control_and_changes_none(profile):
    root = _root(profile, BEFORE)

    difference = _diff(root, root)

    assert len(difference.matched) == 7
    assert difference.changes == ()


def test_another_package_s_nodes_are_not_compared():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for node in after.iter("node"):
        if node.get("resource-id") == REMEMBER:
            node.set("package", "com.example.other")

    difference = _diff(before, after)

    assert [c.key for c in difference.removed] == [REMEMBER]
    assert difference.added == ()


def test_a_password_field_s_text_is_withheld_but_its_change_is_said():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for root in (before, after):
        _node(root, REMEMBER).set("password", "true")

    difference = _diff(before, after)
    field = _by_key(difference)[REMEMBER]
    shown = difference.to_json()

    assert field.changed == ("text",)
    assert (field.before.text, field.after.text) == (None, None)
    assert field.before.withheld and field.after.withheld
    assert "remembered" not in repr(difference)
    assert "remembered" not in str(shown)


def test_a_password_field_s_description_is_withheld_with_its_text():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for root in (before, after):
        field = _node(root, REMEMBER)
        field.set("password", "true")
        field.set("content-desc", field.get("text"))
    added = copy.deepcopy(_node(before, REMEMBER))
    added.set("resource-id", "state_added_password")
    for child in list(added):
        added.remove(child)
    next(p for p in after.iter() if _node(after, REMEMBER) in list(p)).append(added)

    difference = _diff(before, after)
    field = _by_key(difference)[REMEMBER]

    assert (field.before.description, field.after.description) == (None, None)
    assert [(c.key, c.text, c.description) for c in difference.added] == [
        ("state_added_password", None, None)
    ]
    assert "remembered" not in str(difference.to_json())


def test_a_password_field_withholds_every_text_of_the_id_it_shares():
    """Pairs within an id two controls share are a guess: one may be the other's password."""
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    field = _node(after, REMEMBER)
    parent = next(n for n in after.iter("node") if field in list(n))
    twin = copy.deepcopy(field)
    for child in list(twin):
        twin.remove(child)
    twin.set("text", "")
    parent.insert(list(parent).index(field), twin)
    field.set("password", "true")
    field.set("text", "")

    difference = _diff(before, after)
    shown = str(difference.to_json())

    assert "remembered" not in shown, shown
    shared = [m for m in difference.matched if m.key == REMEMBER]
    assert shared and all(m.before.withheld and m.after.withheld for m in shared)


def test_a_password_field_without_an_id_withholds_every_control_of_its_class():
    """Without an id, a place is a guess too: a control put before it moves every place."""
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for root in (before, after):
        _node(root, REMEMBER).set("resource-id", "")
    field = next(
        n
        for n in after.iter("node")
        if n.get("class", "").endswith("EditText") and n.get("text") == ""
    )
    parent = next(n for n in after.iter("node") if field in list(n))
    twin = copy.deepcopy(field)
    for child in list(twin):
        twin.remove(child)
    twin.set("text", "typed")
    parent.insert(list(parent).index(field), twin)
    for number, child in enumerate(parent):
        child.set("index", str(number))
    field.set("password", "true")

    shown = str(_diff(before, after).to_json())

    assert "remembered" not in shown, shown


def test_a_field_that_comes_back_as_an_empty_password_field_is_matched_and_withheld():
    """Empty, it would be no control at all, and its text before would be listed as removed."""
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for root in (before, after):
        _node(root, REMEMBER).set("resource-id", "")
    field = next(
        n
        for n in after.iter("node")
        if n.get("class", "").endswith("EditText") and n.get("text") == ""
    )
    field.set("password", "true")

    difference = _diff(before, after)

    assert "remembered" not in str(difference.to_json())
    assert not [c for c in difference.removed if c.class_name.endswith("EditText")]


def _every_control(difference: screen_diff.ScreenDifference) -> list[screen_diff.Control]:
    """Each control the difference lists, from both screens."""
    return [
        *(c for m in difference.matched for c in (m.before, m.after)),
        *difference.added,
        *difference.removed,
    ]


def _withheld_on_both_screens(difference, class_name: str) -> None:
    of_class = [c for c in _every_control(difference) if c.class_name == class_name]
    assert len(of_class) >= 4, of_class
    for control in of_class:
        assert control.withheld and (control.text, control.description) == (None, None), control


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_field_that_is_a_password_field_on_one_screen_withholds_both_texts(side):
    screens = {
        "before": _root("emulator-api35", BEFORE),
        "after": _root("emulator-api35", RETURNS[0]),
    }
    _node(screens[side], SAVEABLE).set("password", "true")

    difference = _diff(screens["before"], screens["after"])
    field = _by_key(difference)[SAVEABLE]

    assert (field.before.text, field.after.text) == (None, None)
    assert field.changed == ()
    assert "saved" not in str(difference.to_json())
    _withheld_on_both_screens(difference, _node(screens[side], SAVEABLE).get("class"))


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_password_field_whose_id_changed_withholds_the_field_it_was(side):
    """Matched by id or not, the other screen's field of its class may be the same one."""
    screens = {
        "before": _root("emulator-api35", BEFORE),
        "after": _root("emulator-api35", RETURNS[0]),
    }
    field = _node(screens[side], SAVEABLE)
    field.set("resource-id", SAVEABLE + "_secret")
    field.set("password", "true")

    title = _node(screens["before"], "state_title").get("text")
    assert title

    difference = _diff(screens["before"], screens["after"])
    shown = str(difference.to_json())

    assert "saved" not in shown, shown
    assert title in shown, "a password withholds its own class, not every control"
    _withheld_on_both_screens(difference, field.get("class"))


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("resource_id", [SAVEABLE, REMEMBER])
def test_a_password_field_whose_class_changed_withholds_the_control_its_id_names(side, resource_id):
    """An id pairs two controls of different classes: the other is the password's too."""
    screens = {
        "before": _root("emulator-api35", BEFORE),
        "after": _root("emulator-api35", RETURNS[0]),
    }
    other = "after" if side == "before" else "before"
    _node(screens[side], resource_id).set("password", "true")
    _node(screens[other], resource_id).set("class", "android.widget.TextView")
    secret = {_node(screens[s], resource_id).get("text") for s in screens} - {""}
    assert secret

    difference = _diff(screens["before"], screens["after"])
    shown = str(difference.to_json())

    for text in secret:
        assert repr(text) not in shown, (text, shown)
    field = _by_key(difference)[resource_id]
    assert field.before.withheld and field.after.withheld


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_password_field_with_a_framework_id_withholds_the_control_that_id_names(side):
    """``android:id/...`` is not matched by, but it still names the password's other half.

    A preference dialog's field is ``android:id/edit``: with the class changed
    on the other screen, the id is all that ties the two, and it is not the
    app's own, so nothing pairs them and each is listed on its own.
    """
    screens = {
        "before": _root("emulator-api35", BEFORE),
        "after": _root("emulator-api35", RETURNS[0]),
    }
    other = "after" if side == "before" else "before"
    for screen in screens.values():
        _node(screen, SAVEABLE).set("resource-id", "android:id/edit")
    nodes = {
        name: [n for n in screen.iter("node") if n.get("resource-id") == "android:id/edit"]
        for name, screen in screens.items()
    }
    assert all(len(found) == 1 for found in nodes.values())
    nodes[side][0].set("password", "true")
    nodes[other][0].set("class", "android.widget.TextView")
    secret = {found[0].get("text") for found in nodes.values()} - {""}
    assert secret

    difference = _diff(screens["before"], screens["after"])
    shown = str(difference.to_json())

    for text in secret:
        assert repr(text) not in shown, (text, shown)
    listed = [c for c in _every_control(difference) if c.class_name == "android.widget.TextView"]
    assert [c.withheld for c in listed if c.path == _path(screens[other], nodes[other][0])] == [
        True
    ]


def _path(root: ET.Element, target: ET.Element) -> str:
    """``target``'s chain of ``index`` attributes from under ``root``, as a control's path."""

    def walk(node: ET.Element, path: tuple[str, ...]):
        for child in node:
            here = (*path, child.get("index", "?"))
            if child is target:
                return here
            found = walk(child, here)
            if found is not None:
                return found
        return None

    found = walk(root, ())
    assert found is not None
    return "/".join(found)


def test_a_duplicated_id_is_matched_in_order_counted_and_marked_uncertain():
    """The copy is told apart by its state, so a pairing in the wrong order shows."""
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    box = _node(after, CHECKBOX)
    assert box.get("checked") == "false"
    parent = next(p for p in after.iter() if box in list(p))
    twin = copy.deepcopy(box)
    twin.set("checked", "true")
    parent.append(twin)

    difference = _diff(before, after)
    matched = [m for m in difference.matched if m.resource_id == CHECKBOX]

    assert len(matched) == 1 and matched[0].uncertain
    assert matched[0].match == "resource-id, 1 before and 2 after"
    assert (matched[0].before.checked, matched[0].after.checked) == (True, False)
    assert [(c.resource_id, c.checked) for c in difference.added] == [(CHECKBOX, True)]


def test_a_control_gone_after_the_return_is_listed_as_removed():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    field = _node(after, SAVEABLE)
    parent = next(p for p in after.iter() if field in list(p))
    parent.remove(field)

    difference = _diff(before, after)

    assert SAVEABLE in [c.key for c in difference.removed]
    assert SAVEABLE not in _by_key(difference)


def test_selected_is_compared():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    _node(after, "state_title").set("selected", "true")

    title = _by_key(_diff(before, after))["state_title"]

    assert title.changed == ("selected",)
    assert (title.before.selected, title.after.selected) == (False, True)


def test_a_boolean_that_is_not_true_or_false_is_not_read_as_either():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    _node(after, CHECKBOX).set("checked", "maybe")

    box = _by_key(_diff(before, after))[CHECKBOX]

    assert box.after.checked is None
    assert box.changed == ("checked",)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_json_lists_every_matched_control_with_both_values(profile):
    shown = _diff(_root(profile, BEFORE), _root(profile, RETURNS[0])).to_json()

    assert len(shown["matched"]) == 7
    by_key = {entry["key"]: entry for entry in shown["matched"]}
    assert by_key[SAVEABLE]["before"]["text"] == by_key[SAVEABLE]["after"]["text"] == "saved"
    assert by_key[SAVEABLE]["changed"] == []
    assert by_key[REMEMBER]["changed"] == ["text"]
    assert shown["changed"] == 2
    assert (shown["added"], shown["removed"]) == ([], [])
    assert shown["counts"] == {"matched": 7, "added": 0, "removed": 0}
    assert shown["truncated"] == {}


def test_a_screen_with_more_controls_than_the_bound_says_so():
    before = _root("emulator-api35", BEFORE)
    title = _node(before, "state_title")
    parent = next(p for p in before.iter() if title in list(p))
    for number in range(screen_diff.MAX_CONTROLS):
        extra = copy.deepcopy(title)
        extra.set("resource-id", f"extra_{number}")
        parent.append(extra)

    difference = _diff(before, before)

    assert len(difference.matched) == screen_diff.MAX_CONTROLS
    assert difference.truncated == {"matched": 7}
    assert difference.counts["matched"] == screen_diff.MAX_CONTROLS + 7


@pytest.fixture
def bound(monkeypatch):
    def set_to(limit: int) -> None:
        monkeypatch.setattr(screen_diff, "MAX_CONTROLS", limit)

    return set_to


def test_a_change_past_the_bound_is_kept_and_the_list_keeps_the_screen_s_order(bound):
    whole = [
        m.key
        for m in _diff(_root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])).matched
    ]
    bound(3)

    difference = _diff(_root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0]))
    shown = difference.to_json()
    listed = [m.key for m in difference.matched]

    assert len(listed) == 3
    assert {m.key for m in difference.changes} == {REMEMBER, CHECKBOX}
    assert listed == [whole[0], REMEMBER, CHECKBOX]
    assert whole[0] not in (REMEMBER, CHECKBOX)
    assert (shown["changed"], shown["counts"]["matched"]) == (2, 7)
    assert shown["truncated"] == {"matched": 4}


def test_an_id_repeated_past_the_bound_is_still_uncertain(bound):
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    for root in (before, after):
        box = _node(root, CHECKBOX)
        root.append(copy.deepcopy(box))
    bound(7)

    matched = [m for m in _diff(before, after).matched if m.resource_id == CHECKBOX]

    assert matched and all(m.uncertain for m in matched)
    assert matched[0].match == "resource-id, 2 before and 2 after"


def test_a_control_pushed_past_the_bound_is_not_removed(bound):
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    title = _node(after, "state_title")
    parent = next(p for p in after.iter() if title in list(p))
    inserted = copy.deepcopy(title)
    inserted.set("resource-id", "state_inserted")
    parent.insert(0, inserted)
    bound(7)

    difference = _diff(before, after)

    assert difference.removed == ()
    assert [c.key for c in difference.added] == ["state_inserted"]


def test_an_id_that_spells_a_structural_key_is_not_paired_with_that_control():
    before, after = _root("emulator-api35", BEFORE), _root("emulator-api35", RETURNS[0])
    plain = next(m for m in _diff(before, after).matched if m.resource_id is None)
    _node(after, REMEMBER).set("resource-id", plain.key)

    difference = _diff(before, after)
    same_key = [m for m in difference.matched if m.key == plain.key]

    assert [(m.before.resource_id, m.after.resource_id) for m in same_key] == [(None, None)]
    assert [c.resource_id for c in difference.added] == [plain.key]
    assert REMEMBER in [c.key for c in difference.removed]
