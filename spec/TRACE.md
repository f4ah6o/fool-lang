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

## 草案09で追加した要求と試験

| 要求 | 実装 | 正常例・拒否例・試験 |
|---|---|---|
| 比較・bool・if/else・早期 return | [lexer](../bootstrap/lexer.fool)、[parser](../bootstrap/parser.fool)、[wasm](../bootstrap/wasm.fool)、[host](../bootstrap/host.mjs) | [test_control.py](../bootstrap/tests/test_control.py) 27 件。符号なし比較 6 種の境界、bool 引数・戻り値、両枝実行、入れ子、else-if、片側 return、全経路戻り値不足・到達不能（コード 6）、条件非 bool・戻り値型不一致（2）。 |
| 複数宣言・呼び出し・単一モジュール | [module.fool](../bootstrap/module.fool)、[parser](../bootstrap/parser.fool)、[host](../bootstrap/host.mjs) | [test_multi.py](../bootstrap/tests/test_multi.py) 25 件。前方参照、0 引数・複数引数、入れ子呼び出し、40 関数、決定的番号、`memory` export。重複・予約名（5）、未定義（3）、引数不一致（2）、再帰（6）。 |
| let・代入・スコープ・locals | [parser](../bootstrap/parser.fool)、[wasm](../bootstrap/wasm.fool)、[host](../bootstrap/host.mjs) | [test_locals.py](../bootstrap/tests/test_locals.py) 39 件（独立レビュー）、[test_ops.py](../bootstrap/tests/test_ops.py) の拒否例。未定義（3）、同一ブロック重複（5）、読み取り専用代入（7）、型不一致（2）、120 引数+10 local の ULEB。 |
| シフト・`&`・有界 for・バッファ | [parser](../bootstrap/parser.fool)、[wasm](../bootstrap/wasm.fool)、[host](../bootstrap/host.mjs) | [test_ops.py](../bootstrap/tests/test_ops.py) 30 件。シフト 31/32/33、u32 最大、0 回反復、上限の開始時評価、`[u32]` ABI、`len`、末尾・境界外 trap、`mul32` 固定+乱数 369 組。 |
| Stage1/2/3 と C0 なし再構築 | [stage.py](../bootstrap/stage.py) | [test_stage.py](../bootstrap/tests/test_stage.py) 16 件。実コンパイラで Stage1/2/3 成功、Stage2=Stage3 29,910 bytes、`self_hosted=true`。Stage2 Wasm を Node のみで実行した再構築も同一バイト。失敗・後退・byte 不一致はテストダブルで FAIL。 |
| Flat IR v2 | [flat_ir.py](../targets/flat_ir.py) | [test_flat_ir.py](../targets/tests/test_flat_ir.py) 11 件。旧式木との往復、旧 3 出力のバイト一致、DAG、深さ 10,000 項、版違い・非正準順・不正参照の拒否。 |
| GPU の後置配置・命令バイト・モジュール | [wasm_wgsl.py](../gpu/compiler/wasm_wgsl.py)、[engine.py](../gpu/compiler/engine.py) | `gpu.compiler` 86 件、[test_wasm_bytes.py](../gpu/compiler/tests/test_wasm_bytes.py) 10 件。SLEB/ULEB 境界、非可換でない演算の順序をバイト列で確認、GPU モジュールと CPU 参照・Node 実行の一致、複数関数、reverse。 |
| Lean の評価一致 | [IrSemantics.lean](../proofs/IrSemantics.lean) | Lean 4.24.0 で 23 定理、依存公理は `propext`/`Quot.sound` のみ、`sorry`/`admit` なし。旧式木・生成 Lean 定義・Flat IR の評価一致。 |
| LSP の不正編集拒否 | [lsp_positions.py](../tooling/lsp_positions.py) | [test_positions.py](../tooling/tests/test_positions.py) 単体追加、[test_lsp.py](../tooling/tests/test_lsp.py) 実 stdio。`[{}]` と逆転 range を拒否し、通知全体を原子的拒否。明示空文字削除は維持。 |
| CI の CPU 必須群 | [ci.yml](../.github/workflows/ci.yml)、[check_p1.py](../qa/check_p1.py)、[test_targets.py](../targets/test_targets.py) | `targets.test_targets --cpu` 41 件（GPU 探索なし）、P1 CPU 群 95 件、IrSemantics 2 段検査を CPU 必須へ追加。実 GPU 群は独立。 |

## 草案10で追加した要求と試験

Draft 10 の到達点と未達は [docs/STATUS.md](../docs/STATUS.md)、ABI の正本は [docs/DRAFT10-ABI.md](../docs/DRAFT10-ABI.md) に記す。下表の試験件数は 2026-12-23 の作業ツリーで確認したものであり、S のサイズとハッシュは固定期待値にしない。

