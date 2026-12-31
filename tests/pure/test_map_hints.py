"""Pure-tier tests for the local (LAN) map hints helper (map_hints)."""
from __future__ import annotations

import map_hints


def test_first_read_never_triggers():
    assert map_hints.changed_hints(None, {"cur_map_id": 1}) == frozenset()
    assert map_hints.changed_hints({"cur_map_id": 1}, None) == frozenset()


def test_changed_key_detected():
    prev = {
        "cur_map_id": 1,
        "map_num": 1,
        "cur_cleaning_path": "[]",
        "has_new_map": 0,
    }
    cur = dict(prev, cur_cleaning_path="[123]")
    assert map_hints.changed_hints(prev, cur) == frozenset({"cur_cleaning_path"})

    cur2 = dict(prev, has_new_map=1)
    assert map_hints.changed_hints(prev, cur2) == frozenset({"has_new_map"})


def test_unreadable_new_value_ignored():
    prev = {"cur_map_id": 1, "map_num": 2, "cur_cleaning_path": "x", "has_new_map": 0}
    # A key turning None (transient read error / -4001) must not count.
    cur = dict(prev, cur_map_id=None)
    assert map_hints.changed_hints(prev, cur) == frozenset()
    # Nor a key staying None.
    assert map_hints.changed_hints(
        {"cur_map_id": None}, {"cur_map_id": None}
    ) == frozenset()


def test_ijai_profiles_expose_hint_props():
    from xvac.spec.registry import get_profile

    for model in ("ijai.vacuum.v19", "ijai.vacuum.v17", "ijai.vacuum.v18", "ijai.vacuum.v3"):
        cap = get_profile(model).map
        assert cap is not None, model
        for field, siid, piid in (
            ("current_map_id", 10, 2),
            ("map_num", 10, 3),
            ("current_path", 10, 5),
            ("has_new_map", 10, 19),
        ):
            prop = getattr(cap, field)
            assert prop is not None, (model, field)
            assert (prop.siid, prop.piid) == (siid, piid), (model, field)
