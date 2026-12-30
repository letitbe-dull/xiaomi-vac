"""Fetch + decrypt + parse a vacuum map into a PNG and the plug-and-play
attribute contract the card consumes. Synchronous; run in an executor."""
from __future__ import annotations

import hashlib
import base64
import io
import json
import logging
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field

from PIL import Image, ImageChops
from vacuum_map_parser_base.config.color import ColorsPalette
from vacuum_map_parser_base.config.drawable import Drawable
from vacuum_map_parser_base.config.image_config import ImageConfig
from vacuum_map_parser_base.config.size import Sizes
from vacuum_map_parser_ijai.map_data_parser import IjaiMapDataParser

from . import map_vector
from .cloud.connector import CloudUnreachable, XiaomiCloud
from .map_diagnostics import SlotAttempt
from .map_parsers import (
    dreame_decrypt_cloud_blob,
    dreame_extract_enckey,
    dreame_extract_object_name,
    has_ijai_grid,
    has_json_grid,
    ijai_hex_key_first,
    ijai_unpack_any_key,
    make_parser,
    map_url_endpoint,
    overlay_units_per_metre,
    unpack_kwargs,
)
from .xiaomi_map_overlays import draw_overlays, draw_vacuum_dot, parse_carpets, parse_path

# MIoT property that carries `<object_path>,<enckey>` for cloud-encrypted dreame maps.
# Verified against Tasshack's dreame-vacuum 2026-07-03 (siid=6/piid=3 = OBJECT_NAME).
_DREAME_ENCKEY_SIID = 6
_DREAME_ENCKEY_PIID = 3

_LOGGER = logging.getLogger(__name__)

_IJAI_PADDING_RETRY_WAIT = 3.0

_RAW_ZLIB_MODELS = frozenset({"ijai.vacuum.v2"})
# Dreame models whose rooms list is trimmed to the map trailer's cleanset.
# Only r2211o is verified (PR #72); other dreame firmware may keep a partial
# cleanset, so they stay unfiltered until an owner confirms.
_DREAME_CLEANSET_FILTER_MODELS = frozenset({"dreame.vacuum.r2211o"})


def _patch_parse_rooms() -> None:
    """Work around an upstream crash on NON-ACTIVE maps (multi-map).

    `IjaiMapDataParser._parse_rooms` looks up the entry in `mapInfo` whose
    `mapHeadId` equals the active map's, purely to log its name. On a stored,
    non-active map that id matches nothing, so `current_map` is left unbound and
    the method raises `UnboundLocalError` BEFORE the room-naming loop runs —
    killing the whole parse. The naming loop itself reads `roomDataInfo` and does
    not need `current_map` at all, so we drop in a version that guards the lookup.
    Pinned dep (vacuum-map-parser-ijai==0.1.1); bug still present in 0.1.1,
    revisit if upstream fixes it.
    """
    parser_cls = IjaiMapDataParser

    @staticmethod
    def _parse_rooms(map_data_rooms: dict) -> None:
        rm = parser_cls.robot_map
        map_id = rm.mapHead.mapHeadId
        current_map = next((m for m in rm.mapInfo if m.mapHeadId == map_id), None)
        if current_map is not None:
            _LOGGER.debug("map#%d: %s", current_map.mapHeadId, current_map.mapName)
        for r in rm.roomDataInfo:
            if map_data_rooms is not None and r.roomId in map_data_rooms:
                map_data_rooms[r.roomId].name = r.roomName
                map_data_rooms[r.roomId].pos_x = r.roomNamePost.x
                map_data_rooms[r.roomId].pos_y = r.roomNamePost.y

    parser_cls._parse_rooms = _parse_rooms


_patch_parse_rooms()

_DRAWABLES = [
    Drawable.PATH, Drawable.CHARGER,
    Drawable.ROOM_NAMES, Drawable.NO_GO_AREAS, Drawable.VIRTUAL_WALLS,
]
# VACUUM_POSITION is deliberately NOT a parser drawable: the dot is drawn by
# draw_vacuum_dot() on the cropped base instead. This keeps a dotless base
# image cached (see _result_from_unpacked) so live P-frames can be rendered
# position-only without re-running the 1-2s parse+render pipeline. The drawn
# result is pixel-identical to the parser's dot (same geometry/colours).


def _vector_source(parser, unpacked: bytes, ijai_grid: bool) -> bytes:
    """Pick the bytes the grid extractor reads after parse().

    @param parser: the brand parser that just ran parse().
    @param unpacked: the decrypted blob handed to parse().
    @param ijai_grid: True when the blob is an ijai RobotMap protobuf.
    @returns: the parser's post-parse RobotMap when it has one, else unpacked.
    """
    # ijai labels "non painted" grids (only 0/127/128 cells) by room inside
    # parse(), mutating its own robot_map. Serialise that so the card's room
    # raster sees the labelled cells instead of the unlabelled upload.
    if not ijai_grid:
        return unpacked
    robot_map = getattr(parser, "robot_map", None)
    if robot_map is None or not hasattr(robot_map, "SerializeToString"):
        return unpacked
    try:
        return robot_map.SerializeToString()
    except Exception:  # noqa: BLE001
        return unpacked