| 要求 | 実装 | 正常例・拒否例・試験 |
|---|---|---|
| コンパイル全体を fool に移す | [driver.fool](../bootstrap/driver.fool)、[bootstrap/__init__.py](../bootstrap/__init__.py) | 字句・宣言・式・型・スコープ・文・Wasm 生成・リンク・ABI を driver が実装し、S は 200 関数・317,158 bytes。独立 QA [test_draft10_qa.py](../bootstrap/tests/test_draft10_qa.py) 22 件と Stage 試験で、未見プログラムのコンパイルと実行を確認。 |
| 新しいコンパイル ABI v1 | [DRAFT10-ABI.md](../docs/DRAFT10-ABI.md)、[driver.fool](../bootstrap/driver.fool)、[host10.mjs](../bootstrap/host10.mjs) | [test_host10.py](../bootstrap/tests/test_host10.py) 43 件（うち任意の実ドライバ試験 1 件は環境変数ガードで skip）。成功、容量不足（ヘッダ 32 bytes 未満を含む）、ソース拒否、不正要求、空入力の error 1・位置 0、`memgrow` 失敗の status 3、32 バイトヘッダ、取得関数、容量境界を検査。 |
| 汎用線形メモリプリミティブ | [seed/c0/codegen.mbt](../seed/c0/codegen.mbt)、[driver.fool](../bootstrap/driver.fool) | `mload8`・`mstore8`・`mload32`・`mstore32`・`memgrow` を C0 と次版に追加。C0 が更新後の S をコンパイルすること（[test_names.py](../bootstrap/tests/test_names.py) の `test_c0_compiles_the_updated_compiler`）、次版が自分自身と規則反転した S' をコンパイルすること（Stage と [test_draft10_qa.py](../bootstrap/tests/test_draft10_qa.py) の規則反転）を確認。 |
| 最小ホストと責務境界 | [host10.mjs](../bootstrap/host10.mjs)、[abi.py](../bootstrap/abi.py) | [test_host10.py](../bootstrap/tests/test_host10.py) の隔離 CLI・依存検査、[test_draft10_qa.py](../bootstrap/tests/test_draft10_qa.py) の負の対照。host10 は `node:fs` だけを import して旧 host を参照せず、コンパイラ Wasm は import を持たず ABI を export する。host10 とコンパイラ Wasm とソースだけを置いた空ディレクトリでコンパイルと Node 実行に成功。 |
| 宣言数と大規模な呼び出しグラフ | [module.fool](../bootstrap/module.fool)、[driver.fool](../bootstrap/driver.fool) | [test_names.py](../bootstrap/tests/test_names.py) 7 件。63/64/65/112/127/128/129/300/500 関数で、宣言表・前方参照・非循環・自己・相互・長い循環・未定義・引数数・予約名・重複を、旧経路と `let` を足した経路の双方で比較。`module.fool` の `calls_error` は 2048 関数まで対応し、2049 以上は error 1。driver は明示スタックの DFS で固定上限を持たない。 |
| 未見プログラムの独立 QA | [test_draft10_qa.py](../bootstrap/tests/test_draft10_qa.py) | 22 件。Stage1/2/3 で未見正例 96、異常系 53、バッファ境界 4 を、新 ABI でコンパイルし `wasm-validate` と Node 実行で照合。加えて ABI 契約、同じインスタンスでの再利用、規則反転 S'、旧ホスト非依存の負の対照。期待値は独立の Python 参照と旧コンパイラの対照で検証し、被試験コンパイラから生成しない。 |
| Stage 判定の分離と固定点 | [stage.py](../bootstrap/stage.py)、[bootstrap/README.md](../bootstrap/README.md) | [test_stage.py](../bootstrap/tests/test_stage.py) 28 件。実コンパイラで Stage1/2/3 が成功し、Stage2=Stage3 84,109 bytes、`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` がすべて `ok`、`self_hosted=true`。判定の欠落・失敗・容量不足・不正要求・隔離失敗はテストダブルで FAIL になる。 |
| 文書モードと単一モジュールの区別 | [DRAFT10-DOCUMENT-MODULE.md](../docs/DRAFT10-DOCUMENT-MODULE.md) | `document=True` は 1 宣言 = 1 独立モジュールの契約で、別宣言の呼び出しは error 3。S は文書モードで byte 1,131 の `op_rows()` 呼び出しにより error 3 になるが、単一モジュール経路は S 全体を受理する。I04 分割は提案のみで [test_integration.py](../test_integration.py) は未変更。 |
| 構文対応表 | [DRAFT10-SYNTAX-MATRIX.md](../docs/DRAFT10-SYNTAX-MATRIX.md) | CPU・GPU・bootstrap・LSP・Formatter・Linter の受理範囲と自己入力との差分を整理。bootstrap だけが S の構文を受理する。S の数値は作成途中のスナップショットであり、再測定時に更新する。 |
| GPU の完全な Wasm モジュール生成 | [wasm_wgsl.py](../gpu/compiler/wasm_wgsl.py)、[engine.py](../gpu/compiler/engine.py)、[gpu/compiler/README.md](../gpu/compiler/README.md) | `gpu.compiler` 94 件（既存 86 + [test_wasm_framing.py](../gpu/compiler/tests/test_wasm_framing.py) 8）。実 GPU Apple M4 Metal IntegratedGPU でセクション長・export 名・locals・end・モジュール枠を生成し、CPU の `assemble_module` を禁止した状態でも成功。長さ 127/128、関数数 126〜129、非整列の export 名、複合エラーを検査。 |
| GPU と CPU の受理範囲・診断差 | [gpu/compiler/README.md](../gpu/compiler/README.md)、[DRAFT10-SYNTAX-MATRIX.md](../docs/DRAFT10-SYNTAX-MATRIX.md) | [Draft 10 実測](../gpu/compiler/results/draft10-e-gpu-framing.md)。GPU は ASCII・コメントなし・一引数 u32 の式関数専用で、S は先頭の `//` で E0001。コメント、複合エラー時の回復、非 ASCII の範囲、`W0001` の有無で診断が異なる。ソフトウェアアダプタと GPU 不在は未実行。 |
| Lean: Flat IR の lowering の `WF` と木の復元 | [FlatIRRoundTrip.lean](../proofs/FlatIRRoundTrip.lean)、[IrSemantics.lean](../proofs/IrSemantics.lean) | Lean 4.24.0 で 12 定理、終了値 0、[実行ログ](../proofs/logs/FlatIRRoundTrip.lean.log)。`lower_wf`、`buildTable_lower`、`evalFlat_lower_via_tree` を含む。`sorry`・`admit` なし。依存公理は `propext`・`Quot.sound` と、`omega` を使う証明の `Classical.choice`。Python 実装・Wasm/WGSL/GPU 生成・bootstrap S は範囲外。 |
| 文書同期と CI 必須群 | [check.py](../check.py)、[ci.yml](../.github/workflows/ci.yml) | `bootstrap-names`、`host10`、`draft10-qa`、`FlatIRRoundTrip` を必須群に追加。Draft 10 の最終 `check.py` と Actions の実結果は [docs/STATUS.md](../docs/STATUS.md) に記録する。 |

