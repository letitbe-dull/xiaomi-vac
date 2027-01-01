# ijai — LAN capability matrix (local token, no cloud, no root)

What a local MIoT client can **read and do** on an ijai vacuum over the local miIO
protocol (UDP 54321, 32-hex device token) with **no Mi account / cloud session** and
**no root**. Tested on `ijai.vacuum.v19` (S10-era `ijai.v17` profile covering
v17/v18/v19), firmware `4.3.3_0081`, robot docked, one `get_property` per read.
Other models sharing a core/profile are expected to behave the same; they were not
probed for this matrix.

Legend: ✅ works over LAN · ⚠️ works with a caveat · ❌ fails over LAN (cloud/root needed)

## 1. Capability summary

| Capability | Local token | Notes |
|---|---|---|
| State & sensors: status, fault, mode, battery, fan speed, water level, repeat, sweep type, alarm, volume | ✅ | 2/1, 2/2, 2/4, 2/8, 3/1, 7/5, 7/6, 7/1, 4/1, 4/2 |
| Consumables: brush/filter/mop hours & life, door state, cloth state | ✅ | 7/3, 7/4, 7/8–7/15 |
| Settings (mop route, direction, dirt/pet/AI/carpet options, map-encrypt flag…) | ✅ | profile `IJAI_V17.settings` (e.g. 7/45, 7/55) |
| DND read + write | ⚠️ | 12/1–12/5 read fine (write via action 12/1); **12/6 timezone returns -4001** |
| Basic control: start (2/1), stop (2/2), charge (3/1), set properties (fan, water, mode, …) | ✅ | standard MIoT `set_property` / local action |
| Room clean | ✅ | `set-room-clean` 7/3 (piids 24 = ids CSV, 25 = mode, 26 = oper) — the integration sends it locally (`device.clean_segments`); a cloud fallback exists in `vacuum.py` |
| Zone / point clean, schedules, map management | ✅ (profile) | actions declared in the profile; not re-probed in this pass (they change device state) |
| Map hints: `cur-map-id` 10/2, `map-num` 10/3, `cur-cleaning-path` 10/5, `has-new-map` 10/19 | ✅ | cheap local reads; 10/5 must be read **singly** (see quirks) |
| Map list (names / ids / current flag) | ⚠️ | **action 10/1** answers with JSON `[{"name","id","cur"}]` ✅ — but the properties 10/4, 10/8, 10/17, 10/22 all return **-4001** |
| Voice download status | ⚠️ | **action 14/2** answers (out piids 1…4: target, current, status, progress) ✅ — the voice properties 14/1/2/5/6 are not answered over LAN |
| Cleaning history | ❌ | 7/27…7/37 all return **-4001** over LAN |
| **Map blob / map image / vector map** | ❌ | cloud only: the robot uploads an AES-128-ECB blob that is downloaded from the Xiaomi cloud. Root-only alternative: `/userdata/log/scheme_data.info*` |
| **Realtime upload request** (`upload-by-maptype`, siid 10 / aiid 6) | ❌ | LAN action → `-9999 user ack timeout` (3/3 tries); must be sent as a **cloud action** (siid 10, aiid 6, in piid 7 = `0` realtime) |

## 2. LAN property probe (v19, docked)

All entries below are individual `get_property` calls (`code 0` = value returned).

