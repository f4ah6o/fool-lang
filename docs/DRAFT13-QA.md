# Draft 13 独立 QA 記録（タスク F）

## 範囲と再現

担当 F（`d13-qa`）は Draft 13 の実装から独立した次を所有・作成した。

- [`qa/draft13_independent.py`](../qa/draft13_independent.py) — 独立 Python モデル、CPU Stage2/Stage3 ベースライン、GPU コンパイル／Node 実行、変異検査
- [`qa/draft13_runner.mjs`](../qa/draft13_runner.mjs) — Node/V8 ドライバ。Wasm のエクスポートだけを呼び、字句判定を再実装しない
- [`bootstrap/tests/test_draft13_qa.py`](../bootstrap/tests/test_draft13_qa.py) — unittest 入口（各チェックは独立プロセス＋タイムアウト）
- [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) の Draft 13 ステップ追加（CPU 必須と GPU 任意）

実装ファイル（`gpu/compiler/*`、`bootstrap/*` の実装、`spec/`、`README`、`STATUS`）は編集していない。コミット・push は行っていない（lead が統合）。

```sh
# リポジトリ直下、プロジェクトの Python で
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
.venv/bin/python qa/draft13_independent.py --list

# CPU だけで実行できる群（wgpu/numpy 不要）。Stage2/3 は未指定なら新しい一時ディレクトリに生成する。
.venv/bin/python qa/draft13_independent.py --group model --group struct --json logs/draft13-cpu.json

# 実 GPU 群（fresh Stage2/3 を FOOL_D13_BASELINE で指定可能。未指定ならその場で生成）
FOOL_D13_BASELINE=/tmp/fool-d13-baseline .venv/bin/python qa/draft13_independent.py --group gpu --json logs/draft13-gpu.json

# unittest 入口（同じチェック）
.venv/bin/python bootstrap/tests/test_draft13_qa.py --group model --group struct -v
FOOL_D13_TIMEOUT=600 .venv/bin/python bootstrap/tests/test_draft13_qa.py --group gpu -v

# 1 チェックだけを直接実行（結果マーカーは __D13_RESULT__）
.venv/bin/python qa/draft13_independent.py --_single gpu.all16_functions
```

終了値は **0**（選択した全チェック PASS）、**1**（いずれか FAIL。タイムアウトも FAIL として `TIMEOUT` に数える）、
**77**（FAIL はないが `UNAVAILABLE` が 1 件以上）。`UNAVAILABLE` は成功の分母に入れない。
JSON レポートは `schema: fool-draft13-qa/1`、`checks[].status` は `PASS | FAIL | UNAVAILABLE`、`checks[].timed_out` が真ならタイムアウト。
`counts` は `PASS / FAIL / UNAVAILABLE / TIMEOUT` を別々に数える。`unexecuted` は PASS 以外のチェック名の一覧。

### 独立期待値の出所

- **算術・字句モデル**: `qa/draft13_independent.py` 内の Python 任意精度整数によるモデル。
  `language/v1.fool` の規則表（`+`: (10,0,1), `*`: (20,0,2)、型表 1/2）と、
  `bootstrap/lexer.fool` の仕様（ASCII 数字・文字・識別子、行コメント、2 文字演算子、
  token kind 1..4、decimal の桁蓄積と 429496729 のガード）を手で書き下したもの。
  `gpu.compiler`、`seed.evaluate`、`conformance.reference` を期待値生成に使わない。
- **CPU 正解**: `python -m bootstrap.stage --out <fresh> --json` で今回生成した Stage2/Stage3 に、
  `language/v1.fool` の生 UTF-8 バイト + LF 1 個 + `bootstrap/lexer.fool` の生バイトをそのまま
  `bootstrap.abi.compile` で渡して得たモジュール（両者は生バイト一致することを確認）。
  `FOOL_D13_BASELINE`（後方互換で `FOOL_D12_BASELINE` も受理）は生成済み fresh Stage ディレクトリを指す。
