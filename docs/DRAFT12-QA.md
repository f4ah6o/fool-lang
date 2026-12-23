# Draft 12 独立 QA 記録（タスク F）

## 範囲と再現

担当 F（`f-independent-qa`）は実装者テストから独立した
[`qa/draft12_independent.py`](../qa/draft12_independent.py)（チェック本体）、
[`qa/draft12_runner.mjs`](../qa/draft12_runner.mjs)（Node/V8 実行アダプタ）、
[`bootstrap/tests/test_draft12_qa.py`](../bootstrap/tests/test_draft12_qa.py)（unittest 入口）を新規に作成した。
実装ファイル（`gpu/compiler/*`、`bootstrap/__init__.py`、`bootstrap/abi.py`、`spec/`、`README`、`STATUS`）は編集していない。
コミット・push も行っていない。

```sh
# リポジトリ直下、プロジェクトの Python で
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
.venv/bin/python qa/draft12_independent.py --list
.venv/bin/python qa/draft12_independent.py --group A --group A2 --group D --json logs/draft12-qa-report.json
# 実 GPU 群（program_ir / program_wasm が返るようになってから）
.venv/bin/python qa/draft12_independent.py --group M2 --group M3 --group R --json logs/draft12-qa-report.json
# 同じチェックを unittest で（サブプロセス＋タイムアウト）
.venv/bin/python bootstrap/tests/test_draft12_qa.py -v --group D
# チェックごとのタイムアウト（既定 900 秒。実装が返らない場合は FAIL として記録）
FOOL_D12_TIMEOUT=300 .venv/bin/python qa/draft12_independent.py --group M2
```

終了値は **0**（全チェック PASS）、**1**（いずれか FAIL。タイムアウトも FAIL）、
**77**（FAIL はないが `UNAVAILABLE` が 1 件以上）。`UNAVAILABLE` は成功の分母に入れない。
各チェックは独立の子プロセスで実行し、ハングする実装が QA 自体を止めないようにした。

### 独立期待値の出所

- 算術: Python の任意精度整数（`(a * b) & 0xffffffff`、`u32` 折り返し）と手書きの規則表
  （`V1_OP_TABLE = {'+': (10, 0, 1), '*': (20, 0, 2)}`、`V1_TYPE_TABLE = {1: (1, 1, 1), 2: (1, 1, 1)}`）。
- Wasm バイト列: 契約（`docs/DRAFT12-GPU-CONTROL-IR.md`）から手で書いた独立のバイナリ書き手
  `independent_module`（magic、type/function/memory/export/code の順、ULEB/SLEB の最小表現）。
  M2 の 2 関数モジュールはこの書き手の 82 bytes と比較する。
- CPU 正解: `/tmp/fool-stage-baseline/stage2/stage2.wasm`（Stage2）と
  `/tmp/fool-stage-baseline/stage3/stage3.wasm`（Stage3）。両者は凍結された CPU コンパイラで、
  `bootstrap.abi.compile` / `compile_many` を通して使う。GPU の成果物はこの 2 者と
  `qa/draft12_runner.mjs`（Node の組込み `WebAssembly`）で実行する。
- `wasm-validate` / `wasm2wat`（WABT）でモジュールの妥当性とセクション・エクスポートを検査する。
  モジュールのセクション順・エクスポート一覧は `qa/draft12_independent.py` の独立パーサで読む。
- 実装（`frontend`、`seed.evaluate`、`gpu.compiler` の参照実装、`conformance.reference`）を期待値生成に使わない。
  `seed.api.load_rules` は規則表の入力読み出し（共有の v0 リーダー）にだけ使う。

## チェック一覧

