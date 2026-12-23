# 統合記録 ｜ 草案12（2026-12-23）

実行基点はリポジトリ直下。Draft 12 は、Draft 11 の固定点・ABI v2・配布物を維持したまま、GPU 制御フローの全経路 return 判定を修正し（A）、複数宣言・呼び出し・複数シグネチャ向けの GPU エンコーダを追加し（C）、通常の `bootstrap.run` を ABI v2 に統一し（D）、全経路 return 判定の Lean 健全性証明を加えた（G）。**GPU フロント `program_ir`（B）は未達**で、実 GPU で未加工 `language/v1.fool` 全体を単一 Wasm にすること（M3）と前方参照二関数（M2）は完成していない。未達を PASS に読み替えない。数値・ハッシュは実行ごとの manifest とレポートを正とし、固定期待値にしない。Draft 11 以前の記録は下の過去節に残す。

## 到達と未達

| 項目 | 到達（実装または実測） | 未達・境界 |
|---|---|---|
| A: GPU 制御フローの全経路 return | `gpu/compiler/wgsl.py` の `_CF_HELPERS` に `blk_ret` と root frame を導入。`return` 後の文は E0006（文の開始バイト）、`else` のない `if` と `for` は確実に return しないと扱い、関数末尾までに return しなければ E0006（本体末尾 `}` の開始バイト）。末尾の `unreachable,end` は型整合のためだけに残す。新規 [test_control_flow_d12.py](../gpu/compiler/tests/test_control_flow_d12.py) 20 tests、既存 20 tests と合わせて 40 tests OK（A 報告、lead が既存 20 tests を再実行） | `else if` の Wasm への lowering は Draft 11 由来の不正が残る（判定は CPU と一致するがモジュールは無効）。読み取り専用代入・範囲外リテラルの診断コードは CPU と差が残る |
| B: GPU 複数宣言・名前解決・呼び出し・再帰 | [program_ir.py](../gpu/compiler/program_ir.py) に split カーネル（init / stmt_step / parse_expr、状態は storage buffer）を実装。Metal で約 6.4 秒でコンパイル・実行できる。宣言カーネル・呼び出しグラフ・ビットセット推移閉包・fixup は動作 | **未達**。式カーネルの制御フローが Metal に誤コンパイルされると見られ、最小 `fn f()->u32 { return 1 }` を `E0001 (23..24)` と誤拒否する。35 methods の試験は未通過で [pending/](../gpu/compiler/tests/pending/README.md) に保存 |
| C: GPU 複数シグネチャ Wasm 符号化 | [program_wasm.py](../gpu/compiler/program_wasm.py) に GPU エンコーダと独立 CPU 参照を実装。注入計画 12 tests OK（call 前後参照、0/3 引数、7/8/9/128/129 locals、i32.const SLEB 境界、call 先 0/128、関数数 63/64/65/127/128/129、名前長 127/128、body 長 127 境界）。call 付き複数関数で参照とバイト一致・`wasm-validate`・Node 実行を lead も確認 | `program_compile`/`program_wasm` のソースからの経路は B に依存し未達。v1.fool の GPU エンドツーエンドは未実行（未達）。wgpu 0.33/naga の可変長 ULEB ループ誤コンパイルを避けるため、フレームカーネルは 5 バイト分岐なしの直線コードで書く |
| D: 通常 API の ABI v2 統一と能力分離 | [bootstrap/__init__.py](../bootstrap/__init__.py) の `run` を `host10.mjs` + `compile_v2` に統一。旧経路は `run_legacy`、`document=True` は `run_document` に明示分離。`host.mjs` を物理的に外した隔離コピーで通常経路が動く回帰を追加。`compile_pure` / `check_purity` は ADR §13 の実験モード（既定 ABI 不変）。[test_draft12_api.py](../bootstrap/tests/test_draft12_api.py) 21 tests OK（lead 再実行）。D の全 bootstrap 群は 267 tests OK（D 報告）。独立 QA の D（Stage2=Stage3 85,233 bytes、Node 単独配布・再構築）PASS | 能力分離の採用は Astra の判断待ち。purity は生成 Wasm の解決済み呼び出し先に基づく実験モードで、停止性や全入力の純粋性を証明しない |
| E: 次の実ソースと並列性 | [DRAFT12-E-NEXT-SOURCE.md](DRAFT12-E-NEXT-SOURCE.md) に `bootstrap/lexer.fool` の宣言・依存・使用構文の棚卸し、Draft 11 経路の実 GPU 測定（1 大関数・8/64/128 関数）、gid.x の担当範囲（フロントは関数ごとに 1 invocation、関数内は逐次、エンコーダは命令/関数ごと）、最初の未対応入力（`bool` 戻り値・`[u32]` 仮引数・`len`/添字）を記録 | Draft 12 プログラム経路での再測定は B 未達のため未実行。配列・`len`・境界検査付き添字の実装は未着手 |
| F: 独立 QA・CI・配布物 | [qa/draft12_independent.py](../qa/draft12_independent.py) 等を追加。A/A2/D は PASS（A の 5 反例と入れ子、CPU モデル照合、変異 5/5 kill、Stage 固定点、Node 単独配布）。CI CPU 必須に D 群と `ReturnPaths` を追加、任意 GPU ジョブは PASS している A 群のみに限定 | M2/M3/R は B 未達のため FAIL/未実行。成功の分母に入れない。未達試験は自動検出外の [pending/](../gpu/compiler/tests/pending/README.md) に保存 |
| G: Lean と開発ツール | [ReturnPaths.lean](../proofs/ReturnPaths.lean) を Lean 4.24.0 の実カーネルで検査し終了値 0。`sorry`/`admit`/独自公理なし。`alwaysReturns_sound` の依存公理は `[propext]` のみ。モデルは `ret/assign/seq/ite/forLoop` と `alwaysReturns`/`WF`/`Run` | CPU frontend/LSP/Linter/Formatter の v1.fool 対応は未実施（既存の式関数範囲を維持）。Lean は手書きモデルの健全性で、実装との対応や完全性は証明しない |
| M2/M3: 未加工 v1.fool 全体 | GPU エンコーダは注入計画で複数関数・call・複数シグネチャを実証 | **未達**。`program_ir` が全入力を E0001 で誤拒否するため、M2 の前方参照二関数も M3 の未加工 `language/v1.fool` も GPU で Wasm にできない。CPU Stage2/3 の固定点と配布物は従来どおり PASS |

