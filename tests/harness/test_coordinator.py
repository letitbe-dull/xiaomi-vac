"""Harness tests for XiaomiVacuumCoordinator and XiaomiMapCoordinator."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.xiaomi_vac.const import (
    CONF_DEVICE_ID,
    CONF_MAC,
    CONF_MODEL,
    CONF_OWNER_UID,
    CONF_PASS_TOKEN,
    CONF_PASSWORD,
    CONF_SERVER,
    CONF_SERVICE_TOKEN,
    CONF_SSECURITY,
    CONF_USER_ID,
    CONF_USERNAME,
    CONF_WIFI_SN,
    MAP_IDLE_INTERVAL,
    MAP_SCAN_INTERVAL,
)
from custom_components.xiaomi_vac.cloud.connector import CloudUnreachable
from custom_components.xiaomi_vac.coordinator import XiaomiVacuumCoordinator
from custom_components.xiaomi_vac.device import DeviceCommunicationError
from custom_components.xiaomi_vac.map import MapResult, SessionExpired
from custom_components.xiaomi_vac.cloud.mqtt import MqttMessage
from custom_components.xiaomi_vac.map_coordinator import XiaomiMapCoordinator
from custom_components.xiaomi_vac.spec.types import Action


def _fake_result(map_id: int = 1, content_hash: str = "hash-a") -> MapResult:
    """A real MapResult (not a MagicMock) — Phase 2's cache upsert calls
    base64.b64encode on `.image_png`, which a MagicMock attribute can't survive."""
    return MapResult(
        image_png=f"png-{map_id}".encode(),
        attributes={"map_id": map_id},
        vector={"map_id": map_id},
        map_id=map_id,
        content_hash=content_hash,
    )


class _FakeCache:
    """Stand-in for MapCache: same shape, no real HA Store I/O.

    Phase 2's coordinator always serves from what's in the cache (a live
    decode is upserted before serving), so these tests need something that
    round-trips upserts without touching disk.
    """

    def __init__(self) -> None:
        self._maps: dict[int, SimpleNamespace] = {}

    def get(self, map_id):
        return self._maps.get(map_id)

    def all(self):
        return dict(self._maps)

    async def async_upsert(self, map_id, *, png, attributes, vector, content_hash, timestamp):
        self._maps[map_id] = SimpleNamespace(
            png=png, attributes=attributes, vector=vector,
            content_hash=content_hash, timestamp=timestamp,
        )
        return True

    async def async_prune(self, keep_ids):
        before = set(self._maps)
        self._maps = {k: v for k, v in self._maps.items() if k in keep_ids}
        return before != set(self._maps)


async def test_coordinator_raises_update_failed_on_communication_error(
    hass: HomeAssistant,
) -> None:
    """DeviceCommunicationError from device.status() must become UpdateFailed."""
    entry = MagicMock()
    device = MagicMock()
    device.model = "ijai.vacuum.v17"
    device.status.side_effect = DeviceCommunicationError("network timeout")

    coordinator = XiaomiVacuumCoordinator(hass, entry, device)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_coordinator_returns_status_on_success(
    hass: HomeAssistant,
) -> None:
    """Successful device.status() result passes through the coordinator."""
    entry = MagicMock()
    device = MagicMock()
    device.model = "ijai.vacuum.v17"
    fake_status = MagicMock()
    device.status.return_value = fake_status

    coordinator = XiaomiVacuumCoordinator(hass, entry, device)

    result = await coordinator._async_update_data()

    assert result is fake_status


def _map_entry(model: str) -> MagicMock:
    """Minimal config entry for map coordinator tests."""
    entry = MagicMock()
    entry.data = {
        CONF_MODEL: model,
        CONF_USERNAME: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_USER_ID: "12345",
        CONF_SSECURITY: "ssec",
        CONF_SERVICE_TOKEN: "svctoken",
        CONF_DEVICE_ID: "did123",
        CONF_SERVER: "cn",
        CONF_WIFI_SN: "",  # deliberately absent
        CONF_MAC: "",      # deliberately absent
    }
    return entry


@pytest.mark.parametrize("model", ["xiaomi.vacuum.c101", "dreame.vacuum.p2008", "viomi.vacuum.v18"])
async def test_map_coordinator_build_non_ijai_does_not_require_wifi_sn(
    hass: HomeAssistant,
    model: str,
) -> None:
    """Non-ijai brands must not raise UpdateFailed just because wifi_sn is absent."""
    entry = _map_entry(model)
    device = MagicMock()
    device.map_list.return_value = []
    control = MagicMock()
    control.data = None

    coord = XiaomiMapCoordinator(hass, entry, device, control)

    fake_fetcher = MagicMock()
    # slot "0" decodes, slot "1" doesn't — either is enough to serve a map.
    fake_fetcher.fetch.side_effect = [_fake_result(map_id=1), None]

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch.object(coord, "_build", return_value=fake_fetcher),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=lambda fn, *a: fn(*a))),
    ):
        # _build is patched so _async_update_data must not raise UpdateFailed
        # due to missing wifi_sn/mac; any failure here is a regression.
        result = await coord._async_update_data()

    assert result is not None


async def test_map_coordinator_build_ijai_raises_without_wifi_sn(
    hass: HomeAssistant,
) -> None:
    """ijai _build must raise UpdateFailed when wifi_sn is unavailable."""
    entry = _map_entry("ijai.vacuum.v17")
    device = MagicMock()
    device.profile.brand = "ijai"          # drives parser_key() -> required key inputs
    device.profile.map = None              # no upload action to derive
    device.get_wifi_sn.return_value = ""   # live read fails
    device.get_mac.return_value = "aa:bb:cc:dd:ee:ff"
    control = MagicMock()
    control.data = None

    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        pytest.raises(UpdateFailed, match="wifi_sn"),
    ):
        coord._build()


async def test_map_coordinator_persists_live_wifi_sn_and_mac(
    hass: HomeAssistant,
) -> None:
    """Live non-empty map key inputs are saved back to the config entry."""
    entry = _map_entry("ijai.vacuum.v17")
    device = MagicMock()
    device.profile = SimpleNamespace(brand="ijai", profile_id="ijai.v17", map=None)
    device.get_wifi_sn.return_value = "A" * 18
    device.get_mac.return_value = "AA:BB:CC:DD:EE:FF"
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch("custom_components.xiaomi_vac.map_coordinator.MapFetcher"),
        patch.object(hass.config_entries, "async_update_entry") as update,
    ):
        coord._build()
        coord._persist_pending_entry_updates()

    updated = update.call_args.kwargs["data"]
    assert updated[CONF_WIFI_SN] == "A" * 18
    assert updated[CONF_MAC] == "AA:BB:CC:DD:EE:FF"


