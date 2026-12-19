"""Pure registry/spec integrity tests."""
from __future__ import annotations

import pytest

from spec.registry import MODEL_PROFILES, card_baseline_gaps, get_profile, is_supported
from spec.types import Action, Prop

_ACTIVITIES = {"cleaning", "paused", "idle", "returning", "docked", "error"}
_VALUE_TABLES = ("fan_speeds", "water_levels", "modes", "sweep_types")


@pytest.mark.parametrize("model", sorted(MODEL_PROFILES))
def test_every_registered_model_resolves(model: str) -> None:
    assert get_profile(model) is MODEL_PROFILES[model]


def test_unknown_model_resolves_to_none_and_is_not_supported() -> None:
    assert get_profile("roborock.vacuum.a01") is None
    assert is_supported("roborock.vacuum.a01") is False


def test_ov31gl_exposes_verified_base_station_capability() -> None:
    profile = get_profile("xiaomi.vacuum.ov31gl")

    assert profile is not None
    assert profile.core is not None
    assert profile.core.sweep_type is None
    assert profile.consumables is None
    assert profile.max_properties == 5
    assert profile.room_clean is not None
    assert profile.room_clean.start == Action(2, 16, in_piid=15, named_inputs=True)
    assert profile.base_station is not None
    assert profile.base_station.working_status == Prop(2, 18)
    assert profile.base_station.auto_mop_dry == Prop(2, 34)
    assert profile.base_station.drying_times == {
        "2_hours": 1,
        "3_hours": 2,
        "4_hours": 3,
    }
    assert profile.base_station.start_drying == Action(2, 20)
    assert profile.base_station.stop_drying == Action(2, 32)
    assert profile.base_station.start_mop_wash == Action(2, 19)
    assert profile.base_station.empty_dust_bin == Action(2, 18)


def test_ov51gl_resolves_card_baseline_with_ov21gl_consumables() -> None:
    profile = get_profile("xiaomi.vacuum.ov51gl")

    assert is_supported("xiaomi.vacuum.ov51gl")
    assert card_baseline_gaps(profile) == ()
    assert profile is not None
    assert profile.consumables == get_profile("xiaomi.vacuum.ov21gl").consumables
    assert profile.consumables.dust_bag_life == Prop(19, 1)
    assert profile.room_clean is not None
    assert profile.room_clean.room_ids == Prop(2, 15)
    assert profile.room_clean.start == Action(2, 16, in_piid=15)
    assert profile.core.water_levels == {"level1": 1, "level2": 2, "level3": 3}
    assert get_profile("xiaomi.vacuum.ov21gl").core.water_levels["off"] == 0
    assert get_profile("xiaomi.vacuum.ov21cn").core.water_levels["off"] == 0


def test_e101gb_resolves_card_baseline_without_consumables() -> None:
    profile = get_profile("xiaomi.vacuum.e101gb")

    assert is_supported("xiaomi.vacuum.e101gb")
    assert card_baseline_gaps(profile) == ()
    assert profile is not None
    assert profile.profile_id == "xiaomi.e101gb"
    assert profile.consumables is None
    assert profile.room_clean is not None
    assert profile.room_clean.room_ids == Prop(2, 15)
    assert profile.room_clean.start == Action(2, 16, in_piid=15)


def test_s40_resolves_with_documented_actions_and_without_dock_controls() -> None:
    model = "xiaomi.vacuum.ov81gl"
    profile = get_profile(model)

    assert is_supported(model)
    assert profile.profile_id == "xiaomi.ov81gl"
    assert profile.core is get_profile("xiaomi.vacuum.ov71gl").core
    assert profile.room_clean.room_ids == Prop(2, 15)
    assert profile.room_clean.start == Action(2, 16, in_piid=15)
    assert profile.zone_sweep.start == Action(2, 37, in_piid=12)
    assert profile.base_station is None
    assert profile.consumables.mop_life == Prop(9, 1)
    assert profile.consumables.dust_bag_life is None


