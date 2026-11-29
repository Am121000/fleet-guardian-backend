"""Consume telemetry from a Condense-managed Kafka topic (SOURCE=kafka).

Credentials come only from KAFKA_* env vars (see .env.example). Supports PLAINTEXT, SSL (incl. mTLS with
client cert/key) and SASL_SSL / SASL_PLAINTEXT (PLAIN, SCRAM-SHA-256/512, per Condense Broker Registry options).
Not yet verified against a live Condense cluster: use scripts/check_kafka.py first.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
from typing import Awaitable, Callable, List

log = logging.getLogger("kafka_input")


def validate_config(cfg: dict) -> None:
    missing = [k for k in ("bootstrap", "topic") if not cfg.get(k)]
    if missing:
        raise RuntimeError("Missing Kafka settings: " + ", ".join("KAFKA_" + m.upper() for m in missing))
    if "SASL" in cfg["protocol"] and not (cfg.get("username") and cfg.get("password")):
        raise RuntimeError("KAFKA_USERNAME and KAFKA_PASSWORD are required for protocol " + cfg["protocol"])


def decode(value) -> List[dict]:
    """One Kafka message value -> list of event dicts. Accepts a JSON object, array, or JSON string."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    data = json.loads(value)
    if isinstance(data, str):          # some connectors double-encode
        data = json.loads(data)
    items = data if isinstance(data, list) else [data]
    return [i for i in items if isinstance(i, dict)]


def build_kwargs(cfg: dict) -> dict:
    validate_config(cfg)
    kw = {"bootstrap_servers": cfg["bootstrap"], "security_protocol": cfg["protocol"]}
    if "SSL" in cfg["protocol"]:
        ctx = ssl.create_default_context(cafile=cfg.get("ca_file") or None)
        if cfg.get("client_cert"):
            ctx.load_cert_chain(cfg["client_cert"], cfg.get("client_key") or None)
        kw["ssl_context"] = ctx
    if "SASL" in cfg["protocol"]:
        kw.update(sasl_mechanism=cfg["mechanism"], sasl_plain_username=cfg["username"],
                  sasl_plain_password=cfg["password"])
    return kw


async def run_consumer(cfg: dict, handle: Callable[[dict], Awaitable[object]], status: dict = None) -> None:
    from aiokafka import AIOKafkaConsumer  # lazy: sim mode needs no Kafka libs

    status = status if status is not None else {}
    try:
        kw = build_kwargs(cfg)
    except Exception as exc:                          # missing or invalid settings: say so loudly instead of dying silently
        status.update(connected=False, error="Kafka not configured: %s" % exc)
        log.error("Kafka consumer not started: %s", exc)
        return
    delay = 2
    while True:                      # reconnect forever with backoff
        consumer = AIOKafkaConsumer(cfg["topic"], group_id=cfg["group"], enable_auto_commit=True,
                                    auto_offset_reset=cfg.get("offset_reset", "latest"), **kw)
        try:
            await consumer.start()
            status.update(connected=True, error=None)
            delay = 2
            log.info("Kafka consumer connected to %s", cfg["topic"])
            async for msg in consumer:
                try:
                    items = decode(msg.value)
                except Exception:
                    status["bad_messages"] = status.get("bad_messages", 0) + 1
                    continue
                for item in items:
                    await handle(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status.update(connected=False, error="%s: %s" % (type(exc).__name__, exc))
            log.error("Kafka consumer error: %s (retry in %ss)", status["error"], delay)
        finally:
            try:
                await consumer.stop()
            except Exception:
                pass
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)
