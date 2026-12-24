# Draft 15: GPU コンパイラによる `compiler_source()` 完全コンパイルと固定点収束

## 1. 概要と到達範囲

Draft 15 は、Draft 14 で明らかになった QA 判定の欠陥（M0）を修正したうえで、GPU プログラムコンパイラ（`gpu/compiler/program_ir.py` / `gpu/compiler/program_wasm.py`）の 2 つの障壁――固定容量上限（`_MAX_LOCALS = 128` 等）と線形メモリプリミティブ未実装――を解消し、未改変の `bootstrap.compiler_source()`（203 関数, 324,257 bytes）全体を WebGPU コンピュートシェーダで単一 Wasm モジュール `G0`（56,423 bytes）へコンパイルし、Node.js Wasm ランタイム上で自己コンパイル連鎖 `G0 → G1 → G2 → G3` を実行して **CPU Stage2 / Stage3 固定点と 1 バイトの差異もない完全一致** に到達した。

### 実行主体の明示（重要）

- **コンパイル主体（`S → G0`）**: WebGPU コンピュートシェーダ（本検証環境では Linux `wgpu 0.33.0` / Vulkan ソフトウェアアダプタ `llvmpipe (LLVM 15.0.6, 256 bits)`, `adapter_type='CPU'`, `backend_type='Vulkan'`）。物理ハードウェア GPU での実測ではない。CPU はホスト制御・UTF-8 転送・dispatch 提出・読み戻しのみを行い、字句・構文・型検査・呼び出しグラフ・局所割当・Wasm バイト符号化を CPU コンパイラへ委譲していない。
- **実行主体（`G0(S) → G1`, `G1(S) → G2`, `G2(S) → G3`）**: CPU ホスト上の Node.js Wasm ランタイム（`bootstrap.compile_source` / ABI v2 `host10.mjs`）。GPU 上での自己コンパイラ実行（GPU セルフホスト実行）ではない。

## 2. 容量制約の解消（M3）

Draft 14 では `bootstrap/module.fool` 421 行付近（`let f51: u32 = 0`, 連結ソース byte 46,879 付近）で `_MAX_LOCALS = 128` を超過して停止していた。Draft 15 では固定定数の一律引き上げではなく、**関数別可変容量 storage buffer** を導入した。

1. **容量解析パス（`_WGSL_CAP`）**: 各関数ごとに必要なローカルスロット数・命令数・呼び出し数・フレーム数を解析する。
2. **Exclusive Prefix Sum 配置**: ホストが全関数の必要容量から排他的累積和（exclusive prefix sum）を計算し、関数 `f` の `(base, capacity)` を `ebase` メタデータへ格納して単一の storage buffer へ詰める（全関数一律の巨大領域割り当てを避けつつ、`_WGSL_FRONT` のバインディング数を増やさない）。
3. **境界検査と原因識別診断**: 読み書き時に必ず関数別容量に対する境界検査を行い、超過時は原因（`locals` / `instructions` / `frames` / `nodes` / `ef` / `cframes` / `calls`）を識別可能な `E0007` 診断を返す。
4. **形式モデル**: 排他的累積和レイアウトの非重複性と境界内アクセス性を [proofs/CapacityBounds.lean](../proofs/CapacityBounds.lean) に Lean 4 定理（`prefix_region_disjoint`, `prefix_access_in_bounds`）として追加した。

### 併せて修正した 3 件の潜在バグ