| 群 | チェック名 | 内容 | GPU |
|---|---|---|---|
| A | `A.counterexamples` | 指示書 §3 A の 5 反例を旧 `gpu.compiler.control_ir` と `wasm_module_control` に渡す。先頭 3 件は `E0006` で拒否し、位置が CPU 基準 Stage2 のエラー位置（42 / 46 / 28 バイト）と一致。後 2 件は受理、`wasm-validate` 成功、Node で x=0,1 を実行して期待値 {0: 8, 1: 7}。拒否時にモジュール bytes を公開しないことも確認 | 実 GPU |
| A | `A.extra_all_paths` | 手書きの追加 13 例（入れ子 if/else の両枝 return、for 内 return の後ろの return、到達不能文、if 両枝 return の後の文、for が常に return しない場合、空 if、深い入れ子）。CPU 基準と同じ判定・同じ E0006 位置を確認し、受理例は `wasm-validate` と Node 実行（期待値は手計算） | 実 GPU |
| A | `A.mutation_control_ir` | ツリーを編集しないメモリ内変異: GPU の計画の受理/拒否を反転した変異体 5 件を同じ検査関数に通し、5/5 が FAIL することを確認 | 実 GPU |
| A2 | `A2.cpu_baseline_matches_return_model` | 独立の全経路 return モデル（`all_paths_model`、字句解析・文解析・伝播の手書き実装）と CPU 基準 Stage2 を 16 例で比較（受理/拒否と E0006 位置） | CPU |
| A2 | `A2.revert_rule_mutation_fails_checks` | 一時コピーで S の driver の return 規則を元へ戻す（末尾の `cget(w, 38) == 0` 検査と到達不能文検査を無効化）と、変異 S は ce1/ce2/ce3 を受理する（3/3）ことを確認。ツリーは変更しない | CPU |
| M2 | `M2.forward_reference` | 前方参照する 2 関数 `twice` → `quad`（`quad` が先に宣言され `twice` を 2 回呼ぶ）。`program_ir` の関数 ID が宣言順、`calls == [0, 0]`、call 命令の imm が 0、`program_wasm` の単一 Wasm が `wasm-validate` 成功、エクスポート `twice=0, quad=1, memory`。手書きオラクル 82 bytes とバイト一致、CPU 基準とバイト一致、Node で x∈{0,1,7,2^31,2^32-1} の結果が独立計算と一致 | 実 GPU |
| M2 | `M2.negative_and_variant` | 宣言順を逆にした版（call imm が 1）。負例 7 種（未定義呼出 `E0003`、引数個数 `E0002`、重複名 `E0005`、予約名 `memory` `E0005`、直接・相互再帰 `E0006`、引数型 `E0002`）で `program_wasm` が bytes を返さず、計画が `rejected` で診断コードを持つ | 実 GPU |
| M3 | `M3.unmodified_v1_gpu` | 未加工の `language/v1.fool` の UTF-8 バイトをそのまま `program_compile` に渡す。単一 Wasm を `wasm-validate`、セクション順（type, function, memory, export, code）、公開 8 関数の宣言順エクスポート（`op_rows, op_at, meaning_of, type_rows, type_at, type_of, mul32, eval_ref`）と `memory` を確認。8 関数すべての呼び出しを (a) GPU 成果物、(b) CPU Stage2、(c) CPU Stage3、(d) 独立 Python 期待値の 4 者で比較。`mul32` は固定境界 20 値の全 400 組＋固定乱数 850 組＝**1,250 組**。ほかの関数も表・列・意味・型・eval の和/積を網羅。失敗した入力は分母から外さない | 実 GPU |
| R | `R.precedence_flip_restore` | `language/v1_precedence_flipped.fool` を `load_rules` で読み、`+` と `*` の優先順位が反転した規則表で `x + 2 + 3 * 4` などが `(x+2+3)*4` として計算されること、`v1` 規則表へ戻すと最初のモジュールとバイト一致することを確認 | 実 GPU |
| R | `R.variant_renamed_reordered_commented` | 識別子変更（`prec`→`pick`, `mix`→`blend`）、宣言順変更、コメント挿入の変種で意味が保たれ、エクスポートが宣言順であることを確認。名前だけを変えた版のバイト列が名前以外同一であることも記録（名前キーのハードコード排除） | 実 GPU |
| R | `R.v1_renamed_identifiers` | `language/v1.fool` の QA コピーで `mul32`→`product32`、`eval_ref`→`evaluate_op`、引数・局所名（`a,b,acc`→`left,right,total`）を一括改名。GPU 成果物が新名前で 8 関数すべて独立期待値と一致することを確認（v1 固有のハードコード排除） | 実 GPU |
| R | `R.v1_rule_table_input` | 同じ v1.fool を 2 回 `program_wasm` でコンパイルし、同一バイト列になる（決定性）こと。規則表が入力として使われ、`v1.fool` の表関数はソース内データとして同じ結果になることを記録 | 実 GPU |
| D | `D.stage_fixed_point` | `python -m bootstrap.stage --out <tmp> --json` を実行し、Stage2 と Stage3 の生バイト一致、サイズ・SHA-256 が manifest と一致、`overall_status == success` を確認 | CPU |
| D | `D.node_only_distribution` | `python -m bootstrap.dist --out <tmp> --json` で配布物を生成。`host10.mjs` が含まれないこと、`compiler.wasm` が manifest の Stage2 と一致することを確認。別のクリーンディレクトリへ配布物だけコピーし、Node のみ（PATH は Node のディレクトリだけ、`PYTHONPATH=""`）で `launcher.mjs` を使い S を再構築。再構築バイト列が配布 `compiler.wasm` と一致、`wasm-validate` 成功、未見プログラム `qa_unseen(x) = 3x + 11` の実行結果が独立計算と一致。負の対照（欠落 Wasm は exit 2、空 PATH でも Node 直接実行は exit 0） | CPU |

