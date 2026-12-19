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

Phase 6 compaction: the senses used to spend a multi-line block on every turn,
even when nothing had happened. Now ``describe()`` is change-only — one quiet
line normally, the full detail only when something was detected recently
(camera, or a radio alert such as a door/motion/alarm packet; weather-station
chatter and passing tyre sensors don't count) and that detection hasn't
already been described to this audience, or when the turn asks about the
senses (``describe(detail=True)``, chosen by sc/brain.py via
``wants_detail``). A detection still present on the next turn is one compact
"still sees" line, not the full block again.
"""

from __future__ import annotations

import json
import re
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
RECENT_S = 300.0           # a detection this fresh earns the full detail, once
MIN_CONFIDENCE = 0.5

# Radio packets that are events, not weather: a recent one earns full detail.
_ALERT_KEYS = ("state", "event", "cmd", "button", "alarm", "contact_open", "motion")

_ASKED = re.compile(
    r"\b(?:camera|cameras|radio|senses|sensors?|detected|detection|rtl|tyre|tire|"
    r"what (?:can|do) you (?:see|hear)|what'?s (?:the camera|on the camera)|"
    r"door sensor|motion sensor)\b",
    re.IGNORECASE,
)


def wants_detail(text: str) -> bool:
    """The turn asks about the cameras/radio/house sensors, so the senses
    block goes in full even when nothing recent happened."""
    return bool(_ASKED.search(text or ""))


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
    alert: bool = False   # last packet carried an event/state key, not just weather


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
    for key in _ALERT_KEYS:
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
        # Change-only detail: the detection signature last described in full,
        # per audience ("turn" vs "heartbeat"), so a person standing in front
        # of the camera costs the full block once, not every turn — and the
        # heartbeat describing it doesn't spend the next conversation's detail.
        self._described: dict[str, frozenset] = {}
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
            alert = any(k in ev for k in _ALERT_KEYS)
            dev = self.radio.get(key)
            if dev is None:
                self.radio[key] = RadioDevice(model, ident, _reading(ev), now, alert=alert)
            else:
                dev.reading, dev.last, dev.count, dev.alert = _reading(ev), now, dev.count + 1, alert

    def on_radio_status(self, topic: str, payload: bytes) -> None:
        with self._lock:
            self.radio_online = payload.decode("utf-8", "replace").strip().lower() == "online"

    # ── output (the turn's thread) ───────────────────────────────────────
    def _recent_signature(self, now: float) -> frozenset:
        """What was detected recently enough to earn full detail: camera
        classes seen within RECENT_S and radio alert devices heard within
        RECENT_S. Weather chatter and tyre sensors never earn it."""
        sig = set()
        for cam_id, cam in self.cameras.items():
            for cls, (t, _conf) in cam.seen.items():
                if now - t <= RECENT_S:
                    sig.add(("camera", cam_id, cls))
        for (model, ident), dev in self.radio.items():
            if dev.alert and now - dev.last <= RECENT_S:
                sig.add(("radio", model, ident))
        return frozenset(sig)

    def describe(self, detail: bool = False, *, audience: str = "turn") -> str:
        """The senses block for a prompt. One quiet line normally; full detail
        when ``detail`` (the turn asked) or a recent detection hasn't been
        described to this audience yet."""
        now = self.clock()
        with self._lock:
            signature = self._recent_signature(now)
            if detail or (signature and signature != self._described.get(audience)):
                if signature:
                    self._described[audience] = signature
                return self._full(now)
            if not signature:
                self._described.pop(audience, None)
            return self._compact(now, signature)

    def _compact(self, now: float, signature: frozenset) -> str:
        """One line: quiet, still-seeing, or last-heard — never a block.
        Caller holds the lock."""
        parts: list[str] = []
        if not self.cameras:
            parts.append("no camera reports since you started")
        for cam_id, cam in sorted(self.cameras.items()):
            where = f" ({cam.location})" if cam.location else ""
            quiet = now - cam.last_message
            if quiet > QUIET_S:
                parts.append(f"camera {cam_id}{where} quiet for {ago(quiet).removesuffix(' ago')}")
            elif quiet <= NOW_S and cam.last_now:
                seen = ", ".join(f"{n} {c}{'s' if n > 1 and not c.endswith('s') else ''}"
                                 for c, (n, _best) in sorted(cam.last_now.items()))
                parts.append(f"camera {cam_id}{where} still sees {seen}")
            else:
                recent = [(t, c) for c, (t, _conf) in cam.seen.items() if now - t <= VISION_WINDOW_S]
                if recent:
                    t, cls = max(recent)
                    parts.append(f"camera {cam_id}{where} sees nothing now "
                                 f"(last saw {cls} {ago(now - t)})")
                else:
                    parts.append(f"camera {cam_id}{where} sees nothing right now")
        recent_radio = [d for d in self.radio.values() if now - d.last <= RF_WINDOW_S]
        if self.radio_online is False:
            parts.append("radio receiver offline")
        elif signature and any(kind == "radio" for kind, *_ in signature):
            alerts = sorted((d for d in recent_radio if d.alert and now - d.last <= RECENT_S),
                            key=lambda d: -d.last)
            parts.append("radio last heard " + "; ".join(
                f"{d.model} #{d.ident}: {d.reading}, {ago(now - d.last)}" for d in alerts[:2]))
        elif recent_radio:
            newest = max(recent_radio, key=lambda d: d.last)
            parts.append(f"radio last heard {newest.model} {ago(now - newest.last)}")
        else:
            parts.append("radio heard nothing in the last hour"
                         + ("" if self.radio_online else " (it may not be running)"))
        return "Senses: " + "; ".join(parts) + "."

    def _full(self, now: float) -> str:
        """The full summary: asked-for detail, or a fresh detection.
        Caller holds the lock."""
        lines = ["## What your senses picked up (summaries only; you can't look at pictures)"]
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
