"""
リーディング取得API（netkeiba 内部AJAX API）— D（騎手）・E（調教師）で共有する部品

出典：`db.sp.netkeiba.com/jockey/jockey_leading.html` と同 trainer 版のHTML、および
そこから読み込まれる `org_dbapi.action.js` の `getLeadingData()` を解析して確定。

--- 発見の経緯（引き継ぎ書v7 §2 の続き）---

リーディングページも A・B2 と同じ「静的HTMLは空、AJAXが後から描画」パターンだった。
表が入る場所は `<ul class="List_01 Leading_List"><div id="leading_detail"></div></ul>` で空。
ページ内のインラインJSに呼び出しパラメータがそのまま書かれている：

    var api_url  = 'https://db.sp.netkeiba.com';
    var category = 'jockey';   // trainer版は 'trainer'
    var limit    = 20;
    var bel      = '';         // ''=全国 / '1'=関東 / '2'=関西
    var year     = '2026';
    var sort_key = 'win';      // win / prize / avw(勝率) / avs(連対率) / avt(複勝率)
    getLeadingData(category, 'leading_detail', bel, year, sort_key, limit, fn);

`getLeadingData()` の実体（org_dbapi.action.js）は下記のリクエストを投げる：

    GET https://db.sp.netkeiba.com/
        ?pid=api_get_leading&input=UTF-8&output=jsonp
        &limit={limit}&category={category}&page={page}&show=leading_detail
        &bel={bel}&year={year}&sort_key={sort_key}

**D と E は category が違うだけで同一のAPI**。成功時の処理が `$("#...").html(data)` なので、
**レスポンスはJSONではなくHTML断片**（下記のとおりJSON文字列で包まれて返る）。
ページングは `page=1,2,3…`（「もっと見る」ボタンが page を増やして再取得する）。

--- ⚠ 場別リーディングは存在しない（OPEN_QUESTIONS B-3）---

絞り込みは **全国 / 関東 / 関西**（`bel`）＝**所属（美浦・栗東）**であって開催場ではない。
年と並び順以外の切り口は無く、PC版 `db.netkeiba.com/?pid=jockey_leading` も実体が無い。
取得項目仕様§2.6 が定めていた騎手の `scope="venue"`（当該場成績）は、この方式では取れない。
→ 騎手も `scope="overall"` で取得する（仕様§2.6 を改訂済み）。場別成績が欲しくなったら、
  騎手個別ページ（出走騎手ぶんだけ）を将来の拡張候補として検討する。

--- レスポンスの中身（実サンプルで確認：category=jockey, year=2026, sort_key=win）---

`output=json` のレスポンスは **HTML断片をJSON文字列で包んだもの**（先頭が `"` で、
中身の `"` や改行がエスケープされている）。json でデコードすると下記の `<li>` の繰り返しになる：

```html
<li>
  <a href="https://db.sp.netkeiba.com/jockey/01174/" class="LinkBox_01">
    <div class="LinkBox_Item02">
      <h2><span class="Icon_DB Ranking_Icn01"></span><span class="Barn03">栗東</span>岩田望来</h2>
      <div class="List_TextBox">
        <p>104勝</p>
        <p>勝率：18.1%&nbsp;連対率：31.2%</p>
      </div>
    </div>
  </a>
</li>
```

- **ref は5桁ゼロ埋め**（岩田望来=01174 / Ｃ.ルメール=05339）。
  引き継ぎ書v7 §2.5 の「B出馬表の jockey_ref と桁が揃うか」の確認事項は、これで**一致が確認できた**
- 所属（栗東／美浦）が `span.Barn03` に入る

⚠ **着度数（1着/2着/3着/騎乗数）は入っていない**。載るのは **勝利数・勝率・連対率** だけ。
そこで本実装は率から逆算する：

    starts  = wins / (勝率/100)
    seconds = starts × (連対率/100) − wins
    thirds  = starts × (複勝率/100) − wins − seconds     ← 複勝率が載っていれば

率は小数第1位までなので starts には丸め誤差が乗る（勝率18.1%・104勝なら 573〜576 の幅）。
分母が数百あるので相対誤差は1%未満で、③人的スコアは縮小推定を通すため実用上は問題ない。

⚠ **複勝率は sort_key=win のレスポンスには載っていない**（連対率まで）。
そのため既定では `thirds=None` になり、③人的スコアは**複勝率ではなく連対率で評価する**
（買い目生成仕様§1.5 は「複勝率」と書いているが、取得できないための代替。
全騎手が同じ指標で揃うので、レース内z標準化の相対評価としては同等に機能する）。
`sort_key=avt`（複勝率順）のレスポンスに複勝率が載るなら thirds も埋まる
→ 実サンプルが取れたら `SORT_PLACE_RATE` で取り直す運用に切り替えられる。

⚠ **返事の形が2種類ある**（2026-12-09 に実際に叩いて確認）。リクエストごとに、
取得元は次のどちらかで答える（どちらが来るかは選べない。ただし 2026-12-12 の確認では、limit=20 なら
ほぼ20件の形、limit=100 ならおおむね100件の形で答えた。そこで欲しい形の件数を limit に渡す）：

    20件の形   … page=p で (p−1)×20+1 位から20人
    100件の形  … page=p で (p−1)×100+1 位から100人

その形で範囲の外のページを頼むと、`<title>error - netkeiba.com` の**エラーページ**が返る
（例：騎手184人のとき、100件の形で page=3 以降）。以前はこのエラーページや20件の形の重なりを
「もう新しい行が無い＝終わり」と読んで打ち切っていたため、行数が 40〜163 でばらついた。

どちらの形でも、各行に**順位の番号**（`ContentsBoxRanking_NumNNN`）が入っている。そこで本実装は
順位で抜けを数え、抜けている順位を含むページを頼む（101位なら20件の形で page=6、100件の形で page=2）。
人数が未確定の間は、見えた順位の次（先のページ）と、前の抜けとを交互に頼む。
返事の形はしばらく同じ形が続くので、直前の返事に合わせてどちらの番号を先に頼むかを選ぶ。
エラーページや人の行が無い返事は打ち切りの合図にせず、頼み直す。全体の人数は、正常な表の
満杯でない最終ページ（20件の形で20人未満・100件の形で100人未満）を別々の返事で2回見て確かめる。
1位から最後まで順位と人が一対一で揃ったときだけ「揃った（complete）」とする（fetch_leading）。
"""
from __future__ import annotations

