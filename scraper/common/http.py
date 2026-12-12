"""
レート制限付きHTTP取得ヘルパー。

出典：取得項目_共通内部フォーマット仕様_v1.md §1.1「マナー設計」
- リクエスト間隔は最低3秒、ランダムゆらぎを入れる
- User-Agent を明示、リトライは1回まで
- パース失敗時は該当フィールドをnullにして続行し、ログに残す（全体を止めない）

各フェッチャー（scraper/fetchers/*.py）はこのモジュール経由でのみHTTP取得を行う。
"""
from __future__ import annotations

import logging
import random
import socket
import threading
import time

from typing import Any
from urllib.parse import urljoin

import requests

logger = logging.getLogger("scraper.http")

MIN_INTERVAL_SEC = 3.0
JITTER_SEC = 2.0  # 3〜5秒程度のゆらぎ
USER_AGENT = "weekend3cards-personal-use-bot/1.0 (individual, non-commercial)"
MAX_RETRIES = 1
TIMEOUT_SEC = 15
MAX_REDIRECTS = 10   # 締切つきの取得で追うリダイレクトの上限

_last_request_at: float | None = None


def _wait_for_rate_limit() -> None:
    global _last_request_at
    if _last_request_at is not None:
        elapsed = time.monotonic() - _last_request_at
        wait_needed = MIN_INTERVAL_SEC - elapsed
        if wait_needed > 0:
            time.sleep(wait_needed)
    time.sleep(random.uniform(0, JITTER_SEC))


def _request(method: str, url: str, **kwargs) -> requests.Response | None:
    headers = kwargs.pop("headers", {})
    headers.setdefault("User-Agent", USER_AGENT)
    # deadline：time.monotonic() の締切（任意）。1回の試行に見込む最長の時間が残っていなければ、
    # 取り直しも含めて頼まない（呼び出し側の時間の上限を、http の取り直しで越えないため）
    deadline = kwargs.pop("deadline", None)

    global _last_status
    _last_status = None
    attempts = MAX_RETRIES + 1
    for attempt in range(1, attempts + 1):
        if deadline is not None and time.monotonic() + MIN_INTERVAL_SEC + JITTER_SEC + TIMEOUT_SEC > deadline:
            logger.warning("時間の上限に近いので頼みません (試行%d/%d) %s url=%s", attempt, attempts, method, url)
            return None
        _wait_for_rate_limit()
        global _last_request_at
        _last_request_at = time.monotonic()
        try:
            if deadline is None:
                resp = requests.request(method, url, headers=headers, timeout=TIMEOUT_SEC, **kwargs)
            else:
                # requests の timeout は接続と読み取りのそれぞれの上限で、通信全体の上限ではない。締切までに返らなければ
                # 待つのをやめる（呼び出し側の時間の分け方を守る）。ヘッダー待ちなら取り残した通信は自分の timeout で
                # 終わり、本文待ちなら接続を shutdown して読み取りを終わらせる（_request_by_deadline）
                resp = _request_by_deadline(method, url, headers, deadline, kwargs)
                if resp is None:
                    logger.warning("締切までに返らないので待つのをやめます %s url=%s", method, url)
                    return None
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            logger.warning("取得失敗 (試行%d/%d) %s url=%s error=%s", attempt, attempts, method, url, exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            _last_status = status
            if status == 429:
                # 取得元が「頼みすぎ」と言っている。すぐには取り直さない
                logger.error("取得元から頼みすぎの応答 (429)。取り直さずに諦めます %s url=%s", method, url)
                return None
    logger.error("取得を諦めました %s url=%s", method, url)
    return None


_last_status: int | None = None


def last_status() -> int | None:
    """直前の取得が失敗したときの HTTP の状態（429 など）。成功・通信の失敗・まだ頼んでいないなら None。"""
    return _last_status


def _abort(resp: requests.Response) -> None:
    """読み取り中のレスポンスの接続を断ち切る（読み取りのロックを取らない）。読み取り中の recv はすぐ終わる。"""
    raw = getattr(resp, "raw", None)
    # 接続オブジェクトのソケット（使い回す接続）と、本文の読み取り側が持つソケット（Connection: close の応答では
    # http.client がヘッダーの時点で接続オブジェクトの sock を None にし、本文の読み取り側だけが持つ）の両方
    socks = [getattr(getattr(raw, "_connection", None), "sock", None),
             getattr(getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None), "_sock", None)]
    for sock in socks:
        if not isinstance(sock, socket.socket):
            continue
        try:
            # SSLSocket.shutdown は TLS の状態を書き換えるので、素のソケットの shutdown を呼ぶ
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass


