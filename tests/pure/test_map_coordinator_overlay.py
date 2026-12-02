"""Pure tests for the local ijai position/trail overlay on the served map.

Two user-visible bugs are pinned here:

* the dot stayed where the robot was mid-clean after it docked, because the
  cloud map cycle sleeps while docked and the served payload kept its old
  position (now the dot is parked on the charger pose);
* the cloud slot only carries a trail as of its last upload, which is often
  unreadable mid-clean, so the card showed a stale or missing path (now the
  trail comes from the robot's own ``siid 10 / piid 5``).

The coordinator itself imports Home Assistant, so the methods under test are
bound to a tiny stand-in object carrying only the attributes they touch.
"""
from __future__ import annotations

import os
import sys
from types import MethodType, ModuleType, SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
_PKG = os.path.join(_ROOT, "custom_components", "xiaomi_vac")


# The methods under test live on a class that imports Home Assistant at module
# load, so exercise them as functions instead: the logic is self-contained.
def _overlay_methods():
    """Load ``_set_position``/``_apply_points``/``_apply_local_track`` standalone."""
    import ast
    import textwrap

    src = open(os.path.join(_PKG, "map_coordinator.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    wanted = {"_set_position", "_apply_points", "_apply_local_track"}
    body = [
        node
        for klass in tree.body
        if isinstance(klass, ast.ClassDef)
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    found = {n.name for n in body}
    assert found == wanted, f"методы переименованы — поправьте тест (найдено: {found})"
    module = ModuleType("overlay_under_test")
    module._REFRESH_READY_ACTIVITIES = {"docked", "idle"}
    module._LOGGER = SimpleNamespace(debug=lambda *a, **k: None)
    module.MapResult = SimpleNamespace
    exec(compile(ast.Module(body=body, type_ignores=[]), "<overlay>", "exec"),
         module.__dict__)
    return module


class Holder:
    """Stand-in for XiaomiMapCoordinator with just the attributes the methods use."""

    def __init__(self, module, *, brand="ijai", activity="cleaning", points=None, raise_=False):
        self._m = module
        self._device = SimpleNamespace(
            profile=SimpleNamespace(brand=brand),
            current_path_points=self._points_of(points, raise_),
        )
        self._control = SimpleNamespace(data=SimpleNamespace(activity=activity))
        self._set_position = MethodType(module._set_position, self)
        self._apply_points = MethodType(module._apply_points, self)
        self._apply_local_track = MethodType(module._apply_local_track, self)
        self._is_active = lambda: activity in {"cleaning", "returning"}

    @staticmethod
    def _points_of(points, raise_):
        def read():
            if raise_:
                raise RuntimeError("device asleep")
            return points
        return read


class Payload(SimpleNamespace):
    vector: dict
    attributes: dict
    maps: list


CHARGER = {"x": -0.4035, "y": -0.0520, "a": -6.587}
LIVE_POS = {"x": 1.0, "y": 2.0, "a": 0.0}
TRAIL = [(0.1, 0.2, 10.0), (0.5, 0.6, 20.0)]


def _payload():
    return Payload(
        vector={"path": [[9.0, 9.0]], "vacuum": dict(LIVE_POS)},
        attributes={"charger": dict(CHARGER), "vacuum_position": dict(LIVE_POS)},
        maps=[{"active": True, "vacuum": dict(LIVE_POS)},
              {"active": False, "vacuum": {"x": 0.0, "y": 0.0, "a": 0.0}}],
    )


@pytest.fixture(scope="module")
def overlay():
    return _overlay_methods()


def test_docked_parks_the_dot_on_the_charger(overlay):
    coord = Holder(overlay, activity="docked")
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"]["x"] == pytest.approx(CHARGER["x"])
    assert data.vector["vacuum"]["y"] == pytest.approx(CHARGER["y"])
    assert data.attributes["vacuum_position"]["x"] == pytest.approx(CHARGER["x"])


def test_docked_leaves_the_trail_alone(overlay):
    coord = Holder(overlay, activity="docked")
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["path"] == [[9.0, 9.0]]


def test_cleaning_overlays_the_trail_and_follows_its_end(overlay):
    coord = Holder(overlay, points=TRAIL)
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["path"] == [[0.1, 0.2], [0.5, 0.6]]
    assert data.vector["vacuum"] == {"x": 0.5, "y": 0.6, "a": 20.0}


def test_returning_still_follows_the_trail(overlay):
    coord = Holder(overlay, activity="returning", points=TRAIL)
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"]["x"] == 0.5


def test_inactive_map_entries_are_not_touched(overlay):
    coord = Holder(overlay, points=TRAIL)
    data = _payload()

    coord._apply_local_track(data)

    assert data.maps[1]["vacuum"] == {"x": 0.0, "y": 0.0, "a": 0.0}
    assert data.maps[0]["vacuum"] == {"x": 0.5, "y": 0.6, "a": 20.0}


def test_the_cached_dicts_are_never_mutated(overlay):
    """data.vector/attributes are the cache's own objects when a map is served."""
    coord = Holder(overlay, points=TRAIL)
    cached_vector = {"path": [[9.0, 9.0]], "vacuum": dict(LIVE_POS)}
    cached_attrs = {"charger": dict(CHARGER), "vacuum_position": dict(LIVE_POS)}
    data = Payload(vector=cached_vector, attributes=cached_attrs, maps=[])

    coord._apply_local_track(data)

    assert cached_vector == {"path": [[9.0, 9.0]], "vacuum": LIVE_POS}
    assert cached_attrs["vacuum_position"] == LIVE_POS
    assert data.vector is not cached_vector


@pytest.mark.parametrize("activity", ["cleaning", "returning", "docked"])
def test_a_failed_read_never_raises(overlay, activity):
    coord = Holder(overlay, activity=activity, raise_=True)
    data = _payload()

    coord._apply_local_track(data)  # must not raise


def test_other_brands_are_left_alone(overlay):
    coord = Holder(overlay, brand="dreame", points=TRAIL)
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"] == LIVE_POS
    assert data.vector["path"] == [[9.0, 9.0]]


def test_no_path_while_cleaning_keeps_the_served_position(overlay):
    coord = Holder(overlay, points=None)
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"] == LIVE_POS