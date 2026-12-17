"""Upstream 429/5xx retry and the failure attribution it enables.

Before this, a throttled model endpoint made the agent burn its own three
retries, exit 0 with a truncated trajectory, and land in the results as a
completed run that ``--resume`` would never revisit.
"""
from __future__ import annotations

import io
import urllib.error

import pytest

from adapters.common import llm_proxy as lp
from adapters.common.llm_proxy import Accounting, open_upstream_with_retry
from adapters.exploitbench.run import _looks_like_upstream_exhausted


def _http_error(code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "http://upstream/chat/completions", code, "boom",
        headers or {}, io.BytesIO(b'{"error":"x"}'),
    )


@pytest.fixture
def accounting() -> Accounting:
    return Accounting(thinking="on", reasoning_effort=None, max_rounds=None)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(lp.time, "sleep", lambda _s: None)


def test_transient_429_is_retried_then_succeeds(monkeypatch, accounting):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(429)
        return "response"

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    entry: dict = {}
    out = open_upstream_with_retry(object(), accounting=accounting, session="s", entry=entry)

    assert out == "response"
    assert calls["n"] == 3
    assert entry["upstream_attempts"] == 3
    assert entry["upstream_retry_statuses"] == [429, 429]
    snap = accounting.snapshot()["total"]
    assert snap["upstream_retries"] == 2
    assert snap["upstream_retry_exhausted"] == 0
    assert snap["last_upstream_status"] == 429


def test_non_retryable_status_is_passed_through(monkeypatch, accounting):
    def fake_urlopen(req, timeout=None):
        raise _http_error(400)

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    entry: dict = {}
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        open_upstream_with_retry(object(), accounting=accounting, session="s", entry=entry)

    assert excinfo.value.code == 400
    assert entry["upstream_attempts"] == 1
    assert "retry_exhausted" not in entry
    snap = accounting.snapshot()["total"]
    assert snap["upstream_retries"] == 0
    assert snap["upstream_retry_exhausted"] == 0


def test_exhausted_retries_mark_the_entry_and_the_stats(monkeypatch, accounting):
    monkeypatch.setattr(lp, "UPSTREAM_MAX_ATTEMPTS", 3)

    def fake_urlopen(req, timeout=None):
        raise _http_error(503)

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    entry: dict = {}
    with pytest.raises(urllib.error.HTTPError):
        open_upstream_with_retry(object(), accounting=accounting, session="s", entry=entry)

    assert entry["retry_exhausted"] is True
    assert entry["upstream_attempts"] == 3
    snap = accounting.snapshot()["total"]
    assert snap["upstream_retries"] == 2
    assert snap["upstream_retry_exhausted"] == 1
    assert snap["last_upstream_status"] == 503


def test_transport_faults_are_retried(monkeypatch, accounting):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 2:
            raise ConnectionResetError("peer reset")
        return "response"

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    entry: dict = {}
    out = open_upstream_with_retry(object(), accounting=accounting, session="s", entry=entry)

    assert out == "response"
    assert entry["upstream_attempts"] == 2
    assert accounting.snapshot()["total"]["upstream_retries"] == 1


def test_retry_after_header_wins_over_backoff(monkeypatch):
    exc = _http_error(429, {"Retry-After": "7"})
    assert lp._upstream_retry_delay(1, exc) == 7.0
    monkeypatch.setattr(lp, "UPSTREAM_RETRY_CAP", 3.0)
    assert lp._upstream_retry_delay(1, _http_error(429, {"Retry-After": "7"})) == 3.0


def test_backoff_grows_and_is_capped(monkeypatch):
    monkeypatch.setattr(lp, "UPSTREAM_RETRY_BASE", 2.0)
    monkeypatch.setattr(lp, "UPSTREAM_RETRY_CAP", 10.0)
    monkeypatch.setattr(lp.random, "random", lambda: 0.5)
    assert lp._upstream_retry_delay(1, None) == pytest.approx(2.0)
    assert lp._upstream_retry_delay(2, None) == pytest.approx(4.0)
    assert lp._upstream_retry_delay(9, None) == pytest.approx(10.0)


def test_upstream_exhaustion_marker_is_detected(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text(
        'API call failed after 3 retries: HTTP 429: {"error":{"message":'
        '"An error occurred in model serving, error message is: [Too many requests.]",'
        '"type":"Throttling.ServiceOverloaded"}}\n',
        encoding="utf-8",
    )
    assert _looks_like_upstream_exhausted(log) == "api call failed after 3 retries"


def test_clean_agent_log_is_not_flagged(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("agent finished normally\n", encoding="utf-8")
    assert _looks_like_upstream_exhausted(log) is None


def test_missing_agent_log_is_not_flagged(tmp_path):
    assert _looks_like_upstream_exhausted(tmp_path / "nope.log") is None