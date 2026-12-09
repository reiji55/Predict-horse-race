"""
D/E リーディングの取り方（順位で抜けを数えながらページを頼む）のテスト。ネットワークには触らない。

取得元はリクエストごとに「20件の形」か「100件の形」で答え、その形で範囲外のページには
エラーページを返す（2026-12-09 に確認。scraper/common/leading_api.py 冒頭の注記）。
ここではその振る舞いをまねる偽の取得元を作り、どんな順で形が来ても全員が揃うことを確かめる。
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


def _row(rank: int, *, with_rank: bool = True) -> str:
    """実際の返事と同じ作り（順位の番号はコメントの中にも写しがある・所属は Barn02）。"""
    num = f"<span class=\"ContentsBoxRanking_Num{rank:03d}\"><span>{rank}</span></span>"
    thumb = (f"<!--div class=\"PhotoThumb_01 Square\">{num}</div-->"
             f"<div class=\"PhotoThumb_01 Square\">{num}</div>") if with_rank else ""
    wins = max(0, 200 - rank)
    return (f"<li><a href=\"https://db.sp.netkeiba.com/jockey/{rank:05d}/\" class=\"LinkBox_01\">"
            f"<div class=\"LinkBox_Item01\">{thumb}</div>"
            f"<div class=\"LinkBox_Item02\"><h2><span class=\"Barn02\">美浦</span>騎手{rank}</h2>"
            f"<div class=\"List_TextBox\"><p>{wins}勝</p><p>勝率：10.0%&nbsp;連対率：20.0%</p></div>"
            f"</div></a></li>")


class FakeSource:
    """page を受けて、modes の順（尽きたら乱数）に20件／100件の形で答える偽の取得元。"""

    def __init__(self, total: int, modes: list[int] | None = None, seed: int = 0,
                 with_rank: bool = True) -> None:
        self.total = total
        self.modes = list(modes or [])
        self.rng = random.Random(seed)
        self.with_rank = with_rank
        self.calls: list[tuple[int, int]] = []

    def __call__(self, category, year, *, bel="", sort_key="win", limit=100, page=1) -> str:
        size = self.modes.pop(0) if self.modes else self.rng.choice((20, 100))
        self.calls.append((page, size))
        first = (page - 1) * size + 1
        if first > self.total:
            return ERROR_PAGE
        last = min(self.total, page * size)
        return "\n".join(_row(r, with_rank=self.with_rank) for r in range(first, last + 1))


@pytest.fixture
def source(monkeypatch):
    def install(fake: FakeSource) -> FakeSource:
        monkeypatch.setattr(leading_api, "fetch_leading_html", fake)
        return fake
    return install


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
    assert not leading_api.is_error_page(_row(1))
    assert not leading_api.is_error_page("")


def test_error_pages_and_mixed_forms_do_not_cut_the_table(source):
    """1・2ページ目は20件の形、3ページ目に100件の形が来てエラー。以前はここで打ち切って40人だった。"""
    fake = source(FakeSource(184, modes=[20, 20, 100, 20, 100]))
    report: dict = {}
    stats = leading_api.fetch_leading("jockey", "2026", report=report)
    assert len(stats) == 184
    assert report["complete"] and report["total"] == 184 and report["missing_ranks"] == []
    assert fake.calls[:3] == [(1, 20), (2, 20), (3, 100)]
    assert report["error_pages"] >= 1
    assert len(fake.calls) == report["requests"]


@pytest.mark.parametrize("total", [184, 233, 120, 61, 7])
@pytest.mark.parametrize("seed", range(20))
def test_any_order_of_forms_collects_everyone(source, total, seed):
    """どちらの形がどの順で来ても、上限の回数の中で全員が揃う。"""
    source(FakeSource(total, seed=seed))
    report: dict = {}
    stats = leading_api.fetch_leading("jockey", "2026", report=report)
    assert len(stats) == total, report
    assert report["complete"] and report["total"] == total
    assert report["requests"] <= leading_api.MAX_REQUESTS


def test_always_large_form_finishes_in_two_requests(source):
    fake = source(FakeSource(184, modes=[100] * 10))
    stats = leading_api.fetch_leading("jockey", "2026")
    assert len(stats) == 184
    assert fake.calls == [(1, 100), (6, 100), (2, 100)]   # 101位を含む page=6 はエラー、page=2 で残りが揃う


def test_request_budget_is_respected_and_reported(source):
    fake = source(FakeSource(184, seed=1))
    report: dict = {}
    stats = leading_api.fetch_leading("jockey", "2026", max_requests=3, report=report)
    assert len(fake.calls) == 3
    assert not report["complete"]
    assert len(stats) == report["rows"] > 0


def test_nothing_but_errors_raises(source):
    def always_error(*args, **kwargs):
        return ERROR_PAGE
    source(always_error)
    with pytest.raises(RuntimeError):
        leading_api.fetch_leading("jockey", "2026")


def test_rows_without_rank_stop_and_keep_what_was_read(source):
    """順位の番号が無い＝表の作りが変わった。抜けを数えられないので、取れた分で止める（頼み続けない）。"""
    fake = source(FakeSource(184, modes=[20] * 10, with_rank=False))
    report: dict = {}
    stats = leading_api.fetch_leading("jockey", "2026", report=report)
    assert len(stats) == 20 and len(fake.calls) == 1
    assert not report["complete"]