## A の変更前後（実 GPU、CPU Stage2 基準と照合）

| # | ソース | 変更前 | 変更後 | CPU Stage2 |
|---|---|---|---|---|
| 1 | `if x == 1 { return 7 }`（else なし） | ok、59 B のモジュールを公開 | **rejected E0006 @42–42**、functions []、モジュール非公開 | rejected error 6 @42 |
| 2 | `for i in 0..x { return i }` | ok、83 B を公開 | **rejected E0006 @46–46** | error 6 @46 |
| 3 | `return x return 1` | ok、54 B を公開 | **rejected E0006 @28–28** | error 6 @28 |
| 4 | `if x == 1 { return 7 } else { return 8 }` | ok、63 B | **ok**、63 B、`wasm-validate` 成功、Node x=0,1 → [8,7] | accepted |
| 5 | `if x == 1 { return 7 } return 8` | ok、62 B | **ok**、62 B、`wasm-validate` 成功、Node x=0,1 → [8,7] | accepted |

追加で、`if/else` 両枝 return の後の文（E0006 @60）、入れ子 `if/else` 両枝 return（受理・実行）、`for` 内 return の後の `return`（受理・実行 [9,0,0]）、片枝のみ代入（E0006 @65）、`else if` チェーンの判定（CPU と一致、Wasm lowering は未対応）を確認した。

## B / M2 / M3 の未達内容と再開手順

- 症状: `gpu.compiler.program_ir("fn f()->u32 { return 1 }", rules)` が `status="rejected"`、`diagnostics=[{"code":"E0001","start":23,"end":24}]` を返す。`language/v1.fool` も同様に拒否される。
- 切り分け: 最小の独立カーネルで `tok_kind[i]` をループ内から読む実験は正しく動く（`/tmp/min_repro.py`、一時ファイル）。split フロントの `parse_expr` は 1 回目のリテラル処理までは進むが、その後の分岐・ループが Metal バックエンドで誤コンパイルされると見られる（デバッグ書き込みが着地しない、実行不能な診断位置が出る）。`create_shader_module` + naga の検査は 0.0 秒で通るため、naga 前段ではなく Metal のコンパイル結果の問題。
- 到達している土台: GPU phase 1 字句解析、宣言カーネル、呼び出しグラフ、ビットセット推移閉包、fixup、split フロントのホスト駆動ループ（init → stmt_step ↔ parse_expr）、`program_wasm` の注入計画エンコーダ。
- 未達試験: [gpu/compiler/tests/pending/test_program_ir.py](../gpu/compiler/tests/pending/test_program_ir.py)（35 methods）、[pending/test_v1_end_to_end.py](../gpu/compiler/tests/pending/test_v1_end_to_end.py)。自動検出から外しており PASS ではない。
- 再開コマンド:
  ```sh
  export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
  .venv/bin/python -c "from seed.api import load_rules; from gpu.compiler import program_ir; print(program_ir('fn f()->u32 { return 1 }', load_rules()))"
  .venv/bin/python -m unittest discover -s gpu/compiler/tests/pending -t . -p 'test_program_ir.py' -v
  .venv/bin/python qa/draft12_independent.py --group M2 --group M3 --group R
  ```
- 次の最小手: 式カーネルをさらに小さな ping-pong カーネル（atom と operator/reduce）に分けるか、Metal が誤コンパイルしない制御構造へ書き直す。`program_ir` が `ok` を返すようになったら pending 試験を `gpu/compiler/tests/` 直下へ戻し、`program_wasm.TestInjectedProgramEncoder` と合わせて v1.fool のバイト一致・全公開関数の CPU Stage2/3 比較・独立 QA の M2/M3/R を実行する。

## ローカル検証（最終）