## 草案11で追加した要求と試験

Draft 11 の ABI 正本は [DRAFT11-ABI.md](../docs/DRAFT11-ABI.md)、現在の実測・未達は [docs/STATUS.md](../docs/STATUS.md) にある。下表の件数と結果は lead が確認した最終ローカル実行、Stage のサイズ・ハッシュは実行ごとの manifest の記録で、固定期待値にしない。

| 要求 | 実装 | 正常例・拒否例・試験 |
|---|---|---|
| 上限超過・容量折り返しを失敗として通知 | [driver.fool](../bootstrap/driver.fool)、[DRAFT11-ABI.md](../docs/DRAFT11-ABI.md) | `workspace_required` / `scratch_required` は `MAX_SOURCE_BYTES=4,194,304` 超過に `0xffffffff`。独立 QA [CapacityModel](../bootstrap/tests/test_draft11_qa.py) は 83 長さを任意精度モデルと比較し、容量取得でページを増やさないことを確認。0、178956966〜178956968、MAX、MAX+1、u32 最大、高位値と固定乱数を含む。 |
| 呼び出し側の scratch と反復高水位 | [compile_v2](../bootstrap/driver.fool)、[host10.mjs](../bootstrap/host10.mjs)、[abi.py](../bootstrap/abi.py) | [test_draft11_abi.py](../bootstrap/tests/test_draft11_abi.py) は 13 tests OK。`0xa5`・`0xff` などの汚れた scratch、再利用、小→大→小、過小 scratch、重なりは呼び出し側の責務、旧 v1 の区別を検査。独立 QA は同一インスタンスの混合 1,227 回を新規インスタンスと照合し、1 ページのまま最大通過後 1,209 回不増。S の反復、入力・出力位置の変更、ガードバイト、手動 capacity 迂回の拒否も確認（[ReuseAndMemory](../bootstrap/tests/test_draft11_qa.py)）。 |
| コンパイラの配布物と配布物だけの自己再構築 | [dist.py](../bootstrap/dist.py)、[test_distribution.py](../bootstrap/tests/test_distribution.py) | 11 tests OK: Stage2 `compiler.wasm`・S `compiler.fool`・`launcher.mjs`・`README.md`・`manifest.json`・`SHA256SUMS` の内容とハッシュ、利用説明のコマンド、別ディレクトリで Node のみによる Stage2=Stage3 生バイト一致、未見プログラムのコンパイルと実行、同一インスタンスの混合ケース、欠損・破損 Wasm、欠損ソース、ランチャー欠落、ハッシュ不一致、Node 不在、開発ツリー遮断の負の対照。独立 QA は配布物の空ディレクトリでの隔離再構築と未見実行を別に検査し、Stage2 85,233 bytes の一致を確認（[DistributionOnly](../bootstrap/tests/test_draft11_qa.py)）。 |
| 既存ホスト・Stage の v2 経路 | [stage.py](../bootstrap/stage.py)、[test_host10.py](../bootstrap/tests/test_host10.py)、[test_stage.py](../bootstrap/tests/test_stage.py) | host10 は 58 tests OK、stage は 28 tests OK。host10 は `compile_v2` を必須とし、出力前の領域・容量・memory を検査する。Stage2/3 の成果物は v2 の host10 で生成し、`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` を別々に記録する。実行ごとの manifest と件数は [docs/STATUS.md](../docs/STATUS.md) を参照。 |
| 線形メモリプリミティブの純粋性の特徴付け | [driver.fool](../bootstrap/driver.fool)、[test_purity.py](../bootstrap/tests/test_purity.py)、[DRAFT11-PURITY.md](../docs/DRAFT11-PURITY.md) | 8 tests OK: 純粋な式、5 プリミティブの通常ソース受理、外部 store の残存、同じ引数で結果が変わる load、memgrow の観測、利用者 helper 経由の副作用、利用者宣言が組込みに隠れる挙動、S が五つを使うこと。能力分離の提案と既定の意味維持は [ADR](ADR.md) §13、未決事項。 |
| 容量計算の Lean モデル | [CapacityBounds.lean](../proofs/CapacityBounds.lean)、[proofs/README.md](../proofs/README.md) §6 | `lean proofs/CapacityBounds.lean` は Lean 4.24.0 の実カーネルで終了 0。`workspaceRequired_lt_u32`・`scratchRequired_lt_u32` の依存公理は `[propext, Quot.sound]`、`over_limit_is_sentinel` はなし。境界の例を `by decide` で確認。Wasm 実装との対応は QA の実 export 試験、割当・ポインタ重なり・コンパイル正しさは対象外。 |
| GPU の制御フローフロント | [engine.py](../gpu/compiler/engine.py)、[wgsl.py](../gpu/compiler/wgsl.py)、[DRAFT11-GPU-CONTROL-IR.md](../docs/DRAFT11-GPU-CONTROL-IR.md) | 既存の `analyze` を変えず、`control_ir(source, rules)` を追加。実 GPU の Apple M4 / Metal で、行コメント・複数引数・局所変数と代入・早期 return を含む if/else・有界 for 等の境界 9 件と未加工 `mul32` を通過。結果と限界は [gpu/compiler/README.md](../gpu/compiler/README.md) の Draft 11 節を参照。 |
| GPU の制御計画から Wasm 符号化 | [control_wasm.py](../gpu/compiler/control_wasm.py)、[wasm_wgsl.py](../gpu/compiler/wasm_wgsl.py)、[test_control_wasm.py](../gpu/compiler/tests/test_control_wasm.py) | 注入した命令計画の GPU 符号化・境界値・locals・export・複数関数の 10 件と、未加工 `mul32` の実 GPU エンドツーエンド 1 件を分離し、11 tests OK。`mul32` は 37 命令・13 dispatch、116 bytes の GPU 生成 Wasm が独立 CPU 参照とバイト一致し、検証成功、Node で 1,200/1,200 組一致。独立 QA は別に 1,110/1,110 組一致。[証跡](../gpu/compiler/results/draft11-e-gpu-control-wasm.md)と[DRAFT11-QA](../docs/DRAFT11-QA.md)を参照。 |
| 必須回帰・CI 成果物 | [check.py](../check.py)、[ci.yml](../.github/workflows/ci.yml) | `bootstrap-purity`・`draft11-abi`・`distribution`・`draft11-qa`・`CapacityBounds` を追加。CPU 必須で配布ビルドとアーティファクト `fool-dist-draft11` を取得可能にし、GPU 制御試験は任意の実 GPU ジョブに分離する。ローカルの各群と独立 QA の結果、最終 CI の状態は [docs/STATUS.md](../docs/STATUS.md) に記録する。 |