@pytest.mark.parametrize(
    ("stored_owner_uid", "expected_owner_id"),
    [("7777777777", "7777777777"), (None, "12345"), ("", "12345")],
)
async def test_map_coordinator_map_key_owner_is_device_owner_else_logged_in_user(
    hass: HomeAssistant,
    stored_owner_uid: str | None,
    expected_owner_id: str,
) -> None:
    """The fetcher gets the stored device owner uid, or the logged-in user_id without one."""
    entry = _map_entry("ijai.vacuum.v17")
    if stored_owner_uid is not None:
        entry.data[CONF_OWNER_UID] = stored_owner_uid
    device = MagicMock()
    device.profile = SimpleNamespace(brand="ijai", profile_id="ijai.v17", map=None)
    device.get_wifi_sn.return_value = "A" * 18
    device.get_mac.return_value = "AA:BB:CC:DD:EE:FF"
    device.get_reported_owner_uid.return_value = None
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch("custom_components.xiaomi_vac.map_coordinator.MapFetcher") as fetcher,
    ):
        coord._build()

    assert fetcher.call_args.kwargs["user_id"] == expected_owner_id


async def test_map_coordinator_map_key_owner_prefers_uid_the_vacuum_reports(
    hass: HomeAssistant,
) -> None:
    """The uid from siid 7/piid 45 wins over the stored owner uid and the login."""
    entry = _map_entry("ijai.vacuum.v17")
    entry.data[CONF_OWNER_UID] = "7777777777"
    device = MagicMock()
    device.profile = SimpleNamespace(brand="ijai", profile_id="ijai.v17", map=None)
    device.get_wifi_sn.return_value = "A" * 18
    device.get_mac.return_value = "AA:BB:CC:DD:EE:FF"
    device.get_reported_owner_uid.return_value = "9999999999"
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch("custom_components.xiaomi_vac.map_coordinator.MapFetcher") as fetcher,
    ):
        coord._build()

    assert fetcher.call_args.kwargs["user_id"] == "9999999999"


@pytest.mark.parametrize(
    ("brand", "stored_owner_uid", "expected_source", "expected_matches"),
    [
        ("ijai", "7777777777", "owner_uid", False),
        ("ijai", "12345", "owner_uid", True),
        ("ijai", None, "user_id", None),
        ("ijai", "", "user_id", None),
        ("dreame", "7777777777", None, None),
    ],
)
async def test_cycle_record_names_the_map_key_owner_source_without_ids(
    hass: HomeAssistant,
    brand: str,
    stored_owner_uid: str | None,
    expected_source: str | None,
    expected_matches: bool | None,
) -> None:
    """The record says which id fed the ijai map key and whether the two ids match, never the ids."""
    coord = _map_coord(hass, f"{brand}.vacuum.x1")
    coord._device.profile = SimpleNamespace(brand=brand, profile_id=f"{brand}.x1", map=None)
    if stored_owner_uid is not None:
        coord.entry.data[CONF_OWNER_UID] = stored_owner_uid

    record = await _run_cycle(hass, coord)

    assert record["map_key_owner_source"] == expected_source
    assert record["map_key_owner_matches_user_id"] is expected_matches
    assert "7777777777" not in str(record)
    assert "12345" not in str(record)


async def test_map_coordinator_never_overwrites_stored_keys_with_blank_live_reads(
    hass: HomeAssistant,
) -> None:
    """Blank live reads fall back to stored wifi_sn/mac without persisting blanks."""
    entry = _map_entry("ijai.vacuum.v17")
    entry.data[CONF_WIFI_SN] = "B" * 18
    entry.data[CONF_MAC] = "11:22:33:44:55:66"
    device = MagicMock()
    device.profile = SimpleNamespace(brand="ijai", profile_id="ijai.v17", map=None)
    device.get_wifi_sn.return_value = ""
    device.get_mac.return_value = None
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch("custom_components.xiaomi_vac.map_coordinator.MapFetcher") as fetcher,
        patch.object(hass.config_entries, "async_update_entry") as update,
    ):
        coord._build()
        coord._persist_pending_entry_updates()

    assert fetcher.call_args.kwargs["wifi_sn"] == "B" * 18
    assert fetcher.call_args.kwargs["mac"] == "11:22:33:44:55:66"
    update.assert_not_called()