- `gpu.compiler` テスト検出: 実行結果は下の「最終検証ログ」を正とする。未達試験は pending へ移し、検出される全試験が PASS する状態にする。
- `bootstrap.tests.test_draft12_api`: 21 tests OK（lead 実行）。
- `lean proofs/ReturnPaths.lean`: 終了値 0、ログ [proofs/logs/ReturnPaths.lean.log](../proofs/logs/ReturnPaths.lean.log)。
- `python check.py`（2026-12-23 20:39〜21:46 JST、1 回目）: **36 PASS / 1 FAIL / 0 UNAVAILABLE、終了値 1**。FAIL は `gpu.compiler` のみで、check.py 実行中に GPU テストの子プロセスが 31 分超応答しなかったため lead が kill した（exit -9、1885.394 秒）。同じ 146 テストを別途 `python -m unittest discover -v -s gpu/compiler/tests -t .` で実行すると **146 tests OK、929.156 秒、終了値 0**（[logs/gpu.compiler-standalone-d12.log](../logs/gpu.compiler-standalone-d12.log)）。`logs/summary.json` は check.py の 1 回目の記録であり、gpu.compiler の FAIL を PASS に書き換えていない。他 36 群（probe、seed、bootstrap 5 群、stage、host10、draft10/11 QA、purity、ABI、distribution、frontend、tooling、targets、Lean 6 本、integration、hardware、conformance、p1、e04、mutations 13/13 kill）はすべて PASS。
- 備考: `gpu.compiler` は実 GPU の Metal シェーダコンパイルを含み、この環境ではメモリ逼迫時に実行時間が大きく変動した。check.py の再実行は未実施。CI の CPU 必須ジョブは GPU テストを含まないため、下の CI は成功している。
- 独立 QA（`qa/draft12_independent.py --group A --group A2 --group D --json logs/draft12-qa-report.json`、2026-12-23 20:33 JST）: **PASS 7 / FAIL 0 / UNAVAILABLE 0**、終了値 0。内訳: A.counterexamples、A.extra_all_paths（12 厳密 + 既知の else-if 1 を分母外）、A.mutation_control_ir（5/5 kill）、A2 モデル 16/16、A2 反転規則変異、D.stage_fixed_point、D.node_only_distribution。M2/M3/R の 7 チェックは未実行（B 未達のため）で成功の分母に入れない。詳細は [docs/DRAFT12-QA.md](DRAFT12-QA.md) と [logs/draft12-qa-report.json](../logs/draft12-qa-report.json)。
- Stage / 配布物: D の独立 QA で Stage1 56,423 bytes、Stage2 = Stage3 = 85,233 bytes、SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`、`overall_status=success`。Node のみの配布再構築は配布 `compiler.wasm` と生バイト一致、未見プログラム実行も成功（D 報告・QA D PASS）。数値は実行ごとの manifest を正とする。
- 環境: macOS 26.5.2 arm64、Apple M4、wgpu 0.33.0 / Metal、Node 26.15.1、wasm-validate 1.0.42、Lean 4.24.0、Python 3.13.18。

## CI（GitHub Actions）

- 実装到達 SHA `2f4e6d900a910b15d7e87b4effc08397164e1ca0` を `git push origin HEAD:main` で main に送り、`git ls-remote origin refs/heads/main` で一致を確認した。
- この SHA の Run [51329688470](https://github.com/f4ah6o/fool-lang/actions/runs/51329688470) を `gh run view` で完了まで追跡し、**CPU required (no GPU): success**、任意の **Optional real GPU hardware: skipped** を確認した。skipped は成功に含めない。CPU 必須ジョブは Draft 12 の独立 QA D 群、ReturnPaths.lean、既存の全 CPU 回帰・Stage・配布・適合・変異を含んで成功した。
- 最終文書・ログのみを追加する後続コミットの Run も追跡し、最終回答に SHA と URL を示す。Draft 11 以前の Run は流用しない。

## 残存ホスト処理

- GPU プログラム経路の CPU は UTF-8 符号化、バッファ確保・転送、dispatch 提出、読み戻し、JSON 整形のみ。GPU エンコーダは全バイトを GPU が書く（注入計画試験で確認）。
- `program_ir` のホスト駆動ループはカーネルの完了と `pending` 状態の読み戻しだけを行い、字句・構文・名前解決・型判定・局所割当・命令生成は GPU カーネル内にある。ただし `program_ir` 自体が未達なので M3 の成功経路としては成立していない。
- 通常の CPU コンパイル（Stage1/2/3）は従来どおり fool 製コンパイラ（C0 は Stage1 のみ）で、GPU プログラム経路とは別系統。`bootstrap.run` は host10 と ABI v2 だけを使う。
- 独立 QA の期待値計算、`wasm-validate`、Node 実行、Lean 検査はホスト側の検証工程であり、コンパイル判断ではない。

---

# Draft 11 の記録（過去）｜ 2026-12-23

実行基点はリポジトリ直下。Draft 11 は、Draft 10 の固定点を保ったまま、ABI v2 と host10 の高水位再利用、Node だけの配布物、容量モデルの Lean 証明を追加し、実 GPU の Apple M4 / Metal で未加工 `mul32` から完成 Wasm と Node 実行までを通した。数値・ハッシュは実行ごとの manifest とレポートを正とし、固定期待値にしない。Draft 10 の記録は下の過去節に残した。

## 到達と未達

| 項目 | 到達（実装または実測） | 未達・境界 |
|---|---|---|
| ABI v2・容量の事前検査 | `compile_v2(input, workspace, scratch)` と `scratch_required`、`MAX_SOURCE_BYTES = 4,194,304`、上限超過の `0xffffffff`。旧 `compile` は互換のため残す。正本は [DRAFT11-ABI.md](DRAFT11-ABI.md) | 呼び出し側が入力・ワークスペース・scratch を非重複・有効な線形メモリ内に配置する契約。v1 は毎回 `memgrow` で成長する。文書モードの独立宣言契約は変えない |
| 同じインスタンスの反復 | host10 は v2 だけを使い、呼び出し前に足りないページだけを確保。scratch を毎回初期化し、呼び出し中の成長を拒否。独立 QA は同一インスタンスの混合 **1,227 回**を新規インスタンスと照合し、1 ページのまま最大通過後の **1,209 回**も不増。詳細は [docs/DRAFT11-QA.md](DRAFT11-QA.md) と [実測レポート](../logs/draft11-qa-report.json) | 一般の入力の正当性や時間の上限を主張しない。使用領域は実装の上限式に従う |
| Node だけの配布物・自己再構築 | `bootstrap.dist` が Stage2 `compiler.wasm`、S `compiler.fool`、`launcher.mjs`、`README.md`、manifest、SHA-256 を生成。配布テストと独立 QA が別ディレクトリの再構築・未見実行・負の対照を検査 | ビルドには開発環境の Python・C0・MoonBit・Node が必要。成果物は全入力の正しさの証明ではない。CI の成果物取得と実結果は下の実行節 |
| 純粋性・能力分離 | 直接・間接の線形メモリ副作用、memgrow、組込みのシャドウを特徴付け。`test_purity.py` は 8 tests OK。ADR §13 に `program` / `compiler` 案 | **提案は未実装で Astra の判断待ち**。既定の `compile` / `compile_v2` と Stage の意味は変えない。名前だけの検査で通常ソースの純粋性を保証しない |
| Lean 容量モデル | [CapacityBounds.lean](../proofs/CapacityBounds.lean) を Lean 4.24.0 の実カーネルで検査、3 定理、`sorry` なし。公理と範囲は [proofs/README.md](../proofs/README.md) §6 | 証明は Lean の `Nat` モデル。Wasm 実装の対応・割当・メモリ安全・全入力のコンパイル正しさは独立の範囲 |
| GPU 制御フロー・mul32 | 実 GPU の `control_ir` から `control_wasm` まで、未加工 `mul32`（153 bytes）を 37 命令・13 dispatch で **116 bytes** の Wasm にし、独立参照とバイト一致、`wasm-validate` 成功、Node で 1,200/1,200 組一致。独立 QA は別に 1,110/1,110 組一致。`gpu.compiler` 114 tests OK。仕様は [DRAFT11-GPU-CONTROL-IR.md](DRAFT11-GPU-CONTROL-IR.md) | 実機確認は抽出した未加工 `mul32` と境界ケース。`v1.fool` 全体（呼び出し）、`else if`、8 local スロット超は未対応。診断は粗い。S 全体の GPU セルフホストは未達 |
| CPU フロント・編集支援 | Draft 10 の式関数範囲を維持 | CPU・LSP・Formatter・Linter は S 全体を受理しない。GPU 制御経路が CPU の受理範囲を広げるわけではない |

## 今回の実測（2026-12-23、ローカルの作業ツリー）

### Stage と固定点

最終 manifest（`/tmp/fool-final-stage.json`、終了値 0、schema `fool-stage-manifest/2`）で確認した。manifest は実行ごとに生成される記録で、追跡された凍結ログや入力を上書きしない。

| 段 | 生成元 | サイズ | SHA-256 |
|---|---|---:|---|
| S | `bootstrap.compiler_source()`（6,827 行） | 324,257 bytes | `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446` |
| Stage1 | C0(S) | 56,423 bytes | `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c` |
| Stage2 | Stage1(S) | 85,233 bytes | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |
| Stage3 | Stage2(S) | 85,233 bytes | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |

`overall_status=success`、`self_hosted=true`。`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` はすべて `ok`。各段の `wasm-validate` は成功。Stage2/3 は同じ S から v2 の host10 経路で別々に生成し、生バイト一致。Stage1 の生成に C0 を使うが、Stage2/3 の言語処理には C0・MoonBit・旧 host.mjs を使わない。S のサイズ・ハッシュは固定期待値にはしない。

### 回帰試験と Lean

件数は試験定義と実際の unittest 出力を区別して記録する。スキップや未実行を PASS に数えない。

| 入口 | ローカル実行の結果（実測） | 対象 |
|---|---|---|
| `bootstrap.tests.test_draft11_abi` | 13 tests、OK、終了値 0 | 上限・sentinel、汚れた scratch、再利用、小→大→小、過小容量、手動 capacity 迂回、v1 の区別、host10 |
| `bootstrap.tests.test_purity` | 8 tests、OK、終了値 0 | 直接・間接の副作用、memgrow、利用者宣言と組込みのシャドウ、S の五プリミティブ使用 |
| `bootstrap.tests.test_host10` | 58 tests、OK、終了値 0 | モック、実ドライバ、CLI、隔離実行、v2 高水位。WABT 不在ではモックの検証 1 件を skip する条件付き定義 |
| `bootstrap.tests.test_stage` | 28 tests、OK、終了値 0 | Stage 判定とテストダブル |
| `lean proofs/CapacityBounds.lean` | 実カーネル、終了値 0 | 3 定理。依存公理と範囲は proofs/README.md §6 |
| `bootstrap/tests/test_distribution.py` | 11 tests、OK、終了値 0 | 配布物の内容、Node だけの再構築・未見実行、負の対照。独立 QA も Stage2 85,233 bytes の一致を確認 |
| `bootstrap/tests/test_draft11_qa.py` | 11 tests、OK（78.178 秒、skip なし、終了値 0）。83 長さの容量照合、混合 1,227 回、配布物再構築、GPU 1,110 組。詳細は [docs/DRAFT11-QA.md](DRAFT11-QA.md) と [レポート](../logs/draft11-qa-report.json) | 独立モデル、再利用、容量ガード、配布物、実 GPU の制御 Wasm |
| `bootstrap.tests.test_draft10_qa` | 22 tests、OK | Draft 10 の独立 QA 回帰 |
| `gpu.compiler`（実 GPU） | 114 tests、OK | 式関数経路 94、[制御計画符号化](../gpu/compiler/tests/test_control_wasm.py) 11（注入 10 + 未加工 `mul32` エンドツーエンド 1）、制御フロー境界 9 |

### 最終 CI

CI は必須 CPU 群に純粋性・ABI v2・独立 QA・配布テスト・容量 Lean 証明を含め、配布物を Actions の `fool-dist-draft11` としてアップロードする。任意の実 GPU ジョブには `test_control_wasm` を追加した。

- 実装到達 SHA `d4b8852682f6e482bb6aa8016c9e23367c0e1219` の Run [51259609421](https://github.com/f4ah6o/fool-lang/actions/runs/51259609421) を `gh run watch ... --exit-status` で完了まで追跡した。**CPU required (no GPU): success**、任意の **Optional real GPU hardware: skipped**。skipped は成功に含めない。CPU 必須ジョブは Markdown リンク、凍結ハッシュ、Seed、Stage、bootstrap 回帰、Draft 11 ABI/purity/QA、配布ビルドと成果物アップロード、配布物だけの再構築、frontend/tooling、Lean（`CapacityBounds` を含む）、CPU targets、integration、CPU conformance、E04、P1 を実行して成功した。
- ローカルの最終 `check.py` は **36 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0**（`logs/summary.json`）。この文書だけを更新する後続コミットの Run も同じ実装内容として追跡し、最終回答に SHA と URL を示す。Draft 10 の Run は流用しない。

### 実 GPU の mul32（Apple M4 / Metal / IntegratedGPU）

対象は [language/v1.fool](../language/v1.fool#L88-L96) の未改変 `mul32` 宣言（153 bytes、SHA-256 `1370c01339d141343a61d7b7dc9b687dde91e967cf86fdeafc1930fe716099cc`）。実 GPU の `control_ir` は 37 個の型付き命令を返し、GPU の lowering が命令長・バイト・locals・セクション枠を含む **116 bytes** の完成モジュール（SHA-256 `990433418a19aa46e66b106bf2b8d94cf17e31f30cf7a6503aba48511f04e1e2`）を書いた。13 dispatch、`wasm-validate` 成功、独立 CPU 参照とバイト一致。Node/V8 は任意精度積の下位 32 ビットと **1,200/1,200 組**一致（E の証跡）、独立 QA は別に **1,110/1,110 組**一致。証跡は [GPU 制御 Wasm の記録](../gpu/compiler/results/draft11-e-gpu-control-wasm.md) と [生データ](../gpu/compiler/results/draft11-e-gpu-control-wasm.json)、[GPU が書いた Wasm](../gpu/compiler/results/draft11-mul32-gpu.wasm)、[CPU 独立参照](../gpu/compiler/results/draft11-mul32-cpu-reference.wasm)、[再現スクリプト](../gpu/compiler/results/draft11-measure-control-wasm.py)。

実機の壁時計（転送込み）は初回 6,034.0 ms（フロント 5,664.3 + エンコーダ 369.7）、ウォーム中央値 36.13 ms（最小 34.34、最大 40.79）。速度向上は主張せず、GPU ハードウェアタイムスタンプも使っていない。既存の式関数 API は変更せず、実機確認したのは別の追加経路。実 GPU で確認した境界は、コメント、複数引数、locals/代入、早期 return を含む if/else、0 回/全 32 回の for、local を変えても上限を 1 回だけ評価、演算子・比較。例: `if_else` [7,9,9]、`for_zero` [0]、`for_32` [496]、`ops` [3,0,0]、`cmp` [3,3,3,3]。

**未達・限界**: `v1.fool` 全体は関数呼び出しを含むため対象外（抽出した未改変 `mul32` が対象）。`else if` は検証済み部分集合に含めない。関数の local スロット（引数・let・for 変数・隠れた上限一時を含む）は最大 8。型の誤用・重複名は理想の E0002/E0005 ではなく E0003/E0001 に粗く割り当てることがある。ソフトウェア GPU アダプタは未実行、任意の実 GPU CI ランナーは未接続見込みで成功扱いしない。S 全体の GPU セルフホストは未達。仕様の差分は [GPU 制御 IR](DRAFT11-GPU-CONTROL-IR.md)。

### 確認環境

macOS 26.5.2、arm64、Apple M4、論理 CPU 10、Python 3.13.18、Node 26.15.1、wasm-validate 1.0.42、moon 0.1.20261126 / moonc v1.0.0-rc1+3c0520448、Lean 4.24.0、wgpu 0.33.0、NumPy 2.5.5。アダプタは Metal、Apple M4、IntegratedGPU。版は実行時に実コマンドで確認した。GPU アダプタの種別とソフトウェアアダプタ／GPU 不在の結果は別に扱う。

### 文書とリンク

[docs/DRAFT11-ABI.md](DRAFT11-ABI.md)・[PURITY](DRAFT11-PURITY.md)・[QA](DRAFT11-QA.md)・[GPU 制御 IR](DRAFT11-GPU-CONTROL-IR.md) を各担当の正本とする。ローカルの `qa/check_links.py --all-files` は Markdown 33 ファイル・相対リンク 407 件を成功で通過した。全群の最終検証・push・Actions は lead の実行を正とし、Draft 10 の CI の成功は Draft 11 の証拠に流用しない。

## Draft 10 の記録（過去）

### Draft 10 統合記録（2026-12-23、過去）

実行基点はリポジトリ直下、ブランチは `main`。Draft 10 の基準は `bc865f3e026f6996d63af77a77174f55f7134469` である。この文書は 2026-12-23 に検証し、main へ push した Draft 10 の記録である。Draft 09 までの到達点は「Draft 09 までの到達点（過去）」に分けて残す。`logs/summary.json` は Draft 10 の最終 `check.py` 実行（31 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0）の内容である。

## 最重要の到達点

**コンパイル全体を fool の [bootstrap/driver.fool](../bootstrap/driver.fool) に移し、バイト入出力と領域確保だけを行う最小ホスト [bootstrap/host10.mjs](../bootstrap/host10.mjs) と ABI v1 で、Stage1 = C0(S)、Stage2 = Stage1(S)、Stage3 = Stage2(S) を別々に生成した。Stage2 と Stage3 は 84,109 bytes で生バイトまで一致し、Stage1・Stage2・Stage3 はすべて `wasm-validate` に成功した。** Stage2/3 の生成には C0・MoonBit・旧 `host.mjs` の言語処理を使っていない。

| 段 | 生成元 | サイズ | SHA-256 |
|---|---|---:|---|
| S | `bootstrap.compiler_source()`（規則表 + lexer + parser + wasm + module + driver、200 関数） | 317,158 bytes | `a35bae58bab39a2598ac72c2947d36e24ea6c8e76f251722a53fbc45e16e8ea4` |
| Stage1 | C0(S) | 55,677 bytes | `9205049211f4ed33e7c72090078f9434d143165d6aa31ea3cf60393f03db223c` |
| Stage2 | Stage1(S) | 84,109 bytes | `7ff07b7c8d39407f4183487ac0e5cb5a3f12e29788da9087b479262537ea210c` |
| Stage3 | Stage2(S) | 84,109 bytes | `7ff07b7c8d39407f4183487ac0e5cb5a3f12e29788da9087b479262537ea210c` |

`python -m bootstrap.stage --json` は終了値 0、`overall_status=success`、`self_hosted=true` で、`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` はすべて `ok` である（schema `fool-stage-manifest/2`）。Stage1 の smoke は `f(3)=4`。数値は実装の進行で変わるため固定期待値にせず、実行ごとの manifest を正とする。判定の定義と出力構造は [bootstrap/README.md](../bootstrap/README.md) を参照。

新しいコンパイル ABI は `compile(input_ptr, input_len, workspace_ptr, capacity)` と `result_len`・`result_error`・`result_position`・`workspace_required` からなり、結果は 32 バイトのヘッダの後ろに置く。`compile` は 0 成功、1 容量不足、2 ソース拒否、3 不正要求を返す。空入力は構文エラー 1・位置 0、`memgrow` の失敗は 3。詳細は [DRAFT10-ABI.md](DRAFT10-ABI.md) と [spec/CONTRACT.md](../spec/CONTRACT.md)、設計判断は [spec/ADR.md](../spec/ADR.md) 第 11 節にある。

## Draft 09 までの到達点（過去）

Draft 09 は S 52,842 bytes（112 関数）から Stage1 20,267 bytes、Stage2/Stage3 29,910 bytes（SHA-256 `5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c`）に収束した。当時は `bootstrap/host.mjs` の `runD` が式解析・型判定・スコープ・文と制御の命令生成・リンクの調停の一部を JavaScript で担い、C0 は変更していなかった。Draft 10 ではこれらの言語判断を fool に移し、C0 には汎用の線形メモリプリミティブだけを追加した。29,910 bytes や旧ハッシュは新実装の固定期待値にしない。Draft 09 の文書ドライバの制約（`document=True` は宣言ごとの独立モジュール）は、下記のとおり別契約として現在も残る。

## 新しく fool 自身がコンパイル・実行できるソース

Draft 10 の S は、規則表・字句・構文と型・Wasm 出力・モジュール結合・ドライバを含む 317,158 bytes・200 関数のソースである。新しいドライバは、Draft 09 で拡張経路が扱っていた範囲を一つのコンパイル処理にまとめ、次を fool 内で行う。

- 字句: ASCII 識別子、十進 u32 リテラル、キーワード、`//` 行コメント、演算子と記号。
- 宣言・名前: 複数宣言、前方参照、0〜120 引数、`u32`・`bool`・`[u32]` 仮引数、呼び出し、引数個数・型の一致、予約名 `memory` と重複（error 5）、未定義（3）、直接・相互・間接再帰（6）、宣言順の関数番号。
- 式・型・スコープ: 規則表の `+`・`*`、比較、`&`、`<<`・`>>`、括弧、bool と `true`/`false`、`len(s)`、境界検査付き `s[i]`、呼び出し式。`let name: u32|bool = expr` と代入、ブロックスコープ、シャドウ、仮引数と `for` 変数の読み取り専用（7）、型不一致（2）。
- 文・制御: 複数文、`if`/`else`/`else if`、早期 `return`、全経路戻り値と到達不能（6）、有界 `for i in a..b`（0 回反復、上限の開始時評価）。
- Wasm 生成・結合: 命令選択、ローカル割当、関数リンク、type/function/memory/export/code の単一モジュール結合と `memory` export、ABI のヘッダと結果取得関数。
- 規則表の変更: 優先順位を反転した規則表から作った S' をコンパイラとして使うと生成物の振る舞いが意図どおり変わり、元の規則表で戻ることを独立 QA が確認した。

