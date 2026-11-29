# Japan Cup 2026 data pull (one-off)

Race: 2026-11-29 Tokyo 12R ジャパンC (G1, turf 2400m, 18 runners, post 15:40 JST), netkeiba race_id 202605050812.
Pulled with the repo's own fetchers (`scraper/fetchers/*`), no repo code changed. Times are JST. Per-step status is in `_log.json`.

netkeiba answered many requests with HTTP 400 during this pull, so failed steps were retried. A file was only overwritten when its retry succeeded.

| File | Source | Fetched (JST) | Status |
|---|---|---|---|
| entries.json | `b_shutuba.fetch_shutuba` | 12:53 | ok. 18 entries: 枠, 馬番, 馬名, 性齢, 斤量, 騎手, 調教師, 馬体重, plus the win odds/popularity shown on the page |
| past_runs.json | `c2_shutuba_past.fetch_shutuba_past(n_runs=5)` | 12:53 | ok, with gaps. 18 horses × up to 5 runs. Each run has date, venue, surface, distance, going, class/grade, field size, finish, time, margin (sec), last-3F, impost, jockey and body weight. **The parser does not output race name, passing order or popularity/odds for past runs, so those fields are missing.** |
| histories.json | `c_horse_history.fetch_horse_history(n_runs=10)` | 12:54 | **FAILED.** All 18 horses came back with 0 runs. The horse pages no longer contain `table.db_h_race_results` (the results table seems to be loaded separately now), so the parser finds nothing. The file only holds num/name with an empty `runs` list. |
| odds.json | `b2_odds.fetch_odds` (wide and sanrenpuku re-fetched with `fetch_type_body` + `extract_combo_odds`) | win/place/umaren 12:55, wide/sanrenpuku ~13:00 | ok. Provider time is in `market_meta[*].source_time`. Rows parsed: win 18, umaren 90, wide 147, sanrenpuku 156. **A full table would have 153 umaren and wide combos and 816 sanrenpuku combos, so the API's `init` response looks partial.** |
| training.json | `training.fetch_oikiri_html` + `parse_oikiri_html` | 12:56 | ok. 18 rows of 追い切り evaluation (critic text and A–D grade) for each horse. |
| kyoto2yo_result.json | `f_results.fetch_results` logic (`parse_result_html`) + result table / payout table from the same page | 12:56 | ok. 2026-11-28 京都11R 京都2歳S. race_id 202608050711 confirmed from the 11/28 race list (`id_matches: true`). Contains the finishing order, the full result table (着差, 後3F, 人気, 単勝オッズ, タイム, 馬体重) and every payout type. **Passing order (コーナー通過順) is empty in the page's table.** |

Not stored: raw HTML, URLs with query strings, request IDs.