## 草案12で追加した要求と試験

Draft 12 の正本は [DRAFT12-GPU-CONTROL-IR.md](../docs/DRAFT12-GPU-CONTROL-IR.md)、[DRAFT12-ABI.md](../docs/DRAFT12-ABI.md)、[DRAFT12-QA.md](../docs/DRAFT12-QA.md) にある。実測値は [docs/STATUS.md](../docs/STATUS.md) を正とし、下の件数は最終ローカル実行の記録である。

| 要求 | 実装 | 正常例・拒否例・試験 |
|---|---|---|
| A: GPU 制御フローの全経路 return | [wgsl.py](../gpu/compiler/wgsl.py)、[test_control_flow_d12.py](../gpu/compiler/tests/test_control_flow_d12.py) | 指示書の 5 反例を実 GPU で検査。先頭 3 件は E0006（42/46/28 バイト）で拒否、後 2 件は受理し Node で [8,7] を確認。入れ子・到達不能文・for 内 return 後の return を含む 20 tests。既存 20 tests と合わせて 40 tests OK。独立 QA の A/A2 も PASS。 |
| B: GPU 複数宣言・名前解決・呼び出し・再帰 | [program_ir.py](../gpu/compiler/program_ir.py)、[test_program_ir.py](../gpu/compiler/tests/test_program_ir.py) | **PASS**。状態機械（式待ち/再開待ち）、関数別固定命令領域、GPU 重複宣言検査、closure メタ、引数型検査、直接・相互・間接再帰、前方参照、関数数境界を実 GPU で検査。21 methods OK。`else if` チェーンは未対応（E0001）。 |
| C: GPU 複数シグネチャ Wasm 符号化 | [program_wasm.py](../gpu/compiler/program_wasm.py)、[test_program_wasm.py](../gpu/compiler/tests/test_program_wasm.py) | 注入計画 12 tests OK。call 前後参照、0/3 引数、7/8/9/128/129 locals、i32.const SLEB 境界、call 先 0/128、関数数 63/64/65/127/128/129、名前長 127/128、body 長 127 境界。独立 CPU 参照とバイト一致、wasm-validate、Node 実行、負例でモジュール非公開、GPU バッファ資源を報告。 |
| M2/M3: 未加工 v1.fool 全体 | [program_ir.py](../gpu/compiler/program_ir.py)、[program_wasm.py](../gpu/compiler/program_wasm.py)、[qa/draft12_independent.py](../qa/draft12_independent.py) | **PASS**。M2 前方参照二関数は独立オラクル・CPU Stage2 と一致。M3 未加工 `language/v1.fool` は 8 関数・681 bytes の単一 Wasm になり、独立 CPU 参照とバイト一致、`wasm-validate` 成功、全公開関数が CPU Stage2/Stage3・独立期待値と一致（`mul32` 1,250 組）。独立 QA は全 14 チェック PASS。次目標の `lexer.fool`（M4）は未着手。 |
| D: 通常 API の ABI v2 統一と能力分離 | [bootstrap/__init__.py](../bootstrap/__init__.py)、[test_draft12_api.py](../bootstrap/tests/test_draft12_api.py)、[DRAFT12-ABI.md](../docs/DRAFT12-ABI.md) | 21 tests。`run` が host10/compile_v2 だけを使い、`host.mjs` を物理的に外した隔離コピーで通常経路が動くこと、`run_legacy`/`run_document` が明示互換であること、実験的 purity モードが直接・間接・シャドウ・到達不能関数を扱うこと、既定 ABI が不変であることを検査。D の独立 QA（Stage2/3 固定点・Node 単独配布）も PASS。 |
| E: 次の実ソースと並列性 | [DRAFT12-E-NEXT-SOURCE.md](../docs/DRAFT12-E-NEXT-SOURCE.md)、[draft12-e-next-source.json](../gpu/compiler/results/draft12-e-next-source.json) | `bootstrap/lexer.fool` の宣言・依存・使用構文の棚卸し、Draft 11 経路の実 GPU 測定、gid.x の担当範囲、最初の未対応入力と拡張点。Draft 12 プログラム経路での再測定は実装待ち。 |
| F: 独立 QA・CI・配布物 | [qa/draft12_independent.py](../qa/draft12_independent.py)、[test_draft12_qa.py](../bootstrap/tests/test_draft12_qa.py)、[ci.yml](../.github/workflows/ci.yml) | A/A2/D の独立検証、M2/M3/R の実 GPU 検証、CPU 必須の配布物・固定点、任意 GPU ジョブへの分離。結果は [DRAFT12-QA.md](../docs/DRAFT12-QA.md) と [docs/STATUS.md](../docs/STATUS.md)。 |
| G: Lean と開発ツール | [ReturnPaths.lean](../proofs/ReturnPaths.lean)、[DRAFT12-G-EVIDENCE.md](../docs/DRAFT12-G-EVIDENCE.md) | Lean は実カーネルで終了値 0、`sorry` なし、`alwaysReturns_sound` の公理は `[propext]` のみ。CPU frontend/LSP/Linter/Formatter の v1.fool 対応は未実施で、既存の式関数範囲を維持する。 |