| Prop (siid/piid) | Meaning | LAN result |
|---|---|---|
| 2/1 | status (0/1 idle, 2 paused, 3 returning, 4 docked, 5–7 cleaning, 8 idle) | ✅ int |
| 2/2 | fault | ✅ int |
| 2/4 | mode (sweep / sweep_and_mop / mop) | ✅ int |
| 2/8 | sweep type | ✅ int |
| 3/1 | battery | ✅ int |
| 7/5 | fan speed | ✅ int |
| 7/6 | water level | ✅ int |
| 7/1 | repeat | ✅ int |
| 4/1 | alarm | ✅ bool |
| 4/2 | volume | ✅ int |
| 7/3 | door state (tank) | ✅ int |
| 7/4 | cloth state (mop) | ✅ int |
| 7/8, 7/9 | side brush life / hours | ✅ int |
| 7/10, 7/11 | main brush life / hours | ✅ int |
| 7/12, 7/13 | hypa (filter) life / hours | ✅ int |
| 7/14, 7/15 | mop life / hours | ✅ int |
| 7/27–7/33, 7/37 | clean history (start time, use time, area, map url, mode, way, current map, task status) | ❌ -4001 |
| 7/45 | multi_prop_vacuum (JSON array: ids, UTC offset, language, serial, …) | ✅ JSON string |
| 7/55 | map_encrypt | ✅ int |
| 12/1 | dnd enabled | ✅ int/bool |
| 12/2, 12/3 | dnd start hour / minute | ✅ int |
| 12/4, 12/5 | dnd end hour / minute | ✅ int |
| 12/6 | dnd timezone | ❌ -4001 |
| 10/1 | remember_state | ✅ int |
| 10/2 | cur-map-id | ✅ int |
| 10/3 | map-num | ✅ int |
| 10/5 | cur-cleaning-path | ✅ string, e.g. `"[<epoch>]"` docked / list of positions while cleaning |
| 10/19 | has-new-map | ✅ int/bool |
| 10/4 | map-list | ❌ -4001 |
| 10/6 | upload-id | ❌ -4001 |
| 10/8 | map-name | ❌ -4001 |
| 10/15, 10/16 | start / end cleaning point | ❌ -4001 |
| 10/17 | room-id-name-list | ❌ -4001 |
| 10/22 | mijia-room-list | ❌ -4001 |
| 14/1, 14/2, 14/5, 14/6 | voice target / current / url / md5 (properties) | ➖ no answer over LAN (empty reply) |

## 3. LAN action probe

| Action (siid/aiid) | LAN result |
|---|---|
| 10/1 `get_map_list` | ✅ answers; out piid 4 = JSON array of `{"name": "MapN", "id": <int>, "cur": <bool>}` |
| 14/2 `get_download_status` | ✅ answers; out piids 1 (target voice), 2 (current voice), 3, 4 (status/progress) |
| 10/6 `upload_by_maptype` | ❌ `-9999 user ack timeout` every attempt (use the cloud action) |
| 10/13 `get_map_room_list` | ❌ `-9999 user ack timeout` |

Not probed in this pass (state-changing): 2/1 start, 2/2 stop, 3/1 charge, 7/3
set-room-clean, service 9 zone/point actions, 10/3 set-current-map, 10/5 rename-map,
10/11 build-new-map, 10/4 del-map, 8/* schedules, 12/1 set DND, 14/1 download-voice.

## 4. Quirks to code around

- **Transient `-9999 user ack timeout`**: right at the start of a cleaning task,
  `get_property` / `set_property` may time out for a moment; re-reading a few
  seconds later succeeds.
- **Batching**: read 10/5 (`cur-cleaning-path`) with its own single request — when
  included in a multi-property batch the device answers `-9999` on v19. Older
  cores limit batch sizes too (`max_properties` 5 on the v1 profile).
- **Room ids are a CSV string** (e.g. `"10"`), not an int: sending an int is read
  as empty ids → the robot starts a full global clean instead. Input piids for
  7/3: 24 = `"<ids>"`, 25 = mode (0 = global/all rooms), 26 = oper (1 = start).
- **Map blob is never on the LAN**: what the robot exposes locally is metadata and
  hints (10/2, 10/3, 10/5, 10/19), while the map itself is uploaded encrypted to
  the cloud; the `upload-by-maptype` request (10/6) is only acknowledged through a
  cloud session.
- **`has-new-map` (10/19) and `cur-map-id` (10/2) change events** are the useful
  local triggers when a cloud session already exists: they let the integration
  ask for a realtime upload instead of polling harder (see the "local map hints"
  work).

## 5. What still needs the cloud (or root)

- Token extraction at setup (Xiaomi cloud / app) — afterwards the LAN token is
  enough for everything marked ✅.
- Map blob download / vector map / camera rendering.
- Realtime upload request 10/6 (cloud action).
- Root-only: reading the on-device map files (`/userdata/log/scheme_data.info*`,
  `customer_map_list_path.plan`) — out of scope for the integration.
