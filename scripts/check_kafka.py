"""Verify Condense Kafka access before running the app.

    cd backend && set -a && . ../.env && set +a && .venv/bin/python scripts/check_kafka.py

Connects with the KAFKA_* env vars, lists topic partitions, reads up to 5 recent messages and shows whether each
one passes the app's telemetry validation. Exits non-zero on any failure.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Settings
from app.engine import ValidationError, normalize
from app.kafka_input import build_kwargs, decode


async def main() -> int:
    cfg = Settings().kafka
    try:
        kw = build_kwargs(cfg)
    except Exception as exc:
        print("CONFIG ERROR:", exc)
        return 2
    from aiokafka import AIOKafkaConsumer

    c = AIOKafkaConsumer(group_id=cfg["group"] + "-check", enable_auto_commit=False, **kw)
    try:
        await asyncio.wait_for(c.start(), 20)
    except Exception as exc:
        print("CONNECT FAILED: %s: %s" % (type(exc).__name__, exc))
        print("Check bootstrap address, security protocol, SASL mechanism, username/password and CA file.")
        return 3
    try:
        parts = c.partitions_for_topic(cfg["topic"])
        if not parts:
            print("Connected, but topic %r not found or not authorised (check ACLs)." % cfg["topic"])
            topics = sorted(await c.topics())
            print("Visible topics:", topics[:30])
            return 4
        print("Connected. Topic %r has partitions %s" % (cfg["topic"], sorted(parts)))
        from aiokafka import TopicPartition
        tps = [TopicPartition(cfg["topic"], p) for p in parts]
        c.assign(tps)
        ends = await c.end_offsets(tps)
        for tp in tps:
            c.seek(tp, max(0, ends[tp] - 2))
        shown = 0
        try:
            while shown < 5:
                batch = await asyncio.wait_for(c.getmany(timeout_ms=3000, max_records=5), 8)
                msgs = [m for ms in batch.values() for m in ms]
                if not msgs:
                    break
                for m in msgs:
                    try:
                        for ev in decode(m.value):
                            normalize(ev)
                        print("  OK  offset=%s %s" % (m.offset, m.value[:140]))
                    except (ValidationError, ValueError) as exc:
                        print("  BAD offset=%s (%s) %s" % (m.offset, exc, m.value[:140]))
                    shown += 1
        except asyncio.TimeoutError:
            pass
        if shown == 0:
            print("No recent messages. Is the Data Simulator deployed and publishing to this topic?")
            return 5
        return 0
    finally:
        await c.stop()


sys.exit(asyncio.run(main()))