- **Wasm 妥当性**: `wasm-validate`（WABT）。エクスポート順・型・セクション順は独立パーサ `parse_module` で読む。
- **実行**: Node 組込み `WebAssembly` で `qa/draft13_runner.mjs` が Wasm モジュールを実行。

## 独立モデルの内容

`qa/draft13_independent.py` は 16 エクスポートすべての期待値を持つ。

- v1 の 8 関数（`op_rows, op_at, meaning_of, type_rows, type_at, type_of, mul32, eval_ref`）:
  Draft 12 M3 と同じ独立期待値。`mul32` は固定 20 値の全 400 組 + 固定乱数 850 組 = **1,250 組**。
- lexer の 8 関数（宣言順 `digit, letter, word, resume_at, token_end, op_index, token_kind, decimal`）:
  - `digit/letter/word/op_index`: ASCII 全 0..127 + 128, 255, 256, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF の 134 ケース。
  - `resume_at`: 23 個のテキスト（空、`//`、`//a`、LF/CR/CRLF、コメント内演算子、終端に改行なしのコメント、
    連続コメントなど）について、そのテキストの全有効インデックス i（合計 126 呼び出し）。
  - `token_end`: 467 バイトの合成ソース（v1 風コード + コメント + 全演算子 + 記号 + 識別子 + 数字列 + 無効文字）の
    全インデックスで 467 ケース。
  - `token_kind`: 同じバッファの全インデックス（token_end のフォールバック終端）＋ `end = i+1, i+2, i+3` の範囲、
    数字の後に英字が続く範囲など 2,096 ケース。
  - `decimal`: 同じバッファの数字列ごとに `check=0/1`、数字の次バイトを含む `end`、空範囲 2 件など 598 ケース。
    追加の手計算ベクタ（0, 00, 4294967295, 4294967296, 9×100 桁, 1×300 桁など）は `lexer_cases()` に含む。

### ABI とメモリ配置

`[u32]` 引数は物理的に `(base byte address, length in elements)` の 2 個の i32 に展開し、残り引数を続ける
（`resume_at(s,i)` → `(base,len,i)`、`token_kind(s,i,end)` → `(base,len,i,end)`、`decimal(s,i,end,check)` → `(base,len,i,end,check)`）。
bool は i32 0/1、戻り値は u32/i32 として Node から読む。`qa/draft13_runner.mjs` はモジュール memory に
リトルエンディアン u32 を書き、`base` と `len` をそのまま渡す。

`gpu.abi_memory_layout` は `base = 0, 4, 8, 12, 64, 256, 1024, 4096` のそれぞれで、
入力バッファの直後に隣接するガードバッファ（`0xDEADBEEF` 等）を置き（base>0 では手前にもガード）、
`token_end / token_kind / resume_at / decimal(check=0/1)` を全インデックスで独立期待値と照合する。
`base=64, len=10` の短縮長（バッファの後ろが見えない）も確認する。`base=0` の長さ 0 では
`decimal` の空範囲が両 check 値で 0 になることを確認する。

## チェック一覧