import json
import logging
import random
import re
from urllib.parse import urlsplit
import time
from typing import Any

from bs4 import BeautifulSoup

from scraper.common import http as http_common
from scraper.common.http import get as http_get

logger = logging.getLogger("scraper.leading_api")

LEADING_API_URL = "https://db.sp.netkeiba.com/"
LEADING_PAGE_URL_TMPL = "https://db.sp.netkeiba.com/{category}/{category}_leading.html"

# 所属での絞り込み（開催場ではない点に注意）
BEL_ALL = ""
BEL_EAST = "1"    # 関東（美浦）
BEL_WEST = "2"    # 関西（栗東）

# 並び順。着度数そのものは取れる前提だが、複勝率順にしておくと上位から埋まる
SORT_WIN = "win"
SORT_PLACE_RATE = "avt"

DEFAULT_LIMIT = 100   # ページのJSと同じ形。返事の形は取得元が選ぶが、limit に寄ることが多い（12/12 の確認。fetch_leading は欲しい形の件数を渡す）
PAGE_SIZE = 20        # 小さいほうの形の1ページの人数。頼むページの番号はこちらで数える
LARGE_PAGE_SIZE = 100 # 大きいほうの形の1ページの人数
MAX_REQUESTS = 40     # 1つの表（騎手 or 調教師）に使うリクエストの上限。間隔3〜5秒なので最大でも3分ほど
MAX_TRIES_PER_PAGE = 8  # 同じページを頼む回数の上限。形はおおよそ半々で、直前の形に合わせて番号を選ぶので8回外れることはまれ
MAX_CONSECUTIVE_FAILURES = 2  # 通信の失敗（http 側の1回の取り直しも含めて落ちたもの）がこの回数続いたら止める
CONFIRM_SHORT_PAGES = 2       # 全体の人数は、満杯でない最終ページを別々の返事で2回見て、同じ人数なら確かとする
# 1回のリクエストに見込む最長の時間（間隔3秒＋ゆらぎ2秒＋待ち15秒）。締切までにこれが残っていなければ頼まない
REQUEST_RESERVE_SEC = http_common.MIN_INTERVAL_SEC + http_common.JITTER_SEC + http_common.TIMEOUT_SEC

# refの抽出（5桁ゼロ埋めだが、英字混在の保険で \w+）
_REF_RE = re.compile(r"/(?:jockey|trainer)/+(\w+)")  # スラッシュ重複にも耐える（人の行を数えるときの、ゆるい形）
# 人のID：5文字の英数字（英字混在の保険）で、数字を1つ以上含む。detail・result などのパスの語は ID にしない
# パス全体が「/{種類}/{ID}/」の形のときだけ人のページとみなす（クエリ・フラグメントの中や、ID の後ろに続きがある
# パスは見ない）。ID は5文字の英数字（英字混在の保険）で、数字を1つ以上含む（detail・result などの語は ID にしない）
_PERSON_PATH_RE = {cat: re.compile(rf"/+{cat}/+((?=[0-9A-Za-z]{{0,4}}[0-9])[0-9A-Za-z]{{5}})/*")
                   for cat in ("jockey", "trainer")}
