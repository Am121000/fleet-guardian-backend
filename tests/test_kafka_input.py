import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.kafka_input import build_kwargs, decode, validate_config

BASE = {"bootstrap": "b:9093", "topic": "t", "group": "g", "protocol": "SASL_SSL", "mechanism": "SCRAM-SHA-512",
        "username": "u", "password": "p", "ca_file": "", "client_cert": "", "client_key": ""}


def test_decode_object_array_and_double_encoded():
    assert decode(b'{"deviceId":"a"}') == [{"deviceId": "a"}]
    assert decode('[{"deviceId":"a"},{"deviceId":"b"}]') == [{"deviceId": "a"}, {"deviceId": "b"}]
    assert decode('"{\\"deviceId\\": \\"a\\"}"') == [{"deviceId": "a"}]
    with pytest.raises(ValueError):
        decode(b"not json")


def test_config_validation():
    with pytest.raises(RuntimeError):
        validate_config({**BASE, "bootstrap": ""})
    with pytest.raises(RuntimeError):
        validate_config({**BASE, "password": ""})
    validate_config({**BASE, "protocol": "SSL", "username": "", "password": ""})  # mTLS needs no SASL creds


def test_build_kwargs_sasl_and_plaintext():
    kw = build_kwargs(BASE)
    assert kw["sasl_mechanism"] == "SCRAM-SHA-512" and kw["security_protocol"] == "SASL_SSL" and "ssl_context" in kw
    kw = build_kwargs({**BASE, "protocol": "PLAINTEXT", "username": "", "password": ""})
    assert "ssl_context" not in kw and "sasl_mechanism" not in kw


def test_missing_settings_are_reported_not_swallowed():
    import asyncio
    from app.kafka_input import run_consumer
    status = {}
    asyncio.run(run_consumer({"bootstrap": "", "topic": "", "protocol": "SASL_PLAINTEXT"}, lambda e: None, status))
    assert status["connected"] is False and "KAFKA_BOOTSTRAP" in status["error"]


def test_default_consumer_group_uses_the_condense_username_prefix(monkeypatch):
    from app.config import Settings
    monkeypatch.delenv("KAFKA_GROUP", raising=False)
    monkeypatch.setenv("KAFKA_USERNAME", "sales-ocean")
    assert Settings().kafka["group"] == "sales-ocean_fleet-guardian"
    monkeypatch.setenv("KAFKA_GROUP", "custom_group")
    assert Settings().kafka["group"] == "custom_group"
    monkeypatch.delenv("KAFKA_GROUP")
    monkeypatch.delenv("KAFKA_USERNAME")
    assert Settings().kafka["group"] == "fleet-guardian"
