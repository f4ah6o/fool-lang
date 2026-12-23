# F: 独立 QA と反証

リポジトリ直下を実行基点に `.venv/bin/python` で動かす。期待値は実装を読む前に
`conformance/` へ手書きで凍結し（`conformance/README.md`, `FREEZE.sha256`）、
このディレクトリの試験は実装の規則・評価器・構文解析器を期待値生成に使わない。
`conformance/reference.py` は実装を import しない独立オラクルで、手書き表の自己検証と
追加の性質試験にだけ使う。

## 実行

```sh

# 追跡 Markdown の相対リンクとアンカー（過去証跡 logs/ と original/ は既定で除外）
.venv/bin/python qa/check_links.py

# 全適合試験（成功 0 / 失敗 1 / 必須の未実行あり 77）
.venv/bin/python qa/run_conformance.py --json qa/reports/conformance_report.json

# 凍結ハッシュとオラクル自己検証だけ（実装不要）
.venv/bin/python qa/run_conformance.py --freeze-check-only

# スイート指定（freeze placement seed frontend cli lsp gpu targets）
.venv/bin/python qa/run_conformance.py --suite placement --suite seed

# 隔離コピーでの変異試験（作業ツリーは変更しない）
.venv/bin/python qa/mutation_check.py --json qa/reports/mutation_report.json

# P1 の GPU 不要群だけ（deep-cpu・literal・lsp。wgpu を import しない）
.venv/bin/python qa/check_p1.py --group deep-cpu --group literal --group lsp

# 実 GPU の deep 群だけ（WGSL を実機で実行）
.venv/bin/python qa/check_p1.py --group deep-gpu

# E ターゲットの GPU 不要 CPU 群だけ（実 GPU を探索しない）
.venv/bin/python -m targets.test_targets --cpu
```

依存: Python 3.13 の `.venv`、Node.js（Seed の独立 Wasm 実行と `targets.run_wasm`）、
wgpu（`targets.run_wgsl`）、Lean 4（`.cache/lean/bin/lean` または `FOOL_LEAN`/PATH）。
任意依存が無い試験は PASS にせず `UNAVAILABLE` とし、終了コード 77 で集計する。
`--root DIR` は隔離コピーを試験する内部用（変異試験が使用）。

## リンク検査と CI

`qa/check_links.py` は `git ls-files` の追跡 Markdown だけを対象に、相対リンク（画像を含む）の実在と、
Markdown 宛先の `#fragment` を GitHub 風の見出しスラッグ（重複見出しの `-1` 付与を含む）および
明示 HTML `id`/`name` と照合する。コードフェンス・インラインコード・HTML コメント内のリンクは無視し、
外部 URL・プロトコル相対 URL・ルート絶対 URL は対象外とする。
`logs/` と `original/` は過去証跡として既定で除外し、`--include-historical` で含める。
壊れたリンク・アンカーがあれば終了コード 1、ファイル一覧の取得失敗または対象 0 件なら 2 で終了する。
`--all-files` は git 管理外のフィクスチャ用、`--root DIR` はリポジトリ基点の指定である。

`.github/workflows/ci.yml` は GPU を必要としない必須群と、実 GPU が必要な任意群を分離する。

