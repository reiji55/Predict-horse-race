"""scraper.common.http：締切つきの取得は、通信全体が締切を越えない。429 は本文を待たずに扱う。"""
from __future__ import annotations

import threading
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


class _SlowBody(requests.Response):
    """状態の行とヘッダーはすぐ返り、本文は release が立つまで返らないレスポンス。"""

    def __init__(self, status: int, release: threading.Event) -> None:
        super().__init__()
        self.status_code = status
        self.release = release
        self.closed_early = False

        self.reading = threading.Lock()
        self.closed = threading.Event()

    @property
    def content(self):  # type: ignore[override]
        with self.reading:                    # urllib3 と同じく、読み取り中はロックを持つ
            self.release.wait(5)
            return b"body"

    def close(self) -> None:
        with self.reading:                    # 読み取り中の close は、読み終えるまで待つ
            self.closed_early = not self.release.is_set()
            self.closed.set()


def test_a_slow_response_is_abandoned_at_the_deadline(quick_manners, monkeypatch):
    """接続・読み取りのそれぞれの上限の内側で遅い通信でも、締切で（通信が終わる前に）待つのをやめる。"""
    release = threading.Event()
    monkeypatch.setattr(http.requests, "request", lambda *a, **k: (release.wait(5), None)[1])
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 0.5) is None
    assert not release.is_set()                               # 通信はまだ終わっていない
    release.set()


def test_a_slow_body_is_abandoned_at_the_deadline(quick_manners, monkeypatch):
    release = threading.Event()
    resp = _SlowBody(200, release)
    monkeypatch.setattr(http.requests, "request", lambda *a, **k: resp)
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 0.5) is None
    assert time.monotonic() - start < 1.0 and not release.is_set()   # 読み取り中の close を待たずに戻る
    release.set()
    assert resp.closed.wait(2)                # 読み終えたら読み取り側が閉じる


def test_429_is_seen_without_waiting_for_the_body(quick_manners, monkeypatch):
    """429 の状態の行を受けたら、本文が遅くても待たずに閉じ、429 を記録する（呼び出し側が取得を止める）。"""
    release = threading.Event()
    resp = _SlowBody(429, release)
    monkeypatch.setattr(http.requests, "request", lambda *a, **k: resp)
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 3) is None
    assert time.monotonic() - start < 1.0 and resp.closed_early
    assert http.last_status() == 429
    release.set()


def test_a_quick_response_is_returned(quick_manners, monkeypatch):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = b"ok"
    seen: dict = {}

    def quick(method, url, **kwargs):
        seen.update(kwargs)
        return resp
    monkeypatch.setattr(http.requests, "request", quick)
    assert http.get("https://example.invalid/", deadline=time.monotonic() + 5) is resp
    assert 0 < seen["timeout"] <= 0.3 and seen["stream"] is True
