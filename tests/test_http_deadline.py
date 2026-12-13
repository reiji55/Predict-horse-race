"""scraper.common.http：締切つきの取得は、通信全体が締切を越えない。429 は本文を待たずに扱う。"""
from __future__ import annotations

import io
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

    def iter_content(self, chunk_size=1):  # type: ignore[override]
        with self.reading:                    # urllib3 と同じく、読み取り中はロックを持つ
            self.release.wait(5)
            yield b"body"

    def close(self) -> None:
        with self.reading:                    # 読み取り中の close は、読み終えるまで待つ
            self.closed_early = not self.release.is_set()
            self.closed.set()


def test_a_slow_response_is_abandoned_at_the_deadline(quick_manners, monkeypatch):
    """接続・読み取りのそれぞれの上限の内側で遅い通信でも、締切で（通信が終わる前に）待つのをやめる。"""
    release, started, finished = threading.Event(), threading.Event(), threading.Event()

    def slow(*a, **k):
        started.set()
        release.wait(5)
        finished.set()
    monkeypatch.setattr(http.requests, "request", slow)
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 0.5) is None
    assert started.is_set() and not finished.is_set()        # 取得側はヘッダーを待っていて、まだ終わっていない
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
    resp.raw = io.BytesIO(b"ok")
    seen: dict = {}

    def quick(method, url, **kwargs):
        seen.update(kwargs)
        return resp
    monkeypatch.setattr(http.requests, "request", quick)
    assert http.get("https://example.invalid/", deadline=time.monotonic() + 5) is resp
    assert resp.content == b"ok" and resp.text == "ok"
    assert 0 < seen["timeout"] <= 0.3 and seen["stream"] is True


class _Trickle(requests.Response):
    """本文を 0.05 秒ごとに少しずつ、いつまでも送り続けるレスポンス（読み取りの timeout には当たらない）。"""

    def __init__(self) -> None:
        super().__init__()
        self.status_code = 200
        self.closed = threading.Event()
        self.stopped = threading.Event()

    def iter_content(self, chunk_size=1):  # type: ignore[override]
        try:
            while not self.closed.is_set():
                time.sleep(0.05)
                yield b"x"
        finally:
            self.stopped.set()

    def close(self) -> None:
        self.closed.set()


def test_a_trickling_body_stops_and_closes_at_the_deadline(quick_manners, monkeypatch):
    """少しずつ届き続ける本文でも、締切を越えたら読み取り側が読むのをやめて閉じる（接続とスレッドを残さない）。"""
    resp = _Trickle()
    monkeypatch.setattr(http.requests, "request", lambda *a, **k: resp)
    start = time.monotonic()
    assert http.get("https://example.invalid/", deadline=start + 0.4) is None
    assert time.monotonic() - start < 0.8
    assert resp.stopped.wait(1) and resp.closed.is_set()      # 読み取りをやめて閉じた（スレッドも終わる）


@pytest.mark.parametrize("extra", [b"", b"Connection: close\r\n"], ids=["keep-alive", "connection-close"])
def test_a_real_trickling_connection_is_cut_at_the_deadline(quick_manners, extra):
    """本物の接続（urllib3）で、ヘッダーの後に本文を 50ms ごとに1バイト送り続ける。締切で戻り、接続も断ち切られる。
    Connection: close の応答では、ソケットは本文の読み取り側だけが持つ。"""
    import socket as _socket

    server = _socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    cut = threading.Event()

    def serve() -> None:
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n" + extra + b"\r\n")
        try:
            for _ in range(200):
                time.sleep(0.05)
                conn.sendall(b"x")
        except OSError:
            cut.set()                                     # 相手（取得側）が接続を断ち切った
        finally:
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    start = time.monotonic()
    assert http.get(f"http://127.0.0.1:{server.getsockname()[1]}/", deadline=start + 0.5) is None
    assert time.monotonic() - start < 1.0
    assert cut.wait(2)
    deadline_threads = [th for th in threading.enumerate() if th.name == "http-deadline"]
    for th in deadline_threads:
        th.join(1)
    assert not any(th.is_alive() for th in deadline_threads)
    server.close()