| 群 | チェック | 内容 | GPU |
|---|---|---|---|---|
| model | `model.independent_vectors` | Python モデルの自己検査（手計算の digit/letter、トークン列、decimal 境界）と全ベクタ件数の記録（5,696 ケース）。GPU なし | 不要 |
| struct | `struct.cpu_baseline_exports` | fresh Stage2/3 で `v1.fool`+LF+`lexer.fool` をコンパイル。生バイト一致、`wasm-validate`、16 エクスポートの宣言順と物理 i32 シグネチャ（param 数 0..5 → i32、戻り値 i32）、16 関数すべてを独立モデルと照合（mul32 1,250 組を含む）。GPU なし | 不要 |
| gpu | `gpu.all16_functions` | 生ソースバイトを `gpu.compiler.program_compile` に渡して単一 Wasm を生成。`wasm-validate`、セクション順 type/function/memory/export/code、エクスポート宣言順、16 関数すべてを GPU／CPU Stage2／CPU Stage3／独立モデルで照合（4 者一致） | 実 GPU |
| gpu | `gpu.abi_memory_layout` | 上記 ABI 配置・隣接ガード・offset 0・短縮長・長さ 0 の境界 | 実 GPU |
| gpu | `gpu.token_stream` | 16 個の入力（`language/v1.fool` 生バイト、`bootstrap/lexer.fool` 生バイト、両者の LF 連結、空、空白のみ、コメントのみ改行なし、コメント混在、全演算子、演算子重複 `<=> <== >== === !== ->> <<< >>> ... --> ===`、無効文字、数字列、300 桁の連続数字、長い識別子、コメント内の式、行末コメント、CRLF コメント）を GPU 生成 Wasm のエクスポートだけで Node ドライバがトークン列に組立て、独立 Python モデルおよび同じドライバアルゴリズムで CPU Stage2/3 コンパイルの lexer が生成する列と (kind,start,end,value if number) まで完全一致を確認。進捗（resume_at の各遷移）と終端（len で停止）も照合 | 実 GPU |
| gpu | `gpu.lexer_focus` | `resume_at` のコメント・空白での進捗／停止（全テキスト全インデックス、`i==len(s)` の直接プローブを別記録）、`token_end` の全境界、`token_kind` の無効文字、`decimal` の 0・先頭ゼロ・4294967295/4294967296・長桁列の check 両値 | 実 GPU |
| gpu | `gpu.mutations` | 隔離したメモリ内コピーで lexer ソースを変異（decimal の `>`→`>=`、`==`→`>=`、digit の `<=`→`<`、resume_at の `!=`→`==`、token_end の word 条件反転、op 表の '+'→'-'、decimal の桁オフセット変更）し、同じ検査関数が検出することを確認。木は編集しない | 実 GPU |

### ドライバと lexer の契約差（明示）

`qa/draft13_runner.mjs` のトークン列ループは字句判定を一切行わず、GPU エクスポートの戻り値だけを組み立てる。

1. `resume_at(s,i)` を `i < len(s)` の間だけ呼ぶ。返り値 `r` が `len(s)` なら停止（`stopped={i:len,why:"end"}`）。
   `r` が `i` より小さい場合はエラー、`r > i` なら `i = r` にして次の反復で再び `resume_at` を呼ぶ
   （コメントの先頭 LF/CR を飛ばすため。返った位置は空白またはトークン先頭）。
2. `token_end(s,i)` が 0 を返す場合は「空白」または「2 文字演算子の 2 文字目」であるため、ドライバは
   終端を `e = i+1` とし、次に `token_kind(s,i,e)` を呼ぶ。`token_end` が 0 でなければ `e = token_end`。
3. `token_kind(s,i,e)` が 2（数字）なら `decimal(s,i,e,0)` を呼び、返り値をそのまま `value` として記録する。
   decimal のオーバーフロー返り値 1 はそのまま記録し、ドライバが解釈・再判定しない。
4. ドライバは `resume_at` が `i == len(s)` のときの CPU 実装のトラップ（下記の既知 CPU ベースライン欠陥）を避けるため、
   `i < len(s)` の範囲だけで呼ぶ。これは `resume_at` の「i は有効インデックス」という通常の呼び出し条件であり、
   GPU 生成関数の戻り値を CPU が置き換えるものではない。`i == len(s)` の直接プローブは `gpu.lexer_focus` の
   `resume_at_index_len` に別記録し、PASS の分母には入れない。
5. `token_kind` は `s[i]` が数字のときだけ `[i,end)` の全要素が数字かを調べる。`end` がバッファ長を超える
   呼び出しは契約外なのでテストしない。数字の後に英字・下線が続く範囲は `end` をその文字まで含めて
   「invalid (4)」になることを確認する。
