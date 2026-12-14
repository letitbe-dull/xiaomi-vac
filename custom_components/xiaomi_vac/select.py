"""Selects: fan speed, water level, cleaning mode, sweep type, dock settings, active map."""
from __future__ import annotations

import logging
from typing import cast

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import XiaomiConfigEntry
from .const import DOMAIN
from .coordinator import XiaomiVacuumCoordinator
from .map_coordinator import XiaomiMapCoordinator
from .spec.types import BaseStationCapability, MapCapability, SettingsCapability
from .vacuum import _cloud_device_action, _cloud_set_current_map, _has_cloud_session

# cur-lang (settings.language) is the device's SYSTEM/UI language, not the
# voice-pack language — the public MIoT spec restricts it to exactly these
# four codes. The app's "Voice packet" screen is a separate feature (the
# Voice service's target-voice/download-voice), not writable through this
# property; see VoicePack sensor in sensor.py for the read-only equivalent.
_SYSTEM_LANGUAGE_OPTIONS = ["de", "en", "ru", "zh"]

# Serialise commands to the device (one MIoT write at a time).
PARALLEL_UPDATES = 1

_LOGGER = logging.getLogger(__name__)

# (key, core attr holding {name: raw}, VacuumStatus attr with current raw, device setter)
SELECTS = (
    ("fan_speed", "fan_speeds", "fan_speed_raw", "set_fan_speed"),
    ("water_level", "water_levels", "water_level_raw", "set_water_level"),
    ("mode", "modes", "mode_raw", "set_mode"),
    ("sweep_type", "sweep_types", "sweep_type_raw", "set_sweep_type"),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: XiaomiConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data.control
    core = coordinator.device.core
    # Build only the selects whose core value table exists for this model —
    # no empty "sweep type" dropdown on a model that lacks it (e.g. dreame).
    entities: list[SelectEntity] = [
        XiaomiVacuumSelect(coordinator, entry, *cfg)
        for cfg in SELECTS
        if getattr(core, cfg[1])
    ]

    base = coordinator.device.profile.base_station
    if (
        isinstance(base, BaseStationCapability)
        and base.drying_time is not None
        and base.drying_times
    ):
        entities.append(DryingTimeSelect(coordinator, entry))
    if (
        isinstance(base, BaseStationCapability)
        and base.dust_collection_frequency is not None
        and base.dust_collection_frequencies
    ):
        entities.append(DustCollectionFrequencySelect(coordinator, entry))
    if (
        isinstance(base, BaseStationCapability)
        and base.back_clean_freq is not None
        and base.set_back_clean_freq is not None
        and base.back_clean_freqs
    ):
        entities.append(BackCleanFreqSelect(coordinator, entry))
    if (
        isinstance(base, BaseStationCapability)
        and base.spin_dry_mode is not None
        and base.set_spin_dry_mode is not None
        and base.spin_dry_modes
    ):
        entities.append(SpinDryModeSelect(coordinator, entry))

    map_coordinator = entry.runtime_data.map
    cap = coordinator.device.profile.map
    if (
        map_coordinator is not None
        and isinstance(cap, MapCapability)
        and cap.set_current_map is not None
        and cap.get_map_list is not None
    ):
        entities.append(XiaomiActiveMapSelect(map_coordinator, entry))

    settings = coordinator.device.profile.settings
    if isinstance(settings, SettingsCapability) and settings.language is not None:
        entities.append(SystemLanguageSelect(coordinator, entry))

    async_add_entities(entities)


class XiaomiVacuumSelect(CoordinatorEntity[XiaomiVacuumCoordinator], SelectEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key, spec_attr, status_attr, setter):
        super().__init__(coordinator)
        self._key = key
        self._status_attr = status_attr
        self._setter = setter
        self._options_map: dict[str, int] = getattr(coordinator.device.core, spec_attr)
        self._reverse = {v: k for k, v in self._options_map.items()}
        self._attr_translation_key = key
        self._attr_options = list(self._options_map)
        base = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    @property
    def current_option(self) -> str | None:
        return self._reverse.get(getattr(self.coordinator.data, self._status_attr))

    async def async_select_option(self, option: str) -> None:
        setter = getattr(self.coordinator.device, self._setter)
        await self.hass.async_add_executor_job(setter, option)
        await self.coordinator.async_request_refresh()


class DryingTimeSelect(CoordinatorEntity[XiaomiVacuumCoordinator], SelectEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "drying_time"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        base_capability = cast(
            BaseStationCapability, coordinator.device.profile.base_station
        )
        self._options_map = base_capability.drying_times
        self._attr_options = list(self._options_map)
        base = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base}_drying_time"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    @property
    def current_option(self) -> str | None:
        raw = self.coordinator.data.drying_time
        return next(
            (option for option, value in self._options_map.items() if value == raw),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        await self.hass.async_add_executor_job(
            self.coordinator.device.set_drying_time, option
        )
        await self.coordinator.async_request_refresh()


class DustCollectionFrequencySelect(
    CoordinatorEntity[XiaomiVacuumCoordinator], SelectEntity
):
    _attr_has_entity_name = True
    _attr_translation_key = "dust_collection_frequency"
    _attr_icon = "mdi:delete-restore"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        base_capability = cast(
            BaseStationCapability, coordinator.device.profile.base_station
        )
        self._options_map = base_capability.dust_collection_frequencies
        self._attr_options = list(self._options_map)
        base = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base}_dust_collection_frequency"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    @property
    def current_option(self) -> str | None:
        raw = self.coordinator.data.dust_collection_frequency
        return next(
            (option for option, value in self._options_map.items() if value == raw),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        await self.hass.async_add_executor_job(
            self.coordinator.device.set_dust_collection_frequency, option
        )
        await self.coordinator.async_request_refresh()


class _DockSettingSelect(CoordinatorEntity[XiaomiVacuumCoordinator], SelectEntity):
    """Dock setting with a read prop and a set action (roidmi basestation).

    The robot relays these actions to the dock and answers -9999 "user ack
    timeout" locally (seen on roidmi.v66 hardware), so the cloud action route
    the app uses goes first; local is the fallback.
    """

    _attr_has_entity_name = True
    _status_attr: str
    _options_attr: str
    _params_method: str
    _local_method: str
    _label: str

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        base_capability = cast(
            BaseStationCapability, coordinator.device.profile.base_station
        )
        self._options_map: dict[str, int] = getattr(base_capability, self._options_attr)
        self._attr_options = list(self._options_map)
        base = entry.unique_id or entry.entry_id
        self._entry = entry
        self._attr_unique_id = f"{base}_{self._attr_translation_key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    @property
    def current_option(self) -> str | None:
        raw = getattr(self.coordinator.data, self._status_attr)
        return next(
            (option for option, value in self._options_map.items() if value == raw),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        device = self.coordinator.device
        data = self._entry.data
        if _has_cloud_session(data):
            action, params = getattr(device, self._params_method)(option)
            try:
                await self.hass.async_add_executor_job(
                    _cloud_device_action, data, action, params
                )
                await self.coordinator.async_request_refresh()
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "%s: cloud %s change failed, trying local: %s",
                    device.model,
                    self._label,
                    err,
                )
        try:
            await self.hass.async_add_executor_job(
                getattr(device, self._local_method), option
            )
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"Changing the {self._label} failed: {err}") from err
        await self.coordinator.async_request_refresh()


class BackCleanFreqSelect(_DockSettingSelect):
    """Mop back-wash interval: how often the robot returns to rinse the mop."""

    _attr_translation_key = "back_clean_freq"
    _attr_icon = "mdi:water-sync"
    _status_attr = "back_clean_freq"
    _options_attr = "back_clean_freqs"
    _params_method = "back_clean_freq_params"
    _local_method = "set_back_clean_freq"
    _label = "back-wash interval"


class SpinDryModeSelect(_DockSettingSelect):
    """Mop water volume after washing (app: Dry / Standard)."""

    _attr_translation_key = "spin_dry_mode"
    _attr_icon = "mdi:water-percent"
    _status_attr = "spin_dry_mode"
    _options_attr = "spin_dry_modes"
    _params_method = "spin_dry_mode_params"
    _local_method = "set_spin_dry_mode"
    _label = "mop water volume"

    @property
    def extra_state_attributes(self) -> dict:
        # The spec has no value list for this prop; the raw value lets the
        # dry/standard mapping be checked against the app.
        return {"raw_value": self.coordinator.data.spin_dry_mode_raw}


def _map_label(m: dict) -> str:
    """Label for a get-map-list entry ({name,id,cur})."""
    return m.get("name") or f"Map {m['id']}"


class XiaomiActiveMapSelect(CoordinatorEntity[XiaomiMapCoordinator], SelectEntity):
    """Switch the vacuum's active map.

    Populated from `get-map-list` (via the coordinator's `map_list_meta`), NOT
    from decrypted map data — so the dropdown lists and switches maps even when
    the current cloud upload is undecryptable ("Key B"). Switching serves the
    new map from cache immediately when a readable copy exists.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "active_map"

    def __init__(self, coordinator: XiaomiMapCoordinator, entry: XiaomiConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        base = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base}_active_map"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    def _maps(self) -> list[dict]:
        return self.coordinator.map_list_meta

    @property
    def available(self) -> bool:
        # Available whenever we know the map list, regardless of whether the
        # active map's upload currently decrypts (a Key-B active map must not
        # make the switch control disappear — that's when you need it most).
        return bool(self._maps())

    @property
    def options(self) -> list[str]:
        return [_map_label(m) for m in self._maps()]

    @property
    def current_option(self) -> str | None:
        return next((_map_label(m) for m in self._maps() if m.get("cur")), None)

    async def async_select_option(self, option: str) -> None:
        target = next((m for m in self._maps() if _map_label(m) == option), None)
        if target is None:
            return
        map_id = int(target["id"])
        data = self._entry.data
        if _has_cloud_session(data):
            # ijai proven, xiaomi inferred, viomi/dreame/roidmi best-effort-unverified — plan v1.2.2
            try:
                await self.hass.async_add_executor_job(
                    _cloud_set_current_map, data, self.coordinator.device, map_id
                )
                _LOGGER.debug("%s: map-switch served via cloud", self.coordinator.device.model)
            except Exception as cloud_err:  # noqa: BLE001
                _LOGGER.warning(
                    "%s: cloud map-switch failed, falling back to local: %s",
                    self.coordinator.device.model,
                    cloud_err,
                )
                await self.hass.async_add_executor_job(
                    self.coordinator.device.set_current_map, map_id
                )
                _LOGGER.debug("%s: map-switch served via local", self.coordinator.device.model)
        else:
            await self.hass.async_add_executor_job(
                self.coordinator.device.set_current_map, map_id
            )
            _LOGGER.debug(
                "%s: map-switch served via local (no cloud session)",
                self.coordinator.device.model,
            )
        await self.coordinator.async_request_map_upload(map_id)
        await self.coordinator.async_request_refresh()


class SystemLanguageSelect(CoordinatorEntity[XiaomiVacuumCoordinator], SelectEntity):
    """Device system/UI language (settings.language / cur-lang)."""

    _attr_has_entity_name = True
    _attr_translation_key = "system_language"
    _attr_options = _SYSTEM_LANGUAGE_OPTIONS

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        base = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base}_language"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, base)})

    @property
    def current_option(self) -> str | None:
        return self.coordinator.data.language_raw

    async def async_select_option(self, option: str) -> None:
        await self.hass.async_add_executor_job(
            self.coordinator.device.set_language, option
        )
        await self.coordinator.async_request_refresh()
