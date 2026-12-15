"""Local MIoT client for ijai-family vacuums (synchronous; wrap in executor under HA)."""
from __future__ import annotations

import re

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from miio import MiotDevice

from .spec.registry import card_baseline_gaps, get_profile
from .spec.types import (
    CoreCapability,
    MapCapability,
    ModelProfile,
    consumable_life_props,
    consumable_reset_actions,
)

_LOGGER = logging.getLogger(__name__)


class DeviceCommunicationError(Exception):
    """Raised when a required device property cannot be read."""


# Length range for the wifi serial that seeds the map AES key. Firmware isn't
# consistent here — v3 reports 19, the old code only allowed 18 or 20 — so this
# is a range rather than a whitelist (issue #4).
_WIFI_SN_MIN_LEN = 16
_WIFI_SN_MAX_LEN = 24


_OWNER_UID_RE = re.compile(r';(\d+)"')


def parse_reported_owner_uid(raw) -> str | None:
    """Pull the owner uid out of a siid 7/piid 45 value.

    @param raw: the property value, a bracketed list rendered as a string that
        carries one "<serial>;<uid>" element.
    @returns: the digits after ";" or None when the value has no such element.
    """
    found = _OWNER_UID_RE.search(str(raw or ""))
    return found.group(1) if found else None


def _is_wifi_sn(value: str) -> bool:
    head, slash, tail = value.partition("/")
    shape_ok = (head.isdigit() and tail.isalnum()) if slash else value.isalnum()
    return (
        _WIFI_SN_MIN_LEN <= len(value) <= _WIFI_SN_MAX_LEN
        and shape_ok
        and value == value.upper()
    )


@dataclass
class VacuumStatus:
    activity: str
    raw_status: int
    battery: int | None
    fault: int | None
    fan_speed_raw: int | None
    water_level_raw: int | None
    mode_raw: int | None
    sweep_type_raw: int | None
    repeat_raw: int | None
    alarm_raw: int | None
    volume_raw: int | None
    door_state_raw: int | None
    main_brush_life: int | None
    side_brush_life: int | None
    filter_life: int | None
    mop_life: int | None
    dust_bag_life: int | None
    detergent_life: int | None
    clean_area: int | None
    clean_time: int | None
    base_station_mode: int | None = None
    base_station_status: str | None = None
    drying_time: int | None = None
    drying_progress: int | None = None
    dry_left_time: int | None = None
    sewage_tank_status: int | None = None
    water_tank_status: int | None = None
    auto_mop_dry: bool | None = None
    language_raw: str | None = None
    voice_pack_raw: str | None = None
    sensor_life: int | None = None
    dust_collection_frequency: int | None = None
    back_clean_freq: int | None = None
    spin_dry_mode: int | None = None
    spin_dry_mode_raw: object = None


