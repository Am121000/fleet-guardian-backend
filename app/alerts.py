"""Publish critical incidents to their own Kafka topic (ALERTS_TOPIC) and receive them back from a Condense output connector.

    Fleet Guardian --(this module)--> Condense Kafka topic --(Condense HTTP/Kafka Output connector)--> webhook / external system

* mode "kafka":    ALERTS_TOPIC and KAFKA_BOOTSTRAP are set; incidents are produced with the shared KAFKA_* credentials.
* mode "loopback": no topic configured; nothing leaves this process. Alerts are shown as delivered locally so the
                   feature can be demonstrated without Kafka. The status always says which mode is active.
* mode "misconfigured": ALERTS_TOPIC is set but KAFKA_BOOTSTRAP is not.

The webhook endpoint (POST /api/alerts/webhook) is what a Condense HTTP Output connector can call, which completes the
round trip and shows what the connector delivered.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone
from typing import Awaitable, Callable, Deque, List, Optional

log = logging.getLogger("alerts")

SEVERITY = {"info": 0, "warning": 1, "critical": 2}
SCHEMA = "fleet.alert.v1"


def describe(inc: dict) -> str:
    """One plain-language sentence for an incident (same wording as the dashboard)."""
    d = inc.get("detail") or {}
    t = inc.get("type")
    road = " on " + d["road"] if d.get("road") else ""
    if t == "overspeed":
        return "%s: %d km/h%s (limit %d)" % ("Dangerously fast" if inc.get("severity") == "critical" else "Over the limit",
                                            round(d.get("speed", 0)), road, round(d.get("limit", 0)))
    if t == "engine_temp":
        return "Engine %s at %d °C" % ("overheating" if inc.get("severity") == "critical" else "running hot", round(d.get("temp", 0)))
    if t == "harsh_braking":
        return "Hard braking: %d to %d km/h%s" % (round(d.get("from", 0)), round(d.get("to", 0)),
                                                  " at a junction" if d.get("atJunction") else "")
    if t == "geofence":
        return ("Entered restricted area: %s" % d.get("zone")) if d.get("kind") == "restricted" else "Left the operating area"
    return inc.get("title", "Incident")


class AlertPublisher:
    def __init__(self, kafka_cfg: dict, topic: str = "", min_severity: str = "critical",
                 producer_factory: Optional[Callable[[], Awaitable]] = None):
        self.cfg, self.topic = kafka_cfg, topic
        self.min_level = SEVERITY.get(min_severity, 2)
        self.min_severity = min_severity
        self.mode = "kafka" if topic and kafka_cfg.get("bootstrap") else "misconfigured" if topic else "loopback"
        self._factory = producer_factory or self._default_factory
        self.queue: Optional[asyncio.Queue] = None
        self.outbox: Deque[dict] = deque(maxlen=200)
        self.delivered: Deque[dict] = deque(maxlen=200)
        self.published = self.failed = self.delivered_total = 0
        self.last_error: Optional[str] = None
        self.last_publish_ts: Optional[float] = None
        self._seq = 0

    # -- building and queueing --------------------------------------------------------------
    def build_payload(self, inc: dict, driver: str = "", risk: Optional[float] = None) -> dict:
        self._seq += 1
        d = inc.get("detail") or {}
        return {
            "schema": SCHEMA,
            "alertId": "%s-%d-%s-%d" % (inc["deviceId"], int(inc["ts"]), inc["type"], self._seq),
            "deviceId": inc["deviceId"], "driver": driver or None,
            "ts": inc["ts"], "timestamp": datetime.fromtimestamp(inc["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "type": inc["type"], "severity": inc["severity"], "title": inc["title"], "message": describe(inc),
            "road": d.get("road"), "speed": d.get("speed"), "speedLimit": d.get("limit"),
            "lat": inc.get("lat"), "lon": inc.get("lon"),
            "riskScore": inc.get("score_after", risk), "detail": d,
        }

    def accepts(self, inc: dict) -> bool:
        return SEVERITY.get(inc.get("severity"), 0) >= self.min_level and inc.get("type") != "geofence_info"

    def submit(self, inc: dict, driver: str = "") -> Optional[dict]:
        """Non-blocking: queue one incident for publishing. Returns the outbox record, or None if filtered out."""
        if not self.accepts(inc):
            return None
        payload = self.build_payload(inc, driver)
        rec = {"alertId": payload["alertId"], "queuedAt": time.time(), "state": "queued", "payload": payload}
        self.outbox.appendleft(rec)
        if self.mode == "loopback":
            rec["state"] = "loopback"
            self._deliver(payload, "local-loopback")
        elif self.mode == "kafka":
            if self.queue is None:
                rec["state"] = "failed"
                self.failed += 1
                self.last_error = "publisher not started"
            else:
                try:
                    self.queue.put_nowait(rec)
                except asyncio.QueueFull:
                    rec["state"] = "failed"
                    self.failed += 1
                    self.last_error = "queue full, alert dropped"
        else:
            rec["state"] = "failed"
            self.failed += 1
            self.last_error = "ALERTS_TOPIC is set but KAFKA_BOOTSTRAP is not"
        return rec

    # -- background publisher ----------------------------------------------------------------
    async def _default_factory(self):
        from aiokafka import AIOKafkaProducer
        from .kafka_input import build_kwargs
        kw = build_kwargs({**self.cfg, "topic": self.topic})
        return AIOKafkaProducer(acks="all", linger_ms=20, **kw)

    async def run(self) -> None:
        self.queue = asyncio.Queue(maxsize=10000)
        if self.mode != "kafka":
            return
        delay = 2
        while True:
            producer = None
            try:
                producer = await self._factory()
                await producer.start()
                self.last_error = None
                delay = 2
                log.info("alerts producer connected, topic %s", self.topic)
                while True:
                    rec = await self.queue.get()
                    await self._send(producer, rec)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                log.error("alerts producer error: %s (retry in %ss)", self.last_error, delay)
            finally:
                if producer is not None:
                    try:
                        await producer.stop()
                    except Exception:
                        pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _send(self, producer, rec: dict) -> None:
        p = rec["payload"]
        for attempt in range(3):
            try:
                await producer.send_and_wait(self.topic, json.dumps(p).encode(), key=p["deviceId"].encode())
                rec["state"] = "published"
                self.published += 1
                self.last_publish_ts = time.time()
                return
            except Exception as exc:
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                await asyncio.sleep(0.5 * (2 ** attempt))
        rec["state"] = "failed"
        self.failed += 1

    # -- the other end: what a Condense output connector delivers ---------------------------------
    def _deliver(self, payload: dict, via: str) -> None:
        self.delivered.appendleft({"receivedAt": time.time(), "via": via, "payload": payload})
        self.delivered_total += 1

    def receive_webhook(self, body, via: str = "condense-output") -> int:
        """Accept one record or a batch from a Condense HTTP Output connector. Returns how many were stored."""
        items = body if isinstance(body, list) else [body]
        n = 0
        for it in items:
            if isinstance(it, str):
                try:
                    it = json.loads(it)
                except ValueError:
                    continue
            if isinstance(it, dict) and isinstance(it.get("value"), (dict, str)):      # record wrapper
                it = it["value"] if isinstance(it["value"], dict) else json.loads(it["value"])
            if isinstance(it, dict) and "deviceId" in it:
                self._deliver(it, via)
                n += 1
        return n

    def status(self, recent: int = 25) -> dict:
        return {
            "mode": self.mode, "topic": self.topic or None, "minSeverity": self.min_severity,
            "queued": self.queue.qsize() if self.queue is not None else 0,
            "published": self.published, "failed": self.failed, "deliveredTotal": self.delivered_total,
            "lastError": self.last_error, "lastPublishTs": self.last_publish_ts,
            "outbox": list(self.outbox)[:recent], "delivered": list(self.delivered)[:recent],
        }
