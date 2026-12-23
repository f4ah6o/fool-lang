# GPU コンパイラ経路

## Draft 11: 制御フロー API と未加工 mul32（実 GPU で確認）

既存の式関数経路 `analyze`・`analyze_detailed`・`wasm_plan`・`wasm_module` は維持する。Draft 11 では、それとは別に GPU の生ソースから型付き Wasm 風命令列を作る `gpu.compiler.control_ir(source, rules)` と、命令長・オフセット・命令バイト・locals・セクション枠を GPU で生成する `gpu.compiler.control_wasm` を追加した。共有 API・命令の形・受理範囲・診断は [docs/DRAFT11-GPU-CONTROL-IR.md](../../docs/DRAFT11-GPU-CONTROL-IR.md) が正本。`encode_plan_gpu(plan, engine)` は GPU フロントが生成した計画を符号化し、`wasm_plan_control(source, rules)` はフロントから符号化まで通す。`wasm_module_control` は完成バイトを返す。CPU 参照の `wasm_wgsl.ctrl_reference_module` は独立比較用で、GPU 経路の代行ではない。

`gpu/compiler/tests/test_control_wasm.py` は 11 tests OK。`TestInjectedPlanEncoder` の 10 件は、GPU フロントの解析を固定したテスト用命令計画を GPU で符号化し、加算、SLEB 境界、if/else と locals、loop/br_if、単バイト演算、比較、複数関数と export、locals・body・export の長さ境界を検査する。`TestControlEndToEnd` の 1 件は `language/v1.fool` の未加工 `mul32` を実 GPU の `control_ir` から完成 Wasm に通し、独立参照・WASM 検証・Node の u32 乗算結果を照合する。`gpu.compiler` 全体は 114 tests OK（既存 94 + 注入・エンドツーエンド 11 + 制御フロー境界 9）。注入試験とエンドツーエンドの成功は別の判定として扱う。

### GPU mul32 の実機エンドツーエンド（Apple M4 / Metal / IntegratedGPU）

