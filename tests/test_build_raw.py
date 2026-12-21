"""
build_raw（スクレイパーのオーケストレーター）のテスト。

**ネットワークには一切アクセスしない**。各フェッチャーを差し替えて、
オーケストレーターの責務だけを検証する：

- メインレースの絞り込み（config/scraper.json の main_race）
- 土日別実行で raw をマージすること（日曜の実行が土曜ぶんを消さない）
- 週内キャッシュ（既存 raw を読み直して同じ馬を取り直さない）
- D・E が取れなくてもパイプラインが止まらないこと

実行： python3 tests/test_build_raw.py  もしくは  python -m pytest tests/test_build_raw.py
"""
from __future__ import annotations

import datetime
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper import build_raw
from scraper.fetchers import b2_odds, b_shutuba, c2_shutuba_past, c_horse_history
from scraper.fetchers.a_race_list import RaceListEntry

CONFIG = build_raw.load_config()


def _entry(venue: str, race_no: int, grade: str | None = None, **kwargs) -> RaceListEntry:
    defaults = dict(
        date="2026-07-05", day="日", venue=venue, race_no=race_no,
        name=f"{venue}{race_no}R", grade=grade, post_time="15:35",
        source_ref=f"2026100206{race_no:02d}", surface="芝", dist=1200, heads=16,
    )
    defaults.update(kwargs)
    return RaceListEntry(**defaults)


# --- メインレースの絞り込み（OPEN_QUESTIONS B-2） ----------------------

def test_select_main_races_by_race_no():
    """既定の mode="race_no"：各場の11Rだけを選ぶ（3場開催なら3レース）。"""
    entries = [_entry(v, r) for v in ("小倉", "福島", "函館") for r in (1, 10, 11, 12)]
    selected = build_raw.select_main_races(entries, CONFIG)

    assert len(selected) == 3
    assert {e.race_no for e in selected} == {11}
    assert {e.venue for e in selected} == {"小倉", "福島", "函館"}
    print("test_select_main_races_by_race_no: OK")


def test_select_main_races_by_grade():
    """mode="grade"：min_grade 以上だけを選ぶ（条件戦は落ちる）。"""
    entries = [
        _entry("小倉", 11, grade="g3"), _entry("福島", 11, grade="g1"),
        _entry("函館", 11, grade="op"), _entry("小倉", 9, grade="1win"),
        _entry("福島", 8, grade=None),
    ]
    config = json.loads(json.dumps(CONFIG))
    config["main_race"].update({"mode": "grade", "min_grade": "g3"})

    selected = build_raw.select_main_races(entries, config)
    assert {e.grade for e in selected} == {"g3", "g1"}
    print("test_select_main_races_by_grade: OK")


def test_select_main_races_excludes_non_jra_and_respects_cap():
    """JRA中央10場以外は除外（race_id が作れないため）。max_per_day で上限もかかる。"""
    entries = [_entry("小倉", 11), _entry("大井", 11), _entry("福島", 11), _entry("函館", 11)]
    assert "大井" not in {e.venue for e in build_raw.select_main_races(entries, CONFIG)}

    config = json.loads(json.dumps(CONFIG))
    config["main_race"]["max_per_day"] = 2
    assert len(build_raw.select_main_races(entries, config)) == 2
    print("test_select_main_races_excludes_non_jra_and_respects_cap: OK")


def test_select_main_races_all_mode_keeps_everything():
    """mode="all" は絞り込まない（ページ数が跳ねるので検証用）。"""
    entries = [_entry("小倉", r) for r in range(1, 13)]
    config = json.loads(json.dumps(CONFIG))
    config["main_race"]["mode"] = "all"
    config["main_race"]["max_per_day"] = None
    assert len(build_raw.select_main_races(entries, config)) == 12
    print("test_select_main_races_all_mode_keeps_everything: OK")


# --- 土日別実行（マージと週内キャッシュ） ------------------------------

def test_merge_races_keeps_saturday_and_updates_same_id():
    """同じidは新しい方で置き換え、別のidは追記される（日曜の実行で土曜ぶんを消さない）。"""
    saturday = [{"id": "20260704-tokyo-11", "name": "土曜のレース"}]
    sunday = [{"id": "20260705-kokura-11", "name": "日曜のレース"}]
    merged = build_raw.merge_races(saturday, sunday)
    assert [r["id"] for r in merged] == ["20260704-tokyo-11", "20260705-kokura-11"]

    updated = build_raw.merge_races(merged, [{"id": "20260704-tokyo-11", "name": "再取得"}])
    assert len(updated) == 2
    assert updated[0]["name"] == "再取得"
    print("test_merge_races_keeps_saturday_and_updates_same_id: OK")