async def test_map_coordinator_build_logs_map_key_inputs_without_identifiers(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The map-key debug line says which inputs are present and prints none of their values."""
    entry = _map_entry("ijai.vacuum.v17")
    device = MagicMock()
    device.profile = SimpleNamespace(brand="ijai", profile_id="ijai.v17", map=None)
    device.get_wifi_sn.return_value = "SNSECRET0123456789"
    device.get_mac.return_value = "AA:BB:CC:DD:EE:FF"
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.xiaomi_vac.map_coordinator"),
        patch("custom_components.xiaomi_vac.map_coordinator.XiaomiCloud"),
        patch("custom_components.xiaomi_vac.map_coordinator.MapFetcher"),
    ):
        coord._build()

    assert "wifi_sn=set mac=set user_id=set device_id=set" in caplog.text
    for secret in ("SNSECRET0123456789", "AA:BB:CC:DD:EE:FF", "12345", "did123"):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# Map coordinator: _async_update_data advanced paths
# ---------------------------------------------------------------------------


def _map_coord(hass: HomeAssistant, model: str = "dreame.vacuum.p2008") -> XiaomiMapCoordinator:
    """Build a coordinator with a pre-set _fetcher mock."""
    entry = _map_entry(model)
    device = MagicMock()
    device.map_list.return_value = []
    control = MagicMock()
    control.data = None
    coord = XiaomiMapCoordinator(hass, entry, device, control)
    return coord


async def test_map_coordinator_session_expiry_triggers_pass_token_refresh(
    hass: HomeAssistant,
) -> None:
    """SessionExpired from a slot fetch → _refresh_and_persist called, retry succeeds."""
    coord = _map_coord(hass)

    fake_result = _fake_result(map_id=1)
    fetcher = MagicMock()
    # First attempt: both slots raise SessionExpired (every slot is tried
    # independently now, so a refresh is only triggered once neither
    # resolves). Retry after refresh: slot "0" decodes, slot "1" doesn't.
    fetcher.fetch.side_effect = [
        SessionExpired("token dead"), SessionExpired("token dead"),
        fake_result, None,
    ]
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    mock_refresh = AsyncMock(return_value=True)
    with (
        patch.object(coord, "_refresh_and_persist", new=mock_refresh),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    assert result.map_id == fake_result.map_id
    assert result.image_png == fake_result.image_png
    mock_refresh.assert_awaited_once()


async def test_map_coordinator_session_expiry_refresh_fails_raises_auth_failed(
    hass: HomeAssistant,
) -> None:
    """If passToken refresh itself fails, ConfigEntryAuthFailed must be raised."""
    coord = _map_coord(hass)

    fetcher = MagicMock()
    fetcher.fetch.side_effect = SessionExpired("dead")
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_refresh_and_persist", new=AsyncMock(return_value=False)),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coord._async_update_data()


async def test_map_coordinator_unreachable_cloud_raises_update_failed_not_reauth(
    hass: HomeAssistant,
) -> None:
    """A map URL timeout is a network problem, not an expired session."""
    coord = _map_coord(hass)

    fetcher = MagicMock()
    fetcher.fetch.side_effect = CloudUnreachable("tw timed out")
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    mock_refresh = AsyncMock(return_value=True)
    with (
        patch.object(coord, "_refresh_and_persist", new=mock_refresh),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()
    mock_refresh.assert_not_awaited()


async def test_map_coordinator_unreachable_during_refresh_raises_update_failed_not_reauth(
    hass: HomeAssistant,
) -> None:
    """A passToken renewal that can't reach Xiaomi must not force a reauth."""
    coord = _map_coord(hass)

    fetcher = MagicMock()
    fetcher.fetch.side_effect = SessionExpired("dead")
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(
            coord, "_refresh_and_persist",
            new=AsyncMock(side_effect=CloudUnreachable("account.xiaomi.com timed out")),
        ),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_map_coordinator_session_still_expired_after_refresh_raises_update_failed(
    hass: HomeAssistant,
) -> None:
    """A second SessionExpired right after a *successful* passToken refresh is
    not an auth problem (refresh just proved the credentials are good) — it
    must surface as UpdateFailed, not bounce the user back into reauth."""
    coord = _map_coord(hass)

    fetcher = MagicMock()
    fetcher.fetch.side_effect = SessionExpired("dead")
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_refresh_and_persist", new=AsyncMock(return_value=True)),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_map_coordinator_serves_surviving_slot_when_other_slot_is_permanently_dead(
    hass: HomeAssistant,
) -> None:
    """One cloud object (e.g. Map Obj Name) can be permanently unavailable
    ("-6 invalid config for fds"-style) while a different object for the
    same device (e.g. Trajectory Obj Name) still resolves fine. _fetch_slots
    must try every slot independently and serve from whichever one works,
    never demanding a reauth just because ONE slot is dead."""
    coord = _map_coord(hass)

    fake_result = _fake_result(map_id=1)
    fetcher = MagicMock()

    def _fetch(slot):
        if slot == "0":
            raise SessionExpired("this object is permanently dead")
        return fake_result

    fetcher.fetch.side_effect = _fetch
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    mock_refresh = AsyncMock(return_value=True)
    with (
        patch.object(coord, "_refresh_and_persist", new=mock_refresh),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    assert result.map_id == fake_result.map_id
    assert result.image_png == fake_result.image_png
    # Slot "1" resolved on the very first pass — no refresh/reauth needed.
    mock_refresh.assert_not_awaited()


async def test_map_coordinator_none_result_resets_fetcher_and_raises(
    hass: HomeAssistant,
) -> None:
    """Both slots decoding to None (Key B / bad AES key) with nothing cached
    yet resets the fetcher and raises UpdateFailed."""
    coord = _map_coord(hass)

    fetcher = MagicMock()
    fetcher.fetch.return_value = None   # both slots: decode failure
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(UpdateFailed, match="Waiting for a readable map"),
    ):
        await coord._async_update_data()

    # Fetcher must be cleared so next cycle re-reads live key inputs.
    assert coord._fetcher is None


async def test_map_coordinator_stale_key_rebuild_on_next_cycle(
    hass: HomeAssistant,
) -> None:
    """After a None result clears the fetcher, the next call rebuilds it via _build."""
    coord = _map_coord(hass)

    fake_result = _fake_result(map_id=1)
    good_fetcher = MagicMock()
    good_fetcher.fetch.return_value = fake_result

    null_fetcher = MagicMock()
    null_fetcher.fetch.return_value = None

    coord._fetcher = null_fetcher

    async def _exec(fn, *a):
        return fn(*a)

    # First call: both slots None → fetcher reset, UpdateFailed raised.
    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()

    assert coord._fetcher is None

    # Second call: _build called (returns good fetcher), map succeeds.
    with (
        patch.object(coord, "_build", return_value=good_fetcher),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    assert result.map_id == fake_result.map_id
    assert result.image_png == fake_result.image_png


async def test_map_coordinator_no_fetcher_calls_build(
    hass: HomeAssistant,
) -> None:
    """On first update (no fetcher yet) _build is called to create one."""
    coord = _map_coord(hass)
    assert coord._fetcher is None

    fake_result = _fake_result(map_id=1)
    fetcher = MagicMock()
    fetcher.fetch.return_value = fake_result

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_build", return_value=fetcher),
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    assert result.map_id == fake_result.map_id
    assert result.image_png == fake_result.image_png
    assert coord._fetcher is fetcher


async def test_map_coordinator_pass_token_persisted_after_refresh(
    hass: HomeAssistant,
) -> None:
    """_refresh_and_persist must write the new tokens back to the config entry."""
    coord = _map_coord(hass)

    cloud = MagicMock()
    cloud.service_token = "new_svc"
    cloud.ssecurity = "new_sec"
    cloud.pass_token = "new_pass"
    cloud.refresh.return_value = True
    coord._cloud = cloud

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
    ):
        ok = await coord._refresh_and_persist()

    assert ok is True
    mock_update.assert_called_once()
    updated_data = mock_update.call_args.kwargs["data"]
    assert updated_data[CONF_SERVICE_TOKEN] == "new_svc"
    assert updated_data[CONF_SSECURITY] == "new_sec"
    assert updated_data[CONF_PASS_TOKEN] == "new_pass"


# ---------------------------------------------------------------------------
# Map coordinator: two-slot fetch and cache-serve (Phase 5)
# ---------------------------------------------------------------------------


