"""
build_results（タスク7・成績集計）のテスト。

**`docs/samples/predictions.sample.json` + 公式配当表から `results.sample.json` を再現できるか**
を主テストにしている。サンプルは手で作った「目標の形」なので、これが一致すれば
払戻の計算ルール（データスキーマ仕様§5の4不変条件）の実装が正しいことになる。

実行： python3 tests/test_build_results.py  もしくは  python -m pytest tests/test_build_results.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from results import build_results

ROOT = Path(__file__).resolve().parent.parent
PREDICTIONS_SAMPLE = ROOT / "docs" / "samples" / "predictions.sample.json"
RESULTS_SAMPLE = ROOT / "docs" / "samples" / "results.sample.json"


def _load():
    predictions = json.loads(PREDICTIONS_SAMPLE.read_text(encoding="utf-8"))
    expected = json.loads(RESULTS_SAMPLE.read_text(encoding="utf-8"))
    # Fページ（未実装）の戻り値に相当するデータを、サンプルの結果から取り出す
    race_results = {
        r["race_id"]: {"finish": r["finish"], "dividends": r["dividends"]}
        for r in expected["results"]
    }
    return predictions, expected, race_results


def test_reproduces_results_sample():
    """サンプルの payout・hit・spent がすべて再現されること（§5の計算ルール）。"""
    predictions, expected, race_results = _load()
    built = build_results.build_results(predictions, race_results)

    assert len(built["results"]) == 1          # サンプルに結果があるのは1レースだけ
    actual_race = built["results"][0]
    expected_race = expected["results"][0]

    assert actual_race["race_id"] == expected_race["race_id"]
    assert actual_race["finish"] == expected_race["finish"]
    assert actual_race["dividends"] == expected_race["dividends"]

    actual_cards = {c["char"]: c for c in actual_race["cards"]}
    for expected_card in expected_race["cards"]:
        actual = actual_cards[expected_card["char"]]
        assert actual["hit"] == expected_card["hit"], expected_card["char"]
        assert actual["spent"] == expected_card["spent"], expected_card["char"]
        assert actual["payout"] == expected_card["payout"], expected_card["char"]
        assert actual["bets"] == expected_card["bets"], expected_card["char"]

    print("test_reproduces_results_sample: OK（4カードすべて一致）")


def test_payout_formula():
    """不変条件1：payout = pay × amt ÷ 100。外れは0。"""
    dividends = {"ワイド": [{"horses": [4, 9], "pay": 310}]}
    hit = build_results.settle_bet({"type": "ワイド", "horses": [9, 4], "amt": 200}, dividends)
    assert hit["hit"] is True and hit["payout"] == 620      # 組み合わせは順不同で照合

    miss = build_results.settle_bet({"type": "ワイド", "horses": [4, 1], "amt": 200}, dividends)
    assert miss["hit"] is False and miss["payout"] == 0
    print("test_payout_formula: OK")


def test_invariants_detect_broken_data():
    """配当表と食い違う結果は ValueError で弾かれる（スクレイプミスの早期検知）。"""
    predictions, _, race_results = _load()
    race = predictions["races"][0]
    dividends = race_results[race["id"]]["dividends"]
    prediction_card = race["cards"][0]

    card = build_results.settle_card(prediction_card, dividends)
    build_results.validate_result_invariants(card, prediction_card, dividends)  # 正常系

    for broken in (
        {**card, "payout": card["payout"] + 100},                       # 条件2
        {**card, "spent": card["spent"] - 100},                          # 条件3
        {**card, "hit": not card["hit"]},                                # 条件4
    ):
        try:
            build_results.validate_result_invariants(broken, prediction_card, dividends)
        except ValueError:
            continue
        raise AssertionError(f"検出されるべき不整合が通過しました: {broken['char']}")

    # 条件1：払戻額を書き換えたケース
    tampered = {**card, "bets": [{**card["bets"][0], "payout": 99999}] + card["bets"][1:]}
    try:
        build_results.validate_result_invariants(tampered, prediction_card, dividends)
        raise AssertionError("払戻額の改ざんが検出されませんでした")
    except ValueError:
        pass
    print("test_invariants_detect_broken_data: OK")


def test_spent_must_match_predictions_total():
    """不変条件3：spent は predictions 側の total と一致していなければならない。"""
    predictions, _, race_results = _load()
    race = predictions["races"][0]
    dividends = race_results[race["id"]]["dividends"]
    prediction_card = race["cards"][0]
    card = build_results.settle_card(prediction_card, dividends)

    try:
        build_results.validate_result_invariants(card, {**prediction_card, "total": 999}, dividends)
        raise AssertionError("total との不一致が検出されませんでした")
    except ValueError:
        pass
    print("test_spent_must_match_predictions_total: OK")


def test_settled_card_preserves_model_provenance():
    """Top3相手選びを後から比較できるよう、予想時のレンズとバージョンを結果へ残す。"""
    card = {
        "char": "gen",
        "total": 100,
        "objective": "ev",
        "place_partner_mode": "edge",
        "model_version": "top3-partner-v1",
        "probability_model": {"temperature": 10, "score_weights": {"speed": .25}},
        "bets": [{"type": "ワイド", "horses": [1, 8], "amt": 100}],
    }
    dividends = {"ワイド": [{"horses": [1, 8], "pay": 2180}]}
    settled = build_results.settle_card(card, dividends)

    assert settled["objective"] == "ev"
    assert settled["place_partner_mode"] == "edge"
    assert settled["model_version"] == "top3-partner-v1"
    assert settled["probability_model"] == card["probability_model"]


def test_settled_chappy_preserves_decision_log():
    card = {
        "char": "chappy",
        "total": 1000,
        "objective": "dynamic_signal_integration",
        "place_partner_mode": "dynamic",
        "model_version": "chappy-signal-v1",
        "model_role": "champion",
        "portfolio_style": "balanced_edge_1000",
        "source": "manual_chat",
        "conviction": 0.81,
        "decision_log": {"roles":{"win_anchor":{"num":12}}, "rationale":["test"]},
        "probability_model": {"source":"common_win_p_un-calibrated"},
        "bets": [{"type":"ワイド","horses":[12,14],"amt":1000}],
    }
    dividends = {"ワイド":[{"horses":[12,14],"pay":1450}]}
    settled = build_results.settle_card(card, dividends)

    assert settled["source"] == "manual_chat"
    assert settled["portfolio_style"] == "balanced_edge_1000"
    assert settled["conviction"] == 0.81
    assert settled["decision_log"] == card["decision_log"]


def test_unfinished_races_are_skipped():
    """結果がまだ出ていないレースは results に載せない（土曜の時点で日曜ぶんは未確定）。"""
    predictions, _, race_results = _load()
    built = build_results.build_results(predictions, {})
    assert built["results"] == []
    assert built["updated_at"].endswith("+09:00")
    print("test_unfinished_races_are_skipped: OK")


def test_merge_with_previous_keeps_old_manual_and_replaces_refetched_race():
    previous = {
        "updated_at": "2026-09-22T21:05:00+09:00",
        "results": [
            {"race_id": "20260922-nakayama-11", "evaluation_scope": "manual_chat",
             "cards": [{"char": "chappy", "payout": 11280}]},
            {"race_id": "20260926-hanshin-11", "cards": [{"char": "kei", "payout": 0}]},
        ],
    }
    fresh = {
        "updated_at": "2026-09-26T16:10:00+09:00",
        "results": [
            {"race_id": "20260926-hanshin-11", "cards": [{"char": "kei", "payout": 6010}]},
        ],
    }

    merged = build_results.merge_with_previous(fresh, previous)
    by_id = {r["race_id"]: r for r in merged["results"]}

    assert set(by_id) == {"20260922-nakayama-11", "20260926-hanshin-11"}
    assert by_id["20260922-nakayama-11"]["evaluation_scope"] == "manual_chat"
    assert by_id["20260926-hanshin-11"]["cards"][0]["payout"] == 6010
    assert merged["updated_at"] == fresh["updated_at"]


def test_unreadable_ledger_is_never_overwritten(tmp_path):
    """既存 results.json が壊れていたら、新規分だけで上書きせず止める（履歴消失の防止）。"""
    import pytest

    broken = tmp_path / "results.json"
    broken.write_text('{"results": [\n<<<<<<< HEAD\n', encoding="utf-8")
    with pytest.raises(RuntimeError):
        build_results.load_previous(broken)

    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text('{"results": {"r1": {}}}', encoding="utf-8")
    with pytest.raises(RuntimeError):
        build_results.load_previous(wrong_shape)

    assert build_results.load_previous(tmp_path / "missing.json") == {}


def test_result_meta_keeps_fields_needed_for_history_ui():
    predictions, _, race_results = _load()
    race = json.loads(json.dumps(predictions["races"][0]))
    race["status"] = "manual_record"
    race["status_note"] = "test note"
    built = build_results.build_race_result(race, race_results[race["id"]])
    meta = built["meta"]

    assert meta["post_time"] == race["post_time"]
    assert meta["course"] == race["course"]
    assert meta["status"] == "manual_record"
    assert meta["status_note"] == "test note"
    assert meta["myomi"] == race["myomi"]
    assert meta["legendary"] == bool(race["legendary"])


def test_summary_is_honest_about_losses():
    """集計は「全カード購入時の累計収支」に一本化。マイナスも隠さない。"""
    predictions, _, race_results = _load()
    built = build_results.build_results(predictions, race_results)
    summary = build_results.summarize(built)

    overall = summary["overall"]
    assert overall["races"] == 1
    assert overall["spent"] == 2500          # 鳳1000 + ケイ500 + 哲500 + 源500
    assert overall["payout"] == 12955        # サンプルの払戻合計
    assert overall["balance"] == overall["payout"] - overall["spent"]
    assert overall["roi"] == round(12955 / 2500, 4)

    assert summary["by_char"]["gen"]["hits"] == 0            # 源さんは外れ
    assert summary["by_char"]["gen"]["balance"] == -500      # マイナスをそのまま出す
    assert set(summary["by_type"]) == {"ワイド", "馬連", "3連複"}
    print("test_summary_is_honest_about_losses: OK（収支 %+d円 / 回収率 %.0f%%）"
          % (overall["balance"], overall["roi"] * 100))


def test_market_benchmark_buys_the_two_favourites():
    """
    市場ベンチマーク：1番人気−2番人気のワイド1点。
    サンプルは9番(3.1倍)と1番(5.6倍)が上位人気で、そのワイドは520円 → 500円買いで2600円。
    """
    predictions, _, race_results = _load()
    race = predictions["races"][0]
    dividends = race_results[race["id"]]["dividends"]

    benchmark = build_results.market_benchmark(race, dividends)
    assert benchmark["horses"] == [9, 1]          # 印の順ではなくオッズの順
    assert benchmark["odds"] == [3.1, 5.6]
    assert benchmark["hit"] is True
    assert benchmark["payout"] == 2600
    print("test_market_benchmark_buys_the_two_favourites: OK")


def test_market_benchmark_needs_two_odds():
    """オッズが揃っていなければ黙って0円と言わず、ベンチマーク自体を作らない。"""
    race = {"marks": [{"num": 4, "odds": None}, {"num": 9, "odds": 3.1}]}
    assert build_results.market_benchmark(race, {}) is None
    print("test_market_benchmark_needs_two_odds: OK")


def test_summary_reports_the_market_baseline_next_to_the_model():
    """**モデルが人気どおり買うより良いか**を、同じ集計の中で比べられること。"""
    predictions, _, race_results = _load()
    built = build_results.build_results(predictions, race_results)
    assert built["results"][0]["benchmark"]["payout"] == 2600

    market = build_results.summarize(built)["market"]
    assert market["races"] == 1 and market["spent"] == 500 and market["payout"] == 2600
    assert market["balance"] == 2100
    assert market["hit_rate"] == 1.0
    print("test_summary_reports_the_market_baseline_next_to_the_model: OK")



def test_pass_card_is_recorded_without_becoming_a_miss():
    prediction_card = {
        "char": "gen", "action": "pass", "budget": 500, "total": 0,
        "abstain_reason": "race_regime:solid", "say": "見送るぜ。", "bets": [],
    }
    settled = build_results.settle_card(prediction_card, {})

    assert settled["spent"] == 0 and settled["payout"] == 0
    assert settled["action"] == "pass"
    assert settled["hit"] is False
    build_results.validate_result_invariants(settled, prediction_card, {})

    payload = {"results": [{
        "race_id": "r1",
        "cards": [
            settled,
            {"char": "kei", "hit": True, "spent": 500, "payout": 900,
             "bets": [{"type": "ワイド", "horses": [1, 2], "amt": 500,
                       "hit": True, "payout": 900}]},
        ],
        "benchmark": None,
    }]}
    summary = build_results.summarize(payload)

    gen = summary["by_char"]["gen"]
    assert gen["opportunities"] == 1
    assert gen["passes"] == 1
    assert gen["cards"] == 0
    assert gen.get("hit_rate") is None
    assert summary["overall"]["passes"] == 1

ALL_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for test in ALL_TESTS:
        test()
    print(f"\nすべてのテストが通りました（{len(ALL_TESTS)}件）。")


# ------------------------------------------------------------------ 取消・除外の返還（2026-11-28 京都11R）

KYOTO_DIVIDENDS = {"ワイド": [{"horses": [6, 8], "pay": 410}, {"horses": [3, 6], "pay": 610},
                              {"horses": [3, 8], "pay": 290}],
                   "馬連": [{"horses": [6, 8], "pay": 1100}], "3連複": [{"horses": [3, 6, 8], "pay": 1600}]}


def _kei_card():
    return {"char": "kei", "total": 500, "bets": [
        {"type": "ワイド", "horses": [9, 2], "amt": 200}, {"type": "ワイド", "horses": [9, 8], "amt": 100},
        {"type": "ワイド", "horses": [2, 8], "amt": 100}, {"type": "馬連", "horses": [9, 2], "amt": 100}]}


def test_bets_with_a_scratched_horse_are_refunded_not_lost():
    """◎9番が取消。9番を含む買い目は返還（購入に数えない）、残りはふつうに採点する。"""
    card = _kei_card()
    settled = build_results.settle_card(card, KYOTO_DIVIDENDS, frozenset({9}))
    assert [b.get("refunded", False) for b in settled["bets"]] == [True, True, False, True]
    assert all(b["payout"] == 0 and b["hit"] is False for b in settled["bets"])
    assert settled["spent"] == 100 and settled["refund"] == 400 and settled["payout"] == 0
    build_results.validate_result_invariants(settled, card, KYOTO_DIVIDENDS, frozenset({9}))

    hit = build_results.settle_bet({"type": "ワイド", "horses": [3, 8], "amt": 100}, KYOTO_DIVIDENDS, {9})
    assert hit["hit"] is True and hit["payout"] == 290 and "refunded" not in hit


def test_invariants_catch_a_refund_that_does_not_match_the_scratches():
    card = _kei_card()
    settled = build_results.settle_card(card, KYOTO_DIVIDENDS)          # 取消を知らずに採点した
    try:
        build_results.validate_result_invariants(settled, card, KYOTO_DIVIDENDS, frozenset({9}))
    except ValueError as exc:
        assert "返還" in str(exc)
    else:
        raise AssertionError("取消を無視した採点を通してしまった")


def test_race_result_records_scratches_and_old_results_stay_as_they_were():
    race = {"id": "20261128-kyoto-11", "cards": [_kei_card()],
            "marks": [{"num": 9, "odds": 1.5}, {"num": 8, "odds": 2.7}, {"num": 10, "odds": 3.6}]}
    result = {"finish": [6, 8, 3], "scratched": [9], "dividends": KYOTO_DIVIDENDS}
    with_scratch = build_results.build_race_result(race, result, apply_refunds=True)
    assert with_scratch["scratched"] == [9]
    assert with_scratch["cards"][0]["spent"] == 100 and with_scratch["cards"][0]["refund"] == 400
    # 市場ベンチマークは凍結時の1・2番人気（9-8）のまま。結果の取消で選び直さず、返還にする
    assert with_scratch["benchmark"]["horses"] == [9, 8] and with_scratch["benchmark"]["refunded"] is True
    # 正式成績の入口（build_results）は返還を適用する
    built = build_results.build_results({"races": [race]}, {race["id"]: result})
    assert built["results"][0]["cards"][0]["refund"] == 400
    # 取消を記録する前に取った結果（scratched が無い）は、これまでどおり採点する
    old = build_results.build_race_result(race, {"finish": [6, 8, 3], "dividends": KYOTO_DIVIDENDS},
                                          apply_refunds=True)
    assert "scratched" not in old and old["cards"][0]["spent"] == 500 and "refund" not in old["cards"][0]


def test_research_scoring_keeps_its_definition_unless_refunds_are_asked_for():
    """事前登録した評価が直接呼ぶ build_race_result は、既定で返還なし（評価の定義を後から変えない）。"""
    race = {"id": "20261128-kyoto-11", "cards": [_kei_card()], "marks": []}
    legacy = build_results.build_race_result(
        race, {"finish": [6, 8, 3], "scratched": [9], "dividends": KYOTO_DIVIDENDS})
    assert "scratched" not in legacy
    assert legacy["cards"][0]["spent"] == 500 and "refund" not in legacy["cards"][0]


def test_summary_leaves_refunds_out_of_spending_and_hit_rate():
    all_refunded = {"char": "gen", "total": 200, "bets": [{"type": "ワイド", "horses": [9, 4], "amt": 200}]}
    race = {"id": "r1", "cards": [_kei_card(), all_refunded], "marks": []}
    race["marks"] = [{"num": 9, "odds": 1.5}, {"num": 8, "odds": 2.7}]
    built = {"results": [build_results.build_race_result(
        race, {"finish": [6, 8, 3], "scratched": [9], "dividends": KYOTO_DIVIDENDS}, apply_refunds=True)]}
    summary = build_results.summarize(built)
    assert summary["overall"]["spent"] == 100 and summary["overall"]["balance"] == -100
    assert summary["by_char"]["kei"]["cards"] == 1 and summary["by_char"]["kei"]["spent"] == 100
    assert summary["by_char"]["gen"]["cards"] == 0 and summary["by_char"]["gen"]["refunded"] == 1
    assert summary["by_type"]["ワイド"]["bets"] == 1 and "馬連" not in summary["by_type"]
    # 凍結時の人気馬が取消になったベンチマークは、購入にも的中率にも入れない
    assert summary["market"]["races"] == 0 and summary["market"]["refunded"] == 1


def test_ui_fixture_summary_matches_adapter():
    """UI（docs/ui/adapter.js の toStats）と同じ fixture で同じ分母・収支になる（tests/test_adapter.js と対）。"""
    fixture = json.loads((ROOT / "tests" / "fixtures" / "refund_results.json").read_text(encoding="utf-8"))
    summary = build_results.summarize(fixture)
    kei, tetsu, gen = (summary["by_char"][c] for c in ("kei", "tetsu", "gen"))
    assert (kei["hits"], kei["cards"], kei.get("refunded")) == (0, 2, 1)
    assert (tetsu["hits"], tetsu["cards"], tetsu["passes"], tetsu.get("refunded")) == (0, 0, 1, 1)
    assert (gen["hits"], gen["cards"]) == (1, 2)
    assert kei["spent"] == 600
    assert summary["overall"]["spent"] == 1600 and summary["overall"]["payout"] == 1600
    assert summary["overall"]["races"] == 3