- **cpu-required**（push / pull_request / workflow_dispatch、ubuntu-latest）:
  Python 3.13、Node.js 26、MoonBit（公式インストーラ）、WABT、Lean 4.24.0（elan）を導入し、
  リンク検査、FREEZE、原本ハッシュ、`probe`、`seed`、`stage`、`frontend`、`tooling`、Lean 証明3件
  （Mul32 / RedAt / GeneratedExamples）、`IrSemantics`（`GeneratedExamples.olean` を一時ディレクトリへ
  生成してから `LEAN_PATH` 付きで検査する2段手順）、`targets --cpu`、`integration`（Bootstrap と Editor）、
  CPU 適合スイート6群（freeze placement seed frontend cli lsp）、`e04`、
  `qa/check_p1.py --group deep-cpu --group literal --group lsp` を実行する。
  必須ツールが欠けた場合は事前検査が終了コード 77 で失敗し、各試験の終了コード 77・
  SKIP・未実行も非ゼロ終了として扱う。`continue-on-error` は使わない。
  Draft 11 で追加した CPU 必須群は `bootstrap/tests/test_purity.py`、`test_draft11_abi.py`、`test_draft11_qa.py`、`test_distribution.py`、`lean proofs/CapacityBounds.lean`。`python -m bootstrap.dist --out "$RUNNER_TEMP/fool-dist"` のビルド後、Actions の `fool-dist-draft11` を保存期間内に取得できる。GPU 制御試験 `test_control_wasm` は任意の実 GPU ジョブで、ソフトウェアアダプタと未接続の任意ランナーは未実行扱い。`check.py` は `bootstrap-purity`・`draft11-abi`・`distribution`・`draft11-qa`・`CapacityBounds` を独立に集計する。
+  `targets --cpu` は GPU を必要としない試験だけを実際に収集し（2026-12-23 時点で 41 件:
  ir 24、wasm 7、wgsl は文字列生成のみ 1、lean 9）、収集件数が宣言した下限
  （合計と群別）未満・0 件・必須依存（Node.js / wasm-validate / Lean）欠落では緑にならない。
  `deep-cpu` は deep 式の frontend/IR・Wasm 実行・WGSL 文字列生成・Lean `#eval` を GPU なしで
  検査し、`deep-gpu`（wgsl 実行）は別群として扱う。
- **gpu-optional**（workflow_dispatch の `gpu` 入力は既定で有効、または pull_request の `gpu` ラベル）:
  `[self-hosted, gpu]` ランナーで、依存ツールと wgpu/NumPy が導入済みであることを前提とする。
  前検査が `adapter_type` を確認し、`IntegratedGPU` または `DiscreteGPU` の実機以外
  （CPU・ソフトウェアアダプタ・アダプタなし）は失敗させる。そのうえで `python check.py` の全群を実行し、
  終了コード 0 のときだけ成功とする。
- CPU 必須ジョブは wgpu/NumPy を導入しない。`gpu.compiler`、`test_integration.Hardware`、
  全スイートの `conformance`、`mutations`、`targets` の実 GPU 試験、`check_p1.py --group deep-gpu` は
  GPU 任意ジョブ側でのみ実行する。`targets` は `--cpu` で GPU 不要群だけを独立に実行し、
  実 GPU 群（wgsl 実行と integration）は従来どおり全件実行時だけ選択される。

## ファイル

| ファイル | 役割 |
|---|---|
| `run_conformance.py` | 独立QAランナー本体。契約APIを実際に import し、CLI/LSP は実サブプロセスで通信する |
| `mutation_check.py` | 実装を一時ディレクトリへ複製し、13種の変異を1つずつ入れてランナーを実行。期待領域の試験が実際に FAIL するか確認 |
| `wasm_probe.mjs` | Node の組込み `WebAssembly` だけで v0 Seed 生成 Wasm を実行する独立ドライバ |
| `check_links.py` | 追跡 Markdown の相対リンク・見出しアンカー・HTML アンカーの検査（`logs/`・`original/` は既定で除外） |
| `check_p1.py` | P1 の独立期待値 [p1_expected.json](../conformance/p1_expected.json) を照合する横断回帰（deep-cpu 27・deep-gpu 8・literal 33・lsp 35。`--group deep-cpu` / `--group deep-gpu` / `--group literal` / `--group lsp`、`--group deep` は CPU+GPU 両方。依存欠落は 77、失敗は 1） |
| `reports/conformance_report.json` | 最新の全適合試験結果（テストID・状態・詳細・集計） |
| `reports/mutation_report.json` | 最新の変異試験結果（変異内容・終了コード・FAILしたテストID） |

## 要求との対応