def test_pv21cn_resolves_card_baseline_without_mop_mode() -> None:
    profile = get_profile("xiaomi.vacuum.pv21cn")

    assert is_supported("xiaomi.vacuum.pv21cn")
    assert card_baseline_gaps(profile) == ()
    assert profile is not None
    assert profile.core is not None
    assert profile.core.modes == {"sweep": 1, "sweep_mop": 3, "sweep_before_mopping": 4}
    assert profile.consumables is not None
    assert profile.consumables.main_brush_life == Prop(12, 1)
    assert profile.consumables.side_brush_life == Prop(13, 1)
    assert profile.consumables.filter_life == Prop(14, 1)
    assert profile.consumables.dust_bag_life == Prop(19, 1)
    assert profile.consumables.mop_life == Prop(24, 1)
    assert profile.room_clean is not None
    assert profile.room_clean.room_ids == Prop(2, 15)
    assert profile.room_clean.start == Action(2, 16, in_piid=15)


def test_ov21cn_resolves_card_baseline_without_consumables() -> None:
    profile = get_profile("xiaomi.vacuum.ov21cn")

    assert is_supported("xiaomi.vacuum.ov21cn")
    assert card_baseline_gaps(profile) == ()
    assert profile is not None
    assert profile.core is get_profile("xiaomi.vacuum.ov21gl").core
    assert profile.consumables is None
    assert profile.room_clean is not None
    assert profile.room_clean.room_ids == Prop(2, 15)
    assert profile.room_clean.start == Action(2, 16, in_piid=15)


@pytest.mark.parametrize(
    ("model", "supported"),
    [
        ("viomi.vacuum.v8", False),
        ("xiaomi.vacuum.pv32cn", True),
    ],
)
def test_requested_model_support_matches_its_spec(model: str, supported: bool) -> None:
    assert is_supported(model) is supported
    if supported:
        assert card_baseline_gaps(get_profile(model)) == ()


def test_registry_counts_match_card_baseline() -> None:
    supported = [model for model in MODEL_PROFILES if is_supported(model)]
    rejected = [model for model in MODEL_PROFILES if not is_supported(model)]

    assert len(MODEL_PROFILES) == 102
    assert len(supported) == 88
    assert len(rejected) == 14


def test_distinct_core_count_matches_promoted_profiles() -> None:
    cores = {repr(profile.core) for profile in MODEL_PROFILES.values() if profile.core}

    assert len(cores) == 28


def test_registered_profiles_include_spec_notes() -> None:
    profiles = {id(profile): profile for profile in MODEL_PROFILES.values()}
    for profile in profiles.values():
        assert profile.notes
        assert all(
            note.startswith("urn:miot-spec-v2:device:vacuum:")
            for note in profile.notes
        )


@pytest.mark.parametrize(("model", "profile"), sorted(MODEL_PROFILES.items()))
def test_core_policy_for_registered_models(model: str, profile) -> None:
    if model.startswith("roidmi."):
        assert profile.core is None
        assert card_baseline_gaps(profile) == ("core",)
        assert is_supported(model) is False
        return

    assert profile.core is not None


@pytest.mark.parametrize(("model", "profile"), sorted(MODEL_PROFILES.items()))
def test_support_gate_matches_card_baseline(model: str, profile) -> None:
    assert is_supported(model) is (not card_baseline_gaps(profile))


@pytest.mark.parametrize(("model", "profile"), sorted(MODEL_PROFILES.items()))
def test_value_tables_are_unambiguous(model: str, profile) -> None:
    core = profile.core
    if core is None:
        return

    for table_name in _VALUE_TABLES:
        table = getattr(core, table_name)
        if not table:
            continue
        assert all(isinstance(key, str) and key for key in table), (model, table_name)
        assert all(isinstance(value, int) for value in table.values()), (
            model,
            table_name,
        )
        assert len(set(table.values())) == len(table), (model, table_name)


@pytest.mark.parametrize(("model", "profile"), sorted(MODEL_PROFILES.items()))
def test_status_maps_use_home_assistant_activities(model: str, profile) -> None:
    core = profile.core
    if core is None:
        return

    assert core.status_map, model
    assert set(core.status_map.values()) <= _ACTIVITIES


@pytest.mark.parametrize(
    ("model", "zone_sweep"),
    [
        ("xiaomi.vacuum.c102gl", None),
        ("xiaomi.vacuum.c102cn", None),
    ],
)
def test_c102_zone_clean_follows_its_spec(model: str, zone_sweep) -> None:
    assert get_profile(model).zone_sweep == zone_sweep