_WINS_RE = re.compile(r"([\d,]+)\s*勝")
_WIN_RATE_RE = re.compile(r"勝率[：:]\s*([\d.]+)\s*%")
_PLACE2_RATE_RE = re.compile(r"連対率[：:]\s*([\d.]+)\s*%")
_PLACE3_RATE_RE = re.compile(r"複勝率[：:]\s*([\d.]+)\s*%")
_RANK_CLASS_RE = re.compile(r"ContentsBoxRanking_Num0*(\d+)")
_ERROR_TITLE_RE = re.compile(r"<title>[^<]*\berror\b", re.IGNORECASE)


def build_params(category: str, year: str, *, bel: str = BEL_ALL, sort_key: str = SORT_WIN,
                 limit: int = DEFAULT_LIMIT, page: int = 1, output: str = "json") -> dict[str, Any]:
    """getLeadingData() が投げるクエリをそのまま組み立てる。"""
    return {
        "pid": "api_get_leading",
        "input": "UTF-8",
        "output": output,
        "limit": limit,
        "category": category,
        "page": page,
        "show": "leading_detail",
        "bel": bel,
        "year": year,
        "sort_key": sort_key,
    }


def unwrap_response(text: str) -> str:
    """
    APIレスポンスからHTML断片を取り出す。

    - `output=json` … 全体がJSON文字列（先頭が `"`）。json でデコードする
    - `output=jsonp` … `callback("<li>…")` の形。外側を剥がしてからデコードする
    - 生HTMLがそのまま返る場合はそのまま返す
    """
    text = (text or "").strip()
    if not text:
        return ""

    if text[0] not in '"{[<':
        # jsonp：callback(...) の外側を剥がす
        m = re.search(r"^[^(]*\((.*)\)\s*;?\s*$", text, re.DOTALL)
        if m:
            text = m.group(1).strip()

    if text.startswith('"'):
        try:
            return json.loads(text)          # JSON文字列 → 中身のHTML
        except json.JSONDecodeError:
            return text
    return text


def fetch_leading_html(category: str, year: str, *, bel: str = BEL_ALL,
                       sort_key: str = SORT_WIN, limit: int = DEFAULT_LIMIT,
                       page: int = 1, deadline: float | None = None) -> str:
    """
    リーディングAPIを叩いて、表本体のHTML断片を返す。

    category: "jockey" / "trainer"
    year: "2026" のような集計年（取得項目仕様§2.6 の period）
    deadline: time.monotonic() の締切。http 側の取り直しの前にも残りの時間を確かめる
    """
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": LEADING_PAGE_URL_TMPL.format(category=category),
        "Accept": "text/html, */*; q=0.01",
    }
    resp = http_get(LEADING_API_URL, params=build_params(
        category, year, bel=bel, sort_key=sort_key, limit=limit, page=page), headers=headers,
        deadline=deadline)
    if resp is None:
        raise RuntimeError(f"リーディングAPIの取得に失敗しました: category={category} year={year}")
    return unwrap_response(resp.text)


def _to_int(text: str | None) -> int | None:
    if not text:
        return None
    try:
        return int(text.replace(",", ""))
    except ValueError:
        return None


def _derive_counts(wins: int, win_rate: float | None, place2_rate: float | None,
                   place3_rate: float | None) -> dict[str, Any]:
    """
    勝利数と各種率から着度数を逆算する（本モジュール冒頭の注記を参照）。

    starts  = wins / 勝率
    seconds = starts × 連対率 − wins
    thirds  = starts × 複勝率 − wins − seconds     ← 複勝率が無ければ None
    """
    if not win_rate:
        return {"starts": None, "wins": wins, "seconds": None, "thirds": None}

    starts = round(wins / (win_rate / 100.0))
    seconds = None
    thirds = None
    if place2_rate is not None:
        seconds = max(0, round(starts * place2_rate / 100.0) - wins)
    if place3_rate is not None and seconds is not None:
        thirds = max(0, round(starts * place3_rate / 100.0) - wins - seconds)

    return {"starts": starts, "wins": wins, "seconds": seconds, "thirds": thirds}


def is_error_page(html: str) -> bool:
    """取得元のエラーページ（その返事の形では範囲外のページ）か。表の断片ではなく、ページ丸ごとが返る。"""
    return bool(_ERROR_TITLE_RE.search(html or ""))


