# Draft 13 — GPU で lexer.fool をコンパイルし、Node の Wasm ランタイムで使う

Status: **M0〜M3 到達、M4 は parser.fool を含む 67 関数の単一 Wasm 生成まで到達（2026-12-24）**。実 GPU は Apple M4 / Metal / IntegratedGPU。生成した lexer / parser は **CPU 上の Node/V8 WebAssembly ランタイムで実行**しており、GPU 上での lexer 実行や GPU セルフホストは達成条件ではない。

## 1. 完成条件ごとの結果

| 条件 | 結果 |
|---|---|
| GPU program_ir の名前解決と Wasm ローカル割り当ての分離 | スコープ深さによる束縛スタックを導入。`for` のループ変数は専用スコープ（外側の深さ+1）で導入し、`finish_for` がループ前の深さへ戻す。`if` の then 腕と else 腕は別スコープ（D+1 / D+2）。配列の長さスロットは隠しスロットで名前検索から除外。6 反例すべて CPU Stage2 と一致（§2） |
| 未加工バイトの連結から単一 Wasm（v1.fool + LF + lexer.fool） | `language/v1.fool + "\n" + bootstrap/lexer.fool` をそのまま `program_compile` へ渡し、実 GPU で 16 関数の単一 Wasm（**2,345 bytes**）を生成。関数抽出・plan 注入・名前特別扱い・ハッシュ分岐なし。LF 1 個は単なる区切り |
| 生成 Wasm を Node で実行し実ソースを字句解析 | GPU 生成 lexer の全 8 関数を単体比較し、driver は GPU 生成 export のみを呼んでトークン列を構築。17 入力・6,348 トークン/実装で CPU Stage2/3・独立期待値と一致（§3）。lexer は CPU の Wasm ランタイム上で動作する |
| Stage2/3 固定点・Node 単独配布・ABI v2・Draft 12 独立 QA 14 件の維持 | Draft 12 独立 QA を新しい Stage 基準で再実行し **14/14 PASS**（A 3、A2 2、M2 2、M3 1、R 4、D 2）。D 群で Stage2=Stage3 の生バイト一致・Node 単独配布を再確認 |
| 未加工 parser.fool の次のコンパイル試行 | `v1.fool + "\n" + lexer.fool + "\n" + parser.fool`（33,422 bytes、67 関数）を GPU で受理し、**12,660 bytes** の単一 Wasm（SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`）を生成。`wasm-validate` 成功。スカラー export 969 ケースで CPU Stage2・独立期待値と 0 mismatch（§5） |

## 2. M0: スコープ 6 反例（実 GPU と CPU Stage2）

変更前の GPU は、1 は拒否できたが 2 は 10（偶然一致）、3 は `i` が残り x を返す誤り、4 は 2 番目の `for i` を重複 E0005、5 は else の `t` を重複 E0005、6 は 6 で一致だった。修正後は次のとおり。

| # | 入力 | CPU Stage2 | GPU 修正前 | GPU 修正後 |
|---|---|---|---|---|
| 1 | `fn f(x:u32)->u32 { if x == 1 { let y:u32 = 42 } return y }` | 拒否 E0003 @55 | 拒否 E0003 | 拒否 E0003 @55 |
| 2 | `fn f(x:u32)->u32 { let y:u32 = 10 if x == 1 { let y:u32 = 20 } return y }` | 常に 10 | 常に 10 | 常に 10（x=0,1,4 → 10,10,10、69 B） |
| 3 | `fn f(x:u32)->u32 { for i in 0..x { } return i }` | 拒否 E0003 @44 | ok・x を返す | 拒否 E0003 @44 |
| 4 | `fn f(x:u32)->u32 { for i in 0..x { } for i in 0..x { } return x }` | ok・x | 拒否 E0005 @41 | ok・x（0,1,4 → 0,1,4、113 B） |
| 5 | `fn f(x:u32)->u32 { if x == 0 { let t:u32 = 1 } else { let t:u32 = 2 } return x }` | ok・x | 拒否 E0005 @58 | ok・x（0,1,4 → 0,1,4、70 B） |
| 6 | `fn f(x:u32)->u32 { let n:u32 = 0 for i in 0..x { let t:u32 = i n = n + t } return n }` | x=4 → 6 | x=4 → 6 | x=0,1,4 → 0,0,6（98 B） |

追加で、同じスコープの重複束縛 E0005、外側の同名変数を上下限に持つ for、ゼロ回ループ、早期 return、入れ子・連続ループ、if/else の両腕で同名 let、for 本体の if/else 同名 let を確認した。隠しの上限一時変数・添字一時変数は名前検索に出ず、`local_count` は最終的に生成する全 `local.get/set` の最大スロット+1 以上になる。

## 3. M1〜M3: bool・配列 ABI と lexer.fool

### 3.1 型と ABI

- ソース型 ID は 1=bool、2=u32、3=[u32]（配列基底）。ルール表の型表は従来の 1=u32、2=bool のままなので、`bin_ty` が境界で変換する。
- bool は Wasm i32（0/1）。`true`/`false` リテラル、`==`/`!=`/順序比較、`&` などのビット演算、bool 引数・戻り値、bool 条件、bool を返すユーザー関数呼び出しを型付きで処理する。
- `[u32]` 引数は物理 Wasm 引数で **base（メモリのバイト先頭アドレス）と length（要素数）の 2 スロット**に展開する。後続の通常引数はその後に並ぶ。論理引数数（`logical_param_count`）、物理引数数（`param_count`）、`param_types`、`physical_param_types`、`return_type` を分けて計画に出す。
- 配列基底は名前付きの TY_ARRAY ローカル、長さは直後の隠しローカル（`arr_base(li)=li`、`arr_len(li)=li+1`）。`len(s)` は長さスロットの `local.get`。`s[i]` は添字式を一度だけ評価して隠し一時変数へ `local.set` し、`i >= len(s)` を符号なし比較（`i32.ge_u`）して `unreachable` で trap、その後 `base + (i << 2)` を `i32.load` する。
- 呼び出しは論理引数数で arity を検査し、各論理引数の型を dsig の型パック（32 ビットを超える場合は高ワード `dsig[sb+3]`）と照合する。配列引数は base ノードの直後に隠し長さのノードを追加して物理 2 引数にする。
- `len` は組み込みであり、呼び出しグラフの未定義関数 E0003 の対象にしない。
- 1 関数の呼び出し箇所は 128 まで（Draft 12 は 32）。67 関数の parser.fool で必要なため拡張した。

### 3.2 エンコーダ

`i32.load`（opcode 0x28）を GPU シェーダと独立 CPU 参照の両方に追加した。計画の命令は `{"op":0x28,"imm":0}` のみを受理し、バイト列は正準 `28 02 00`（align=2、offset=0）。imm≠0 は unsupported（GPU）／ValueError（参照）。追加の Wasm opcode は不要だった（bool は i32、配列は物理引数、len は local.get、境界は if/unreachable/end、アドレス計算は const/shift/add）。

### 3.3 実測

- 入力: `language/v1.fool` + LF 1 個 + `bootstrap/lexer.fool`（未加工、16 関数）。
- 関数順（宣言順）: `op_rows, op_at, meaning_of, type_rows, type_at, type_of, mul32, eval_ref, digit, letter, word, resume_at, token_end, op_index, token_kind, decimal`。
- 命令数: v1 `[4,80,32,4,80,46,38,22]`、lexer `[13,34,11,114,454,32,177,74]`。
- 物理引数数: v1 `[0,2,1,0,2,3,2,3]`、lexer `[1,1,1,3,3,1,4,5]`。`resume_at(s,i)` は (base,len,i)、`token_kind(s,i,end)` は (base,len,i,end)、`decimal(s,i,end,check)` は (base,len,i,end,check)。
- GPU 出力: **2,345 bytes**、SHA-256 は最終再実行のレポート [logs/draft13-qa-report.json](../logs/draft13-qa-report.json) と [docs/DRAFT13-QA.md](DRAFT13-QA.md) を正とする。セクションは type, function, memory, export, code、公開は 16 関数と memory。
- `wasm-validate` 成功、Node の `WebAssembly.validate` も成功。CPU Stage2/3 は同じ連結ソースから 3,514 bytes のモジュールを生成し、両者生バイト一致。GPU 出力は正準 LEB のため CPU 出力と生バイト一致しない。
- 独立 QA の GPU 群は **5/5 PASS**（§4）。全 16 関数の 5,696 ケース、配列メモリ配置、トークン列、lexer 重点、変異 7/7 kill を含む。

### 3.4 メモリ契約と境界

- `[u32]` 引数の base はモジュール線形メモリのバイト先頭アドレス。ホストは要素を 4 バイト little-endian で `base + 4*k` に置き、length は要素数として渡す。base は 4 の倍数でなくてもバイトアドレスとして扱う。長さ 0 は base に関係なく `len` が 0 を返し、`s[i]` は必ず trap する。
- 添字は `i >= len` を符号なしで検査し、範囲外は `unreachable` による trap。空配列、末尾、長さと等しい添字、`u32` 最大値、隣接バッファ、非ゼロ先頭位置（0,4,8,12,64,256,1024,4096）を QA で確認した。添字式は隠し一時変数へ 1 回だけ保存するため二重評価しない。
- **既知の共有境界**: `resume_at(s, len(s))` のように `i == len` で `s[i]` を読むと、CPU Stage2/3 と GPU の両方が trap する。lexer driver は `i >= len` を呼び出し前に終了扱いとし、この直接呼び出しは PASS の分母に入れず `resume_at_index_len ok:false` として別記録する。ホストが `i < len` を保証する契約である。

## 4. 独立 QA（Draft 13）

- `qa/draft13_independent.py`（model / struct / gpu 群）、`qa/draft13_runner.mjs`、`bootstrap/tests/test_draft13_qa.py`。期待値は実装から独立した Python モデル、CPU Stage2/Stage3、手書きの境界ケース。GPU 生成 lexer のトークン列は runner が export だけを呼んで組立て、CPU が字句判断をしない。
- CPU-safe: model.independent_vectors（16 export・5,696 独立ケース）、struct.cpu_baseline_exports（fresh Stage2/Stage3、3,514 bytes 一致、16 export 宣言順・物理 i32 署名一致、全 16 関数一致、mul32 1,250 組）の **2/2 PASS**。
- 実 GPU: `gpu.all16_functions`、`gpu.abi_memory_layout`、`gpu.token_stream`、`gpu.lexer_focus`、`gpu.mutations` の **5/5 PASS**。トークン列は 17 入力・6,348 トークン/実装で GPU 生成 driver = CPU Stage2 driver = CPU Stage3 driver = 独立モデル。変異は 7/7 kill。
- 詳細・最終 SHA・再実行コマンドは [docs/DRAFT13-QA.md](DRAFT13-QA.md) と [logs/draft13-qa-report.json](../logs/draft13-qa-report.json)。

## 5. M4: parser.fool を含む次のコンパイル

- 未加工の `language/v1.fool + "\n" + bootstrap/lexer.fool + "\n" + bootstrap/parser.fool`（33,422 bytes、67 関数 = v1 8 + lexer 8 + parser 51）を実 GPU で受理（診断 0）。`program_compile` は **12,660 bytes**、SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`、6,485 命令、`wasm-validate` 成功。CPU Stage2 は同じソースから 18,765 bytes を生成する。
- export は宣言順の 67 関数 + memory。CPU Stage2 モジュールと署名を比較し 0 mismatch（最大物理引数 12、論理引数 8）。関数ごとの固定 4096 命令領域内、call 128 上限内、`[u32]` 引数・`len`・添字・呼び出しの組合せを含む。
- 独立 smoke: 16 のスカラー export（`cmp_meaning, bit_meaning, op_rows, op_at, op_index, is_operator, is_leaf_sym, prec_of, dir_of, type_rows, type_at, type_of, op_side, op_type, param_at, meaning`）について **969 ケース**で GPU モジュール = CPU Stage2 モジュール = 手書き Python 期待値、0 trap・0 mismatch。lead も 13 export × 13 入力の 169 ケースで 0 mismatch を確認した。
- 28 の最小ケース（配列引数、len を呼び出し内、配列引数+加算、添字内呼び出し、for/else、入れ子呼び出し等）は CPU が受理する 24 件すべて GPU で ok。残りは `else if`（CPU は受理、GPU E0001、parser.fool は不使用）、単項マイナスと dangling else（CPU も拒否）、自己再帰（CPU も拒否）。
- **未実行**: 配列を受ける parser export（`symbol, same_name, at, expr_end, check_expr, validate` 等）を実トークン配列で呼ぶ完全な parser 実行、`compiler_source()` 全体（wasm/module/driver を含む）、GPU 上での parser/lexer 実行。したがって M4 は「コンパイル成功＋スカラー smoke」であり、実ソースの構文解析全体の一致は未確認である。詳細は [docs/DRAFT13-M4-PARSER.md](DRAFT13-M4-PARSER.md)。

