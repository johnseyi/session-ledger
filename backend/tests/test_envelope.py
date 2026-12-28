import copy

import pytest

from sessionledger.envelope import EnvelopeError, fingerprint, validate


def good(pub):
    return pub.quote()


@pytest.mark.parametrize("mutate,code", [
    (lambda e: e["payload"].update(bid=1.0855), "BAD_DECIMAL"),                # float, not decimal string
    (lambda e: e["payload"].update(ask="0"), "BAD_DECIMAL"),
    (lambda e: e.update(sent_at_utc="2026-11-23T12:00:00"), "BAD_TIME"),        # naive timestamp
    (lambda e: e.update(event_id="other:1"), "EVENT_ID"),
    (lambda e: e.update(schema_version=2), "SCHEMA_VERSION"),
    (lambda e: e.update(source="somebody"), "SOURCE"),
    (lambda e: e.update(account=None), "ACCOUNT_REQUIRED"),
    (lambda e: e["account"].update(trade_mode="REAL"), "NOT_DEMO"),
    (lambda e: e["account"].update(fingerprint="XYZ"), "BAD_FINGERPRINT"),
    (lambda e: e.pop("payload"), "MISSING_FIELD"),
])
def test_quote_rejections(pub, mutate, code):
    env = copy.deepcopy(good(pub))
    mutate(env)
    with pytest.raises(EnvelopeError) as ei:
        validate(env)
    assert ei.value.code == code


def test_heartbeat_must_declare_observe_mode(pub):
    hb = pub.heartbeat()
    hb["payload"]["mode"] = "trade"
    with pytest.raises(EnvelopeError) as ei:
        validate(hb)
    assert ei.value.code == "MODE"


def test_heartbeat_may_have_null_account(pub):
    assert validate(pub.heartbeat(account=None)).account is None


def test_fingerprint_is_stable_and_hides_login():
    fp = fingerprint("Server-1", 12345678)
    assert fp == fingerprint("SERVER-1", 12345678) and "12345678" not in fp and len(fp) == 32