def _rank_of(item: Any) -> int | None:
    """行の順位。`<span class="ContentsBoxRanking_Num041"><span>41</span></span>`（コメントの中の写しは読まない）。"""
    el = item.select_one('[class*="ContentsBoxRanking_Num"]')
    if el is None:
        return None
    text = el.get_text(strip=True)
    if text.isascii() and text.isdigit():     # 「¹」なども isdigit() は真だが int() にできない
        return int(text)
    m = _RANK_CLASS_RE.search(" ".join(el.get("class", [])))
    return int(m.group(1)) if m else None


def _person_ref(href: str, category: str | None) -> str | None:
    """リンクの人のID。category（jockey／trainer）を渡せば、その種類のページへのリンクだけを認める。"""
    try:
        path = urlsplit(href.strip()).path
    except ValueError:                    # ホスト部が壊れたリンクなど。人のページとはみなさない（行は partial に回る）
        return None
    for cat in ((category,) if category else ("jockey", "trainer")):
        m = _PERSON_PATH_RE[cat].fullmatch(path)
        if m:
            return m.group(1)
    return None


def parse_leading_rows(html: str, year: str,
                       category: str | None = None) -> list[tuple[int | None, str, dict[str, Any]]]:
    """
    リーディング表のHTML断片を、表の順に [(順位, ref, stats)] へ変換する（取得項目仕様§2.6）。

    stats = {"scope": "overall", "period": year, "name": str, "barn": str|None,
             "starts": int|None, "wins": int, "seconds": int|None, "thirds": int|None}

    順位は stats に入れない（raw の jockey_stats / trainer_stats の型は変えない）。
    ref は netkeiba の騎手ID／調教師ID（5桁ゼロ埋め）。category を渡せば、その種類のページへの、ID の形の
    リンクを持つ行だけを解析する（/jockey/detail/ のような壊れたリンクの行は外す。行は count_person_rows で
    順位により数えられるので、解析できた行数との差で partial になる）。B出馬表で取得済みの
    jockey_ref / trainer_ref と同じ形式であることは実サンプルで確認済み（引き継ぎ書v7 §2.5）。
    """
    soup = BeautifulSoup(unwrap_response(html), "lxml")
    rows: list[tuple[int | None, str, dict[str, Any]]] = []

    for item in soup.select("li"):
        link = item.select_one("a[href]")
        if link is None:
            continue
        ref = _person_ref(link["href"], category)
        if ref is None:
            continue

        text = item.get_text(" ", strip=True).replace("\xa0", " ")
        wins = _to_int(_WINS_RE.search(text).group(1)) if _WINS_RE.search(text) else None
        if wins is None:
            continue  # 勝利数が読めない行は行そのものが想定外。スキップして続行

        def _rate(pattern: re.Pattern[str]) -> float | None:
            m = pattern.search(text)
            return float(m.group(1)) if m else None

        # 所属の印は形によって Barn02 / Barn03 と番号が違う（美浦・栗東・海外・地方）
        barn_el = item.select_one('h2 [class*="Barn"]')
        barn = barn_el.get_text(strip=True) if barn_el else None
        heading = item.select_one("h2")
        name = heading.get_text(" ", strip=True) if heading else ""
        if barn and name.startswith(barn):
            name = name[len(barn):].strip()

        record = {"scope": "overall", "period": year, "name": name or None, "barn": barn}
        record.update(_derive_counts(wins, _rate(_WIN_RATE_RE), _rate(_PLACE2_RATE_RE),
                                     _rate(_PLACE3_RATE_RE)))
        rows.append((_rank_of(item), ref, record))

    return rows


def _person_items(soup: Any) -> list[Any]:
    return [item for item in soup.select("li")
            if any(_REF_RE.search(a.get("href", "")) for a in item.select("a[href]"))
            or item.select_one('[class*="ContentsBoxRanking_Num"]') is not None]


def count_person_rows(html: str) -> int:
    """断片の中の「人の行」の数。解析できた行数と比べて、読めなかった行を見つける。

    人の行＝騎手・調教師のページへのリンクを持つ <li>、または順位の番号を持つ <li>。
    リンクが欠けた・壊れた行も順位の番号で数えるので、解析できた行数との差に出る（PR #63 再レビュー）。
    広告など、どちらも持たない <li> は数えない。
    """
    return len(_person_items(BeautifulSoup(unwrap_response(html), "lxml")))


def parse_leading_html(html: str, category: str, year: str, *,
                       bel: str = BEL_ALL) -> dict[str, dict[str, Any]]:
    """リーディング表のHTML断片を {ref: stats} に変換する（stats の型は parse_leading_rows を参照）。"""
    return {ref: record for _, ref, record in parse_leading_rows(html, year, category)}