## Draft 13 追記（2026-12-24）

| 項目 | 実装・試験 | 結果 |
|---|---|---|
| A スコープ 6 反例 | [program_ir.py](../gpu/compiler/program_ir.py)、[test_program_ir.py](../gpu/compiler/tests/test_program_ir.py) | 6 反例すべて CPU Stage2 と一致（1/3 は E0003、2/4/5/6 は実行値一致）。21 methods OK（最終報告） |
| B bool・配列 ABI | 同上、[test_program_wasm.py](../gpu/compiler/tests/test_program_wasm.py) | bool 引数・戻り値・比較・呼び出し、`[u32]` の base+len 物理展開、配列引数、32 超引数の高ワードを実装。注入テスト 15/15 OK（end-to-end 含む） |
| C i32.load・境界検査 | [program_wasm.py](../gpu/compiler/program_wasm.py)、[qa/draft13_independent.py](../qa/draft13_independent.py) | `28 02 00` の正準 i32.load、`i>=len` の unreachable trap、`len(s)`、`s[i]` を実装。D13 GPU QA の 5 群 PASS |
| M2/M3 v1+lexer 16 関数 | [qa/draft13_independent.py](../qa/draft13_independent.py)、[qa/draft13_runner.mjs](../qa/draft13_runner.mjs)、[logs/draft13-qa-report.json](../logs/draft13-qa-report.json) | 2,345 bytes、16 export 宣言順、wasm-validate/Node validate OK。全 16 関数 5,696 ケース、トークン列 17 入力・6,348 トークン/実装、変異 7/7 kill。lexer は Node/V8 の CPU Wasm ランタイムで実行 |
| M4 parser 67 関数 | [docs/DRAFT13-M4-PARSER.md](../docs/DRAFT13-M4-PARSER.md)、[gpu/compiler/results/draft13-m4-smoke.json](../gpu/compiler/results/draft13-m4-smoke.json) | 未加工 v1+lexer+parser を GPU で 12,660 bytes にコンパイル、wasm-validate OK。スカラー 16 export 969 ケース 0 mismatch。配列を受ける parser export の実トークン列実行は未実施 |
| Draft 12 回帰 | [qa/draft12_independent.py](../qa/draft12_independent.py)、[logs/draft12-qa-report.json](../logs/draft12-qa-report.json) | 新 Stage 基準で 14/14 PASS |

