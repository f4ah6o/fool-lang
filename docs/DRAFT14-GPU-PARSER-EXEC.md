# Draft 14 — GPU 生成の字句解析器・構文解析器を実ソースで通す

## 概要とスコープ

Draft 14 は、未改変の `language/v1.fool + LF + bootstrap/lexer.fool + LF + bootstrap/parser.fool`（33,422 UTF-8 バイト、67 関数）を `gpu.compiler.program_compile` で単一 Wasm（12,660 bytes）に生成し、Node/V8 の Wasm ランタイム上で**同一インスタンス内の字句解析器出力を構文解析器へそのまま渡して**実ソースの構文木・後順走査・診断を得ることを検証する。

- **役割分担**: GPU（WebGPU WGSL コンピュートシェーダ）が 67 関数を単一 Wasm へコンパイルし、CPU（Node/V8）がその生成 Wasm を実行する。**GPU セルフホスト完了とは呼ばない**。
- **検証環境（本実行）**: Linux x86_64 (`6.12.105+`)、Python 3.11.2、Node v18.20.4、`wasm-validate` 1.0.32、`wgpu` 0.33.0、アダプタ **`llvmpipe (LLVM 15.0.6, 256 bits)`**（`backend_type='Vulkan'`, `adapter_type='CPU'` のソフトウェア Vulkan ラスタライザ）。ハードウェア GPU（Apple M4 / Metal 等）とは明確に区別して記録する。

## M0: 基準・再生成・ABI 契約

- **基準コミット**: `2bb4b645b7402ba67feadd020eb2b5fdb489efd2`
- **fresh CPU Stage2/Stage3**: `python3 -m bootstrap.stage --out /tmp/fool-d14-baseline --json` → `overall_status: success`, `self_hosted: true`, Stage1 56,423 B, Stage2 === Stage3 **85,233 bytes**（SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）。
- **fresh CPU Stage2/3 の 67 関数出力**: 18,765 bytes（Stage2 === Stage3、`wasm-validate` OK、import 0、67 関数 export + `memory`）。
- **WebGPU 2 回再生成（`llvmpipe` Vulkan）**:
  - Run 1 (`gpu/compiler/results/draft13-m4-module.py`): **12,660 bytes**, SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`, 67 関数, 6,485 命令, `wasm-validate` OK。
  - Run 2 (`qa/draft14_independent.py --group gpu`): **12,660 bytes**, SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`, 38 dispatch（encoder）, `compile_seconds=26.304s`, `wasm-validate` OK。
  - Run 1 === Run 2 === Draft 13 基準（Apple M4 / Metal の保存物 `gpu/compiler/results/draft13-m4-gpu-parser.wasm`）と**生バイト完全一致**。
  - import 0、セクション順 `type / function / memory / export / code`、全 67 関数 export 順・物理 i32 シグネチャが CPU Stage2/3 と 0 mismatch。

## M1: 字句イベントからパーサー入力配列 (`s, a, b, t`) へ

Draft 13 の [`qa/draft13_runner.mjs`](../qa/draft13_runner.mjs)（観測列試験）はそのまま維持し、新規ドライバ [`qa/draft14_runner.mjs`](../qa/draft14_runner.mjs) で本番ホスト [`bootstrap/host.mjs`](../bootstrap/host.mjs) と同一規則により `(s, a, b, t)` を構築する。

- `i < len(s)` のときだけ `resume_at(s, i)` を呼ぶ（戻り値 `> len(s)` または `< i` は即 FAIL）。
- `token_end(s, i) == 0` の位置（空白・改行・識別子継続・2 文字演算子の 2 文字目）のみスキップし、`kind == 4` の一括削除は禁止。`@` 等の無効文字は `token_end = i + 1 != 0`, `token_kind = 4`, `symbol = 0` として `a, b, t` に残り、`validate` / `ext_validate` で診断される。
- `decimal(s, i, end, check)` で値 `1`（`value=1, check=0`）とオーバーフロー（`value=1, check=1`）を区別（`0`, `1`, `01`, `4294967295`, `4294967296`, `99999999999` の 6 プローブすべて一致）。
- 手書き逐バイト期待値（`a b`, `a@b`, `a//x\nb`, 前後空白, CRLF, CRLF コメント, EOF コメント, 全 2 文字演算子）およびメモリ配置（`base=0`, 非ゼロ `base=256`, 逆順配置 `b,a,t`, 64KiB 超の `memory.grow` 後 view 更新, 前後カナリア `0xDEADBEEF`, 同一インスタンス連続実行）すべて PASS。

## M2・M3: 同一インスタンスでのパーサー実行と独立 QA

[`qa/draft14_independent.py`](../qa/draft14_independent.py) と [`bootstrap/tests/test_draft14_qa.py`](../bootstrap/tests/test_draft14_qa.py) は、同一生入力を GPU 生成 Wasm・fresh CPU Stage2 Wasm・fresh CPU Stage3 Wasm に別々に与え、手書き golden および本番 `bootstrap.abi` と照合する。

- **全 4 実ソースの全文通過（未消費トークン 0）**:
  - `language/v1.fool`: 2,468 B, 440 tokens, **8/8 宣言**, 未消費 0, 受理
  - `bootstrap/lexer.fool`: 3,102 B, 971 tokens, **8/8 宣言**, 未消費 0, 受理
  - `bootstrap/parser.fool`: 27,850 B, 7,380 tokens, **51/51 宣言**, 未消費 0, 受理
  - 3 ファイル LF 連結: 33,422 B, 8,791 tokens, **67/67 宣言**, 未消費 0, 受理