async def test_map_coordinator_two_slot_fallback_slot1_decodes(
    hass: HomeAssistant,
) -> None:
    """Slot 0 is Key B (None); slot 1 decrypts → result is served and cached.

    Both slots must always be tried (not short-circuited on the first None),
    and a Key-A decrypt from either slot must update the cache."""
    coord = _map_coord(hass)

    slot1 = _fake_result(map_id=1, content_hash="hash-slot1")
    fetcher = MagicMock()
    fetcher.fetch.side_effect = [None, slot1]  # slot "0" Key B, slot "1" Key A
    coord._fetcher = fetcher

    fake_cache = _FakeCache()

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=fake_cache)),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    # Slot 1 result must be served.
    assert result is not None
    assert result.image_png == slot1.image_png
    assert result.content_hash == slot1.content_hash

    # Both slots were tried — fetch called exactly twice.
    assert fetcher.fetch.call_count == 2

    # Cache must hold slot 1's render (verifies the upsert path ran).
    cached = fake_cache.get(1)
    assert cached is not None
    assert cached.png == slot1.image_png
    assert cached.content_hash == slot1.content_hash


async def test_map_coordinator_serves_from_cache_when_both_slots_key_b(
    hass: HomeAssistant,
) -> None:
    """Both slots Key B (None) but a prior Key-A render is cached → camera stays live.

    Verifies the core map-reliability success metric: a Key-B upload never
    blanks the camera when the cache holds a readable copy. The served
    MapResult must be byte-for-byte identical to what a live decode would
    produce (serve-parity)."""
    coord = _map_coord(hass)
    coord._device.map_list.return_value = [{"id": 42, "cur": True, "name": "Ground Floor"}]

    fetcher = MagicMock()
    fetcher.fetch.return_value = None  # both slots Key B this cycle
    coord._fetcher = fetcher

    fake_cache = _FakeCache()
    await fake_cache.async_upsert(
        42,
        png=b"ground-floor-prior-render",
        attributes={"rooms": 3},
        vector={"map_id": 42},
        content_hash="hash-prior",
        timestamp=500.0,
    )

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=fake_cache)),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        result = await coord._async_update_data()

    # Cached render served without raising UpdateFailed — camera stays available.
    assert result is not None
    assert result.image_png == b"ground-floor-prior-render"
    assert result.attributes == {"rooms": 3}
    assert result.content_hash == "hash-prior"


@pytest.mark.parametrize(
    ("activity", "slot1_map_id", "expected_png"),
    [
        ("cleaning", 7, b"slot0-render"),
        ("returning", 7, b"slot0-render"),
        ("docked", 7, b"slot1-render"),
        ("cleaning", 8, b"slot1-render"),
    ],
    ids=["cleaning-keeps-slot0", "returning-keeps-slot0", "docked-follows-slots", "new-map-id-follows-slots"],
)
async def test_slot1_only_cycle_keeps_last_slot0_render_mid_clean(
    hass: HomeAssistant, activity: str, slot1_map_id: int, expected_png: bytes,
) -> None:
    """MH1: during a clean, a slot-1-only cycle keeps serving the last slot-0 map for that map id; docked or on a new map id the served map follows the slots."""
    coord = _map_coord(hass)
    slot0 = MapResult(
        image_png=b"slot0-render", attributes={}, vector={"map_id": 7, "trail": "slot0"},
        map_id=7, content_hash="hash-slot0",
    )
    slot1 = MapResult(
        image_png=b"slot1-render", attributes={}, vector={"map_id": slot1_map_id, "trail": "slot1"},
        map_id=slot1_map_id, content_hash="hash-slot1",
    )
    fetcher = MagicMock()
    fetcher.fetch.side_effect = [slot0, None, None, slot1]  # cycle 1: slot 0 opens; cycle 2: only slot 1 opens
    coord._fetcher = fetcher
    fake_cache = _FakeCache()

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=fake_cache)),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        coord._control.data = SimpleNamespace(activity="cleaning")
        await coord._async_update_data()
        coord._control.data = SimpleNamespace(activity=activity)
        result = await coord._async_update_data()

    assert result.map_id == slot1_map_id
    assert result.image_png == expected_png
    assert result.vector["trail"] == expected_png.decode().removesuffix("-render")


# ---------------------------------------------------------------------------
# Map refresh movement action
# ---------------------------------------------------------------------------


def _refreshable_map_coord(
    hass: HomeAssistant, activity: str = "docked",
) -> XiaomiMapCoordinator:
    coord = _map_coord(hass)
    coord._device.profile.map = object()
    coord._device.core.start = object()
    coord._device.core.charge = object()
    coord._device.start = MagicMock()
    coord._device.return_home = MagicMock()
    coord._control.data = SimpleNamespace(activity=activity)
    coord._control.async_request_refresh = AsyncMock()
    return coord


async def test_refresh_map_with_movement_requires_confirmation(
    hass: HomeAssistant,
) -> None:
    coord = _refreshable_map_coord(hass)

    with pytest.raises(HomeAssistantError, match="confirm_movement"):
        await coord.async_refresh_map_with_movement(
            confirm_movement=False, use_mqtt=True,
        )

    coord._device.start.assert_not_called()
    coord._device.return_home.assert_not_called()


async def test_refresh_map_with_movement_refuses_when_not_docked_or_idle(
    hass: HomeAssistant,
) -> None:
    coord = _refreshable_map_coord(hass, activity="cleaning")

    with pytest.raises(HomeAssistantError, match="docked or idle"):
        await coord.async_refresh_map_with_movement(
            confirm_movement=True, use_mqtt=True,
        )

    coord._device.start.assert_not_called()
    coord._device.return_home.assert_not_called()


async def test_refresh_map_with_movement_refuses_single_flight(
    hass: HomeAssistant,
) -> None:
    coord = _refreshable_map_coord(hass)
    await coord._refresh_map_lock.acquire()
    try:
        with pytest.raises(HomeAssistantError, match="already running"):
            await coord.async_refresh_map_with_movement(
                confirm_movement=True, use_mqtt=True,
            )
    finally:
        coord._refresh_map_lock.release()

    coord._device.start.assert_not_called()


