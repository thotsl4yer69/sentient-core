"""sc-net: the Orin's network traffic, for KEEP's Network view.

Every ``SC_NET_EVERY`` seconds (default 10) this publishes one JSON state on ``sc/state/net``
(bridged to Home Assistant) and, once, MQTT discovery for sensors that read it:

* Wi-Fi and Tailscale download/upload in kB/s (``/proc/net/dev``);
* traffic per Orin service (movies, IPTV, avatar, Cortana's agent, Gods Eye, T3MP3ST,
  torrents, MQTT to Home Assistant) from byte counters in iptables chains of its own
  (SC_NET_IN/OUT/FWD, jumped to first from INPUT/OUTPUT/FORWARD). Their rules have no target
  and each chain ends in RETURN, so they only count: every packet goes on to Docker's and the
  system's rules exactly as before. (The Tegra kernel has no nftables counters.)
* the top LAN talkers (by bytes moved over TCP since the last sample, from ``ss``), with
  names for the house's known machines.

Runs as root (iptables needs CAP_NET_ADMIN). ``--remove`` deletes the chains.
Environment: SC_NET_EVERY, SC_NET_IFACE (Wi-Fi interface; default: the default route's).
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import time

from sc.bus import Bus

log = logging.getLogger("sc.net")

STATE = "sc/state/net"
DEVICE = {"identifiers": ["sc_orin_net"], "name": "Orin network", "manufacturer": "Sentient Core",
          "model": "sc-net", "via_device": "sc_orin"}

# name: (tcp/udp ports on the Orin)
SERVICES: dict[str, tuple[int, ...]] = {
    "movies": (8097,),
    "iptv": (8088,),
    "avatar": (8780, 8781),
    "cortana": (11434, 10300),
    "gods_eye": (5173,),
    "t3mp3st": (3333,),
    "torrents": (51413, 9091, 9696, 7878, 8989),
    "mqtt": (1883,),
}
LABELS = {"movies": "Movie archive", "iptv": "IPTV", "avatar": "Avatar", "cortana": "Cortana (HA agent + STT)",
          "gods_eye": "Gods Eye", "t3mp3st": "T3MP3ST", "torrents": "Torrents and *arr", "mqtt": "MQTT"}
KNOWN = {"192.168.1.143": "Home Assistant (Pi 5)", "192.168.1.168": "ATHENA (PC)", "192.168.1.149": "LG TV",
         "192.168.1.150": "Sonos Move", "192.168.1.219": "pi1", "192.168.1.1": "Router"}


CHAINS = {"INPUT": "SC_NET_IN", "OUTPUT": "SC_NET_OUT", "FORWARD": "SC_NET_FWD"}


def ipt(*args: str, check: bool = True) -> str:
    return subprocess.run(["iptables", "-w", *args], capture_output=True, text=True, check=check).stdout


def rules(chain: str) -> list[list[str]]:
    """Count-only rules for one of our chains (no target: they never change a packet)."""
    out = []
    for name, ports in SERVICES.items():
        for port in ports:
            for proto in ("tcp", "udp"):
                if chain in ("SC_NET_IN", "SC_NET_FWD"):
                    out.append(["-p", proto, "--dport", str(port), "-m", "comment", "--comment", f"{name}:in"])
                if chain in ("SC_NET_OUT", "SC_NET_FWD"):
                    out.append(["-p", proto, "--sport", str(port), "-m", "comment", "--comment", f"{name}:out"])
    return out


def install_table() -> None:
    remove_table()
    for hook, chain in CHAINS.items():
        ipt("-N", chain)
        for rule in rules(chain):
            ipt("-A", chain, *rule)
        ipt("-A", chain, "-j", "RETURN")
        ipt("-I", hook, "1", "-j", chain)


def remove_table() -> None:
    for hook, chain in CHAINS.items():
        while subprocess.run(["iptables", "-w", "-D", hook, "-j", chain], capture_output=True, check=False).returncode == 0:
            pass
        ipt("-F", chain, check=False)
        ipt("-X", chain, check=False)


def read_counters() -> dict[str, int]:
    """Bytes per ``service:in`` / ``service:out`` since the chains were made."""
    out: dict[str, int] = {}
    for chain in CHAINS.values():
        for line in ipt("-L", chain, "-v", "-n", "-x").splitlines()[2:]:
            parts = line.split()
            m = re.search(r"/\* (\S+) \*/", line)
            if m and len(parts) > 1 and parts[1].isdigit():
                out[m.group(1)] = out.get(m.group(1), 0) + int(parts[1])
    return out


def read_ifaces() -> dict[str, tuple[int, int]]:
    """rx, tx bytes per interface."""
    out = {}
    with open("/proc/net/dev", encoding="ascii") as f:
        for line in f.readlines()[2:]:
            name, _, rest = line.partition(":")
            v = rest.split()
            out[name.strip()] = (int(v[0]), int(v[8]))
    return out


def default_iface() -> str:
    with open("/proc/net/route", encoding="ascii") as f:
        for line in f.readlines()[1:]:
            parts = line.split()
            if parts[1] == "00000000":
                return parts[0]
    return "wlan0"


def read_conns() -> dict[tuple[str, str], int]:
    """Bytes moved per (local, peer) established TCP connection, from ``ss``."""
    res = subprocess.run(["ss", "-tinH", "state", "established"], capture_output=True, text=True, check=False)
    lines = res.stdout.splitlines()
    out: dict[tuple[str, str], int] = {}
    # ss prints each connection on one line and its details on the next.
    for head, info in zip(lines[::2], lines[1::2]):
        parts = head.split()
        if len(parts) < 4:
            continue
        local, peer = parts[2], parts[3]
        sent = re.search(r"bytes_sent:(\d+)", info)
        recv = re.search(r"bytes_received:(\d+)", info)
        out[(local, peer)] = (int(sent.group(1)) if sent else 0) + (int(recv.group(1)) if recv else 0)
    return out


def peer_ip(peer: str) -> str:
    ip = peer.rsplit(":", 1)[0].strip("[]")
    return ip.removeprefix("::ffff:")


def discovery(bus: Bus) -> None:
    def sensor(key: str, name: str, template: str, unit: str | None = "kB/s", icon: str = "mdi:swap-vertical",
               attrs: str | None = None) -> None:
        cfg = {"name": name, "unique_id": f"sc_orin_net_{key}", "object_id": f"orin_net_{key}",
               "state_topic": STATE, "value_template": template, "icon": icon, "device": DEVICE,
               "availability_topic": STATE + "/online", "expire_after": 120}
        if unit:
            cfg |= {"unit_of_measurement": unit, "state_class": "measurement", "device_class": "data_rate"}
        if attrs:
            cfg |= {"json_attributes_topic": STATE, "json_attributes_template": attrs}
        bus.publish(f"homeassistant/sensor/sc_orin/net_{key}/config", json.dumps(cfg), retain=True)

    sensor("wifi_down", "Wi-Fi download", "{{ value_json.wifi.down }}", icon="mdi:download-network")
    sensor("wifi_up", "Wi-Fi upload", "{{ value_json.wifi.up }}", icon="mdi:upload-network")
    sensor("tailscale", "Tailscale", "{{ (value_json.tailscale.down + value_json.tailscale.up) | round(1) }}", icon="mdi:vpn")
    for key, label in LABELS.items():
        sensor(f"svc_{key}", label, f"{{{{ (value_json.services.{key}.down + value_json.services.{key}.up) | round(1) }}}}",
               icon="mdi:lan-connect")
    sensor("top", "Top talker", "{{ value_json.top[0].name if value_json.top else 'quiet' }}", unit=None,
           icon="mdi:account-network", attrs="{{ {'talkers': value_json.top} | tojson }}")


def run(every: float) -> None:
    bus = Bus(os.environ.get("SC_MQTT_HOST", "127.0.0.1"), int(os.environ.get("SC_MQTT_PORT", "1883")),
              os.environ.get("SC_MQTT_USER", ""), os.environ.get("SC_MQTT_PASSWORD", ""), client_id="sc-net")
    bus.start()
    iface = os.environ.get("SC_NET_IFACE") or default_iface()
    install_table()
    log.info("counting traffic on %s and %d services every %.0f s", iface, len(SERVICES), every)
    stop = {"now": False}

    def _stop(*_):
        stop["now"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    announced = False
    prev_t, prev_if, prev_ct, prev_conn = time.monotonic(), read_ifaces(), read_counters(), read_conns()
    try:
        while not stop["now"]:
            time.sleep(every)
            now, ifs, cts, conns = time.monotonic(), read_ifaces(), read_counters(), read_conns()
            dt = max(now - prev_t, 0.001)

            def rate(a: int, b: int, dt: float = dt) -> float:
                return round(max(a - b, 0) / dt / 1000, 1)

            def iface_rates(name: str, ifs: dict = ifs, prev_if: dict = prev_if) -> dict:
                cur, old = ifs.get(name, (0, 0)), prev_if.get(name, (0, 0))
                return {"down": rate(cur[0], old[0]), "up": rate(cur[1], old[1])}

            services = {k: {"down": rate(cts.get(f"{k}:in", 0), prev_ct.get(f"{k}:in", 0)),
                            "up": rate(cts.get(f"{k}:out", 0), prev_ct.get(f"{k}:out", 0))} for k in SERVICES}
            per_ip: dict[str, int] = {}
            for key, total in conns.items():
                moved = total - prev_conn.get(key, 0) if key in prev_conn else total
                ip = peer_ip(key[1])
                if moved > 0 and not ip.startswith(("127.", "::1")):
                    per_ip[ip] = per_ip.get(ip, 0) + moved
            top = [{"ip": ip, "name": KNOWN.get(ip, ip), "kBps": round(b / dt / 1000, 1)}
                   for ip, b in sorted(per_ip.items(), key=lambda kv: -kv[1])[:5] if b / dt >= 100]
            state = {"iface": iface, "wifi": iface_rates(iface), "tailscale": iface_rates("tailscale0"),
                     "services": services, "top": top, "ts": int(time.time())}
            if bus.publish(STATE, json.dumps(state)):
                if not announced:
                    discovery(bus)
                    announced = True
                bus.publish(STATE + "/online", "online", retain=True)
            prev_t, prev_if, prev_ct, prev_conn = now, ifs, cts, conns
    finally:
        bus.publish(STATE + "/online", "offline", retain=True)
        remove_table()
        bus.stop()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if "--remove" in sys.argv:
        remove_table()
        return
    if "--print-rules" in sys.argv:
        for chain in CHAINS.values():
            for rule in rules(chain):
                print(chain, " ".join(rule))
        return
    run(float(os.environ.get("SC_NET_EVERY", "10")))


if __name__ == "__main__":
    main()
