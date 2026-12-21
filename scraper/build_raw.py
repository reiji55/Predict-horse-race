"""
raw/{week_id}.json ビルドスクリプト（取得項目・共通内部フォーマット仕様_v1.1.md §2 が出力契約）

流れ：
  A（レース一覧）→ メインレース特定（§ 下記「メインレースの絞り込み」）
  → B（出馬表）で基本情報＋出走馬一覧
  → B2（オッズAPI）で単勝・複勝・人気に加え、馬連・ワイド・3連複の実市場オッズを埋める
     ※ 出馬表HTMLのオッズ欄はJS描画のため空。内部AJAX API（b2_odds）を券種別に叩いて補完する
  → C2（出馬表の「過去5走」）で全出走馬の past_runs をまとめて埋める。
     1レース1ページで済む。db.netkeiba.com が本番でbot判定されるため、
     馬ごとの戦績ページ（C）はC2が空振りしたときの退避路に降格した（OPEN_QUESTIONS C-1 / C-9）
  → D（騎手LB）／E（厩舎LB）で jockey_stats／trainer_stats を埋める
  → 正規化（取得項目仕様§2.1）を通して raw/{week_id}.json に書き出す

GitHub Actions（workflow_dispatch）から
`python -m scraper.build_raw --week 2026-W27 --dates 2026-07-04 2026-07-05` のように呼ばれる想定。

--- メインレースの絞り込み（config/scraper.json の main_race） ---

取得項目仕様§1.1 の A行は「→ メインレースの特定」、§2.2 は races を「土日のメイン4〜6」と定め、
スピード指数仕様§0 も「現在の取得設計（メインレースのみ）」を前提にしている。
一方 `a_race_list.fetch_race_list()` は**その日の全レースを返す**（絞り込みはしない）。
つまり **絞り込みは A ではなくこのオーケストレーターの責務**。

  mode="race_no"（既定）… 各開催場の指定R（既定11R＝JRAのメインレース）だけを対象にする。
                          3場開催の土日なら 3×2=6レースとなり、§2.2の「4〜6」と一致する
  mode="grade"          … min_grade 以上のグレードのレースを対象にする
  mode="all"            … 絞り込まない（**要注意**：1日36レース×頭数ぶんの馬戦績ページを取りに行くので、
                          §1.1のページ数見積もり 週90〜130 を大きく超える。検証目的以外では使わない）

**「メイン」の定義そのものは運用者の確認待ち**（docs/OPEN_QUESTIONS.md B-2）。
既定を 11R にしてあるが、`config/scraper.json` を書き換えれば挙動を変えられる。

--- 週内キャッシュ（土日別実行への対応） ---

引き継ぎ書v6 §1 でGitHub Actionsは**土曜・日曜で別々に実行**すると決まったため、
`c_horse_history.fetch_horse_history_cached()` のプロセス内キャッシュだけでは
日曜に同じ馬を取り直してしまう（v5 §3-2 からの既知の課題）。

ここでは **既にコミットされている raw/{week_id}.json をキャッシュとして読み直す**ことで解決している。
土曜の実行結果には各馬の past_runs が入っているので、日曜はそれを再利用すればページを叩かずに済む。
新しいファイルを増やさず、ワークフローが既に raw/ をコミットしている前提にも乗れる。
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import time
from pathlib import Path
from typing import Any

from scraper.common import constants, leading_api
from scraper.fetchers import (
    a_race_list,
    b_shutuba,
    b2_odds,
    c2_shutuba_past,
    c_horse_history,
    d_jockey_leading,
    e_trainer_leading,
    pedigree,
)

logger = logging.getLogger("scraper.build_raw")

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "raw"
CONFIG_PATH = ROOT / "config" / "scraper.json"

JST = datetime.timezone(datetime.timedelta(hours=9))

# グレードの強さ順（取得項目仕様§2.1 のクラス表記）。mode="grade" の比較に使う
GRADE_ORDER = ["mi", "1win", "2win", "3win", "op", "g3", "g2", "g1"]


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------ メインレースの絞り込み

def select_main_races(entries: list[a_race_list.RaceListEntry],
                      config: dict[str, Any]) -> list[a_race_list.RaceListEntry]:
    """その日のレース一覧から、予想対象のレースだけを選ぶ（本モジュール冒頭の説明を参照）。"""
    main_config = config["main_race"]
    mode = main_config.get("mode", "race_no")

    if mode == "all":
        selected = list(entries)
    elif mode == "grade":
        threshold = GRADE_ORDER.index(main_config.get("min_grade", "g3"))
        selected = [
            e for e in entries
            if e.grade in GRADE_ORDER and GRADE_ORDER.index(e.grade) >= threshold
        ]
    elif mode == "race_no":
        target = main_config.get("race_no", 11)
        selected = [e for e in entries if e.race_no == target]
    else:
        raise ValueError(f"未対応の main_race.mode です: {mode}")

    # JRA中央10場のみ（race_id 生成が場名のromaji対応表に依存しているため）
    selected = [e for e in selected if e.venue in constants.JRA_VENUES]
    selected.sort(key=lambda e: (e.venue, e.race_no))

    max_per_day = main_config.get("max_per_day")
    if max_per_day is not None and len(selected) > max_per_day:
        logger.warning("対象レースが %d 件あるため、先頭 %d 件に絞ります", len(selected), max_per_day)
        selected = selected[:max_per_day]

    return selected


# ------------------------------------------------------------ 週内キャッシュ

def load_week_cache(week_id: str) -> dict[str, list[dict[str, Any]]]:
    """
    既存の raw/{week_id}.json から {horse_ref: past_runs} を復元する。
    土曜の実行結果を日曜の実行で再利用するための仕組み（本モジュール冒頭の説明を参照）。
    """
    path = OUTPUT_DIR / f"{week_id}.json"
    if not path.exists():
        return {}

    try:
        with path.open(encoding="utf-8") as f:
            existing = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.warning("既存の %s を読めなかったため、キャッシュ無しで続行します", path)
        return {}

    cache: dict[str, list[dict[str, Any]]] = {}
    for race in existing.get("races", []):
        for entry in race.get("entries", []):
            horse_ref = (entry.get("horse_ref") or {}).get("netkeiba")
            past_runs = entry.get("past_runs")
            if horse_ref and past_runs:
                cache[horse_ref] = past_runs

    if cache:
        logger.info("週内キャッシュを %d 頭ぶん読み込みました（%s）", len(cache), path.name)
    return cache


def merge_races(existing: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    既存の races[] に新しい races[] を統合する（同じ id は新しい方で置き換え）。
    土日別実行で日曜ぶんを追記していくために必要（上書きしてしまうと土曜ぶんが消える）。
    """
    by_id = {race.get("id"): race for race in existing}
    for race in new:
        by_id[race.get("id")] = race
    return sorted(by_id.values(), key=lambda r: (r.get("id") or ""))


