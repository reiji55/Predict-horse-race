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
取得元は次のどちらかで答える（limit をいくつにしても変わらない。どちらが来るかは選べない）：

    20件の形   … page=p で (p−1)×20+1 位から20人
    100件の形  … page=p で (p−1)×100+1 位から100人

その形で範囲の外のページを頼むと、`<title>error - netkeiba.com` の**エラーページ**が返る
（例：騎手184人のとき、100件の形で page=3 以降）。以前はこのエラーページや20件の形の重なりを
「もう新しい行が無い＝終わり」と読んで打ち切っていたため、行数が 40〜163 でばらついた。

どちらの形でも、各行に**順位の番号**（`ContentsBoxRanking_NumNNN`）が入っている。そこで本実装は
順位で抜けを数え、抜けている最初の順位を含むページを、20件の形での番号と100件の形での番号で
交互に頼む（101位なら page=6 と page=2）。
最終ページが満杯でない返事（20件の形で20人未満・100件の形で100人未満）から全体の人数が分かり、
1位から最後まで揃ったら終わる。エラーページは打ち切りの合図にせず、同じページを頼み直す。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from bs4 import BeautifulSoup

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

DEFAULT_LIMIT = 100   # 効かない（返事の形は取得元が選ぶ。冒頭の注記）。ページのJSと同じ形で渡しておく
PAGE_SIZE = 20        # 小さいほうの形の1ページの人数。頼むページの番号はこちらで数える
LARGE_PAGE_SIZE = 100 # 大きいほうの形の1ページの人数
MAX_REQUESTS = 40     # 1つの表（騎手 or 調教師）に使うリクエストの上限。間隔3〜5秒なので最大でも3分ほど
MAX_TRIES_PER_PAGE = 6  # 同じページを頼む回数の上限。形はおおよそ半々なので6回続けて外れることはまれ

# refの抽出（5桁ゼロ埋めだが、英字混在の保険で \w+）
_REF_RE = re.compile(r"/(?:jockey|trainer)/+(\w+)")  # スラッシュ重複にも耐える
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
                       page: int = 1) -> str:
    """
    リーディングAPIを叩いて、表本体のHTML断片を返す。

    category: "jockey" / "trainer"
    year: "2026" のような集計年（取得項目仕様§2.6 の period）
    """
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": LEADING_PAGE_URL_TMPL.format(category=category),
        "Accept": "text/html, */*; q=0.01",
    }
    resp = http_get(LEADING_API_URL, params=build_params(
        category, year, bel=bel, sort_key=sort_key, limit=limit, page=page), headers=headers)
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
    if text.isdigit():
        return int(text)
    m = _RANK_CLASS_RE.search(" ".join(el.get("class", [])))
    return int(m.group(1)) if m else None


def parse_leading_rows(html: str, year: str) -> list[tuple[int | None, str, dict[str, Any]]]:
    """
    リーディング表のHTML断片を、表の順に [(順位, ref, stats)] へ変換する（取得項目仕様§2.6）。

    stats = {"scope": "overall", "period": year, "name": str, "barn": str|None,
             "starts": int|None, "wins": int, "seconds": int|None, "thirds": int|None}

    順位は stats に入れない（raw の jockey_stats / trainer_stats の型は変えない）。
    ref は netkeiba の騎手ID／調教師ID（5桁ゼロ埋め）。B出馬表で取得済みの
    jockey_ref / trainer_ref と同じ形式であることは実サンプルで確認済み（引き継ぎ書v7 §2.5）。
    """
    soup = BeautifulSoup(unwrap_response(html), "lxml")
    rows: list[tuple[int | None, str, dict[str, Any]]] = []

    for item in soup.select("li"):
        link = item.select_one("a[href]")
        if link is None:
            continue
        ref_m = _REF_RE.search(link["href"])
        if ref_m is None:
            continue
        ref = ref_m.group(1)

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


def parse_leading_html(html: str, category: str, year: str, *,
                       bel: str = BEL_ALL) -> dict[str, dict[str, Any]]:
    """リーディング表のHTML断片を {ref: stats} に変換する（stats の型は parse_leading_rows を参照）。"""
    return {ref: record for _, ref, record in parse_leading_rows(html, year)}


def _page_is_short(page: int, ranks: list[int]) -> bool:
    """この返事がその形の最終ページ（満杯でない）か。満杯でなければ、最後の順位が全体の人数。"""
    first, n = min(ranks), len(ranks)
    large = n > PAGE_SIZE or (page > 1 and first == (page - 1) * LARGE_PAGE_SIZE + 1)
    return n < (LARGE_PAGE_SIZE if large else PAGE_SIZE)


