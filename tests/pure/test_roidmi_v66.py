"""Pure tests for the roidmi.vacuum.v66 (Roidmi EVE Plus) profile.

Every siid/piid/aiid here is taken from
urn:miot-spec-v2:device:vacuum:0000A006:roidmi-v66:4 on miot-spec.org.
"""
from __future__ import annotations

from spec.registry import card_baseline_gaps, get_profile, is_supported
from spec.types import Action, BaseStationCapability, DreameConsumablesCapability, Prop, consumable_life_props


def test_v66_is_onboardable() -> None:
    profile = get_profile("roidmi.vacuum.v66")

    assert profile is not None
    assert profile.profile_id == "roidmi.v66"
    assert profile.brand == "roidmi"
    assert card_baseline_gaps(profile) == ()
    assert is_supported("roidmi.vacuum.v66") is True


def test_v66_core_matches_spec() -> None:
    core = get_profile("roidmi.vacuum.v66").core

    assert core.status == Prop(2, 1)
    assert core.fault == Prop(2, 2)
    assert core.fan_speed == Prop(2, 4)
    assert core.mode == Prop(2, 8)
    assert core.battery == Prop(3, 1)
    assert core.charging_state == Prop(3, 2)
    assert core.water_level == Prop(8, 11)
    assert core.volume == Prop(9, 1)
    assert core.start == Action(2, 1)
    assert core.stop == Action(2, 2)
    assert core.pause == Action(8, 8)
    assert core.charge == Action(3, 1)
    assert core.locate == Action(8, 1)


def test_v66_status_map_covers_every_spec_value() -> None:
    core = get_profile("roidmi.vacuum.v66").core

    assert set(core.status_map) == set(range(1, 14))
    assert core.status_map[4] == "cleaning"
    assert core.status_map[5] == "returning"
    assert core.status_map[6] == "docked"
    assert core.status_map[7] == "error"


def test_v66_value_tables() -> None:
    core = get_profile("roidmi.vacuum.v66").core

    assert core.fan_speeds == {"silent": 1, "basic": 2, "strong": 3, "full_speed": 4}
    assert core.water_levels == {"one": 1, "two": 2, "three": 3, "forth": 4}
    assert core.modes == {"sweep": 0, "mop": 1, "sweep_and_mop": 2}


def test_v66_room_clean_uses_start_room_sweep() -> None:
    room = get_profile("roidmi.vacuum.v66").room_clean

    assert room.room_ids == Prop(2, 9)
    assert room.start == Action(2, 3, in_piid=9)
    assert room.start_area_sweep == Action(14, 1, in_piids=(1, 2))
    assert room.area_sweep_mode == 2


def test_v66_consumables_and_dock() -> None:
    profile = get_profile("roidmi.vacuum.v66")

    assert isinstance(profile.consumables, DreameConsumablesCapability)
    life = consumable_life_props(profile.consumables)
    assert life["filter_life"] == Prop(10, 1)
    assert life["main_brush_life"] == Prop(11, 2)
    assert life["side_brush_life"] == Prop(12, 2)
    assert life["mop_life"] == Prop(16, 2)
    assert life["sensor_life"] == Prop(15, 2)
    assert profile.consumables.reset_sensor == Action(15, 1)
    assert isinstance(profile.base_station, BaseStationCapability)
    assert profile.base_station.empty_dust_bin == Action(8, 6)
    assert profile.base_station.dust_collection_frequency == Prop(8, 2)
    # work-station-freq range is 0..3 (0 = off, n = every n-th clean).
    assert sorted(profile.base_station.dust_collection_frequencies.values()) == [0, 1, 2, 3]
    assert profile.base_station.back_clean_freq == Prop(17, 9)
    assert profile.base_station.set_back_clean_freq == Action(17, 3, in_piid=9)
    assert profile.base_station.back_clean_freqs == {"6_min": 6, "9_min": 9, "12_min": 12}


def test_v66_every_consumable_has_a_reset() -> None:
    from spec.types import consumable_reset_actions

    resets = consumable_reset_actions(get_profile("roidmi.vacuum.v66").consumables)
    assert resets == {
        "main_brush": Action(11, 1),
        "side_brush": Action(12, 1),
        "filter": Action(10, 1),
        "mop": Action(16, 1),
        "sensor": Action(15, 1),
    }


def test_other_roidmi_models_stay_unsupported() -> None:
    for model in ("roidmi.vacuum.r1b", "roidmi.vacuum.v60", "roidmi.vacuum.sdj60", "roidmi.vacuum.v62"):
        assert is_supported(model) is False, model


def test_roidmi_map_id_reads_the_json_trailer() -> None:
    import map_parsers

    blob = b"\x00" * 16 + b"\x01\x02\x7f" + b'{"width":2,"height":1,"mapId":1688842369}'
    assert map_parsers.roidmi_map_id(blob) == 1688842369
    assert map_parsers.roidmi_map_id(b"\x00\x7f{\"width\":2}") is None
    assert map_parsers.roidmi_map_id(b"no trailer") is None
