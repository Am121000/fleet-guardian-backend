"""Verify that critical alerts are reaching the Condense alerts topic.

    cd backend && set -a && . ../.env && set +a && .venv/bin/python scripts/check_alerts_topic.py

1. Start the app with ALERTS_TOPIC set (and the KAFKA_* variables), then trigger an alert:
       curl -X POST localhost:8000/api/alerts/test
2. Run this script. It reads the last few messages on ALERTS_TOPIC and prints them. Exit code 0 = at least one alert found.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Settings
from app.kafka_input import build_kwargs


async def main() -> int:
    s = Settings()
    if not s.alerts_topic:
        print("ALERTS_TOPIC is not set.")
        return 2
    cfg = {**s.kafka, "topic": s.alerts_topic}
    try:
        kw = build_kwargs(cfg)
    except Exception as exc:
        print("CONFIG ERROR:", exc)
        return 2
    from aiokafka import AIOKafkaConsumer, TopicPartition

    c = AIOKafkaConsumer(group_id=s.kafka["group"] + "-alerts-check", enable_auto_commit=False, **kw)
    try:
        await asyncio.wait_for(c.start(), 20)
    except Exception as exc:
        print("CONNECT FAILED: %s: %s" % (type(exc).__name__, exc))
        return 3
    try:
        parts = c.partitions_for_topic(s.alerts_topic)
        if not parts:
            print("Topic %r not found or not authorised. Topics must be created in Condense first." % s.alerts_topic)
            return 4
        tps = [TopicPartition(s.alerts_topic, p) for p in parts]
        c.assign(tps)
        ends = await c.end_offsets(tps)
        for tp in tps:
            c.seek(tp, max(0, ends[tp] - 5))
        found = 0
        batch = await c.getmany(timeout_ms=4000, max_records=20)
        for msgs in batch.values():
            for m in msgs:
                try:
                    a = json.loads(m.value)
                    print("  %s  %s  %s  %s" % (a.get("timestamp"), a.get("deviceId"), a.get("severity"), a.get("message")))
                    found += 1
                except ValueError:
                    print("  (not JSON) offset=%s" % m.offset)
        if not found:
            print("No alerts on %r yet. Run: curl -X POST localhost:8000/api/alerts/test" % s.alerts_topic)
            return 5
        return 0
    finally:
        await c.stop()


sys.exit(asyncio.run(main()))
