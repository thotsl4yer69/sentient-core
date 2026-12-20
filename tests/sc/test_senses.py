"""Senses: pi1's detections and rtl_433's radio, summarised for the prompt."""

from __future__ import annotations

import json

from sc.senses import Senses


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def pi1(*objects, cam="pi1"):
    return json.dumps({"camera_id": cam, "location": "portable", "timestamp": "2026-12-14T10:00:00",
                       "objects": [{"class": c, "class_id": 0, "confidence": p, "bbox": {}} for c, p in objects],
                       "frame_count": 5}).encode()


def test_nothing_connected_is_said_plainly():
    text = Senses(clock=Clock()).describe()
    assert "no camera reports since you started" in text and "heard nothing in the last hour" in text


def test_camera_now_earlier_and_quiet():
    clock = Clock()
    s = Senses(clock=clock)
    s.on_vision("sentient/sensor/vision/pi1/detection", pi1(("person", 0.91), ("person", 0.7), ("dog", 0.62)))
    text = s.describe(detail=True)
    assert "Camera pi1 (portable) right now: 2 persons (91%), 1 dog (62%)." in text
    clock.t += 60
    s.on_vision("sentient/sensor/vision/pi1/detection", pi1(("car", 0.8), ("cat", 0.2)))  # cat below 0.5
    text = s.describe(detail=True)
    assert "right now: 1 car (80%)" in text and "cat" not in text
    assert "Earlier (last 30 minutes): person 1 minute ago; dog 1 minute ago." in text
    clock.t += 600
    assert "quiet for 10 minutes" in s.describe()  # compact line (Phase 6)
    assert "no reports for 10 minutes; it may be off." in s.describe(detail=True)
    clock.t += 3600
    assert "person" not in s.describe()  # older than the window


def test_radio_readings_tyres_and_status():
    clock = Clock()
    s = Senses(clock=clock)
    s.on_radio("rtl_433/x/events", json.dumps({"model": "Acurite-Tower", "id": 1234, "temperature_C": 21.34,
                                              "humidity": 55, "battery_ok": 1}).encode())
    s.on_radio("rtl_433/x/events", json.dumps({"model": "Generic-Remote", "id": 77, "cmd": 3}).encode())
    for i in range(3):
        s.on_radio("rtl_433/x/events", json.dumps({"model": "Toyota-TPMS", "id": i, "pressure_kPa": 230}).encode())
    clock.t += 120
    text = s.describe(detail=True)
    assert "Radio: Acurite-Tower #1234: 21.3°C, 55% humidity, 2 minutes ago." in text
    assert "Radio: Generic-Remote #77: cmd 3" in text
    assert "tyre-pressure sensors from 3 passing cars" in text
    s.on_radio_status("rtl_433/x/availability", b"offline")
    assert "radio receiver offline" in s.describe()
    assert "Radio receiver (rtl_433): offline." in s.describe(detail=True)


def test_bad_messages_are_ignored():
    s = Senses(clock=Clock())
    for payload in (b"not json", b"[1,2]", b'{"objects": "x"}'):
        s.on_vision("sentient/sensor/vision/pi1/detection", payload)
        s.on_radio("rtl_433/x/events", payload)
    assert "heard nothing in the last hour" in s.describe()
    assert "Radio receiver (rtl_433): nothing heard" in s.describe(detail=True)
