"""sc-core's MQTT connection (the Orin's own mosquitto; its bridge reaches Home Assistant's broker).

One paho client on its own thread. Handlers run on that thread and must be quick; :meth:`Bus.publish`
may be called from any thread. A broker that is down only means house control and senses are idle:
sc-core keeps answering, and paho reconnects by itself.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

log = logging.getLogger("sc.bus")

Handler = Callable[[str, bytes], None]


def topic_matches(pattern: str, topic: str) -> bool:
    """MQTT wildcard match (``+`` one level, ``#`` the rest)."""
    p, t = pattern.split("/"), topic.split("/")
    for i, part in enumerate(p):
        if part == "#":
            return True
        if i >= len(t) or (part != "+" and part != t[i]):
            return False
    return len(p) == len(t)


class Bus:
    def __init__(self, host: str, port: int, user: str = "", password: str = "", client_id: str = "sc-core",
                 will: tuple[str, str] | None = None):
        self.host, self.port = host, port
        self._will = will  # (topic, payload), retained: published by the broker if this client vanishes
        self._user, self._password, self._client_id = user, password, client_id
        self._handlers: list[tuple[str, Handler, bool]] = []
        self._lock = threading.Lock()
        self._client = None
        self.connected = threading.Event()
        self.on_connected: Callable[[], None] | None = None  # runs on paho's thread after each (re)connect

    def subscribe(self, pattern: str, handler: Handler, *, retained: bool = True) -> None:
        """``retained=False``: skip messages the broker kept from before (requests, not state)."""
        with self._lock:
            self._handlers.append((pattern, handler, retained))
        if self._client is not None and self.connected.is_set():
            self._client.subscribe(pattern, qos=1)

    def publish(self, topic: str, payload: str | bytes, *, retain: bool = False, qos: int = 1) -> bool:
        client = self._client
        if client is None or not self.connected.is_set():
            return False
        return client.publish(topic, payload, qos=qos, retain=retain).rc == 0

    def start(self) -> None:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self._client_id)
        if self._user:
            client.username_pw_set(self._user, self._password)
        client.reconnect_delay_set(1, 30)
        if self._will:
            client.will_set(self._will[0], self._will[1], qos=1, retain=True)

        def on_connect(c, userdata, flags, reason, properties=None):
            if getattr(reason, "is_failure", False):
                log.warning("MQTT %s:%d refused sc-core: %s", self.host, self.port, reason)
                return
            with self._lock:
                patterns = sorted({p for p, _, _ in self._handlers})
            for p in patterns:
                c.subscribe(p, qos=1)
            self.connected.set()
            if self.on_connected:
                self.on_connected()
            log.info("MQTT connected to %s:%d (%d subscriptions)", self.host, self.port, len(patterns))

        def on_disconnect(c, userdata, flags, reason, properties=None):
            self.connected.clear()
            log.warning("MQTT disconnected: %s", reason)

        def on_message(c, userdata, msg):
            with self._lock:
                handlers = [h for p, h, keep in self._handlers
                            if topic_matches(p, msg.topic) and (keep or not msg.retain)]
            for h in handlers:
                try:
                    h(msg.topic, msg.payload)
                except Exception:  # one bad message must not stop the others
                    log.exception("MQTT handler failed for %s", msg.topic)

        client.on_connect, client.on_disconnect, client.on_message = on_connect, on_disconnect, on_message
        self._client = client
        client.connect_async(self.host, self.port, keepalive=60)
        client.loop_start()

    def stop(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()
            self._client = None
            self.connected.clear()
