# 草案07　要求と試験の対応

[仕様書](fool-spec.md) の節番号を使う。
I01〜I10 は [実結合試験](../test_integration.py)、M01〜M13 は [隔離コピーの変異試験](../qa/mutation_check.py) を指す。
独立試験の ID は [全件ログ](../logs/conformance.log) と [機械可読の結果](../logs/qa.json) から検索できる。
比較に使う [固定例](../conformance/expected_v1.json) と [独立評価器](../conformance/reference.py) は実装側の表から生成しない。

## 第11節の9条件

| 条件 | 実装 | 試験 ID、観測結果とログ |
|---|---|---|
| 前版で拒否し、次版の記述を受理 | [C₀](../seed/c0/parser.mbt)、[規則](../language/v1.fool) | [I01](../logs/integration.log)、[seed.compile_v0](../logs/conformance.log)：`*` を byte 27 で拒否し、規則は Wasm 化した。 |
| 構文と型付き IR | [CPU](../frontend/parser.py)、[GPU](../gpu/compiler/wgsl.py)、[v0](../bootstrap/parser.fool) | [I02](../logs/integration.log)、[I05](../logs/hardware.log)、`gpu.analyze.matches_cpu`：`Add(1,Mul(x,2))`、括弧版は `Mul(Add(1,x),2)`。 |
| 参照評価、Wasm、WGSL | [参照評価](../seed/runtime.mjs)、[Wasm](../targets/wasm.py)、[WGSL](../targets/wgsl.py) | [I01](../logs/integration.log)、[I05](../logs/hardware.log)、[targets.wasm・targets.wgsl](../logs/conformance.log)：3 → 7、2147483648 → 1。括弧版では 3 → 8。 |
| Lean 4 | [生成器](../targets/lean.py)、[生成例](../proofs/GeneratedExamples.lean) | [I05](../logs/hardware.log)、[targets.lean.kernel_eval](../logs/conformance.log)、[GeneratedExamples](../logs/GeneratedExamples.log)：具体的な値をカーネルで検査した。 |
| Formatter | [整形](../frontend/formatter.py) | [frontend.format.semantic_preservation_and_idempotence](../logs/conformance.log)、[I07](../logs/integration.log)：再解析後の意味が同じで、二度目は変更なし。コメントと構文エラーは [個別試験](../logs/frontend.log) で確認した。 |
| Linter | [共通解析](../frontend/analyzer.py)、[CLI](../tooling/cli.py) | [cli.check.x_times_1_warns_once、cli.check.x_times_2_no_warning](../logs/conformance.log)：`x*1` のみ警告し、`1*x`、`x*2`、`x*true` で誤発火しない。 |
| LSP 編集 | [サーバー](../tooling/lsp.py)、[座標変換](../tooling/lsp_positions.py) | [lsp.hover.multiplication_has_type_u32](../logs/conformance.log)、[I07](../logs/integration.log)：`*` は u32。`2` 削除で `[28,28)` の E0001、復元で解消。整形後の再実行は `[7,1]`。 |
| 型エラー | [型と診断](../frontend/parser.py)、[LSP](../tooling/lsp.py) | [cli.check.mul_type_mismatch_true、lsp.diagnostics.type_mismatch_true_span](../logs/conformance.log)、[I03](../logs/integration.log)：`x*true` で `true` 全体 `[26,30)` が E0002。自動変換なし。 |
| 処理順に依存しない結果 | [CPU](../frontend/analyzer.py)、[GPU](../gpu/compiler/engine.py) | [frontend.analyze.reverse_stability](../logs/conformance.log)、[I06](../logs/hardware.log)、[GPU M07](../logs/gpu.compiler.log)：逆割り当てでも宣言順の IR と位置順の診断を保持。宣言自体を並べ替えると新しい宣言順に従う。 |

## その他の要求と確認範囲

| 節 | 実装・試験 | 結果と限界 |
|---|---|---|
| 1〜5、7 | [Seed](../seed/README.md)、[TestV0Execution と TestDiagnostics](../logs/seed.log)、[固定した境界値](../conformance/expected_edges.json) | u32 の折り返し、シフト量31・32・33、スコープ、代入、条件分岐、有界反復、前方呼び出し、直接・間接再帰の拒否、読み取り専用 `[u32]` と trap。一般の契約評価器、バイト列の意味上の失敗分類、画像処理と CRC は未実装。 |
| 6、7 | [RedAt](../proofs/RedAt.lean)：`index_lt_length`、`intermediates_fit`、`machineIdx_toNat`、`red_at_safe` | [Lean 実行と公理](../logs/RedAt.log)。`x<w`、`y<h`、`length=4*w*h`、`length<2^32`、入力値が32ビットに収まることを仮定。契約違反の実行時検出は対象外。 |
| 8、9 | [設計判断](ADR.md)、[宣言と規則表](../language/README.md)、[I01](../logs/integration.log) | 同一 C₀ のまま表を逆転し復元した。`x=3` の値は 7 → 8 → 7。新規演算の出力器を自動生成する仕組みはない。 |
| 10 | [編集試験](../logs/tooling.log)、[I04、I07](../logs/integration.log)、[I06](../logs/hardware.log) | 同一版の編集、順序、再整形を検査。自己入力は `op_rows` の次の `op_at` で停止。Stage 2 と Stage 3 の比較は未実行。 |
| 12 | [v0 の mul32](../language/v1.fool)、[Lean のモデル](../proofs/Mul32.lean) | [run_invariant、mul32_eq_mul](../logs/Mul32.log) は任意の `BitVec 32` で成立。[M13](../logs/mutations.log) はシフト方向の誤りを検出。翻訳の意味保存を証明したわけではない。 |
| 13 | [配置](../placement.py)、[手書きの入力と期待値](../conformance/placement_cases.json) | [placement.layout、placement.owners](../logs/conformance.log)：`[2,0,3]` の開始は `[0,2,2]`、所有者は 0,0,2,2,2。`[0,0]` は空、`[4294967295,1]` は `OverflowError`。上限ちょうどは配置長のみ検査した。 |
| 13.1 | [v0 の字句・深さ・親・出力](../bootstrap/README.md)、[GPU の段間転送](../gpu/compiler/README.md) | [I02](../logs/integration.log)：85関数×5入力、括弧512重を含む。CPU と v0 でトークンと木を比較。[GPU 個別試験](../logs/gpu.compiler.log) と [実測](../gpu/compiler/results/measurements.md) は別経路。 |
| 14〜16 | [原実験](../fool-probe.py)、[ハッシュ](../logs/original.log) | [E01〜E03 の再実行](../logs/probe.log)。過去の計測値は今回の結果に置き換えない。 |
| 17 | [E04 実装](../research/e04/impl.py)、[独立評価](../research/e04/tests/oracle.py) | [14試験](../logs/e04.log) と [計測表](../research/e04/results/e04_bench.csv)。局所容量、比較、前処理、同期、仕事量、依存段数を [別々に評価](proposals/E04.md) した。 |
| 18 | [GPU 解析](../gpu/compiler/engine.py)、[三つの出力](../targets/README.md) | [実機での結合](../logs/hardware.log)、[出力別の集計](../logs/targets.log)、[実行アダプタ](../logs/adapter.log)。実機以外のアダプタでの挙動は未確認。 |