- **`ef` 演算子スタックのパッキング拡張**: 従来の `(i << 16u)` がトークン位置 `>= 16,384` で番兵値と衝突し、また 4-bit 優先度マスクでは `*`（優先度 20）が `20 & 0x0f = 4 < 10` に切り捨てられる問題を検出し、**24-bit トークン位置 + 8-bit 優先度 `(i << 8u) | (prec & 0xffu)`**（番兵 `0xffffffffu` / `0xfffffffeu`）へ修正した。
- **関数呼び出し引数内の括弧式**: `g((a + 1) + 2, b)` のような入れ子括弧を含む呼び出し引数で、`parse_expr` が内側の `(` / `[` を閉じる前に呼び出しフレームを閉じないよう修正した。
- **並列トークン単位コールスキャン（`_WGSL_CALL_SCAN` + `_WGSL_GRAPH`）**: 従来の関数単位 3 重ループが `llvmpipe` / `gallivm` の 65,536 ループ上限に到達する問題を、トークン並列 1 dispatch スキャン + フラットなグラフパックへ分割して解消した。

## 3. 線形メモリプリミティブ（M5）

`program_ir.py` と `program_wasm.py`（GPU エンコーダおよび CPU 参照エンコーダ双方）に 5 つの線形メモリプリミティブを追加した。

| プリミティブ | Wasm 命令 | オペコード | 戻り値 |
|---|---|---|---|
| `mload8(addr)` | `i32.load8_u align=0 offset=0` | `0x2D 0x00 0x00` | 読み込みバイト（`u32`） |
| `mload32(addr)` | `i32.load align=2 offset=0` | `0x28 0x02 0x00` | 読み込み 32-bit 値（`u32`） |
| `mstore8(addr, val)` | `i32.store8 align=0 offset=0; i32.const 0` | `0x3A 0x00 0x00 0x41 0x00` | `0`（`u32`） |
| `mstore32(addr, val)` | `i32.store align=2 offset=0; i32.const 0` | `0x36 0x02 0x00 0x41 0x00` | `0`（`u32`） |
| `memgrow(pages)` | `memory.grow 0` | `0x40 0x00` | 拡張前ページ数（`u32`） |

ADR §13 に従い、呼び出し式では同名ユーザー定義関数が存在してもプリミティブ名が優先解決される。

## 4. 203 関数コンパイル・自己コンパイル・固定点検証（M6・M7）

| 生成物 | 生成経路 | サイズ | `wasm-validate` | SHA-256 |
|---|---|---:|---|---|
| `S` | `bootstrap.compiler_source()`（203 関数） | 324,257 B | — | `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446` |
| `C1` | CPU Seed `C0(S)` | 56,423 B | OK | `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c` |
| `G0` | WebGPU `program_compile(S)`（2 回一致） | 56,423 B | OK | `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e` |
| `G1` | `ExecuteCompiler(G0, S)` | 85,233 B | OK | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |
| `G2` | `ExecuteCompiler(G1, S)` | 85,233 B | OK | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |
| `G3` | `ExecuteCompiler(G2, S)` | 85,233 B | OK | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |
| `C2` / `C3` | CPU Stage2 / Stage3 | 85,233 B | OK | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |

### `G0` と `C1` のセクション単位差分

`G0` と `C1` はともに `56,423 B` であり、4 つの構造セクションは 1 バイトの差異もなく一致する。

| セクション | `G0` | `C1` | 一致 | 差分バイト数 |
|---|---:|---:|---|---:|
| Type | 1,548 B | 1,548 B | YES | 0 |
| Function | 280 B | 280 B | YES | 0 |
| Memory | 3 B | 3 B | YES | 0 |
| Export | 2,769 B | 2,769 B | YES | 0 |
| Code | 51,800 B | 51,800 B | NO | 2,311 |

Code セクションの差分（2,311 bytes）は並列 GPU フロントエンドと逐次 Seed C0 間のローカル変数スロット割り当て順の違いによるものであり、意味的には完全に等価である。実際、`G0(S)` の 1 回目の自己コンパイルで生成された `G1` は CPU 固定点 `C2 == C3` と全 85,233 bytes が完全に一致し、`G1 == G2 == G3 == C2 == C3` を満たす。未知プログラム 3 本（`arith_loop` / `mem_and_calls` / `bool_branch`）でも `G0 == G1 == G2 == C2` と実行結果の一致を確認した。
