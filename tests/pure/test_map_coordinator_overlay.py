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
from types import MethodType, ModuleType, SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
_PKG = os.path.join(_ROOT, "custom_components", "xiaomi_vac")


# The methods under test live on a class that imports Home Assistant at module
# load, so exercise them as functions instead: the logic is self-contained.
def _overlay_methods():
    """Load the overlay methods standalone, with their module-level constants."""
    import ast

    src = open(os.path.join(_PKG, "map_coordinator.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    wanted = {"_set_position", "_merge_trail", "_apply_points", "_apply_local_track",
              "_local_trail_supported", "_start_live_track"}
    body = [
        node
        for klass in tree.body
        if isinstance(klass, ast.ClassDef)
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    found = {n.name for n in body}
    assert found == wanted, f"методы переименованы — поправьте тест (найдено: {found})"
    wanted_consts = {"_LIVE_TRAIL_MAX_POINTS", "_LOCAL_TRAIL_PROFILES"}
    constants = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) in wanted_consts for t in node.targets)
    ]
    found_consts = {
        t.id for node in constants for t in node.targets if getattr(t, "id", None)
    }
    assert found_consts == wanted_consts, f"нет констант {wanted_consts - found_consts}"
    module = ModuleType("overlay_under_test")
    module._LOGGER = SimpleNamespace(debug=lambda *a, **k: None)
    module.MapResult = SimpleNamespace
    exec(compile(ast.Module(body=constants + body, type_ignores=[]), "<overlay>", "exec"),
         module.__dict__)
    return module


async def _noop():
    return None


def _fake_create_task(coro):
    coro.close()
    return "task"


class Holder:
    """Stand-in for XiaomiMapCoordinator with just the attributes the methods use."""

    def __init__(self, module, *, brand="ijai", profile_id="ijai.v3",
                 activity="cleaning", trail=None):
        self._m = module
        self._device = SimpleNamespace(
            profile=SimpleNamespace(brand=brand, profile_id=profile_id)
        )
        self._control = SimpleNamespace(data=SimpleNamespace(activity=activity))
        self._live_trail = list(trail or [])
        self._set_position = MethodType(module._set_position, self)
        self._merge_trail = MethodType(module._merge_trail, self)
        self._apply_points = MethodType(module._apply_points, self)
        self._apply_local_track = MethodType(module._apply_local_track, self)
        self._local_trail_supported = MethodType(module._local_trail_supported, self)
        self._start_live_track = MethodType(module._start_live_track, self)
        self._live_track_task = None
        self._async_live_track = _noop
        self._hass = SimpleNamespace(async_create_task=_fake_create_task)

    @property
    def hass(self):
        return self._hass


class Payload(SimpleNamespace):
    vector: dict
    attributes: dict
    maps: list


CHARGER = {"x": -0.4035, "y": -0.0520, "a": -6.587}
LIVE_POS = {"x": 1.0, "y": 2.0, "a": 0.0}
TRAIL = [(0.1, 0.2, 10.0), (0.5, 0.6, 20.0)]
CACHED_PATH = [[9.0, 9.0]]


def _payload():
    return Payload(
        vector={"path": list(CACHED_PATH), "vacuum": dict(LIVE_POS)},
        attributes={"charger": dict(CHARGER), "vacuum_position": dict(LIVE_POS)},
        maps=[{"active": True, "path": list(CACHED_PATH), "vacuum": dict(LIVE_POS)},
              {"active": False, "vacuum": {"x": 0.0, "y": 0.0, "a": 0.0}}],
    )


@pytest.fixture(scope="module")
def overlay():
    return _overlay_methods()


# --- docked -----------------------------------------------------------------
def test_docked_resets_the_accumulated_trail(overlay):
    """A clean ends on the dock; the next one must not inherit the old path."""
    coord = Holder(overlay, activity="docked", trail=list(TRAIL))
    data = _payload()

    coord._apply_local_track(data, None)

    assert coord._live_trail == []
    assert data.vector["path"] == CACHED_PATH


def test_a_pause_does_not_reset_the_trail(overlay):
    """Pausing and resuming is one run; the accumulated path must survive."""
    coord = Holder(overlay, activity="paused", trail=list(TRAIL))

    coord._apply_local_track(_payload(), None)

    assert coord._live_trail == list(TRAIL)


def test_docked_parks_the_dot_on_the_charger(overlay):
    coord = Holder(overlay, activity="docked")
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"]["x"] == pytest.approx(CHARGER["x"])
    assert data.vector["vacuum"]["y"] == pytest.approx(CHARGER["y"])
    assert data.attributes["vacuum_position"]["x"] == pytest.approx(CHARGER["x"])


def test_idle_does_not_park_the_dot_on_the_charger(overlay):
    """idle means "not cleaning", not "on the dock" (statuses 0/1/8)."""
    coord = Holder(overlay, activity="idle")
    data = _payload()

    coord._apply_local_track(data)

    assert data.vector["vacuum"] == LIVE_POS


def test_a_new_clean_after_docking_starts_an_empty_trail(overlay):
    """End-to-end of the two resets: dock clears, the next clean builds fresh."""
    coord = Holder(overlay, activity="docked", trail=list(TRAIL))
    coord._apply_local_track(_payload(), None)
    assert coord._live_trail == []

    coord._control = SimpleNamespace(data=SimpleNamespace(activity="cleaning"))
    coord._apply_local_track(_payload(), TRAIL)

    assert [p[:2] for p in coord._live_trail] == [(0.1, 0.2), (0.5, 0.6)]


