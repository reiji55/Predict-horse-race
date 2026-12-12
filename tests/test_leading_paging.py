"""
D/E リーディングの取り方（順位で抜けを数えながらページを頼む）のテスト。ネットワークには触らない。

取得元はリクエストごとに「20件の形」か「100件の形」で答え、その形で範囲外のページには
エラーページを返す（2026-12-09 に確認。scraper/common/leading_api.py 冒頭の注記）。
ここではその振る舞いをまねる偽の取得元を作り、どんな順で形が来ても全員が揃うこと、
そして「揃った」と言ってよい根拠が無いときに complete にしないことを確かめる。
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper.common import leading_api

ERROR_PAGE = ('<!DOCTYPE html><html><head><meta charset="utf-8" />'
              '<title>error - netkeiba.com - </title></head><body>エラー</body></html>')
MAINTENANCE_PAGE = '<!DOCTYPE html><html><head><title>メンテナンス中</title></head><body>しばらくお待ちください</body></html>'


def _row(rank: int | None, ref: int | None = None, *, wins: bool = True) -> str:
    """実際の返事と同じ作り（順位の番号はコメントの中にも写しがある・所属は Barn02）。"""
    ref = rank if ref is None else ref
    thumb = ""
    if rank is not None:
        num = f"<span class=\"ContentsBoxRanking_Num{rank:03d}\"><span>{rank}</span></span>"
        thumb = (f"<!--div class=\"PhotoThumb_01 Square\">{num}</div-->"
                 f"<div class=\"PhotoThumb_01 Square\">{num}</div>")
    win_text = f"<p>{max(0, 200 - ref)}勝</p>" if wins else "<p>-</p>"
    return (f"<li><a href=\"https://db.sp.netkeiba.com/jockey/{ref:05d}/\" class=\"LinkBox_01\">"
            f"<div class=\"LinkBox_Item01\">{thumb}</div>"
            f"<div class=\"LinkBox_Item02\"><h2><span class=\"Barn02\">美浦</span>騎手{ref}</h2>"
            f"<div class=\"List_TextBox\">{win_text}<p>勝率：10.0%&nbsp;連対率：20.0%</p></div>"
            f"</div></a></li>")


class FakeSource:
    """page を受けて、modes の順（尽きたら乱数）に20件／100件の形で答える偽の取得元。

    order: 順位→人（ref）の並び。取得の途中で順位が動く場合は reorder_after で差し替える。
    override: n回目（0始まり）の返事を差し替える {n: html}。
    """

    def __init__(self, total: int, modes: list[int] | None = None, seed: int = 0,
                 override: dict[int, str] | None = None,
                 reorder_after: tuple[int, list[int]] | None = None,
                 row=_row) -> None:
        self.order = list(range(1, total + 1))
        self.modes = list(modes or [])
        self.rng = random.Random(seed)
        self.override = dict(override or {})
        self.reorder_after = reorder_after
        self.row = row
        self.calls: list[tuple[int, int]] = []

    def __call__(self, category, year, *, bel="", sort_key="win", limit=100, page=1, deadline=None) -> str:
        n = len(self.calls)
        if self.reorder_after and n == self.reorder_after[0]:
            self.order = self.reorder_after[1]
        size = self.modes.pop(0) if self.modes else self.rng.choice((20, 100))
        self.calls.append((page, size))
        if n in self.override:
            return self.override[n]
        first = (page - 1) * size + 1
        if first > len(self.order):
            return ERROR_PAGE
        last = min(len(self.order), page * size)
        return "\n".join(self.row(r, self.order[r - 1]) for r in range(first, last + 1))


@pytest.fixture
def source(monkeypatch):
    def install(fake):
        monkeypatch.setattr(leading_api, "fetch_leading_html", fake)
        return fake
    return install


def _fetch(**kwargs):
    report: dict = {}
    try:
        kwargs.setdefault("rng", random.Random(0))     # テストではくじの並びを固定する
        stats = leading_api.fetch_leading("jockey", "2026", report=report, **kwargs)
    except RuntimeError:
        stats = None
    return stats, report


# --- 1つの返事の読み方 ------------------------------------------------------

def test_parse_reads_rank_and_both_barn_markups():
    """順位はコメントの写しではなく本体から読み、所属は Barn02 でも名前から外す。"""
    rows = leading_api.parse_leading_rows(_row(41), "2026")
    assert len(rows) == 1
    rank, ref, record = rows[0]
    assert (rank, ref) == (41, "00041")
    assert record["barn"] == "美浦" and record["name"] == "騎手41"
    assert "rank" not in record          # raw の stats の型は変えない


def test_error_page_is_recognized():
    assert leading_api.is_error_page(ERROR_PAGE)
    assert not leading_api.is_error_page(MAINTENANCE_PAGE)
    assert not leading_api.is_error_page(_row(1))
    assert not leading_api.is_error_page("")


@pytest.mark.parametrize("html,page,kind", [
    ("\n".join(_row(r) for r in range(1, 21)), 1, leading_api.PAGE_OK),
    ("\n".join(_row(r) for r in range(101, 185)), 2, leading_api.PAGE_OK),       # 100件の形の2ページ目
    (ERROR_PAGE, 3, leading_api.PAGE_ERROR),
    ("", 2, leading_api.PAGE_UNKNOWN),                                            # 空の返事
    (MAINTENANCE_PAGE, 2, leading_api.PAGE_UNKNOWN),                              # 見知らぬHTML
    ("<li><p>広告</p></li>", 2, leading_api.PAGE_UNKNOWN),                       # 人の行が無い断片
    ("\n".join(_row(r) for r in range(1, 20)) + _row(20, wins=False), 1, leading_api.PAGE_PARTIAL),
    ("\n".join(_row(r) for r in range(1, 20)) + "<li><a href='/jockey/'>?</a></li>", 1, leading_api.PAGE_OK),
    ("\n".join(_row(r) for r in (1, 2, 4, 5)), 1, leading_api.PAGE_INCONSISTENT),   # 順位の飛び
    ("\n".join(_row(r) for r in (1, 2, 2, 3)), 1, leading_api.PAGE_INCONSISTENT),   # 順位の重複
    (_row(1) + _row(2, ref=1), 1, leading_api.PAGE_INCONSISTENT),                   # 同じ人が2つの順位
    ("\n".join(_row(r) for r in range(41, 61)), 2, leading_api.PAGE_INCONSISTENT),  # 頼んだページの範囲と違う
    ("\n".join(_row(r) for r in range(2, 21)), 1, leading_api.PAGE_INCONSISTENT),   # 範囲の頭が欠けている
    (_row(1) + _row(None, 2), 1, leading_api.PAGE_NO_RANK),
])
def test_read_page_kinds(html, page, kind):
    assert leading_api._read_page(html, page, "2026")["kind"] == kind


def test_short_page_is_judged_only_on_a_clean_table():
    clean = leading_api._read_page("\n".join(_row(r) for r in range(181, 185)), 10, "2026")
    assert clean["kind"] == leading_api.PAGE_OK and clean["short"]
    partial = leading_api._read_page("\n".join(_row(r) for r in range(1, 20)) + _row(20, wins=False), 1, "2026")
    assert partial["kind"] == leading_api.PAGE_PARTIAL and "short" not in partial
    full = leading_api._read_page("\n".join(_row(r) for r in range(1, 21)), 1, "2026")
    assert not full["short"]             # page=1 で20人ちょうどは満杯扱い（どちらの形か決まらない）


# --- 揃うこと ---------------------------------------------------------------

def test_error_pages_and_mixed_forms_do_not_cut_the_table(source):
    """1・2ページ目は20件の形、3ページ目に100件の形が来てエラー。以前はここで打ち切って40人だった。"""
    fake = source(FakeSource(184, modes=[20, 20, 100, 20, 100]))
    stats, report = _fetch()
    assert len(stats) == 184
    assert report["complete"] and report["total"] == 184 and report["missing_ranks"] == []
    assert report["total_confirmations"] >= leading_api.CONFIRM_SHORT_PAGES
    assert fake.calls[:3] == [(1, 20), (2, 20), (3, 100)]
    assert report["responses"]["error"] >= 1
    assert len(fake.calls) == report["requests"]


@pytest.mark.parametrize("total", [184, 233, 220, 120, 61, 7])
@pytest.mark.parametrize("seed", range(20))
def test_any_order_of_forms_collects_everyone(source, total, seed):
    """どちらの形がどの順で来ても、上限の回数の中で全員が揃い、人数の根拠も2回そろう。"""
    source(FakeSource(total, seed=seed))
    stats, report = _fetch()
    assert len(stats) == total, report
    assert report["complete"] and report["total"] == total, report
    assert report["requests"] <= leading_api.MAX_REQUESTS


class StreakySource(FakeSource):
    """同じ形がしばらく続く取得元（2026-12-09 に見た振る舞い）。形は1〜8回ごとに入れ替わる。"""

    def __init__(self, total: int, seed: int) -> None:
        rng = random.Random(seed)
        modes, size = [], rng.choice((20, 100))
        while len(modes) < 200:
            modes += [size] * rng.randint(1, 8)
            size = 120 - size
        super().__init__(total, modes=modes, seed=seed)


@pytest.mark.parametrize("total", [184, 233, 220, 61])
@pytest.mark.parametrize("seed", range(20))
def test_streaks_of_the_same_form_still_collect_everyone(source, total, seed):
    fake = source(StreakySource(total, seed))
    stats, report = _fetch()
    assert len(stats) == total and report["complete"], report
    assert len(fake.calls) <= 25


@pytest.mark.parametrize("total", [100, 200])
@pytest.mark.parametrize("seed", range(5))
def test_exact_multiple_of_both_forms_stays_unknown(source, total, seed):
    """人数が20でも100でも割り切れると、満杯でない最終ページが無い＝人数の根拠が無い。全員取れても complete にしない。"""
    source(FakeSource(total, seed=seed))
    stats, report = _fetch()
    assert len(stats) == total
    assert report["total"] is None and not report["complete"]


def test_always_large_form_confirms_the_last_page(source):
    fake = source(FakeSource(184, modes=[100] * 10))
    stats, report = _fetch()
    assert len(stats) == 184 and report["complete"]
    # 1〜100位が100件の形で来たので、101位は100件の形の番号 page=2 で頼み、もう一度 page=2 で人数を確かめる
    assert fake.calls == [(1, 100), (2, 100), (2, 100)]


# --- 「揃った」と言わないこと（レビュー必須1） -------------------------------------

@pytest.mark.parametrize("broken", ["", MAINTENANCE_PAGE, "<li><p>広告</p></li>"])
def test_empty_or_unknown_response_is_not_the_end(source, broken):
    """page1 は20人で正常、page2 が空・見知らぬHTML。以前はここで「20人で全員」と言えた。"""
    fake = source(FakeSource(184, modes=[20, 20, 20, 20], override={1: broken}))
    stats, report = _fetch()
    assert fake.calls[1][0] == 2
    assert len(stats) == 184 and report["complete"] and report["total"] == 184
    assert report["responses"]["unknown"] == 1


def test_unparseable_last_row_is_not_a_short_page(source):
    """page1 の最後の1人が解析できず1〜19位だけ読めた。以前は「19人で全員」と言えた。"""
    def row(rank, ref):
        return _row(rank, ref, wins=rank != 20)
    source(FakeSource(184, seed=3, row=row))
    stats, report = _fetch()
    assert not report["complete"]
    assert report["total"] == 184 and report["missing_ranks"] == [[20, 20]]
    assert len(stats) == 183 and report["responses"]["partial"] >= 1


def _row_without_ref(rank: int, href: str) -> str:
    """順位の番号はあるが、人のページへのリンクが欠けた・壊れた行。"""
    return _row(rank).replace(f"https://db.sp.netkeiba.com/jockey/{rank:05d}/", href)


@pytest.mark.parametrize("href", ["/jockey/", "https://db.sp.netkeiba.com/jockey/", "#",
                                  "https://db.sp.netkeiba.com/jockey/detail/",       # パスの語を ID にしない
                                  "https://db.sp.netkeiba.com/trainer/00020/",        # 違う種類のページ
                                  "/jockey/detail/?next=/jockey/99999/",              # クエリの中は見ない
                                  "/jockey/99999-invalid/",                           # ID の後ろに続き
                                  "/jockey/00020/extra/",
                                  "/horse/jockey/00020/",
                                  "https://[broken/jockey/00020/"])                   # urlsplit が ValueError
def test_ranked_row_with_broken_link_is_partial(href):
    html = "\n".join(_row(r) for r in range(1, 20)) + _row_without_ref(20, href)
    seen = leading_api._read_page(html, 1, "2026", "jockey")
    assert seen["kind"] == leading_api.PAGE_PARTIAL and "short" not in seen
    assert leading_api.count_person_rows(html) == 20


def test_broken_last_link_every_time_is_not_a_short_table(source):
    """20位の行のリンクがいつも壊れている。以前は「19人で全員」と2回確かめて complete になり得た。"""
    def row(rank, ref):
        return _row_without_ref(rank, "/jockey/") if rank == 20 else _row(rank, ref)
    source(FakeSource(184, seed=7, row=row))
    stats, report = _fetch()
    assert not report["complete"] and report["total"] == 184
    assert report["missing_ranks"] == [[20, 20]] and len(stats) == 183


@pytest.mark.parametrize("href", ["https://db.sp.netkeiba.com/jockey/detail/", "/jockey/99999-invalid/",
                                  "/jockey/detail/?next=/jockey/99999/"])
def test_a_broken_link_on_the_last_row_is_not_complete(source, href):
    """184位のリンクが壊れている。以前は detail や 99999 を ID と読み、00184 が欠けたまま complete になり得た。"""
    def row(rank, ref):
        return _row_without_ref(rank, href) if rank == 184 else _row(rank, ref)
    source(FakeSource(184, seed=9, row=row))
    stats, report = _fetch()
    assert not report["complete"] and not ({"detail", "99999", "00184"} & set(stats))


def test_person_ref_accepts_ids_with_letters():
    assert leading_api._person_ref("https://db.sp.netkeiba.com/jockey/a04b5/", "jockey") == "a04b5"
    assert leading_api._person_ref("https://db.netkeiba.com//trainer/01061/", "trainer") == "01061"
    assert leading_api._person_ref("https://db.sp.netkeiba.com/jockey/01061/", "trainer") is None
    assert leading_api._person_ref("https://db.sp.netkeiba.com/jockey/result/", None) is None
    assert leading_api._person_ref("https://db.sp.netkeiba.com/jockey/011678/", None) is None
    assert leading_api._person_ref("/jockey/01061", "jockey") == "01061"
    assert leading_api._person_ref("https://db.sp.netkeiba.com/jockey/01061/?x=1#y", "jockey") == "01061"


def test_broken_last_link_once_then_clean_completes(source):
    broken = "\n".join(_row(r) for r in range(1, 20)) + _row_without_ref(20, "/jockey/")
    source(FakeSource(184, seed=8, override={0: broken}))
    stats, report = _fetch()
    assert report["complete"] and len(stats) == 184


def test_one_bad_response_then_clean_ones_still_completes(source):
    broken = "\n".join(_row(r) for r in range(1, 20)) + _row(20, wins=False)
    source(FakeSource(184, seed=4, override={0: broken}))
    stats, report = _fetch()
    assert report["complete"] and len(stats) == 184


def test_inconsistent_ranks_are_not_used(source):
    """順位が飛んだ返事（41位が抜けた 21〜41位）は使わず、取り直す。"""
    gap = "\n".join(_row(r) for r in [*range(21, 41), 42])
    source(FakeSource(184, modes=[20, 20], seed=5, override={1: gap}))
    stats, report = _fetch()
    assert report["responses"]["inconsistent"] == 1
    assert report["complete"] and len(stats) == 184


def test_short_pages_that_disagree_reset_the_confirmation(source):
    """取得の途中で人数が変わった（184→185）。食い違いとして記録し、complete にしない。"""
    fake = FakeSource(184, modes=[100, 100, 100, 100, 100, 100], seed=6)
    original = fake.__call__

    def grow(*args, **kwargs):
        if len(fake.calls) == 2:              # 1〜100位・101〜184位のあと、確かめに行ったら185人に
            fake.order = list(range(1, 186))
        return original(*args, **kwargs)
    source(grow)
    stats, report = _fetch()
    assert report["rank_conflicts"] >= 1 and not report["complete"]
    assert report["total"] == 185 and len(stats) == 185


# --- 順位と人の対応（レビュー必須2） -------------------------------------------

def test_rank_move_during_fetch_is_not_complete(source):
    """page1=1〜100位のあとで順位が動き、101位に（前の）100位の人が来た。別の人が取れていない。"""
    moved = list(range(1, 185))
    moved[99], moved[100] = 101, 100          # 100位と101位が入れ替わった
    fake = source(FakeSource(184, modes=[100] * 10, reorder_after=(1, moved)))
    stats, report = _fetch()
    assert report["rank_conflicts"] >= 1
    assert not report["complete"]
    assert len(stats) == 184                  # 入れ替わった2人とも成績は取れている（新しい順位で取り直した）
    assert report["ranked_rows"] == 184 and report["missing_ranks"] == []
    assert len(fake.calls) >= 3


def test_same_rank_different_person_is_a_conflict(source):
    """1〜20位を取ったあとで5位が別の人に替わり、100件の形の page=1 でそれが見えた。"""
    other = list(range(1, 185))
    other[4] = 999                            # 999 は前の表に居ない人
    source(FakeSource(184, modes=[20] + [100] * 30, reorder_after=(1, other)))
    stats, report = _fetch()
    assert report["rank_conflicts"] >= 1 and not report["complete"]
    assert len(stats) == 185                  # 5位から外れた人の成績も残る（順位は分からないので complete にしない）
    # 取得の途中で順位が動いても、どのページも二度と見なければ食い違いは見えない（時点の同期はこのPRの外）


# --- 止まり方（上限・時間・通信の失敗・表の作りの変化） ------------------------------

def test_request_budget_is_respected_and_reported(source):
    fake = source(FakeSource(184, seed=1))
    stats, report = _fetch(max_requests=3)
    assert len(fake.calls) == 3
    assert not report["complete"] and report["stopped"] == "request_limit"
    assert len(stats) == report["rows"] > 0


def test_a_full_page_beyond_the_confirmed_total_is_a_conflict(source):
    """100件の形の2ページ目が 101〜184位 → 101〜200位 → 101〜184位 と変わった。complete にせず、理由も合わせる。"""
    fake = FakeSource(184, modes=[100] * 20)
    original = fake.__call__

    def wobble(*args, **kwargs):
        n = len(fake.calls)
        fake.order = list(range(1, 201)) if n == 2 else list(range(1, 185))
        return original(*args, **kwargs)
    source(wobble)
    stats, report = _fetch()
    assert report["rank_conflicts"] >= 1 and not report["complete"]
    assert report["stopped"] != "complete"


def test_ranks_only_on_unparsed_rows_beyond_the_total_are_a_conflict(source):
    """101〜200位の返事で、185〜200位は順位だけ読める（成績が読めない）行。それでも人数の食い違いとする。"""
    fake = FakeSource(184, modes=[100] * 20)

    def wobble(category, year, *, page=1, **kwargs):
        n = len(fake.calls)
        fake.calls.append((page, 100))
        if page == 1:
            return "\n".join(_row(r) for r in range(1, 101))
        if page == 2 and n == 2:
            return "\n".join(_row(r) if r <= 184 else _row(r, wins=False) for r in range(101, 201))
        if page == 2:
            return "\n".join(_row(r) for r in range(101, 185))
        return ERROR_PAGE
    source(wobble)
    stats, report = _fetch()
    assert report["rank_conflicts"] >= 1 and not report["complete"]


def test_a_page_with_no_parsable_rows_still_counts_its_ranks(source):
    """1〜20位 → 21〜38位 → 101〜184位（順位だけ読める・成績は1行も読めない）→ 21〜38位。38人で complete にしない。"""
    fake = FakeSource(184)

    def answer(category, year, *, page=1, **kwargs):
        n = len(fake.calls)
        fake.calls.append((page, 0))
        if n == 0:
            return "\n".join(_row(r) for r in range(1, 21))
        if n == 2:
            return "\n".join(_row(r, wins=False) for r in range(101, 185))
        return "\n".join(_row(r) for r in range(21, 39))
    source(answer)
    stats, report = _fetch(max_requests=12)
    assert report["rank_conflicts"] >= 1 and not report["complete"] and report["stopped"] != "complete"


def test_a_page_with_no_parsable_rows_does_not_hide_later_pages(source):
    """20件の形で、21〜40位だけいつも成績が読めない。41〜184位は取りに行き、21〜40位を抜けとして報告する。"""
    def row(rank, ref):
        return _row(rank, ref, wins=not 21 <= rank <= 40)
    source(FakeSource(184, modes=[20] * 200, row=row))
    stats, report = _fetch()
    assert not report["complete"] and len(stats) == 164
    assert report["missing_ranks"] == [[21, 40]]


def test_large_form_unreadable_middle_page_does_not_hide_the_last_page(source):
    """100件の形で、233人のうち101〜200位の成績だけいつも読めない。201〜233位は取りに行く。"""
    def row(rank, ref):
        return _row(rank, ref, wins=not 101 <= rank <= 200)
    source(FakeSource(233, modes=[100] * 200, row=row))
    stats, report = _fetch()
    assert not report["complete"] and len(stats) == 133 and report["total"] == 233
    assert report["missing_ranks"] == [[101, 200]]


def test_an_early_gap_is_retried_even_while_the_next_page_errors(source):
    """200人がいつも100件の形。初回だけ20位の成績が読めない。範囲外の3ページ目を頼み続けず、20位を取り直す。"""
    first = "\n".join(_row(r) if r != 20 else _row(r, wins=False) for r in range(1, 101))
    source(FakeSource(200, modes=[100] * 50, override={0: first}))
    stats, report = _fetch(max_requests=10)
    assert len(stats) == 200


@pytest.mark.parametrize("modes", [[100, 20] * 40, [20, 100] * 40, [20, 20, 100, 100] * 20,
                                   [100, 100, 20, 20] * 20, [100, 100] + [20, 100] * 40,
                                   [20, 20, 20, 100, 100, 100] * 15])
def test_a_source_that_alternates_forms_every_time(source, modes):
    """取得元が100件の形と20件の形を1回ごとに交互に返す。番号の選び方が形と逆に固定されず、184人が揃う。"""
    source(FakeSource(184, modes=list(modes)))
    stats, report = _fetch()
    assert report["complete"] and len(stats) == 184


def test_a_short_page_below_ranks_already_seen_is_a_conflict(source):
    """1〜100位を取った後に、20件の形で 21〜38位が最終ページとして2回返った。complete にせず、理由も合わせる。"""
    fake = FakeSource(184)

    def shrink(category, year, *, page=1, **kwargs):
        n = len(fake.calls)
        fake.calls.append((page, 0))
        if n == 0:
            return "\n".join(_row(r) for r in range(1, 101))
        if n in (1, 2):
            return "\n".join(_row(r) for r in range(21, 39))
        return ERROR_PAGE
    source(shrink)
    stats, report = _fetch(max_requests=12)
    assert report["rank_conflicts"] >= 1 and not report["complete"] and report["stopped"] != "complete"


def test_completed_on_the_last_allowed_request(source):
    """上限ちょうどの最後の返事で、全順位と人数の2回目の確かめが揃った（100件の形の184人を3回で）。"""
    fake = source(FakeSource(184, modes=[100, 100, 100]))
    stats, report = _fetch(max_requests=3)
    assert len(fake.calls) == 3
    assert report["complete"] and report["stopped"] == "complete" and len(stats) == 184


def test_deadline_stops_before_a_request_that_could_overrun(source, monkeypatch):
    clock = {"t": 0.0}
    fake = FakeSource(184, modes=[20] * 30)

    def slow(*args, **kwargs):
        clock["t"] += 10.0                    # 1回10秒かかる取得元
        return fake(*args, **kwargs)
    source(slow)
    monkeypatch.setattr(leading_api, "_now", lambda: clock["t"])
    stats, report = _fetch(deadline=60.0)
    assert report["stopped"] == "time_budget" and not report["complete"]
    # 頼む前に「1回の最長（20秒）が締切までに収まるか」を見るので、締切を越えて頼まない
    assert clock["t"] <= 60.0 and len(fake.calls) == 5


def test_consecutive_failures_stop_early(source):
    calls = []

    def down(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("通信断")
    source(down)
    stats, report = _fetch()
    assert stats is None                      # 1行も取れなければ RuntimeError（呼び出し側が欠損として続ける）
    assert report["stopped"] == "consecutive_failures" and len(calls) == leading_api.MAX_CONSECUTIVE_FAILURES


def test_nothing_but_errors_raises(source):
    source(lambda *args, **kwargs: ERROR_PAGE)
    stats, report = _fetch()
    assert stats is None and report["stopped"] == "pages_exhausted" and not report["complete"]


def test_rows_without_rank_stop_and_keep_what_was_read(source):
    """順位の番号が無い＝表の作りが変わった。抜けを数えられないので、取れた分で止め、complete にしない。"""
    fake = source(FakeSource(184, modes=[20] * 10, row=lambda rank, ref: _row(None, ref)))
    stats, report = _fetch()
    assert len(stats) == 20 and len(fake.calls) == 1
    assert not report["complete"] and report["stopped"] == "no_rank"


def test_rate_limited_stops_the_fetch(source, monkeypatch):
    """取得元が 429（頼みすぎ）と答えたら、すぐに次を頼まずに止める。"""
    calls: list = []

    def limited(*args, **kwargs):
        calls.append(1)
        monkeypatch.setattr(leading_api.http_common, "_last_status", 429)
        raise RuntimeError("429")
    source(limited)
    stats, report = _fetch()
    assert len(calls) == 1 and report["stopped"] == "rate_limited" and stats is None


@pytest.mark.parametrize("total, pattern", [(184, [100, 100, 20, 20, 20, 20, 20, 100]), (220, [100, 20, 20, 20])])
def test_retrying_does_not_repeat_the_same_misses(source, total, pattern):
    """同じ並びで答える取得元に、取り直すたびに同じ所で外れない（くじは取得ごとに違う並び）。数回の取り直しで揃う。"""
    done = False
    for seed in range(6):
        source(FakeSource(total, modes=pattern * 100))
        stats, report = _fetch(rng=random.Random(seed))
        done = done or report["complete"]
    assert done


def test_confirming_the_total_continues_while_requests_remain(source):
    """220人。20件の形が10回・100件の形が1回の繰り返し。人数の確かめを、全体の回数が残る間は続ける。

    以前は確かめの回数の上限（10回）を使い切って、くじを変えても揃わなかった。今はくじを変えた取り直しで揃う。
    """
    done = 0
    for seed in range(6):
        source(FakeSource(220, modes=([20] * 10 + [100]) * 20))
        stats, report = _fetch(rng=random.Random(seed))
        done += report["complete"] and len(stats) == 220
    assert done


def test_without_rng_each_fetch_draws_a_fresh_sequence(source, monkeypatch):
    """rng を省いた本番の呼び方では、取得ごとに種を決めずにくじを作る（種別・年で固定しない）。"""
    seeds: list = []
    real = random.Random
    fakes = [FakeSource(184, seed=3) for _ in range(2)]          # 偽の取得元のくじは先に作る

    def recording(*args):
        seeds.append(args)
        return real(*args)
    monkeypatch.setattr(leading_api.random, "Random", recording)
    for fake in fakes:
        source(fake)
        report: dict = {}
        leading_api.fetch_leading("jockey", "2026", report=report)
    assert seeds == [(), ()]


def test_searching_for_the_last_page_continues_while_requests_remain(source):
    """220人。最初の28回は20件の形、その後は100件の形。全員取れた後の最終ページ探しを、全体の回数が残る間は続ける。"""
    done = 0
    for seed in range(6):
        source(FakeSource(220, modes=[20] * 28 + [100] * 100))
        stats, report = _fetch(rng=random.Random(seed))
        done += report["complete"] and len(stats) == 220
    assert done


def test_rank_text_that_is_a_digit_but_not_a_number_falls_back_to_the_class():
    """「¹」は isdigit() が真でも int() にできない。クラス名の番号で読む。どちらも読めなければ順位なし。"""
    from bs4 import BeautifulSoup
    item = BeautifulSoup('<li><span class="ContentsBoxRanking_Num001"><span>¹</span></span></li>', "lxml").li
    assert leading_api._rank_of(item) == 1
    item = BeautifulSoup('<li><span class="ContentsBoxRanking_Num"><span>¹</span></span></li>', "lxml").li
    assert leading_api._rank_of(item) is None