# 1つの返事の見立て（_read_page の戻り値の kind）
PAGE_OK = "ok"                    # 正常な表。ページの範囲どおりの順位が切れ目なく並んでいる
PAGE_PARTIAL = "partial"          # 解析できない行が混じっていた。読めた行は使うが、最終ページの判断には使わない
PAGE_ERROR = "error"              # 取得元のエラーページ（その形では範囲外）
PAGE_UNKNOWN = "unknown"          # 人の行が1つも無い断片・見知らぬHTML（ログイン・メンテなど）。終わりの合図にしない
PAGE_INCONSISTENT = "inconsistent"  # 順位の重複・範囲違い・飛び。使わない
PAGE_NO_RANK = "no_rank"          # 順位の番号が読めない行がある＝表の作りが変わった


def _form_size(page: int, ranks: list[int]) -> int | None:
    """順位から返事の形（20 or 100）を決める。page=1 で20人ちょうどなら決まらないので 20 とみなす（満杯扱い）。"""
    first, last = min(ranks), max(ranks)
    for size in (PAGE_SIZE, LARGE_PAGE_SIZE):
        if first >= (page - 1) * size + 1 and last <= page * size:
            return size
    return None


def _ranks_fitting(html: str, page: int) -> int | None:
    """人の行（解析できなかった行も含む）の順位のうち、頼んだページの範囲（20件の形か100件の形）に合うものの最大。

    成績を1行も解析できない返事でも、人数の照合（確かめた人数を超える順位が見えたか）に使う。
    """
    soup = BeautifulSoup(unwrap_response(html), "lxml")
    fits = [r for r in map(_rank_of, _person_items(soup)) if r is not None
            and any((page - 1) * size < r <= page * size for size in (PAGE_SIZE, LARGE_PAGE_SIZE))]
    return max(fits) if fits else None


def _read_page(html: str, page: int, year: str, category: str | None = None) -> dict[str, Any]:
    """1つの返事を見立てる。kind（上の PAGE_*）・rows・形の人数・最終ページか・max_rank を返す。

    max_rank：人の行（解析できなかった行も含む）の、頼んだページの範囲に合う順位の最大。人数の照合に使う。
    """
    if is_error_page(html):
        return {"kind": PAGE_ERROR, "rows": []}
    rows = parse_leading_rows(html, year, category)
    raw_count = count_person_rows(html)
    if raw_count == 0:
        return {"kind": PAGE_UNKNOWN, "rows": []}
    if any(rank is None for rank, _, _ in rows):
        return {"kind": PAGE_NO_RANK, "rows": rows}
    seen_max = _ranks_fitting(html, page)
    ranks = [rank for rank, _, _ in rows]
    if not ranks or min(ranks) < 1 or len(set(ranks)) != len(ranks) or len({ref for _, ref, _ in rows}) != len(rows):
        return {"kind": PAGE_INCONSISTENT, "rows": [], "max_rank": seen_max}
    size = _form_size(page, ranks)
    if size is None:
        return {"kind": PAGE_INCONSISTENT, "rows": [], "max_rank": seen_max}
    start = (page - 1) * size + 1
    if len(rows) < raw_count:
        return {"kind": PAGE_PARTIAL, "rows": rows, "size": size, "max_rank": max(max(ranks), seen_max or 0)}
    if sorted(ranks) != list(range(start, start + len(ranks))):
        return {"kind": PAGE_INCONSISTENT, "rows": [], "max_rank": seen_max}   # 範囲の頭から切れ目なく並んでいない
    return {"kind": PAGE_OK, "rows": rows, "size": size, "short": len(ranks) < size, "max_rank": max(ranks)}


def _pages_for(rank: int) -> list[int]:
    """その順位が載るページの番号。20件の形での番号と、100件の形での番号（同じなら1つ）。

    どちらの形で答えるかは選べないので、抜けを埋めるときは両方を交互に頼む
    （100件の形しか来ないとき、20件の形の番号の page=6 は範囲外のエラーにしかならない）。
    """
    small, large = (rank - 1) // PAGE_SIZE + 1, (rank - 1) // LARGE_PAGE_SIZE + 1
    return [small] if small == large else [small, large]


def _in_preferred_form(pages: list[int], prefer_large: bool) -> list[int]:
    """[20件の形の番号, 100件の形の番号] を、いま来ていそうな形の番号が先になるよう並べる。"""
    return list(reversed(pages)) if prefer_large and len(pages) == 2 else pages