- **実際に呼び出した Wasm export（35 種類・合計 187,741 呼出し）**:
  `resume_at` (62,172), `token_end` (62,171), `token_kind` (19,058), `symbol` (19,058), `expr_end` (2,300), `meaning` (1,988), `immediate` (1,988), `ext_check_expr` (1,954), `depth_at_r` (1,922), `node_tag_r` (1,922), `parent_at_r` (1,860), `next_post_r` (1,860), `match_brace` (1,074), `first_leaf_r` (1,018), `open_of` (912), `block_kind` (912), `depth_at` (468), `ext_validate` (464), `ext_param_pos` (384), `stmt_kind` (346), `stmt_returns` (346), `call_span_end` (339), `validate` (266), `declaration_end` (195), `is_extended` (195), `node_tag` (174), `else_start` (162), `stmt_end` (162), `parent_at` (128), `next_post` (128), `ext_check_block` (115), `param_type` (80), `first_leaf` (24), `decimal` (12), `else_end` (1)。
- **配列添字契約の確認（M2 で検出・修正したドライバ側の最小反例）**:
  `parser.fool` の `parent_at(t, d, start, i)` は `parent_at_r(t, d, start, len(t), i)` 経由で `d[i - start]` を参照するため `d` は `start` 起点の部分配列（長さ `len(t) - start`）を要求する一方、`next_post(t, parents, i)` は `next_post_r(t, parents, 0, len(t), i)` 経由で `parents[i]`（0 起点、長さ `len(t)`）を参照する。`draft14_runner.mjs` の初期実装が `parent_at` に 0 起点 `wtDepths` を渡して `param_at` で範囲版と不一致になったのを検出し、`wtDepths.slice(lo)` に修正して [`spec/CONTRACT.md`](../spec/CONTRACT.md) に明記した。
- **構文エラーと後段型エラーの分離**:
  `fn f(x: u32) -> u32 { return true }` は `parser.fool` の `validate` で構文受理され、本番 `bootstrap.abi.compile`（Stage2）では型エラー（status=2, error=2）で拒否されることを確認。
- **変異検出（6/6 KILLED）**:
  `leak_whitespace`, `drop_invalid`, `shift_span`, `swap_parent`, `shift_diag`, `skip_parser` の 6 変異を個別に注入し、すべて検出を確認。
- **固定シード乱数入力**: seed `20261224` で 24 ケース（正常式・拡張構文・不正入力）を生成し、GPU = CPU Stage2 = CPU Stage3 完全一致。
- **保存 Wasm 再生と実 WebGPU 生成の分離**:
  `replay.saved_gpu_wasm_parser`（`execution_mode: "saved_wasm_replay"`）と `gpu.live_compile_and_parser_exec`（`execution_mode: "live_webgpu_compile"`）を別群・別項目とし、`wgpu` 不在時の `--group gpu` は exit 77 (`UNAVAILABLE`) を返して成功扱いしない。

## M4: 次段コンパイラ (`bootstrap.compiler_source()`) の到達度（必須項目と分離）

`bootstrap.compiler_source()` の構成順・容量（計 324,257 B / 6,827 行 / 203 関数）:
1. `language/v1.fool`（2,468 B, 8 関数）
2. `bootstrap/lexer.fool`（3,102 B, 8 関数）
3. `bootstrap/parser.fool`（27,850 B, 51 関数）
4. `bootstrap/wasm.fool`（2,617 B, 5 関数）
5. `bootstrap/module.fool`（197,302 B, 44 関数）
6. `bootstrap/driver.fool`（90,913 B, 87 関数、`mload8/mload32/mstore8/mstore32/memgrow` 使用）

未改変ソースを `gpu.compiler.program_ir` / `program_compile`（`llvmpipe` Vulkan）へ通した実測:

| 対象 | バイト | 関数数 | `program_ir` | `program_compile` | 最初の診断 / 備考 |
|---|---:|---:|---|---|---|
| `v1 + lexer + parser + wasm` | 36,040 | 72 | **ok** (721 dispatches) | **ok** (13,518 B, SHA-256 `578e07be...`) | 無改変で新たに 72 関数単一 Wasm 生成に到達 |
| `v1 + lexer + parser + wasm + module` | 233,343 | 116 | rejected (6 diags) | 未達 | `E0001` at byte 46,879 (concat line 1659, `bootstrap/module.fool` line 421: `let f51: u32 = 0`) — `program_ir.py` の `_MAX_LOCALS = 128` 超過 |
| `bootstrap.compiler_source()` 全文 | 324,257 | 203 | rejected (107 diags) | 未達 | 最初の診断は同上（byte 46,879）。後段 `driver.fool` は線形メモリプリミティブ (`mload8` 等) 未対応 |

上限の無根拠な引き上げ・入力切り貼り・CPU 代替は行わず、最後に成功した範囲（72 関数）と最初の障害（`_MAX_LOCALS = 128` および `driver.fool` の線形メモリプリミティブ）を記録して M4 を締め切る。

## 再現コマンド

```sh
# 1. fresh Stage2/3 基準生成
baseline="$(mktemp -d)"
python3 -m bootstrap.stage --out "$baseline" --json

# 2. Draft 14 CPU 必須 + 保存 Wasm 再生（GPU 不要）
FOOL_D14_BASELINE="$baseline" python3 qa/draft14_independent.py --group model --group struct --group replay

# 3. Draft 14 実 WebGPU 生成 + 全実行 QA（wgpu 必須、不在時は exit 77 UNAVAILABLE）
FOOL_D14_BASELINE="$baseline" python3 qa/draft14_independent.py --group gpu

# 4. unittest 入口
FOOL_D14_BASELINE="$baseline" python3 bootstrap/tests/test_draft14_qa.py --group model --group struct --group replay -v
```