def test_load_week_cache_reads_existing_raw(tmp_dir: Path | None = None):
    """既存 raw から {horse_ref: past_runs} を復元する（土曜ぶんの再利用）。"""
    with tempfile.TemporaryDirectory() as tmp:
        original = build_raw.OUTPUT_DIR
        build_raw.OUTPUT_DIR = Path(tmp)
        try:
            (Path(tmp) / "2026-W27.json").write_text(json.dumps({
                "week_id": "2026-W27",
                "races": [{"id": "20260704-tokyo-11", "entries": [
                    {"horse_ref": {"netkeiba": "2022104764"}, "past_runs": [{"date": "2026-06-21"}]},
                    {"horse_ref": {"netkeiba": "2022104765"}, "past_runs": []},  # 空はキャッシュしない
                ]}],
            }, ensure_ascii=False), encoding="utf-8")

            cache = build_raw.load_week_cache("2026-W27")
            assert list(cache) == ["2022104764"]
            assert build_raw.load_week_cache("2026-W99") == {}  # 未作成の週は空
        finally:
            build_raw.OUTPUT_DIR = original
    print("test_load_week_cache_reads_existing_raw: OK")


def test_build_week_records_collection_completeness():
    """対象にしたレースと構築成功/失敗が raw の collection_report に残ること。"""
    original = (
        build_raw.a_race_list.fetch_race_list,
        build_raw.build_race,
        build_raw.fetch_leading_source,
        build_raw.OUTPUT_DIR,
    )

    entries = [_entry("小倉", 11), _entry("福島", 11)]

    def fake_build_race(entry, cache, n_runs):
        if entry.venue == "福島":
            raise RuntimeError("取得失敗を想定")
        return {
            "id": "20260705-kokura-11",
            "venue": entry.venue,
            "race_no": entry.race_no,
            "entries": [],
        }

    with tempfile.TemporaryDirectory() as tmp:
        build_raw.a_race_list.fetch_race_list = lambda _date: entries
        build_raw.build_race = fake_build_race
        build_raw.fetch_leading_source = lambda kind, period, deadline=None: ({}, {"complete": False})
        build_raw.OUTPUT_DIR = Path(tmp)
        sleep = build_raw.LEADING_RETRY_SLEEP
        build_raw.LEADING_RETRY_SLEEP = 0
        try:
            data = build_raw.build_week("2026-W27", ["2026-07-05"])
        finally:
            build_raw.LEADING_RETRY_SLEEP = sleep
            (
                build_raw.a_race_list.fetch_race_list,
                build_raw.build_race,
                build_raw.fetch_leading_source,
                build_raw.OUTPUT_DIR,
            ) = original

    report = data["collection_report"]
    assert len(report["selected"]) == 2
    assert len(report["built"]) == 1
    assert report["built"][0]["race_id"] == "20260705-kokura-11"
    assert len(report["failed"]) == 1
    assert report["failed"][0]["venue"] == "福島"
    assert report["failed"][0]["stage"] == "race"


# --- 1レース分の組み立て（フェッチャーを差し替え） --------------------