`while`、`break`、`continue`、`match`、`struct`、`enum`、`requires`/`ensures`、`/`、`%`、単項演算子、`|`、`^`、`&&`、`||`、複合代入、16 進、文字列、型注釈なし `let`、局所配列、独立ブロック、呼び出し文は未対応である。S はこれらを使わない（[DRAFT10-SYNTAX-MATRIX.md](DRAFT10-SYNTAX-MATRIX.md) 7.4）。

## 担当と成果

| 担当 | 成果 |
|---|---|
| lead | ABI と役割境界の確定、統合、レビュー、仕様・文書同期の調整、最終検証、push、Actions 追跡 |
| driver-core | `bootstrap/driver.fool`（約 2,590 行）。字句・宣言・式・型・スコープ・文・Wasm 生成・リンク・ABI を fool に実装 |
| decl-names | 宣言表と呼び出しグラフの大規模化。`bootstrap/module.fool` の `calls_error`/`reaches` を 2048 関数まで対応、`bootstrap/tests/test_names.py` 7 件 |
| host-abi | 最小ホスト `bootstrap/host10.mjs`、`bootstrap/abi.py`、Stage ランナーと `test_stage.py` 28 件、`test_host10.py` 43 件、`bootstrap/README.md` の Stage 節 |
| gpu-advance | GPU のモジュール枠（セクション長・export 名・locals・end）カーネル、`test_wasm_framing.py` 8 件、`gpu.compiler` 94 件、`results/draft10-e-gpu-framing.*` |
| qa-draft10 | 独立 QA `bootstrap/tests/test_draft10_qa.py` 22 件（未見正例 96、異常系 53、バッファ境界 4、ABI、再利用、規則反転、負の対照）、CI 必須群への追加 |
| lean-spec | `proofs/FlatIRRoundTrip.lean` 12 定理、`docs/DRAFT10-SYNTAX-MATRIX.md`、`docs/DRAFT10-DOCUMENT-MODULE.md`、`docs/DRAFT10-G-EVIDENCE.md` |
| docs-sync | `README.md`、`docs/STATUS.md`、`spec/fool-spec.md` 第 21 節、`spec/TRACE.md`、`proofs/README.md` の同期 |