| 要求（草案06・契約1.0・master §F） | 試験IDの接頭辞 |
|---|---|
| §11 入力のトークン・正規化IR `Add(1,Mul(x,2))`、括弧版 `Mul(Add(1,x),2)` | `frontend.analyze.section11_base`, `gpu.analyze.section11_parenthesized`, `gpu.analyze.matches_cpu` |
| §11 評価 x=3→7, x=2147483648→1、括弧版 x=3→8、一般化（識別子・数字・演算子順序） | `seed.evaluate.*`, `targets.wasm.*`, `targets.wgsl.*`, `targets.lean.kernel_eval`, `frontend.analyze.generalization.*` |
| §11 Formatter の形・末尾LF1個・二度目無変更・意味保持・構文エラー非破壊 | `frontend.format.*`, `lsp.formatting.*` |
| §11 Linter `x*1` に W0001 一件、`x*2` と `1*x` は警告なし、`x*true` は W0001 でなく E0002 | `frontend.analyze.linter.*`, `cli.check.x_times_*`, `lsp.diagnostics.linter_warning_x_times_1` |
| §11 LSP: `*` の hover が u32、末尾 `2` 削除で右辺欠落、戻すと解消 | `lsp.hover.*`, `lsp.diagnostics.missing_rhs_after_change`, `lsp.diagnostics.cleared_after_restore` |
| §11 型検査 `x*true` が `true` 全体、CLI と LSP で同じ code/severity/range | `frontend.analyze.diagnostic.mul_type_mismatch_true`, `cli.check.mul_type_mismatch_true`, `lsp.diagnostics.type_mismatch_true_span` |
| §11 再現性: `reverse=True` で IR・診断列が一致、宣言順を替えても IR は宣言順、診断は位置順 | `frontend.analyze.reverse_stability.*`, `frontend.analyze.multi_function_*` |
| §11 前版 C0 は乗算例を演算子位置で拒否、次版を記述する v0 ソースを受理 | `seed.compile_v0.rejects_v1_multiplication.*`, `seed.compile_v0.accepts_next_version_source` |
| §12/§F 0・1・最大値・最上位ビット・シフト31/32/33・左結合・u32折り返し | `seed.evaluate.*`, `seed.compile_v0.independent_wasm.*`, `frontend.analyze.generalization.*`, `frontend.analyze.u32_max_plus_one_wraps_in_body` |
| §F 型不一致・欠損トークン・数値上限・重複関数名・空文書 | `frontend.analyze.diagnostic.*`, `cli.check.*`, `lsp.diagnostics.*` |
| §F 直接・間接再帰と重複引数を v0 で拒否（理由と位置を確認）、非再帰呼出しは受理 | `seed.compile_v0.rejects.v0_*`, `seed.compile_v0.accepts_nonrecursive_call` |
| §F 未対応機能を成功扱いしない（除算・剰余・v1呼出し・v1二引数） | `frontend.rejects_unsupported.*` |
| §13 手書き表 `[2,0,3]`→offset `[0,2,2]`, total 5, owners 5件、`[0,0]`→空、`[4294967295,1]`→OverflowError | `placement.layout.section13_*`, `placement.owners.section13_*`, `oracle.placement_vs_frozen` |
| §13 空の出力区間、全ゼロ、u32最大ちょうど、上限超過、所有者境界 | `placement.*.empty_counts`, `placement.*.single_zero`, `placement.*.overflow.*`, `placement.layout.max_total.*`, `placement.*.zeros_around_nonzero_intervals` |
| §13 実装非依存の累積和との一致（固定シード180列） | `placement.randomized_property` |

## 独立検証の方法

- **Seed**: `compile_v0` が返した Wasm を Seed の実行器でなく `qa/wasm_probe.mjs`（Node 組込み V8）で
  インスタンス化し、i32 戻り値を `>>>0` で u32 に戻して手書き期待値と比較する。
  `seed.api.evaluate` は凍結IRを渡し、`conformance/reference.py` の独立評価器とも照合する。
- **CPU/GPU**: `frontend.analyze` と `gpu.compiler.analyze` を同じ凍結規則表で実行し、
  トークン・正規化IR・診断を手書き期待値と比較。対応部分集合で CPU/GPU の結果も相互比較する。