def _pages_for(rank: int) -> list[int]:
    """その順位が載るページの番号。20件の形での番号と、100件の形での番号（同じなら1つ）。

    どちらの形で答えるかは選べないので、抜けを埋めるときは両方を交互に頼む
    （100件の形しか来ないとき、20件の形の番号の page=6 は範囲外のエラーにしかならない）。
    """
    small, large = (rank - 1) // PAGE_SIZE + 1, (rank - 1) // LARGE_PAGE_SIZE + 1
    return [small] if small == large else [small, large]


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


def fetch_leading(category: str, year: str, *, bel: str = BEL_ALL,
                  sort_key: str = SORT_WIN, limit: int = DEFAULT_LIMIT,
                  max_requests: int = MAX_REQUESTS, max_tries_per_page: int = MAX_TRIES_PER_PAGE,
                  report: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """
    順位で抜けを数えながらページを頼み、{ref: stats} にまとめる（冒頭の注記「返事の形が2種類ある」）。

    抜けている最初の順位を含むページを、20件の形での番号と100件の形での番号で交互に頼む。
    エラーページや、すでに取れた範囲しか返らなかったときは頼み直す（1ページ max_tries_per_page 回まで。
    使い切ったページは飛ばして次の抜けへ進む）。満杯でない返事で全体の人数が分かり、
    1位から最後まで揃ったら終わる。全体で max_requests 回を超えては頼まない。

    report: 渡せば、取得の様子（全体の人数・取れた人数・抜けた順位・リクエスト数・エラーページ数）を書き込む。
    1行も取れなければ RuntimeError（呼び出し側は欠損として続行する）。
    """
    merged: dict[str, dict[str, Any]] = {}
    covered: set[int] = set()
    total: int | None = None
    tries: dict[int, int] = {}
    requests_made = errors = failures = 0

    while requests_made < max_requests:
        upto = total if total is not None else (max(covered) + 1 if covered else 1)
        target = page = None
        for r in range(1, upto + 1):
            if r in covered:
                continue
            open_pages = [p for p in _pages_for(r) if tries.get(p, 0) < max_tries_per_page]
            if open_pages:
                target = r
                page = min(open_pages, key=lambda p: tries.get(p, 0))   # 同じ回数なら20件の形の番号
                break
        if target is None:
            break   # 揃った、または頼めるページを使い切った
        tries[page] = tries.get(page, 0) + 1
        requests_made += 1

        try:
            html = fetch_leading_html(category, year, bel=bel, sort_key=sort_key, limit=limit, page=page)
        except RuntimeError:
            failures += 1
            continue
        if is_error_page(html):
            errors += 1
            logger.debug("%s リーディング page=%d: エラーページ（この形では範囲外）", category, page)
            continue

        rows = parse_leading_rows(html, year)
        ranks = [rank for rank, _, _ in rows if rank is not None]
        if rows and len(ranks) < len(rows):
            # 順位の番号が読めない＝表の作りが変わった。抜けを数えられないので、取れた分で止める
            logger.warning("%s リーディング page=%d: 順位の番号が読めない行があります。ここで取得を止めます",
                           category, page)
            merged.update({ref: record for _, ref, record in rows})
            break
        if not rows:
            # 表の断片なのに0行＝そのページは範囲外。取れた最後の順位の次を頼んだときだけ、そこまでを全体とみなす
            if total is None and target > max(covered, default=0):
                total = target - 1
            continue

        new = [rank for rank in ranks if rank not in covered]
        covered.update(ranks)
        merged.update({ref: record for _, ref, record in rows})
        if _page_is_short(page, ranks):
            total = max(ranks) if total is None else max(total, max(ranks))
        logger.info("%s リーディング page=%d: %d〜%d位（%d件・うち新規 %d件・累計 %d件）",
                    category, page, min(ranks), max(ranks), len(ranks), len(new), len(merged))

    upto = total if total is not None else (max(covered) if covered else 0)
    missing = _missing_ranges(covered, upto)
    complete = total is not None and not missing
    summary = {"total": total, "rows": len(merged), "complete": complete, "missing_ranks": missing,
               "requests": requests_made, "error_pages": errors, "failed_requests": failures}
    if report is not None:
        report.update(summary)
    if complete:
        logger.info("%s リーディング: %d人を揃えました（リクエスト %d 回・エラーページ %d 回）",
                    category, len(merged), requests_made, errors)
    else:
        logger.warning("%s リーディングが揃いませんでした: %s", category, summary)
    if not merged:
        raise RuntimeError(f"リーディングを1行も取得できませんでした: category={category} year={year}")
    return merged