## 検証結果

| 対象 | 結果 |
|---|---|
| S | 317,158 bytes、200 関数、SHA-256 `a35bae58bab39a2598ac72c2947d36e24ea6c8e76f251722a53fbc45e16e8ea4` |
| Stage1 = C0(S) | 55,677 bytes、SHA-256 `9205049211f4ed33e7c72090078f9434d143165d6aa31ea3cf60393f03db223c`、`wasm-validate` 成功、smoke `f(3)=4` |
| Stage2 = Stage1(S) | 84,109 bytes、SHA-256 `7ff07b7c8d39407f4183487ac0e5cb5a3f12e29788da9087b479262537ea210c`、`wasm-validate` 成功、smoke `f(3)=4` |
| Stage3 = Stage2(S) | 84,109 bytes、同一 SHA-256、Stage2 と生バイト一致 |
| `python -m bootstrap.stage --json` | 終了値 0、`overall_status=success`、`self_hosted=true`、`fixed_point`/`seed_free`/`semantic_host_free`/`stage_conformance` すべて `ok` |
| `bootstrap/tests/test_names.py` | **7 tests OK**。63/64/65/112/127/128/129/300/500 関数で、宣言表・前方参照・循環・未定義・引数数・予約名・重複を両経路で比較 |
| `bootstrap/tests/test_host10.py` | **43 tests OK**（最終 `check.py` の実行では skip なし。WABT がない環境ではモック検証 1 件が skip になる）。ABI、容量境界、エラー表示、インスタンス再利用、CLI、隔離実行 |
| `bootstrap/tests/test_draft10_qa.py` | **22 tests OK**。Stage1/2/3 で未見正例 96、異常系 53、バッファ境界 4、ABI、インスタンス再利用、規則反転、負の対照 |
| `bootstrap/tests/test_stage.py` | **28 tests OK** |
| 既存 bootstrap 回帰 | `test_control` 27 + `test_multi` 25 + `test_ops` 30 + `test_locals` 39 = **121 tests OK** |
| `gpu.compiler` | **94 tests OK**（既存 86 + `test_wasm_framing` 8）。実 GPU Apple M4 Metal IntegratedGPU |
| Lean `proofs/FlatIRRoundTrip.lean` | **12 定理**、Lean 4.24.0 の実カーネルで終了値 0、`sorry`/`admit` なし。依存公理は `propext`・`Quot.sound` と、`omega` 由来の `Classical.choice` |
| 文書 probe（旧 `host.mjs`、`document=True`） | S は error 3、byte 1,131。独立モジュール契約のためで、単一モジュール成果物に影響しない |
| `check.py`・CI | `bootstrap-names`、`host10`、`draft10-qa`、`FlatIRRoundTrip` を追加済み。最終 `check.py` は **31 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0**。同じ内容の実装 SHA `d1423d591e42f37d76f7d7576f5d66c03fe36b4f` の GitHub Actions Run `51234262734` は CPU required 成功、任意 `gpu-optional` は skipped |