class SessionExpired(Exception):
    """The cloud session no longer returns a map URL (token likely expired)."""


@dataclass
class MapResult:
    image_png: bytes
    attributes: dict
    vector: dict  # ACTIVE map's grid + vector overlays (back-compat)
    # Physical map id (mapHeadId) this render belongs to; None when the brand's
    # blob carries no id of its own (non-ijai — the coordinator's map-list
    # metadata is the id source of truth in that case).
    map_id: int | None = None
    # sha256 of the pre-render unpacked map bytes; lets the coordinator's cache
    # skip rewriting storage when a poll yields byte-identical content.
    content_hash: str | None = None
    # All maps the device lists, each a vector dict tagged with map_id/map_name/
    # active. Always contains at least the active map; extra entries appear only
    # when the device actually has more than one map.
    maps: list = field(default_factory=list)


def _od(obj):
    return obj.as_dict() if obj is not None else None


def _autocrop(img: Image.Image, pad: int = 20) -> tuple[Image.Image, int, int]:
    """Crop the uniform background margin off the map.

    Returns the cropped image and the (left, top) offset removed, so callers
    can shift pixel-space data (calibration points) to keep it aligned.
    """
    rgb = img.convert("RGB")
    bg = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
    bbox = ImageChops.difference(rgb, bg).getbbox()
    if not bbox:
        return img, 0, 0
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(img.width, bbox[2] + pad)
    bottom = min(img.height, bbox[3] + pad)
    return img.crop((left, top, right, bottom)), left, top