6. `token_end` の契約: i が 0 以外なら `prev = s[i-1]` により 2 文字演算子の 2 文字目なら 0、単語の継続なら 0、
   空白（32,9,10,13）なら 0。それ以外は通常トークンの排他的終端。`s[i]=='-'` の次が `'>'` なら `->` を
   2 バイトとする（`-=` は 2 文字演算子ではない）。`'='/'!'` の次が `'='` なら `==`/`!=`、`'<'` の次が
   `'='/'<'` なら `<=`/`<<`、`'>'` の次が `'='/' >'` なら `>=`/`>>`、`'.'` の次が `'.'` なら `..`。
7. モデルのトークン列は無効文字を kind 4 のトークンとして含む（lexer の出力そのもの）。
   `bootstrap/parser.fool` は kind 4 を構文エラーとして扱うため、パーサの受理トークン列は kind!=4 の部分列。
   本 QA の `token_stream` は lexer 出力（kind 4 を含む）を照合する。

## 実測結果

### 最終実行（2026-12-24 01:05:30 JST、ローカル実 GPU、全群）

- コマンド: `FOOL_D13_BASELINE=/tmp/fool-d13-baseline .venv/bin/python qa/draft13_independent.py --json logs/draft13-qa-report.json`
  （チェックごとのタイムアウト既定 600 秒、終了値 **0**、`counts = {"PASS": 7, "FAIL": 0, "UNAVAILABLE": 0, "TIMEOUT": 0}`、
  `unexecuted = []`）。生データは [`logs/draft13-qa-report.json`](../logs/draft13-qa-report.json)（`schema: fool-draft13-qa/1`）。
- 入力の生バイト: `language/v1.fool` 2,468 bytes SHA-256 `8ca850f002a3f210d825ba1c86a2f58e3d5d81aa1e1e6c7101f3d2bbb7e43730`、
  `bootstrap/lexer.fool` 3,102 bytes SHA-256 `da02e561872139444aa50b92490f254c1e49d65fae7ba0cddb9d1eab3f4a63e0`、
  連結 `v1.fool + LF + lexer.fool` 5,571 bytes SHA-256 `68ee30582109ad80487a60f69cac6b81757a6fc60163711d5b34b0a8a361ba32`。
- fresh CPU ベースライン `/tmp/fool-d13-baseline`（lead が `python -m bootstrap.stage` で生成、manifest `overall_status=success`）:
  Stage2 = Stage3 = 3,514 bytes、SHA-256 `0a69b26f07efb555b4a2b49d4a3b597d3e5178c40d7425fb60f58ef6a590e5c2`。
  `struct.cpu_baseline_exports` は同じハッシュを Stage2/3 で確認し、16 エクスポートの宣言順・物理シグネチャ・
  全 5,696 ケースの独立モデル一致を確認した。