## Draft 14 追記（2026-12-24）

| 項目 | 実装・試験 | 結果 |
|---|---|---|
| M0 基準・2 回再生成・ABI 検査 | [draft14_independent.py](../qa/draft14_independent.py)、[DRAFT14-GPU-PARSER-EXEC.md](../docs/DRAFT14-GPU-PARSER-EXEC.md) | 67 関数 Wasm（12,660 B, SHA-256 `86f75029...`）を WebGPU (`llvmpipe` Vulkan) で 2 回再生成し完全一致。import 0、67 export 順・物理署名一致、`wasm-validate` OK。fresh Stage2===Stage3 (85,233 B) |
| M1 字句→パーサー入力 (`s,a,b,t`) | [draft14_runner.mjs](../qa/draft14_runner.mjs)、[draft14_independent.py](../qa/draft14_independent.py) | `token_end==0` のみスキップ（`kind==4` 一括削除禁止）、手書き逐バイト golden 8 件・`decimal(check=0/1)` 6 件・非ゼロ base/逆順/`memory.grow`/前後カナリア/連続実行すべて PASS |
| M2・M3 同一インスタンス実ソース解析 | [draft14_runner.mjs](../qa/draft14_runner.mjs)、[test_draft14_qa.py](../bootstrap/tests/test_draft14_qa.py)、[ci.yml](../.github/workflows/ci.yml) | 全 65 ケース（`v1.fool` 8 宣言、`lexer.fool` 8 宣言、`parser.fool` 51 宣言、3 ファイル連結 67 宣言・未消費 0、構文/エラー行列、seed `20261224` 24 件）で GPU = CPU Stage2 = CPU Stage3 = golden 一致。35 種類の Wasm export を計 187,741 回実行。変異 6/6 KILLED。保存 Wasm 再生 (`replay`) と実 WebGPU 生成 (`gpu`) を分離 |
| M4 次段コンパイラ (`compiler_source()`) | [DRAFT14-GPU-PARSER-EXEC.md](../docs/DRAFT14-GPU-PARSER-EXEC.md) | `v1+lexer+parser+wasm`（72 関数, 36,040 B）が 13,518 B 単一 Wasm へコンパイル成功。`+module.fool`（116 関数）および全文（203 関数）は byte 46,879 (`module.fool:421` `let f51: u32 = 0`) で `_MAX_LOCALS = 128` 超過 (`E0001`)、`driver.fool` は線形メモリプリミティブ未対応 |

## 草案16で追加した要求と試験

