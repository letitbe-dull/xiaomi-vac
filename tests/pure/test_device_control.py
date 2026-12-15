"""Pure tests for IjaiVacuumDevice control calls."""
from __future__ import annotations

import pytest

from .helpers import FakeMiotDevice, load_device_module


def _last_calls():
    return FakeMiotDevice.instances[-1].calls


def test_start_stop_and_return_home_use_core_actions(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    assert (device.core.start.siid, device.core.start.aiid) == (2, 1)
    assert (device.core.stop.siid, device.core.stop.aiid) == (2, 2)
    assert (device.core.charge.siid, device.core.charge.aiid) == (3, 1)

    device.start()
    device.stop()
    device.return_home()

    assert _last_calls() == [
        ("action", 2, 1, []),
        ("action", 2, 2, []),
        ("action", 3, 1, []),
    ]


def test_device_passes_an_explicit_empty_mapping(monkeypatch):
    device_mod = load_device_module(monkeypatch)

    device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    assert FakeMiotDevice.instances[-1].mapping == {}


def test_pause_falls_back_to_stop_when_no_pause_action(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    assert device.core.pause is None

    device.pause()

    assert _last_calls() == [("action", device.core.stop.siid, device.core.stop.aiid, [])]


def test_pause_uses_real_pause_action_when_present(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "viomi.vacuum.v12")

    assert device.core.pause is not None

    device.pause()

    assert _last_calls() == [
        ("action", device.core.pause.siid, device.core.pause.aiid, [])
    ]


def test_base_station_controls_use_profile_actions(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "xiaomi.vacuum.ov31gl")

    device.set_auto_mop_dry(True)
    device.set_drying_time("3_hours")
    device.start_drying()
    device.stop_drying()
    device.start_mop_wash()
    device.empty_dust_bin()

    assert _last_calls() == [
        ("set", 2, 34, True),
        ("set", 2, 31, 2),
        ("action", 2, 20, []),
        ("action", 2, 32, []),
        ("action", 2, 19, []),
        ("action", 2, 18, []),
    ]


def test_set_fan_speed_uses_value_table(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    device.set_fan_speed("standard")

    assert _last_calls() == [
        (
            "set",
            device.core.fan_speed.siid,
            device.core.fan_speed.piid,
            device.core.fan_speeds["standard"],
        )
    ]


def test_set_fan_speed_rejects_unknown_label(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    with pytest.raises(KeyError):
        device.set_fan_speed("Turbo Plus")

    assert _last_calls() == []


def test_clean_segments_uses_v17_room_clean_action(monkeypatch):
    """set-room-clean (7/3) takes map room ids as a CSV STRING; the
    start-room-sweep action (2/7) wants Mijia ids and fails with map ids
    (verified on v17 hardware, issue #7)."""
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    device.clean_segments([10, 12])

    assert _last_calls() == [("action", 7, 3, ["10,12", 0, 1])]


def test_clean_segments_uses_v3_room_clean_action(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")

    device.clean_segments([10, 12])

    assert _last_calls() == [("action", 7, 3, ["10,12", 0, 1])]


def test_ov31gl_room_clean_uses_named_input(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "xiaomi.vacuum.ov31gl")

    device.clean_segments([32])

    assert _last_calls() == [
        (
            "send",
            "action",
            {
                "did": "call-2-16",
                "siid": 2,
                "aiid": 16,
                "in": [{"piid": 15, "value": "32"}],
            },
        )
    ]


def test_r2211o_room_clean_uses_start_custom_selects(monkeypatch):
    """start-room-sweep (2/3) ACKs but no-ops on r2211o (issue #83); the
    start-custom action (4/1) with status 18 and a selects payload cleans."""
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "dreame.vacuum.r2211o")

    device.clean_segments([5, 7])

    assert _last_calls() == [
        (
            "send",
            "action",
            {
                "did": "call-4-1",
                "siid": 4,
                "aiid": 1,
                "in": [
                    {"piid": 1, "value": 18},
                    {"piid": 10, "value": '{"selects":[[5,1,1,1,1],[7,1,1,1,2]]}'},
                ],
            },
        )
    ]


@pytest.mark.parametrize(
    "model",
    ["ijai.vacuum.v17", "ijai.vacuum.v18", "ijai.vacuum.v19", "xiaomi.vacuum.d106gl"],
)
def test_clean_zone_sets_piid_keyed_zone_then_starts(monkeypatch, model):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", model)

    device.clean_zone(-1.5, 2.25, -0.5, 3.0)

    assert _last_calls() == [
        (
            "action",
            9,
            8,
            [{"piid": 2, "value": "-1.5000,2.2500,-1.5000,3.0000,-0.5000,3.0000,-0.5000,2.2500"}],
        ),
        ("action", 9, 3, []),
    ]


@pytest.mark.parametrize(
    "zone",
    [(-0.5, 3.0, -1.5, 2.25), (-1.5, 3.0, -0.5, 2.25), (-0.5, 2.25, -1.5, 3.0)],
)
def test_ijai_clean_zone_normalises_corners_to_min_max(monkeypatch, zone):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")

    device.clean_zone(*zone)

    assert _last_calls()[0] == (
        "action",
        9,
        8,
        [{"piid": 2, "value": "-1.5000,2.2500,-1.5000,3.0000,-0.5000,3.0000,-0.5000,2.2500"}],
    )


def test_clean_zone_rejects_unverified_point_zone_profile(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")

    assert device.zone_clean_action() is None
    with pytest.raises(ValueError):
        device.clean_zone(0.0, 0.0, 1.0, 1.0)


_X20_MODELS = [
    "xiaomi.vacuum.c107",
    "xiaomi.vacuum.d101",
    "xiaomi.vacuum.d102ev",
    "xiaomi.vacuum.d102gl",
    "xiaomi.vacuum.d109gl",
    "xiaomi.vacuum.ov21gl",
]


@pytest.mark.parametrize("model", _X20_MODELS)
def test_x20_clean_zone_sends_one_zone_sweep_action(monkeypatch, model):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", model)

    device.clean_zone(0.82, 0.88, 2.66, 2.925)

    assert _last_calls() == [
        (
            "action",
            2,
            37,
            ['[{"blocks_region":[820,2925,820,880,2660,880,2660,2925],"blocks_attr":0}]'],
        )
    ]


@pytest.mark.parametrize(
    ("zone", "region"),
    [
        ((2.66, 2.925, 0.82, 0.88), "[820,2925,820,880,2660,880,2660,2925]"),
        ((2.66, 0.88, 0.82, 2.925), "[820,2925,820,880,2660,880,2660,2925]"),
        ((-1.5, 2.25, -0.5, 3.0), "[-1500,3000,-1500,2250,-500,2250,-500,3000]"),
        ((-0.5, 3.0, -1.5, 2.25), "[-1500,3000,-1500,2250,-500,2250,-500,3000]"),
    ],
)
def test_x20_clean_zone_normalises_corners_to_min_max(monkeypatch, zone, region):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "xiaomi.vacuum.d102gl")

    device.clean_zone(*zone)

    assert _last_calls() == [
        ("action", 2, 37, [f'[{{"blocks_region":{region},"blocks_attr":0}}]'])
    ]


@pytest.mark.parametrize("model", ["xiaomi.vacuum.ov31gl", "dreame.vacuum.p2008"])
def test_clean_zone_rejects_models_without_a_zone_capability(monkeypatch, model):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", model)

    assert device.zone_clean_action() is None
    with pytest.raises(ValueError):
        device.clean_zone(0.0, 0.0, 1.0, 1.0)
    assert _last_calls() == []


def test_request_map_upload_prefers_upload_by_mapid_ii(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")

    device.request_map_upload(7)

    assert _last_calls() == [("action", 10, 14, [7])]


def test_request_map_upload_falls_back_to_upload_by_mapid(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")
    FakeMiotDevice.action_results[(10, 14)] = RuntimeError("-1")

    device.request_map_upload(7)

    assert _last_calls() == [
        ("action", 10, 14, [7]),
        ("action", 10, 2, [7]),
    ]


def test_map_upload_actions_lists_upload_by_mapid_ii_then_upload_by_mapid(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")

    assert [(a.siid, a.aiid) for a in device.map_upload_actions()] == [(10, 14), (10, 2)]
    assert _last_calls() == []


def test_map_upload_actions_rejects_a_model_without_map_upload(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "dreame.vacuum.p2008")

    with pytest.raises(ValueError):
        device.map_upload_actions()


def test_map_list_parses_map_list_output(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")
    action = device.profile.map.get_map_list
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {
            "out": [{"piid": 4, "value": '[{"name": "Home", "id": 1, "cur": 1}]'}]
        }
    }

    assert device.map_list() == [{"name": "Home", "id": 1, "cur": 1}]


def test_map_list_returns_empty_for_bad_json(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")
    action = device.profile.map.get_map_list
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {"out": [{"piid": 4, "value": "not json"}]}
    }

    assert device.map_list() == []


def test_map_list_returns_empty_for_non_list_map_capability(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "dreame.vacuum.p2008")

    assert device.map_list() == []
    assert _last_calls() == []


def test_map_list_reads_viomi_out_piid_11(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "viomi.vacuum.v12")
    action = device.profile.map.get_map_list
    assert action.out_piids == (11,)
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {
            "out": [{"piid": 11, "value": '[{"name": "Home", "id": 1, "cur": true}]'}]
        }
    }

    assert device.map_list() == [{"name": "Home", "id": 1, "cur": True}]


def test_map_list_rejects_viomi_v15_array_of_arrays(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "viomi.vacuum.v15")
    action = device.profile.map.get_map_list
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {
            "out": [{"piid": 11, "value": '[["bkmap", "record", 1620954322, "Map 1", 1]]'}]
        }
    }

    assert device.map_list() == []


def test_map_list_rejects_non_dict_items(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")
    action = device.profile.map.get_map_list
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {"out": [{"piid": 4, "value": '["Home", "Office"]'}]}
    }

    assert device.map_list() == []


def test_map_list_unwraps_viomi_v22_dict_and_flags_curmapid(monkeypatch):
    """A {"curmapid","map_list","uid"} wrapper is flattened with "cur" derived from curmapid."""
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "viomi.vacuum.v22")
    action = device.profile.map.get_map_list
    out_piid = action.out_piids[0]
    FakeMiotDevice.action_results = {
        (action.siid, action.aiid): {
            "out": [{
                "piid": out_piid,
                "value": (
                    '{"curmapid": 2, "uid": 12345, "map_list": '
                    '[{"name": "Downstairs", "id": 1}, {"name": "Upstairs", "id": 2}, '
                    '{"name": "broken"}, 7]}'
                ),
            }]
        }
    }

    assert device.map_list() == [
        {"name": "Downstairs", "id": 1, "cur": False},
        {"name": "Upstairs", "id": 2, "cur": True},
    ]


def test_status_batches_reads_at_profile_max_properties_on_legacy_v3(monkeypatch):
    """v3 (IJAI_CORE_LEGACY) rejects large batches; profile caps the chunk at 5."""
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")
    status_prop = device.core.status
    FakeMiotDevice.property_values = {(status_prop.siid, status_prop.piid): 5}

    device.status()

    assert device.profile.max_properties == 5
    assert FakeMiotDevice.instances[-1].batch_max_properties == [5]


def test_status_sends_unbatched_read_on_v17(monkeypatch):
    """v17 has no max_properties cap — the whole poll goes in one call."""
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v17")
    status_prop = device.core.status
    FakeMiotDevice.property_values = {(status_prop.siid, status_prop.piid): 5}

    device.status()

    assert device.profile.max_properties is None
    assert FakeMiotDevice.instances[-1].batch_max_properties == [None]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (0, "idle"),
        (1, "drying"),
        (2, "washing_mops"),
        (3, "dust_collection"),
        (99, "unknown"),
    ],
)
def test_base_station_status_maps_working_mode(monkeypatch, mode, expected):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "xiaomi.vacuum.ov31gl")
    FakeMiotDevice.property_values = {
        (2, 2): 14,
        (2, 18): f'{{"mode": {mode}}}',
    }

    assert device.status().base_station_status == expected


def test_base_station_status_reads_tanks_and_drying(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "xiaomi.vacuum.ov31gl")
    FakeMiotDevice.property_values = {
        (2, 2): 14,
        (2, 31): 2,
        (2, 34): True,
        (2, 88): 40,
        (2, 90): 75,
        (2, 97): 1,
        (2, 98): 0,
    }

    status = device.status()

    assert status.drying_time == 2
    assert status.auto_mop_dry is True
    assert status.drying_progress == 40
    assert status.dry_left_time == 75
    assert status.sewage_tank_status == 1
    assert status.water_tank_status == 0
    assert FakeMiotDevice.instances[-1].batch_max_properties == [5]


def test_unsupported_property_and_action_raise_value_error(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "dreame.vacuum.p2008")

    with pytest.raises(ValueError):
        device.set_alarm(True)


def test_roidmi_v66_dust_collection_frequency_and_sensor_life(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")
    FakeMiotDevice.property_values = {
        (2, 1): 6,
        (8, 2): 2,
        (15, 2): 86,
    }

    status = device.status()
    assert status.dust_collection_frequency == 2
    assert status.sensor_life == 86

    device.set_dust_collection_frequency("every_3rd_clean")
    assert _last_calls()[-1] == ("set", 8, 2, 3)


def test_roidmi_v66_reset_consumable_calls_its_action(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")

    device.reset_consumable("sensor")
    device.reset_consumable("filter")

    assert _last_calls()[-2:] == [("action", 15, 1, []), ("action", 10, 1, [])]


def test_roidmi_v66_back_clean_freq_keeps_the_device_unit(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")

    FakeMiotDevice.property_values = {(2, 1): 6, (17, 9): 12}
    assert device.status().back_clean_freq == 12
    device.set_back_clean_freq("9_min")
    assert _last_calls()[-1] == ("action", 17, 3, [9])

    FakeMiotDevice.property_values = {(2, 1): 6, (17, 9): 720}
    assert device.status().back_clean_freq == 12
    device.set_back_clean_freq("6_min")
    assert _last_calls()[-1] == ("action", 17, 3, [360])


def test_roidmi_v66_room_clean_uses_area_sweep_with_map_id(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")

    device.clean_segments([2, 5], map_id=1688842369)

    assert _last_calls()[-1] == (
        "action", 14, 1, [2, '{"mapId":1688842369,"segmentId":[2,5]}']
    )


def test_roidmi_v66_room_clean_without_map_id_falls_back(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")

    device.clean_segments([2])

    assert _last_calls()[-1] == ("action", 2, 3, ["2"])


def test_roidmi_v66_back_clean_freq_params_for_cloud_route(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")

    action, params = device.back_clean_freq_params("9_min")

    assert (action.siid, action.aiid, params) == (17, 3, [9])


def test_roidmi_v66_spin_dry_mode_read_and_params(monkeypatch):
    device_mod = load_device_module(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "roidmi.vacuum.v66")
    FakeMiotDevice.property_values = {(2, 1): 6, (17, 11): 1}

    status = device.status()
    assert status.spin_dry_mode == 1
    assert status.spin_dry_mode_raw == 1

    action, params = device.spin_dry_mode_params("dry")
    assert (action.siid, action.aiid, params) == (17, 4, [1])
