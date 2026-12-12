"""scraper.common.http：締切つきの取得は、通信全体が締切を越えない。"""
from __future__ import annotations

import time

import pytest
import requests

from scraper.common import http


@pytest.fixture
def quick_manners(monkeypatch):
    monkeypatch.setattr(http, "_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(http, "MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(http, "JITTER_SEC", 0.0)
    monkeypatch.setattr(http, "TIMEOUT_SEC", 0.3)


def test_a_slow_response_is_abandoned_at_the_deadline(quick_manners, monkeypatch):
    """接続・読み取りのそれぞれの上限の内側で遅い通信でも、締切で待つのをやめる。"""
    monkeypatch.setattr(http.requests, "request", lambda *a, **k: time.sleep(0.8))
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 0.5) is None
    assert time.monotonic() - start < 1.0


def test_a_quick_response_is_returned(quick_manners, monkeypatch):
    resp = requests.Response()
    resp.status_code = 200
    seen: dict = {}

    def quick(method, url, **kwargs):
        seen.update(kwargs)
        return resp
    monkeypatch.setattr(http.requests, "request", quick)
    assert http.get("https://example.invalid/", deadline=time.monotonic() + 5) is resp
    assert seen["timeout"] == 0.3