## 未達・境界

| 項目 | 状態 | 次の最小手 |
|---|---|---|
| `module.fool` の大規模宣言 | `calls_error` は 2048 関数まで対応する（2048 bit）。`n > 2048` は error 1 で拒否する。新 driver は明示スタックの DFS で宣言数に依存する固定上限を持たない。S は 200 関数なので自己入力と Stage には影響しない | 旧経路にも同じ反復 DFS を入れるか、旧経路の呼び出し元を driver に一本化する。2049 関数以上の受理・拒否を回帰に追加する |
| 文書モード（`document=True`） | 1 宣言 = 1 独立モジュールの別契約。他宣言の関数は見えず、S は `meaning_of` の `op_rows()` 呼び出しで error 3（byte 1,131）。位置は S の更新で動く | リンク方式へ変えるなら別契約・ADR・文書テストを同時に更新する。`test_integration.py` は Draft 10 で `I04a_document_independent_modules` と `I04b_self_input_single_module` に分割済みで、文書モードの失敗を自己入力の必須条件にしていない |
| GPU の受理範囲 | 実 GPU で完全な Wasm モジュールを生成する（94 件成功）。ただし受理するのは ASCII・コメントなし・一引数 u32 の式関数で、S は先頭の `//` で E0001。CPU と受理範囲・診断が一致しない | 行コメント、0〜複数引数、bool、文・制御、配列、呼び出しを順に広げる。差分は [DRAFT10-SYNTAX-MATRIX.md](DRAFT10-SYNTAX-MATRIX.md) |
| GPU と CPU の診断差 | コメント（GPU は不正文字）、複合エラー時の回復（GPU は関数ごとに最初の 1 件、CPU は回復して追加）、非 ASCII の範囲（UTF-8 バイト対コードポイント）、`W0001` の有無 | 回復規則を合意して固定する |
| ソフトウェア GPU アダプタ・GPU 不在 | 未実行。実 GPU 実行だけを証跡とする | 実機と分離して再現ランナーを整備する |
| CPU・LSP・Formatter・Linter | 式関数 1 個の `return` のみ。S は先頭の 0 引数 `op_rows()` で E0001 | 字句、宣言・型、文、式、整形を拡張する。差分は構文対応表 |
| コンパイラの内部作業領域 | `memgrow` で呼び出しごとに確保し、ページを回収しない。同じインスタンスで多数のソースをコンパイルすると線形メモリが増え続ける | 使用量を抑えるホストはバッチごとに新しいインスタンスを作る。回収を入れるなら ABI の寿命規定と一緒に見直す |
| Lean | 証明は Lean 内の `Expr`・`FlatNode`・`lowerFrom`・`WF`・`buildTable`・`eval`・`evalFlat` の関係。`lower_wf` と `buildTable_lower` を追加し 12 定理。Python 実装の全入力正しさ、Wasm/WGSL/GPU 生成、bootstrap S、`mul32`/`red_at` は範囲外 | Python の lowering と Lean モデルの一致を固定例・乱数から増やす。範囲は [DRAFT10-G-EVIDENCE.md](DRAFT10-G-EVIDENCE.md) と [proofs/README.md](../proofs/README.md) |
| 既存文書の数値スナップショット | [DRAFT10-SYNTAX-MATRIX.md](DRAFT10-SYNTAX-MATRIX.md) と [DRAFT10-G-EVIDENCE.md](DRAFT10-G-EVIDENCE.md) の本文に残る S は担当 G の作成時点の 213,556 bytes・116 関数。両文書の冒頭に最終 S 317,158 bytes・200 関数と統合済みの旨を追記した | 構文の種類の結論は変わらないが、数値は固定期待値にしない。再測定時に本文を更新する |
| GitHub Actions | 実装 SHA `d1423d5` の Run `51234262734` は CPU required 成功、任意 `gpu-optional` は skipped（成功に含めない）。初回 Run `51233823175` は Linux の1引数 128 KiB 上限で Stage1 が失敗し、`--join` チャンク渡しで修正した | 文書のみの後続コミットの Run も同じ SHA で追跡する。GPU 実機ランナーは未接続のため任意群は未実行 |