class MapFetcher:
    """Owns the map parser; pulls the active map and builds the contract."""

    def __init__(self, cloud: XiaomiCloud, *, server: str, user_id: str,
                 device_id: str, model: str, mac: str, wifi_sn: str, parser_brand: str):
        self._cloud = cloud
        self._server = server
        self._user_id = str(user_id)
        self._device_id = str(device_id)
        self._model = model
        self._mac = mac
        self._wifi_sn = wifi_sn
        self._brand = parser_brand
        self._parser = make_parser(
            self._brand, model, ColorsPalette(), Sizes(), _DRAWABLES, ImageConfig(), []
        )
        # Inputs for parser.unpack_map; the brand decides which are used.
        self._unpack_kw = unpack_kwargs(
            self._brand, wifi_sn=self._wifi_sn, owner_id=self._user_id,
            device_id=self._device_id, model=self._model, device_mac=self._mac,
        )
        self._endpoint = map_url_endpoint(self._brand)
        self._ijai_grid = has_ijai_grid(self._brand)
        # True for the xiaomi JSON-map family: room contours are traced from
        # the labelled pixel grid inside its decrypted JSON payload.
        self._json_grid = has_json_grid(self._brand)
        # Divisor turning this brand's overlay coords into the metres the card
        # contract declares (1.0 for every brand but the xiaomi JSON family).
        self._overlay_units = overlay_units_per_metre(self._brand)
        # Dreame cloud enckey polled from siid=6/piid=3 on first fetch; None for
        # unencrypted models or until the property is successfully read.
        self._enckey: str | None = None
        # Cloud object path polled alongside the enckey; None means use the guessed name.
        self._object_name: str | None = None
        self._enckey_polled = False
        # What the most recent fetch() call did; overwritten by every call.
        self.last_attempt: SlotAttempt | None = None
        # ijai only: which AES key type ("hex" or "text") last decrypted a blob.
        self.last_key_type: str | None = None
        # ijai only: the device-id part of the AES key that last decrypted a
        # blob. Normally the cloud device id; some robots intermittently
        # encrypt with a small index ("0".."9") instead (upstream PR #792).
        self._ijai_key_device_id: str | None = None
        # ijai only: Xiaomi parser for model-key JSON payloads; built on first use.
        self._json_parser = None
        # Dotless cropped base for the live P-frame fast path; populated by
        # every successful _result_from_unpacked (see there for details).
        # One tuple (image, calibration, offset, vector, map_id, attributes),
        # swapped in a single assignment: the fast path and a full render can
        # run in different executor threads, and must never see an image from
        # one render paired with another render's calibration.
        self._live_base: tuple | None = None

    def _get_dreame_object(self) -> tuple[str | None, str | None]:
        """Fetch the dreame cloud map object path and encryption key (siid=6/piid=3).

        Prefers the /user/get_user_device_data property-history endpoint:
        several dreame models (verified live: dreame.vacuum.r2211o) reject
        live /miotspec/prop/get reads with -704030013 but publish the
        object_name as `["<path>,<enckey>"]` via the history API — the same
        source Tasshack's dreame-vacuum uses. Falls back to the live spec
        read for models where that works.
        """
        try:
            history = self._cloud.get_user_device_data(
                self._server, self._device_id, _DREAME_ENCKEY_SIID, _DREAME_ENCKEY_PIID)
            if history:
                val = json.loads(history[0]["value"])[0]
                enckey = dreame_extract_enckey(val)
                if enckey:
                    return dreame_extract_object_name(val), enckey
        except (ValueError, KeyError, TypeError, IndexError):
            _LOGGER.debug("dreame enckey history read failed; falling back to miotspec")
        resp = self._cloud.cloud_get_prop(
            self._server, self._device_id, _DREAME_ENCKEY_SIID, _DREAME_ENCKEY_PIID)
        try:
            val = resp["result"][0]["value"]
            return dreame_extract_object_name(val), dreame_extract_enckey(val)
        except (TypeError, KeyError, IndexError):
            return None, None

    def _unpack(self, raw: bytes) -> bytes:
        """Brand-dispatch: return decompressed map bytes ready for parser.parse().

        dreame with enckey: if the parser has a model-specific IV, delegate to
        parser.unpack_map (it applies AES-CBC with that IV). Otherwise use the
        Tasshack zero-IV chain via dreame_decrypt_cloud_blob.
        xiaomi: bypasses parser.unpack_map (vacuum_map_parser_xiaomi's own
        decrypt() is broken for this whole model family, see
        xiaomi_json_decrypt.py) and decrypts locally instead. Returns a JSON
        *string*, not bytes, same contract as the upstream decrypt() this
        replaces (parser.parse() only accepts str or dict).
        Raw zlib Protobuf is accepted only for explicitly verified models.
        All other paths go through parser.unpack_map normally.
        """
        if self._model in _RAW_ZLIB_MODELS and raw.startswith(b"\x78\x9c"):
            unpacked = zlib.decompress(raw)
            if not unpacked.startswith(b"\x08"):
                raise ValueError("raw zlib map is not an ijai Protobuf frame")
            return unpacked
        if self._brand == "dreame" and self._enckey is not None:
            from vacuum_map_parser_dreame.map_data_parser import DreameMapDataParser
            if DreameMapDataParser.IVs.get(self._model) is not None:
                return self._parser.unpack_map(raw, enckey=self._enckey)
            return dreame_decrypt_cloud_blob(raw, self._enckey)
        if self._brand == "xiaomi":
            from .xiaomi_json_decrypt import decrypt_xiaomi_json_map
            return decrypt_xiaomi_json_map(raw, self._model, self._device_id)
        if self._brand == "ijai":
            return self._ijai_unpack(raw)
        if self._brand == "viomi" and raw.startswith(b"\x1f\x8b"):
            # Some viomi profiles (confirmed on v22) upload a gzip-wrapped blob
            # instead of the raw zlib stream ViomiMapDataParser.unpack_map()
            # expects — it calls zlib.decompress(raw) with default wbits, which
            # only understands a zlib header (0x78..), not gzip's (0x1f 0x8b),
            # and fails with "incorrect header check". Unwrap it ourselves.
            import gzip
            return gzip.decompress(raw)
        return self._parser.unpack_map(raw, **self._unpack_kw)

    # ijai key-id fallbacks: the robot sometimes encrypts cloud map blobs with
    # a small index ("0".."9") in place of the cloud device id (upstream PR #792).
    _IJAI_KEY_FALLBACK_IDS = tuple(str(i) for i in range(10))

    def _ijai_unpack(self, raw: bytes) -> bytes:
        """Decrypt an ijai blob, trying alternate key ids (upstream PR #792).

        Order: last id that worked, the real device id, then "0".."9". For
        each id, the parser's own key-type choice first, then the other type
        (see ijai_unpack_any_key). The working id is remembered for the next
        blob so the extra attempts cost nothing once one decrypts.
        """
        ids = [self._ijai_key_device_id, self._device_id, *self._IJAI_KEY_FALLBACK_IDS]
        ids = list(dict.fromkeys(i for i in ids if i))
        last_err: Exception | None = None
        for key_id in ids:
            kw = {**self._unpack_kw, "device_id": key_id}
            try:
                unpacked = self._parser.unpack_map(raw, **kw)
                self.last_key_type = "hex" if ijai_hex_key_first(self._model) else "text"
            except Exception as ex:  # noqa: BLE001 - any decrypt/parse failure: try the other key type
                try:
                    unpacked, self.last_key_type = ijai_unpack_any_key(raw, **kw)
                except Exception as ex2:  # noqa: BLE001
                    last_err = ex2 if not isinstance(ex, ValueError) else ex
                    continue
            if key_id != self._device_id:
                _LOGGER.debug("ijai map decrypted with alternate key id %r", key_id)
            self._ijai_key_device_id = key_id
            return unpacked
        raise last_err if last_err is not None else ValueError("ijai map decrypt failed")

    def _parse_viomi_json_trailer(self, unpacked: bytes):
        """viomi.vacuum.v22 (confirmed; likely siblings) doesn't use the
        binary feature-flag sections ViomiMapDataParser.parse() expects.
        Instead it writes a raw one-byte-per-pixel occupancy grid (the same
        pixel encoding ViomiImageParser already understands — 0x00 outside,
        0xff wall, 0x7f undiscovered) immediately followed by a JSON object
        carrying width/height/mapId/x_min/y_min/resolution, the charge dock
        and robot pose, and virtual walls/no-go zones ("area").

        Confirmed byte-for-byte on a real capture: header_len + width*height
        lands exactly on the JSON's opening '{', and the JSON's one "area"
        entry / absent room list matched the live device's one configured
        virtual wall and zero rooms. Returns None (falls back to the normal
        binary parser) if this frame doesn't look like this format.
        """
        # A bare 0x7b can sit anywhere in the header (a map id of 123, say)
        # or in the pixel grid, so keep trying later '{' candidates until one
        # actually parses as JSON. Match on '{' alone, not '{"' — confirmed
        # live during an active clean that this device pretty-prints the
        # trailer ('{\n\t"width" : ...', not '{"width":...'), so anchoring on
        # the opening quote missed every candidate on that payload while a
        # compact idle-snapshot capture happened to still match.
        meta = None
        search_from = 0
        while True:
            brace = unpacked.find(b"{", search_from)
            if brace < 0:
                return None
            try:
                meta = json.loads(unpacked[brace:])
            except (ValueError, UnicodeDecodeError):
                meta = None
            if isinstance(meta, dict):
                break
            search_from = brace + 1
        width, height = meta.get("width"), meta.get("height")
        if not (
            isinstance(width, int) and isinstance(height, int)
            and width > 0 and height > 0
        ):
            return None
        header_len = brace - width * height
        # A real header here is a handful of bytes (feature flags + a magic/
        # map-id word in every sample seen so far); anything larger means the
        # '{' we found is coincidental and this isn't our format after all.
        if not (0 <= header_len <= 64):
            return None

        from vacuum_map_parser_base.map_data import (
            Area, ImageData, MapData, Path, Point, Room, Wall,
        )
        from vacuum_map_parser_viomi.parsing_buffer import ParsingBuffer

        pixel_grid = unpacked[header_len:brace]

        resolution = float(meta.get("resolution") or 0.05)
        x_min = float(meta.get("x_min") or 0.0)
        y_min = float(meta.get("y_min") or 0.0)

        # map_vector.vector_map() emits charger/vacuum/walls/etc. by dividing
        # by self._overlay_units, which is 1.0 for brand "viomi" (the binary
        # protocol's own _parse_position already returns metres) — so every
        # Point/Wall built below must be in METRES too, not this device's
        # native millimetres, or the card receives e.g. charger.x = -449
        # (metres!) instead of -0.449 and renders a wildly out-of-frame,
        # giant icon with nothing else in the viewport (the bug this fixes).
        mm_to_m = 1000.0

        def to_image(p: Point) -> Point:
            # p is already in metres (see mm_to_m above); x_min/y_min/
            # resolution (also metres) place that frame on the pixel grid.
            # Distinct from (and not to be confused with) the binary-protocol
            # profiles' fixed *20+400 transform, a different coordinate
            # convention for a different frame.
            return Point((p.x - x_min) / resolution, (p.y - y_min) / resolution)

        map_data = MapData(0, 1)
        # "autoArea" is this device's room list: [{"id","name","pos":[x,y]}],
        # millimetres. It's a label ANCHOR POINT only — no boundary/polygon —
        # so each Room gets a zero-area bbox at that point. That's enough for
        # the card's name label, and more importantly it feeds every room
        # position into the card's auto-fit viewBox (map_vector's bbox-less
        # fallback path builds one rectangle per room from x0/y0/x1/y1), so
        # the view spans the whole explored house instead of just the
        # charger — the only point it had with zero rooms configured.
        auto_area = meta.get("autoArea") or []
        raw_ids = [
            e.get("id") for e in auto_area if isinstance(e.get("id"), int)
        ]
        # Map whatever this device's lowest id actually is onto 10 (the start
        # of the card's room/colour band) rather than assuming it's always 1.
        room_id_offset = (10 - min(raw_ids)) if raw_ids else 0

        rooms = {}
        native_room_ids: dict[int, int] = {}
        for entry in auto_area:
            pos = entry.get("pos")
            rid = entry.get("id")
            if not (isinstance(pos, list) and len(pos) == 2 and isinstance(rid, int)):
                continue
            rx, ry = pos[0] / mm_to_m, pos[1] / mm_to_m
            # Custom (renamed) room names come through URL-percent-encoded
            # for any non-ASCII character (confirmed: "Étkező" arrived as
            # "%C3%89tkez%C5%91") — the auto-generated "RoomN" placeholders
            # don't need it, but decoding is a no-op for plain ASCII anyway.
            name = entry.get("name")
            if isinstance(name, str):
                name = urllib.parse.unquote(name)
            # This device's native room ids are 1-9 — below the 10-59 band
            # both ViomiImageParser's own raster colouring and the card's
            # `_roomRaster`/`_mapSVG` hard-code for "this pixel/id is a room".
            # Card code looks up a room's tint by indexing `rooms` with the
            # SAME id the pixel grid carries (`idIndex[lab]` against `lab`
            # read straight off a grid cell), so the shift has to be applied
            # once, consistently, everywhere that id is used — the Room
            # itself, the dict key, the grid pixel value AND the traced
            # chain's id all have to agree or the colour lookup silently
            # misses and every room falls back to the same tint (shape
            # renders, but as one flat colour — exactly what an id-only
            # shift on the grid, not on the exposed room id, produced).
            #
            # IMPORTANT: card_id is a rendering-only identifier — the device's
            # own clean-room-ids/set-room-clean MIoT action wants rid (1-9),
            # the id it actually assigned the room. Sending card_id there
            # (the originally-shipped behaviour) silently targets a
            # nonexistent room on the device, which replies "area not
            # reachable" and docks. native_room_ids carries the real id
            # alongside, so the API/card can render with card_id but clean
            # with rid.
            card_id = rid + room_id_offset
            rooms[card_id] = Room(rx, ry, rx, ry, card_id, name=name,
                                   pos_x=rx, pos_y=ry)
            native_room_ids[card_id] = rid
        map_data.rooms = rooms
        map_data._viomi_native_room_ids = native_room_ids  # noqa: SLF001

        # The pixel grid encodes room membership too — confirmed values 1..9
        # (exactly this map's room ids) alongside 0x00/0x7f/0xff (outside/
        # undiscovered/wall) once rooms exist. Remap those cells onto the
        # card ids FIRST so the same grid feeds both ViomiImageParser (which
        # only colours 10..109 as rooms and logs anything else as an unknown
        # pixel type) and the outline tracer below. Trace outlines with the
        # same cell-mask tracer `extract_json_grid` uses, so the card gets
        # real room fills/outlines instead of only the label points above.
        # Stashed on map_data rather than threaded through vector_map's fixed
        # ijai_grid/json_grid dispatch, which has no slot for "grid already
        # computed by the caller" — fetch() picks this up below.
        remapped = bytearray(pixel_grid)
        masks: dict[int, set] = {}
        if rooms:
            for i, v in enumerate(pixel_grid):
                card_id = v + room_id_offset
                if card_id in rooms:
                    remapped[i] = card_id
                    masks.setdefault(card_id, set()).add((i % width, i // width))
        remapped = bytes(remapped)

        buf = ParsingBuffer("image", remapped, 0, len(remapped))
        image, rooms_raw, cleaned_areas, cleaned_areas_layer = (
            self._parser._image_parser.parse(buf, width, height)  # noqa: SLF001
        )
        if image is None:
            return None
        map_data.image = ImageData(
            width * height, 0, 0, height, width,
            self._parser._image_config, image, to_image,  # noqa: SLF001
            additional_layers={Drawable.CLEANED_AREA: cleaned_areas_layer},
        )
        map_data.cleaned_rooms = cleaned_areas
        # The image parser's per-room pixel bbox gives each Room a real
        # extent (metres, same frame as to_image) instead of the zero-area
        # anchor point; the label position stays at the device's pos.
        for card_id, (px0, py0, px1, py1) in rooms_raw.items():
            room = rooms.get(card_id)
            if room is None:
                continue
            room.x0 = x_min + px0 * resolution
            room.y0 = y_min + py0 * resolution
            room.x1 = x_min + (px1 + 1) * resolution
            room.y1 = y_min + (py1 + 1) * resolution

        if rooms:
            map_data._viomi_grid_extra = {  # noqa: SLF001
                "size": {"x": width, "y": height},
                "bounds": {
                    "minX": x_min, "minY": y_min,
                    "maxX": x_min + width * resolution,
                    "maxY": y_min + height * resolution,
                },
                "resolution": resolution,
                "grid_rle": map_vector._rle(remapped),  # noqa: SLF001
                "room_chains": (
                    map_vector._chains_from_masks(masks) if masks else []  # noqa: SLF001
                ),
            }

        # "area" entries are 2 vertices for a virtual wall (a line) or 4 for
        # a no-go zone (a rectangle) — same convention the binary parser's
        # own _parse_restricted_areas uses to tell them apart. Confirmed: a
        # device-side auto-generated zone ("active":"depth", presumably its
        # own fall/depth-sensor threshold area) shows up the same shape as a
        # user-drawn no-go zone ("active":"forbid") — treated the same here,
        # since the card has no separate rendering for it anyway.
        walls = []
        no_go_areas = []
        for entry in meta.get("area") or []:
            pts = entry.get("vertexs") or []
            if len(pts) == 2:
                (x0, y0), (x1, y1) = pts
                walls.append(Wall(
                    x0 / mm_to_m, y0 / mm_to_m, x1 / mm_to_m, y1 / mm_to_m
                ))
            elif len(pts) == 4:
                coords = [c / mm_to_m for p in pts for c in p]
                no_go_areas.append(Area(*coords))
        map_data.walls = walls
        map_data.no_go_areas = no_go_areas
        map_data.zones = []

        charger = meta.get("chargeHandlePos")
        if isinstance(charger, list) and len(charger) == 2:
            map_data.charger = Point(charger[0] / mm_to_m, charger[1] / mm_to_m)
        robot = meta.get("robotPos")
        if isinstance(robot, list) and len(robot) == 2:
            map_data.vacuum_position = Point(
                robot[0] / mm_to_m, robot[1] / mm_to_m, meta.get("robotPhi")
            )

        # "posArray" is the travelled path: a JSON array *string* (double-
        # encoded, like "posArray" itself being a string value) of [x, y]
        # millimetre pairs, "pathSize" entries long.
        pos_array = meta.get("posArray")
        if isinstance(pos_array, str):
            try:
                points = json.loads(pos_array)
            except (ValueError, TypeError):
                points = None
            if isinstance(points, list) and points:
                path_points = [
                    Point(p[0] / mm_to_m, p[1] / mm_to_m)
                    for p in points
                    if isinstance(p, list) and len(p) == 2
                ]
                if path_points:
                    map_data.path = Path(len(path_points), 1, 0, [path_points])
        return map_data

    def _filter_dreame_stale_rooms(self, md, unpacked: bytes) -> None:
        """Drop stale segment outlines from the dreame rooms list.

        Dreame firmware keeps old segment rectangles in the map's RISM layer
        after room edits; the device's own per-segment cleanset in the map
        trailer lists only the segments it will actually clean. Intersecting
        with it keeps the card's tap targets on real rooms (verified live on
        dreame.vacuum.r2211o: the map carried junk segments 66-73 overlapping
        the real 1-9, and the device silently no-ops cleans targeted at them).
        """
        if self._model not in _DREAME_CLEANSET_FILTER_MODELS or not md.rooms:
            return
        try:
            from vacuum_map_parser_dreame.map_data_parser import DreameMapDataParser
            header = DreameMapDataParser._parse_header(unpacked)  # noqa: SLF001
            trailer = unpacked[
                DreameMapDataParser.HEADER_SIZE
                + header.image_width * header.image_height:
            ]
            cleanset = json.loads(trailer.decode("utf8")).get("cleanset") or {}
            if isinstance(cleanset, str):  # nested JSON string on r2211o
                cleanset = json.loads(cleanset)
            valid = {int(k) for k in cleanset}
            if valid:
                before = len(md.rooms)
                md.rooms = {
                    rid: room for rid, room in md.rooms.items() if int(rid) in valid
                }
                if len(md.rooms) != before:
                    # Change the served content, so the cache's content-hash
                    # dedupe doesn't keep serving the pre-filter result.
                    md._dreame_filter_suffix = "|dreame_rooms:" + ",".join(
                        str(r) for r in sorted(md.rooms)
                    )  # noqa: SLF001
        except (ValueError, KeyError, TypeError, AttributeError):
            _LOGGER.debug("dreame stale-room filter skipped", exc_info=True)

    def fetch(self, slot: str = "0") -> MapResult | None:
        """Fetch + decrypt + parse one cloud upload slot ("0" or "1").

        Returns None for anything that isn't a readable render: an
        undecryptable ("Key B") blob, a corrupt/incomplete one, or an empty
        map. Raises SessionExpired when the cloud won't even hand back a URL
        (token likely dead) — the coordinator handles renewal.
        """
        if self._brand == "dreame" and not self._enckey_polled:
            self._object_name, self._enckey = self._get_dreame_object()
            self._enckey_polled = True
            _LOGGER.debug("dreame enckey poll: %s",
                          "found" if self._enckey else "not found (unencrypted or unavailable)")
        attempt = self.last_attempt = SlotAttempt(slot=slot)
        self.last_key_type = None
        try:
            if self._object_name is not None:
                url = self._cloud.map_url(self._server, self._device_id, slot, self._endpoint,
                                          obj_name=self._object_name)
            else:
                url = self._cloud.map_url(self._server, self._device_id, slot, self._endpoint)
        except CloudUnreachable:
            attempt.outcome = "unreachable"
            raise
        attempt.url_obtained = bool(url)
        if not url:
            if self._object_name is not None:
                # A stale reported path: drop it with the enckey so the next fetch re-polls.
                self._object_name = None
                self._enckey = None
                self._enckey_polled = False
            # No URL usually means the cloud session expired; let the
            # coordinator try a token refresh.
            attempt.outcome = "no_url"
            raise SessionExpired()
        raw = self._cloud.download(url)
        attempt.blob_bytes = len(raw) if raw else 0
        if not raw:
            attempt.outcome = "empty_download"
            # Not per-slot actionable; the coordinator raises UpdateFailed when
            # every fallback (both slots + cache) comes up empty.
            _LOGGER.debug("Map download failed (slot %s)", slot)
            return None

        retried = False
        while True:
            try:
                unpacked = self._unpack(raw)
                break
            except Exception as ex:  # noqa: BLE001
                if not retried and self._brand == "ijai" and "Padding is incorrect" in str(ex):
                    retried = True
                    _LOGGER.debug("Map at slot %s failed padding; downloading it once more", slot)
                    time.sleep(_IJAI_PADDING_RETRY_WAIT)
                    raw = self._cloud.download(url)
                    attempt.blob_bytes = len(raw) if raw else 0
                    if not raw:
                        attempt.outcome = "empty_download"
                        return None
                    continue
                # Decrypt/decompress failed: a corrupt blob OR (routinely, per the
                # map-reliability plan) an undecryptable "Key B" blob at this slot.
                # Never crash the coordinator — it falls back to the other slot or
                # the cache. A stale dreame enckey also lands here: drop it so the
                # next fetch re-polls siid=6/piid=3.
                if self._brand == "dreame" and (
                        self._enckey is not None or self._object_name is not None):
                    _LOGGER.debug("dreame decrypt failed; will re-poll enckey next fetch: %s", ex)
                    self._enckey = None
                    self._object_name = None
                    self._enckey_polled = False
                _LOGGER.debug("Could not decrypt map at slot %s (starts %r): %s", slot, raw[:16], ex)
                attempt.outcome = "undecryptable"
                return None
        attempt.key_type = self.last_key_type
        if self._brand == "ijai" and self.last_key_type == "model":
            attempt.payload_kind = "json" if isinstance(unpacked, str) else "protobuf"
        return self._result_from_unpacked(unpacked, attempt)

    def decode_live_frame(self, value: str) -> bytes | None:
        """Decode an MQTT live map frame: url-safe base64 wrapping zlib bytes.

        MQTT frames are NOT AES-encrypted (unlike the cloud blobs) — verified
        live on dreame.vacuum.r2211o. Returns None for anything undecodable.
        """
        try:
            norm = value.replace("_", "/").replace("-", "+")
            raw = base64.b64decode(norm + "=" * (-len(norm) % 4))
            return zlib.decompress(raw)
        except Exception:  # noqa: BLE001
            return None

    def with_vacuum_position(self, unpacked: bytes, pos: tuple[int, int, int]) -> bytes:
        """Return a copy of the unpacked map with the header vacuum position
        (offsets 5-9: x, y, angle — int16 LE signed) replaced by ``pos``.

        The parser draws the position dot from these header bytes, so
        patching them before parse moves the dot without touching anything
        else (geometry, rooms, charger all come from the same blob).
        """
        b = bytearray(unpacked)
        for off, val in zip((5, 7, 9), pos):
            b[off:off + 2] = int(val).to_bytes(2, "little", signed=True)
        return bytes(b)

    def render_position_only(self, pos: tuple[int, int, int]) -> MapResult | None:
        """Fast path for MQTT live P-frames: stamp the dot on the cached base.

        The P-frame body carries nothing but the new position, so instead of
        re-running the ~1-2s parse+render pipeline we copy the dotless base
        image cached by the last full render, draw the dot at ``pos`` and
        re-encode. Everything not derived from the position (rooms, path,
        charger, no-go zones, the vector grid) is reused from that render and
        refreshed by the next full render.

        Returns None when no base is cached yet — the caller then falls back
        to a full render.
        """
        snapshot = self._live_base
        if snapshot is None:
            return None
        base, calibration, offset, vector, map_id, base_attrs = snapshot
        img = draw_vacuum_dot(
            base.copy(), pos[0], pos[1], pos[2], calibration, *offset,
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        attributes = dict(base_attrs)
        attributes["vacuum_position"] = {"x": pos[0], "y": pos[1], "a": pos[2]}
        return MapResult(
            image_png=buf.getvalue(),
            attributes=attributes,
            vector=vector,
            map_id=map_id,
            content_hash=None,
        )

    def _result_from_unpacked(self, unpacked: bytes, attempt: SlotAttempt) -> MapResult | None:
        """Parse + render an unpacked map frame into a MapResult.

        Shared by the cloud fetch path and the MQTT live-map path. On success
        remembers the unpacked bytes as the live-render base.
        """
        brand, parser = self._brand, self._parser
        ijai_grid, json_grid, units = self._ijai_grid, self._json_grid, self._overlay_units
        if self._brand == "ijai" and isinstance(unpacked, str):
            if self._json_parser is None:
                self._json_parser = make_parser(
                    "xiaomi", self._model, ColorsPalette(), Sizes(), _DRAWABLES, ImageConfig(), []
                )
            brand, parser = "xiaomi", self._json_parser
            ijai_grid, json_grid = has_ijai_grid(brand), has_json_grid(brand)
            units = overlay_units_per_metre(brand)
        carpets = parse_carpets(unpacked) if brand == "xiaomi" else []
        path_segments = parse_path(unpacked) if brand == "xiaomi" else []
        try:
            payload = unpacked
            if json_grid:
                payload = json.loads(unpacked)
                if not map_vector.json_room_map(payload):
                    payload.pop("map_room_info", None)
            md = None
            if brand == "viomi":
                md = self._parse_viomi_json_trailer(unpacked)
            if md is None:
                md = parser.parse(payload)
                self._filter_dreame_stale_rooms(md, unpacked)
            vector = map_vector.vector_map(
                md, _vector_source(parser, payload, ijai_grid),
                ijai_grid=ijai_grid,
                json_grid=json_grid,
                dreame_grid=(brand == "dreame"),
                units_per_metre=units,
                carpets=carpets,
                path_segments=path_segments,
            )
            grid_extra = getattr(md, "_viomi_grid_extra", None)
            if grid_extra is not None:
                vector.update(grid_extra)
            native_room_ids = getattr(md, "_viomi_native_room_ids", None)
            if native_room_ids:
                for room in vector.get("rooms") or []:
                    room["native_id"] = native_room_ids.get(room["id"], room["id"])
        except Exception as ex:  # noqa: BLE001
            # Decrypted fine but the parser rejected the frame (corrupt or
            # unexpected layout). The key material is good — keep the enckey.
            _LOGGER.debug(
                "Parser rejected map frame (slot %s): %r", getattr(attempt, "slot", "?"), ex, exc_info=True,
            )
            attempt.outcome = "parse_rejected"
            return None
        if md.image is None or md.image.is_empty:
            _LOGGER.debug("Parsed map at slot %s is empty", getattr(attempt, "slot", "?"))
            attempt.outcome = "empty_render"
            return None

        cropped, off_x, off_y = _autocrop(md.image.data)
        calibration = md.calibration() or []
        cropped = draw_overlays(
            cropped, carpets, path_segments, calibration, off_x, off_y
        )
        # Remember the dotless base + its coordinate mapping for the MQTT
        # P-frame fast path (render_position_only): position-only frames stamp
        # a dot on a copy of this image instead of re-running the full parse.
        # Copy the calibration dicts — the shift below mutates them in place.
        # Published as one snapshot once the attributes exist (further down).
        live_base_img = cropped.copy()
        live_base_calibration = [
            {**cp, "map": dict(cp["map"]), "vacuum": dict(cp["vacuum"])}
            for cp in calibration
        ]

        # The parser no longer draws the dot (see _DRAWABLES); stamp it here so
        # full renders look exactly as before.
        vac = md.vacuum_position
        if vac is not None:
            cropped = draw_vacuum_dot(
                cropped, vac.x, vac.y, vac.a, calibration, off_x, off_y
            )
        buf = io.BytesIO()
        cropped.save(buf, format="PNG")

        # Shift calibration map-pixels by the cropped-away margin so the card
        # overlay still maps vacuum coordinates to the right place.
        for cp in calibration:
            cp["map"]["x"] -= off_x
            cp["map"]["y"] -= off_y

        attributes = {
            "calibration_points": calibration,
            "rooms": [{"id": rid, **r.as_dict()} for rid, r in (md.rooms or {}).items()],
            "charger": _od(md.charger),
            "vacuum_position": _od(md.vacuum_position),
            "vacuum_room": md.vacuum_room,
            "vacuum_room_name": md.vacuum_room_name,
            "zones": [_od(z) for z in (md.zones or [])],
            "no_go_areas": [_od(a) for a in (md.no_go_areas or [])],
            "no_mopping_areas": [_od(a) for a in (md.no_mopping_areas or [])],
            "walls": [_od(w) for w in (md.walls or [])],
            "image_width": cropped.width,
            "image_height": cropped.height,
        }
        # Attributes snapshot for the P-frame fast path (render_position_only);
        # it re-uses everything here except vacuum_position.
        self._live_base = (
            live_base_img, live_base_calibration, (off_x, off_y),
            vector, vector.get("map_id"), attributes,
        )
        attempt.outcome = "rendered"
        # Remember the frame bytes as the MQTT live-render base; the live path
        # re-renders these with a patched vacuum position (see
        # with_vacuum_position).
        self._last_unpacked = unpacked
        hash_payload = (
            unpacked.encode("utf-8") if isinstance(unpacked, str) else unpacked
        )
        filter_suffix = getattr(md, "_dreame_filter_suffix", None)
        if filter_suffix:
            hash_payload += filter_suffix.encode("utf-8")
        return MapResult(
            image_png=buf.getvalue(),
            attributes=attributes,
            vector=vector,
            map_id=vector.get("map_id"),
            # xiaomi's _unpack returns a str (JSON text), every other brand bytes.
            content_hash=hashlib.sha256(hash_payload).hexdigest(),
        )