class _FakeFetchers:
    """B / B2 / C2 / C を差し替えて、ネットワーク無しで build_race を動かす。

    past5: C2（出馬表の過去5走）が返す {horse_ref: {...}}。
           既定は空 ＝ C2 が空振りして C（馬ごとの戦績ページ）に落ちる経路を通す。
    """

    def __init__(self, past5: dict | None = None):
        self.horse_fetch_count = 0
        self.past5_fetch_count = 0
        self._past5 = past5 if past5 is not None else {}
        self._original = {}

    def __enter__(self):
        self._original = {
            "shutuba": b_shutuba.fetch_shutuba,
            "odds": b2_odds.fetch_odds,
            "history": c_horse_history.fetch_horse_history,
            "past5": c2_shutuba_past.fetch_shutuba_past,
        }
        b_shutuba.fetch_shutuba = self._fake_shutuba
        b2_odds.fetch_odds = self._fake_odds
        c_horse_history.fetch_horse_history = self._fake_history
        c2_shutuba_past.fetch_shutuba_past = self._fake_past5
        return self

    def __exit__(self, *_):
        b_shutuba.fetch_shutuba = self._original["shutuba"]
        b2_odds.fetch_odds = self._original["odds"]
        c_horse_history.fetch_horse_history = self._original["history"]
        c2_shutuba_past.fetch_shutuba_past = self._original["past5"]

    def _fake_past5(self, *args, **kwargs):  # noqa: D401 - テスト用スタブ
        self.past5_fetch_count += 1
        return dict(self._past5)

    def _fake_shutuba(self, *args, **kwargs):  # noqa: D401 - テスト用スタブ
        return {
            "id": None, "source_refs": {"netkeiba": "202610020611", "jravan": None},
            "date": None, "day": None, "venue": None, "race_no": None,
            "name": None, "grade": None, "post_time": None,
            "course": {"surface": None, "dist": None, "heads": None, "note": None},
            "going": "良", "weather": "晴", "odds_updated_at": None,
            "entries": [
                {"num": 1, "name": "テスト1", "horse_ref": {"netkeiba": "H1"},
                 "jockey": {"name": "J1", "ref": {"netkeiba": "05001"}},
                 "trainer": {"name": "T1", "ref": {"netkeiba": "01001"}},
                 "win_odds": None, "past_runs": [], "jockey_stats": None, "trainer_stats": None},
                {"num": 2, "name": "テスト2", "horse_ref": {"netkeiba": "H2"},
                 "jockey": {"name": "J2", "ref": {"netkeiba": "05002"}},
                 "trainer": {"name": "T2", "ref": {"netkeiba": "01002"}},
                 "win_odds": None, "past_runs": [], "jockey_stats": None, "trainer_stats": None},
            ],
        }

    def _fake_odds(self, race_source_ref):
        return {"official_datetime": "2026-07-05 07:05:00",
                "by_num": {1: {"win_odds": 3.2, "popularity": 1},
                           2: {"win_odds": 9.9, "popularity": 4}}}

    def _fake_history(self, horse_ref, n_runs=5):
        self.horse_fetch_count += 1
        return [{"date": "2026-06-21", "venue": "東京", "surface": "芝", "dist": 1800,
                 "going": "良", "class": "op", "heads": 16, "finish": 3, "time_sec": 108.0,
                 "last3f": 34.2, "margin_sec": 0.3, "impost": 55.0,
                 "jockey_name": "J1", "note": None}][:n_runs]


def test_build_race_fills_missing_fields_and_odds():
    """B が取りこぼした欄を A の値で補い、id を生成し、B2 のオッズで埋めること。"""
    with _FakeFetchers():
        race = build_raw.build_race(_entry("小倉", 11, grade="g3"), {}, n_runs=5)

    assert race["id"] == "20260705-kokura-11"       # date/venue/race_no から生成
    assert race["venue"] == "小倉" and race["race_no"] == 11 and race["day"] == "日"
    assert race["grade"] == "g3"
    assert race["course"]["dist"] == 1200 and race["course"]["heads"] == 16
    assert race["entries"][0]["win_odds"] == 3.2     # B2で補完
    assert race["odds_updated_at"] == "2026-07-05 07:05:00"
    assert len(race["entries"][0]["past_runs"]) == 1  # Cで補完
    print("test_build_race_fills_missing_fields_and_odds: OK")


def test_week_cache_avoids_refetching_the_same_horse():
    """同じ馬が複数レース・複数日に出ても、馬戦績ページは1回しか取りに行かない。"""
    with _FakeFetchers() as fake:
        cache: dict = {}
        build_raw.build_race(_entry("小倉", 11), cache, n_runs=5)
        assert fake.horse_fetch_count == 2           # 2頭ぶん

        build_raw.build_race(_entry("福島", 11), cache, n_runs=5)
        assert fake.horse_fetch_count == 2           # キャッシュヒットで増えない
    print("test_week_cache_avoids_refetching_the_same_horse: OK")