- **CLI**: `.venv/bin/python -m tooling.cli check` に標準入力でソースを渡し、JSON の
  tokens/ir/diagnostics を手書き期待値と frontend の両方に照合する。
- **LSP**: `tooling.lsp` と実際に stdio で Content-Length 付き JSON-RPC を交換する。
  initialize → initialized → didOpen → hover → formatting → didChange（欠損・型不一致・警告・復元）→ shutdown → exit。
  LSP の位置は UTF-8 バイトから行・UTF-16 桁へ独立に変換し、code/severity/range を照合する。
- **targets**: 凍結IRを `run_wasm`（Node V8）、`run_wgsl`（wgpu 実行と読み戻し）、
  `emit_lean` に渡す。Lean は生成スニペットに `#eval` を QA 側で付けて `.cache/lean/bin/lean` で
  コンパイル・評価し、16進 `0x........#32` を数値に戻して全凍結期待値と比較する。
  `sorry` / `admit` / `axiom` の語が無いことも確認する。
- **placement**: 手書き表と独立累積和を比較。`owners` の上限超過はメモリ・時間制限付きの
  子プロセスで実行し、巨大リスト確保より前に `OverflowError` になることを確認する。

## 変異試験の結果

`qa/reports/mutation_report.json` を参照。各変異はリポジトリ全体（`.venv`・`.cache`・`qa`・`conformance` を除く）を
一時ディレクトリへ複製し、対象ファイルの文字列を1箇所だけ置換してから全ランナーを実行する。
実装作業ツリーは変更しない。`KILLED` はランナー終了コード 1 かつ期待した試験IDの FAIL を意味する。

| ID | 変異 | 主に検出した試験 |
|---|---|---|
| M01 | `language/v1.fool` の `+` と `*` の優先順位を逆転 | seed.load_rules, frontend.with_loaded_rules, cli.check.section11_base |
| M02 | `language/v1.fool` の意味IDを Add↔Mul 差し替え | 上記＋linter W0001, LSP |
| M03 | `placement.layout` の上限比較 `>`→`>=` | placement.layout.max_total.* |
| M04 | `placement.owners` の bisect 境界を `j`→`j-1` | placement.owners.section13_mixed_lengths ほか |
| M05 | W0001 の右辺リテラル境界 `==1`→`==2` | frontend linter x_times_1 / x_times_2, LSP W0001 |
| M06 | E0004 の数値上限比較 `>`→`>=` | frontend max_u32_literal ほか |
| M07 | E0002 の bool 範囲終端を1バイト短縮 | frontend diagnostic, cli.check.mul_type_mismatch_true, LSP |
| M08 | 欠損右辺の位置を次トークン終端へ変更 | frontend diagnostic E0001, cli.check.missing_rhs_*, LSP |
| M09 | Formatter の二項演算子前後の空白を削除 | frontend.format.section11_*, lsp.formatting.section11 |
| M10 | Wasm 生成で乗算を加算に差し替え | targets.wasm.* |
| M11 | WGSL 生成で `+` と `*` を差し替え | targets.wgsl.* |
| M12 | Lean 生成で `+` と `*` を差し替え | targets.lean.kernel_eval（Lean 実行で検出） |
| M13 | `language/v1.fool` の mul32 を左シフト→右シフト | seed.evaluate.* |

## 限界・未実行・契約の未決

- 実 GPU の種別・ドライバや WGSL 単独検証と実行の区別は E/C の報告に属する。QA の `run_wgsl` は
  契約APIの戻り値と独立期待値の一致だけを確認する。
- Lean は生成コードの具体例評価（`#eval`）までを独立に確認する。`mul32` の反復不変条件からの
  全入力等価性証明の正しさは E の証明をレビュー対象とし、QA は `sorry`/`admit`/`axiom` の不在と
  実行結果を確認するに留める。
- LSP は §11 と契約の範囲（ASCII 例、UTF-8 バイト→LSP 位置変換、hover/formatting/診断更新）を
  実通信で確認する。全 LSP 機能の網羅ではない。
