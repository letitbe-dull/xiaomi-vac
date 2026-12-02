"""Pure tests for the local ijai cleaning-path reader (siid 10 / piid 5).

The robot answers this property locally, so HA needs neither the cloud nor the
Mi Home app to draw a live trail. Docked it does NOT stream coordinates: it
returns a one-element ``[<epoch>]`` list, which must be read as "no path" rather
than as a point at (1796216983, ...). Getting that wrong is what made an earlier
probe claim a live track was available while the robot sat on its dock.
"""
from __future__ import annotations

import json

import pytest

from .helpers import FakeMiotDevice, load_device_module

# Payloads captured from a real ijai.vacuum.v3 (fw 4.3.3_0054).
DOCKED = "[1796216983]"
CLEANING = (
    "[376,0.860907,0.628927,-1.183098,1,"
    "0.823147,0.650988,-1.712117,1,"
    "0.804974,0.534973,-1.835612,1]"
)


def _load(monkeypatch):
    return load_device_module(monkeypatch)


@pytest.mark.parametrize("raw", [DOCKED, [1796216983], [], None])
def test_no_path_when_the_robot_is_not_streaming(monkeypatch, raw):
    device_mod = _load(monkeypatch)

    assert device_mod.parse_live_path(raw) is None


def test_cleaning_payload_becomes_metre_degree_triples(monkeypatch):
    """Record angles are radians on the wire; the card rotates by degrees."""
    import math

    device_mod = _load(monkeypatch)

    points = device_mod.parse_live_path(CLEANING)

    assert points == [
        (0.860907, 0.628927, math.degrees(-1.183098)),
        (0.823147, 0.650988, math.degrees(-1.712117)),
        (0.804974, 0.534973, math.degrees(-1.835612)),
    ]
    # A heading of ~1 rad must not reach the card as ~1 degree.
    assert abs(points[0][2]) > 45


def test_accepts_an_already_decoded_list(monkeypatch):
    device_mod = _load(monkeypatch)

    assert device_mod.parse_live_path(json.loads(CLEANING)) == device_mod.parse_live_path(CLEANING)


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[1,99999,99999,0,1]",  # a timestamp-scale value, not metres
        "[1,0.5,0.5]",  # shorter than one record
    ],
)
def test_rejects_payloads_that_are_not_a_track(monkeypatch, raw):
    device_mod = _load(monkeypatch)

    assert device_mod.parse_live_path(raw) is None


def test_current_path_points_reads_the_profile_property(monkeypatch):
    device_mod = _load(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")
    prop = device.profile.map.current_path
    FakeMiotDevice.property_values = {(prop.siid, prop.piid): CLEANING}

    points = device.current_path_points()

    assert points is not None and len(points) == 3
    assert ("get", prop.siid, prop.piid) in FakeMiotDevice.instances[-1].calls


def test_current_path_points_survives_a_failed_read(monkeypatch):
    device_mod = _load(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")
    prop = device.profile.map.current_path
    FakeMiotDevice.property_values = {(prop.siid, prop.piid): RuntimeError("device asleep")}

    assert device.current_path_points() is None


def test_current_path_points_returns_none_when_the_profile_has_no_property(monkeypatch):
    """MapCapability is frozen, so swap the whole profile for a stripped one."""
    from types import SimpleNamespace

    device_mod = _load(monkeypatch)
    device = device_mod.IjaiVacuumDevice("host", "token", "ijai.vacuum.v3")
    monkeypatch.setattr(device, "profile", SimpleNamespace(map=SimpleNamespace(current_path=None)))

    assert device.current_path_points() is None