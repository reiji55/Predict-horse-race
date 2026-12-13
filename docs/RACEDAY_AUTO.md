# 取得と記録の作業（手元の Mac mini の launchd）

- 書いた日：2026-12-06（2026-12-12 に、取得と記録を全部 Mac mini に移す形に書き直した）
- 書いた人：Claude
- 位置づけ：運用。予想・正式成績・UI・事前登録した評価は変えない。

## なぜ手元の Mac で動かすか

- 2026-12-12 から、GitHub Actions から頼むとリーディング（騎手・調教師）の API が 403 を返す（Mac mini からは取れる）。
  12/12 の予想は騎手・調教師の成績が全頭抜けた。
- GitHub の定時実行（schedule）は、朝の分が数時間遅れたり動かなかったりする（2026-11-14・15、11-28・29、12-06）。
  手元の Mac のタイマー（launchd）は時刻どおりに動く。

そこで **2026-12-13 から、データの取得と記録は全部この Mac mini で行う**。作業の手順は、もとのワークフローの手順・引数・順番・
失敗の扱い・コミットの区切りを写した `scripts/local_jobs.py` の定義に従う（一致はテストで照合する）。
GitHub に残る自動の実行は CI（テスト）と Pages の同期（`manual_pages_data_sync.yml`、main への push で動く）だけ。
取得のワークフローは定時と PR での取得を外し、Mac mini が使えないときに手で動かす非常用（workflow_dispatch）として残した
（GitHub で予想を作ると、リーディングは欠ける）。予想の保険（`run_pipeline_kick.yml`）は外した。

## 何がいつ動くか（土曜・日曜）

| 時刻 | 作業（`scripts/raceday_auto.py`） | もと | 中身 |
|---|---|---|---|
| 06:40（つなぎ直し 08:10・09:40・11:10・12:40・14:10・15:40・17:10） | `odds-live` | run_odds_live.yml | 全レースのオッズ記録。専用の作業ツリー（コード `~/apps/Predict-horse-race-odds`＝始めた時の main、記録 `~/apps/Predict-horse-race-odds-data`＝odds-live ブランチ）と専用のロック（`~/apps/.predict-horse-race-odds.lock`）で、**1つの実行がその日の予定が終わるまで**取り続け、取るたびに odds-live ブランチへ push する。始めと終わりに `{日付}/runs/{run_id}-1.started.json`・`.json` を残す（run_id は始めた時刻）。後の時刻は、動いている・その日をすでに取り終えた（終了コード 3 の終わりの印がある）なら何もしない。途中で止まった実行は終わりの印が無いので、次の時刻が続きを取る。予定が終われば（3）終了コード 0、それ以外は 1 |
| 09:47・10:15・12:47・13:15 | `pipeline` | run_pipeline.yml | 予想パイプライン。今の時刻の分（9:47 か 12:47）の凍結版（pre_race で、その時刻の5分前から今までの凍結、発走前）が対象の全レースにそろっていれば何もしない（10:15・13:15 は作れなかったときの取り直し）。対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める。止める手順（テスト・raw・オッズ観測・予想・品質ゲート）が失敗したら push しない。観測だけの手順は失敗しても進むが、その手順の書きかけは捨てる。公開の前に、対象の全レース（分からなければこの実行で選んだレース）が**この実行で取れ**（raw の取得記録 built、取得の失敗なし）、凍結版がこの実行の中・発走前にできたかを確かめ、足りなければ公開しない（build_raw は取れなかったレースの前回の版を残すため）。push が重なったとき、予想の生成物（raw・predictions・snapshots）がほかの経路で先に変わっていたら送らない。公開できたら、続けて `tickets` を行う。失敗・公開しなかった・対象が分からないときは終了コード 1 |
| 10:05・13:05・14:40 | `tickets` | （Mac mini で始めた作業） | **レースごとに** main の版（SHA）を取り直して固定し、その版だけで判定（凍結版・発走時刻・既存の記録）と券の計算を行い、作った記録がその判定と同じレース・版・凍結版・発走時刻かを照合してから、メインレースの本線の券（chat-ticket-v1）を **レースごとに** commit・push する。push が競合したら、固定した版から origin/main までにそのレースの凍結版か券の記録が変わっていないかを見て、変わっていれば古い券を送らずに失敗（終了コード 1）、変わっていなければ載せ直して送る。一覧が分からない・凍結版の無いレースがある・凍結版がおかしいときは報告して失敗。最後の記録と同じ凍結版・発走まで15分を切ったレースは正常な見送り。commit と push の直前に時計を見直し、発走まで5分を切っていたら送らずにやめる |
| 10:15・10:35・10:55・15:10 | `late-odds` | run_late_odds.yml | 直前の単勝オッズ観測。観測・context・manifest だけをコミットする。手で動かすときは `--week`・`--date` で対象を指定できる |
| 17:00・19:17 | `results` | run_results.yml | 成績集計と研究の採点。成績集計の後、market-mix・portfolio-shadow・edge-v1・チャットの券の確認のそれぞれの後にコミットする（もとと同じ区切り）。後の4つは、送れなくても、そのコミットを取り消して作業ツリーを元に戻せたときだけ次へ進む（もとの continue-on-error。戻せなければ止める）。研究の手順が失敗したときも終了コード 1（もとのワークフローの警告にあたる） |