def _short_pages_for(total: int) -> list[int]:
    """人数が total のとき、満杯でない最終ページとして返り得るページの番号（20件の形・100件の形）。

    20の倍数なら20件の形の最終ページは満杯なので、100件の形のページだけ（220人なら page=3）。
    """
    pages = [(total - 1) // size + 1 for size in (PAGE_SIZE, LARGE_PAGE_SIZE) if total % size]
    return list(dict.fromkeys(pages))


def _missing_ranges(covered: set[int], upto: int) -> list[list[int]]:
    """1〜upto のうち取れていない順位を [始め, 終わり] の並びにまとめる（記録用）。"""
    out: list[list[int]] = []
    for r in range(1, upto + 1):
        if r in covered:
            continue
        if out and out[-1][1] == r - 1:
            out[-1][1] = r
        else:
            out.append([r, r])
    return out


def _now() -> float:
    return time.monotonic()


def fetch_leading(category: str, year: str, *, bel: str = BEL_ALL,
                  sort_key: str = SORT_WIN, limit: int = DEFAULT_LIMIT,
                  max_requests: int = MAX_REQUESTS, max_tries_per_page: int = MAX_TRIES_PER_PAGE,
                  deadline: float | None = None,
                  report: dict[str, Any] | None = None,
                  rng: random.Random | None = None) -> dict[str, dict[str, Any]]:
    """
    順位で抜けを数えながらページを頼み、{ref: stats} にまとめる（冒頭の注記「返事の形が2種類ある」）。

    rng：外れた後に番号の形を選ぶくじ。省けば取得ごとに違う並び（取り直しで同じ外れ方を繰り返さない）。

    - 抜けている順位を含むページを頼む。人数が確かなら最初の抜けから。人数が未確定の間は、見えた順位の次
      （先のページ）と前の抜けとを交互に先に試す（読めない行のページの取り直しで先のページを頼めなくなること、
      先のページの範囲外の頼み直しで前の抜けを取り直せなくなることの、どちらも防ぐ）。返事の形はしばらく同じ形が続くので、直前の返事が
      エラーか100件の形なら100件の形での番号、20件の形なら20件の形での番号を先に頼む
      （新しい順位が取れなかった回を、1ページ max_tries_per_page 回まで。使い切ったページは飛ばして次の抜けへ進む）
    - 返事は _read_page で見立てる。エラーページ・人の行が無い断片・見知らぬHTMLは終わりの合図にしない。
      順位の重複・範囲違い・飛びがある返事は使わない。解析できない行が混じった返事は、読めた行だけ使う
    - 全体の人数は、正常な表の「満杯でない最終ページ」からだけ知る。別々の返事で CONFIRM_SHORT_PAGES 回、
      同じ人数を見たら確かとする（1回だけなら、揃ったあとにもう一度最終ページを頼んで照らし合わせる）
    - 順位と人の対応は一対一で持つ。取得中に順位が動いて食い違ったら、新しいほうで置き換えて抜けを取り直すが、
      その取得は complete にしない
    - complete は、全体の人数が確かで、1位から最後まで一対一で埋まり、食い違いも打ち切りも無いときだけ
    - 締切（deadline：time.monotonic() の値）・max_requests・通信の失敗の連続で止まる

    report: 渡せば、取得の様子（全体の人数とその根拠・取れた人数・抜けた順位・返事の見立ての内訳・
    食い違い・止まった理由）を書き込む。1行も取れなければ RuntimeError（呼び出し側は欠損として続行する）。
    """
    merged: dict[str, dict[str, Any]] = {}
    rank_to_ref: dict[int, str] = {}
    ref_to_rank: dict[str, int] = {}
    short_totals: list[int] = []          # 正常な表の満杯でない最終ページで見た、全体の人数
    tries: dict[int, int] = {}
    end_tried = False                     # 人数の確かめを一度でも頼んだか（はじめは見立ての順、後はくじ）
    # 返事の形はしばらく同じ形が続く（2026-12-09 の確認：同じページを4回続けてエラーのこともある）。
    # エラーや100件の形が来た直後は100件の形での番号を、20件の形が来た直後は20件の形での番号を先に頼む
    prefer_large = False
    # 外れた後の番号の選び方のくじ。取得ごとに違う並びにする（同じ並びで答える取得元に、取り直しても同じ所で外れない）
    rng = rng or random.Random()
    asked_large: bool | None = None       # 今回の番号が、どちらの形での番号か（両方で同じ番号なら None）
    kinds = {k: 0 for k in (PAGE_OK, PAGE_PARTIAL, PAGE_ERROR, PAGE_UNKNOWN, PAGE_INCONSISTENT, PAGE_NO_RANK)}
    conflicts: list[dict[str, Any]] = []
    max_rank_seen = 0                     # これまでの返事で見た順位の最大（解析できなかった行も含む）
    frontier_turn = True                  # 人数が未確定のとき、次は先のページを先に試す番か
    requests_made = failures = failures_in_a_row = 0
    stopped = "request_limit"

    def total_now() -> int | None:
        return short_totals[-1] if short_totals else None

    while requests_made < max_requests:
        total = total_now()
        # 人数が未確定の間は、成績を読めなかった行で見えた順位（max_rank_seen）まで探す範囲に入れる
        upto = total if total is not None else max(max(rank_to_ref, default=0), max_rank_seen) + 1
        missing = [r for r in range(1, upto + 1) if r not in rank_to_ref]
        page = None
        counted = False                   # この page を tries に数えたか
        if total is not None and not missing and len(short_totals) >= CONFIRM_SHORT_PAGES:
            stopped = "complete"
            break
        if total is not None and not missing:
            # 揃ったが人数の根拠が1回だけ：満杯でない最終ページになり得るページをもう一度見る（別枠の回数）
            short_pages = _short_pages_for(total)
            pages = _in_preferred_form(short_pages, prefer_large)
            # 人数の確かめは、全体の回数（max_requests）が残っている間は続ける（20の倍数の人数だと100件の形でしか
            # 確かめられず、20件の形が長く続く取得元では回数の上限を別に設けると確かめきれない）
            if pages:
                # はじめは見立ての順。外れた後は、どちらの形での番号かをくじで選ぶ（取得元の形の切り替わりの周期に、
                # 番号の選び方が逆に固定されない）
                page = pages[0] if not end_tried or len(pages) == 1 else rng.choice(pages)
                end_tried = True
                if len(short_pages) == 2:
                    asked_large = page == short_pages[1]
                elif short_pages and total % PAGE_SIZE == 0:
                    asked_large = True            # 20の倍数：100件の形でしか確かめられない
                else:
                    asked_large = None
        else:
            # 人数が未確定の間は、見えた順位の次（missing の最後）と前の抜けとを交互に先に試す。読めない行のページを
            # 取り直し続けて先の正常なページを頼めなくなることも、範囲外の先のページを頼み続けて前の抜けを取り直せなく
            # なることも防ぐ
            if total is None and len(missing) > 1:
                order = [missing[-1], *missing[:-1]] if frontier_turn else missing
                frontier_turn = not frontier_turn  # 先のページと前の抜けとを交互に
            else:
                order = missing
            # 人数が未確定で、見えた順位がすべて埋まっている（残りは見えた順位の次だけ）：最終ページを探す試行は、
            # ページごとの上限でなく、全体の回数（max_requests）が残る間は続ける
            searching_end = total is None and len(missing) == 1 and bool(rank_to_ref)
            for r in order:
                forms = _pages_for(r)             # [20件の形での番号, 100件の形での番号]（同じなら1つ）
                open_pages = [p for p in _in_preferred_form(forms, prefer_large)
                              if tries.get(p, 0) < max_tries_per_page or searching_end]
                if open_pages:
                    # はじめは見立ての順。この順位のページで外れた後は、どちらの形での番号かをくじで選ぶ
                    # （取得元の形の切り替わりの周期に、番号の選び方が逆に固定されない）
                    missed = any(tries.get(p, 0) for p in forms)
                    page = rng.choice(open_pages) if missed and len(open_pages) > 1 else open_pages[0]
                    tries[page] = tries.get(page, 0) + 1   # 新しい順位が取れたら戻す（外れた回だけ数える）
                    counted = True
                    asked_large = None if len(forms) == 1 else page == forms[1]
                    break
        if page is None:
            stopped = "pages_exhausted"
            break
        if deadline is not None and _now() + REQUEST_RESERVE_SEC > deadline:
            stopped = "time_budget"
            break
        requests_made += 1

        try:
            # 欲しい形の件数を limit に渡す（12/12 の確認：limit=20 なら20件の形、100 ならおおむね100件の形で答える。
            # 必ずではないので、形の見立ては続ける）。どちらの形での番号でもないときは、渡された limit のまま
            ask_limit = limit if asked_large is None else (LARGE_PAGE_SIZE if asked_large else PAGE_SIZE)
            html = fetch_leading_html(category, year, bel=bel, sort_key=sort_key, limit=ask_limit,
                                      page=page, deadline=deadline)
        except RuntimeError:
            failures += 1
            failures_in_a_row += 1
            if http_common.last_status() == 429:
                stopped = "rate_limited"          # 取得元が「頼みすぎ」と言った。すぐには頼まない
                break
            if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
                stopped = "consecutive_failures"
                break
            continue
        failures_in_a_row = 0

        seen = _read_page(html, page, year, category)
        kinds[seen["kind"]] += 1
        observed_large: bool | None = None
        if seen["kind"] == PAGE_ERROR:
            if asked_large is False:
                observed_large = True             # 20件の形なら範囲内のはずのページ＝100件の形が来ている
            else:
                prefer_large = True               # どちらの形かは分からない（これまでどおり100件の形を先に）
        elif seen.get("size"):
            observed_large = seen["size"] == LARGE_PAGE_SIZE
        if observed_large is not None:
            prefer_large = observed_large
        if seen["kind"] == PAGE_NO_RANK:
            # 順位の番号が読めない＝表の作りが変わった。抜けを数えられないので、読めた分を残して止める
            logger.warning("%s リーディング page=%d: 順位の番号が読めない行があります。ここで取得を止めます",
                           category, page)
            merged.update({ref: record for _, ref, record in seen["rows"]})
            stopped = "no_rank"
            break
        seen_max = seen.get("max_rank")           # 解析できなかった行の順位も含む（範囲に合うもの）
        is_short = seen["kind"] == PAGE_OK and seen.get("short")
        if seen_max is not None and not is_short:
            if short_totals and seen_max > short_totals[-1]:
                # 確かめた人数より後ろの順位が見えた（人数が増えた）。食い違いとして記録し、根拠を数え直す
                conflicts.append({"total_exceeded": seen_max, "was_total": short_totals[-1]})
                short_totals = []
            max_rank_seen = max(max_rank_seen, seen_max)
        if seen["kind"] not in (PAGE_OK, PAGE_PARTIAL):
            logger.debug("%s リーディング page=%d: %s", category, page, seen["kind"])
            continue

        new = 0
        for rank, ref, record in seen["rows"]:
            old_ref, old_rank = rank_to_ref.get(rank), ref_to_rank.get(ref)
            if old_ref not in (None, ref) or old_rank not in (None, rank):
                # 取得の途中で順位が動いた。新しいほうで置き換え、外れた順位・人は取り直しの対象に戻す
                conflicts.append({"rank": rank, "ref": ref, "was_ref": old_ref, "was_rank": old_rank})
                if old_ref not in (None, ref):
                    ref_to_rank.pop(old_ref, None)
                if old_rank not in (None, rank) and rank_to_ref.get(old_rank) == ref:
                    del rank_to_ref[old_rank]
            new += rank not in rank_to_ref
            rank_to_ref[rank] = ref
            ref_to_rank[ref] = rank
            merged[ref] = record
        if new and counted:
            tries[page] -= 1                      # 抜けが埋まった：外れではないので数えない
        if is_short:
            last = seen_max
            if short_totals and last != short_totals[-1]:
                conflicts.append({"total": last, "was_total": short_totals[-1]})
                short_totals = []                 # 人数が変わった：根拠を数え直す
            if max_rank_seen > last:
                # それまでに見た順位より人数が少ない（例：1〜100位を取った後に 21〜38位で最終ページ）。根拠にしない
                conflicts.append({"total": last, "was_max_rank": max_rank_seen})
                short_totals = []
            else:
                short_totals.append(last)
            max_rank_seen = max(max_rank_seen, last)
        ranks = [rank for rank, _, _ in seen["rows"]]
        logger.info("%s リーディング page=%d: %d〜%d位（%d件・うち新規 %d件・累計 %d件）%s",
                    category, page, min(ranks), max(ranks), len(ranks), new, len(rank_to_ref),
                    "" if seen["kind"] == PAGE_OK else "※解析できない行あり")

    total = total_now()
    if (stopped == "request_limit" and total is not None and len(short_totals) >= CONFIRM_SHORT_PAGES
            and all(r in rank_to_ref for r in range(1, total + 1))):
        stopped = "complete"              # 上限ちょうどの最後の返事で揃った（次のループの頭で確かめる前に抜けた）
    upto = total if total is not None else max(max(rank_to_ref, default=0), max_rank_seen)
    missing = _missing_ranges(set(rank_to_ref), upto)
    if stopped == "complete" and conflicts:
        stopped = "rank_conflicts"        # 揃ったが、取得の途中で順位・人数が動いた（complete にしない）
    complete = (stopped == "complete" and not conflicts and not missing
                and len(rank_to_ref) == len(ref_to_rank) == len(merged) == total)
    summary = {
        "complete": complete, "stopped": stopped,
        "total": total, "total_confirmations": len(short_totals),
        "rows": len(merged), "ranked_rows": len(ref_to_rank), "missing_ranks": missing,
        "rank_conflicts": len(conflicts), "conflicts_sample": conflicts[:5],
        "requests": requests_made, "failed_requests": failures,
        "responses": {k: v for k, v in kinds.items() if v},
    }
    if report is not None:
        report.update(summary)
    if complete:
        logger.info("%s リーディング: %d人を揃えました（リクエスト %d 回・エラーページ %d 回）",
                    category, len(merged), requests_made, kinds[PAGE_ERROR])
    else:
        logger.warning("%s リーディングが揃いませんでした: %s", category, summary)
    if not merged:
        raise RuntimeError(f"リーディングを1行も取得できませんでした: category={category} year={year}")
    return merged
