"""Harness tests: entity construction, feature flags, command dispatch."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.components.vacuum import VacuumEntityFeature
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_vac.button import (
    BaseActionButton,
    async_setup_entry as button_setup,
)
from custom_components.xiaomi_vac.device import IjaiVacuumDevice, VacuumStatus
from custom_components.xiaomi_vac.number import (
    MapIdleSafetyNetNumber,
    VolumeNumber,
    async_setup_entry as number_setup,
)
from custom_components.xiaomi_vac.const import (
    CONF_DEVICE_ID,
    CONF_PASS_TOKEN,
    CONF_SERVER,
    CONF_SERVICE_TOKEN,
    CONF_SSECURITY,
    CONF_USER_ID,
    CONF_USERNAME,
    MAP_IDLE_INTERVAL,
)
from custom_components.xiaomi_vac.select import (
    DryingTimeSelect,
    XiaomiActiveMapSelect,
    XiaomiVacuumSelect,
    async_setup_entry as select_setup,
)
from custom_components.xiaomi_vac.spec.types import (
    Action,
    BaseStationCapability,
    MapCapability,
    Prop,
)
from custom_components.xiaomi_vac.switch import (
    AlarmSwitch,
    AutoMopDrySwitch,
    MapIdleOnDemandRefreshSwitch,
    MopDryingSwitch,
    RepeatSwitch,
    async_setup_entry as switch_setup,
)
from custom_components.xiaomi_vac.vacuum import XiaomiVacuum

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_STATUS = VacuumStatus(
    activity="docked",
    raw_status=0,
    battery=80,
    fault=0,
    fan_speed_raw=1,
    water_level_raw=2,
    mode_raw=None,
    sweep_type_raw=None,
    repeat_raw=1,
    alarm_raw=0,
    volume_raw=5,
    door_state_raw=None,
    main_brush_life=90,
    side_brush_life=90,
    filter_life=90,
    mop_life=None,
    dust_bag_life=None,
    detergent_life=None,
    clean_area=0,
    clean_time=0,
)


def _make_coordinator(core_overrides: dict | None = None) -> MagicMock:
    """Return a minimal coordinator mock with configurable core attributes."""
    core = MagicMock()
    core.charge = MagicMock()      # return_home supported
    core.locate = MagicMock()      # locate supported
    core.alarm = MagicMock()       # alarm supported
    core.repeat = MagicMock()      # repeat supported
    core.volume = MagicMock()      # volume supported
    core.fan_speeds = {"quiet": 1, "normal": 2}
    core.water_levels = {"off": 0, "low": 1}
    core.modes = None              # no mode select
    core.sweep_types = None        # no sweep_type select

    if core_overrides:
        for k, v in core_overrides.items():
            setattr(core, k, v)

    device = MagicMock()
    device.model = "dreame.vacuum.p2008"
    device.core = core
    device.profile.base_station = None

    coordinator = MagicMock()
    coordinator.device = device
    coordinator.data = _STATUS
    coordinator.hass = MagicMock()
    return coordinator


def _make_entry(unique_id: str = "AA:BB:CC:DD:EE:FF") -> MagicMock:
    entry = MagicMock()
    entry.unique_id = unique_id
    entry.entry_id = "test_entry_id"
    entry.title = "Test Vacuum"
    entry.runtime_data = MagicMock()
    return entry


# ---------------------------------------------------------------------------
# Vacuum feature flags
# ---------------------------------------------------------------------------


def test_vacuum_base_features_always_present() -> None:
    """START, PAUSE, STOP, STATE are always set regardless of core."""
    core_overrides = {"charge": None, "locate": None, "alarm": None}
    coord = _make_coordinator(core_overrides)
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    flags = vac.supported_features
    assert flags & VacuumEntityFeature.START
    assert flags & VacuumEntityFeature.PAUSE
    assert flags & VacuumEntityFeature.STOP
    assert flags & VacuumEntityFeature.STATE


def test_vacuum_return_home_added_when_core_has_charge() -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    assert vac.supported_features & VacuumEntityFeature.RETURN_HOME


def test_vacuum_return_home_absent_when_no_charge() -> None:
    coord = _make_coordinator({"charge": None})
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    assert not (vac.supported_features & VacuumEntityFeature.RETURN_HOME)


def test_vacuum_locate_added_when_core_has_locate() -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    assert vac.supported_features & VacuumEntityFeature.LOCATE


def test_vacuum_locate_added_via_alarm_when_no_locate() -> None:
    """LOCATE is also set when only alarm is present (alarm IS the locate)."""
    coord = _make_coordinator({"locate": None})  # alarm still present
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    assert vac.supported_features & VacuumEntityFeature.LOCATE


def test_vacuum_locate_absent_when_neither_locate_nor_alarm() -> None:
    coord = _make_coordinator({"locate": None, "alarm": None})
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    assert not (vac.supported_features & VacuumEntityFeature.LOCATE)


def test_vacuum_clean_area_feature_gating() -> None:
    clean_area = getattr(VacuumEntityFeature, "CLEAN_AREA", VacuumEntityFeature(0))
    if not clean_area:
        pytest.skip("Home Assistant version does not define VacuumEntityFeature.CLEAN_AREA")

    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.map = MagicMock()
    vac = XiaomiVacuum(coord, entry)
    assert vac.supported_features & clean_area

    # Disabled when device profile lacks room_clean
    coord.device.profile.room_clean = None
    vac_no_room_clean = XiaomiVacuum(coord, entry)
    assert not (vac_no_room_clean.supported_features & clean_area)

    # Disabled when entry has no map coordinator (local-only setup)
    coord.device.profile.room_clean = MagicMock()
    entry.runtime_data.map = None
    vac_no_map = XiaomiVacuum(coord, entry)
    assert not (vac_no_map.supported_features & clean_area)


async def test_vacuum_async_get_segments_uses_active_map_and_native_id() -> None:
    try:
        from homeassistant.components.vacuum import Segment
    except ImportError:
        pytest.skip("Home Assistant version does not define Segment")

    coord = _make_coordinator()
    entry = _make_entry()
    map_coord = MagicMock()
    map_coord.data = SimpleNamespace(
        maps=[
            {
                "map_id": 1,
                "map_name": "Apartment",
                "active": True,
                "rooms": [
                    {"id": 10, "name": "Kitchen"},
                    {"id": 11, "native_id": 21, "name": "Hallway"},
                    {"id": 12, "name": ""},
                    {"id": 10, "name": "Duplicate Kitchen"},
                ],
            },
            {
                "map_id": 2,
                "map_name": "Cottage",
                "active": False,
                "rooms": [{"id": 10, "name": "Other Floor"}],
            },
        ],
        vector={},
        attributes={},
    )
    entry.runtime_data.map = map_coord
    vac = XiaomiVacuum(coord, entry)

    segments = await vac.async_get_segments()
    map_coord.ensure_fresh.assert_called_once()
    assert segments == [
        Segment(id="10", name="Kitchen", group="Apartment"),
        Segment(id="21", name="Hallway", group="Apartment"),
        Segment(id="12", name="Room 12", group="Apartment"),
    ]


async def test_vacuum_async_get_segments_falls_back_to_attributes_and_handles_empty() -> None:
    try:
        from homeassistant.components.vacuum import Segment
    except ImportError:
        pytest.skip("Home Assistant version does not define Segment")

    coord = _make_coordinator()
    entry = _make_entry()
    map_coord = MagicMock()
    map_coord.data = None
    entry.runtime_data.map = map_coord
    vac = XiaomiVacuum(coord, entry)
    assert await vac.async_get_segments() == []

    map_coord.data = SimpleNamespace(
        maps=[],
        vector={},
        attributes={"rooms": [{"id": 17, "name": "Living Room"}]},
    )
    assert await vac.async_get_segments() == [
        Segment(id="17", name="Living Room", group=None)
    ]


async def test_vacuum_async_clean_segments_delegates_and_validates() -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.async_clean_segment = AsyncMock()

    await vac.async_clean_segments(["10", "17"])
    vac.async_clean_segment.assert_awaited_once_with([10, 17])

    with pytest.raises(HomeAssistantError):
        await vac.async_clean_segments(["not-an-int"])

    with pytest.raises(HomeAssistantError):
        await vac.async_clean_segments([])


# ---------------------------------------------------------------------------
# Select entity conditional creation
# ---------------------------------------------------------------------------


async def test_select_setup_creates_only_backed_selects(hass: HomeAssistant) -> None:
    """Only selects whose core attr is truthy should be created."""
    coord = _make_coordinator()  # fan_speeds + water_levels; no modes/sweep_types
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    # async_add_entities receives a generator; extend consumes it.
    await select_setup(hass, entry, lambda entities: added.extend(entities))

    keys = {e._key for e in added}
    assert "fan_speed" in keys
    assert "water_level" in keys
    assert "mode" not in keys
    assert "sweep_type" not in keys


async def test_select_setup_creates_nothing_when_all_absent(hass: HomeAssistant) -> None:
    overrides = {"fan_speeds": None, "water_levels": None, "modes": None, "sweep_types": None}
    coord = _make_coordinator(overrides)
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await select_setup(hass, entry, lambda entities: added.extend(entities))
    assert added == []


async def test_select_setup_creates_base_drying_time(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    coord.device.profile.base_station = BaseStationCapability(
        drying_time=Prop(2, 31),
        drying_times={"2_hours": 1, "3_hours": 2, "4_hours": 3},
    )
    coord.data.drying_time = 2
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await select_setup(hass, entry, lambda entities: added.extend(entities))

    drying = next(entity for entity in added if isinstance(entity, DryingTimeSelect))
    drying.hass = hass
    assert drying.current_option == "3_hours"
    await drying.async_select_option("4_hours")
    coord.device.set_drying_time.assert_called_once_with("4_hours")
    coord.async_request_refresh.assert_awaited_once()


# ---------------------------------------------------------------------------
# Switch entity conditional creation
# ---------------------------------------------------------------------------


async def test_switch_setup_creates_repeat_and_alarm(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await switch_setup(hass, entry, lambda entities: added.extend(entities))

    types = {type(e) for e in added}
    assert RepeatSwitch in types
    assert AlarmSwitch in types


async def test_switch_setup_no_entities_when_absent(hass: HomeAssistant) -> None:
    coord = _make_coordinator({"repeat": None, "alarm": None})
    entry = _make_entry()
    entry.runtime_data.control = coord
    entry.runtime_data.map = None

    added: list = []
    await switch_setup(hass, entry, lambda entities: added.extend(entities))
    assert added == []


async def test_switch_setup_adds_map_idle_refresh_switch_with_map(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator({"repeat": None, "alarm": None})
    entry = _make_entry()
    entry.runtime_data.control = coord
    entry.runtime_data.map = _make_map_coordinator()

    added: list = []
    await switch_setup(hass, entry, lambda entities: added.extend(entities))
    assert [type(e) for e in added] == [MapIdleOnDemandRefreshSwitch]
    assert added[0].unique_id == "AA:BB:CC:DD:EE:FF_map_idle_on_demand_refresh"


@pytest.mark.parametrize(("last", "expected"), [("on", True), ("off", False), (None, False)])
async def test_map_idle_refresh_switch_restores_state(
    hass: HomeAssistant, last: str | None, expected: bool
) -> None:
    coord = _make_map_coordinator()
    coord.idle_on_demand_refresh = not expected
    switch = MapIdleOnDemandRefreshSwitch(coord, _make_entry())
    last_state = State("switch.map_idle", last) if last else None
    with patch.object(switch, "async_get_last_state", new=AsyncMock(return_value=last_state)):
        await switch.async_added_to_hass()
    assert coord.idle_on_demand_refresh is expected
    assert switch.is_on is expected


async def test_map_idle_refresh_switch_turn_on_off(hass: HomeAssistant) -> None:
    coord = _make_map_coordinator()
    coord.idle_on_demand_refresh = False
    switch = MapIdleOnDemandRefreshSwitch(coord, _make_entry())
    with patch.object(switch, "async_write_ha_state"):
        await switch.async_turn_on()
        assert coord.idle_on_demand_refresh is True
        await switch.async_turn_off()
        assert coord.idle_on_demand_refresh is False


async def test_switch_setup_creates_base_drying_switches(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.profile.base_station = BaseStationCapability(
        working_status=Prop(2, 18),
        auto_mop_dry=Prop(2, 34),
        start_drying=Action(2, 20),
        stop_drying=Action(2, 32),
    )
    coord.data.base_station_mode = 1
    coord.data.auto_mop_dry = True
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await switch_setup(hass, entry, lambda entities: added.extend(entities))

    auto = next(entity for entity in added if isinstance(entity, AutoMopDrySwitch))
    drying = next(entity for entity in added if isinstance(entity, MopDryingSwitch))
    assert auto.is_on is True
    assert drying.is_on is True


async def test_button_setup_creates_only_base_actions(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.profile.base_station = BaseStationCapability(
        start_mop_wash=Action(2, 19),
        empty_dust_bin=Action(2, 18),
    )
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await button_setup(hass, entry, lambda entities: added.extend(entities))

    assert all(isinstance(entity, BaseActionButton) for entity in added)
    assert {entity.translation_key for entity in added} == {
        "wash_mops",
        "empty_dust_bin",
    }


async def test_button_setup_creates_nothing_without_base(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.control = coord

    added: list = []
    await button_setup(hass, entry, lambda entities: added.extend(entities))

    assert added == []


# ---------------------------------------------------------------------------
# Number entity conditional creation
# ---------------------------------------------------------------------------


async def test_number_setup_creates_volume_when_supported(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.control = coord
    entry.runtime_data.map = None

    added: list = []
    await number_setup(hass, entry, lambda entities: added.extend(entities))
    assert len(added) == 1
    assert isinstance(added[0], VolumeNumber)


async def test_number_setup_no_entity_when_no_volume(hass: HomeAssistant) -> None:
    coord = _make_coordinator({"volume": None})
    entry = _make_entry()
    entry.runtime_data.control = coord
    entry.runtime_data.map = None

    added: list = []
    await number_setup(hass, entry, lambda entities: added.extend(entities))
    assert added == []


async def test_number_setup_adds_map_idle_interval_with_map(hass: HomeAssistant) -> None:
    coord = _make_coordinator({"volume": None})
    entry = _make_entry()
    entry.runtime_data.control = coord
    entry.runtime_data.map = _make_map_coordinator()

    added: list = []
    await number_setup(hass, entry, lambda entities: added.extend(entities))
    assert [type(e) for e in added] == [MapIdleSafetyNetNumber]
    assert added[0].unique_id == "AA:BB:CC:DD:EE:FF_map_idle_safety_net"


@pytest.mark.parametrize(
    ("last", "expected_seconds"),
    [("7", 420), ("7.0", 420), ("unavailable", MAP_IDLE_INTERVAL), (None, MAP_IDLE_INTERVAL)],
)
async def test_map_idle_interval_number_restores_minutes(
    hass: HomeAssistant, last: str | None, expected_seconds: float
) -> None:
    coord = _make_map_coordinator()
    number = MapIdleSafetyNetNumber(coord, _make_entry())
    last_state = State("number.map_idle", last) if last else None
    with patch.object(number, "async_get_last_state", new=AsyncMock(return_value=last_state)):
        await number.async_added_to_hass()
    coord.set_idle_safety_net_seconds.assert_called_once_with(expected_seconds)


async def test_map_idle_interval_number_set_value(hass: HomeAssistant) -> None:
    coord = _make_map_coordinator()
    coord.idle_safety_net_seconds = 900
    number = MapIdleSafetyNetNumber(coord, _make_entry())
    assert number.native_value == 15
    with patch.object(number, "async_write_ha_state"):
        await number.async_set_native_value(5)
    coord.set_idle_safety_net_seconds.assert_called_once_with(300)


def test_c107_volume_uses_full_hardware_range() -> None:
    coord = _make_coordinator()
    coord.device.profile.profile_id = "xiaomi.c107"
    coord.device.profile.brand = "xiaomi"

    number = VolumeNumber(coord, _make_entry())

    assert number.native_max_value == 100


# ---------------------------------------------------------------------------
# Command dispatch: vacuum entity
# ---------------------------------------------------------------------------


async def test_vacuum_start_calls_device_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_start()

    coord.device.start.assert_called_once()
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_stop_calls_device_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_stop()

    coord.device.stop.assert_called_once()
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_pause_calls_device_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_pause()

    coord.device.pause.assert_called_once()
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_return_home_calls_device_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_return_to_base()

    coord.device.return_home.assert_called_once()
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_locate_calls_device(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_locate()

    coord.device.locate.assert_called_once()


async def test_vacuum_clean_segment_uses_local_when_no_cloud_session(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {}
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls:
        await vac.async_clean_segment(segments=[1, 2])

    cloud_cls.assert_not_called()
    coord.device.clean_segments.assert_called_once_with([1, 2])
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_segment_uses_cloud_first_when_session_present(
    hass: HomeAssistant,
) -> None:
    """Cloud is tried before local when a session exists; on success local is
    never touched — the reverse of the pre-v1.2.2 local-first order."""
    coord = _make_coordinator()
    coord.device.room_clean_start_params.return_value = (
        SimpleNamespace(siid=2, aiid=7),
        ["1,2"],
    )
    coord.device.room_clean_set_params.return_value = (
        SimpleNamespace(siid=7, aiid=3),
        [0, 1, "1,2"],
    )
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    cloud = MagicMock()
    # set-room-clean rejected, start-room-sweep accepted — cloud still resolves
    # on its own without ever falling back to local.
    cloud.cloud_action.side_effect = [{"code": -1}, {"code": 0}]
    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_segment(segments=[1, 2])

    coord.device.clean_segments.assert_not_called()
    cloud.cloud_action.assert_has_calls(
        [
            call("sg", "did123", 7, 3, [0, 1, "1,2"]),
            call("sg", "did123", 2, 7, ["1,2"]),
        ]
    )
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_segment_falls_back_to_local_when_cloud_errors(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    cloud = MagicMock()
    cloud.restore_session.side_effect = RuntimeError("cloud session invalid")
    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_segment(segments=[1, 2])

    coord.device.clean_segments.assert_called_once_with([1, 2])
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_segment_does_not_cloud_retry_other_failures(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.clean_segments.side_effect = RuntimeError("boom")
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {}
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    with (
        patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls,
        pytest.raises(HomeAssistantError, match="Room cleaning failed"),
    ):
        await vac.async_clean_segment(segments=[1, 2])

    cloud_cls.assert_not_called()
    coord.async_request_refresh.assert_not_awaited()


async def test_vacuum_clean_zone_uses_local_without_cloud(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.zone_clean_action.return_value = SimpleNamespace(siid=9, aiid=8)
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {}
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls:
        await vac.async_clean_zone(zone=[-1.5, 2.25, -0.5, 3.0])

    cloud_cls.assert_not_called()
    coord.device.clean_zone.assert_called_once_with(-1.5, 2.25, -0.5, 3.0)
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_zone_uses_cloud_first(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.zone_clean_action.return_value = SimpleNamespace(siid=9, aiid=8)
    coord.device.zone_clean_start_action.return_value = SimpleNamespace(siid=9, aiid=3)
    coord.device.zone_clean_params.return_value = [
        "-1.5000,2.2500,-1.5000,3.0000,-0.5000,3.0000,-0.5000,2.2500"
    ]
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass
    cloud = MagicMock()
    cloud.cloud_action.side_effect = [{"code": 0}, {"code": 0}]

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=[-1.5, 2.25, -0.5, 3.0])

    coord.device.clean_zone.assert_not_called()
    cloud.cloud_action.assert_has_calls(
        [
            call(
                "sg", "did123", 9, 8,
                ["-1.5000,2.2500,-1.5000,3.0000,-0.5000,3.0000,-0.5000,2.2500"],
            ),
            call("sg", "did123", 9, 3, []),
        ]
    )
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_zone_falls_back_to_local(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.zone_clean_action.return_value = SimpleNamespace(siid=9, aiid=8)
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass
    cloud = MagicMock()
    cloud.restore_session.side_effect = RuntimeError("cloud session invalid")

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=[-1.5, 2.25, -0.5, 3.0])

    coord.device.clean_zone.assert_called_once_with(-1.5, 2.25, -0.5, 3.0)
    coord.async_request_refresh.assert_awaited_once()


async def test_vacuum_clean_zone_rejects_unverified_model(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    coord.device.zone_clean_action.return_value = None
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = {}
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    with (
        patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls,
        pytest.raises(HomeAssistantError, match="no verified zone-clean capability"),
    ):
        await vac.async_clean_zone(zone=[0.0, 0.0, 1.0, 1.0])

    cloud_cls.assert_not_called()
    coord.device.clean_zone.assert_not_called()
    coord.async_request_refresh.assert_not_awaited()


_CLOUD_SESSION = {
    CONF_USERNAME: "user@example.com",
    CONF_USER_ID: "uid",
    CONF_SSECURITY: "ssec",
    CONF_SERVICE_TOKEN: "svc",
    CONF_PASS_TOKEN: "pass",
    CONF_SERVER: "sg",
    CONF_DEVICE_ID: "did123",
}
_X20_MODELS = [
    "xiaomi.vacuum.c107",
    "xiaomi.vacuum.d101",
    "xiaomi.vacuum.d102ev",
    "xiaomi.vacuum.d102gl",
    "xiaomi.vacuum.d109gl",
]
_X20_ZONE = [0.82, 0.88, 2.66, 2.925]
_X20_PAYLOAD = '[{"blocks_region":[820,2925,820,880,2660,880,2660,2925],"blocks_attr":0}]'


def _vacuum_on_real_device(
    hass: HomeAssistant, model: str, entry_data: dict
) -> tuple[XiaomiVacuum, MagicMock, MagicMock]:
    """Build the entity around a real profile-driven device with a fake local link."""
    with patch("custom_components.xiaomi_vac.device.MiotDevice") as miot_cls:
        device = IjaiVacuumDevice("host", "token", model)
    coord = _make_coordinator()
    coord.device = device
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()
    entry.data = entry_data
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass
    return vac, coord, miot_cls.return_value


@pytest.mark.parametrize("model", _X20_MODELS)
async def test_x20_clean_zone_uses_cloud_first_with_one_action(
    hass: HomeAssistant, model: str
) -> None:
    vac, coord, local = _vacuum_on_real_device(hass, model, dict(_CLOUD_SESSION))
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=_X20_ZONE)

    cloud.cloud_action.assert_called_once_with("sg", "did123", 2, 37, [_X20_PAYLOAD])
    local.call_action_by.assert_not_called()
    coord.async_request_refresh.assert_awaited_once()


async def test_x20_clean_zone_falls_back_to_local_when_cloud_errors(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(
        hass, "xiaomi.vacuum.d102gl", dict(_CLOUD_SESSION)
    )
    cloud = MagicMock()
    cloud.restore_session.side_effect = RuntimeError("cloud session invalid")

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=_X20_ZONE)

    local.call_action_by.assert_called_once_with(2, 37, [_X20_PAYLOAD])
    coord.async_request_refresh.assert_awaited_once()


async def test_x20_clean_zone_falls_back_to_local_when_cloud_rejects(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(
        hass, "xiaomi.vacuum.d102gl", dict(_CLOUD_SESSION)
    )
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": -1}

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=_X20_ZONE)

    cloud.cloud_action.assert_called_once_with("sg", "did123", 2, 37, [_X20_PAYLOAD])
    local.call_action_by.assert_called_once_with(2, 37, [_X20_PAYLOAD])


async def test_x20_clean_zone_uses_local_without_cloud_session(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(hass, "xiaomi.vacuum.d102gl", {})

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls:
        await vac.async_clean_zone(zone=_X20_ZONE)

    cloud_cls.assert_not_called()
    local.call_action_by.assert_called_once_with(2, 37, [_X20_PAYLOAD])
    coord.async_request_refresh.assert_awaited_once()


async def test_x20_clean_zone_local_failure_raises_clean_error(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(hass, "xiaomi.vacuum.d102gl", {})
    local.call_action_by.side_effect = RuntimeError("boom")

    with pytest.raises(HomeAssistantError, match="Zone cleaning failed"):
        await vac.async_clean_zone(zone=_X20_ZONE)

    coord.async_request_refresh.assert_not_awaited()


async def test_clean_zone_rejects_model_without_zone_capability_on_real_profile(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(
        hass, "xiaomi.vacuum.ov31gl", dict(_CLOUD_SESSION)
    )

    with (
        patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls,
        pytest.raises(HomeAssistantError, match="no verified zone-clean capability"),
    ):
        await vac.async_clean_zone(zone=_X20_ZONE)

    cloud_cls.assert_not_called()
    local.call_action_by.assert_not_called()
    coord.async_request_refresh.assert_not_awaited()


async def test_ijai_clean_zone_still_sets_zone_then_starts_via_cloud(
    hass: HomeAssistant,
) -> None:
    vac, coord, local = _vacuum_on_real_device(
        hass, "ijai.vacuum.v17", dict(_CLOUD_SESSION)
    )
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await vac.async_clean_zone(zone=[-1.5, 2.25, -0.5, 3.0])

    assert cloud.cloud_action.call_args_list == [
        call("sg", "did123", 9, 8, ["-1.5000,2.2500,-1.5000,3.0000,-0.5000,3.0000,-0.5000,2.2500"]),
        call("sg", "did123", 9, 3, []),
    ]
    local.call_action_by.assert_not_called()


# ---------------------------------------------------------------------------
# Command dispatch: select entity
# ---------------------------------------------------------------------------


async def test_select_option_calls_setter_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()

    sel = XiaomiVacuumSelect(coord, entry, "fan_speed", "fan_speeds", "fan_speed_raw", "set_fan_speed")
    sel.hass = hass

    await sel.async_select_option("normal")

    coord.device.set_fan_speed.assert_called_once_with("normal")
    coord.async_request_refresh.assert_awaited_once()


def _make_map_coordinator() -> MagicMock:
    coord = MagicMock()
    coord.map_list_meta = [
        {"id": 1, "name": "Ground", "cur": True},
        {"id": 2, "name": "Upstairs", "cur": False},
    ]
    coord.async_request_map_upload = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    return coord


async def test_active_map_select_options_current_and_switch_uses_local_when_no_cloud_session(
    hass: HomeAssistant,
) -> None:
    coord = _make_map_coordinator()
    entry = _make_entry()
    entry.data = {}

    sel = XiaomiActiveMapSelect(coord, entry)
    sel.hass = hass

    assert sel.options == ["Ground", "Upstairs"]
    assert sel.current_option == "Ground"

    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud") as cloud_cls:
        await sel.async_select_option("Upstairs")

    cloud_cls.assert_not_called()
    coord.device.set_current_map.assert_called_once_with(2)
    coord.async_request_map_upload.assert_awaited_once_with(2)
    coord.async_request_refresh.assert_awaited_once()


async def test_active_map_select_switch_uses_cloud_first_when_session_present(
    hass: HomeAssistant,
) -> None:
    coord = _make_map_coordinator()
    coord.device.profile.map = MapCapability(
        service=7, set_current_map=Action(siid=7, aiid=8)
    )
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }

    sel = XiaomiActiveMapSelect(coord, entry)
    sel.hass = hass

    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await sel.async_select_option("Upstairs")

    cloud.cloud_action.assert_called_once_with("sg", "did123", 7, 8, [2])
    coord.device.set_current_map.assert_not_called()
    coord.async_request_map_upload.assert_awaited_once_with(2)
    coord.async_request_refresh.assert_awaited_once()


async def test_active_map_select_switch_falls_back_to_local_when_cloud_errors(
    hass: HomeAssistant,
) -> None:
    coord = _make_map_coordinator()
    coord.device.profile.map = MapCapability(
        service=7, set_current_map=Action(siid=7, aiid=8)
    )
    entry = _make_entry()
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_USER_ID: "uid",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svc",
        CONF_PASS_TOKEN: "pass",
        CONF_SERVER: "sg",
        CONF_DEVICE_ID: "did123",
    }

    sel = XiaomiActiveMapSelect(coord, entry)
    sel.hass = hass

    cloud = MagicMock()
    cloud.restore_session.side_effect = RuntimeError("cloud session invalid")
    with patch("custom_components.xiaomi_vac.vacuum.XiaomiCloud", return_value=cloud):
        await sel.async_select_option("Upstairs")

    coord.device.set_current_map.assert_called_once_with(2)
    coord.async_request_map_upload.assert_awaited_once_with(2)
    coord.async_request_refresh.assert_awaited_once()


# ---------------------------------------------------------------------------
# Command dispatch: switch entity (repeat + alarm)
# ---------------------------------------------------------------------------


async def test_repeat_switch_turn_on_calls_device(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()

    sw = RepeatSwitch(coord, entry)
    sw.hass = hass

    await sw.async_turn_on()

    coord.device.set_repeat.assert_called_once_with(True)
    coord.async_request_refresh.assert_awaited_once()


async def test_repeat_switch_turn_off_calls_device(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()

    sw = RepeatSwitch(coord, entry)
    sw.hass = hass

    await sw.async_turn_off()

    coord.device.set_repeat.assert_called_once_with(False)
    coord.async_request_refresh.assert_awaited_once()


async def test_alarm_switch_turn_on_calls_device(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()

    sw = AlarmSwitch(coord, entry)
    sw.hass = hass

    await sw.async_turn_on()

    coord.device.set_alarm.assert_called_once_with(True)
    coord.async_request_refresh.assert_awaited_once()


# ---------------------------------------------------------------------------
# Command dispatch: volume number
# ---------------------------------------------------------------------------


async def test_volume_set_value_calls_device_and_refreshes(hass: HomeAssistant) -> None:
    coord = _make_coordinator()
    coord.async_request_refresh = AsyncMock()
    entry = _make_entry()

    num = VolumeNumber(coord, entry)
    num.hass = hass

    await num.async_set_native_value(7.0)

    coord.device.set_volume.assert_called_once_with(7)
    coord.async_request_refresh.assert_awaited_once()

async def test_vacuum_refresh_map_delegates_to_map_coordinator(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.map.async_refresh_map_with_movement = AsyncMock()
    entry.runtime_data.mqtt = object()
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    await vac.async_refresh_map(confirm_movement=True)

    entry.runtime_data.map.async_refresh_map_with_movement.assert_awaited_once_with(
        confirm_movement=True,
        use_mqtt=True,
    )


async def test_vacuum_refresh_map_requires_cloud_map_session(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator()
    entry = _make_entry()
    entry.runtime_data.map = None
    vac = XiaomiVacuum(coord, entry)
    vac.hass = hass

    with pytest.raises(HomeAssistantError, match="cloud map session"):
        await vac.async_refresh_map(confirm_movement=True)