class IjaiVacuumDevice:
    """Thin wrapper over python-miio MiotDevice driven by a ModelProfile.

    Refuses to build for a model that has no profile or no runnable ``core``
    (rich-reference-only profiles, e.g. roidmi) — no blanket ijai fallback.
    """

    def __init__(self, host: str, token: str, model: str, timeout: int = 5):
        self.host = host
        self.token = token
        self.model = model
        profile = get_profile(model)
        if profile is None or profile.core is None:
            raise ValueError(f"{model} is not a runnable vacuum profile (no core)")
        gaps = card_baseline_gaps(profile)
        if gaps:
            raise ValueError(
                f"{model} does not satisfy the card baseline: {', '.join(gaps)}"
            )
        self.profile: ModelProfile = profile
        self.core: CoreCapability = profile.core
        self._dev = MiotDevice(host, token, mapping={}, timeout=timeout)

    # --- helpers ---------------------------------------------------------
    def _batch_get(self, props: list) -> dict:
        """Batch-read MIoT props in one (or chunked) get_properties call.

        Returns {Prop: value|None}; properties whose device code is non-zero map
        to None.  Raises DeviceCommunicationError on network/protocol failure.
        The chunk size is capped at self.profile.max_properties when set — use
        this for devices that reject large batches (e.g. IJAI_CORE_LEGACY).
        """
        if not props:
            return {}
        batch_size = self.profile.max_properties
        miio_props = [
            {"did": f"{p.siid}-{p.piid}", "siid": p.siid, "piid": p.piid}
            for p in props
        ]
        try:
            raw = self._dev.get_properties(
                miio_props, property_getter="get_properties", max_properties=batch_size
            )
        except Exception as ex:  # noqa: BLE001
            raise DeviceCommunicationError(
                f"Property batch read failed ({len(props)} props): {ex}"
            ) from ex
        value_map: dict[tuple[int, int], object] = {
            (r["siid"], r["piid"]): r.get("value")
            for r in raw
            if isinstance(r, dict) and r.get("code", -1) == 0
        }
        return {p: value_map.get((p.siid, p.piid)) for p in props}

    def _set(self, prop, value) -> None:
        if prop is None:
            raise ValueError(f"{self.model} does not support this property")
        self._dev.set_property_by(prop.siid, prop.piid, value)

    def _action(self, action, params=None) -> dict:
        if action is None:
            raise ValueError(f"{self.model} does not support this action")
        call_params = params or []
        if action.named_inputs:
            input_piids = action.in_piids or (
                (action.in_piid,) if action.in_piid is not None else ()
            )
            if len(input_piids) != len(call_params):
                raise ValueError(
                    f"Action {action.siid}/{action.aiid} expects "
                    f"{len(input_piids)} named inputs, got {len(call_params)}"
                )
            return self._dev.send(
                "action",
                {
                    "did": f"call-{action.siid}-{action.aiid}",
                    "siid": action.siid,
                    "aiid": action.aiid,
                    "in": [
                        {"piid": piid, "value": value}
                        for piid, value in zip(input_piids, call_params)
                    ],
                },
            )
        return self._dev.call_action_by(action.siid, action.aiid, call_params)

    # --- telemetry -------------------------------------------------------
    def status(self) -> VacuumStatus:
        c = self.core
        cons = self.profile.consumables
        base = self.profile.base_station
        settings = self.profile.settings
        language_prop = getattr(settings, "language", None) if settings is not None else None
        voice = self.profile.voice
        cur_voice_prop = getattr(voice, "cur_voice", None) if voice is not None else None
        life_props = consumable_life_props(cons)
        door_state = (
            getattr(cons, "door_state", None)
            if self.profile.profile_id == "ijai.v17"
            else None
        )
        # Batch all non-None props in one get_properties call (chunked when
        # profile.max_properties is set — e.g. IJAI_CORE_LEGACY devices).
        poll = [p for p in (
            c.status, c.battery, c.fault, c.fan_speed, c.water_level,
            c.mode, c.sweep_type, c.repeat, c.alarm, c.volume,
            *life_props.values(), door_state, language_prop, cur_voice_prop,
            base.working_status if base is not None else None,
            base.drying_progress if base is not None else None,
            base.dry_left_time if base is not None else None,
            base.drying_time if base is not None else None,
            base.sewage_tank_status if base is not None else None,
            base.water_tank_status if base is not None else None,
            base.auto_mop_dry if base is not None else None,
            base.dust_collection_frequency if base is not None else None,
            base.back_clean_freq if base is not None else None,
            base.spin_dry_mode if base is not None else None,
        ) if p is not None]
        vals = self._batch_get(poll)
        _raw = vals.get(c.status)
        try:
            raw = int(_raw)
        except (TypeError, ValueError) as ex:
            raise DeviceCommunicationError(
                f"Required property {c.status.siid}/{c.status.piid} read failed: "
                f"returned {_raw!r}"
            ) from ex
        return VacuumStatus(
            activity=c.status_map.get(raw, "idle"),
            raw_status=raw,
            battery=_as_int(vals.get(c.battery)),
            fault=_as_int(vals.get(c.fault)),
            fan_speed_raw=_as_int(vals.get(c.fan_speed)),
            water_level_raw=_as_int(vals.get(c.water_level)),
            mode_raw=_as_int(vals.get(c.mode)),
            sweep_type_raw=_as_int(vals.get(c.sweep_type)),
            repeat_raw=_as_int(vals.get(c.repeat)),
            alarm_raw=_as_int(vals.get(c.alarm)),
            volume_raw=_as_int(vals.get(c.volume)),
            door_state_raw=_as_int(vals.get(door_state)),
            language_raw=(
                str(vals[language_prop])
                if language_prop is not None and vals.get(language_prop) is not None
                else None
            ),
            voice_pack_raw=(
                str(vals[cur_voice_prop])
                if cur_voice_prop is not None and vals.get(cur_voice_prop) is not None
                else None
            ),
            main_brush_life=_as_int(vals.get(life_props.get("main_brush_life"))),
            side_brush_life=_as_int(vals.get(life_props.get("side_brush_life"))),
            filter_life=_as_int(vals.get(life_props.get("filter_life"))),
            mop_life=_as_int(vals.get(life_props.get("mop_life"))),
            dust_bag_life=_as_int(vals.get(life_props.get("dust_bag_life"))),
            detergent_life=_as_int(vals.get(life_props.get("detergent_life"))),
            sensor_life=_as_int(vals.get(life_props.get("sensor_life"))),
            clean_area=None,
            clean_time=None,
            base_station_mode=_base_station_mode(vals.get(base.working_status)) if base else None,
            base_station_status=_base_station_status(vals.get(base.working_status)) if base else None,
            drying_time=_as_int(vals.get(base.drying_time)) if base else None,
            drying_progress=_as_int(vals.get(base.drying_progress)) if base else None,
            dry_left_time=_as_int(vals.get(base.dry_left_time)) if base else None,
            sewage_tank_status=_as_int(vals.get(base.sewage_tank_status)) if base else None,
            water_tank_status=_as_int(vals.get(base.water_tank_status)) if base else None,
            auto_mop_dry=_as_bool(vals.get(base.auto_mop_dry)) if base else None,
            dust_collection_frequency=(
                _as_int(vals.get(base.dust_collection_frequency)) if base else None
            ),
            spin_dry_mode=_as_int(vals.get(base.spin_dry_mode)) if base else None,
            spin_dry_mode_raw=vals.get(base.spin_dry_mode) if base else None,
            back_clean_freq=self._back_clean_minutes(
                _as_int(vals.get(base.back_clean_freq)) if base else None
            ),
        )

    # --- control ---------------------------------------------------------
    def start(self) -> None:
        self._action(self.core.start)

    def stop(self) -> None:
        self._action(self.core.stop)

    def pause(self) -> None:
        self._action(self.core.pause if self.core.pause is not None else self.core.stop)

    def return_home(self) -> None:
        self._action(self.core.charge)

    def locate(self) -> None:
        if self.core.locate is not None:
            self._action(self.core.locate)
        elif self.core.alarm is not None:
            self.set_alarm(True)
        else:
            raise ValueError(f"{self.model} has no locate capability")

    def set_fan_speed(self, preset: str) -> None:
        self._set(self.core.fan_speed, self.core.fan_speeds[preset])

    def set_water_level(self, preset: str) -> None:
        self._set(self.core.water_level, self.core.water_levels[preset])

    def set_mode(self, preset: str) -> None:
        self._set(self.core.mode, self.core.modes[preset])

    def set_sweep_type(self, preset: str) -> None:
        self._set(self.core.sweep_type, self.core.sweep_types[preset])

    def set_repeat(self, on: bool) -> None:
        self._set(self.core.repeat, 1 if on else 0)

    def set_language(self, code: str) -> None:
        settings = self.profile.settings
        prop = getattr(settings, "language", None) if settings is not None else None
        self._set(prop, code)

    def set_alarm(self, on: bool) -> None:
        self._set(self.core.alarm, on)

    def set_volume(self, value: int) -> None:
        self._set(self.core.volume, int(value))

    def set_auto_mop_dry(self, on: bool) -> None:
        base = self.profile.base_station
        self._set(base.auto_mop_dry if base else None, on)

    def set_drying_time(self, option: str) -> None:
        base = self.profile.base_station
        if base is None or base.drying_time is None:
            raise ValueError(f"{self.model} does not support drying time")
        self._set(base.drying_time, base.drying_times[option])

    def set_dust_collection_frequency(self, option: str) -> None:
        base = self.profile.base_station
        if base is None or base.dust_collection_frequency is None:
            raise ValueError(f"{self.model} does not support dust collection frequency")
        self._set(
            base.dust_collection_frequency, base.dust_collection_frequencies[option]
        )

    # Minutes vs seconds is not in the spec: a raw value of 60+ can only be
    # seconds (the app offers 6-12 min), so remember the unit from the last
    # read and write back in the same unit.
    _back_clean_in_seconds: bool = False

    def _back_clean_minutes(self, raw: int | None) -> int | None:
        if raw is None:
            return None
        if raw >= 60:
            self._back_clean_in_seconds = True
            return raw // 60
        self._back_clean_in_seconds = False
        return raw

    def back_clean_freq_params(self, option: str) -> tuple[object, list]:
        """Action + params that set the back-wash interval to ``option``."""
        base = self.profile.base_station
        if base is None or base.set_back_clean_freq is None:
            raise ValueError(f"{self.model} does not support back-wash interval")
        minutes = base.back_clean_freqs[option]
        value = minutes * 60 if self._back_clean_in_seconds else minutes
        return base.set_back_clean_freq, [value]

    def set_back_clean_freq(self, option: str) -> None:
        # Local path. On roidmi.v66 the robot relays this to the dock and
        # answers -9999 "user ack timeout" (seen on hardware 2026-12-14), so
        # the select prefers the cloud route and uses this only as fallback.
        action, params = self.back_clean_freq_params(option)
        self._action(action, params)

    def spin_dry_mode_params(self, option: str) -> tuple[object, list]:
        """Action + params that set the mop water volume to ``option``."""
        base = self.profile.base_station
        if base is None or base.set_spin_dry_mode is None:
            raise ValueError(f"{self.model} does not support mop water volume")
        return base.set_spin_dry_mode, [base.spin_dry_modes[option]]

    def set_spin_dry_mode(self, option: str) -> None:
        action, params = self.spin_dry_mode_params(option)
        self._action(action, params)

    def reset_consumable(self, key: str) -> None:
        self._action(consumable_reset_actions(self.profile.consumables).get(key))

    def start_drying(self) -> None:
        base = self.profile.base_station
        self._action(base.start_drying if base else None)

    def stop_drying(self) -> None:
        base = self.profile.base_station
        self._action(base.stop_drying if base else None)

    def start_mop_wash(self) -> None:
        base = self.profile.base_station
        self._action(base.start_mop_wash if base else None)

    def empty_dust_bin(self) -> None:
        base = self.profile.base_station
        self._action(base.empty_dust_bin if base else None)

    def clean_segments(
        self, room_ids: Sequence[int | str], map_id: int | None = None
    ) -> None:
        cap = self.profile.room_clean
        if cap is None:
            raise ValueError(f"{self.model} has no room-clean capability")
        area = self.room_clean_area_params(room_ids, map_id)
        if area is not None:
            action, params = area
            self._action(action, params)
            return
        # Prefer sweep.set-room-clean: it takes map/device room ids. The
        # vacuum.start-room-sweep action wants Mijia room ids (prop 2/10), so
        # map ids sent through it fail at device level (verified on v17
        # hardware, issue #7). Room-ids must stay a CSV string — the device
        # reads an integer as empty ids, which means a full global clean.
        preferred = self.room_clean_set_params(room_ids)
        if preferred is not None:
            action, params = preferred
            self._action(action, params)
            return
        # start-custom: the only path that honours map room ids on models
        # like dreame.vacuum.r2211o (2/3 silently no-ops there).
        custom = self.room_clean_custom_params(room_ids)
        if custom is not None:
            action, params = custom
            self._action(action, params)
            return
        fallback = self.room_clean_start_params(room_ids)
        if fallback is not None:
            action, params = fallback
            self._action(action, params)
            return
        raise ValueError(f"{self.model} has no usable room-clean action")

    def room_clean_area_params(
        self, room_ids: Sequence[int | str], map_id: int | None
    ) -> tuple[object, list] | None:
        """Return roidmi's start-sweep (area mode) action and params.

        Only usable once the map id is known (it comes from the map upload).
        """
        cap = self.profile.room_clean
        if cap is None or cap.start_area_sweep is None or map_id is None:
            return None
        info = json.dumps(
            {"mapId": int(map_id), "segmentId": [int(r) for r in room_ids]},
            separators=(",", ":"),
        )
        return cap.start_area_sweep, [cap.area_sweep_mode, info]

    def room_clean_custom_params(self, room_ids: Sequence[int | str]) -> tuple[object, list] | None:
        """Return the start-custom action and structured params, when available.

        The in-params are [{piid: work-mode, value: SEGMENT_CLEANING},
        {piid: clean-extend-data, value: '{"selects":[[room,1,fan,water,order]]}'}]
        — sent as named inputs so _action builds the {piid, value} list the
        device expects. Fan/water default to standard/low; the device's own
        per-room cleanset still applies its stored settings.
        """
        cap = self.profile.room_clean
        if not (
            cap is not None
            and cap.start_custom is not None
            and cap.start_custom_status is not None
            and cap.start_custom_props is not None
        ):
            return None
        selects = [[int(r), 1, 1, 1, i + 1] for i, r in enumerate(room_ids)]
        payload = json.dumps({"selects": selects}, separators=(",", ":"))
        return cap.start_custom, [cap.segment_cleaning_status, payload]

    def room_clean_start_params(self, room_ids: Sequence[int | str]) -> tuple[object, list] | None:
        """Return the direct room-clean action and params, when available."""
        cap = self.profile.room_clean
        if cap is None or cap.start is None:
            return None
        return cap.start, [",".join(str(r) for r in room_ids)]

    def room_clean_set_params(self, room_ids: Sequence[int | str]) -> tuple[object, list] | None:
        """Return the set-room-clean action and params, when available."""
        cap = self.profile.room_clean
        if not (
            cap is not None
            and cap.set_room_clean is not None
            and cap.clean_room_ids is not None
            and cap.clean_room_mode is not None
            and cap.clean_room_oper is not None
        ):
            return None
        values = {
            cap.clean_room_mode.piid: 0,  # global/all rooms mode
            cap.clean_room_oper.piid: 1,  # start
            cap.clean_room_ids.piid: ",".join(str(r) for r in room_ids),
        }
        return cap.set_room_clean, [values[piid] for piid in cap.set_room_clean.in_piids]

    def _point_zone(self):
        if self.profile.profile_id not in ("ijai.v17", "xiaomi.c101eu"):
            return None
        cap = self.profile.map
        return cap.point_zone if isinstance(cap, MapCapability) else None

    def zone_clean_action(self):
        """Return the verified Action that carries the zone."""
        point_zone = self._point_zone()
        if point_zone is not None:
            return point_zone.set_zone_point
        sweep = self.profile.zone_sweep
        return sweep.start if sweep is not None else None

    def zone_clean_start_action(self):
        """Return the verified start-zone-clean Action."""
        point_zone = self._point_zone()
        return point_zone.start_zone_clean if point_zone is not None else None

    def zone_clean_params(
        self, x0: float, y0: float, x1: float, y1: float
    ) -> list[str] | None:
        """Build zone-clean parameters in device coordinates."""
        if self.zone_clean_action() is None:
            return None
        mm = [round(value * 1000) for value in (x0, y0, x1, y1)]
        if self.profile.zone_sweep is not None:
            left, right = sorted((mm[0], mm[2]))
            bottom, top = sorted((mm[1], mm[3]))
            region = [left, top, left, bottom, right, bottom, right, top]
            zones = [{"blocks_region": region, "blocks_attr": 0}]
            return [json.dumps(zones, separators=(",", ":"))]
        # ijai point-zone firmware (verified on a Xiaomi Robot Vacuum S10):
        # eight comma-separated metres with four decimals, no brackets, corners
        # in Viomi/3irobotix order (x0,y0) (x0,y1) (x1,y1) (x1,y0). The earlier
        # "[x0,y0,x1,y1,1]" millimetre form only ever worked within ~1 m of the
        # dock; anything further ended in "unable to reach the target area".
        left, right = sorted((x0, x1))
        bottom, top = sorted((y0, y1))
        corners = (left, bottom, left, top, right, top, right, bottom)
        return [",".join(f"{c:.4f}" for c in corners)]

    def clean_zone(self, x0: float, y0: float, x1: float, y1: float) -> None:
        """Start a verified zone clean."""
        action = self.zone_clean_action()
        start = self.zone_clean_start_action()
        params = self.zone_clean_params(x0, y0, x1, y1)
        if self.profile.zone_sweep is not None:
            self._action(action, params)
            return
        if (
            action is None
            or action.in_piid is None
            or start is None
            or params is None
        ):
            raise ValueError(f"{self.model} has no verified zone-clean capability")
        self._action(action, [{"piid": action.in_piid, "value": params[0]}])
        self._action(start)

    # --- maps ------------------------------------------------------------
    def map_list(self) -> list[dict]:
        """Return [{'name', 'id', 'cur'}...] via get-map-list action.

        List-style maps only (ijai/viomi). dreame's blob map is a different shape
        (DreameMapCapability) with no map list — its decode is not yet implemented.

        The output piid varies by profile (ijai: siid 10/piid 4; viomi v12/v13/v15:
        siid 7/piid 11; viomi v45: siid 10/piid 4) — read from the profile's own
        `get_map_list.out_piids` rather than hardcoding ijai's value.
        """
        cap = self.profile.map
        if not isinstance(cap, MapCapability) or cap.get_map_list is None:
            return []
        out_piid = cap.get_map_list.out_piids[0] if cap.get_map_list.out_piids else 4
        res = self._action(cap.get_map_list)
        for out in res.get("out", []):
            if out.get("piid") == out_piid:
                try:
                    payload = json.loads(out["value"])
                except (ValueError, KeyError):
                    return []
                # viomi.vacuum.v22 (and likely other v22-profile devices) wrap the
                # list under {"curmapid", "map_list", "uid"} instead of returning
                # it bare — unwrap it and translate curmapid into each entry's
                # "cur" flag so _resolve_active_id's `m.get("cur")` lookup still
                # finds the active map (issue: map-list payload has unsupported
                # shape / gzip header errors downstream from a wrongly-derived key).
                if (
                    isinstance(payload, dict)
                    and isinstance(payload.get("map_list"), list)
                ):
                    cur_id = payload.get("curmapid")
                    payload = [
                        {**m, "cur": m.get("id") == cur_id}
                        for m in payload["map_list"]
                        if isinstance(m, dict) and "id" in m
                    ]
                # viomi v15's map-list is an array-of-arrays, not a list of dicts
                # (spec/profiles/viomi.py VIOMI_V15_MAP) — reject any shape whose
                # items aren't {"id": ...} dicts rather than crashing fetch_all's
                # m.get("cur")/m["id"] reads downstream.
                if not isinstance(payload, list) or not all(
                    isinstance(m, dict) and "id" in m for m in payload
                ):
                    _LOGGER.debug("map-list payload has unsupported shape: %r", payload)
                    return []
                return payload
        return []

    def map_upload_actions(self) -> list:
        """Return the profile's map-upload Actions in the order they are tried."""
        cap = self.profile.map
        if not isinstance(cap, MapCapability):
            raise ValueError(f"{self.model} has no map-upload capability")
        actions = []
        if cap.get_map_list is not None and cap.upload_by_mapid_ii is not None:
            actions.append(cap.upload_by_mapid_ii)
        if cap.upload_by_mapid is not None:
            actions.append(cap.upload_by_mapid)
        elif cap.upload_by_mapid_ii is not None:
            actions.append(cap.upload_by_mapid_ii)
        if not actions:
            raise ValueError(f"{self.model} has no map-upload capability")
        return actions

    def request_map_upload(self, map_id: int) -> dict:
        """Trigger a fresh upload for a map-list map; returns raw out."""
        actions = self.map_upload_actions()
        last_error: Exception | None = None
        for action in actions:
            try:
                return self._action(action, [int(map_id)])
            except Exception as err:  # noqa: BLE001
                last_error = err
                if action is not actions[-1]:
                    _LOGGER.debug(
                        "map upload action %s/%s failed, trying fallback: %s",
                        action.siid, action.aiid, err,
                    )
                    continue
                raise
        raise ValueError(f"{self.model} map-upload failed: {last_error}")

    def set_current_map(self, map_id: int) -> None:
        """Switch the vacuum's active map (multi-map devices)."""
        cap = self.profile.map
        if not isinstance(cap, MapCapability) or cap.set_current_map is None:
            raise ValueError(f"{self.model} has no map-switch capability")
        self._action(cap.set_current_map, [int(map_id)])

    def get_mac(self) -> str | None:
        """Device MAC (used in the map AES key). From local miIO info()."""
        try:
            return self._dev.info().mac_address
        except Exception:  # noqa: BLE001
            return None

    def get_reported_owner_uid(self) -> str | None:
        """The uid the vacuum reports for its owner in siid 7/piid 45, if any.

        @returns: the uid string, or None when the read fails or carries no uid.
        """
        try:
            raw = self._dev.get_property_by(7, 45)[0].get("value", "")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("owner uid: siid 7/piid 45 read failed: %s", err)
            return None
        uid = parse_reported_owner_uid(raw)
        if uid is None:
            _LOGGER.debug("owner uid: siid 7/piid 45 value carried no ';<uid>' part")
        return uid

    def get_wifi_sn(self, user_id: str | None = None) -> str | None:
        """Serial used to seed the map AES key (siid 1, piid 5 on 2022+ models)."""
        for piid in (5, 3):
            try:
                val = self._dev.get_property_by(1, piid)[0].get("value")
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("wifi_sn: siid 1/piid %s read failed: %s", piid, err)
                continue
            if isinstance(val, str) and _is_wifi_sn(val):
                return val
            _LOGGER.debug("wifi_sn: siid 1/piid %s value did not match expected shape", piid)
        try:
            raw = self._dev.get_property_by(7, 45)[0].get("value", "")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("wifi_sn: siid 7/piid 45 fallback read failed: %s", err)
            return None
        # The raw value is a bracketed list rendered as a string (e.g.
        # '[0,0,...,"XXXX"]'), not real JSON. Strip the outer brackets first
        # so the first and last elements do not retain a stray '[' / ']'
        # that would otherwise fail the isalnum() check below (serial in
        # last list position never matched, e.g. ijai.vacuum.v10).
        for part in str(raw).strip("[]").split(","):
            # The serial sits before an optional ";<uid>" suffix on siid 7/piid 45.
            p = part.replace('"', "").split(";")[0].strip()
            if _is_wifi_sn(p):
                return p
        _LOGGER.debug("wifi_sn: siid 7/piid 45 value had no matching serial part")
        return None


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value) -> bool | None:
    return value if isinstance(value, bool) else None


def _base_station_mode(value) -> int | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return _as_int(value.get("mode")) if isinstance(value, dict) else _as_int(value)


def _base_station_status(value) -> str | None:
    mode = _base_station_mode(value)
    return {
        0: "idle",
        1: "drying",
        2: "washing_mops",
        3: "dust_collection",
    }.get(mode, "unknown" if mode is not None else None)