def test_docked_parks_the_dot_even_with_a_trail_in_the_payload(overlay):
    coord = Holder(overlay, activity="docked")
    data = _payload()

    coord._apply_local_track(data, TRAIL)

    assert data.vector["vacuum"]["x"] == pytest.approx(CHARGER["x"])
    assert data.vector["path"] == CACHED_PATH


# --- cleaning ---------------------------------------------------------------
def test_cleaning_overlays_the_trail_and_follows_its_end(overlay):
    coord = Holder(overlay)
    data = _payload()

    coord._apply_local_track(data, TRAIL)

    assert data.vector["path"] == [[0.1, 0.2], [0.5, 0.6]]
    assert data.vector["vacuum"] == {"x": 0.5, "y": 0.6, "a": 20.0}


def test_the_active_map_entry_gets_the_trail_too(overlay):
    """The card's endpoint serves `maps[]`, not `vector` — the path must be there."""
    coord = Holder(overlay)
    data = _payload()

    coord._apply_local_track(data, TRAIL)

    assert data.maps[0]["path"] == [[0.1, 0.2], [0.5, 0.6]]
    assert data.maps[1].get("path") is None


def test_overlapping_windows_append_only_new_points(overlay):
    """10/5 returns the last ~15 poses; polls overlap heavily."""
    coord = Holder(overlay)
    first = [(1.0, 1.0, 0.0), (2.0, 2.0, 0.0), (3.0, 3.0, 0.0)]
    second = [(2.0, 2.0, 0.0), (3.0, 3.0, 0.0), (4.0, 4.0, 0.0)]

    coord._merge_trail(first)
    coord._merge_trail(second)

    assert [p[:2] for p in coord._live_trail] == [
        (1.0, 1.0), (2.0, 2.0), (3.0, 3.0), (4.0, 4.0),
    ]


def test_a_disjoint_window_is_appended_whole(overlay):
    """A gap (robot not polled for a while) must not drop the new points."""
    coord = Holder(overlay, trail=[[1.0, 1.0, 0.0]])

    coord._merge_trail([(5.0, 5.0, 0.0), (6.0, 6.0, 0.0)])

    assert len(coord._live_trail) == 3


def test_the_accumulated_trail_is_capped_from_both_ends(overlay):
    """A long clean must not grow the payload, but must keep its start."""
    cap = overlay._LIVE_TRAIL_MAX_POINTS
    trail = [[float(i), 0.0, 0.0] for i in range(cap)]
    coord = Holder(overlay, trail=trail)

    coord._merge_trail([(float(cap), 0.0, 0.0)])

    assert len(coord._live_trail) == cap // 2 + 1
    assert coord._live_trail[0][0] == 0.0  # the start of the clean survives
    assert coord._live_trail[-1][0] == cap  # the fresh point survives


def test_no_fresh_points_keeps_the_last_known_position(overlay):
    coord = Holder(overlay, trail=[[5.0, 6.0, 30.0]])
    data = _payload()

    coord._apply_local_track(data, None)

    assert data.vector["vacuum"] == {"x": 5.0, "y": 6.0, "a": 30.0}
    assert data.vector["path"] == CACHED_PATH


def test_no_fresh_points_and_no_trail_leave_the_payload_alone(overlay):
    coord = Holder(overlay)
    data = _payload()

    coord._apply_local_track(data, None)

    assert data.vector["vacuum"] == LIVE_POS
    assert data.vector["path"] == CACHED_PATH


def test_other_brands_are_left_alone(overlay):
    coord = Holder(overlay, brand="dreame", profile_id="dreame.p2008")
    data = _payload()

    coord._apply_local_track(data, TRAIL)

    assert data.vector["vacuum"] == LIVE_POS
    assert data.vector["path"] == CACHED_PATH


def test_the_local_track_poll_only_starts_for_the_verified_profile(overlay):
    """Only ijai.v3's 10/5 shape is verified — others stay on the cloud map."""
    cases = (
        ("ijai", "ijai.v3", "task"),
        ("ijai", "ijai.v17", None),
        ("ijai", "ijai.v1", None),
        ("dreame", "dreame.p2008", None),
        ("xiaomi", "xiaomi.c101", None),
        ("viomi", "viomi.v45", None),
    )
    for brand, profile_id, expected in cases:
        coord = Holder(overlay, brand=brand, profile_id=profile_id)

        coord._start_live_track()

        assert coord._live_track_task is expected, (brand, profile_id)


def test_unverified_profiles_keep_the_cloud_position(overlay):
    """An unverified ijai profile must not have its dot moved by 10/5 data."""
    coord = Holder(overlay, profile_id="ijai.v17")
    data = _payload()

    coord._apply_local_track(data, TRAIL)

    assert data.vector["vacuum"] == LIVE_POS
    assert data.vector["path"] == CACHED_PATH


def test_the_cached_dicts_are_never_mutated(overlay):
    """data.vector/attributes are the cache's own objects when a map is served."""
    coord = Holder(overlay)
    cached_vector = {"path": list(CACHED_PATH), "vacuum": dict(LIVE_POS)}
    cached_attrs = {"charger": dict(CHARGER), "vacuum_position": dict(LIVE_POS)}
    data = Payload(vector=cached_vector, attributes=cached_attrs, maps=[])

    coord._apply_local_track(data, TRAIL)

    assert cached_vector == {"path": CACHED_PATH, "vacuum": LIVE_POS}
    assert cached_attrs["vacuum_position"] == LIVE_POS
    assert data.vector is not cached_vector