## 実測結果

### 最終実行（2026-12-23 20:33:57 JST）— A / A2 / D の 7 チェックが PASS

コマンド: `.venv/bin/python qa/draft12_independent.py --group A --group A2 --group D --json logs/draft12-qa-report.json`
（チェックごとのタイムアウト 900 秒、終了値 **0**、`counts = {"PASS": 7, "FAIL": 0, "UNAVAILABLE": 0}`）。
生のデータは [`logs/draft12-qa-report.json`](../logs/draft12-qa-report.json)（`schema: fool-draft12-qa/1`、各チェックの詳細データ `data` を含む。未実行の M2/M3/R は選択していないため `checks` に含まれない）。

| チェック | 状態 | 秒 | 実測の要点 |
|---|---|---:|---|
| `A.counterexamples` | PASS | 27.7 | ce1/ce2/ce3: `rejected`, `E0006` at 42/46/28（CPU Stage2 `error=6, position=42/46/28`）、モジュール bytes なし。ce4/ce5: `ok`、63/62 bytes、`wasm-validate` 成功、Node 値 {0: 8, 1: 7} |
| `A.extra_all_paths` | PASS | 22.4 | 12 例を厳密照合（受理 7・拒否 5）、`else if` 1 例は既知の未対応として `known_gaps` に記録（分母外） |
| `A.mutation_control_ir` | PASS | 14.1 | 反転変異 5/5 が FAIL |
| `A2.cpu_baseline_matches_return_model` | PASS | 0.14 | 独立モデルと CPU Stage2 が 16 例で一致（CPU のみ） |
| `A2.revert_rule_mutation_fails_checks` | PASS | 0.65 | 変異 S 56,380 bytes、SHA-256 `b4100f85…85ba7`、負例 3/3 が変異体で受理（CPU のみ） |
| `D.stage_fixed_point` | PASS | 12.4 | Stage1 56,423 bytes、Stage2 = Stage3 = 85,233 bytes、SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`、`overall_status=success` |
| `D.node_only_distribution` | PASS | 21.1 | 配布 `compiler.wasm` 85,233 bytes（同 SHA-256）、Node のみの再構築が生バイト一致、未見プログラム SHA-256 `5ccc0a5b…c14ba` の値 `[11, 14, 32, 311, 2147483659, 8]`、欠落 Wasm exit 2、空 PATH exit 0 |

**未実行（成功の分母に数えない）**: `M2.forward_reference`、`M2.negative_and_variant`、`M3.unmodified_v1_gpu`、
`R.precedence_flip_restore`、`R.variant_renamed_reordered_commented`、`R.v1_renamed_identifiers`、`R.v1_rule_table_input`
の 7 チェックは、B の `gpu/compiler/program_ir.py` が未達（split カーネルは約 6.4 秒でコンパイルされるが、最小の
`fn f()->u32 { return 1 }` でも `E0001` 23..24 を返す。Metal の誤コンパイルと疑われる）ため実行していない。
lead が未達テストを `gpu/compiler/tests/pending/` に移し、`ci.yml` の gpu-optional も A 群だけに絞っている。
再開コマンド（修正後）:

```sh
FOOL_D12_BASELINE=/tmp/fool-stage-baseline .venv/bin/python qa/draft12_independent.py --group M2 --group M3 --group R --json logs/draft12-qa-report.json
```

### 2026-12-23 19:14 JST の実行（A / A2 / D、ローカル実 GPU、参考）

- `A.counterexamples` **PASS**（5/5）: ce1/ce2/ce3 は `status=rejected`、`E0006` の start が 42/46/28、CPU Stage2 の `error=6, position=42/46/28` と一致。ce4/ce5 は `status=ok`、モジュール 63/62 bytes、`wasm-validate` 成功、Node 実行値 {0: 8, 1: 7}。拒否例のモジュール bytes は None。
- `A.extra_all_paths` **PASS**（13 例中 12 例を厳密に照合、1 例は既知の未対応として記録）: 受理 7 例（nested_if_both_branches、for_with_return_then_trailing_return、nested_for_zero_outer、return_inside_for_if、single_return、empty_if_body_then_return、deep_nested_return_in_both_branches）はモジュール生成・`wasm-validate`・Node 実行が独立計算と一致。拒否 5 例は CPU と同じ `E0006` 位置（順に 60/72/60/28/60/46）。既知の未対応: `else if` チェーン（CPU は受理）を旧 Draft 11 `control_ir` は `E0001` で拒否する。Draft 12 の `program_ir` は `else if` を入れ子 if に変換する契約なので M3 の v1.fool で別に検証する。この 1 例は成功の分母に数えない。
- `A.mutation_control_ir` **PASS**: 反転変異 5/5 が検査に FAIL。
- `A2.cpu_baseline_matches_return_model` **PASS**（16 例、CPU のみ）: 独立モデルの受理/拒否と E0006 位置が Stage2 と全件一致。
- `A2.revert_rule_mutation_fails_checks` **PASS**（CPU のみ）: 変異 S 56,380 bytes（SHA-256 `b4100f85…85ba7`、コンパイル 0.29 秒）で ce1/ce2/ce3 が 3/3 受理され、戻した規則が検査で落ちることを確認。
- `D.stage_fixed_point` **PASS**: Stage1 56,423 bytes、Stage2 = Stage3 = **85,233 bytes**、SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`、`overall_status=success`、12.4 秒。
- `D.node_only_distribution` **PASS**: 配布物 `README.md, SHA256SUMS, compiler.fool, compiler.wasm, launcher.mjs, manifest.json`。`compiler.wasm` 85,233 bytes、SHA-256 `50af6458…dc72`、ソース S の SHA-256 `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446`。Node のみの再構築 4.7 秒で配布 `compiler.wasm` と生バイト一致。未見プログラム 139 bytes（SHA-256 `5ccc0a5b…c14ba`）の値 `[11, 14, 32, 311, 2147483659, 8]`（x=0,1,7,100,2^31,2^32-1）。欠落 Wasm exit 2、空 PATH exit 0。配布ビルド 17.6 秒。
- この時点の生データは一時ファイル `/tmp/fool-d12-a.json`・`/tmp/fool-d12-a2.json`・`/tmp/fool-d12-d.json` に記録した。リポジトリの [`logs/draft12-qa-report.json`](../logs/draft12-qa-report.json) は上記の最終実行（7 チェック）で置き換えた。