- main に記録する作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー `~/apps/Predict-horse-race-auto` で行い、1つのロック（`~/apps/.predict-horse-race-auto.lock`）で順番にする。30分待っても取れなければ失敗にする。
- 作業ごとに、始めに origin/main に固定し、前の失敗の書きかけを消す（消せなければ止める）。
- 履歴の浅いクローンでは作業しない。**作業ツリーは、作業の定義と同じ版に固定したまま書き換えない**（自分のコミットを積むだけ）。push が重なったら、fetch した origin/main を1つの版に固定し、自分のコミットの変更だけをその版の上に作り直したコミット（git merge-tree・commit-tree）を送る。ほかの変更とぶつかれば送らない。push が失敗・時間切れになったら、公開先の main を1つの版に固定して読み、送ったコミットが入ったかを確かめる（入っていれば成功）。公開先がはっきり断った（`[rejected]`）ときだけ送り直し、断られ続けたらコミットを取り消して先へ進む（成績集計の後半）。時間切れ・通信の失敗など、断られたと確定できないときは止める。
- 月曜の祝日開催は登録していない。その日は手で動かす（`odds-live --date YYYY-MM-DD`・`pipeline`・`tickets`・`late-odds`・`results`）。

## 手で動かす作業（もとの手動のワークフロー）

リポジトリのフォルダで `.venv/bin/python ~/Library/Application\ Support/weekend3cards/launcher.py …`（入口から動かす。`scripts/raceday_auto.py` を直接動かすと、開発のブランチのコードで本番の記録を作り得るので断る）。`--` のあとはモジュールに渡す引数（渡さなければ、もとの既定）。

| コマンド | もと | 既定 |
|---|---|---|
| `results --week 2026-W42`（`-- --refetch` で取り直し） | run_results.yml・manual_week_results_backfill.yml | 今日の週 |
| `manual base-times -- --venues 阪神 中山` | run_base_times.yml | `--max-courses 6 --start-year 2023 --end-year 2026` |
| `manual history-inventory --week 2026-W40 -- --race-id … --long` | run_history_inventory.yml | `--long` |
| `manual jra-track-archive`（`-- --sample` で読み取りの確認だけ） | manual_jra_track_archive.yml | 過去分をすべて（pypdf が要る） |
| `manual pedigree-backfill -- --limit 200` | manual_pedigree_backfill.yml | `--limit 200` |
| `manual pedigree-verify` | manual_pedigree_verify.yml | |
| `manual training-backfill -- --limit 200` | manual_training_backfill.yml | `--limit 200` |
| `manual training-check -- 202605040811` | manual_training_check.yml（コミットしない） | 2レース |
| `manual quality-reaudit --week 2026-W42` | manual_quality_reaudit.yml | |

上の `manual …` は **main の版で動き、結果を main に公開する**（本番の取り込み）。PR の確認には使わない。

### PR の確認（公開しない）

PR でワークフローが行っていた実ページの確認（血統の並び・調教の見本・JRA 馬場の読み取り）は、開発の作業ツリーで
**PR のブランチを checkout して**、モジュールを直接動かす（コミットも push もしない）。結果を PR にコメントで貼る。

| 確かめること | コマンド（PR のブランチで） | もとのワークフロー（PR のとき） |
|---|---|---|
| 血統の並び | `.venv/bin/python -m scripts.verify_pedigree_layout`（`data/pedigree/c2_layout_check.json` は書き換わるので、貼った後に `git checkout -- data/pedigree/c2_layout_check.json`） | manual_pedigree_verify.yml |
| JRA 馬場の読み取り | `.venv/bin/python -m scripts.backfill_jra_track_archive --sample` | manual_jra_track_archive.yml |
| 調教評価の年ごとの見本 | `.venv/bin/python -m scripts.backfill_training_races --sample 201406040811 201709050911 202006050811 202309050911 202609040811` | manual_training_backfill.yml |
| 調教ページ | `.venv/bin/python -m scripts.check_training_page 202605040811 202609040811` | manual_training_check.yml |