## 残る最小反例と次の手順

- **宣言数の境界**: `bootstrap.run` の `module.fool` 経路に 2048 関数を超える入力を渡すと error 1 になる。新 driver は同じ入力を宣言数によらず扱う設計だが、2049 関数以上での両経路の実行比較はまだない。まず `test_names.py` に 2048/2049 の境界を追加し、旧経路を反復 DFS に寄せるか、旧経路の利用を終えるかを決める。
- **文書モードの S**: `bootstrap.run([{'source': S, 'document': True}])` は error 3、byte 1,131 を返す。これは独立モジュール契約の帰結であり、単一モジュール経路の反例ではない。`document=True` をリンク方式にするなら契約版を上げ、I04a/I04b の文書テストを同時に更新する。
- **GPU に S を渡す**: `gpu.compiler.analyze(S, rules)` は先頭の `//` を不正文字として E0001 にする。GPU の完成モジュール生成は、この受理範囲を広げない限り S には適用できない。
- **CPU に S を渡す**: `frontend.analyze(S, rules)` は先頭の 0 引数 `op_rows()` で E0001 になる。LSP・Formatter・Linter はこのフロントエンドを共有するため同じ範囲にとどまる。
- **同じインスタンスでの反復**: 大きなソースを同じインスタンスで繰り返しコンパイルすると、`memgrow` で確保した内部作業領域が回収されず線形メモリが増える。結果の正しさは再利用試験で確認済みであり、資源上限の問題として扱う。