### 最終状態（2026-12-23 20:25 JST）— M2/M3/R は未達

- `M2.forward_reference`、`M2.negative_and_variant`、`M3.unmodified_v1_gpu`、`R.*` は **未達（FAIL / 成功の分母に数えない）**。
  `gpu/compiler/program_ir.py` は split カーネル（init / stmt_step / parse_expr を gmeta で切り替え、状態を storage buffer に置く）に書き換わり、Metal の `create_compute_pipeline` は約 6.4 秒で完了するようになった。
  しかし式カーネル内の制御フローが Metal に誤コンパイルされると見られ、最小の `fn f()->u32 { return 1 }` すら `program_ir` が `status="rejected"`, `E0001 (23..24)` を返す。したがって M2/M3/R は実行しても成功せず、**PASS として扱わない**。
  未達の 35 methods は `gpu/compiler/tests/pending/test_program_ir.py`、M3 のエンドツーエンド試験は `gpu/compiler/tests/pending/test_v1_end_to_end.py` に保存し、自動検出から外している（PASS ではない）。
  再開コマンドは `gpu/compiler/tests/pending/README.md` を参照。最小再現は `/tmp/min_repro.py`（一時ファイル、リポジトリ外）。
- 独立 QA の A/A2/D は 7 チェック PASS（最終実行 20:33:57 JST、終了値 0）。M2/M3/R の 7 チェックは未実行であり、成功の分母にも失敗の分母にも入れていない。実装が未達のため実行していない（実行すれば FAIL になる見込み）。