def test_past5_page_is_the_primary_route_and_skips_the_horse_pages():
    """C2（1レース1ページ）が取れたら、馬ごとの戦績ページ（C）は1回も叩かないこと。"""
    past5 = {
        "H1": {"past_runs": [{"date": "2026-06-21", "finish": 1}], "win_odds": 7.7, "popularity": 3},
        "H2": {"past_runs": [{"date": "2026-06-14", "finish": 5}], "win_odds": 12.0, "popularity": 6},
    }
    with _FakeFetchers(past5=past5) as fake:
        race = build_raw.build_race(_entry("小倉", 11), {}, n_runs=5)

    assert fake.past5_fetch_count == 1      # 1レース1ページ
    assert fake.horse_fetch_count == 0      # 16頭ぶんのページを叩かない
    assert race["entries"][0]["past_runs"] == past5["H1"]["past_runs"]
    assert race["entries"][0]["win_odds"] == 3.2   # B2 APIの値が優先される
    print("test_past5_page_is_the_primary_route_and_skips_the_horse_pages: OK")


def test_past5_results_feed_the_week_cache():
    """C2で取れた past_runs は週内キャッシュにも入り、日曜の実行で再利用できること。"""
    past5 = {
        "H1": {"past_runs": [{"date": "2026-06-21"}], "win_odds": None, "popularity": None},
        "H2": {"past_runs": [], "win_odds": None, "popularity": None},   # 新馬など、過去走ゼロ
    }
    with _FakeFetchers(past5=past5) as fake:
        cache: dict = {}
        build_raw.build_race(_entry("小倉", 11), cache, n_runs=5)

    assert cache["H1"] == [{"date": "2026-06-21"}]
    # 過去走が空の馬はキャッシュに入れない（Cの退避路にもう一度チャンスを与えるため）
    assert cache.get("H2") != []
    assert fake.horse_fetch_count == 1   # H2 だけがCに落ちる
    print("test_past5_results_feed_the_week_cache: OK")


# --- D・E が取れなくても止まらないこと ---------------------------------

def test_leading_stats_tolerate_fetch_failure():
    """リーディングの取得に失敗しても例外を投げず、空の表と「揃っていない」記録で続行すること。"""
    from scraper.fetchers import d_jockey_leading, e_trainer_leading
    original = (d_jockey_leading.fetch_jockey_leading, e_trainer_leading.fetch_trainer_leading)

    def _boom(*args, **kwargs):
        raise RuntimeError("ネットワーク断を想定")

    d_jockey_leading.fetch_jockey_leading = _boom
    e_trainer_leading.fetch_trainer_leading = _boom
    try:
        for kind in build_raw.LEADING_SOURCES:
            rows, report = build_raw.fetch_leading_source(kind, "2026")
            assert rows == {} and report["complete"] is False
    finally:
        d_jockey_leading.fetch_jockey_leading, e_trainer_leading.fetch_trainer_leading = original
    print("test_leading_stats_tolerate_fetch_failure: OK")


def test_leading_source_passes_the_deadline_and_report_through():
    from scraper.fetchers import d_jockey_leading, e_trainer_leading
    original = (d_jockey_leading.fetch_jockey_leading, e_trainer_leading.fetch_trainer_leading)
    seen = []

    def fake(*, period, deadline, report):
        seen.append((period, deadline))
        report.update({"complete": True, "total": 1})
        return {"05339": {"wins": 1}}

    d_jockey_leading.fetch_jockey_leading = e_trainer_leading.fetch_trainer_leading = fake
    try:
        rows, report = build_raw.fetch_leading_source("jockey", "2026", deadline=123.0)
    finally:
        d_jockey_leading.fetch_jockey_leading, e_trainer_leading.fetch_trainer_leading = original
    assert seen == [("2026", 123.0)] and report == {"complete": True, "total": 1} and len(rows) == 1


def test_attach_stats_matches_by_ref():
    """jockey_ref / trainer_ref で着度数を振り分ける（§2.6）。一致しない馬は null のまま。"""
    with _FakeFetchers():
        race = build_raw.build_race(_entry("小倉", 11), {}, n_runs=5)

    build_raw.attach_stats(
        race,
        {"小倉": {"05001": {"scope": "venue", "venue": "小倉", "period": "2026",
                            "starts": 42, "wins": 8, "seconds": 6, "thirds": 5}}},
        {"01002": {"scope": "overall", "period": "2026",
                   "starts": 180, "wins": 22, "seconds": 19, "thirds": 25}},
    )

    assert race["entries"][0]["jockey_stats"]["starts"] == 42
    assert race["entries"][0]["trainer_stats"] is None       # 01001 は表に無い
    assert race["entries"][1]["jockey_stats"] is None        # 05002 は表に無い
    assert race["entries"][1]["trainer_stats"]["starts"] == 180
    print("test_attach_stats_matches_by_ref: OK")