実 GPU の `control_ir` は [language/v1.fool](../../language/v1.fool#L88-L96) の未改変 `mul32`（153 bytes、SHA-256 `1370c01339d141343a61d7b7dc9b687dde91e967cf86fdeafc1930fe716099cc`）から **37 命令**を作り、GPU lowering が **116 bytes** の完成 Wasm（SHA-256 `990433418a19aa46e66b106bf2b8d94cf17e31f30cf7a6503aba48511f04e1e2`）を生成した。13 dispatch、独立 CPU 参照とバイト一致、`wasm-validate` VALID、Node/V8 で任意精度の積の下位 32 ビットと 1,200/1,200 組一致（E の証跡）。独立 QA は別に 1,110/1,110 組一致。GPU はトークン・解析・型・命令長・バイト・locals・セクション枠を生成し、CPU はバッファ転送と読み戻しに限定。参照エンコーダは GPU 経路で呼ばない。

転送込みの壁時計は初回 6,034.0 ms（フロント 5,664.3 + エンコーダ 369.7）、ウォーム中央値 36.13 ms（最小 34.34、最大 40.79）。速度向上は主張せず、GPU ハードウェアタイムスタンプは使っていない。証跡は [draft11-e-gpu-control-wasm.md](results/draft11-e-gpu-control-wasm.md)・[JSON](results/draft11-e-gpu-control-wasm.json)・[再現スクリプト](results/draft11-measure-control-wasm.py)、[GPU 生成 Wasm](results/draft11-mul32-gpu.wasm)・[CPU 参照 Wasm](results/draft11-mul32-cpu-reference.wasm)。境界ケースはコメント、複数引数、locals/代入、早期 return を含む if/else、0 回/32 回 for、local を変更しても上限を 1 回だけ評価、演算子・比較で、例は `if_else` [7,9,9]、`for_zero` [0]、`for_32` [496]、`ops` [3,0,0]、`cmp` [3,3,3,3]。詳細は [docs/STATUS.md](../../docs/STATUS.md)。

**Draft 11 の未達・限界**: 実機の対象は抽出した未改変 `mul32` と境界ケースで、呼び出しを含む `language/v1.fool` 全体は未対応。`else if` は検証済み部分集合に含めない。local スロット（引数・let・for 変数・隠れた上限一時を含む）は関数あたり 8 を上限とする。型誤用・重複名は理想の E0002/E0005 ではなく E0003/E0001 に粗く割り当てることがある。ソフトウェア GPU アダプタは未実行、任意の実 GPU CI ランナーは未接続見込みで成功に含めない。S 全体の GPU セルフホストは未達。差分は [GPU 制御 IR](../../docs/DRAFT11-GPU-CONTROL-IR.md)。

## Draft 09〜10 の式関数経路（担当 C）

`gpu.compiler.analyze(source, rules)` は fool の ASCII 部分集合を、**生ソースのバイト列を入力として実 GPU 上の WGSL 計算シェーダで**字句解析・深さ計算・構文検査・親位置決定・正規化 IR 生成・型検査まで処理する。CPU は WebGPU ホストの責務（バッファ確保、転送、dispatch、読み戻し、JSON 表現への符号化）だけを行う。

- 実測環境: macOS 26.5.2 / arm64、Python 3.13.18、wgpu-py 0.33.0、numpy 2.5.5
- アダプタ: `device=Apple M4`, `backend=Metal`, `adapter_type=IntegratedGPU`
- 種別: **実 GPU 実行**（統合 GPU だがソフトウェアアダプタではない）。ソフトウェアアダプタはこの環境で列挙されず未実行。WGSL の検証は実 GPU デバイスでのシェーダモジュール／パイプライン生成時に wgpu-native (naga) が行う。
- 速度向上は主張しない。計測は同一実装の時間内訳のみ。

## 公開 API

```python
from gpu.compiler import analyze, analyze_detailed, adapter_summary
result = analyze(source, rules)   # {"tokens": ..., "ir": ..., "diagnostics": ...} のみ
```

- `rules` は `seed.api.load_rules()` が返す `{"ops": [...], "types": [...]}` をそのまま渡す。エンジンは規則ごとにキャッシュされる。
- `analyze` の戻り値は契約 1.0 の 3 キーだけ。`tokens` は `[種別,開始,終了]`（UTF-8 バイト半開区間）、`ir` は宣言順の関数配列、`diagnostics` は `{code,severity,start,end,args}` の整列済み配列。エラーがある文書は `ir: []`。
- `analyze_detailed(source, rules, *, reverse_functions=False)` は同じ 3 キーに加え `details` としてトークンごとの括弧深さ、AST ノードの親リンク（ノード添字・親添字・演算子トークン位置）、関数ごとの領域と前置順 IR 列、dispatch 数、アダプタ情報を返す。試験・監査用。
- `wasm_plan(source, rules, *, reverse_functions=False)` は GPU の正規化 IR から決定的な後置順・命令長・排他オフセット・body 合計・**実際の命令バイト列**を GPU で求め、さらに**Wasm モジュール枠（magic/version、セクション長 ULEB、export 名、locals、`end`、完成モジュールバイト列）も GPU で書いた**完全な Wasm 1.0 モジュールを返す。ホストは GPU バッファを読み戻すだけである（下記「GPU 上の Wasm 後置配置・命令バイト・モジュール枠」）。
- `wasm_module(source, rules, *, reverse_functions=False)` は `wasm_plan` が `status="ok"` のときのモジュール `bytes` を返す。それ以外は `ValueError`。
- CPU 参照経路（GPU 不要）: `gpu.compiler.wasm_wgsl.reference_module(source, rules=None)` が CPU フロントエンドと参照エンコーダでモジュールを生成する。再現ランナーは `python -m gpu.compiler.wasm_wgsl [--out FILE] [--rules FILE] [SOURCE]`（SOURCE 省略時は stdin）。`gpu.compiler` の import は wgpu/numpy が無くても成功し、GPU API 呼出し時だけ `GPUUnavailableError` になる。
- `adapter_summary()` は規則表を持たずアダプタ情報だけを返す。
- アダプタ／デバイスが得られない場合は `GPUUnavailableError`。

## 処理段と WGSL カーネル

`engine.py` が `wgsl.py` の各計算シェーダをパイプラインとして生成し、1 文書につき 2 フェーズに分けて dispatch する。ワークグループをまたぐ依存は、スキャンの 1 段ごとに別 dispatch を発行して解消する。

| 順 | 段 | WGSL の実体 | 入力 | 出力 | 並列性・dispatch |
|---:|---|---|---|---|---|
| 1 | 字句解析 | `tokenize` | **生ソースの UTF-8 バイト列**（1 バイト=1 u32）、`ops` 表、`meta` | バイトごとの所有ビット、種別（1語/2数字/3記号/4不正）、長さ | 2 冪 N にゼロ埋めし 1 バイト 1 invocation。余剰 invocation は `i<N` で帰る |
| 2 | 所有位置の圧縮配置 | `scan_u32_<off>`（Hillis–Steele 包含スキャン） | 所有ビット | 各バイトまでの所有数 | offset 1,2,4,… ごとに別 dispatch。`ceil(log2 N)` 段 |
| 3 | トークン疎配置 | `scatter_tokens` | スキャン結果、種別、長さ | 密な `tok_kind/tok_start/tok_end`、括弧増分、トークン総数 `meta[0]` | 所有バイトだけが `scan[i]-1` に書く。順序は位置で決まり完了順に依存しない |
| 4 | 深さ | `scan_i32_<off>` → `depth_finalize` | 括弧増分 | トークンごとの「そのトークン直前までの括弧深さ」 | 別 dispatch のスキャン＋仕上げ。関数仮引数の括弧も含む文書全体の深さ |
| 5 | 関数宣言の配置 | `init_brace` → `scan_i32_<off>` → `mark_fn` → `scan_u32_<off>` → `scatter_fn` | トークン列 | トークン列上の `fn` 候補、関数開始トークン配列、関数数 `meta[1]` | 波括弧深さ 0 の `fn` だけを宣言開始とみなす。宣言順に密配置 |
| 6 | 構文解析・AST・親リンク | `parse` | トークン列、`ops`、`types`、関数領域 | ノード配列（種別、意味 ID、型、左右子、値、範囲、親添字）、関数結果、E0001/E0003/E0004/E0005 | 1 関数 1 invocation。shunting-yard を WGSL で実行し、優先順位・結合方向・意味 ID は `ops` から、結果型は `types` から引く。子の親添字をここで設定 |
| 7 | 正規化 IR | `emit_ir` | AST ノード、根 | 関数ごとの前置順 IR 列（`kind,sem,ty,val,start,end`） | 1 関数 1 invocation。明示スタックで根→左→右の順に書く。CPU はこの列を入れ子リストへ符号化するだけ |
| 8 | 型検査 | `typecheck` | AST ノード、`types` | ノード型の確定と E0002 | 1 関数 1 invocation。ノード添字は後順（子 < 親）なので昇順 1 走査で確定。左右オペランド型を `types` 行と照合し、根が u32 でなければ E0002 |

- 構文エラーのある関数は型検査・IR 生成をしない。他の関数の解析は続けるが、文書に 1 件でもエラーがあれば最終 `ir` は空。
- 空文書・空白のみの文書ではトークン数 0 を GPU から読み戻し、関数ゼロを返す（字句解析までは実 GPU で実行される）。
- `parse`/`emit_ir`/`typecheck` は同一エンコーダ内でこの順に発行する。同じ関数領域を別の関数の invocation が触ることはない。

### CPU が担当する全工程（GPU に渡していないもの）

1. `source.encode("utf-8")` で生バイト列を得て、ゼロ詰めした u32 配列として GPU バッファへ転送する（前処理・トークン化なし）。
2. `rules` の検証（重複記号、4 列、方向 0/1、型表の存在）と `ops`/`types` バッファへの転送。
3. バッファ確保、dispatch 回数・ワークグループ数の計算、パイプライン／バインドグループ生成、コマンド発行。
4. **境界読み戻しのホスト領域計算**: GPU が `meta[0]=T`（トークン数）と `meta[1]=F`（関数数）、`func_starts[0:F]` を返す。ホストは `F==0 && T>0` なら擬似領域 `[0,T)` を 1 つ、そうでなければ領域 `f` を `[0, starts[1])`（先頭）または `[starts[f], starts[f+1])`（途中）、最終を `[starts[F-1], T)` として求める。これは GPU が同定した関数開始位置からバッファの添字範囲を決めるだけの**領域割当**であり、構文解析ではない。この `f_start/f_end` を GPU へ戻し、各関数の作業領域・診断領域はこの範囲を共有する（`base = f_start[f]`）。
5. `queue.read_buffer` による読み戻し（トークン 3 配列、状態、診断、IR 列、詳細要求時のみ AST ノード）と、`details` 用のデバッグ値整形。
6. 診断の `(start,end,code,args)` 順整列。全エラー時の `ir=[]` 適用。
7. GPU の前置順 IR 列を契約の入れ子リスト `[sem,ty,left,right]` / `["lit",ty,val]` / `["arg",ty,val]` に符号化（反復的スタック、再帰なし）。名前・仮引数は GPU が返したバイト範囲で原文を切り出す。
8. 任意の監査モード `reverse_functions=True` の切替（下記）。

CPU は字句解析、優先順位判断、構文木構築、親探索、型判定を一切行わない。`gpu/compiler` の実装は `frontend` を import しない。

### 規則表の扱い

`ops` の 1 行 `[ASCII,優先順位,方向,意味ID]` と `types` の 1 行 `[意味ID,左,右,結果]` をそのまま GPU バッファに置き、シェーダは記号バイトから `ops` を線形参照する。`+`/`*` の優先順位や意味 ID、どちらのバイトが演算子かという知識を WGSL やホストに埋め込んでいない。試験では優先順位反転、両演算子右結合、同順位、意味 ID 入替え、演算子を 1 つ除いた規則で木・トークン種別が規則どおり変わることを確認している。文法キーワード（`fn`/`return`/`u32`/`true`/`false`/`bool`）と区切り記号は契約の固定部分。

## 対応する部分集合と限界

契約の GPU 比較対象（ASCII、コメントなし、一引数 u32 関数列、十進 u32、変数、二項式、括弧、真偽値の型不一致、空文書）を対象とする。

- コメントは**未対応**。`//` や `/*` はトークン外にならず、不正文字として E0001 になる（D の CPU 前処理はコメントを trivia として扱う）。GPU 比較対象はコメントなしなので、この差は既知の範囲外。
- 非 ASCII は範囲外。UTF-8 の各バイトを不正トークンとして扱うため、コードポイント単位の D の不正トークン範囲とは異なり得る。UTF-8 バイト位置の枠組み自体は守る。
- 型は u32 と bool リテラル（`true`/`false`）のみ。bool を結果に持つ演算子行が規則に追加された場合の一般の型不一致は、二項式なら式全体、bool リテラルならリテラル全体を指すように実装しているが、契約の v1 規則では bool はリテラルにのみ現れる。
- `W0001`（`x * 1`）は D 専用のため GPU は返さない。
- 1 関数の式解析は 1 invocation 内で逐次（shunting-yard）。並列化されるのは字句・スキャン類と、複数関数間の parse/emit_ir/typecheck。関数内並列解析は行っていない。
- 深い括弧は作業スタックをトークン数に比例して確保するため、深さの固定上限はない（ソース長に比例）。実測で 4,096 重の括弧を受理。16,384 項の左結合も処理した。
- Hillis–Steele スキャンの仕事量は O(N log N)、dispatch 数は O(log N)。逐次スキャンの O(N) 仕事量ではない。
- 診断は関数ごとに最初の構文エラーで打ち切る。D は関数ごとに回復して複数の構文エラーを返し得るため、**複数エラー入力では差が残る**。単一エラーと合意した連続演算子の回復列は一致させた。

## 診断規則と CPU 前処理（D）との照合

`tools` 担当と直接合意した範囲を実装。E0002 は bool リテラルが u32 を要求される位置（二項の左右、return 全体）に入るたびに `true`/`false` 全体。E0003 は未定義識別子全体のみ（親への E0002 は出さない）。E0004 は範囲外の十進数字列全体（u32 文脈でも E0002 を重ねない）。E0005 は後出の重複関数名全体。E0001 の主な範囲:

| 状況 | GPU の範囲 |
|---|---|
| オペランド欠損（右辺・左辺とも）で次が `)`/`}`、または EOF | 欠損位置の空区間。EOF は文書末尾バイト位置（末尾空白含む） |
| オペランド位置の演算子（`1++2` の 2 個目の `+`） | その演算子全体。CPU と同じ回復として、直後のトークンが `}` でなければその開始位置に空区間 E0001 を追加（`1++2` は `[26,27)` と `[27,27)`） |
| オペランド位置の予期しない語・不正文字・記号 | トークン全体（`,` は空区間） |
| オペランド完了後に式を続けられないトークン（`1 2`、`12abc`） | そのトークン開始位置の空区間（CPU の「`}` 欠損」と同じ位置） |
| 対応しない `(` | 現在の `)` 役 `}` の開始位置、または EOF／次の関数宣言位置の空区間 |
| 対応しない `)` | `)` の開始位置の空区間 |
| 関数の `}` の後ろの余剰トークン | 最初の余剰トークン全体 |
| 先頭の `fn` でないトークン列 | そのトークン全体 |
| ヘッダの期待トークン不一致（`fn f(x u32)` など） | 現在のトークン開始位置の空区間（CPU の期待トークン欠損と同じ） |

実装完了後の CPU `frontend.analyze` との比較（`tests/test_frontend_compare.py`）:

- 固定した単一エラー行列 22 件、連続演算子 6 件、ヘッダ単一エラー 5 件、§11 例と基本例 10 件は **tokens/IR/診断すべて一致**（W0001 警告は GPU 対象外として CPU 側の error のみ比較）。ランダム生成した有効文書 80 件（複数関数含む）も一致。
- 40 件超の探索行列で、残った差は既知の複数エラー回復のみ。最小例: `fn f(x:u32)->u32{return 1+x*}}` は CPU が `E0001 [28,28)` に加え余剰の `}` を `E0001 [29,30)` と報告するのに対し、GPU は最初の `E0001 [28,28)` のみ。同様に、関数の `}` を欠いたまま次の `fn` が続く場合、CPU は後続関数を回復して解析し得るが、GPU は波括弧深さ 1 の `fn` を宣言開始とみなさず最初のエラーで止まる。ヘッダで複数エラーが連鎖する入力も GPU は最初の 1 件のみ。
- 連続演算子は上記のとおり CPU の回復列に合わせた（`x++2` は CPU/GPU とも `[26,27)` と `[27,27)`、単独 `return +}` は全トークンのみ）。

## 関数処理順の逆転監査

`analyze_detailed(..., reverse_functions=True)` は `parse`/`emit_ir`/`typecheck` の 3 カーネルで invocation `gid.x` を関数番号 `F-1-gid.x` に写像する（WGSL を別生成し、パイプラインも別キャッシュ）。各 invocation は写像先の関数番号のスロットだけを読み書きするため、全観測結果（tokens、IR、診断列、深さ、親リンク、前置 IR 列、関数配置）は正順と一致しなければならない。

- `tests/test_robustness.py::TestMultipleFunctions::test_M07_reverse_invocation_mapping_matches_forward` が 3 関数、130 関数（複数ワークグループ）、エラーを含む 4 関数文書で正順と逆順を比較し、逆順用パイプラインが実際に生成されたことも確認。**PASS**。
- `measure.py` は全 14 ベンチマークケース（関数数 1〜2048）で正順・逆順の全観測結果を比較し、`results/measurements.json` の `reverse_invocation_check` に全件 `equal: true` を保存。`results/measurements.md` にも PASS 表を出力。
- これは関数間の処理順序の監査であり、契約の `analyze` は常に正順（`reverse_functions=False`）。`frontend.analyze` の `reverse` 引数（関数本体の処理順）とは別物。

## 試験と実行コマンド

基点はリポジトリ直下。

```bash
.venv/bin/python -m unittest discover -s gpu/compiler/tests -t . -v    # GPU コンパイラ試験（実 GPU）
.venv/bin/python qa/run_conformance.py --suite gpu                      # 独立QAのGPUスイート
.venv/bin/python -m gpu.compiler.measure                                # 計測（full）
.venv/bin/python -m gpu.compiler.wasm_wgsl 'fn f(x:u32)->u32{return 1+x*2}' > /tmp/f.wasm  # GPU 不要の CPU 参照ランナー
```

- GPU コンパイラ試験: **94 tests OK**（Draft 09 の 86 件 + Draft 10 で追加した `test_wasm_framing` 8 件。既存 86 件は無変更のまま PASS）。内訳ファイル:
  - `tests/test_contract.py`: 契約例のトークン・IR・診断、指定範囲、演算子表反転・右結合・意味 ID 入替え、u32 境界、親リンクと深さ。
  - `tests/test_robustness.py`: 空文書、長さ 31〜1025 の非 2 冪・ワークグループ境界、300 項左結合、16〜1024 重括弧、不正括弧、連続演算子、数値範囲、未定義名、重複名、規則表駆動、複数関数の宣言順配置・置換・逆順監査。
  - `tests/test_differential.py`: 独立オラクル（優先順位クライム法の Python 実装）と GPU（WGSL の shunting-yard）を、5 種類の規則表で 300 のランダム単一関数、60 のランダム複数関数、長大式で比較。トークン、IR、診断、深さ、親位置すべて一致。
  - `tests/test_frontend_compare.py`: 実 `frontend.analyze` との一致比較。frontend 未整備ならスキップ。
  - `tests/test_wasm_plan.py`: GPU の後置配置・命令長・排他オフセット・命令バイト・モジュール 16 件（SLEB/ULEB 境界、引数、加算・乗算、規則入替え、複数関数、reverse、ワークグループ境界、16,384 項、空・エラー・未対応）。独立参照は `targets.wasm` の LEB エンコーダと CPU フロントエンド IR。
  - `tests/test_wasm_bytes.py`: 命令バイト・モジュールの実 GPU 試験 10 件（SLEB 全幅境界のバイトと Node 実行、ULEB 参照境界と GPU index 0、非可換レイアウトの完全バイト列、規則入替え、乱数 18 式の CPU モジュール一致、複数関数・`memory` 名・65 関数のワークグループ越えと Node 実行、reverse、`targets.flat_ir` との後置順一致、CPU/GPU 分担の申告、CPU 参照ランナーと wgpu/numpy ブロック下での import）。
  - `tests/test_wasm_framing.py`: Draft 10 の GPU モジュール枠 8 件（`assemble_module` を禁止した状態での GPU モジュール生成と分担申告、body 長・code セクション長の ULEB 127/128 境界、export 名長・export セクション長の 127/128 境界、関数数 126〜129 と export index 127/128 境界、`memory`/`$memory` を任意位置に置いた場合と非 4 整列な名前長・空白パディング・1,000 バイト名、u32 リテラル境界、複合エラー拒否、CPU/GPU の有効入力範囲と診断差）。
- 独立 QA: `qa/run_conformance.py --suite gpu` → **PASS=16 FAIL=0 UNAVAILABLE=0 exit=0**（`gpu.analyze.matches_cpu` と `gpu.analyze.multi_function_reversed_order` を含む。最終実行時）。
- 試験の期待値は実装から生成しない。契約例は手書き固定、ランダム有効文書は独立オラクル、CPU 比較は別実装 `frontend` をそのまま使う。

## 計測（`results/measurements.md` / `.json`）

`measure.py` は組込の規則リテラルを使わず `seed.api.load_rules()` を読み、その規則で Engine を作る。ウォーム実行は契約 `analyze` と同じ読み戻し経路（デバッグ用 AST ノード読み戻しなし）。時間は実 GPU 上の壁時計で、ホストの確保・転送・dispatch 発行・**読み戻し待ちと転送**・JSON 組立を含む。速度向上の主張ではない。

| ケース | バイト | トークン | 関数 | dispatch | 中央値 ms |
|---|---:|---:|---:|---:|---:|
| contract_example_30B | 30 | 17 | 1 | 29 | 18.306 |
| flat_plus_256_terms | 650 | 523 | 1 | 49 | 20.025 |
| flat_plus_1024_terms | 2532 | 2059 | 1 | 57 | 31.057 |
| flat_plus_4096_terms | 10059 | 8203 | 1 | 65 | 53.464 |
| flat_plus_16384_terms | 40165 | 32779 | 1 | 73 | 147.006 |
| nested_parens_256 | 538 | 525 | 1 | 49 | 17.017 |
| nested_parens_1024 | 2074 | 2061 | 1 | 57 | 23.850 |
| nested_parens_4096 | 8218 | 8205 | 1 | 65 | 32.311 |
| mixed_about_1KB | 880 | 597 | 1 | 49 | 22.921 |
| mixed_about_4KB | 3461 | 2263 | 1 | 57 | 29.517 |
| mixed_about_16KB | 13790 | 8929 | 1 | 65 | 48.507 |
| many_functions_64 | 2092 | 1088 | 64 | 57 | 21.415 |
| many_functions_512 | 17700 | 8704 | 512 | 69 | 24.783 |
| many_functions_2048 | 73556 | 34816 | 2048 | 77 | 43.256 |

コールドスタート: Engine 生成 286.568 ms、初回 analyze（WGSL モジュール／パイプライン 19 個の遅延生成を含む）424.220 ms。

時間分離（中央値、契約例 30B）: `host_setup_upload` 0.517 ms、`phase1_encode_submit` 1.371 ms、`phase1_readback` 3.453 ms、`phase2_setup_upload` 0.322 ms、`phase2_encode_submit` 0.527 ms、`readback_tokens` 5.144 ms、`readback_state_diags` 5.114 ms、`readback_ir` 1.787 ms、合計 18.125 ms。全ケースの内訳は `results/measurements.md` 参照。数値は実行ごとに変動する（同一マシンでも負荷により中央値が 1〜3 割程度動く）。

- `phase*_encode_submit` はエンコードと submit までで、GPU 完了を待たない。
- `phase1_readback` はフェーズ 1 の GPU 完了待ちと `meta`/`func_starts` の転送を含む。
- `readback_tokens` はフェーズ 2 の最初の読み戻しなので、parse/emit_ir/typecheck の完了待ちも含む。
- `readback_state_diags` と `readback_ir` はフェーズ 2 完了後の純粋な転送・組立に近い。
- GPU ハードウェアのタイムスタンプクエリは使っていないため、GPU 計算時間そのものと待ち時間は分離していない。読み戻し・転送は合計に含む。
- 初回のみ 19 パイプラインの生成費用がかかる。ウォーム値は生成済みパイプラインを使う。

## ファイル

- `__init__.py`: 公開 API。
- `wgsl.py`: 全 WGSL 計算シェーダ（字句、スキャン、配置、深さ、parse、emit_ir、typecheck）と逆順変種の生成。
- `wasm_wgsl.py`: Wasm 後置配置・lower・命令長・排他オフセット・body 合計/byte base・命令バイト書出し・**モジュール枠（`wasm_frame_*`）**の WGSL カーネルと LEB 長ヘルパ（逆順変種付き）、および GPU 不要の CPU 参照エンコーダ・モジュール枠・再現ランナー。
- `engine.py`: wgpu デバイス／パイプライン、ホスト側バッファ管理・dispatch・読み戻し・IR 符号化・診断整列・詳細 API。
- `measure.py`: 計測ランナー（`seed.api.load_rules()` 使用、逆順監査付き）。
- `results/measurements.json`, `results/measurements.md`: 生データと集計。
- `tests/`: 上記試験と独立オラクル `oracle.py`。

## GPU 上の Wasm 後置配置・命令バイト・モジュール枠

`wasm_plan` は既存の GPU phase2 が作った正規化 IR 配列（`ir_nodes` は前置順、`f_result`、`f_start`）を直接読み、CPU の入れ子 IR を入力にしない。lowering の 6 本とモジュール枠の 5 本、計 11 本のカーネルを使う。関数・スロット単位のカーネルはすべて逆順 invocation 変種（`_rev`）を持ち、単一 invocation の `wasm_frame_plan` も対称性のため同名の `_rev` パイプラインを持つ（順序依存なし）。1 つの compute pass に次の順で dispatch する（各段の間は WebGPU の dispatch 順序で同期）。

| 順 | カーネル | invocation | 内容 |
|---:|---|---|---|
| 1 | `wasm_place` | 関数ごと 1 | 前置 IR から部分木サイズを右から左へ計算し、明示スタックで左→右の後置順に `post_nodes` を書く。`slot_rank`（前置→後置）と `post_slot`（後置→前置）も書く。最大スタックは 2n-1 でホストは 2T 確保。 |
| 2 | `wasm_lower` | 後置スロットごと 1 | 後置ノードを `i32.const`（0x41 + u32 を i32 とみなした SLEB128）、`local.get`（0x20 + ULEB128 引数番号）、`i32.add`（0x6A）、`i32.mul`（0x6C）に lower し、opcode・即値・命令長を書く。意味 ID はホストが渡す `OPCODE_TABLE` を参照し、未対応は `state=2`。 |
| 3 | `scan_u32_<off>` | T スロット | 既存の Hillis–Steele 包含スキャンで命令長の全体プレフィクス和を求める（`ceil(log2 T)` 段）。 |
| 4 | `wasm_offsets` | T スロット | 後置スロットの関数内排他オフセット = `scan[i] - lengths[i] - (scan[base] - lengths[base])`。後置順なのでこれが最終 Wasm code body 内の命令開始位置になる。 |
| 5 | `wasm_totals` | 関数ごと 1 | `totals[f]` = 関数の式バイト長、`bases[f]` = その関数の先頭命令のグローバル byte base（全スロットの排他プレフィクス和）。 |
| 6 | `wasm_bytes` | T スロット | 各後置スロットの実命令バイトを `bytes` バッファのグローバル排他オフセットへ書く。`i32.const` は 0x41 + SLEB128 の継続バイト、`local.get` は 0x20 + ULEB128 の継続バイト、加算・乗算は 1 バイト。`bytes` は u32 配列で 1 要素 1 バイト（0..255）。 |
| 7 | `wasm_frame_sizes` | 関数ごと 1 | 関数ごとの code body entry 長（`uleb(body_len) + body_len`、`body_len = totals[f] + 2`）と export entry 長（`uleb(name_len) + name_len + 1 + uleb(f)`）を求める。 |
| 8 | `scan_u32_<off>`（関数数 F） | F スロット | body entry 長と export entry 長をそれぞれ Hillis–Steele 包含スキャンし、関数ごとのモジュール内開始位置の素を求める（`ceil(log2 F)` 段 × 2 本）。F=1 は段なし。 |
| 9 | `wasm_frame_plan` | 1 invocation | 全関数名を走査して `memory` という関数の有無を判定し、memory export 名を `memory` / `$memory` から選ぶ。function/export/code の payload 長、各セクション長と module 全体長、各セクションの開始オフセットを計算し、magic/version、type/memory セクション、各セクションの id と ULEB payload 長・vector count、memory export entry、レイアウト記録 `frame_info` を GPU バッファへ書く。 |
| 10 | `wasm_frame_function_section` | 関数ごと 1 | function section の各 entry（共有 type index 0 の ULEB = 1 バイト）を書く。 |
| 11 | `wasm_frame_exports` | 関数ごと 1 | 各関数 export entry を書く。export 名長の ULEB、生ソースの UTF-8 バイト列そのままの export 名、kind `0x00`、関数 index の ULEB。 |
| 12 | `wasm_frame_bodies` | 関数ごと 1 | 各関数 code body entry を書く。body 長の ULEB、locals 宣言 `0x00`、`wasm_bytes` が GPU で書いた式バイト列の GPU 内コピー、`end` opcode `0x0B`。 |

戻り値の主なキー:

- `status`: `ok` / `empty` / `rejected` / `unsupported`。`rejected` は診断ありでカーネルを発行しない。`unsupported` は意味 ID・型が契約部分集合外（`unsupported` に `{function, rank, prefix_slot, state}`）。
- `lowering_order: "postorder"`、`order: "left-right-root"`。
- `functions[f]`: `name`, `param`, `region`, `body_size`（式バイト長）, `byte_base`（グローバル開始バイト）, `postorder_slots`（後置順の前置スロット列）, `instructions`。各命令は `{opcode, imm, length, offset, state, prefix_slot, bytes}`（`offset` は関数内排他開始、`bytes` は GPU が書いた実バイト列）。
- `total_bytes`（全関数の式バイト合計）、`unsupported`、`dispatches`、`frame_dispatches`、`total_dispatches`、`adapter`。`dispatches` は既存呼出し互換のため lowering（1〜6）の dispatch 数のみを表す。`frame_dispatches` はモジュール枠（7〜12、スキャン段を含む）、`total_dispatches = dispatches + frame_dispatches`。
- `bytes_emitted: true` / `module_framed: true`（`status="ok"` のとき）、`module`（完全な Wasm 1.0 バイナリ `bytes`）、`module_size`、`module_sha256`。
- `gpu_computed` / `cpu_computed`: 後置配置・lower・スキャン・オフセット・合計・命令バイト・**モジュール枠の全バイト**が GPU、バッファ確保/転送/dispatch/読み戻しだけが CPU であることを明示。

### GPU が書くモジュール枠（`wasm_frame_*`）

`wasm_frame_sizes` → 関数数スキャン → `wasm_frame_plan` → `wasm_frame_function_section` / `wasm_frame_exports` / `wasm_frame_bodies` の順に、次のすべてを GPU が `module_bytes` バッファへ書く。ホストは `frame_info[0]` の module 長を読み、`module_bytes[0:module_size]` を読み戻して 0..255 の範囲を確認するだけで、フレーミング・再エンコード・パッチ・CPU 製バイト列のコピーは一切行わない。

- magic `\0asm` と version `01 00 00 00`
- type section（`(i32)->(i32)` を全関数で共有）、function section（全関数 type index 0）、memory section（1 ページ）
- export section（宣言順の関数 export と `memory`。`memory` という名前の関数がある場合は `$memory`）、export 名の ULEB 長、export index の ULEB、export 名の生バイト
- code section の各関数 body 長 ULEB、locals 宣言 `0x00`、GPU 製式バイト列、`end` opcode `0x0B`
- function / export / code 各セクションの payload 長 ULEB、vector count ULEB、module 全体長

モジュールバッファ容量は `len(source) + 32*T + 128` バイト（T はトークン数）。export 名の合計はソースバイト数以内、式バイト列は最大 8T、その他の枠は F≤T として高々 27T + 68 なので十分である（1,000 バイトの関数名＋13 トークンでも検査済み）。単一関数では `targets.wasm.emit_wasm`、複数関数ではテスト側の独立ビルダ（`targets.wasm` の LEB エンコーダと自前のセクション枠）とバイト単位で一致し、Node/V8 の `WebAssembly.validate` と実行を通す。

### CPU 参照経路と再現ランナー（GPU 不要）

`gpu/compiler/wasm_wgsl.py` の後半は wgpu/numpy を import しない純 Python の参照実装である。

- `uleb32` / `sleb32` / `encode_instruction`: `targets.wasm.uleb` / `sleb` と同じ LEB 規則。
- `reference_instructions(body)` / `reference_expr_bytes(body)`: 契約 IR の式を反復的に左→右後置へ lower し、命令バイト列にする（共有は旧経路と同じく出現ごとに展開）。
- `assemble_module(functions)`: 上記のモジュール枠を CPU で付ける参照実装。CPU 参照経路と独立比較用であり、**実 GPU 経路は呼ばない**（`test_wasm_framing.F01` が `assemble_module` を例外に差し替えた状態で GPU モジュール生成が成功することを確認）。
- `reference_module_from_ir(functions)` / `reference_module(source, rules=None)`: 契約 IR／fool ソースから完全なモジュールバイト列を生成。ソース経路は CPU フロントエンド `frontend.analyze` を使い、エラー診断があれば `ValueError`。
- `python -m gpu.compiler.wasm_wgsl SOURCE`（または stdin）はモジュールを stdout へ、`--out FILE` でファイルへ書く。要約は stderr。エラー入力は終了 1。`gpu/compiler/__init__.py` はエンジン import を try/except で包み、wgpu/numpy が無くても `gpu.compiler.wasm_wgsl` を import できる（GPU API は `GPUUnavailableError`）。

### 検証（実 GPU、Metal / Apple M4）

- `test_wasm_plan` 16 件: SLEB 19 境界値の命令長・オフセット・バイトと `targets.wasm` 一致、引数 `20 00`、式 10 種、規則入替え（`*`→semantic 1→0x6A）、複数関数のオフセット再開と byte base、reverse、T が 64 倍数付近の余剰 invocation、16,384 項の左結合（閉形式 3n-1 バイト）・平衡木（`targets.wasm` 一致）、空・診断あり・未対応。
- `test_wasm_bytes` 10 件: GPU の実バイト列と Node/V8 実行、ULEB 参照境界、非可換レイアウトの完全バイト列（`4294967295+x` = `41 7f 20 00 6a` 対 `x+4294967295` = `20 00 41 7f 6a` 等）、乱数 18 式の CPU モジュール一致、複数関数 6 件と `memory` 名、65 関数（64 invocation 越え）のモジュール一致・Node 実行・reverse、`targets.flat_ir` の後置ノード表との一致、CPU/GPU 分担の申告、CPU 参照ランナーと wgpu/numpy ブロック下での import。
- `test_wasm_framing` 8 件: GPU が書いた完成モジュールと独立ビルダ・CPU 参照の完全一致、`assemble_module` 未呼出し、body 長 127/128 と code payload 127/128、export 名長 127/128 と export payload 127/128、関数数 126/127/128/129 と export index 127/128、`memory`/`$memory`、非整列な名前長・空白パディング、1,000 バイト名、u32 リテラル境界、複合エラー拒否、CPU/GPU 診断差。全モジュールを Node/V8 で検証・実行（長さ境界の一部は代表ケース）。
- 期待値は GPU 実装から生成しない。LEB・単一関数モジュールは `targets.wasm`、複数関数はテスト独立ビルダ、IR は CPU フロントエンド、実行結果は CPU 独立計算。`test_wasm_bytes` の乱数・複数関数・65 関数はすべて Node の `WebAssembly.validate` と実行を通す。

## CPU/GPU の有効入力範囲と診断差（Draft 10 実測）

- GPU が受理するのは ASCII のみ・コメントなし・一引数 u32 関数列・十進 u32 リテラル・`+`/`*` と括弧・変数・`true`/`false` の型不一致検出まで。空文書・空白のみは `status="empty"`、診断付きは `status="rejected"` でモジュールを返さない。
- CPU 参照経路（`frontend.analyze`）はコメントを trivia として受理し、`x*1` に `W0001` 警告を付ける。GPU はコメントを不正文字 `E0001` として拒否し、`W0001` を返さない。非 ASCII は GPU が UTF-8 バイト位置、CPU がコードポイント位置で範囲を報告する（例: `fn f(x:u32)->u32{return x} é` は GPU `E0001 [27,28)`、CPU `E0001 [27,29)`）。
- 複合エラー: GPU は関数ごとに最初の構文エラーで打ち切る。CPU は同一関数内で回復して追加エラーを返し得る。例: `fn f(x:u32)->u32{return 1+x*}}` は GPU `E0001 [28,28)` のみ、CPU は `E0001 [28,28)` と余剰 `}` の `E0001 [29,30)`。`fn f(x:u32)->u32{return 1+x*} fn g(y:u32)->u32{return y*}}` は GPU が各関数 1 件の 2 件、CPU が 3 件。連続演算子 `1++2` と単一エラー・型エラー `E0002`・範囲外 `E0004`・重複名 `E0005` は一致。
- 詳細な実測表・再現コマンド・ハッシュは `results/draft10-e-gpu-framing.md` / `.json` を参照。

## 未実行・残課題

- 実 GPU 経路の Wasm モジュールは全バイトを GPU が書く。CPU 参照 `assemble_module` は独立比較・GPU 不在時再現用に残している。ソフトウェアアダプタ・GPU なし実機での GPU 経路は未実行（CPU 参照経路のみ確認）。
- 加算・乗算は値が可換なので、オペランド順は後置スロット列・完全バイト列・モジュール差分で検査した。契約 1.0 に非可換演算子が無いため、非可換演算子の値による順序検査は対象外。
- GPU の ULEB 継続バイトは契約 1.0 が一引数のため引数番号 0（1 バイト）のみ到達可能。複数バイト ULEB は CPU 参照 `uleb32` / `encode_instruction` で `targets.wasm.uleb` と境界一致を検査。
- GPU 不在時の CPU 参照経路と再現ランナーは完成・検証済み（wgpu/numpy ブロック下で import・実行を確認）。ソフトウェアアダプタ実行は未実行（環境に列挙なし）。実 GPU 実行のみ確認。
- コメント保持・コメントスキップ、非 ASCII 識別子、bool 型演算子、可変長引数は GPU 経路の対象外。
- 複数エラー回復（同一関数内の複数構文エラー、余剰 `}` の追加診断、欠損 `}` 後の次関数回復）は CPU と完全一致しない。単一エラーと合意済み連続演算子の列は一致。
- GPU ハードウェアタイムスタンプによるカーネル別時間、ソフトウェアアダプタとの比較、CPU 実装との速度比較は未実施。速度向上は主張しない。

## Draft 12: GPU プログラム IR v12（複数宣言・呼び出し・複数シグネチャ）

Draft 12 は既存の式関数 API と Draft 11 の制御 API を維持したまま、追加モジュールで複数宣言のプログラムを扱う。**現状（2026-12-23）**: A/B/C と M2/M3/R は実 GPU で PASS。`program_ir` は未加工 `language/v1.fool` 全文を 8 関数の計画にし、`program_wasm` は独立 CPU 参照とバイト一致する 681-byte の単一 Wasm を生成、`wasm-validate` と全公開関数の実行比較（CPU Stage2/Stage3・独立期待値）を通過した。`else if` チェーンは未対応（E0001）。試験は [tests/test_program_ir.py](tests/test_program_ir.py) と [tests/test_v1_end_to_end.py](tests/test_v1_end_to_end.py) に戻し、通常の検出対象に含めている。

- [program_ir.py](program_ir.py): `program_ir(source, rules)`。生ソースを GPU の字句解析（既存 phase 1）に渡し、GPU の宣言カーネル（ヘッダ・仮引数名・個数・予約名/重複）、呼び出しグラフカーネル（前方参照を含む名前解決、未定義・引数個数、直接/相互/間接再帰のビットセット推移閉包）、関数ごとの文・式カーネル（呼び出しを primary 式として左から右へ引数を評価し `call 0x10` を生成、型検査、局所番号、スコープ、全経路 return 判定、命令出力）を実行する。関数 ID は宣言順。GPU の完了順には依存しない。CPU は UTF-8 符号化、バッファ確保・転送、dispatch、読み戻し、JSON 整形だけを行う。
- [program_wasm.py](program_wasm.py): `encode_program_gpu(plan, engine)`、`program_reference_module(plan)`（テスト専用の独立 CPU 参照）、`program_compile(source, rules)`、`program_wasm(source, rules)`。GPU カーネルだけで type/function/memory/export/code を書き、型セクションは関数ごとに一つの `(i32 x P)->i32` エントリ、function section は型 index = 関数 index、export は全関数と `memory`、code は locals 宣言と GPU が書いた命令バイト列を持つ。`call 0x10` の即値は ULEB の関数 ID。i32.const は SLEB。すべて正準の最小 LEB。CPU の `program_reference_module` は GPU 経路から呼ばない。
- [tests/test_program_wasm.py](tests/test_program_wasm.py): 注入計画のエンコーダ試験。call の前後参照、0/3 引数、7/8/9/128/129 locals、i32.const の SLEB 境界、call 先 0/128、関数数 63/64/65/127/128/129、名前長 126/127/128/129/255、body 長 127 境界、セクション offset/size、負例（不正 opcode/local/call/深さ）でモジュールを公開しないこと、GPU バッファ資源を検査する。`program_wasm.py` の `program_frame_layout` は wgpu 0.33 / naga が大きなシェーダ内で可変長 ULEB を書く `for` ループを誤コンパイルするため、各 u32 を 5 バイト分岐なしの直線コードで書く（それでも全バイトは GPU が書く）。
- [wgsl.py](wgsl.py) の Draft 11 制御シェーダには全経路 return 判定を追加した。`return` の後の文は E0006（その文の開始バイト）、`else` のない `if` と `for` は確実に return しないと扱い、関数末尾までに return しなければ E0006（本体末尾 `}` の開始バイト）。末尾の `unreachable,end` は型整合のためだけに残す。[tests/test_control_flow_d12.py](tests/test_control_flow_d12.py) が 5 反例・入れ子・到達不能・実行値・拒否時のモジュール非公開を実 GPU で検査する。
- 共有契約は [docs/DRAFT12-GPU-CONTROL-IR.md](../../docs/DRAFT12-GPU-CONTROL-IR.md)。Draft 11 の制御シェーダは `else if` の lowering が構造的に不正なまま残る（判定は CPU と一致するが Wasm は未対応）。`v1.fool` 全体の GPU 生成・実行の到達範囲と未達は [docs/STATUS.md](../../docs/STATUS.md) を正とする。