- LSP の `contentChanges` は厳格に検証する: `text` 欠落・非文字列、逆転した range、不正な position は
  `apply_content_changes` が `ValueError` を送出し、通知全体を原子的に拒否する（文書・同期バッファ・
  版・診断・hover・整形は不変、次の正常な版で復帰）。明示的な空文字 `""` による削除は正当な編集として
  維持する。解析例外時の既存動作（版を進めて空診断を publish し、後の正常編集で復帰）とは区別される。
  `p1.lsp.invalid_edit.*` と `tooling/tests/test_lsp.py` の stdio 回帰で両方を確認する。
- 再帰拒否には契約1.0に専用診断コードが無いため、v0 `compile_v0` の `ValueError` が再帰・重複を
  理由に含むこと（キーワードと位置）だけを固定した。v1 の未対応形式も専用コード・範囲は
  契約未規定のため「error 診断1件以上・IR空」だけを固定した。
- `x * (1)` のような括弧付き右辺の W0001 は契約に明記が無いため固定していない。
- 変異試験は「試験が実際に落ちること」の確認であり、実装の全入力に対する正しさの証明ではない。

## Draft 11 の独立 QA

正本と生の証跡は [docs/DRAFT11-QA.md](../docs/DRAFT11-QA.md) と [logs/draft11-qa-report.json](../logs/draft11-qa-report.json)、最終の実行状態は [docs/STATUS.md](../docs/STATUS.md)。Draft 11 の QA は既存の凍結期待値を書き換えず、実コンパイラ Wasm と host10 を独立の Node ドライバ・任意精度モデル・別ディレクトリから検査する。`bootstrap/tests/test_draft11_qa.py -v` は最終再実行で **11 tests、OK、78.178 秒、skip なし**（算術モデル 1、容量とガード 4、再利用 4、配布物 1、GPU 制御 1）。GPU は Apple M4 / Metal で実行した。

```sh
.venv/bin/python bootstrap/tests/test_draft11_qa.py -v
.venv/bin/python bootstrap/tests/test_draft11_abi.py -v
.venv/bin/python bootstrap/tests/test_purity.py -v
.venv/bin/python bootstrap/tests/test_distribution.py -v
```

- 任意精度モデルは上限内 `workspace_required = 96 + 24n`、`scratch_required = 672 + 386n`、上限超過は両方 `0xffffffff` とし、境界と固定乱数の **83 長さ**を実 export と照合し全件一致。クエリは 1 ページのまま増えない。7 種の不正要求は手動の巨大 capacity でも status 3、容量・ガード・過小 scratch も検査した。
- 同じコンパイラインスタンスに混合した正常・拒否・容量不足・再試行を **1,227 回**通し全件を新規インスタンスと照合。線形メモリは開始から 1 ページ（65,536 bytes）のまま、最大通過後 **1,209 回**も不増。小→大→小、S の反復、入出力位置の変更、非ゼロ入力ポインタ、ガードバイトを検査する。旧 v1 は対照として成長し、host10 はそれにフォールバックしない。
- 配布物を空のディレクトリへ移し、その配布物と Node だけで S を再構築し、Stage2 **85,233 bytes** の生バイト一致と未見プログラムの値 [5, 26, 10405, 1] を確認。欠損 Wasm は exit 2、Node 不在は失敗。生データは [logs/draft11-qa-report.json](../logs/draft11-qa-report.json)。配布テストの成功、GPU 注入試験の成功、実 GPU の `mul32` の成功は別の判定である。
- 独立 QA の GPU 制御は実 GPU で未改変 `mul32` をコンパイルし、116 bytes（SHA-256 `990433418a19aa46e66b106bf2b8d94cf17e31f30cf7a6503aba48511f04e1e2`）、`wasm-validate` 成功、**1,110/1,110 組**の積の下位 32 ビット一致。GPU 証跡はレポートの `gpu_control` に保存。ソフトウェアアダプタと任意の実 GPU CI ジョブは未実行扱い、S 全体の GPU セルフホストは未達。[docs/DRAFT11-QA.md](../docs/DRAFT11-QA.md) の境界と注意も参照。
