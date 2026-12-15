"""Cortana's senses: pi1's camera detections and the RTL-SDR's radio, as a few lines of prompt.

Both arrive over MQTT through the Orin's bridge to Home Assistant's broker:

    sentient/sensor/vision/<camera>/detection   pi1's Hailo YOLOv8 detector (deploy/vision-nodes):
                                                {"camera_id", "location", "objects": [{"class",
                                                "confidence", ...}], ...}, up to twice a second
    rtl_433/<addon>/events                      Home Assistant's rtl_433 app: one JSON object per
                                                decoded radio packet (weather stations, door sensors,
                                                remotes, cars' tyre-pressure sensors, ...)
    rtl_433/<addon>/availability                "online" / "offline"

Only a summary reaches the model: what was seen or heard recently, how long ago, and plainly when a
source has gone quiet, so Cortana never invents what a camera "sees". Nothing is stored on disk.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field

from sc.bus import Bus

VISION = "sentient/sensor/vision/+/detection"
RF_EVENTS = "rtl_433/+/events"
RF_AVAIL = "rtl_433/+/availability"
VISION_WINDOW_S = 1800.0   # what the camera saw in the last half hour
RF_WINDOW_S = 3600.0       # what the radio heard in the last hour
NOW_S = 15.0               # a detection this fresh is "right now"
QUIET_S = 300.0            # a camera that has sent nothing for this long is called quiet
MIN_CONFIDENCE = 0.5


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        m = s // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    h = s // 3600
    return f"{h} hour{'s' if h != 1 else ''} ago"


@dataclass
class Camera:
    location: str = ""
    last_message: float = 0.0
    last_now: dict[str, tuple[int, float]] = field(default_factory=dict)  # class -> (count, best confidence)
    seen: dict[str, tuple[float, float]] = field(default_factory=dict)    # class -> (last time, best confidence)


@dataclass
class RadioDevice:
    model: str
    ident: str
    reading: str
    last: float
    count: int = 1


def _reading(ev: dict) -> str:
    parts = []
    if "temperature_C" in ev:
        parts.append(f"{float(ev['temperature_C']):.1f}°C")
    elif "temperature_F" in ev:
        parts.append(f"{(float(ev['temperature_F']) - 32) / 1.8:.1f}°C")
    if "humidity" in ev:
        parts.append(f"{ev['humidity']}% humidity")
    for key, unit in (("wind_avg_km_h", "km/h wind"), ("wind_avg_m_s", "m/s wind"), ("rain_mm", "mm rain total"),
                      ("pressure_hPa", "hPa")):
        if key in ev:
            parts.append(f"{ev[key]} {unit}")
    for key in ("state", "event", "cmd", "button", "alarm", "contact_open", "motion"):
        if key in ev:
            parts.append(f"{key.replace('_', ' ')} {ev[key]}")
    if ev.get("battery_ok") in (0, "0", False):
        parts.append("battery low")
    return ", ".join(parts) or "a signal"


class Senses:
    def __init__(self, bus: Bus | None = None, *, clock=time.time):
        self.clock = clock
        self.cameras: dict[str, Camera] = {}
        self.radio: dict[tuple[str, str], RadioDevice] = {}
        self.radio_online: bool | None = None
        self.tyres: dict[str, float] = {}  # tyre-pressure sensors: passing cars, counted not listed
        self._lock = threading.Lock()
        if bus is not None:
            bus.subscribe(VISION, self.on_vision, retained=False)
            bus.subscribe(RF_EVENTS, self.on_radio, retained=False)
            bus.subscribe(RF_AVAIL, self.on_radio_status)

    # ── input (paho's thread) ───────────────────────────────────────────
    def on_vision(self, topic: str, payload: bytes) -> None:
        try:
            data = json.loads(payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        cam_id = str(data.get("camera_id") or topic.split("/")[3])[:32]
        now = self.clock()
        counts: dict[str, tuple[int, float]] = {}
        for obj in data.get("objects") or []:
            if not isinstance(obj, dict):
                continue
            cls, conf = str(obj.get("class", ""))[:32], float(obj.get("confidence") or 0)
            if cls and conf >= MIN_CONFIDENCE:
                n, best = counts.get(cls, (0, 0.0))
                counts[cls] = (n + 1, max(best, conf))
        with self._lock:
            cam = self.cameras.setdefault(cam_id, Camera())
            cam.location = str(data.get("location") or cam.location)[:40]
            cam.last_message = now
            cam.last_now = counts
            for cls, (_, conf) in counts.items():
                last, best = cam.seen.get(cls, (0.0, 0.0))
                cam.seen[cls] = (now, max(conf, best) if now - last < VISION_WINDOW_S else conf)

    def on_radio(self, topic: str, payload: bytes) -> None:
        try:
            ev = json.loads(payload)
        except ValueError:
            return
        if not isinstance(ev, dict) or "model" not in ev:
            return
        now = self.clock()
        model = str(ev["model"])[:40]
        ident = str(ev.get("id", ev.get("channel", "")))[:24]
        with self._lock:
            self.radio_online = True
            if "TPMS" in model.upper() or "pressure_kPa" in ev or "pressure_PSI" in ev:
                self.tyres[f"{model}/{ident}"] = now
                return
            key = (model, ident)
            dev = self.radio.get(key)
            if dev is None:
                self.radio[key] = RadioDevice(model, ident, _reading(ev), now)
            else:
                dev.reading, dev.last, dev.count = _reading(ev), now, dev.count + 1

    def on_radio_status(self, topic: str, payload: bytes) -> None:
        with self._lock:
            self.radio_online = payload.decode("utf-8", "replace").strip().lower() == "online"

    # ── output (the turn's thread) ───────────────────────────────────────
    def describe(self) -> str:
        now = self.clock()
        lines = ["## What your senses picked up (summaries only; you can't look at pictures)"]
        with self._lock:
            if not self.cameras:
                lines.append("Camera (pi1): no reports since you started, so you can't say what it sees.")
            for cam_id, cam in sorted(self.cameras.items()):
                where = f" ({cam.location})" if cam.location else ""
                quiet = now - cam.last_message
                if quiet > QUIET_S:
                    lines.append(f"Camera {cam_id}{where}: no reports for {ago(quiet).removesuffix(' ago')}; it may be off.")
                elif quiet <= NOW_S and cam.last_now:
                    seen = ", ".join(f"{n} {c}{'s' if n > 1 and not c.endswith('s') else ''} ({best:.0%})"
                                     for c, (n, best) in sorted(cam.last_now.items(), key=lambda kv: (-kv[1][0], kv[0])))
                    lines.append(f"Camera {cam_id}{where} right now: {seen}.")
                else:
                    lines.append(f"Camera {cam_id}{where} right now: nothing detected.")
                earlier = [(t, c) for c, (t, _) in cam.seen.items()
                           if now - t <= VISION_WINDOW_S and not (now - t <= NOW_S and c in cam.last_now)]
                if earlier:
                    lines.append("  Earlier (last 30 minutes): "
                                 + "; ".join(f"{c} {ago(now - t)}" for t, c in sorted(earlier, reverse=True)[:6])
                                 + ".")
            recent = sorted((d for d in self.radio.values() if now - d.last <= RF_WINDOW_S), key=lambda d: -d.last)
            tyres = sum(1 for t in self.tyres.values() if now - t <= RF_WINDOW_S)
            if self.radio_online is False:
                lines.append("Radio receiver (rtl_433): offline.")
            elif not recent and not tyres:
                lines.append("Radio receiver (rtl_433): nothing heard in the last hour"
                             + ("." if self.radio_online else " (it may not be running)."))
            else:
                for d in recent[:6]:
                    lines.append(f"Radio: {d.model} #{d.ident}: {d.reading}, {ago(now - d.last)}.")
                if tyres:
                    lines.append(f"Radio: tyre-pressure sensors from {tyres} passing car{'s' if tyres != 1 else ''} "
                                 "in the last hour.")
        return "\n".join(lines)
