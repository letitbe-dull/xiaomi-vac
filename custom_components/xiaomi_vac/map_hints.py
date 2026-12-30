"""Pure helpers for local (LAN) map hints.

ijai robots expose a few map-related MIoT properties over the local miIO
protocol (UDP 54321) that answer without the cloud:

  siid 10 / piid 2   cur-map-id
  siid 10 / piid 3   map-num
  siid 10 / piid 5   cur-cleaning-path (changes while cleaning)
  siid 10 / piid 19  has-new-map

Reading them is a cheap local read compared with a cloud fetch, and when one
of them changes something happened on the robot (cleaning started, the
current map changed, a new map is waiting to be renamed), so the map should be
refreshed and — when the profile has upload-by-maptype — a realtime upload
requested.

Other map properties (e.g. 10/4 map-list, 10/6 upload-id) return -4001 over
the LAN on v19; the cloud remains the only source for the map blob itself.
"""
from __future__ import annotations

# Keys read from the robot (see IjaiVacuumDevice.map_hints).
HINT_KEYS = ("cur_map_id", "map_num", "cur_cleaning_path", "has_new_map")


def changed_hints(prev: dict | None, cur: dict | None) -> frozenset[str]:
    """Keys whose local value changed between two hint reads.

    The first read (prev is None) never counts as a change, and a key whose
    new reading is None (unreadable on this model, or a transient -4001) is
    ignored, so a failed read can't trigger a refresh loop.
    """
    if not prev or not cur:
        return frozenset()
    return frozenset(
        k
        for k in HINT_KEYS
        if cur.get(k) is not None and prev.get(k) != cur.get(k)
    )