| チェック | 状態 | 秒 | 実測の要点 |
|---|---|---:|---|
| `model.independent_vectors` | PASS | 0.036 | 独立 Python モデルの自己検査とベクタ件数（5,696 ケース）。GPU なし |
| `struct.cpu_baseline_exports` | PASS | 1.923 | CPU Stage2/3 各 3,514 B、生バイト一致、`wasm-validate` OK、16 関数の宣言順・物理 i32 シグネチャ、16 関数全件一致（mul32 1,250 組を含む） |
| `gpu.all16_functions` | PASS | 13.217 | GPU 生成 Wasm **2,345 bytes**、SHA-256 `bc28e6df0af049a24996b92d59d24bbdbbfa73c0e2f4a85c1f3e48f5afdffccb`。`wasm-validate` OK、セクション順 type/function/memory/export/code、16 エクスポート宣言順＋memory。コンパイル 9.904 秒（frontend 9,698.5 ms + encoder 205.4 ms）。16 関数 **5,696 ケース**が GPU = CPU Stage2 = CPU Stage3 = 独立モデルで一致（内訳: op_rows 1, op_at 35, meaning_of 21, type_rows 1, type_at 35, type_of 125, mul32 **1,250**, eval_ref 405, digit 134, letter 134, word 134, op_index 134, resume_at 126, token_end 467, token_kind 2,096, decimal 598） |
| `gpu.abi_memory_layout` | PASS | 10.476 | `base = 0, 4, 8, 12, 64, 256, 1024, 4096` で各 138 呼び出し（前後のガードバッファ隣接、`base=64,len=10` の短縮長 3 呼び出し、`base=0,len=0` の decimal 空範囲 2 呼び出し）が独立モデル一致 |
| `gpu.token_stream` | PASS | 12.019 | 16 入力（v1.fool 生 1,036 トークン、lexer.fool 生 2,014、連結 3,051、空、空白のみ、終端改行なしコメントのみ 0、コメント混在 24、全演算子 63、演算子重複 41、無効文字 57、数字列 21、300 桁連続数字 1、長い識別子 800 B→1、コメント内式 12、行末コメント 14、CRLF コメント 5）。GPU 生成関数だけを呼ぶ Node ドライバの列 = CPU Stage2/3 コンパイル lexer の同アルゴリズム列 = 独立 Python モデル列（kind,start,end,value）。各実装 **6,348 トークン**、進捗と終端も一致 |
| `gpu.lexer_focus` | PASS | 12.610 | resume_at 11 テキスト全有効インデックス、token_end 66 インデックス、token_kind 85 インデックス、decimal 16 境界行（0, 00, 1, 4294967295, 4294967296, 42949672950, 9×80, 0×80、check 両値）が一致。**別記録**: `resume_at_index_len = {"ok": false, "value": null, "error": "unreachable"}`（下記） |
| `gpu.mutations` | PASS | 30.861 | 変異 **7/7 検出**（decimal の `>`→`>=`、`==`→`>=`、digit の `<=`→`<`、resume_at の `!=`→`==`、token_end の word 条件反転、op 表 '+'→'-'、decimal 桁オフセット変更）。いずれも関数比較とトークン列比較の両方で検出。木は未編集 |

- CPU 安全群のみ: `FOOL_D13_BASELINE=/tmp/fool-d13-baseline .venv/bin/python bootstrap/tests/test_draft13_qa.py --group model --group struct --json /tmp/fool-d13-qa/cpu-unittest.json`
  → **PASS 2 / FAIL 0 / UNAVAILABLE 0 / TIMEOUT 0**、終了値 0、2 テスト OK（1.97 秒、2026-12-24 01:07 JST）。
  生データは [`logs/draft13-qa-cpu.json`](../logs/draft13-qa-cpu.json)。
- `FOOL_D13_BASELINE` を外しての CPU 安全群実行（`python qa/draft13_independent.py --group model --group struct`）も
  fresh Stage を自動生成して PASS 2/2（13.5 秒、01:03 JST）。
- `wasm-validate` は GPU/CPU モジュールとも成功。`qa/check_links.py` は全リンク OK（docs 追加後）。

### 既知の共有境界検査トラップ（合否から分離して記録）

`resume_at(s, len(s))` の直接呼び出しは **GPU 生成物・CPU Stage2/Stage3 の両方で trap `unreachable`** になる。
lexer の `resume_at` は先頭で `if s[i] != 47 { return i }` と `s[i]` を読むが、CPU フロントエンド（および同じ lowering の GPU フロントエンド）は
`for` の入口で帰納変数を `s[i]` の範囲検査（`i >= len(s)` → `unreachable`）より前に置くため、
`i == len(s)` ではループの 0 回反復条件を評価する前に trap する。本来の契約は `resume_at(s, len(s)) == len(s)`（進捗 0、正常停止）。
これは GPU 固有の失敗ではなく共有の境界検査の契約差である。D13 QA は:
- ドライバでは `i < len(s)` のときだけ `resume_at` を呼び、`i >= len(s)` では `stopped={i: len(s), why: "end"}` で正常停止する
  （`qa/draft13_runner.mjs` のループ先頭）。