async def test_refresh_map_with_movement_uses_mqtt_wait_and_docks(
    hass: HomeAssistant,
) -> None:
    coord = _refreshable_map_coord(hass)

    async def _exec(fn, *args):
        return fn(*args)

    wait = AsyncMock()
    with (
        patch.object(coord, "_async_wait_for_mqtt_upload", new=wait),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord.async_refresh_map_with_movement(
            confirm_movement=True, use_mqtt=True,
        )

    coord._device.start.assert_called_once()
    coord._device.return_home.assert_called_once()
    wait.assert_awaited_once()


async def test_refresh_map_with_movement_fallback_polls_and_docks(
    hass: HomeAssistant,
) -> None:
    coord = _refreshable_map_coord(hass)

    async def _exec(fn, *args):
        return fn(*args)

    poll = AsyncMock()
    with (
        patch.object(coord, "_async_poll_for_live_map", new=poll),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord.async_refresh_map_with_movement(
            confirm_movement=True, use_mqtt=False,
        )

    coord._device.start.assert_called_once()
    coord._device.return_home.assert_called_once()
    poll.assert_awaited_once_with(0.0)


async def test_refresh_map_with_movement_docks_even_when_start_raises(
    hass: HomeAssistant,
) -> None:
    """If start() throws, the vacuum must still return to dock (finally guarantee)."""
    coord = _refreshable_map_coord(hass)
    coord._device.start.side_effect = Exception("motor failure")

    async def _exec(fn, *args):
        return fn(*args)

    with (
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        pytest.raises(Exception, match="motor failure"),
    ):
        await coord.async_refresh_map_with_movement(confirm_movement=True, use_mqtt=True)

    coord._device.return_home.assert_called_once()


# ---------------------------------------------------------------------------
# MQTT event → debounced fetch
# ---------------------------------------------------------------------------


async def test_mqtt_upload_event_schedules_debounce_task(hass: HomeAssistant) -> None:
    """event_occured/10/6 creates a debounce task on the coordinator."""
    coord = _map_coord(hass)
    coord.async_refresh = AsyncMock()

    msg = MqttMessage(kind="event", topic="x", siid=10, eiid=6)
    assert coord._mqtt_debounce_task is None

    with patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 60):
        await coord.async_on_mqtt_message(msg)

    assert coord._mqtt_debounce_task is not None
    coord._mqtt_debounce_task.cancel()  # tidy up


async def test_map_upload_request_uses_active_map_and_throttles(
    hass: HomeAssistant,
) -> None:
    """Coordinator upload requests use the active map id and throttle repeats."""
    coord = _map_coord(hass)
    coord._map_list_meta = [{"id": 7, "cur": True, "name": "Upstairs"}]

    async def _exec(fn, *args):
        return fn(*args)

    with (
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        patch("custom_components.xiaomi_vac.map_coordinator.time.monotonic",
              side_effect=[100.0, 101.0]),
    ):
        first = await coord.async_request_map_upload()
        second = await coord.async_request_map_upload()

    assert first is True
    assert second is False
    coord._device.request_map_upload.assert_called_once_with(7)


def _cloud_upload_coord(hass: HomeAssistant, cloud: MagicMock | None) -> XiaomiMapCoordinator:
    """A coordinator on map 7 whose device declares ijai's 10/14 then 10/2 upload actions."""
    coord = _map_coord(hass)
    coord._map_list_meta = [{"id": 7, "cur": True, "name": "Upstairs"}]
    coord._cloud = cloud
    coord._device.map_upload_actions.return_value = [
        Action(siid=10, aiid=14), Action(siid=10, aiid=2),
    ]
    return coord


async def _run_upload_request(hass: HomeAssistant, coord: XiaomiMapCoordinator) -> bool:
    async def _exec(fn, *args):
        return fn(*args)

    with patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)):
        return await coord.async_request_map_upload()


async def test_map_upload_request_goes_through_the_cloud_first(hass: HomeAssistant) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    coord = _cloud_upload_coord(hass, cloud)

    assert await _run_upload_request(hass, coord) is True

    cloud.cloud_action.assert_called_once_with("cn", "did123", 10, 14, [7])
    coord._device.request_map_upload.assert_not_called()