| 要求 | 実装 | 試験・検証結果 |
|---|---|---|
| P1-01 独立変異テスト（12 変異＋無効化対照） | [draft16_independent.py](../qa/draft16_independent.py) | `--group mutation` 12/12 KILLED（0 SURVIVED, 0 ERROR） |
| P1-02 GPU デバイス所有権・証跡・ハードウェア分離 | [context.py](../gpu/compiler/context.py)、[engine.py](../gpu/compiler/engine.py)、[program_wasm.py](../gpu/compiler/program_wasm.py) | [test_gpu_context.py](../gpu/compiler/tests/test_gpu_context.py) 4/4 OK、`--require-hardware` で `llvmpipe` を exit 77 拒否 |
| P1-03 `module.fool` 116 関数機能実行 | [draft15_runner.mjs](../qa/draft15_runner.mjs) (`--mode module116`) | 9 ケース全件で `G0 == Stage2` 一致 |
| P1-04 `G1 == C2` 必須判定と負例テスト | [draft15_independent.py](../qa/draft15_independent.py)、[draft16_independent.py](../qa/draft16_independent.py) | `--group qa-negative` 4/4 PASS、[test_draft16_qa.py](../bootstrap/tests/test_draft16_qa.py) 4/4 OK |
| P1-05 203 関数 `G0` vs `C1` Wasm 構造比較 | [wasm_equivalence.py](../qa/wasm_equivalence.py) | `--group equivalence` PASS（92 IDENTICAL / 0 LOCAL_RENAMING / 111 STRUCTURALLY_DIFFERENT / 0 UNSUPPORTED / 0 INVALID） |
| M4 構造化差分テスト＋Shrinker | [differential.py](../qa/differential.py) | `smoke` 100 件 0 mismatch（8.812 s）、`standard` 1,000 件 0 mismatch（88.991 s） |
| M6/M7 性能計測と安全なパイプラインキャッシュ | [draft16_benchmark.py](../qa/draft16_benchmark.py)、[context.py](../gpu/compiler/context.py) | `8_v1` cold 15,306 ms → warm 269 ms（56.9×、バイト一致）、`203_compiler` warm 24,253.6 ms（Frontend 99.5%） |
| M8 Browser Dawn 8KB 監査 | [browser_smoke.mjs](../qa/browser_smoke.mjs) | 全 3 WGSL ファイルが 8KB 以内（28 B / 0 B / 2,632 B） |
| M9 Lean 4 ローカル変数リネーミング証明 | [LocalRenaming.lean](../proofs/LocalRenaming.lean) | `sorry` / `admit` / 根拠のない `axiom` ゼロ、CI Lean 4.24 検証対象 |

## 草案17で追加した要求と試験

| 要求 | 実装 | 試験・検証結果 |
|---|---|---|
| D17-A ネイティブ実機 WebGPU 検証基盤 | [DRAFT17-NATIVE-GPU.md](../docs/DRAFT17-NATIVE-GPU.md)、[draft17_native_gpu.py](../qa/draft17_native_gpu.py)、[test_draft17_native_gpu.py](../bootstrap/tests/test_draft17_native_gpu.py) | 8→16→67→72→116→203 関数ラダー、2 回再生成決定性、`G1 == G2 == G3 == C2 == C3` 固定点検証、cold/warm 計測。契約試験 22/22 PASS。物理 GPU 未搭載環境では `--require-hardware` が exit 77 (`UNAVAILABLE`) を返す（実機結果は未測定・未捏造） |
| D17-B ブラウザ WebGPU 実実行とモード分離 | [DRAFT17-BROWSER.md](../docs/DRAFT17-BROWSER.md)、[index.html](../qa/draft17_browser/index.html)、[harness.mjs](../qa/draft17_browser/harness.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py) | localhost + Playwright Chrome (`SwiftShader`) で実 WGSL 11 本をエラー 0 でコンパイルし 1→203 関数 (`324,257` B, `5,067` workgroups, `44,117` tokens) を dispatch/readback。入力変更試験 (`wasm_changed=true`, `result_changed=true`) PASS。`browser_webgpu_live` / `physical_gpu` (`UNAVAILABLE`) / `software_webgpu` / `saved_replay` / `static_audit` を独立記録 |

## 草案18で追加した要求と試験