## scenario-frame/v1（12:30、Claude が取消・除外を確かめて作る）

固定の規則（`data/chat_experiments/scenario-frame/rule_v1.md` §2.4–5・§6）は、公式の取消・除外の確認を求め、疑わしいときは作らないことを求める。
単勝オッズの欠けは取消の証拠にならない（取れなかっただけのこともある）。raw と snapshot の馬番の集合が違うときは、
公式の発走前の情報で違いを説明できるまで作らない（§2.4）。

- 2026-12-13 から、公式の確認は Claude が JRA の公式ページ（出馬表・出走取消/競走除外のお知らせ）を読んで行う（運用者の決定）。
  読めない・疑わしいときは作らない。確認した取消・除外は記録のコミットのメッセージに書く。
- Mac mini の launchd から Claude を画面なしで動かす（12:30 ごろ）。取消・除外を確かめてから作り、main に push する：
  `reference_v1.py --repo . --race-id <race_id> --status-confirmed [--scratched <馬番,…>] --author Claude --write`。
  `--scratched` は、確かめた取消・除外があるときだけ渡す（無ければ省く。§2.5）。
- 15:00 の再試行は、12:30 に必要なデータが揃わず **JSON を作れなかったレース**だけ、一度だけ、発走前だけ（§2.8）。
  12:30 に JSON を作れていれば、コミットや push に失敗していても作り直さず、同じ JSON をそのままコミットする。
  発走前に作れなければ、そのレースは記録欠落。
- Claude を動かす設定（プロンプトと launchd の登録）は Mac mini の手元にあり、このリポジトリには入れない。

## 入れ方・外し方

リポジトリのフォルダ（`~/apps/Predict-horse-race`、main を checkout した状態）で：

```
.venv/bin/python scripts/raceday_launchd.py install    # 登録（入れ替え）
.venv/bin/python scripts/raceday_launchd.py status     # 状態
.venv/bin/python scripts/raceday_launchd.py uninstall  # 全部外す
```

- 登録先：`~/Library/LaunchAgents/com.weekend3cards.raceday.*.plist`
- ログ：`~/Library/Logs/weekend3cards/{odds-live,pipeline,tickets,late-odds,results}.log`（1行1件の JSON。odds-live は取得のログもそのまま）
- `status` は、ジョブごとに読み込まれているか・動いているか（pid）・最後の終了コードを出す。
- `install` は、ジョブごとの読み込みの失敗と、最後に launchctl に読み込まれたかの両方を見て、1つでも失敗したら終了コード 1。以前の版で登録した v1 のジョブは外す。マージしただけでは Mac に入らないので、マージ後に `install` と `status` を実行する。
- launchd が動かすのは、リポジトリの外に写した入口（`~/Library/Application Support/weekend3cards/launcher.py`、もとは `scripts/raceday_launcher.py`。`install` が写す）。入口は、ロックの中で origin/main を fetch してその版の**変わらない写し**（`…/weekend3cards/code/{SHA}`）を作り、そこから `raceday_auto.py` を動かす。開発でリポジトリのフォルダのブランチを切り替えても、同時に始まった作業があっても、本番の作業はいつも main の1つの版で動く。main への記録の作業ツリー（と odds-live のコード）も、その写しと同じ版に固定する（作業の定義と、`python -m` で動かすモジュールを同じ版にする）。ロックを取った後に main がその版より進んでいれば（ロックを待つ間にほかの作業が公開したなど）、入口から動かし直し、コードと入力のデータを新しい版にそろえる（続けて3回まで）。券だけは、レースごとに最新の main を取り直す（凍結版と記録の判定のため）。7日より古い写しは消す。python は利用者のリポジトリの `.venv` のもの（依存を変えたときは `.venv` に入れ直す）。
- 作業ツリーの一覧：`-auto`（main への記録）・`-odds`／`-odds-data`（odds-live）。どちらも手では触らない。

## 前提

- Mac mini がスリープしない・ログインしたまま（gh と git の認証がキーチェーンにある）。止まっている間の取得は抜ける（GitHub の保険は無い）。
- `gh auth login` 済み、`git` が HTTPS で push できる。
- `.venv` に requirements-dev.txt が入っている（予想パイプラインは、GitHub Actions と違って依存を入れ直さない）。
- 自動の作業のコミットの名義は、もとの Actions と同じ `weekend3cards-bot <actions@users.noreply.github.com>`（この Mac の git の設定は公開のコミットに入れない）。
