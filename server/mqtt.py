"""Minimal MQTT 3.1.1 publisher (QoS 0, one connection per message), so status, calls and alerts can go to a
broker without an extra Python package. Messages are sent from a background thread; failures are logged."""
import json
import os
import socket
import struct
import threading

CONNECT, CONNACK, PUBLISH, DISCONNECT = 0x10, 0x20, 0x30, 0xE0


def _remaining_length(n):
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _utf8(text):
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def connect_packet(client_id, username=None, password=None, keepalive=30):
    flags = 0x02                                      # clean session
    payload = _utf8(client_id)
    if username:
        flags |= 0x80
        payload += _utf8(username)
        if password:
            flags |= 0x40
            payload += _utf8(password)
    var = _utf8("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive)
    body = var + payload
    return bytes([CONNECT]) + _remaining_length(len(body)) + body


def publish_packet(topic, payload, retain=False):
    body = _utf8(topic) + payload
    return bytes([PUBLISH | (0x01 if retain else 0)]) + _remaining_length(len(body)) + body


def publish(cfg, topic, message, retain=False, timeout=5):
    """Connect, publish one QoS 0 message, disconnect. Raises OSError/ValueError on failure."""
    payload = message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False).encode("utf-8")
    with socket.create_connection((cfg["host"], int(cfg.get("port") or 1883)), timeout=timeout) as s:
        s.sendall(connect_packet(f"drm-{os.getpid()}", cfg.get("username"), cfg.get("password")))
        ack = s.recv(4)
        if len(ack) < 4 or ack[0] != CONNACK or ack[3] != 0:
            raise ValueError(f"broker refused the connection (code {ack[3] if len(ack) == 4 else '?'})")
        s.sendall(publish_packet(topic, payload, retain))
        s.sendall(bytes([DISCONNECT, 0]))


def clean_config(raw, previous=None, mask="********"):
    """Stored MQTT settings: {"enabled", "host", "port", "topic", "username", "password"}."""
    if not isinstance(raw, dict):
        raise ValueError("mqtt must be an object")
    host = str(raw.get("host", "")).strip()
    enabled = raw.get("enabled") is True
    if enabled and not host:
        raise ValueError("MQTT: the broker host is missing")
    try:
        port = int(raw.get("port") or 1883)
    except (TypeError, ValueError):
        raise ValueError("MQTT: the port must be a number") from None
    if not 0 < port < 65536:
        raise ValueError("MQTT: the port must be between 1 and 65535")
    password = str(raw.get("password") or "")
    if password == mask:
        password = (previous or {}).get("password", "")
    return {"enabled": enabled, "host": host, "port": port,
            "topic": str(raw.get("topic") or "digital-radio-monitor").strip().strip("/"),
            "username": str(raw.get("username") or "").strip(), "password": password}


class Publisher:
    """Publishes `<topic>/<kind>` messages in the background when MQTT is enabled."""

    def __init__(self, config, log):
        self.config = config                         # callable returning the current settings dict
        self.log = log
        self._failing = False

    def send(self, kind, message, retain=False):
        cfg = self.config()
        if not cfg or not cfg.get("enabled") or not cfg.get("host"):
            return False
        threading.Thread(target=self._send, args=(cfg, f"{cfg['topic']}/{kind}", message, retain), daemon=True).start()
        return True

    def _send(self, cfg, topic, message, retain):
        try:
            publish(cfg, topic, message, retain)
            if self._failing:
                self.log(f"MQTT: publishing to {cfg['host']} works again")
            self._failing = False
        except (OSError, ValueError) as e:
            if not self._failing:                    # log the first failure, not one per message
                self.log(f"MQTT: could not publish to {cfg['host']}:{cfg.get('port')}: {e}")
            self._failing = True