| 要求 | 実装 | 試験・検証結果 |
|---|---|---|
| D18-PR1 ブラウザ検証の必須モード判定・終了コード・負例・アダプタ分類・字句正しさ・CI 分離 | [draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[harness.mjs](../qa/draft17_browser/harness.mjs)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py)、[ci.yml](../.github/workflows/ci.yml) | `run_verification` 直接試験・CLI 終了値 (`0`/`1`/`77`、`FAIL` 優先)・例外/シェーダエラー/`device.lost`/タイムアウト/不正JSON/欠落・重複・空配列/変異欠落の FAIL 化、`classifyAdapter` (`physical_gpu`/`software_webgpu`/`unknown` 5 類)、`tokenize` dispatch vs 独立参照照合 + 3 変異検出、`/api/compile` の `server_reference` 明記、`cpu-required` と `browser-integration` の CI 分離 |
| D18-PR2 ブラウザ内フル WebGPU コンパイル・オフライン隔離・203 関数ラダー・ブラウザ `G0` 固定点 | [browser_bundle.py](../gpu/compiler/browser_bundle.py)、[compiler_gpu.mjs](../qa/draft17_browser/compiler_gpu.mjs)、[harness.mjs](../qa/draft17_browser/harness.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py)、[DRAFT18-BROWSER.md](../docs/DRAFT18-BROWSER.md) | 67 シェーダ（6 本を 3-binding プール化、262,359 B、決定性確認）を別コンテキスト隔離済み Playwright Chromium（SW 無効・静的資産 allowlist・`context.route("**/*", ...)`・注入プローブ `/api/offline-probe` 実証・`offline_network_requests=[]`）で実行。SSOT コアシェーダハッシュ照合、独立 Wasm 1.0 / ABI v2 検査、段階別デバイス証跡照合、動的未見 6 ケース・入力変異・2 回決定性・GPU 出力破損＆GPU IR 破損負例・未改変 `1→8→16→67→72→116→203` 全段 PASS。空 `G0` 反例回帰・単一フィールド欠落負例・デバイス不一致負例を追加。203 関数 `G0`（56,423 B, SHA-256 `a571188f...`）は別プロセス Node `host10.mjs` で未見子プログラム実行と `G1==G2==G3==C2==C3`（85,233 B）固定点を通過。`physical_gpu` は `UNAVAILABLE`（exit `77`） |

## 草案19で追加した要求と試験

| 要求 | 実装 | 試験・検証結果 |
|---|---|---|
| D19-1 ページ内 `WebAssembly.instantiate` 実行（ABI v2 境界・`memory.grow`・再利用） | [inpage_g0_runner.mjs](../qa/draft17_browser/inpage_g0_runner.mjs)、[harness.mjs](../qa/draft17_browser/harness.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py) | `execution_host="browser_inpage_webassembly"` を `node_host10` と分離。隔離ページ内で 203 関数 `G0` の ABI v2 7 項目（`MAX_SOURCE_BYTES=4,194,304` 番兵、空入力、容量 `<32`/`>=32`、`HEADER_BYTES+result_len` 境界リトライ、`memory.grow` 後ビュー再取得、5 回連続再利用、高水位メモリ `20,447,232` B）すべて PASS |
| D19-2 ページ内差分テスト（vs fresh CPU `Stage2`） | [inpage_g0_runner.mjs](../qa/draft17_browser/inpage_g0_runner.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py) | 固定シード `20261226`＋実行時生成 14 ケース（定数・分岐・ループ・配列・呼出・整数境界・シフト `0/1/31/32/33`・診断 `1..7`）で 14/14 PASS・0 mismatch vs fresh CPU `Stage2`（`minimal_failing_input=null`）。不一致注入負例で `minimal_failing_input` 出力を単体検証 |
| D19-3 ページ内自己コンパイル固定点（`G0→G1→G2→G3`） | [inpage_g0_runner.mjs](../qa/draft17_browser/inpage_g0_runner.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[DRAFT19-INPAGE-EXEC.md](../docs/DRAFT19-INPAGE-EXEC.md) | 隔離ページ内 `WebAssembly.instantiate` のみで `G0→G1→G2→G3` を完走（各 ~11.9 s, `high_water_memory_bytes=133,300,224`）し、fresh CPU `Stage2/Stage3` と生バイト一致（`85,233` B, SHA-256 `50af6458...`） |
| D19-4 GPU 同期ボトルネック最適化（`batched_pir_front_command_encoding`） | [compiler_gpu.mjs](../qa/draft17_browser/compiler_gpu.mjs)、[harness.mjs](../qa/draft17_browser/harness.mjs)、[draft17_browser_verify.py](../qa/draft17_browser_verify.py)、[test_draft17_browser.py](../bootstrap/tests/test_draft17_browser.py)、[ci.yml](../.github/workflows/ci.yml) | WGSL 無改変で複数 `(kind=2, kind=1)` ステップを 1 エンコーダ・1 読戻しに統合。同一マシン `SwiftShader` で `ladder_16fn`（SHA 一致・readbacks 6.88×・submits 13.43× 削減・壁時計 0.930×）、`ladder_67fn`（SHA 一致・readbacks 15.31×・submits 31.75× 削減・壁時計 1.120×）を検証。バイト不一致・削減なし負例を単体検証 |


