"""Cloud map coordinator: periodically fetch + parse the active map."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud.connector import CloudUnreachable, XiaomiCloud
from .cloud.mqtt import MqttMessage
from .const import (
    CONF_DEVICE_ID,
    CONF_MAC,
    CONF_MODEL,
    CONF_OWNER_UID,
    CONF_PASS_TOKEN,
    CONF_SERVER,
    CONF_SERVICE_TOKEN,
    CONF_SSECURITY,
    CONF_USER_ID,
    CONF_USERNAME,
    CONF_WIFI_SN,
    DOMAIN,
    MAP_IDLE_INTERVAL,
    MAP_ON_DEMAND_MAX_AGE,
    MAP_SCAN_INTERVAL,
)
from .coordinator import XiaomiVacuumCoordinator
from .device import IjaiVacuumDevice
from .map import MapFetcher, MapResult, SessionExpired
from .map_diagnostics import SlotAttempt
from .map_cache import MapCache
from .map_diagnostics import (
    MapCycleRecord,
    UploadRequest,
    describe_map_capability,
    describe_map_key_owner,
    pick_map_key_owner,
    resolve_active_id,
)
from .map_parsers import parser_key, required_map_key_inputs
from .spec.types import MapCapability

# activities where the map is actually changing
_ACTIVE = {"cleaning", "returning"}

# ijai-specific MQTT identifiers for map events (plan: Out of scope for other brands)
_SIID_MAP = 10
_EIID_MAP_UPLOAD = 6   # event_occured/10/6 = "test-upload-map" (fresh map uploaded)
_PIID_CUR_MAP = 2      # properties_changed/10/2 = curMapId

# Burst window: collapse multiple upload events within this window into one fetch
_DEBOUNCE_SECONDS = 2.0
_MAP_UPLOAD_THROTTLE_SECONDS = 30.0
_MAP_REFRESH_WAIT_SECONDS = 120.0
# MQTT live frames arrive every ~3s while cleaning; a full re-render costs
# ~1-2s in an executor, so render at most this often.
_LIVE_RENDER_MIN_INTERVAL = 8.0
# Position-only fast renders (dot stamped on the cached base) are ~tens of ms;
# this only floors the push rate to avoid flooding listeners on frame bursts.
_LIVE_FAST_MIN_INTERVAL = 1.0
_MAP_REFRESH_POLL_SECONDS = 3.0
# Local trail/position poll while cleaning; ~100ms read, so 2s keeps the dot live.
_LIVE_TRACK_INTERVAL = 2.0
# Cap on the accumulated live trail. The robot's 10/5 window holds only the last
# ~15 poses, so the coordinator accumulates; past the cap the trail is decimated
# (every other point dropped) instead of truncated, so a whole clean keeps its path.
_LIVE_TRAIL_MAX_POINTS = 2000
# Profiles whose 10/5 payload was verified live. Other ijai profiles declare the
# same property id with an unverified format/unit (a centimetre payload would pass
# the metre sanity check), so they stay on the cloud map until someone confirms.
_LOCAL_TRAIL_PROFILES = frozenset({"ijai.v3"})
_REFRESH_READY_ACTIVITIES = {"docked", "idle"}
_POST_CLEAN_FETCH_DELAY = 60.0

# Cloud upload slots tried every cycle for the active map (per map-reliability
# Phase 0: divergence between them is real but not gated on any local state,
# so both are read every poll rather than treating one as a fallback).
_SLOTS = ("0", "1")

# Cache key for devices whose map capability has no map-list catalogue at all
# (single physical map, e.g. viomi/dreame/roidmi profiles without get_map_list).
# There is exactly one map, so a fixed key round-trips the cache correctly.
_SINGLE_MAP_ID = 0

# Vector keys that only make sense for the CURRENTLY active map; stripped from
# any other cached map shown in `.maps` so its stale position doesn't render on
# the wrong floor plan (map-reliability Phase 2: live-overlay scoping).
_LIVE_ONLY_VECTOR_KEYS = ("path", "vacuum", "goto", "vacuum_room", "vacuum_room_name")

_LOGGER = logging.getLogger(__name__)


def _static_only(vector: dict) -> dict:
    return {k: v for k, v in vector.items() if k not in _LIVE_ONLY_VECTOR_KEYS}


class XiaomiMapCoordinator(DataUpdateCoordinator[MapResult]):
    """Holds a logged-in cloud session and refreshes the map."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: IjaiVacuumDevice,
        control: XiaomiVacuumCoordinator,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}:map:{entry.data[CONF_MODEL]}",
            update_interval=timedelta(seconds=MAP_IDLE_INTERVAL),
        )
        self.entry = entry
        self._device = device
        self._control = control
        # User-configurable via the idle-refresh switch/number entities
        # (switch.py / number.py). Defaults preserve issue #76's intent: while
        # docked/idle nothing changes on its own, so don't re-fetch just
        # because something's being viewed — only the safety net does, on its
        # own (configurable) long interval.
        self.idle_on_demand_refresh: bool = False
        self.idle_safety_net_seconds: float = MAP_IDLE_INTERVAL
        self._cloud: XiaomiCloud | None = None
        self._fetcher: MapFetcher | None = None
        # ijai: owner uid the vacuum reported in siid 7/piid 45 at build time.
        self._device_owner_uid: str | None = None
        self._cache: MapCache | None = None
        # Last successful get-map-list read ([{name,id,cur}...]), kept up to date
        # every cycle EVEN WHEN no map decrypts, so the "Active Map" select can
        # list/switch maps independent of whether the current upload is readable.
        self._map_list_meta: list[dict] = []
        # Whether this profile has a map-list catalogue at all (set in _build).
        # A device without one has exactly one physical map -> _SINGLE_MAP_ID.
        self._has_map_list = False
        # MQTT-signaled curMapId; used in _resolve_active_id when the map-list
        # read for this cycle failed (None = not yet signaled by MQTT).
        self._mqtt_active_id: int | None = None
        self._mqtt_debounce_task: asyncio.Task | None = None
        self._mqtt_refresh_needs_upload = False
        self._mqtt_upload_waiters: set[asyncio.Future[None]] = set()
        self._last_upload_request_at: dict[int, float] = {}
        # The upload request sent since the last cycle began; the next cycle's record takes it.
        self._pending_upload_request: UploadRequest | None = None
        self._last_live_at: float | None = None
        # Map ids whose slot-0 render has been served since the vacuum last
        # docked; cleared whenever it is docked or idle.
        self._slot0_served_ids: set[int] = set()
        self._refresh_map_lock = asyncio.Lock()
        self._pending_entry_updates: dict[str, str] = {}
        # MQTT live-map state: latest vacuum position from the map-frame
        # headers (x, y, angle — map mm), and render throttling. Frames
        # arrive every ~3s while cleaning; a full parse+render costs ~1-2s
        # so those run at most every _LIVE_RENDER_MIN_INTERVAL s, and the
        # frames in between get a ~10ms position-only stamp (dot on the
        # cached dotless base) instead.
        self._live_position: tuple[int, int, int] | None = None
        self._last_live_render: float = 0.0
        self._live_render_lock = asyncio.Lock()
        self._last_fast_push: float = 0.0
        # Only read when idle_on_demand_refresh is on — see ensure_fresh.
        self._last_fetch_monotonic: float = 0.0
        self._background_refresh_task: asyncio.Task | None = None
        self._last_on_demand_kick: float | None = None
        self._live_track_task: asyncio.Task | None = None
        self._was_active = self._is_active()
        self._cancel_post_clean: CALLBACK_TYPE | None = None
        # Accumulated ijai cleaning trail (metres, degrees), fed by the local 10/5 window.
        self._live_trail: list[tuple[float, float, float]] = []
        # What the most recent cycle did; replaced at the start of every cycle.
        self.last_cycle: MapCycleRecord | None = None
        entry.async_on_unload(control.async_add_listener(self._on_control_update))
        entry.async_on_unload(self._cancel_post_clean_fetch)
        entry.async_on_unload(self._stop_live_track)

    @property
    def device(self) -> IjaiVacuumDevice:
        return self._device

    @property
    def control(self) -> XiaomiVacuumCoordinator:
        return self._control

    @property
    def map_list_meta(self) -> list[dict]:
        """Latest [{name,id,cur}...] from get-map-list; available even when no
        map decrypts, so the Active Map select isn't gated on decrypt success."""
        return self._map_list_meta

    def _is_active(self) -> bool:
        data = self._control.data
        return bool(data and data.activity in _ACTIVE)

    def _tune_interval(self) -> None:
        """Poll fast while the vacuum is moving, slowly (safety-net) when docked/idle."""
        active = self._is_active()
        secs = MAP_SCAN_INTERVAL if active else self.idle_safety_net_seconds
        new = timedelta(seconds=secs)
        if self.update_interval != new:
            self.update_interval = new

    def _on_control_update(self) -> None:
        """Apply a changed poll interval now rather than after the pending poll."""
        before = self.update_interval
        self._tune_interval()
        if self.update_interval != before:
            self._schedule_refresh()
        active = self._is_active()
        if active:
            self._cancel_post_clean_fetch()
            self._start_live_track()
        else:
            self._stop_live_track()
            # Moving -> docked: the cloud cycle goes to sleep, so park the dot on
            # the charger now instead of leaving it at the last live point.
            if self._was_active and self.data is not None:
                self._apply_local_track(self.data)
                self.async_update_listeners()
            if self._was_active:
                self._cancel_post_clean_fetch()
                self._cancel_post_clean = async_call_later(
                    self.hass, _POST_CLEAN_FETCH_DELAY, self._async_post_clean_fetch
                )
        self._was_active = active

    def _cancel_post_clean_fetch(self) -> None:
        if self._cancel_post_clean is not None:
            self._cancel_post_clean()
            self._cancel_post_clean = None

    async def _async_post_clean_fetch(self, _now: datetime) -> None:
        """Fetch the finished map once, after the final upload has had time to land."""
        self._cancel_post_clean = None
        await self.async_refresh()

    def set_idle_safety_net_seconds(self, seconds: float) -> None:
        """Change the docked/idle refresh interval and reschedule the pending poll."""
        self.idle_safety_net_seconds = seconds
        self._on_control_update()

    def ensure_fresh(self) -> None:
        """On-demand refresh for the camera/http read paths.

        While the vacuum is active, the scheduled MAP_SCAN_INTERVAL timer
        already keeps data fresh — this is a no-op then. While docked/idle,
        nothing changes on its own for most setups (the vacuum isn't moving,
        so a stale cache is just as correct as a fresh one), so by default
        this only triggers a refresh for the genuine cold-start case — no
        cache yet at all. The idle_on_demand_refresh switch (off by default,
        switch.py) opts into refreshing on every view instead, throttled to
        once per MAP_ON_DEMAND_MAX_AGE, for a model/account where something
        about the map can change while docked/idle. Either way,
        idle_safety_net_seconds' own scheduled refresh (number.py; defaults
        to MAP_IDLE_INTERVAL) is what eventually catches changes for viewers
        and non-viewer consumers alike (diagnostics, the room list).
        """
        if self._is_active():
            return
        if self.data is not None:
            if not self.idle_on_demand_refresh:
                return
            if time.monotonic() - self._last_fetch_monotonic < MAP_ON_DEMAND_MAX_AGE:
                return
        if self._background_refresh_task is not None and not self._background_refresh_task.done():
            return
        # A failing cold start leaves data None, so without this every camera
        # poll would kick another cloud fetch.
        now = time.monotonic()
        if (
            self._last_on_demand_kick is not None
            and now - self._last_on_demand_kick < MAP_ON_DEMAND_MAX_AGE
        ):
            return
        self._last_on_demand_kick = now
        self._background_refresh_task = self.hass.async_create_task(
            self.async_request_refresh()
        )

    async def async_on_mqtt_message(self, msg: MqttMessage) -> None:
        """Handle an MQTT message routed from the integration setup.

        Triggered by: upload event (siid 10 / eiid 6) or curMapId change (siid 10 / piid 2).
        """
        if msg.kind == "property" and msg.siid == _SIID_MAP and msg.piid == _PIID_CUR_MAP:
            try:
                self._mqtt_active_id = int(msg.value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                pass
            _LOGGER.debug("MQTT curMapId=%s — scheduling map refresh", self._mqtt_active_id)
            self._schedule_mqtt_refresh(request_upload=True)
        elif msg.kind == "event" and msg.siid == _SIID_MAP and msg.eiid == _EIID_MAP_UPLOAD:
            _LOGGER.debug("MQTT map upload event — scheduling map refresh")
            self._notify_mqtt_upload_waiters()
            self._schedule_mqtt_refresh()
        elif msg.kind == "property" and msg.siid == 6 and msg.piid == 1 and isinstance(msg.value, str):
            # Live map frame (siid 6 / piid 1 map-data). Streams every ~3s
            # while cleaning; carries the current vacuum position in its
            # header and, periodically, the full updated map.
            self.hass.async_create_task(self._async_on_live_frame(msg.value))

    async def _async_on_live_frame(self, value: str) -> None:
        """Update the live vacuum position (and map, on I-frames) from an
        MQTT map-data frame, then push the re-rendered map to listeners."""
        fetcher = self._fetcher
        if fetcher is None or fetcher._brand != "dreame":  # noqa: SLF001
            return
        unpacked = await self.hass.async_add_executor_job(fetcher.decode_live_frame, value)
        if unpacked is None or len(unpacked) < 27:
            _LOGGER.debug("live frame undecodable (len=%s)", len(value))
            return
        frame_type = unpacked[4]
        _LOGGER.debug("live frame received (type=%s, %d bytes)", chr(frame_type), len(unpacked))
        pos = (
            int.from_bytes(unpacked[5:7], "little", signed=True),
            int.from_bytes(unpacked[7:9], "little", signed=True),
            int.from_bytes(unpacked[9:11], "little", signed=True),
        )
        self._live_position = pos
        if frame_type == 73:  # I_FRAME: full current map — new render base
            fetcher._last_unpacked = unpacked  # noqa: SLF001
        now = time.monotonic()
        if now - self._last_live_render < _LIVE_RENDER_MIN_INTERVAL:
            # Inside the full-render throttle window: stamp the dot on the
            # cached dotless base instead (~tens of ms, no parse/render).
            await self._async_render_position_only()
            return
        async with self._live_render_lock:
            if now - self._last_live_render < _LIVE_RENDER_MIN_INTERVAL:
                await self._async_render_position_only()
                return
            self._last_live_render = now
            await self._async_render_live()

    async def _async_render_position_only(self) -> None:
        """Push a position-only render (P-frame) between full renders.

        Falls back silently (the 8s full-render cadence still applies) when no
        base image is cached yet or the stamp fails.
        """
        fetcher = self._fetcher
        now = time.monotonic()
        if (
            fetcher is None
            or self.data is None
            or self._live_position is None
            or now - self._last_fast_push < _LIVE_FAST_MIN_INTERVAL
        ):
            return
        try:
            result = await self.hass.async_add_executor_job(
                fetcher.render_position_only, self._live_position,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("fast position render failed", exc_info=True)
            return
        if result is None or self.data is None:
            return
        self._last_fast_push = now
        self.data.image_png = result.image_png
        self.data.attributes["vacuum_position"] = result.attributes.get("vacuum_position")
        self._stamp_live_vacuum(self.data)
        self.async_update_listeners()
        _LOGGER.debug("live map fast-pushed (pos=%s)", self._live_position[:2])

    def _set_position(self, data: MapResult, x: float, y: float, a: float) -> None:
        """Write a fresh vacuum position into a served payload, cache untouched.

        The card reads the dot from the active map entry's `vacuum` and from
        `vacuum_position`, so both are refreshed. dicts are copied first because
        `data.vector`/`data.attributes` are the cache's own objects.
        """
        pos = {"x": x, "y": y, "a": a}
        if isinstance(data.vector, dict):
            vector = dict(data.vector)
            vector["vacuum"] = pos
            data.vector = vector
        for entry in data.maps or []:
            if isinstance(entry, dict) and entry.get("active"):
                entry["vacuum"] = pos
        if isinstance(data.attributes, dict):
            attrs = dict(data.attributes)
            attrs["vacuum_position"] = pos
            data.attributes = attrs

    def _merge_trail(self, points) -> None:
        """Append the fresh end of a 10/5 window to the accumulated trail.

        The robot only returns its last ~15 poses, so consecutive polls overlap
        heavily; find the last known point inside the window and append only
        what follows it. Coordinates are floats, so match within 1 mm.
        """
        trail = self._live_trail
        idx = None
        if trail:
            last_x, last_y = trail[-1][:2]
            for i in range(len(points) - 1, -1, -1):
                if (abs(points[i][0] - last_x) < 1e-3
                        and abs(points[i][1] - last_y) < 1e-3):
                    idx = i
                    break
        trail.extend(points if idx is None else points[idx + 1:])
        if len(trail) > _LIVE_TRAIL_MAX_POINTS:
            # Decimate rather than truncate: an hour-long clean must keep its
            # start. Keep the newest point so the next window still stitches on.
            newest = trail[-1]
            trail[:] = trail[::2]
            if trail[-1] != newest:
                trail.append(newest)

    def _apply_points(self, data: MapResult, points) -> None:
        """Overlay the accumulated live trail + move the dot to its last point."""
        self._merge_trail(points)
        path = [[x, y] for x, y, _a in self._live_trail]
        if isinstance(data.vector, dict):
            vector = dict(data.vector)
            vector["path"] = path
            data.vector = vector
        # The card reads the active map entry from the endpoint's `maps` list.
        for entry in data.maps or []:
            if isinstance(entry, dict) and entry.get("active"):
                entry["path"] = path
        x, y, a = self._live_trail[-1]
        self._set_position(data, x, y, a)

    def _apply_local_track(self, data: MapResult, points=None) -> None:
        """Keep the served map's dot and trail in sync with the robot, locally.

        The cloud slot only carries the position/path as of its last upload and
        is often unreadable, which left the dot frozen mid-room after cleaning.
        The robot answers locally instead: while moving, the trail's last point
        is the current position; once docked the charger pose is exact.

        @param data: the payload about to be served or pushed to listeners.
        @param points: fresh 10/5 triples, read by the caller outside the loop;
            None means "no fresh read" — the last accumulated point is used.
        """
        if not self._local_trail_supported():
            return
        status = self._control.data
        activity = status.activity if status else None
        if activity == "docked":
            # Docked ends the run: the next clean starts from here with a new trail.
            self._live_trail = []
            charger = (data.attributes or {}).get("charger")
            if isinstance(charger, dict):
                self._set_position(
                    data, float(charger.get("x", 0)), float(charger.get("y", 0)),
                    float(charger.get("a", 0)),
                )
            return
        if points:
            self._apply_points(data, points)
        elif self._live_trail:
            # No fresh read (transient failure, or the poll is between ticks):
            # the last live point still beats the older cloud pose.
            x, y, a = self._live_trail[-1]
            self._set_position(data, x, y, a)

    async def _async_live_track(self) -> None:
        """Push the local trail/position every ~2s while the vacuum moves.

        The cloud map cycle only runs every MAP_SCAN_INTERVAL, which made the
        dot lag by half a minute. The local read costs ~100ms, so poll it here.
        """
        while True:
            await asyncio.sleep(_LIVE_TRACK_INTERVAL)
            if self.data is None or not self._is_active():
                continue
            try:
                points = await self.hass.async_add_executor_job(
                    self._device.current_path_points
                )
            except Exception:  # noqa: BLE001
                continue
            if not points:
                continue
            self._apply_points(self.data, points)
            self.async_update_listeners()

    def _local_trail_supported(self) -> bool:
        """Whether this device's 10/5 payload is the verified ijai.v3 shape."""
        return getattr(self._device.profile, "profile_id", None) in _LOCAL_TRAIL_PROFILES

    def _start_live_track(self) -> None:
        if not self._local_trail_supported():
            return
        if self._live_track_task is None or self._live_track_task.done():
            self._live_track_task = self.hass.async_create_task(self._async_live_track())

    def _stop_live_track(self, *_args) -> None:
        task = self._live_track_task
        self._live_track_task = None
        if task is not None and not task.done():
            task.cancel()

    def _stamp_live_vacuum(self, data: MapResult) -> None:
        """Write the latest MQTT position into a serve payload's vector(s).

        The vector's `vacuum` comes from the decoded blob's header, which lags
        the MQTT P-frames the fast path tracks; the card's map SVG reads it
        from this endpoint's JSON, so stamp the freshest known position into
        the active map entry (and the back-compat single vector) whenever a
        payload is built or pushed. Coordinates are converted with the brand's
        overlay units (the angle is never a length and passes through).
        """
        fetcher = self._fetcher
        pos = self._live_position
        if fetcher is None or pos is None or data is None:
            return
        vac = {
            "x": pos[0] / fetcher._overlay_units,  # noqa: SLF001
            "y": pos[1] / fetcher._overlay_units,  # noqa: SLF001
            "a": pos[2],
        }
        if isinstance(data.vector, dict):
            data.vector["vacuum"] = vac
        for entry in data.maps or []:
            if isinstance(entry, dict) and entry.get("active"):
                entry["vacuum"] = vac

    async def _async_render_live(self) -> None:
        """Re-render the cached base map with the live position and push it."""
        fetcher = self._fetcher
        if fetcher is None:
            return
        base = getattr(fetcher, "_last_unpacked", None)
        if base is None or self.data is None or self._live_position is None:
            return
        patched = fetcher.with_vacuum_position(base, self._live_position)
        try:
            result = await self.hass.async_add_executor_job(
                fetcher._result_from_unpacked, patched, SlotAttempt(slot="live"),
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("live map render failed", exc_info=True)
            return
        if result is None or self.data is None:
            return
        self.data.image_png = result.image_png
        self.data.attributes["vacuum_position"] = result.attributes.get("vacuum_position")
        self._stamp_live_vacuum(self.data)
        self.async_update_listeners()
        _LOGGER.debug("live map pushed (pos=%s)", self._live_position[:2])

    def _new_mqtt_upload_waiter(self) -> asyncio.Future[None]:
        waiter: asyncio.Future[None] = self.hass.loop.create_future()
        self._mqtt_upload_waiters.add(waiter)
        waiter.add_done_callback(self._mqtt_upload_waiters.discard)
        return waiter

    def _notify_mqtt_upload_waiters(self) -> None:
        for waiter in tuple(self._mqtt_upload_waiters):
            if not waiter.done():
                waiter.set_result(None)

    def _fresh_live_after(self, since: float) -> bool:
        return self._last_live_at is not None and self._last_live_at > since

    async def _async_wait_for_mqtt_upload(
        self, waiter: asyncio.Future[None], since: float,
    ) -> None:
        deadline = time.monotonic() + _MAP_REFRESH_WAIT_SECONDS
        while time.monotonic() < deadline:
            if self._fresh_live_after(since):
                return
            if waiter.done():
                await self.async_request_refresh()
                return
            await asyncio.sleep(1)
        if self._fresh_live_after(since):
            return
        raise HomeAssistantError("Timed out waiting for a fresh map upload event")

    async def _async_poll_for_live_map(self, since: float) -> None:
        deadline = time.monotonic() + _MAP_REFRESH_WAIT_SECONDS
        while time.monotonic() < deadline:
            await self.async_request_refresh()
            if self._fresh_live_after(since):
                return
            remaining = deadline - time.monotonic()
            await asyncio.sleep(min(_MAP_REFRESH_POLL_SECONDS, max(0.0, remaining)))
        raise HomeAssistantError("Timed out waiting for a readable fresh map")

    async def async_refresh_map_with_movement(
        self, *, confirm_movement: bool, use_mqtt: bool,
    ) -> None:
        """Briefly start the vacuum to force a fresh map upload, then dock."""
        if confirm_movement is not True:
            raise HomeAssistantError("Refresh map requires confirm_movement: true")
        if self._refresh_map_lock.locked():
            raise HomeAssistantError("A map refresh is already running")

        async with self._refresh_map_lock:
            if self._device.profile.map is None:
                raise HomeAssistantError("This vacuum has no supported map capability")
            await self._control.async_request_refresh()
            status = self._control.data
            if status is None or status.activity not in _REFRESH_READY_ACTIVITIES:
                raise HomeAssistantError("Refresh map is only available while docked or idle")
            if self._device.core.start is None or self._device.core.charge is None:
                raise HomeAssistantError("This vacuum cannot start and return to dock")

            since = self._last_live_at or 0.0
            waiter = self._new_mqtt_upload_waiter() if use_mqtt else None
            dock_on_exit = False
            try:
                dock_on_exit = True
                await self.hass.async_add_executor_job(self._device.start)
                await self._control.async_request_refresh()
                if waiter is not None:
                    await self._async_wait_for_mqtt_upload(waiter, since)
                else:
                    await self._async_poll_for_live_map(since)
            finally:
                if waiter is not None and not waiter.done():
                    waiter.cancel()
                if dock_on_exit:
                    with contextlib.suppress(Exception):
                        await self.hass.async_add_executor_job(self._device.return_home)
                    with contextlib.suppress(Exception):
                        await self._control.async_request_refresh()

    def _schedule_mqtt_refresh(self, *, request_upload: bool = False) -> None:
        """Cancel any pending debounce task and start a fresh one."""
        self._mqtt_refresh_needs_upload = self._mqtt_refresh_needs_upload or request_upload
        if self._mqtt_debounce_task is not None:
            self._mqtt_debounce_task.cancel()
        self._mqtt_debounce_task = self.hass.async_create_task(
            self._mqtt_debounced_refresh()
        )

    async def _mqtt_debounced_refresh(self) -> None:
        try:
            await asyncio.sleep(_DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            return
        self._mqtt_debounce_task = None
        request_upload = self._mqtt_refresh_needs_upload
        self._mqtt_refresh_needs_upload = False
        if request_upload:
            await self.async_request_map_upload(self._mqtt_active_id)
        await self.async_refresh()

    def _known_active_map_id(self) -> int | None:
        if self._mqtt_active_id is not None:
            return self._mqtt_active_id
        for meta in self._map_list_meta:
            if meta.get("cur") and meta.get("id") is not None:
                try:
                    return int(meta["id"])
                except (TypeError, ValueError):
                    return None
        if self.data is not None and self.data.map_id is not None:
            return self.data.map_id
        return None

    async def async_request_map_upload(self, map_id: int | None = None) -> bool:
        """Ask the vacuum to upload a fresh cloud blob for a map-list map."""
        target = self._known_active_map_id() if map_id is None else map_id
        if target is None:
            return False
        target = int(target)
        now = time.monotonic()
        # None sentinel, not 0.0: monotonic() is ~uptime, so a 0.0 default
        # falsely throttles the first request within 30s of boot.
        last = self._last_upload_request_at.get(target)
        if last is not None and now - last < _MAP_UPLOAD_THROTTLE_SECONDS:
            _LOGGER.debug("Skipping throttled map upload request for map_id=%s", target)
            return False
        self._last_upload_request_at[target] = now
        if self._cloud is not None:
            try:
                if await self.hass.async_add_executor_job(
                    self._cloud_request_map_upload, target
                ):
                    self._pending_upload_request = UploadRequest("cloud", True)
                    return True
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Cloud map upload request failed for map_id=%s: %s", target, err)
        try:
            await self.hass.async_add_executor_job(
                self._device.request_map_upload, target
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Map upload request failed for map_id=%s: %s", target, err)
            self._pending_upload_request = UploadRequest("local", False)
            return False
        self._pending_upload_request = UploadRequest("local", True)
        return True

    def _cloud_request_map_upload(self, map_id: int) -> bool:
        """Blocking: send the profile's upload actions through the cloud; True on the first accepted reply."""
        from .vacuum import _cloud_action_ok  # vacuum imports the package, which imports this module

        d = self.entry.data
        for action in self._device.map_upload_actions():
            response = self._cloud.cloud_action(
                d[CONF_SERVER], d[CONF_DEVICE_ID], action.siid, action.aiid, [map_id]
            )
            if _cloud_action_ok(response):
                return True
        return False

    def _build(self) -> MapFetcher:
        """Blocking: restore the saved cloud session and construct a fetcher.

        wifi_sn and mac are read LIVE from the device (the source of truth for
        the map AES key); the values stashed at setup time can be empty/stale.
        """
        d = self.entry.data
        self._pending_entry_updates = {}
        # No password: the saved session is restored and renewed via passToken.
        cloud = XiaomiCloud(d[CONF_USERNAME])
        cloud.restore_session(d[CONF_USER_ID], d[CONF_SSECURITY], d[CONF_SERVICE_TOKEN],
                              d.get(CONF_PASS_TOKEN))
        self._cloud = cloud

        brand = parser_key(self._device.profile)
        required = required_map_key_inputs(brand)

        cap = self._device.profile.map
        self._has_map_list = isinstance(cap, MapCapability) and cap.get_map_list is not None

        wifi_sn = ""
        mac = ""
        if required:
            live_sn = self._device.get_wifi_sn(d[CONF_USER_ID])
            live_mac = self._device.get_mac()
            stored_sn = d.get(CONF_WIFI_SN) or ""
            stored_mac = d.get(CONF_MAC) or ""
            wifi_sn = live_sn or stored_sn
            mac = live_mac or stored_mac
            if live_sn and live_sn != stored_sn:
                self._pending_entry_updates[CONF_WIFI_SN] = live_sn
            if live_mac and live_mac != stored_mac:
                self._pending_entry_updates[CONF_MAC] = live_mac

        _LOGGER.debug(
            "Map key inputs: brand=%s wifi_sn=%s mac=%s user_id=%s device_id=%s model=%s",
            brand,
            *("set" if v else "missing" for v in (wifi_sn, mac, d[CONF_USER_ID], d[CONF_DEVICE_ID])),
            d[CONF_MODEL],
        )
        if "wifi_sn" in required and not wifi_sn:
            raise UpdateFailed(
                "Missing map key input wifi_sn: could not read it live or from storage"
            )
        if "device_mac" in required and not mac:
            # An empty mac silently produces the wrong AES key (decrypt fails
            # with "Padding is incorrect"), so refuse to build with one.
            raise UpdateFailed(
                "Missing map key input mac: could not read it live or from storage"
            )

        # The AES key owner is the uid the vacuum itself reports (siid 7/piid
        # 45), which can differ from both the signed-in account and the owner
        # uid on Xiaomi's device record (#51). Fall back to those in turn.
        reported = self._device.get_reported_owner_uid() if brand == "ijai" else None
        self._device_owner_uid = (
            reported if isinstance(reported, str) and reported.isdigit() else None
        )
        key_owner = pick_map_key_owner(
            d.get(CONF_OWNER_UID), d[CONF_USER_ID], self._device_owner_uid
        )
        _LOGGER.debug(
            "Map key owner: source=%s matches_user_id=%s",
            *describe_map_key_owner(
                brand, d.get(CONF_OWNER_UID), d[CONF_USER_ID], self._device_owner_uid
            ),
        )

        return MapFetcher(
            cloud,
            server=d[CONF_SERVER],
            user_id=key_owner,
            device_id=d[CONF_DEVICE_ID],
            model=d[CONF_MODEL],
            mac=mac,
            wifi_sn=wifi_sn,
            parser_brand=brand,
        )

    def _persist_pending_entry_updates(self) -> None:
        if not self._pending_entry_updates:
            return
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, **self._pending_entry_updates},
        )
        self._pending_entry_updates = {}

    async def _ensure_cache(self) -> MapCache:
        if self._cache is None:
            cache = MapCache(self.hass, self.entry.entry_id)
            await cache.async_load()
            self._cache = cache
        return self._cache

    def _fetch_slots(self) -> list[MapResult | None]:
        """Blocking: try every cloud slot for the active map this cycle.

        Each slot's SessionExpired is caught independently instead of
        short-circuiting the rest of the list: the object backing one slot
        (e.g. Map Obj Name) can be permanently unavailable server-side while
        a different object for the same device (e.g. Trajectory Obj Name)
        still resolves fine — that's not a dead session, just a dead object.
        SessionExpired is only re-raised when EVERY slot came back with no
        URL, since that's the actual "whole session is dead" signal the
        coordinator's refresh/reauth handling wants.
        """
        results: list[MapResult | None] = []
        attempts = []
        any_resolved = False
        for slot in _SLOTS:
            try:
                results.append(self._fetcher.fetch(slot))
                any_resolved = True
            except SessionExpired:
                results.append(None)
            except CloudUnreachable:
                self.last_cycle.slots = [*attempts, self._fetcher.last_attempt]
                raise
            attempts.append(self._fetcher.last_attempt)
        self.last_cycle.slots = attempts
        if not any_resolved:
            raise SessionExpired()
        return results

    def _resolve_active_id(
        self, active_meta: dict | None, decoded: list[MapResult], maps_meta: list[dict],
    ) -> tuple[int | None, str | None]:
        """Which map this cycle's data belongs to, in order of trust:

        1. A live blob's own embedded id (ground truth from the cloud blob
           itself — ijai only; other brands never carry one).
        2. The local map-list's "cur" entry (independent of the cloud fetch).
        3. A fixed single-map key, but ONLY when this profile has no map-list
           capability at all — an empty `maps_meta` from a transient read
           failure on a multi-map device must NOT be mistaken for that.
        """
        return resolve_active_id(
            decoded, active_meta, self._mqtt_active_id, self._has_map_list,
            maps_meta, single_map_id=_SINGLE_MAP_ID,
        )

    def _serve(
        self, cache: MapCache, active_id: int | None, maps_meta: list[dict],
        points=None,
    ) -> MapResult | None:
        """Build the result to serve from whatever the cache now holds for
        `active_id` (a live decode this cycle was already upserted before this
        runs, so cache and live are never out of sync — serve-parity holds by
        construction). None only when nothing has ever been cached for it.
        """
        if active_id is None:
            return None
        entry = cache.get(active_id)
        if entry is None:
            return None
        name_by_id = {
            int(m["id"]): m.get("name") for m in maps_meta if m.get("id") is not None
        }
        served = MapResult(
            image_png=entry.png,
            attributes=entry.attributes,
            vector=entry.vector,
            map_id=active_id,
            content_hash=entry.content_hash,
        )
        served.maps = [
            {
                **(cached.vector if map_id == active_id else _static_only(cached.vector)),
                "map_id": map_id,
                "map_name": name_by_id.get(map_id),
                "active": map_id == active_id,
            }
            for map_id, cached in cache.all().items()
        ]
        # Serve the freshest MQTT-known vacuum position, not the decoded blob's
        # (header) one — P-frames move it between full decodes.
        self._stamp_live_vacuum(served)
        # And the robot's own live trail/position while it cleans (local reads).
        self._apply_local_track(served, points)
        return served

    async def _async_update_data(self) -> MapResult:
        self._tune_interval()
        if self._is_active():
            await self.async_request_map_upload()
        cycle_parser = parser_key(self._device.profile)
        owner_source, owner_matches = describe_map_key_owner(
            cycle_parser, self.entry.data.get(CONF_OWNER_UID), self.entry.data[CONF_USER_ID]
        )
        self.last_cycle = MapCycleRecord(
            parser_key=cycle_parser,
            map_capability=describe_map_capability(self._device.profile.map),
            map_key_owner_source=owner_source,
            map_key_owner_matches_user_id=owner_matches,
            upload_request=self._pending_upload_request,
        )
        self._pending_upload_request = None
        try:
            if self._fetcher is None:
                self._fetcher = await self.hass.async_add_executor_job(self._build)
                self._persist_pending_entry_updates()
            (
                self.last_cycle.map_key_owner_source,
                self.last_cycle.map_key_owner_matches_user_id,
            ) = describe_map_key_owner(
                cycle_parser, self.entry.data.get(CONF_OWNER_UID),
                self.entry.data[CONF_USER_ID], self._device_owner_uid,
            )
            cache = await self._ensure_cache()

            # The map list (distinct physical maps) drives multi-map; best-effort
            # so a flaky local read never blocks the active-map fetch.
            try:
                maps_meta = await self.hass.async_add_executor_job(self._device.map_list)
            except Exception:  # noqa: BLE001
                maps_meta = []
            # Keep the switchable map list current even if the rest of this cycle
            # fails to produce a readable map. Never clobber a good list with a
            # transient empty read (same guard as cache prune).
            if maps_meta:
                self._map_list_meta = maps_meta

            try:
                slot_results = await self.hass.async_add_executor_job(self._fetch_slots)
            except SessionExpired:
                # Token likely expired — renew it with the passToken and retry.
                # If renewal fails, the passToken is dead too: ask the user to
                # re-auth (raises a reauth flow) rather than dead-end.
                if not await self._refresh_and_persist():
                    raise ConfigEntryAuthFailed("Xiaomi cloud map session expired") from None
                try:
                    slot_results = await self.hass.async_add_executor_job(self._fetch_slots)
                except SessionExpired:
                    # The passToken renewal just above proved the account
                    # credentials are valid, so a second empty map URL right
                    # after isn't an auth problem — the cloud simply has
                    # nothing to serve yet (no map uploaded under this
                    # obj_name, region mismatch, transient hiccup). Reporting
                    # this as ConfigEntryAuthFailed would force a reauth the
                    # user can never satisfy (login keeps succeeding, then
                    # immediately bounces back to reauth every cycle).
                    raise UpdateFailed(
                        "Xiaomi cloud has no map available (session is valid)"
                    ) from None

            decoded = [r for r in slot_results if r is not None]
            active_meta = next((m for m in maps_meta if m.get("cur")), None)
            active_id, self.last_cycle.resolved_by = self._resolve_active_id(
                active_meta, decoded, maps_meta,
            )
            self.last_cycle.resolved_map_id = active_id
            _LOGGER.debug(
                "Map cycle: slot keys=%s active_id=%s maps_listed=%d",
                ["A" if r is not None else "B" for r in slot_results],
                active_id, len(maps_meta),
            )

            # Whichever slot decrypted (Key A) wins and refreshes the cache for
            # this map id; both slots being None just means both were Key B this
            # cycle — normal, not an error, and handled by serving from cache.
            live = decoded[0] if decoded else None
            status = self._control.data
            if status is None or status.activity in _REFRESH_READY_ACTIVITIES:
                self._slot0_served_ids.clear()
            elif slot_results[0] is not None:
                if active_id is not None:
                    self._slot0_served_ids.add(active_id)
            elif active_id in self._slot0_served_ids:
                live = None
            if live is not None and active_id is not None:
                live_at = time.time()
                self._last_live_at = live_at
                await cache.async_upsert(
                    active_id,
                    png=live.image_png,
                    attributes=live.attributes,
                    vector=live.vector,
                    content_hash=live.content_hash,
                    timestamp=live_at,
                )
                self._live_position = None

            # Prune maps the device no longer lists, but never off a transient
            # empty read (map-reliability Phase 0 eviction decision).
            if maps_meta:
                keep_ids = {int(m["id"]) for m in maps_meta if m.get("id") is not None}
                if keep_ids:
                    await cache.async_prune(keep_ids)
            elif not self._has_map_list and active_id is not None:
                # Single-map profile (e.g. dreame): the device exposes no map
                # list, so only the active map can ever be refreshed — anything
                # else in the cache is a stale page that would render as an
                # extra map tab forever (the r2211o's MQTT curMapId drifts,
                # 46 -> 45, and used to file identical floors under each).
                await cache.async_prune({active_id})

            # The robot's own live trail/position (local 10/5), read off-loop.
            track_points = None
            if self._local_trail_supported() and self._is_active():
                try:
                    track_points = await self.hass.async_add_executor_job(
                        self._device.current_path_points
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("local track read failed", exc_info=True)

            result = self._serve(cache, active_id, maps_meta, track_points)
            self.last_cycle.set_served(decoded=bool(decoded), have_result=result is not None)
            if result is None:
                # Nothing live AND nothing cached for this map id yet. This is
                # the normal cold-start state: the vacuum's current upload is a
                # bad ("Key B") blob that Mi Home can't read either, and we have
                # no prior good copy to fall back on. Not an error and not
                # actionable by the user — the cache fills the moment the vacuum
                # next uploads a good blob (any normal clean/dock does it), and
                # we serve silently from then on. So: no repair notice, no
                # warning-level log; just stay unavailable and keep polling.
                #
                # It's also what a fetcher built with stale key inputs produces
                # (wifi_sn/mac read while the device was briefly unreachable at
                # startup), so drop the fetcher to re-read live values next cycle.
                self._fetcher = None
                _LOGGER.debug(
                    "No readable map yet for active_id=%s: current upload is a "
                    "bad blob and nothing cached — waiting for a good upload",
                    active_id,
                )
                raise UpdateFailed("Waiting for a readable map upload from the vacuum")
            _LOGGER.debug(
                "Serving map active_id=%s (%s this cycle), %d map(s) cached",
                active_id, "live+cached" if decoded else "from cache",
                len(cache.all()),
            )
            self._last_fetch_monotonic = time.monotonic()
            return result
        except (UpdateFailed, ConfigEntryAuthFailed):
            raise
        except CloudUnreachable as err:
            raise UpdateFailed(f"Couldn't reach the Xiaomi cloud: {err}") from None
        except SessionExpired:
            raise ConfigEntryAuthFailed("Xiaomi cloud map session expired") from None
        except Exception as err:  # noqa: BLE001
            self._fetcher = None
            raise UpdateFailed(f"Map update error: {err}") from err

    async def _refresh_and_persist(self) -> bool:
        """Renew the cloud session via passToken and save the new tokens."""
        if self._cloud is None:
            return False
        if not await self.hass.async_add_executor_job(self._cloud.refresh):
            return False
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_SERVICE_TOKEN: self._cloud.service_token,
                CONF_SSECURITY: self._cloud.ssecurity,
                CONF_PASS_TOKEN: self._cloud.pass_token or "",
            },
        )
        _LOGGER.info("Renewed Xiaomi cloud session via passToken")
        return True