# --- リーディングの取り直し・時間の上限・前の実行からの補い（2026-11-07 の件と PR #63） ---------

def _rows(prefix: str, n: int, period: str = "2026") -> dict:
    return {f"{prefix}{i:03d}": {"scope": "overall", "period": period, "starts": 100, "wins": n - i,
                                  "seconds": 5, "thirds": None} for i in range(n)}


class _FakeLeading:
    """build_raw.fetch_leading_source の代わり。表ごとに (rows, report) を順に返し、呼ばれた順を残す。"""

    def __init__(self, answers: dict, clock: dict | None = None, cost: float = 0.0) -> None:
        self.answers = {kind: list(seq) for kind, seq in answers.items()}
        self.calls: list[str] = []
        self.deadlines: list = []
        self.clock, self.cost = clock, cost

    def __call__(self, kind, period, deadline=None):
        self.calls.append(kind)
        self.deadlines.append(deadline)
        if self.clock is not None:
            self.clock["t"] += self.cost
        seq = self.answers[kind]
        rows, report = seq.pop(0) if len(seq) > 1 else seq[0]
        return rows, dict(report)


class _Patched:
    """build_raw の属性を一時的に差し替える（pytest の外でも動くように with で使う）。"""

    def __init__(self, **attrs) -> None:
        self.attrs, self.saved = attrs, {}

    def __enter__(self):
        for name, value in self.attrs.items():
            self.saved[name] = getattr(build_raw, name)
            setattr(build_raw, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(build_raw, name, value)


COMPLETE = {"complete": True, "stopped": "complete", "total": 184}
PARTIAL = {"complete": False, "stopped": "pages_exhausted", "total": 184, "missing_ranks": [[41, 60]]}
UNKNOWN = {"complete": False, "stopped": "pages_exhausted", "total": None}


def test_leading_spreads_overall_jockeys_to_all_venues():
    """場別リーディングは存在しないので、全場に同じ全国成績が入ること（OPEN_QUESTIONS B-3）。"""
    fake = _FakeLeading({"jockey": [(_rows("j", 5), COMPLETE)], "trainer": [(_rows("t", 5), COMPLETE)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        jockeys, trainers, report = build_raw.complete_leading_stats(["小倉", "福島"], "2026")
    assert jockeys["小倉"] is jockeys["福島"] and len(jockeys["小倉"]) == 5 and len(trainers) == 5
    assert report["complete"] is True and fake.calls == ["jockey", "trainer"]
    assert all(d is not None for d in fake.deadlines)            # 時間の締切を取得部品まで渡す


def test_complete_table_is_not_fetched_again_and_partial_one_is_retried():
    fake = _FakeLeading({"jockey": [(_rows("j", 40), PARTIAL), (_rows("j", 184), COMPLETE)],
                         "trainer": [(_rows("t", 233), COMPLETE)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        jockeys, trainers, report = build_raw.complete_leading_stats(["小倉"], "2026")
    assert fake.calls == ["jockey", "trainer", "jockey"]          # 揃った調教師は取り直さない
    assert report["complete"] is True
    assert report["sources"]["jockey"]["from"] == "one_fetch"     # 揃った1回分を使う（和ではない）
    assert report["sources"]["jockey"]["fetches"] == 2 and len(jockeys["小倉"]) == 184
    assert report["attempts"][1] == {"jockey": {"rows": 184, "complete": True, "stopped": "complete", "total": 184}}


def test_enough_rows_but_not_complete_is_not_reported_as_complete():
    """行数は前の実行の9割を超えている（騎手 170・調教師 230）が、取得部品は揃ったと言っていない。"""
    fake = _FakeLeading({"jockey": [(_rows("j", 170), PARTIAL)], "trainer": [(_rows("t", 230), UNKNOWN)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        jockeys, trainers, report = build_raw.complete_leading_stats(
            ["小倉"], "2026", baseline={"jockey_rows": 184, "trainer_rows": 233})
    assert report["rows_enough"] is True and report["complete"] is False
    assert fake.calls.count("jockey") == build_raw.LEADING_ATTEMPTS     # 揃うまで取り直す（上限まで）
    for kind in build_raw.LEADING_SOURCES:
        src = report["sources"][kind]
        assert src["complete"] is False and src["from"] == "union_of_fetches"
    assert report["sources"]["trainer"]["last_fetch"]["total"] is None  # 人数の根拠が無いことも残す


def test_one_side_complete_other_side_partial():
    fake = _FakeLeading({"jockey": [(_rows("j", 184), COMPLETE)], "trainer": [(_rows("t", 100), PARTIAL)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        _, _, report = build_raw.complete_leading_stats(["小倉"], "2026")
    assert report["sources"]["jockey"]["complete"] is True and report["sources"]["trainer"]["complete"] is False
    assert report["complete"] is False
    assert fake.calls == ["jockey"] + ["trainer"] * build_raw.LEADING_ATTEMPTS


def test_minimum_rows_still_apply_when_the_previous_run_was_small():
    """前の実行の行数が少なくても、目安は最低行数を下回らない（max を取る）。"""
    assert build_raw._leading_enough({"jockey": 20, "trainer": 160}, {"jockey_rows": 20, "trainer_rows": 160}) is False
    assert build_raw._leading_enough({"jockey": 30, "trainer": 160}, {"jockey_rows": 20, "trainer_rows": 160}) is True


def test_failures_in_a_row_are_not_retried_in_the_same_run():
    down = {"complete": False, "stopped": "consecutive_failures", "total": None}
    fake = _FakeLeading({"jockey": [({}, down)], "trainer": [(_rows("t", 233), COMPLETE)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        _, _, report = build_raw.complete_leading_stats(["小倉"], "2026")
    assert fake.calls == ["jockey", "trainer"]                    # 取得元を休ませる
    assert report["sources"]["jockey"]["gave_up"] == "consecutive_failures"


def test_time_budget_moves_on_to_the_required_fetches():
    """1回の取得に290秒かかる取得元。上限300秒では2つ目の表を頼む時間が残らないので、頼まずに先へ進む。"""
    clock = {"t": 0.0}
    fake = _FakeLeading({"jockey": [(_rows("j", 40), PARTIAL)], "trainer": [(_rows("t", 233), COMPLETE)]},
                        clock=clock, cost=290.0)
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0, _now=lambda: clock["t"]):
        state = build_raw.new_leading_state("2026", budget_sec=300.0)
        _, _, report = build_raw.complete_leading_stats(["小倉"], "2026", state=state)
    assert fake.calls == ["jockey"]                               # 2つ目の表は時間が足りないので頼まない
    assert report["attempts"][0]["trainer"] == {"skipped": "time_budget"}
    assert report["complete"] is False and clock["t"] <= 300.0
    assert report["time_budget_sec"] == 300.0


def test_state_is_shared_across_dates():
    """土曜分で揃った表は、日曜分でも取り直さない。揃わなかった表の取り直しも日付をまたいで数える。"""
    fake = _FakeLeading({"jockey": [(_rows("j", 184), COMPLETE)], "trainer": [(_rows("t", 100), PARTIAL)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        state = build_raw.new_leading_state("2026")
        build_raw.complete_leading_stats(["中山"], "2026", state=state)
        jockeys, _, report = build_raw.complete_leading_stats(["中山", "阪神"], "2026", state=state)
    assert fake.calls == ["jockey"] + ["trainer"] * build_raw.LEADING_ATTEMPTS
    assert set(jockeys) == {"中山", "阪神"} and len(jockeys["阪神"]) == 184


def test_complete_leading_stats_gives_up_after_the_last_attempt():
    fake = _FakeLeading({"jockey": [({}, {"complete": False})], "trainer": [({}, {"complete": False})]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        jockeys, trainers, report = build_raw.complete_leading_stats(["小倉"], "2026")
    assert len(fake.calls) == 2 * build_raw.LEADING_ATTEMPTS and report["complete"] is False
    assert jockeys == {"小倉": {}} and trainers == {}


def _person(ref: str) -> dict:
    return {"name": ref, "ref": {"netkeiba": ref}}


def test_carry_forward_fills_only_missing_stats_and_marks_them():
    prev_j, prev_t = build_raw.previous_stats([{"entries": [
        {"jockey": _person("j1"), "trainer": _person("t1"),
         "jockey_stats": {"period": "2026", "wins": 9}, "trainer_stats": {"period": "2026", "wins": 3}},
        {"jockey": _person("j9"), "trainer": _person("t9"),
         "jockey_stats": {"period": "2025", "wins": 1}, "trainer_stats": None}]}], "2026")
    assert set(prev_j) == {"j1"} and set(prev_t) == {"t1"}           # 別の集計期間は使わない
    race = {"entries": [
        {"jockey": _person("j1"), "trainer": _person("t1"), "jockey_stats": None, "trainer_stats": None},
        {"jockey": _person("j1"), "trainer": _person("t2"), "jockey_stats": {"period": "2026", "wins": 10},
         "trainer_stats": None},
        {"jockey": _person("j9"), "trainer": _person("t9"), "jockey_stats": None, "trainer_stats": None}]}
    counts = build_raw.carry_forward_stats(race, prev_j, prev_t, "2026-11-07T10:31:00+09:00")
    assert counts == {"jockey": 1, "trainer": 1}
    e0, e1, e2 = race["entries"]
    assert e0["jockey_stats"] == {"period": "2026", "wins": 9, "carried_from": "2026-11-07T10:31:00+09:00"}
    assert e0["trainer_stats"]["carried_from"] == "2026-11-07T10:31:00+09:00"
    assert e1["jockey_stats"] == {"period": "2026", "wins": 10}       # 今回取れたものは上書きしない
    assert e1["trainer_stats"] is None and e2["jockey_stats"] is None


def test_build_week_carries_stats_and_keeps_the_table_marked_incomplete():
    """表が揃わなかった週：前の実行の成績で補うが、collection_report では揃っていないことを隠さない。"""
    entries = [_entry("小倉", 11)]
    prev = {"fetched_at": "2026-07-05T10:31:00+09:00", "collection_report": {"leading": {"jockey_rows": 40, "trainer_rows": 221}},
            "races": [{"id": "20260705-kokura-11", "entries": [
                {"num": 1, "jockey": _person("j1"), "trainer": _person("t1"),
                 "jockey_stats": {"period": "2026", "wins": 9}, "trainer_stats": {"period": "2026", "wins": 3}}]}]}

    def fake_build_race(entry, cache, n_runs):
        return {"id": "20260705-kokura-11", "venue": entry.venue, "race_no": entry.race_no,
                "entries": [{"num": 1, "jockey": _person("j1"), "trainer": _person("t1"),
                             "jockey_stats": None, "trainer_stats": None},
                            {"num": 2, "jockey": _person("x000"), "trainer": _person("t9"),
                             "jockey_stats": None, "trainer_stats": None}]}

    fake = _FakeLeading({"jockey": [(_rows("x", 5), PARTIAL)], "trainer": [(_rows("y", 5), PARTIAL)]})
    original = (build_raw.a_race_list.fetch_race_list, build_raw.OUTPUT_DIR)
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "2026-W27.json").write_text(json.dumps(prev, ensure_ascii=False), encoding="utf-8")
        build_raw.a_race_list.fetch_race_list = lambda _date: entries
        build_raw.OUTPUT_DIR = Path(tmp)
        try:
            with _Patched(build_race=fake_build_race, fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
                data = build_raw.build_week("2026-W27", ["2026-07-05"],
                                            config={**build_raw.load_config(), "leading_period": "2026"})
        finally:
            build_raw.a_race_list.fetch_race_list, build_raw.OUTPUT_DIR = original
    leading = data["collection_report"]["leading"]
    assert leading["complete"] is False and len(leading["attempts"]) == build_raw.LEADING_ATTEMPTS
    assert leading["baseline"] == {"jockey": 40, "trainer": 221}
    assert leading["carried_forward"] == {"jockey": 1, "trainer": 1}
    # 2頭のうち：騎手は x000 が今回の表から・j1 を前の実行から補い、調教師は t1 を補って t9 が抜けたまま
    assert leading["entries"] == {"jockey": {"entries": 2, "from_table": 1, "carried": 1, "missing": 0},
                                  "trainer": {"entries": 2, "from_table": 0, "carried": 1, "missing": 1}}
    entry = data["races"][0]["entries"][0]
    assert entry["jockey_stats"]["wins"] == 9 and entry["jockey_stats"]["carried_from"] == "2026-07-05T10:31:00+09:00"


ALL_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for test in ALL_TESTS:
        test()
    print(f"\nすべてのテストが通りました（{len(ALL_TESTS)}件）。")


def test_win_odds_fetch_failure_keeps_a_fetch_failed_record_for_any_parse_error():
    """壊れた応答（ValueError / JSONDecodeError）でも、RuntimeError と同じく null で続行し、
    監査用の fetch_failed を残す（直前オッズ・式別の取得と同じ例外範囲）。"""
    import json as _json

    errors = [RuntimeError("http"), ValueError("no data"),
              _json.JSONDecodeError("bad", "{", 0)]
    for error in errors:
        class _Broken(_FakeFetchers):
            def _fake_odds(self, race_source_ref, _error=error):
                raise _error

        with _Broken():
            race = build_raw.build_race(_entry("小倉", 11), {}, n_runs=5)
        assert race["entries"][0]["win_odds"] is None
        markets = race["odds_market_meta"]["markets"]
        assert markets["win"]["status"] == "fetch_failed", type(error).__name__
        assert markets["win"]["source_time"] is None
        assert markets["wide"]["status"] == "not_fetched"


def test_rate_limited_stops_the_other_leading_table_too():
    """騎手で取得元が 429（頼みすぎ）と答えたら、同じ取得元の調教師もこの実行では頼まない。"""
    limited = {"complete": False, "stopped": "rate_limited", "total": None}
    fake = _FakeLeading({"jockey": [({}, limited)], "trainer": [(_rows("t", 233), COMPLETE)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0):
        jockeys, trainers, report = build_raw.complete_leading_stats(["小倉"], "2026")
    assert fake.calls == ["jockey"]
    assert report["complete"] is False
    assert report["sources"]["jockey"]["gave_up"] == report["sources"]["trainer"]["gave_up"] == "rate_limited"


def test_a_slow_first_table_leaves_time_for_the_next_one():
    """騎手が最終ページ探しで渡された締切まで時間を使っても、調教師を取る時間が残る（残りの時間を表で分ける）。"""
    clock = {"t": 0.0}
    calls: list = []

    def fake(kind, period, deadline=None):
        calls.append((kind, deadline))
        clock["t"] = max(clock["t"], deadline)          # 渡された締切まで使い切る
        rows = _rows("j" if kind == "jockey" else "t", 200 if kind == "jockey" else 233)
        return rows, dict(UNKNOWN if kind == "jockey" else COMPLETE)
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0, _now=lambda: clock["t"]):
        jockeys, trainers, report = build_raw.complete_leading_stats(["小倉"], "2026")
    kinds = [k for k, _ in calls]
    assert kinds[:2] == ["jockey", "trainer"] and len(trainers) == 233
    assert report["sources"]["trainer"]["complete"] is True


def test_a_table_that_cannot_make_one_request_in_its_share_is_skipped():
    """残り30秒で2表。騎手の分（15秒）では1回も頼めないので頼まずに記録し、調教師には残りを渡す。"""
    clock = {"t": 0.0}
    fake = _FakeLeading({"jockey": [(_rows("j", 184), COMPLETE)], "trainer": [(_rows("t", 233), COMPLETE)]})
    with _Patched(fetch_leading_source=fake, LEADING_RETRY_SLEEP=0, _now=lambda: clock["t"]):
        state = build_raw.new_leading_state("2026", budget_sec=30.0)
        _, _, report = build_raw.complete_leading_stats(["小倉"], "2026", state=state)
    assert report["attempts"][0]["jockey"] == {"skipped": "time_budget"}
    assert fake.calls[0] == "trainer"                          # 1回目は調教師だけ頼む（騎手は次の回で残りを全部）
    assert "jockey" not in report["attempts"][0] or report["attempts"][0]["jockey"].get("skipped")


def test_leading_season_follows_the_race_year():
    assert build_raw.leading_season("2026-W52", ["2026-12-26", "2026-12-27"]) == "2026"
    assert build_raw.leading_season("2027-W01", ["2027-01-05"]) == "2026"   # 1月は前の年
    assert build_raw.leading_season("2027-W05", ["2027-02-06", "2027-02-07"]) == "2027"


def test_leading_season_is_shared_by_the_whole_week_across_a_month_boundary():
    """1/31 土・2/1 日の週：土日を別々に動かしても一緒に動かしても同じ年（土曜が1月なので前の年）。"""
    week = datetime.date(2026, 1, 31).isocalendar()
    week_id = f"{week.year}-W{week.week:02d}"
    together = build_raw.leading_season(week_id, ["2026-01-31", "2026-02-01"])
    assert together == "2025"
    assert build_raw.leading_season(week_id, ["2026-01-31"]) == together
    assert build_raw.leading_season(week_id, ["2026-02-01"]) == together


def test_leading_season_falls_back_to_the_first_date():
    assert build_raw.leading_season("bad", ["2027-01-09"]) == "2026"