# ------------------------------------------------------------ D・E（任意）

LEADING_SOURCES = ("jockey", "trainer")   # D（騎手）・E（調教師）


def fetch_leading_source(kind: str, period: str, deadline: float | None = None
                         ) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    D（kind="jockey"）か E（kind="trainer"）のリーディングを1回取る。

    **場別リーディングは存在しない**ため、騎手も全国成績を取る（OPEN_QUESTIONS B-3）。
    取得に失敗しても例外を投げずに空の表を返す。人的スコア③は jockey_stats /
    trainer_stats が None でも `logic.human_score` 側で欠損として扱われ、合成スコアの重みが
    再正規化されるのでパイプライン全体は止まらない（取得項目仕様§2.0 原則2「取れなかったらnull」）。

    戻り値: ({ref: stats}, 取得の記録＝leading_api.fetch_leading の report)
    """
    report: dict[str, Any] = {}
    fetch = d_jockey_leading.fetch_jockey_leading if kind == "jockey" else e_trainer_leading.fetch_trainer_leading
    try:
        rows = fetch(period=period, deadline=deadline, report=report)
    except (NotImplementedError, RuntimeError):
        logger.warning("%sリーディングを取得できませんでした。%s_stats は null のまま続行します",
                       "騎手" if kind == "jockey" else "調教師", kind, exc_info=True)
        rows = {}
        report["complete"] = False
    return rows, report


# リーディング表が途中のページで切れることがある（2026-11-07 13:28 の実行で、調教師は 1 ページ目の
# 勝利数 26 以上だけ、騎手も一部だけが返り、メインの出走馬の大半で成績が抜けた。原因は取得元が
# 20件／100件の2つの形で答えることだった＝leading_api 冒頭の注記）。表ごとに「揃ったか」を
# 取得部品の記録で判断し、揃った表は取り直さない。揃わない表は少し待って取り直し、
# それでも揃わなければ取れた行を合わせて使い、抜ける人は同じ週の前の実行の成績で補う（§2.6）。
LEADING_ATTEMPTS = 3                # 1回の実行で1つの表を取る回数の上限（日付をまたいで数える）
LEADING_RETRY_SLEEP = 20.0          # 秒。取得元に続けて当たらないよう間を空ける
LEADING_MIN_ROWS = {"jockey": 30, "trainer": 150}
LEADING_BASELINE_SHARE = 0.9        # 前の実行の行数のこの割合に届けば「行数は足りる」とみなす（記録用）
# 1回の実行（全日付）で D/E に使う時間の上限。ジョブの上限は30分、普段の実行は3〜5分（2026-11〜12 の実績）。
# 正常なら騎手 約90秒・調教師 約20秒で揃う。上限が近づいたら、揃っていない表は取れた分のまま出馬表の取得へ進む
LEADING_TIME_BUDGET_SEC = 300.0


def _now() -> float:
    return time.monotonic()


def _leading_enough(rows: dict[str, int], baseline: dict[str, Any] | None) -> bool:
    """行数が目安に届いたか（記録用）。目安は最低行数と、前の実行の行数の9割の大きいほう。"""
    for kind, minimum in LEADING_MIN_ROWS.items():
        need = minimum
        prev = (baseline or {}).get(f"{kind}_rows")
        if isinstance(prev, int) and prev > 0:
            need = max(minimum, int(prev * LEADING_BASELINE_SHARE))
        if rows[kind] < need:
            return False
    return True


def new_leading_state(period: str, baseline: dict[str, Any] | None = None,
                      budget_sec: float = LEADING_TIME_BUDGET_SEC) -> dict[str, Any]:
    """1回の実行（全日付）で共有する D/E の取得の状態。揃った表・取れた行・取った回数・時間の締切を持つ。"""
    now = _now()
    return {
        "period": period, "baseline": baseline, "started": now, "deadline": now + budget_sec,
        "budget_sec": budget_sec,
        "complete": {kind: None for kind in LEADING_SOURCES},     # 揃った表（1回の取得で揃ったもの）
        "union": {kind: {} for kind in LEADING_SOURCES},          # 揃わなかったときに使う、取れた行の和
        "fetches": {kind: 0 for kind in LEADING_SOURCES},
        "gave_up": {kind: None for kind in LEADING_SOURCES},      # 取り直しても変わらない止まり方
        "last": {kind: None for kind in LEADING_SOURCES},         # 最後の取得の記録
        "attempts": [],
    }


def _fetch_summary(rows: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    keys = ("complete", "stopped", "total", "total_confirmations", "ranked_rows", "missing_ranks",
            "rank_conflicts", "requests", "failed_requests", "responses")
    return {"rows": len(rows), **{k: report[k] for k in keys if k in report}}


def leading_report(state: dict[str, Any]) -> dict[str, Any]:
    """collection_report["leading"]：表ごとの「揃ったか」と、行数の目安、取得の経過。stats の型は変えない。"""
    tables = _leading_tables(state)
    rows = {kind: len(tables[kind]) for kind in LEADING_SOURCES}
    baseline = state["baseline"]
    sources = {}
    for kind in LEADING_SOURCES:
        complete = state["complete"][kind] is not None
        sources[kind] = {
            "complete": complete,
            "rows": rows[kind],
            "from": "one_fetch" if complete or state["fetches"][kind] <= 1 else "union_of_fetches",
            "fetches": state["fetches"][kind],
            "gave_up": state["gave_up"][kind],
            "last_fetch": state["last"][kind],
        }
    return {
        "period": state["period"],
        "jockey_rows": rows["jockey"], "trainer_rows": rows["trainer"],
        "complete": all(src["complete"] for src in sources.values()),
        "rows_enough": _leading_enough(rows, baseline),
        "sources": sources,
        "attempts": state["attempts"],
        "baseline": {k: (baseline or {}).get(f"{k}_rows") for k in LEADING_MIN_ROWS},
        "time_budget_sec": state["budget_sec"],
        "elapsed_sec": round(_now() - state["started"], 1),
    }


def _leading_tables(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {kind: state["complete"][kind] if state["complete"][kind] is not None else state["union"][kind]
            for kind in LEADING_SOURCES}


def complete_leading_stats(venues: list[str], period: str, baseline: dict[str, Any] | None = None, *,
                           state: dict[str, Any] | None = None
                           ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """D/E を、表ごとに揃うまで（1回の実行で最大 LEADING_ATTEMPTS 回・時間の上限まで）取る。

    - 揃った表（取得部品が complete と言ったもの）は取り直さない。日付をまたいでも使い回す（state）
    - 揃わない表は、時間が残っていれば少し待って取り直す。通信の失敗が続いた・表の作りが変わったときは、
      その実行では取り直さない（取得元を休ませる／取り直しても変わらない）
    - 揃わないまま終わった表は、取れた行の和を使い、記録では complete=false のままにする

    baseline: 同じ週の前の実行の collection_report["leading"]（行数の目安。記録用）。
    state: new_leading_state() で作った、1回の実行で共有する状態。無ければここで作る。
    戻り値: ({venue: {jockey_ref: stats}}（全場に同じ全国成績）, {trainer_ref: stats}, 取得の記録)
    """
    state = state if state is not None else new_leading_state(period, baseline)
    deadline = state["deadline"]
    for _ in range(LEADING_ATTEMPTS):
        pending = [kind for kind in LEADING_SOURCES
                   if state["complete"][kind] is None and state["gave_up"][kind] is None
                   and state["fetches"][kind] < LEADING_ATTEMPTS]
        if not pending:
            break
        if state["attempts"]:
            if _now() + LEADING_RETRY_SLEEP + leading_api.REQUEST_RESERVE_SEC > deadline:
                state["attempts"].append({kind: {"skipped": "time_budget"} for kind in pending})
                logger.warning("リーディングの時間の上限（%.0f 秒）に近いので、取り直さずに進みます（揃っていない表：%s）",
                               state["budget_sec"], ", ".join(pending))
                break
            logger.warning("揃っていないリーディングがあります（%s）。%.0f 秒後に取り直します",
                           ", ".join(pending), LEADING_RETRY_SLEEP)
            time.sleep(LEADING_RETRY_SLEEP)
        attempt: dict[str, Any] = {}
        for i, kind in enumerate(pending):
            # 残りの時間を、この回でまだ取っていない表で分ける（前の表が最終ページ探しなどで時間を使い切って、
            # 後の表を一度も取れないことを防ぐ。最後の表は残りを全部使う）。分けた締切で1回も頼めなければ頼まない
            share = deadline if i == len(pending) - 1 else _now() + (deadline - _now()) / (len(pending) - i)
            if _now() + leading_api.REQUEST_RESERVE_SEC > share:
                attempt[kind] = {"skipped": "time_budget"}
                continue
            rows, report = fetch_leading_source(kind, period, share)
            state["fetches"][kind] += 1
            state["union"][kind].update(rows)
            state["last"][kind] = _fetch_summary(rows, report)
            attempt[kind] = state["last"][kind]
            if report.get("complete"):
                state["complete"][kind] = rows
            elif report.get("stopped") == "rate_limited":
                # 取得元が「頼みすぎ」と言った。同じ取得元のほかの表（騎手・調教師）も、この実行では頼まない
                for other in LEADING_SOURCES:
                    if state["complete"][other] is None and state["gave_up"][other] is None:
                        state["gave_up"][other] = "rate_limited"
                break
            elif report.get("stopped") in ("consecutive_failures", "no_rank"):
                state["gave_up"][kind] = report["stopped"]
        state["attempts"].append(attempt)
        if all(isinstance(a, dict) and a.get("skipped") for a in attempt.values()):
            break

    report = leading_report(state)
    if not report["complete"]:
        logger.warning("揃わなかったリーディングがあります（騎手 %d 行・調教師 %d 行）。取れた行と前の実行の成績で補います",
                       report["jockey_rows"], report["trainer_rows"])
    tables = _leading_tables(state)
    return {venue: tables["jockey"] for venue in venues}, tables["trainer"], report


def previous_stats(existing_races: list[dict[str, Any]], period: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """同じ週の前の実行の raw から、騎手・調教師の ref ごとの成績を集める（同じ集計期間のものだけ）。"""
    jockeys: dict[str, Any] = {}
    trainers: dict[str, Any] = {}
    for race in existing_races:
        for entry in race.get("entries", []):
            for key, person, out in (("jockey_stats", "jockey", jockeys), ("trainer_stats", "trainer", trainers)):
                stats = entry.get(key)
                ref = ((entry.get(person) or {}).get("ref") or {}).get("netkeiba")
                if ref and isinstance(stats, dict) and stats.get("period") == period:
                    out.setdefault(ref, stats)
    return jockeys, trainers


def carry_forward_stats(race: dict[str, Any], prev_jockeys: dict[str, Any], prev_trainers: dict[str, Any],
                        prev_fetched_at: str | None) -> dict[str, int]:
    """今回の表で成績が付かなかった馬に、同じ週の前の実行の成績を入れる。入れたものには carried_from を付ける。"""
    counts = {"jockey": 0, "trainer": 0}
    for entry in race.get("entries", []):
        for key, person, prev in (("jockey_stats", "jockey", prev_jockeys), ("trainer_stats", "trainer", prev_trainers)):
            if entry.get(key):
                continue
            ref = ((entry.get(person) or {}).get("ref") or {}).get("netkeiba")
            if ref and ref in prev:
                entry[key] = {**prev[ref], "carried_from": prev[ref].get("carried_from") or prev_fetched_at}
                counts[person] += 1
    return counts


def attach_stats(race: dict[str, Any], jockey_stats_by_venue: dict[str, Any],
                 trainer_stats: dict[str, Any]) -> None:
    """出走馬の jockey_ref / trainer_ref を使って、リーディング表の着度数を振り分ける（§2.6）。"""
    venue_stats = jockey_stats_by_venue.get(race.get("venue"), {})
    for entry in race.get("entries", []):
        jockey_ref = ((entry.get("jockey") or {}).get("ref") or {}).get("netkeiba")
        trainer_ref = ((entry.get("trainer") or {}).get("ref") or {}).get("netkeiba")
        if jockey_ref and jockey_ref in venue_stats:
            entry["jockey_stats"] = venue_stats[jockey_ref]
        if trainer_ref and trainer_ref in trainer_stats:
            entry["trainer_stats"] = trainer_stats[trainer_ref]


# ------------------------------------------------------------ 1レース分の組み立て

def build_race(list_entry: a_race_list.RaceListEntry, cache: dict[str, list[dict[str, Any]]],
               n_runs: int) -> dict[str, Any]:
    """A の1件から、B → B2 → C を通して races[] 1件を組み立てる。"""
    race = b_shutuba.fetch_shutuba(list_entry.source_ref)

    # A で取れている情報で、B が取りこぼした欄を補う（B優先・Aは保険）
    race.setdefault("date", list_entry.date)
    for key, value in (("date", list_entry.date), ("day", list_entry.day),
                       ("venue", list_entry.venue), ("race_no", list_entry.race_no),
                       ("name", list_entry.name), ("post_time", list_entry.post_time)):
        if race.get(key) is None and value is not None:
            race[key] = value
    if race.get("grade") is None and list_entry.grade is not None:
        race["grade"] = list_entry.grade
    course = race.setdefault("course", {})
    for key, value in (("surface", list_entry.surface), ("dist", list_entry.dist),
                       ("heads", list_entry.heads)):
        if course.get(key) is None and value is not None:
            course[key] = value

    # --- 負担重量条件（note）は B だけを信じる -------------------------
    # 以前はここに ("note", list_entry.note) が並んでいたが、それが 2026-09 に
    # **全レースが「ハンデ」と表示される**バグの原因だった。B は RaceData02 を読んで
    # 「別定」なら note=None を返していたので、「Bが別定と判定した」と「Bが読めなかった」を
    # 区別できず、A（レース一覧のアイコン推定）が必ず上書きしていた。
    # 実データでは A のアイコン推定自体も外れている：オールカマー(GII・別定)と
    # 道頓堀S も「ハンデ」になっていた（斤量が57×9/55×2/56×1/58×1 と 56×12/58×4 で、
    # ハンデ戦の刻みではない）。よって A のフラグは採用しない。
    if list_entry.note and course.get("note") and list_entry.note != course["note"]:
        logger.warning(
            "%s: 負担重量条件がA（一覧のアイコン推定）と B（RaceData02）で食い違います: "
            "A=%s / B=%s。**Bを採用します**（OPEN_QUESTIONS C-3）",
            list_entry.source_ref, list_entry.note, course["note"],
        )

    # id は date / venue / race_no が揃って初めて作れる（取得項目仕様§2.1）
    if race.get("id") is None and race.get("date") and race.get("venue") and race.get("race_no"):
        race["id"] = constants.race_id(race["date"], race["venue"], race["race_no"])

    # B2：出馬表のオッズ欄はJS描画で空なので、AJAX APIで補完する
    try:
        b2_odds.merge_odds_into_race(race, b2_odds.fetch_odds(list_entry.source_ref))
    except (RuntimeError, ValueError):
        # ValueError には壊れた応答（json.JSONDecodeError など）も含む。直前オッズ・式別の取得と同じ範囲で、
        # どれも「単勝オッズ取得の失敗」として null のまま続行する。
        logger.warning("オッズを取得できませんでした（%s）。win_odds は null のまま続行します",
                       race.get("id"), exc_info=True)
        # 監査用に「取りに行って失敗した」ことを残す（予想には使わない）
        race["odds_market_meta"] = b2_odds.win_fetch_failed_meta(list_entry.source_ref)

    # C2：出馬表の「過去5走」ページから全出走馬の past_runs をまとめて取る（OPEN_QUESTIONS C-9）
    # 1レース1ページで済み、db.netkeiba.com を叩かずに race.netkeiba.com だけで完結する。
    # 単勝オッズ・人気もこのページに載っているので、B2が取れなかったときの保険にもなる。
    try:
        by_horse = c2_shutuba_past.fetch_shutuba_past(list_entry.source_ref, n_runs=n_runs)
        c2_shutuba_past.merge_into_race(race, by_horse)
        for horse_ref, found in by_horse.items():
            if found["past_runs"]:
                cache[horse_ref] = found["past_runs"]   # 日曜の実行で再利用する
    except RuntimeError:
        logger.warning("過去5走ページを取得できませんでした（%s）。馬ごとの戦績ページに切り替えます",
                       race.get("id"))

    # C：過去5走ページで埋まらなかった馬だけ、馬ごとの戦績ページで補う（週内キャッシュ経由）。
    # ※ db.netkeiba.com は本番でbot判定されるため、通常ここは空振りする（C-1）。
    #    ページ構成の変更などでC2が使えなくなったときの退避路として残してある。
    for entry in race.get("entries", []):
        if entry.get("past_runs"):
            continue
        horse_ref = (entry.get("horse_ref") or {}).get("netkeiba")
        if not horse_ref:
            continue
        try:
            entry["past_runs"] = c_horse_history.fetch_horse_history_cached(
                horse_ref, cache, n_runs=n_runs
            )
        except RuntimeError:
            logger.warning("馬戦績を取得できませんでした（horse_ref=%s）。past_runs は空のまま続行します",
                           horse_ref)
            entry["past_runs"] = []

    return race


# ------------------------------------------------------------ 週単位の組み立て

def leading_season(week_id: str, dates: list[str]) -> str:
    """
    騎手・調教師リーディングの集計年。1月はその年の騎乗数が少なすぎるので前の年を使う。

    同じ週の raw は1つの集計年を共有する（前回の成績の再利用も集計年で分かれる）ので、日付ごとではなく
    **週（ISO 週の土曜日）**で決める。土日を別々に動かしても一緒に動かしても同じ年になる
    （例：1/31 土・2/1 日の週はどちらも前の年）。週の名前が読めなければ最初の日付で決める。
    """
    try:
        year, week = week_id.split("-W")
        anchor = datetime.date.fromisocalendar(int(year), int(week), 6)
    except (ValueError, AttributeError):
        anchor = datetime.date.fromisoformat(min(dates))
    return str(anchor.year - 1 if anchor.month == 1 else anchor.year)


def build_week(week_id: str, dates: list[str], config: dict[str, Any] | None = None) -> dict:
    """
    週単位で raw データを組み立てる。

    week_id: "2026-W27" のようなISO週識別子
    dates: その週の対象日（例 ["2026-07-04", "2026-07-05"] 土日）
           土日を別々のActions実行で回す場合は、1回につき1日だけ渡す
    戻り値: 取得項目仕様§2.2 のトップレベル構造（既存ファイルがあればマージ済み）
    """
    config = config if config is not None else load_config()
    cache = load_week_cache(week_id)          # 土曜ぶんの past_runs を再利用する
    n_runs = config.get("past_runs", 5)

    # 以前は "2026" に固定で、年が替わっても前の年の成績を使い続けていた。設定で決め打ちもできる
    period = str(config.get("leading_period") or leading_season(week_id, dates))
    existing_data: dict[str, Any] = {}
    existing_path = OUTPUT_DIR / f"{week_id}.json"
    if existing_path.exists():
        try:
            with existing_path.open(encoding="utf-8") as f:
                existing_data = json.load(f)
        except (OSError, json.JSONDecodeError):
            logger.warning("既存の %s を読めなかったため、新規作成として扱います", existing_path.name)
    existing_races: list[dict[str, Any]] = existing_data.get("races", []) if isinstance(existing_data, dict) else []
    previous_report = (existing_data.get("collection_report") or {}) if isinstance(existing_data, dict) else {}
    prev_jockeys, prev_trainers = previous_stats(existing_races, period)
    prev_fetched_at = existing_data.get("fetched_at") if isinstance(existing_data, dict) else None

    races: list[dict[str, Any]] = []
    # この実行で「何レースを対象にして、何レース作れたか」を残す。
    # raw の races[] だけでは、取得途中で消えたレースを後から検知できないため。
    collection_report: dict[str, Any] = {
        "requested_dates": list(dates),
        "selected": [],
        "built": [],
        "failed": [],
    }

    # D/E は1回の実行（全日付）で共有する：揃った表は次の日付でも使い回し、時間の上限も全日付で1つ
    leading_state = new_leading_state(period, previous_report.get("leading"))
    # 出走者ごとに、成績が今回の表から付いたか・前の実行から補ったか・付かなかったかを数える
    entry_counts = {kind: {"entries": 0, "from_table": 0, "carried": 0, "missing": 0} for kind in LEADING_SOURCES}

    for date_str in dates:
        try:
            list_entries = a_race_list.fetch_race_list(date_str)
        except RuntimeError:
            logger.exception("レース一覧を取得できませんでした: %s", date_str)
            collection_report["failed"].append({
                "date": date_str, "stage": "race_list",
                "venue": None, "race_no": None, "source_ref": None,
            })
            continue

        targets = select_main_races(list_entries, config)
        for target in targets:
            collection_report["selected"].append({
                "date": date_str,
                "venue": target.venue,
                "race_no": target.race_no,
                "source_ref": target.source_ref,
            })
        logger.info("%s: %d レース中 %d レースを対象にします（%s）", date_str, len(list_entries),
                    len(targets), ", ".join(f"{e.venue}{e.race_no}R" for e in targets))

        venues = sorted({e.venue for e in targets})
        jockey_stats, trainer_stats, collection_report["leading"] = complete_leading_stats(
            venues, period, state=leading_state)

        for list_entry in targets:
            try:
                race = build_race(list_entry, cache, n_runs)
            except RuntimeError:
                # 1レースの失敗で週全体を落とさない（取得項目仕様§1.1 マナー設計）。
                # ただし「消えたレース」が見えなくならないよう report には必ず残す。
                logger.exception("レースの取得に失敗しました: %s%dR",
                                 list_entry.venue, list_entry.race_no)
                collection_report["failed"].append({
                    "date": date_str, "stage": "race",
                    "venue": list_entry.venue, "race_no": list_entry.race_no,
                    "source_ref": list_entry.source_ref,
                })
                continue
            attach_stats(race, jockey_stats, trainer_stats)
            for kind in LEADING_SOURCES:
                entry_counts[kind]["entries"] += len(race.get("entries", []))
                entry_counts[kind]["from_table"] += sum(1 for e in race.get("entries", []) if e.get(f"{kind}_stats"))
            for person, n in carry_forward_stats(race, prev_jockeys, prev_trainers, prev_fetched_at).items():
                entry_counts[person]["carried"] += n
            for kind in LEADING_SOURCES:
                entry_counts[kind]["missing"] += sum(1 for e in race.get("entries", []) if not e.get(f"{kind}_stats"))
            races.append(race)
            collection_report["built"].append({
                "date": date_str,
                "venue": list_entry.venue,
                "race_no": list_entry.race_no,
                "source_ref": list_entry.source_ref,
                "race_id": race.get("id"),
            })

    if "leading" in collection_report:
        collection_report["leading"]["entries"] = entry_counts
        collection_report["leading"]["carried_forward"] = {k: v["carried"] for k, v in entry_counts.items()}

    return {
        "fetched_at": datetime.datetime.now(JST).isoformat(timespec="seconds"),
        "week_id": week_id,
        "collection_report": collection_report,
        "races": merge_races(existing_races, races),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="週末3CARDS raw/{week_id}.json ビルド")
    parser.add_argument("--week", required=True, help='例: "2026-W27"')
    parser.add_argument("--dates", required=True, nargs="+", help='例: 2026-07-04 2026-07-05')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    data = build_week(args.week, args.dates)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / f"{args.week}.json"
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    logger.info("書き出し完了: %s（%d レース）", out_path, len(data["races"]))
    report_coverage(data["races"])
    # 血統（父・母・母父）を data/pedigree/pedigree.csv に蓄積する。予想にはまだ使わない。
    # C2の並びを実ページで確かめるまでは何も書かない（pedigree.c2_layout_verified）。
    # 失敗しても raw の生成は済んでいるので、警告だけ残して続ける。
    try:
        pedigree.update_store_from_races(data["races"])
    except (OSError, ValueError):
        logger.exception("血統の保存に失敗しました（raw は書き出し済み）")


def report_coverage(races: list[dict[str, Any]]) -> None:
    """
    取れた項目のカバレッジをログに出す。

    **HTTPが200でもパーサーが空を返せば、エラーにならないまま「中身の無い予想」が出来上がる。**
    2026-09-19 の初回本番実行で実際にこれが起きた（過去走とオッズが全馬ゼロなのに run は success）。
    項目が丸ごとゼロなら ERROR を出して、ログを見れば必ず気づけるようにする。
    """
    entries = [e for race in races for e in race.get("entries", [])]
    if not entries:
        logger.error("出走馬が1頭も取れていません。Bページ（出馬表）の取得・解析を確認してください")
        return

    fields = {
        "過去走(C)": sum(1 for e in entries if e.get("past_runs")),
        "単勝オッズ(B2)": sum(1 for e in entries if e.get("win_odds") is not None),
        "騎手成績(D)": sum(1 for e in entries if e.get("jockey_stats")),
        "厩舎成績(E)": sum(1 for e in entries if e.get("trainer_stats")),
    }
    total = len(entries)
    logger.info("カバレッジ（%d頭中）: %s", total,
                " / ".join(f"{k} {v}" for k, v in fields.items()))
    for name, count in fields.items():
        if count == 0:
            logger.error(
                "%s が %d頭中0頭です。取得は成功しているのに中身が空なので、"
                "パーサーかページ構成の変更を疑ってください", name, total)


if __name__ == "__main__":
    main()