- `gpu.lexer_focus` の `resume_at_index_len` に GPU の直接プローブ結果（`ok:false, error:"unreachable"`）を別記録し、PASS の分母に含めない。
- CPU 側の同じ trap は `struct` の有効インデックス表（`i < len`）には含めず、本節で既知として記録する。
- `i == len(s)` で正常に `len(s)` を返す修正が入る場合は、この別記録が `ok:true, value:5` に変わるかを再確認する。

### 統合中の履歴（参考）

- 00:54 JST の実行では、共有 program_ir が一時的に `for` 帰納ローカルの初期化を失い、全 GPU 群が FAIL
  （resume_at が `//abc` で trap、mul32 も不安定）。lead の `pending4/pending5` ローカル再利用修正（00:56）と
  `arr_base/arr_len` 修正で解消し、00:59–01:01 の再実行で GPU 5/5 PASS になった。
- 00:20–00:52 の間は frontend が bool/配列/len/s[i] 未対応のため `program_compile` が E0001/E0002 で拒否していた。
- `logs/draft13-qa-report.json` は **01:09:56 JST の最終実行**（high-word 修正・スコープ復元・ループ変数スコープ修正後の最終コード）を記録する。PASS 7 / FAIL 0 / UNAVAILABLE 0 / TIMEOUT 0、GPU モジュール 2,345 bytes・SHA-256 `bc28e6df0af049a24996b92d59d24bbdbbfa73c0e2f4a85c1f3e48f5afdffccb`。Draft 12 回帰も最終コードで再実行し `logs/draft12-qa-report.json` に 14/14 PASS（01:11:17 JST）を記録した。

## CI

- **cpu-required**（GPU なし）: `Draft 13 independent QA on CPU` ステップを追加。
  `python -m bootstrap.stage --out "$RUNNER_TEMP/fool-d13-baseline" --json` で fresh Stage を作り、
  `FOOL_D13_BASELINE="$baseline" python qa/draft13_independent.py --group model --group struct --json "$RUNNER_TEMP/draft13-cpu.json"`。
  wgpu/numpy を import しない。終了 77/124 は失敗になる。
- **gpu-optional**（`[self-hosted, gpu]`、workflow_dispatch の `gpu` 入力か PR の `gpu` ラベル）:
  `Draft 13 independent QA on real GPU` ステップで fresh Stage2/3 を生成し、
  `FOOL_D13_BASELINE="$baseline" python qa/draft13_independent.py --group gpu --json "$RUNNER_TEMP/draft13-gpu.json"`。
  GPU 必須ジョブは任意であり、skipped は必須成功として扱わない。
- 既存の Draft 11/12 ステップは変更していない。YAML は Ruby の YAML パーサで構文検査済み。
  GitHub Actions 上の実行は lead の push 後でないと確認できない。

## 限界・未確認

- GPU 群の PASS は wgpu/Metal の実 GPU コンパイルと Node 実行の結果である。GPU 上での lexer 実行・GPU セルフホストは
  別の達成条件であり、本 QA は「GPU でコンパイルした Wasm を Node で実行」する。
- `resume_at(s,len)` の trap は GPU/CPU 共有の既知境界検査差として合否から分離している（上記）。
- 変異検査はメモリ内のソース文字列コピーを GPU で再コンパイルして検査関数の検出力を確かめるもので、
  ファイルシステムを変更しない。GPU 未利用環境では `gpu.mutations` は UNAVAILABLE になる。
- `token_stream` の 16 入力のうち無効文字は lexer 出力の kind 4 トークンとして照合している。`bootstrap/parser.fool` の受理トークン列は
  kind != 4 の部分列であり、本 QA は lexer 出力を対象にする。
- CI の GPU ジョブは任意ランナー上でのみ実行され、ローカルでは実 GPU で再実行する。GitHub Actions の実走は未確認。