async def test_map_upload_request_tries_10_2_when_the_cloud_rejects_10_14(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.side_effect = [{"code": -1}, {"code": 0}]
    coord = _cloud_upload_coord(hass, cloud)

    assert await _run_upload_request(hass, coord) is True

    assert cloud.cloud_action.call_args_list == [
        call("cn", "did123", 10, 14, [7]),
        call("cn", "did123", 10, 2, [7]),
    ]
    coord._device.request_map_upload.assert_not_called()


async def test_map_upload_request_falls_back_to_local_when_the_cloud_rejects_both(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": -1}
    coord = _cloud_upload_coord(hass, cloud)

    assert await _run_upload_request(hass, coord) is True

    assert cloud.cloud_action.call_count == 2
    coord._device.request_map_upload.assert_called_once_with(7)


async def test_map_upload_request_falls_back_to_local_when_the_cloud_raises(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.side_effect = RuntimeError("network down")
    coord = _cloud_upload_coord(hass, cloud)

    assert await _run_upload_request(hass, coord) is True

    coord._device.request_map_upload.assert_called_once_with(7)


async def test_map_upload_request_goes_local_when_there_is_no_cloud_session(
    hass: HomeAssistant,
) -> None:
    coord = _cloud_upload_coord(hass, None)

    assert await _run_upload_request(hass, coord) is True

    coord._device.request_map_upload.assert_called_once_with(7)


async def test_map_upload_request_reports_failure_when_cloud_and_local_both_fail(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": -1}
    coord = _cloud_upload_coord(hass, cloud)
    coord._device.request_map_upload.side_effect = RuntimeError("-9999")

    assert await _run_upload_request(hass, coord) is False


async def test_mqtt_upload_event_refreshes_without_requesting_an_upload(
    hass: HomeAssistant,
) -> None:
    """event_occured/10/6 is the answer to an upload, so it must not ask for another."""
    cloud = MagicMock()
    coord = _cloud_upload_coord(hass, cloud)
    coord.async_refresh = AsyncMock()

    async def _exec(fn, *args):
        return fn(*args)

    msg = MqttMessage(kind="event", topic="x", siid=10, eiid=6)
    with (
        patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 0),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord.async_on_mqtt_message(msg)
        await asyncio.sleep(0.05)

    cloud.cloud_action.assert_not_called()
    coord._device.request_map_upload.assert_not_called()
    coord.async_refresh.assert_awaited_once()


async def test_mqtt_curmap_then_upload_event_requests_one_upload(hass: HomeAssistant) -> None:
    """A curMapId push and the upload event it provokes, in one burst, ask once."""
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    coord = _cloud_upload_coord(hass, cloud)
    coord.async_refresh = AsyncMock()

    async def _exec(fn, *args):
        return fn(*args)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 0),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord.async_on_mqtt_message(
            MqttMessage(kind="property", topic="x", siid=10, piid=2, value=7)
        )
        await coord.async_on_mqtt_message(MqttMessage(kind="event", topic="x", siid=10, eiid=6))
        await asyncio.sleep(0.05)

    cloud.cloud_action.assert_called_once_with("cn", "did123", 10, 14, [7])
    coord.async_refresh.assert_awaited_once()


async def _run_cycle(hass: HomeAssistant, coord: XiaomiMapCoordinator) -> dict:
    fetcher = MagicMock()
    fetcher.fetch.side_effect = [_fake_result(map_id=7), None]
    coord._fetcher = fetcher

    async def _exec(fn, *args):
        return fn(*args)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord._async_update_data()
    return coord.last_cycle.as_dict()


async def test_cycle_record_shows_an_upload_request_sent_through_the_cloud(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    coord = _cloud_upload_coord(hass, cloud)
    await _run_upload_request(hass, coord)

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is True
    assert record["upload_request_route"] == "cloud"
    assert record["upload_request_ok"] is True


async def test_cycle_record_shows_a_cloud_rejection_that_fell_back_to_local(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": -1}
    coord = _cloud_upload_coord(hass, cloud)
    await _run_upload_request(hass, coord)

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is True
    assert record["upload_request_route"] == "local"
    assert record["upload_request_ok"] is True


async def test_cycle_record_shows_a_failed_upload_request(hass: HomeAssistant) -> None:
    coord = _cloud_upload_coord(hass, None)
    coord._device.request_map_upload.side_effect = RuntimeError("-9999")
    await _run_upload_request(hass, coord)

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is True
    assert record["upload_request_route"] == "local"
    assert record["upload_request_ok"] is False


async def test_cycle_record_shows_no_upload_request_on_a_plain_poll(hass: HomeAssistant) -> None:
    coord = _cloud_upload_coord(hass, MagicMock())

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is False
    assert record["upload_request_route"] is None
    assert record["upload_request_ok"] is None


async def test_cycle_record_does_not_carry_an_upload_request_into_the_next_cycle(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    coord = _cloud_upload_coord(hass, cloud)
    await _run_upload_request(hass, coord)
    await _run_cycle(hass, coord)

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is False


async def test_cycle_record_ignores_a_throttled_upload_request(hass: HomeAssistant) -> None:
    coord = _cloud_upload_coord(hass, None)
    await _run_upload_request(hass, coord)
    await _run_cycle(hass, coord)
    assert await _run_upload_request(hass, coord) is False  # inside the 30 s throttle

    record = await _run_cycle(hass, coord)

    assert record["upload_request_sent"] is False


async def test_map_interval_drops_to_30s_when_a_clean_starts_without_a_map_poll(
    hass: HomeAssistant,
) -> None:
    coord = _map_coord(hass)
    assert coord.update_interval.total_seconds() == MAP_IDLE_INTERVAL
    on_control_update = coord._control.async_add_listener.call_args.args[0]

    coord._control.data = SimpleNamespace(activity="cleaning")
    on_control_update()

    assert coord.update_interval.total_seconds() == 30
    await coord.async_shutdown()


async def test_map_poll_while_cleaning_asks_for_an_upload_once_per_throttle_window(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    cloud.cloud_action.return_value = {"code": 0}
    coord = _cloud_upload_coord(hass, cloud)
    coord._control.data = SimpleNamespace(activity="cleaning")

    first = await _run_cycle(hass, coord)
    second = await _run_cycle(hass, coord)

    assert first["upload_request_sent"] is True
    assert first["upload_request_route"] == "cloud"
    assert second["upload_request_sent"] is False
    cloud.cloud_action.assert_called_once_with("cn", "did123", 10, 14, [7])


async def test_mqtt_curmap_event_uploads_selected_map_and_refreshes(
    hass: HomeAssistant,
) -> None:
    """MQTT curMapId changes trigger one upload wrapper call and one refresh."""
    coord = _map_coord(hass)
    coord.async_refresh = AsyncMock()

    async def _exec(fn, *args):
        return fn(*args)

    msg = MqttMessage(kind="property", topic="x", siid=10, piid=2, value=7)
    with (
        patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 0),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord.async_on_mqtt_message(msg)
        await asyncio.sleep(0.05)

    coord._device.request_map_upload.assert_called_once_with(7)
    coord.async_refresh.assert_awaited_once()


async def test_mqtt_curmap_property_updates_active_id(hass: HomeAssistant) -> None:
    """properties_changed/10/2 stores the new curMapId on the coordinator."""
    coord = _map_coord(hass)
    coord.async_refresh = AsyncMock()

    msg = MqttMessage(kind="property", topic="x", siid=10, piid=2, value=7)

    with patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 60):
        await coord.async_on_mqtt_message(msg)

    assert coord._mqtt_active_id == 7
    coord._mqtt_debounce_task.cancel()


async def test_mqtt_burst_coalesces_to_single_refresh(hass: HomeAssistant) -> None:
    """Three rapid upload events within the debounce window trigger one async_refresh."""
    coord = _map_coord(hass)
    coord.async_refresh = AsyncMock()

    msg = MqttMessage(kind="event", topic="x", siid=10, eiid=6)

    with patch("custom_components.xiaomi_vac.map_coordinator._DEBOUNCE_SECONDS", 0):
        await coord.async_on_mqtt_message(msg)
        await coord.async_on_mqtt_message(msg)
        await coord.async_on_mqtt_message(msg)
        await asyncio.sleep(0.05)

    coord.async_refresh.assert_awaited_once()


# ---------------------------------------------------------------------------
# Live vacuum position: newest source wins
# ---------------------------------------------------------------------------

_MQTT_VACUUM = {"x": 100.0, "y": 200.0, "a": 30}
_DECODED_VACUUM = {"x": 5.0, "y": 6.0, "a": 7}


def _live_frame_bytes(x: int, y: int, angle: int) -> bytes:
    """A P-frame header: 4 pad bytes, type 'P', then x, y, angle as signed LE int16."""
    header = b"\x00" * 4 + b"P" + b"".join(v.to_bytes(2, "little", signed=True) for v in (x, y, angle))
    return header.ljust(27, b"\x00")


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (("mqtt", "refresh"), _DECODED_VACUUM),
        (("refresh", "mqtt"), _MQTT_VACUUM),
    ],
    ids=["mqtt-then-refresh", "refresh-then-mqtt"],
)
async def test_served_vacuum_position_is_the_newest_of_mqtt_and_decoded_map(
    hass: HomeAssistant, order: tuple[str, str], expected: dict,
) -> None:
    """MH1: the served vector's vacuum position follows whichever of MQTT frame or full map refresh came last."""
    coord = _map_coord(hass)
    coord._device.map_list.return_value = [{"id": 42, "cur": True, "name": "Ground Floor"}]

    decoded = MapResult(
        image_png=b"png-42",
        attributes={"map_id": 42},
        vector={"map_id": 42, "vacuum": dict(_DECODED_VACUUM)},
        map_id=42,
        content_hash="hash-decoded",
    )
    fetcher = MagicMock()
    fetcher._brand = "dreame"
    fetcher._overlay_units = 1
    fetcher.fetch.return_value = decoded
    fetcher.decode_live_frame.return_value = _live_frame_bytes(100, 200, 30)
    fetcher._result_from_unpacked.return_value = SimpleNamespace(image_png=b"live", attributes={})
    coord._fetcher = fetcher

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        if order == ("mqtt", "refresh"):
            await coord._async_on_live_frame("frame")
            coord.data = await coord._async_update_data()
        else:
            coord.data = await coord._async_update_data()
            await coord._async_on_live_frame("frame")

    assert coord.data.vector["vacuum"] == expected
    active = next(m for m in coord.data.maps if m["active"])
    assert active["vacuum"] == expected


async def test_p_frame_inside_throttle_moves_position_without_full_render_and_next_render_uses_latest_i_frame(
    hass: HomeAssistant,
) -> None:
    """MH4: a P-frame inside the render throttle moves the served position with no full render; the next full render draws from the latest I-frame."""
    coord = _map_coord(hass)
    coord.data = MapResult(
        image_png=b"base",
        attributes={},
        vector={"map_id": 1, "vacuum": dict(_DECODED_VACUUM)},
        map_id=1,
        content_hash="hash-base",
    )

    def _frame(kind: bytes, x: int, y: int, tag: int) -> bytes:
        header = b"\x00" * 4 + kind + b"".join(v.to_bytes(2, "little", signed=True) for v in (x, y, 0))
        return header.ljust(26, b"\x00") + bytes([tag])

    i_frame_1 = _frame(b"I", 10, 20, 1)
    p_frame_1 = _frame(b"P", 11, 21, 2)
    i_frame_2 = _frame(b"I", 30, 40, 3)
    p_frame_2 = _frame(b"P", 31, 41, 4)
    frames = {"i1": i_frame_1, "p1": p_frame_1, "i2": i_frame_2, "p2": p_frame_2}

    fetcher = MagicMock()
    fetcher._brand = "dreame"
    fetcher._overlay_units = 1
    fetcher.decode_live_frame.side_effect = lambda value: frames[value]
    fetcher.with_vacuum_position.side_effect = lambda base, pos: base
    fetcher._result_from_unpacked.return_value = SimpleNamespace(image_png=b"full", attributes={})
    fetcher.render_position_only.return_value = SimpleNamespace(image_png=b"dot", attributes={})
    coord._fetcher = fetcher

    clock = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])

    async def _exec(fn, *a):
        return fn(*a)

    with (
        patch("custom_components.xiaomi_vac.map_coordinator.time", fake_time),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
    ):
        await coord._async_on_live_frame("i1")
        assert fetcher._result_from_unpacked.call_count == 1
        assert fetcher._result_from_unpacked.call_args.args[0] == i_frame_1

        clock[0] += 2.0
        await coord._async_on_live_frame("p1")
        assert fetcher._result_from_unpacked.call_count == 1
        fetcher.render_position_only.assert_called_once_with((11, 21, 0))
        assert coord.data.vector["vacuum"] == {"x": 11.0, "y": 21.0, "a": 0}

        clock[0] += 10.0
        await coord._async_on_live_frame("i2")
        assert fetcher._result_from_unpacked.call_count == 2
        assert fetcher._result_from_unpacked.call_args.args[0] == i_frame_2

        clock[0] += 2.0
        await coord._async_on_live_frame("p2")
        assert fetcher._result_from_unpacked.call_count == 2
        assert coord.data.vector["vacuum"] == {"x": 31.0, "y": 41.0, "a": 0}


# ---------------------------------------------------------------------------
# Map coordinator: on-demand refresh while docked/idle (#76, PR #96)
# ---------------------------------------------------------------------------


def _docked_map_coord(hass: HomeAssistant, activity: str = "docked") -> XiaomiMapCoordinator:
    coord = _map_coord(hass)
    coord._control.data = SimpleNamespace(activity=activity)
    coord.async_request_refresh = AsyncMock()
    return coord


@pytest.mark.parametrize("activity", ["cleaning", "returning"])
async def test_ensure_fresh_is_a_no_op_while_active(
    hass: HomeAssistant, activity: str
) -> None:
    coord = _docked_map_coord(hass, activity)
    coord.data = None
    coord.ensure_fresh()
    await hass.async_block_till_done()
    coord.async_request_refresh.assert_not_awaited()


async def test_ensure_fresh_fetches_on_cold_start_and_throttles_repeats(
    hass: HomeAssistant,
) -> None:
    coord = _docked_map_coord(hass)
    coord.data = None
    clock = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    with patch("custom_components.xiaomi_vac.map_coordinator.time", fake_time):
        coord.ensure_fresh()
        await hass.async_block_till_done()
        assert coord.async_request_refresh.await_count == 1

        # Still no data (the fetch failed): a quick second view doesn't kick again.
        clock[0] += 5
        coord.ensure_fresh()
        await hass.async_block_till_done()
        assert coord.async_request_refresh.await_count == 1

        clock[0] += 30
        coord.ensure_fresh()
        await hass.async_block_till_done()
        assert coord.async_request_refresh.await_count == 2


async def test_ensure_fresh_does_not_stack_concurrent_refreshes(
    hass: HomeAssistant,
) -> None:
    coord = _docked_map_coord(hass)
    coord.data = None
    gate = asyncio.Event()
    calls = 0

    async def _slow_refresh() -> None:
        nonlocal calls
        calls += 1
        await gate.wait()

    coord.async_request_refresh = _slow_refresh
    coord._last_on_demand_kick = None
    coord.ensure_fresh()
    await asyncio.sleep(0)
    coord._last_on_demand_kick = None  # rule the throttle out; only the in-flight guard is left
    coord.ensure_fresh()
    await asyncio.sleep(0)
    assert calls == 1
    gate.set()
    await hass.async_block_till_done()


async def test_ensure_fresh_serves_cache_when_switch_off(hass: HomeAssistant) -> None:
    coord = _docked_map_coord(hass)
    coord.data = _fake_result()
    coord.idle_on_demand_refresh = False
    coord.ensure_fresh()
    await hass.async_block_till_done()
    coord.async_request_refresh.assert_not_awaited()


async def test_ensure_fresh_refreshes_stale_cache_when_switch_on(
    hass: HomeAssistant,
) -> None:
    coord = _docked_map_coord(hass)
    coord.data = _fake_result()
    coord.idle_on_demand_refresh = True
    clock = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    with patch("custom_components.xiaomi_vac.map_coordinator.time", fake_time):
        coord._last_fetch_monotonic = 990.0  # fetched 10s ago: fresh enough
        coord.ensure_fresh()
        await hass.async_block_till_done()
        coord.async_request_refresh.assert_not_awaited()

        coord._last_fetch_monotonic = 960.0  # 40s ago: stale
        coord.ensure_fresh()
        await hass.async_block_till_done()
        coord.async_request_refresh.assert_awaited_once()


async def test_set_idle_safety_net_seconds_reschedules_when_docked(
    hass: HomeAssistant,
) -> None:
    coord = _docked_map_coord(hass)
    with patch.object(coord, "_schedule_refresh") as schedule:
        coord.set_idle_safety_net_seconds(120)
        assert coord.update_interval == timedelta(seconds=120)
        schedule.assert_called_once()

        # Same value again: nothing to reschedule.
        coord.set_idle_safety_net_seconds(120)
        schedule.assert_called_once()


async def test_set_idle_safety_net_seconds_keeps_fast_poll_while_cleaning(
    hass: HomeAssistant,
) -> None:
    coord = _docked_map_coord(hass, "cleaning")
    coord._tune_interval()
    with patch.object(coord, "_schedule_refresh") as schedule:
        coord.set_idle_safety_net_seconds(120)
    assert coord.update_interval == timedelta(seconds=MAP_SCAN_INTERVAL)
    assert coord.idle_safety_net_seconds == 120
    schedule.assert_not_called()


async def test_map_is_fetched_once_about_a_minute_after_the_vacuum_leaves_a_clean(
    hass: HomeAssistant,
) -> None:
    from pytest_homeassistant_custom_component.common import async_fire_time_changed
    from homeassistant.util import dt as dt_util

    coord = _map_coord(hass)
    assert coord.idle_on_demand_refresh is False
    fetcher = MagicMock()
    fetcher.fetch.side_effect = lambda slot: _fake_result(map_id=7) if slot == "0" else None
    coord._fetcher = fetcher
    on_control_update = coord._control.async_add_listener.call_args.args[0]

    async def _exec(fn, *args):
        return fn(*args)

    def _become(activity: str) -> None:
        coord._control.data = SimpleNamespace(activity=activity)
        on_control_update()

    async def _after(seconds: float) -> None:
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done()

    with (
        patch.object(coord, "_ensure_cache", new=AsyncMock(return_value=_FakeCache())),
        patch.object(hass, "async_add_executor_job", new=AsyncMock(side_effect=_exec)),
        # Take the regular poll timer out so only the post-clean fetch is counted.
        patch.object(coord, "_schedule_refresh"),
    ):
        _become("cleaning")
        _become("returning")
        await asyncio.sleep(0)
        await _after(600)
        assert fetcher.fetch.call_count == 0  # active: no extra fetch

        _become("docked")
        await asyncio.sleep(0)
        assert fetcher.fetch.call_count == 0  # not immediate

        await _after(61)
        assert fetcher.fetch.call_count == 2  # one cycle reads both slots

        _become("docked")
        _become("idle")
        _become("docked")
        await asyncio.sleep(0)
        await _after(120)
        await _after(600)
        assert fetcher.fetch.call_count == 2  # repeated idle polls add nothing

    await coord.async_shutdown()


# ---------------------------------------------------------------------------
# Map coordinator: the vacuum stops answering in the middle of a clean
# ---------------------------------------------------------------------------


def _stop_answering_mid_clean(coord: XiaomiMapCoordinator):
    """Start a clean, then fail a status poll: `data` stays on the last known status."""
    on_control_update = coord._control.async_add_listener.call_args.args[0]
    coord._control.data = SimpleNamespace(activity="cleaning")
    on_control_update()
    coord._control.last_update_success = False
    on_control_update()
    return on_control_update


async def test_map_poll_slows_down_when_the_vacuum_stops_answering_mid_clean(
    hass: HomeAssistant,
) -> None:
    cloud = MagicMock()
    coord = _cloud_upload_coord(hass, cloud)
    with patch.object(coord, "_schedule_refresh") as schedule:
        on_control_update = _stop_answering_mid_clean(coord)
        cycle = await _run_cycle(hass, coord)
        assert coord.update_interval == timedelta(seconds=MAP_IDLE_INTERVAL)
        assert cycle["upload_request_sent"] is False
        cloud.cloud_action.assert_not_called()

        # It answers again, still cleaning: back to the fast poll right away.
        schedule.reset_mock()
        coord._control.last_update_success = True
        on_control_update()
        assert coord.update_interval == timedelta(seconds=MAP_SCAN_INTERVAL)
        schedule.assert_called_once()


async def test_missed_status_poll_mid_clean_does_not_push_back_the_map_poll(
    hass: HomeAssistant,
) -> None:
    coord = _map_coord(hass)
    with patch.object(coord, "_schedule_refresh") as schedule:
        on_control_update = _stop_answering_mid_clean(coord)
        coord._control.last_update_success = True
        on_control_update()
    assert coord.update_interval == timedelta(seconds=MAP_SCAN_INTERVAL)
    schedule.assert_called_once()  # when the clean started, not on the missed poll


async def test_post_clean_fetch_waits_until_a_lost_vacuum_answers_again(
    hass: HomeAssistant,
) -> None:
    coord = _map_coord(hass)
    with (
        patch.object(coord, "_schedule_refresh"),
        patch("custom_components.xiaomi_vac.map_coordinator.async_call_later") as call_later,
    ):
        on_control_update = _stop_answering_mid_clean(coord)
        call_later.assert_not_called()

        coord._control.last_update_success = True
        coord._control.data = SimpleNamespace(activity="docked")
        on_control_update()
        call_later.assert_called_once()