def test_headers_after_the_deadline_are_closed_without_reading_the_body(quick_manners, monkeypatch):
    """ヘッダーが締切の後に届いた。呼び出し側はもう戻っている。読み取り側は本文を読まずに閉じる。"""
    release = threading.Event()
    resp = _Trickle()
    read = threading.Event()
    original = resp.iter_content

    def iter_content(chunk_size=1):
        read.set()
        return original(chunk_size)
    resp.iter_content = iter_content  # type: ignore[method-assign]

    called = threading.Event()

    def late(*a, **k):
        called.set()
        release.wait(5)
        return resp
    monkeypatch.setattr(http.requests, "request", late)
    assert http.get("https://example.invalid/", deadline=time.monotonic() + 0.5) is None
    assert called.is_set()
    release.set()                                             # 締切の後にヘッダーが届く
    assert resp.closed.wait(1) and not read.is_set()


def _serve(responses, seen=None, headers=None):
    """127.0.0.1 で、接続ごとに responses の関数を順に1つずつ使って答える。関数は接続を受け取る。
    seen には、受けた要求のパスとクエリを順に入れる。答えは接続ごとのスレッドで返す（前の接続へ書き続けていても、
    次の接続をすぐ受ける。実際のサーバーと同じで、待たされた時間がクライアント側の結果に混ざらない）。"""
    seen = [] if seen is None else seen
    headers = [] if headers is None else headers
    import socket as _socket

    server = _socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)

    def reply(answer, conn) -> None:
        try:
            answer(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def run() -> None:
        for answer in responses:
            conn, _ = server.accept()
            request = conn.recv(65536).decode("latin-1")
            seen.append(request.split("\r\n", 1)[0].split(" ")[1])
            headers.append(request)
            threading.Thread(target=reply, args=(answer, conn), daemon=True).start()
        server.close()
    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{server.getsockname()[1]}"


def test_a_redirect_with_a_trickling_body_is_not_read(quick_manners):
    """302 の本文が少しずつ届き続けても、本文を読まずに Location を追う（中間の応答は閉じる）。"""
    trickling = threading.Event()

    def redirect(conn) -> None:
        conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: /final?page=2&limit=20\r\nContent-Length: 100000\r\n\r\n")
        for _ in range(200):
            time.sleep(0.05)
            conn.sendall(b"x")
            trickling.set()

    def final(conn) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    seen: list = []
    base = _serve([redirect, final], seen)
    start = time.monotonic()
    resp = http.get(base + "/start", params={"page": 1, "limit": 100}, deadline=start + 0.8)
    assert resp is not None and resp.text == "ok"
    assert seen == ["/start?page=1&limit=100", "/final?page=2&limit=20"]   # 元のクエリは転送先に付けない
    assert time.monotonic() - start < 0.8


def test_a_cookie_set_by_a_redirect_is_sent_to_the_target(quick_manners):
    """リダイレクトの応答の Set-Cookie を、転送先への要求に付ける（requests の自動リダイレクトと同じ）。"""
    received: list = []

    def redirect(conn) -> None:
        conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: /final\r\nSet-Cookie: s=abc; Path=/\r\n"
                     b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def final(conn) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    base = _serve([redirect, final], headers=received)
    resp = http.get(base + "/start", deadline=time.monotonic() + 2)
    assert resp is not None and resp.text == "ok"
    assert "cookie: s=abc" not in received[0].lower() and "cookie: s=abc" in received[1].lower()


def test_a_cookie_deleted_by_a_later_redirect_is_not_sent(quick_manners):
    """/start が付けた Cookie を、次の /clear が Max-Age=0 で消す。/final には送らない（requests と同じ）。"""
    received: list = []

    def start(conn) -> None:
        conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: /clear\r\nSet-Cookie: s=abc; Path=/\r\n"
                     b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def clear(conn) -> None:
        conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: /final\r\nSet-Cookie: s=; Path=/; Max-Age=0\r\n"
                     b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def final(conn) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    base = _serve([start, clear, final], headers=received)
    resp = http.get(base + "/start", deadline=time.monotonic() + 2)
    assert resp is not None and resp.text == "ok"
    assert "cookie: s=abc" in received[1].lower() and "cookie:" not in received[2].lower()