次の手順は、1) `module.fool` の 2048 関数超の境界を解消するか旧経路を退役させる、2) `document=True` を維持するか別版でリンク方式にするかを決める、3) GPU・CPU・ツールの受理範囲の差と診断差を順に縮める、4) Lean のモデルと Python 実装の接続を強化し、内部作業領域の回収が要るなら ABI と合わせて設計する、の順である。

## 最終検証

Draft 10 の変更と Linux の argv 長修正を統合した最終作業ツリーで、ルートから `PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH" .venv/bin/python check.py` を再実行し、**31 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0** を得た。群別の結果は [logs/summary.json](../logs/summary.json)、生ログは `logs/*.log` にある。

- 追加・更新した群: `bootstrap-names` 7.351 秒、`stage` 23.374 秒、`host10` 2.052 秒、`draft10-qa` 26.608 秒、`FlatIRRoundTrip` 1.246 秒。すべて PASS。
- 既存群: `seed` 8.900 秒、`bootstrap-control` 3.494 秒、`bootstrap-multi` 1.582 秒、`bootstrap-ops` 3.495 秒、`bootstrap-locals` 2.913 秒、`frontend` 0.857 秒、`tooling` 7.597 秒、`gpu.compiler` 33.303 秒（実 GPU 94 件）、`targets` 14.109 秒、`Mul32`・`RedAt`・`GeneratedExamples`、`integration` 5.972 秒（I04a/I04b を含む）、`hardware` 2.593 秒、`conformance` 8.986 秒、`p1` 10.152 秒、`e04` 25.765 秒、`mutations` 338.624 秒（**13 変異すべて KILLED**）。すべて PASS。
- `python -m bootstrap.stage --out <new-empty-dir> --json` は終了値 0、`overall_status=success`、`self_hosted=true`、`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` すべて `ok`。Stage1 55,677 bytes、Stage2/Stage3 84,109 bytes 一致、Stage1/2/3 の適合試験は各 16/16、隔離ランチャーは `host10.mjs` 単独で smoke `f(3)=4`。
- `qa/check_links.py --all-files` は 28 Markdown・283 相対リンク成功、`qa/run_conformance.py --freeze-check-only` は 5 PASS、`git diff --check` は成功。
- Lean は `Mul32`・`RedAt`・`GeneratedExamples`・`FlatIRRoundTrip` を Lean 4.24.0 の実カーネルで実行し、`FlatIRRoundTrip` は 12 定理・`sorry`/`admit` なし。依存公理は `propext`・`Quot.sound` と `omega` 由来の `Classical.choice`。

## push と Actions

基準の HEAD は `bc865f3e026f6996d63af77a77174f55f7134469` であった。Draft 10 の変更は理由の分かる4コミット（C0 プリミティブ、fool ドライバと最小ホスト、GPU モジュール枠、QA・Lean・文書）として main に積み、通常の `git push origin HEAD:main` で送った。force や履歴の書き換えは使っていない。

- 実装の到達 SHA: `92465444eabc3adb79382afcce187e31c7350643`。初回 CI Run [51233823175](https://github.com/f4ah6o/fool-lang/actions/runs/51233823175) は CPU required の Stage1 で失敗した。S 317,158 bytes を Linux の1引数上限 128 KiB 超の argv[1] で C0 に渡していたためで、`seed.api.compile_v0` が最大 16,000 文字のチャンクに分け `--join` で渡す修正を追加した。
- 修正後の実装 SHA: `d1423d591e42f37d76f7d7576f5d66c03fe36b4f`。CI Run [51234262734](https://github.com/f4ah6o/fool-lang/actions/runs/51234262734) を `gh run watch ... --exit-status` で完了まで追跡し、**CPU required (no GPU): success**、任意の **Optional real GPU hardware: skipped** を確認した。skipped は成功に含めない。この Run の CPU required は、Seed、Stage1/2/3、bootstrap 回帰、frontend、tooling、Lean 4 証明（FlatIRRoundTrip を含む）、CPU targets、integration、CPU conformance、E04、P1 CPU 群を実行している。
- この記録と README を最終状態へ更新する文書のみのコミットは `d1423d5` の後に積む。その最終 SHA と Run URL は最終回答に記す。Draft 09 の記録（CPU required の成功と任意 `gpu-optional` の skipped）は過去のものであり、Draft 10 の結果には流用していない。