## 6. リソース上限と残り

- 1 関数の命令は固定 4096 ペア領域（`f*4096`）、1 関数の呼び出し箇所は 128、論理引数は 32、物理ローカルは 128、フレームは 64、式ノード/値スタックは 256、演算子スタックは 128。関数数は 2048。parser.fool の 67 関数・最大 454 命令（token_end）・最大物理引数 12 は上限内。
- 固定領域版を正解比較用に残した。Count → Exclusive Scan → Emit の可変長配置は未実装。Draft 13 の D は上限の棚卸し・呼び出し容量拡張・dsig 高ワード対応まで。
- 同期削減（E）は既存の READY_STMT / NEED_EXPR / RESUME_STMT を維持し、readback 削減の比較実装は未実施。`program_compile` の dispatch 数は v1 26、v1+lexer 30、v1+lexer+parser 38（最終コードで再測定）。時間はローカルウォーム時で v1+lexer 約 10 秒、parser 含む 67 関数で約 11.5 秒（program_ir 11.3 秒 + encoder 213 ms）。GPU ハードウェアタイムスタンプや速度向上の主張はしない。
- `else if` は未対応（E0001）。CPU frontend/LSP/Linter/Formatter の v1/lexer 対応は未実施。Lean は Draft 12 の `ReturnPaths.lean` を維持し、Draft 13 用の新しい証明（束縛復元・配列検査・出力区間非重複）は未実施。
- 生成 lexer/parser の実行は CPU の Node/V8 WebAssembly ランタイム上。GPU 上での字句解析実行、GPU セルフホスト、S 全体の GPU コンパイルは対象外・未達。

## 7. 再現コマンド

```sh
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
python -m bootstrap.stage --out /tmp/fool-d13-baseline --json
FOOL_D13_BASELINE=/tmp/fool-d13-baseline python qa/draft13_independent.py --group model --group struct --group gpu --json logs/draft13-qa-report.json
FOOL_D12_BASELINE=/tmp/fool-d13-baseline python qa/draft12_independent.py --group A --group A2 --group D --group M2 --group M3 --group R --json logs/draft12-qa-report.json
python -m unittest -v gpu.compiler.tests.test_program_ir gpu.compiler.tests.test_v1_end_to_end gpu.compiler.tests.test_program_wasm
python -m unittest bootstrap.tests.test_draft13_qa -v
```