## 反例と再検査

- `truex` の先頭を真偽値と誤認した問題は、語全体を調べるように修正した（I02、I03）。
- 独立の再帰下降評価器は括弧512重で [再帰上限を超えた](../logs/first-integration.log)。
  凍結済みの評価器は変えず、この入力だけ期待する木を引数参照1個と手書きした（I02）。
- [I08〜I10](../logs/integration.log) は `fn memory` の export 衝突、仮引数120個と121個の境界、重複名、二項式に誤った型 ID を付けた入力を検査する。
- [実際の診断列](../logs/examples.log) では `x++2` の二つの範囲は一致した。
  `fn f(x:u32)->u32{return x*}}` では CPU が `[26,26)` と `[27,28)`、GPU が `[26,26)` だけを返した。
  両方とも拒否するが、回復後の診断列の一致は未達である。
- [M01〜M13](../logs/mutations.log) は優先順位、意味 ID、配置、警告、整数上限、診断範囲、空白、各出力、シフトを変えた隔離コピーをすべて検出した。
  この結果は、列挙した13種類の誤りの検出能力を示す。

## 草案08で追加した要求と試験

第19節に対応する P1 回帰の入口は `qa/check_p1.py`、個別実装の入口は `python -m targets.test_targets`、frontend/tooling の unittest、`bootstrap/tests/test_stage.py` である。

| 要求 | 実装 | 独立期待値・回帰試験 |
|---|---|---|
| 深い式を非再帰で 3 出力と評価まで通す | [IR](../targets/ir.py)、[Wasm](../targets/wasm.py)、[WGSL](../targets/wgsl.py)、[Lean](../targets/lean.py) | [P1 期待値](../conformance/p1_expected.json) の deep 35 件。左鎖 999/1000/1001/1024、右入れ子 512、括弧 1,023 対、平衡木 1,024/1,025 葉を受理し、閉形式 `(n*x) mod 2^32` と Wasm(V8)・WGSL(実 GPU)・Lean `#eval` で照合。1,025 項・括弧 1,024 対・右 513 項は `E0006`。 |
| WGSL の一時変数形 | [WGSL](../targets/wgsl.py) | 高さ 192 以下は従来形、193 以上は `let tN`。`targets.test_targets` の wgsl 8 件で 193/194/259/999/1000/1001/1024 と乗算・混合・右結合・DAG を実 GPU 実行。 |
| 巨大リテラル | [parser](../frontend/parser.py) | [P1 期待値](../conformance/p1_expected.json) の literal 33 件。5,000 桁 0 は値 0、5,000 桁 9 は `E0004`、先頭ゼロ、W0001、4,300/4,301 桁境界、CLI と LSP の一致。 |
| LSP の原子的公開と復帰 | [LSP](../tooling/lsp.py) | [P1 期待値](../conformance/p1_expected.json) の lsp 29 件。同じ版・古い版・非整数版・無効編集・例外注入・CRLF/絵文字・編集中の欠損・次の正常編集での復帰を実 stdio で確認。 |
| 移動と文書の整合 | [check_links](../qa/check_links.py)、[CI](../.github/workflows/ci.yml) | 追跡 Markdown の相対リンクとアンカー、CPU 必須群と GPU 任意群の分離。 |
| 自己ホストの再現と証跡 | [Stage runner](../bootstrap/stage.py) | `bootstrap/tests/test_stage.py` 5 件。Stage1 成功、Stage2 は byte 632 の `if` で停止、Stage3 未実行を固定し、成功に読み替えない。 |
| GPU 上の Wasm 命令長 | [wasm_wgsl](../gpu/compiler/wasm_wgsl.py)、[engine](../gpu/compiler/engine.py) | `gpu.compiler.tests.test_wasm_plan` 16 件。SLEB 境界、規則入替え、複数関数、reverse、16,384 項、空・エラー・未対応。バイト出力とモジュール枠は未実装。 |