def _request_by_deadline(method: str, url: str, headers: dict, deadline: float,
                         kwargs: dict) -> requests.Response | None:
    """締切（time.monotonic()）までに通信全体が終わったレスポンス。終わらなければ None。

    requests の timeout は接続と読み取りのそれぞれの上限で、通信全体の上限ではない。そこで別のスレッドで頼む。
    - ヘッダー待ちで締切を迎えたら、待つのをやめて戻る（取り残した通信は自分の timeout で終わる）
    - 状態の行とヘッダーを受けたら、本文を待たずに状態を見る：429 などの失敗なら読み取り側が本文を読まずに閉じて、
      その状態のまま返す（raise_for_status で扱う）
    - 本文待ちで締切を迎えたら、接続のソケットを shutdown して読み取り中の recv を終わらせ、読み取り側が閉じて抜ける
    """
    head, done, abandoned = threading.Event(), threading.Event(), threading.Event()
    box: dict = {}

    def call() -> None:
        # レスポンスの後始末（close）はこのスレッドだけが行う。読み取り中の close は読み取りのロックを待つので、
        # 呼び出し側は締切で戻るだけにする
        try:
            # リダイレクトは requests に任せると中間の応答の本文を読み切ってから追う（allow_redirects=False でも、
            # 次の行き先を求めるために読む。その間は断ち切れない）。ここで1つずつ追い、中間の応答は、ヘッダーを受けた
            # 時点（response の hook）で本文を読まずに閉じる
            def on_response(r: requests.Response, **_: Any) -> requests.Response:
                box["resp"] = r
                if r.is_redirect:
                    r.close()
                return r

            hop_method, hop_url, hop_kwargs = method, url, dict(kwargs)
            hop_kwargs.pop("allow_redirects", None)
            # リダイレクトの応答の Set-Cookie を転送先に引き継ぐ（requests の自動リダイレクトと同じ。送る先は jar が
            # ドメインとパスで選ぶ）
            jar = requests.cookies.RequestsCookieJar()
            if hop_kwargs.get("cookies") is not None:
                requests.cookies.merge_cookies(jar, hop_kwargs["cookies"])
            hop_kwargs["cookies"] = jar
            for _ in range(MAX_REDIRECTS + 1):
                resp = requests.request(hop_method, hop_url, headers=headers, stream=True, allow_redirects=False,
                                        timeout=max(0.1, min(TIMEOUT_SEC, deadline - time.monotonic())),
                                        hooks={"response": on_response}, **hop_kwargs)
                box["resp"] = resp
                if not resp.is_redirect:
                    break
                resp.close()
                # 応答の Set-Cookie を jar に直接当てる（Max-Age=0 などの削除も効く。requests の自動リダイレクトと同じ）
                requests.cookies.extract_cookies_to_jar(jar, resp.request, resp.raw)
                if abandoned.is_set() or time.monotonic() > deadline:
                    abandoned.set()
                    return
                hop_url = urljoin(resp.url or hop_url, resp.headers["location"])
                hop_kwargs.pop("params", None)    # クエリは初回だけ。以降は Location の URL のまま
                if resp.status_code == 303 or (resp.status_code in (301, 302) and hop_method == "POST"):
                    hop_method = "GET"
                    hop_kwargs.pop("data", None)
                    hop_kwargs.pop("json", None)
            else:
                raise requests.TooManyRedirects(f"リダイレクトが {MAX_REDIRECTS} 回を越えました url={url}")
            if resp.status_code >= 400:
                resp.close()                  # 失敗の状態：本文を読まずに閉じる
                box["resp"] = resp
                head.set()
                return
            box["resp"] = resp
            head.set()
            if abandoned.is_set() or time.monotonic() > deadline:
                abandoned.set()               # ヘッダーが締切の後に届いた：本文を読まずに閉じる
                resp.close()
                return
            # 本文は少しずつ読み、締切を越えたら（少しずつ届き続けても）読むのをやめて閉じる。
            # 1回の読み取りも timeout（締切の残り以下）で終わる
            chunks: list[bytes] = []
            try:
                for chunk in resp.iter_content(64 * 1024):
                    if abandoned.is_set() or time.monotonic() > deadline:
                        abandoned.set()
                        break
                    chunks.append(chunk)
                else:
                    resp._content = b"".join(chunks)   # requests の .content に入れる
                    resp._content_consumed = True
            finally:
                if abandoned.is_set():
                    resp.close()
        except BaseException as exc:  # noqa: BLE001 — 呼び出し側のスレッドで投げ直す
            box["exc"] = exc
        finally:
            head.set()
            done.set()

    threading.Thread(target=call, name="http-deadline", daemon=True).start()
    if not head.wait(max(0.0, deadline - time.monotonic())):
        abandoned.set()
        # 読み取り側は「レスポンスを置く → abandoned を見る」、こちらは「abandoned を立てる → レスポンスを見る」の順。
        # 行き違いでレスポンスが置かれた後なら、読み取り側が本文を読み始めていても接続を断ち切る
        if "resp" in box:
            _abort(box["resp"])
        return None
    if "resp" not in box:
        raise box["exc"]
    resp = box["resp"]
    if resp.status_code >= 400:
        return resp                           # raise_for_status で扱う（429 は last_status に残る）
    if not done.wait(max(0.0, deadline - time.monotonic())):   # 残りの時間は、待つ直前に計り直す
        abandoned.set()
        _abort(resp)                          # 読み取り中の recv を断ち切る（読み取り側が気づいて閉じる）
        return None
    if "exc" in box:
        raise box["exc"]
    if abandoned.is_set():                    # 読み取り側が締切で読むのをやめた
        return None
    return resp


def get(url: str, **kwargs) -> requests.Response | None:
    """
    レート制限・UA明示・1回リトライ付きのGET。
    失敗時は None を返す（呼び出し側＝各フェッチャーが該当フィールドをnullにして続行する）。
    """
    return _request("GET", url, **kwargs)


def post(url: str, **kwargs) -> requests.Response | None:
    """
    GETと同じマナー（間隔・UA・リトライ）を守るPOST。
    netkeibaのレース検索（`?pid=race_search_detail`）のようにフォーム送信が要る経路で使う。
    """
    return _request("POST", url, **kwargs)