## CI

`.github/workflows/ci.yml` は 2 ジョブのまま。

- **cpu-required**（GPU なし）: `Draft 12 independent QA on CPU` ステップを追加し、
  `python qa/draft12_independent.py --group D --json "$RUNNER_TEMP/draft12-cpu.json"` を実行する。
  `python -m bootstrap.stage --json` と `python -m bootstrap.dist` を呼ぶだけで、wgpu/NumPy を import しない（D 群は `gpu.compiler` を import しない）。
  exit 77 は失敗になる。既存の Draft 11 ステップ・配布物ステップは変更していない。
- **gpu-optional**（任意、`[self-hosted, gpu]`、workflow_dispatch の `gpu` 入力か PR の `gpu` ラベル）:
  `Draft 12 independent QA on real GPU (group A only; M2/M3/R pending)` ステップを追加し、現時点では PASS している **A 群だけ**を
  `python qa/draft12_independent.py --group A --json "$RUNNER_TEMP/draft12-gpu.json"` で実行する（A 群は CPU 基準 Stage2 を
  `bootstrap.abi` 経由で使う。既定の `/tmp/fool-stage-baseline` が無い場合は `FOOL_D12_BASELINE` を設定する必要がある）。
  M2/M3/R は `program_ir` 未達のため意図的にこのステップから外している（未達を必須成功として扱わない）。
  修正後の再開コマンドは
  `FOOL_D12_BASELINE="$RUNNER_TEMP/fool-d12-baseline" python qa/draft12_independent.py --group M2 --group M3 --group R`。
  CPU 必須ジョブは実 GPU を必要とする A/M2/M3/R を実行しない。任意 GPU ジョブの skipped は必須成功として扱わない。
  ローカルで実 GPU 群を再実行するときは、`FOOL_D12_BASELINE=/tmp/fool-stage-baseline` を指定する。
- cpu-required の Lean proofs ステップには `lean proofs/ReturnPaths.lean` を追加し、`check.py` の Lean ループも同じく 5 証明を実行する。
  2026-12-23 20:33 JST に `lean proofs/ReturnPaths.lean` は終了値 0 で成功することを確認した。

## 限界・未確認

- A/A2/D の PASS は実 GPU（wgpu Metal）と Node、WABT を実際に実行した結果である。M2/M3/R は未達であり、PASS に数えない。
- `A.extra_all_paths` の `else if` 1 例は Draft 11 `control_ir` の既知の未対応（`E0001`）であり、成功の分母から外している。Draft 12 の `program_ir` でも `else if` の最終検証は未実施（実装が未達のため）。
- `A2.revert_rule_mutation_fails_checks` は S を一時コピーで変異させて変異 CPU コンパイラを作る（ツリー不変）。変異体が負例 3 件を受理することを確認するもので、正例の値までは検査しない。
- `R.v1_renamed_identifiers` は識別子の一括改名（`mul32`→`product32` ほか）のみ。行コメントは触れていない。
- 配布物検査は別ディレクトリ＋Node のみ＋空 PATH で行うが、OS コンテナによる完全隔離やネットワーク遮断は証明しない。
- M3 用に用意した `mul32` の 1,250 組（固定境界 20 値の全 400 組＋固定シード乱数 850 組）と、ほかの 7 公開関数のケース表は、M3 未実行のためまだ実装と照合していない。
- CI の YAML はローカルで Ruby の YAML パーサで構文検査済み。GitHub Actions 上の実行は lead の push 後でないと確認できない。
- `lean proofs/ReturnPaths.lean`（担当 G の Draft 12 証明）は 19:29 JST 時点では失敗していたが、20:33 JST に再実行して終了値 0（成功）を確認した。QA は証明を編集していない。
- 最終実行では A/A2/D の 7 チェックのみを選択した。M2/M3/R の 7 チェックは未実行のため、レポートの `counts` に含まれない（`UNAVAILABLE` としても数えていない）。全体を選択して実行すると、program_ir のハングはチェックごとのタイムアウトで FAIL になる。
