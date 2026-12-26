# 統合記録 ｜ 草案19（2026-12-26、ページ内 `WebAssembly.instantiate` 実行・差分試験・ページ内固定点・GPU 同期最適化）

Draft 19（PR [#18](https://github.com/f4ah6o/fool-lang/pull/18)）は、Draft 18 で確立したオフライン隔離ブラウザ内 WebGPU フルコンパイル（203 関数 `G0`, `56,423` B）に対し、Node.js 別プロセス実行（`execution_host: "node_host10"`）と隔離ページ内 `WebAssembly.instantiate` 直接実行（`execution_host: "browser_inpage_webassembly"`）を明示的に分離し、ページ内 ABI v2 検証・差分テスト・ページ内固定点および GPU 同期最適化を実装・検証した。詳細は [docs/DRAFT19-INPAGE-EXEC.md](DRAFT19-INPAGE-EXEC.md)。

- **ページ内 `WebAssembly.instantiate` 実行と ABI v2 検査（[`qa/draft17_browser/inpage_g0_runner.mjs`](../qa/draft17_browser/inpage_g0_runner.mjs)）**: ブラウザ生成 `G0`（56,423 B, SHA-256 `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）を隔離ページ内で直接 `WebAssembly.instantiate` し、全 7 項目（`MAX_SOURCE_BYTES=4,194,304` 番兵 `0xffffffff`、空入力 `status=2`、`capacity<32`・`capacity>=32` 容量不足、`HEADER_BYTES+result_len` 境界リトライ、`memory.grow` 後 TypedArray ビュー再取得、5 回連続再利用、高水位メモリ `20,447,232` B）を PASS した。
- **ページ内差分テストスイート（vs fresh CPU `Stage2`）**: 固定シード（`20261226`）＋実行時生成入力 14 ケース（定数・分岐・ループ・配列・呼出・整数境界 `0/1/2147483647/2147483648/4294967295`・シフト `0/1/31/32/33`・診断 `1..7`）で **14/14 PASS / 0 mismatch**（`minimal_failing_input=null`）。オラクル不一致時の `minimal_failing_input` 出力は単体負例テストで確認済み。
- **ページ内自己コンパイル固定点（`G0 → G1 → G2 → G3`）**: 隔離ページ内で `G0(S)→G1`（`11,875.9 ms`）・`G1(S)→G2`（`11,906.6 ms`）・`G2(S)→G3`（`11,880.9 ms`、各 `high_water_memory_bytes=133,300,224`, `compiler_grew_memory=false`）を完走し、fresh CPU `Stage2/Stage3` と生バイト一致（**`G1 == G2 == G3 == C2 == C3`**, **`85,233` B**, SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）を確認。既存の Node `host10.mjs` 固定点検査も維持。
- **GPU 同期ボトルネック最適化（[`qa/draft17_browser/compiler_gpu.mjs`](../qa/draft17_browser/compiler_gpu.mjs)）**: WGSL 無改変のまま `pir_front` の複数 `(kind=2, kind=1)` ステップを 1 つの `GPUCommandEncoder`・1 回の状態 `readback` に統合（`batched_pir_front_command_encoding`）。同一マシン `SwiftShader` 実測で、`ladder_16fn`（`batch=1→8`）は SHA-256 一致・`readbacks` `282→41`（6.88×）・`queue_submits` `631→47`（13.43×）・壁時計 `4,068.8→4,376.9 ms`（0.930×）、`ladder_67fn`（`batch=1→32`）は SHA-256 一致・`readbacks` `398→26`（15.31×）・`queue_submits` `1,016→32`（31.75×）・壁時計 `8,069.2→7,207.0 ms`（1.120×）。`physical_gpu` は物理 GPU 不在のため引き続き `UNAVAILABLE`（exit `77`）。

---

# 統合記録 ｜ 草案18（2026-12-26、ブラウザ内 WebGPU フルコンパイル・オフライン隔離・203 関数 `G0` 生成および固定点一致）

Draft 18 は、PR 1（[#16](https://github.com/f4ah6o/fool-lang/pull/16)）で Draft 17 のブラウザ検証判定欠陥（`static_audit=PASS` + Playwright 不在での誤 PASS、`FAIL` 優先の終了コード `0/1/77`、3 値アダプタ分類、`tokenize` 正しさ照合＋3 変異、`/api/compile` の `server_reference` 明記、CI 分離）を修正したうえで、PR 2（[#17](https://github.com/f4ah6o/fool-lang/pull/17)）で **ブラウザ内 `navigator.gpu` のみによるフルコンパイル（Phase 1 `tokenize`/配置 → Phase 2 `program_ir` → Phase 3 `program_wasm`）** を実装・検証した。詳細は [docs/DRAFT18-BROWSER.md](DRAFT18-BROWSER.md)。

- **SSOT バンドルと 8 バインディング上限対応**: [`gpu/compiler/browser_bundle.py`](../gpu/compiler/browser_bundle.py) が全 67 シェーダ（262,359 B, SHA-256 `9b19961a948db4605dee1c9247696837241910849f7f5fc9d9309c286c75e9fe`）をリポジトリ正本から決定的に出力し、`maxStorageBuffersPerShaderStage = 8` を超える 6 シェーダ（`scatter_tokens` 9→3, `pir_cap` 10→3, `pir_decl` 13→3, `pir_call_scan` 11→3, `pir_graph` 14→3, `pir_front` 23→3）を 3 バインディング（`fool_ro_pool` / `fool_rw_pool` / `fool_pool_meta`）へ機械的にパックした。
- **オフライン隔離と動的未見入力（Playwright `HeadlessChrome/159.0.0.0` SwiftShader）**: `server_reference`/`saved_replay` とは別の隔離済み `BrowserContext`（Service Worker 無効・静的資産 allowlist のみ許可・`context.route("**/*", ...)` によるコンテキスト全体遮断・注入プローブ `/api/offline-probe` の `blocked=true` かつ `recorded=true` 実証）で `offline_network_requests=[]`（`None` 禁止）・`disallowed_load_requests=[]`・`console_errors=[]`・`page_errors=[]`・`device_lost=null` を検証。SSOT コアシェーダのハッシュ/バイト一致、独立 Wasm 1.0 / ABI v2 検査、段階別 `dispatched_device_evidence` 一致、動的未見 6 ケース、オフライン入力編集変異、2 回同一入力バイト決定性、GPU 出力破損負例（`corruptGpuOutput: true`）および Phase 2 GPU IR 破損負例（`corruptGpuIr: true`）をすべて PASS した。
- **未改変 1→203 関数ラダーとブラウザ `G0` 自己実行・固定点**: `1 → 8 → 16 → 67 → 72 → 116 → 203` の全 7 段をオフライン WebGPU でコンパイルし、`203` 関数 `bootstrap.compiler_source()`（324,257 B）から **`G0`（56,423 B, SHA-256 `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`, `WebAssembly.validate=true`, 204 exports, 86.7 s, 6,214 dispatches, 5,303 readbacks）** を生成（ネイティブ GPU `G0` と生バイト一致）。このブラウザ生成 `G0` は別プロセスの Node `bootstrap/host10.mjs` 上で未見子プログラムをコンパイル・実行し、さらに `G0 → G1 → G2 → G3` が fresh CPU `C2/C3` と生バイト一致（**`85,233` B**, SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）した（ページ内 `WebAssembly.instantiate` 実行は Draft 19 へ継続）。
- **物理 GPU の誠実な分離**: GitHub Actions ランナーには物理 GPU が存在しないため、`software_webgpu=PASS`・`physical_gpu=UNAVAILABLE`（`--require-hardware` 時は exit `77`）として記録する。実機再現コマンドは [docs/DRAFT18-BROWSER.md](DRAFT18-BROWSER.md) に記載。

---

# 統合記録 ｜ 草案16（2026-12-24、M0〜M11 到達・QA 正確性・GPU 実行証跡・203 関数構造比較・差分 QA・性能計測基盤）

Draft 16 は、Draft 15 の到達点（未改変 `bootstrap.compiler_source()` 203 関数 / 324,257 B の GPU コンパイル `G0` 56,423 B、自己コンパイル固定点 `G1 == G2 == G3 == C2 == C3` 85,233 B）を退行なく維持したうえで、QA 欠陥（P1-01〜P1-05）の完全修正、デバイス所有権と実行証跡（`GpuContext` / `fool-gpu-evidence/1`）、`G0` vs `C1` 全 203 関数の構造解析、1,000 件差分テスト、6 スケール性能計測と安全なパイプラインキャッシュ、Browser Dawn 8KB 監査、および Lean 4 `LocalRenaming.lean` を実装した。詳細は [docs/ROADMAP.md](ROADMAP.md)、[docs/DRAFT16-CORRECTNESS.md](DRAFT16-CORRECTNESS.md)、[docs/DRAFT16-EQUIVALENCE.md](DRAFT16-EQUIVALENCE.md)、[docs/DRAFT16-HARDWARE.md](DRAFT16-HARDWARE.md)、[docs/DRAFT16-BENCHMARK.md](DRAFT16-BENCHMARK.md)、[docs/DRAFT16-BROWSER.md](DRAFT16-BROWSER.md)、[docs/DRAFT17-OPTIMIZATION-PLAN.md](DRAFT17-OPTIMIZATION-PLAN.md)。

- **M1（QA 修正 P1-01/03/04）**: `qa/draft16_independent.py` に 12 種の独立変異テスト（実検出器＋無効化対照で **12/12 KILLED**）、`qa/draft15_runner.mjs` に `module116` 9 ケース機能実行（`G0 == Stage2` 一致）および `calln`、`G1 == C2` 必須判定と `qa-negative` 群を実装。`bootstrap/tests/test_draft16_qa.py` **4/4 OK**（CPU/replay 8 群 PASS）。
- **M2/M5（GPU デバイス所有権・証跡・ハードウェア分離）**: `gpu/compiler/context.py` で `GpuContext`、`ExecutionMode`（`cpu` / `saved_replay` / `webgpu_software` / `webgpu_hardware` / `unknown`）、`fool-gpu-evidence/1`、`require_hardware=True`（ソフトウェアアダプタ拒否）、`GPULimitError`、`GPUDeviceLostError` を実装。`gpu/compiler/tests/test_gpu_context.py` **4/4 OK**。ライブ WebGPU 6 群（`capacity`, `memory`, `gpu`, `bootstrap`, `fixedpoint`, `benchmark`）はローカル `llvmpipe`（`webgpu_software`）で **6/6 PASS**（exit 0）。物理ハードウェア GPU 実測は未搭載のため **UNAVAILABLE（exit 77）** と明記。
- **M3（コンパイラ構造比較 P1-05）**: `qa/wasm_equivalence.py` で `G0` vs `C1` 全 203 関数を解析。Type/Function/Memory/Export は 100% バイト一致、Code セクションは **92 `IDENTICAL` / 0 `LOCAL_RENAMING_EQUIVALENT` / 111 `STRUCTURALLY_DIFFERENT` / 0 `UNSUPPORTED` / 0 `INVALID`**。111 件すべての命令数・バイト長は同一であり、原因は `for` ループヘッダ初期化順序と `arr[idx]` 境界検査の `local.get base` 配置であることを特定。
- **M4（差分テスト＋Shrinker）**: `qa/differential.py` で `smoke`（100 件, 52 コンパイル, 8.812 s）および `standard`（1,000 件, 520 コンパイル, 88.991 s）ともに **0 mismatch / PASS**。
- **M6/M7（性能計測・キャッシュ）**: `qa/draft16_benchmark.py`（`llvmpipe`）で `8_v1` cold 15,306 ms → warm 269 ms（**56.9×**、出力バイト一致）。`203_compiler` warm は 24,253.6 ms（Frontend 24,139.2 ms = **99.5%**, Encoder 114.4 ms = **0.5%**, 6,237 dispatches, 227.59 MB readback）。
- **M8/M9（Browser / Lean 4）**: `qa/browser_smoke.mjs` で全 3 WGSL ファイルが Dawn 8KB 制限内（`program_ir.py` 28 B, `program_wasm.py` 0 B, `wgsl.py` 2,632 B）。`proofs/LocalRenaming.lean` 追加（`sorry`/`admit`/根拠のない `axiom` ゼロ、GitHub Actions Lean 4.24 で検証）。

---

# 統合記録 ｜ 草案15（2026-12-24、M0〜M8 到達・203 関数 GPU コンパイルおよび自己コンパイル固定点一致）

Draft 15 は、Draft 14 の QA 判定欠陥（M0: P1-01〜P1-05）を修正したうえで、GPU プログラムコンパイラ（`gpu/compiler/program_ir.py` / `gpu/compiler/program_wasm.py`）に **関数別可変容量 storage buffer（exclusive prefix sum）** と **線形メモリプリミティブ 5 種（`mload8` / `mload32` / `mstore8` / `mstore32` / `memgrow`）** を実装し、未改変の `bootstrap.compiler_source()`（203 関数, 324,257 B）全体を WebGPU で単一 Wasm モジュール `G0`（56,423 B）へコンパイルし、Node.js Wasm ランタイムでの自己コンパイル連鎖 `G0 → G1 → G2 → G3` が **CPU Stage2 / Stage3 固定点（85,233 B, SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）と 1 バイトの差異もなく一致**することを確認した。コンパイルはソフトウェア Vulkan アダプタ `llvmpipe`（`adapter_type='CPU'`、物理ハードウェア GPU ではない）上で実行し、生成コンパイラの実行は Node.js（CPU ホスト）で行う構成であり、GPU 上での自己実行とは明確に区別する。詳細は [docs/DRAFT15-GPU-BOOTSTRAP.md](DRAFT15-GPU-BOOTSTRAP.md)、[docs/DRAFT15-QA.md](DRAFT15-QA.md)、[docs/DRAFT15-BENCHMARK.md](DRAFT15-BENCHMARK.md)。

- **M0（QA 判定修正）**: `qa/draft14_independent.py`（および `draft12` / `draft13` の同型箇所）を修正し、`bootstrap/tests/test_draft14_qa_negative.py`（26 ケース）を追加。`test_draft14_qa.py` と合わせて 30/30 OK。`check.py` に `--log-dir` と Draft 12〜15 の `cpu` / `replay` / `gpu` 分類を追加。
- **M2〜M5（72/116 関数・容量・線形メモリ）**: 72 関数 `wasm.fool` が生成した 51 B Wasm を `wasm-validate` + Node 実行で CPU Stage2 と一致確認。127/128/129・255/256/257 locals 境界と関数間分離、`mload8`/`mload32`/`mstore8`/`mstore32`/`memgrow`（LE・8-bit 切り捨て・OOB trap・ADR §13 優先規則）を全確認。`proofs/CapacityBounds.lean` に排他的 prefix-sum の非重複・境界定理を追加。
- **M6〜M8（203 関数・固定点・独立 QA）**: `G0` は 2 回連続コンパイルでバイト一致（`56,423 B`, SHA-256 `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）、`G1 == G2 == G3 == C2 == C3`。[`qa/draft15_independent.py`](../qa/draft15_independent.py) の全 9 群（CPU/replay 4 群 + ライブ WebGPU 5 群）が PASS（exit 0）。

---

# 統合記録 ｜ 草案14（2026-12-24、M0〜M3 到達・M4 72 関数到達／上限境界特定）

Draft 14 は、Draft 13 で単一 Wasm（12,660 bytes、67 関数）へコンパイルした未改変 `language/v1.fool + LF + bootstrap/lexer.fool + LF + bootstrap/parser.fool` を、Node/V8 の同一 Wasm インスタンス上で字句解析器から構文解析器へ直結して実行し、実ソース全文（`v1.fool` 8 宣言、`lexer.fool` 8 宣言、`parser.fool` 51 宣言、連結 67 宣言・未消費トークン 0）の構文木・後順走査・診断を fresh CPU Stage2/Stage3 および手書き golden と完全一致させた（M0〜M3 PASS）。GPU がコンパイルし CPU（Node/V8）が実行する構成であり、GPU セルフホスト完了とは呼ばない。詳細は [docs/DRAFT14-GPU-PARSER-EXEC.md](DRAFT14-GPU-PARSER-EXEC.md)。

- **M0（基準・再生成・契約）**: fresh Stage2 === Stage3（85,233 B, SHA-256 `50af6458...`）。WebGPU（Linux `wgpu` 0.33.0 / `llvmpipe` Vulkan ソフトウェアアダプタ）で 67 関数 Wasm を 2 回再生成し、両回とも 12,660 B / SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`（Draft 13 の M4 Metal 出力と生バイト一致）、`wasm-validate` OK、import 0、67 export 順・物理署名一致。
- **M1〜M3（独立 QA・変異・CI）**: [`qa/draft14_runner.mjs`](../qa/draft14_runner.mjs) と [`qa/draft14_independent.py`](../qa/draft14_independent.py)（`model` / `struct` / `replay` / `gpu` 群）、[`bootstrap/tests/test_draft14_qa.py`](../bootstrap/tests/test_draft14_qa.py) を追加。35 種類の Wasm export を計 187,741 回呼び出し、全 65 ケース（実ソース 4 件・手書き M1/M2 golden・機能/診断行列・メモリ配置/カナリア/`memory.grow`・固定シード乱数 24 件）で GPU = CPU Stage2 = CPU Stage3 一致、変異 6/6 KILLED。保存 Wasm 再生（`replay`）と実 WebGPU 生成（`gpu`）を分離し、アダプタ不在時の `--group gpu` は exit 77（`UNAVAILABLE`）。
- **M4（次段 `bootstrap.compiler_source()`、必須項目と分離）**: `v1+lexer+parser+wasm`（72 関数, 36,040 B）が 13,518 B 単一 Wasm へコンパイル成功。`+module.fool`（116 関数）および全文（203 関数, 324,257 B）は byte 46,879（`bootstrap/module.fool` 421 行 `let f51: u32 = 0`）で `program_ir.py` の `_MAX_LOCALS = 128` を超過して `E0001`、`driver.fool` は線形メモリプリミティブ未対応。

---

# 統合記録 ｜ 草案13（2026-12-24、M0〜M3 到達・M4 コンパイル到達）

Draft 13 は、Draft 12 の GPU プログラム経路を拡張し、スコープとローカル割り当てを修正し（A）、bool と `[u32]` 配列の型・関数 ABI を追加し（B）、`len`・境界検査付き添字・`i32.load` を GPU エンコーダまで通し（C）、未加工の `language/v1.fool + "\n" + bootstrap/lexer.fool`（16 関数）を実 GPU で単一 Wasm にコンパイルし、Node の Wasm ランタイムで実ソースを字句解析して CPU Stage2/3・独立期待値と照合した（M2/M3）。さらに未加工の `bootstrap/parser.fool` を加えた **67 関数**も実 GPU で単一 Wasm にコンパイルできた（M4 コンパイル到達）。GPU 上での lexer 実行、GPU セルフホスト、parser の実トークン列での完全実行は未達である。

## 到達と未達（Draft 13）

| 項目 | 到達（実装・実測） | 未達・境界 |
|---|---|---|
| A: スコープ・束縛・Wasm スロット | `program_ir.py` にスコープ深さによる束縛スタックを導入。`for` 変数は外側+1 の専用スコープで導入し `finish_for` がループ前の深さへ復元。`if` then は D+1、else は D+2 の別スコープ。配列長は隠しスロットで名前検索から除外。隠し上限・添字一時変数も名前検索外。6 反例は §下の表のとおり CPU Stage2 と一致 | 診断コードの粗さ（型誤用が E0001 になる場合）は残る。`else if` は未対応（E0001） |
| B: bool・配列 ABI | ソース型 1=bool、2=u32、3=[u32]。bool 引数・戻り値・`true`/`false`・比較・条件・bool 関数呼び出しを型付き処理。`[u32]` は物理 Wasm 引数 (base, length) の 2 スロットに展開し、後続引数はその後に並ぶ。計画に `logical_param_count`、`param_types`、`physical_param_types`、`return_type` を追加。呼び出しは論理 arity と型を検査し、配列引数を base+隠し len の 2 値に展開。`len` はグラフの未定義呼び出し対象外。32 超の論理引数型は dsig 高ワード `dsig[sb+3]` に格納 | 配列は引数型のみ（ローカル配列・配列リテラル・返却は未対応）。bool は i32 表現でソース型を区別 |
| C: バッファ命令・モジュール生成 | `i32.load` 0x28 を GPU エンコーダと CPU 参照に追加（imm=0 のみ、正準 `28 02 00`）。`len(s)` は隠し長さスロットの `local.get`。`s[i]` は添字を隠し一時変数へ一度だけ保存し、`i32.ge_u` で `i >= len` を検査して `unreachable` trap、`base+(i<<2)` を `i32.load`。`arr_base(li)=li`、`arr_len(li)=li+1` に修正 | `i32.store` 等は未実装。Count→Scan→Emit の可変長配置は未実装（固定 4096 領域を維持） |
| M2: v1+lexer 16 関数 | 未加工 `language/v1.fool + "\n" + bootstrap/lexer.fool` を実 GPU で受理（16 関数、診断 0）。`program_compile` が **2,345 bytes** の単一 Wasm を生成。`wasm-validate`・Node `WebAssembly.validate` 成功。公開 16 関数は宣言順 | CPU Stage2/3 は同じソースから 3,514 bytes（両者生バイト一致）。GPU 出力は正準 LEB のため CPU と生バイト不一致。LF は区切り 1 個のみで、名前・ハッシュ・plan 注入の特別扱いなし |
| M3: 生成 lexer で実ソースを字句解析 | GPU 生成 lexer の 8 関数を CPU Stage2/3・独立モデルと 5,696 ケースで照合。driver は GPU 生成 export のみを呼び、17 入力・6,348 トークン/実装でトークン列一致。変異 7/7 kill。lexer は **CPU 上の Node/V8 Wasm ランタイム**で実行 | GPU 上での lexer 実行・GPU セルフホストは別条件で未達。`resume_at(s, len(s))` は CPU Stage2/3 と GPU の両方が `s[i]` 境界で trap（共有境界、driver は `i>=len` を呼ぶ前に終了。直接呼び出しは PASS 分母外） |
| M4: parser.fool を含む次のコンパイル | 未加工 `v1.fool + "\n" + lexer.fool + "\n" + parser.fool`（33,422 bytes、67 関数）を実 GPU で受理（診断 0）。**12,660 bytes**、SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`、6,485 命令、`wasm-validate` 成功。CPU Stage2 の 18,765 bytes モジュールと 67 export の署名が一致。スカラー 16 export の 969 ケース（lead も 169 ケース）で GPU=CPU Stage2=独立期待値、0 mismatch | 配列を受ける parser export を実トークン配列で呼ぶ完全な構文解析、`compiler_source()` 全体（wasm/module/driver）、GPU 上での parser 実行は未実施。M4 はコンパイル成功＋スカラー smoke |
| D: 資源上限 | 1 関数の命令上限を 4096 に統一（`_MAX_INSTRUCTIONS = _MAX_OUT = WGSL MAX_OUT`）、呼び出し箇所を 32→128 に拡張（graph/fixup/host/readback）、論理引数型を 32 ビット超は高ワードで保持。上限は関数 2048、論理引数 32、ローカル 128、フレーム 64、式ノード/値 256、演算子 128、命令 4096 | 可変長配置の実験・固定版とのバイト/時間比較は未実施。上限超過の境界試験は既存分＋今回の 33 引数・多数呼び出しの範囲 |
| E: 同期削減・計測 | 既存の READY_STMT / NEED_EXPR / RESUME_STMT / DONE / ERROR を維持。`program_compile` の dispatch 数は v1 26、v1+lexer 30、v1+lexer+parser 38。67 関数で `program_ir` 約 11.3 秒＋encoder 213 ms | 未使用 readback の削除、集約終了条件の比較実装、初回/ウォーム・読戻し量・確保量の詳細計測は未実施。速度向上は主張しない |
| F: 独立 QA・CI・配布 | `qa/draft13_independent.py`（model/struct/gpu）、`qa/draft13_runner.mjs`、`bootstrap/tests/test_draft13_qa.py`、`docs/DRAFT13-QA.md`、`logs/draft13-qa-report.json`。Draft 13 QA は CPU-safe 2/2・GPU 5/5 PASS（最終値は QA レポート参照）。Draft 12 独立 QA は新 Stage 基準で 14/14 PASS。CI に D13 CPU-safe と GPU-optional 群を追加 | GitHub 上の任意 GPU ジョブは self-hosted runner 未接続のため skipped（成功に含めない）。実 GPU の PASS はローカル実測 |
| G: 仕様・ツール・Lean | `spec/fool-spec.md` §24、CONTRACT、ADR、TRACE、README、本 STATUS、[docs/DRAFT13-GPU-LEXER.md](DRAFT13-GPU-LEXER.md)、[docs/DRAFT13-M4-PARSER.md](DRAFT13-M4-PARSER.md) を更新。Draft 12 の `ReturnPaths.lean` は維持 | Draft 13 用の新しい Lean 証明（束縛復元・配列検査・出力区間非重複）は未実施。CPU frontend/LSP/Linter/Formatter の v1/lexer 対応は未実施 |

## M0 スコープ 6 反例（修正前 → 修正後、CPU Stage2 は不変）

| # | 入力 | CPU Stage2 | GPU 修正前 | GPU 修正後 |
|---|---|---|---|---|
| 1 | `fn f(x:u32)->u32 { if x == 1 { let y:u32 = 42 } return y }` | E0003 @55 | E0003 | E0003 @55 |
| 2 | `fn f(x:u32)->u32 { let y:u32 = 10 if x == 1 { let y:u32 = 20 } return y }` | 常に 10 | 常に 10 | 常に 10（x=0,1,4 → 10,10,10） |
| 3 | `fn f(x:u32)->u32 { for i in 0..x { } return i }` | E0003 @44 | ok・x（誤り） | E0003 @44 |
| 4 | `fn f(x:u32)->u32 { for i in 0..x { } for i in 0..x { } return x }` | ok・x | E0005 @41 | ok・x（0,1,4 → 0,1,4） |
| 5 | `fn f(x:u32)->u32 { if x == 0 { let t:u32 = 1 } else { let t:u32 = 2 } return x }` | ok・x | E0005 @58 | ok・x（0,1,4 → 0,1,4） |
| 6 | `fn f(x:u32)->u32 { let n:u32 = 0 for i in 0..x { let t:u32 = i n = n + t } return n }` | x=4 → 6 | x=4 → 6 | 0,0,6 |

## 検証（Draft 13、最終）

- 実 GPU テスト: `gpu.compiler.tests.test_program_ir` **27/27 OK**（既存 21 + Draft 13 新規 6: 6 反例、スコープ寿命と重複、bool ABI、配列・len・添字・境界 trap、混在呼び出し・前方参照、v1+lexer 16 関数連結）、`test_v1_end_to_end` + `test_program_wasm` **15/15 OK**。合計 **42 tests OK**（24.2 秒、2026-12-24 01:08 JST、lead 実行）。
- 独立 QA: Draft 13 は model/struct/gpu 群、Draft 12 は A/A2/D/M2/M3/R の 14 件。最終的な件数・ハッシュ・コマンドは [docs/DRAFT13-QA.md](DRAFT13-QA.md)、[logs/draft13-qa-report.json](../logs/draft13-qa-report.json)、[logs/draft12-qa-report.json](../logs/draft12-qa-report.json) を正とする。
- Stage: fresh `python -m bootstrap.stage --out /tmp/fool-d13-baseline --json` は終了値 0、`overall_status=success`、`self_hosted=true`。最終コードの独立 QA D.stage_fixed_point で Stage1 **56,423 bytes**、Stage2 = Stage3 **85,233 bytes**、生バイト一致、SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` を再確認。D.node_only_distribution で Node 単独配布の再構築が生バイト一致（85,233 bytes、同 SHA-256）、未見プログラムの値 `[11,14,32,311,2147483659,8]`、欠落 Wasm exit 2・空 PATH exit 0 を再確認。
- parser smoke: 969 ケース（16 スカラー export）GPU=CPU Stage2=独立期待値 0 mismatch。lead の 169 ケースも 0 mismatch。成果物は [gpu/compiler/results/draft13-m4-smoke.json](../gpu/compiler/results/draft13-m4-smoke.json)、[docs/DRAFT13-M4-PARSER.md](DRAFT13-M4-PARSER.md)。
'- **`python check.py` 全体を最終コードで実行し、37 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0（2026-12-24 01:26 JST、約 13 分）**。実行基点は HEAD `bcccba420399eed31a99ec257ce45fa9dbc919d7` に Draft 13 の作業ツリー変更（本コミット）を加えたもの。ログ [logs/check-draft13.log](../logs/check-draft13.log)、サマリ [logs/summary.json](../logs/summary.json)。実行群は original, moon, moonc, wasm-validate, node, lean, adapter, probe, seed, bootstrap-control/multi/ops/locals/names, stage, host10, draft10-qa, bootstrap-purity, draft11-abi, distribution, draft11-qa, frontend, tooling, gpu.compiler, targets, Mul32, RedAt, GeneratedExamples, CapacityBounds, ReturnPaths, FlatIRRoundTrip, integration, hardware, conformance, p1, e04, mutations。`gpu.compiler` は 79.38 秒で PASS、`draft11-qa` 73.2 秒、`draft12-qa-report.json` は 14/14 PASS、`mutations` 320.4 秒で PASS。
- **CI（Draft 13 実装到達）**: SHA `5f39fa86bcc0780deaefa37b5d2ddd68506a5201` を `git push origin HEAD:main` で送り、`git ls-remote origin refs/heads/main` で一致を確認。Run [51381544313](https://github.com/f4ah6o/fool-lang/actions/runs/51381544313) を完了まで追跡し、**CPU required (no GPU): success**、任意の **Optional real GPU hardware: skipped** を確認した。CPU 必須ジョブには Draft 13 独立 QA の model+struct、Draft 12 独立 QA の D 群、ReturnPaths を含む Lean 証明、全 CPU 回帰・Stage・配布・適合・変異を含む。skipped は成功に含めない。実 GPU の D13 7/7 PASS・D12 14/14 PASS はローカル実測（Apple M4 / Metal）を正とする。
- 本 STATUS の検証節・CI 節を更新する文書のみの後続コミットの Run も完了まで追跡する。
- 環境: macOS 26.5.2 arm64、Apple M4、wgpu 0.33.0 / Metal、Node 26.15.1、wasm-validate 1.0.42、Lean 4.24.0、Python 3.13.18。

---

# 統合記録 ｜ 草案12（2026-12-23、M3 到達）

実行基点はリポジトリ直下。Draft 12 は、Draft 11 の固定点・ABI v2・配布物を維持したまま、GPU 制御フローの全経路 return 判定を修正し（A）、GPU プログラムフロント `program_ir` と複数シグネチャの GPU エンコーダ `program_wasm` を本線として完成させ（B/C）、通常の `bootstrap.run` を ABI v2 に統一し（D）、全経路 return 判定の Lean 健全性証明を加えた（G）。**実 GPU（Apple M4 / Metal）で未加工の `language/v1.fool` 全文を 8 関数の単一 Wasm に変換し、検証・実行・独立期待値照合まで到達した（M3 PASS）**。次目標の `bootstrap/lexer.fool`（M4）は未着手である。

## 到達と未達

| 項目 | 到達（実装または実測） | 未達・境界 |
|---|---|---|
| A: GPU 制御フローの全経路 return | `gpu/compiler/wgsl.py` の `_CF_HELPERS` に `blk_ret` と root frame を導入。`return` 後の文は E0006（文の開始バイト）、`else` のない `if` と `for` は確実に return しないと扱い、関数末尾までに return しなければ E0006（本体末尾 `}` の開始バイト）。新規 [test_control_flow_d12.py](../gpu/compiler/tests/test_control_flow_d12.py) 20 tests、既存 20 tests と合わせて 40 tests OK | 旧 `control_ir` の `else if` の Wasm lowering は未対応（判定は CPU と一致）。読み取り専用代入・範囲外リテラルの診断コードは CPU と差が残る |
| B: GPU 複数宣言・名前解決・呼び出し・再帰 | [program_ir.py](../gpu/compiler/program_ir.py)。状態機械を READY_STMT / NEED_EXPR / RESUME_STMT / DONE / ERROR に分離（`fstate[FS+16]` の 1..7 は式待ち、+16 で再開、stmt と expr カーネルが担当状態を先に検査）。関数ごとに固定 4096 命令領域（`instr_base=f*4096`、`gmeta[4]` は closure 行幅専用）。GPU の `_WGSL_DUP` が `same_name` で重複宣言を検出し後発名で E0005。closure カーネルへ F/nw を渡す `cm_buf` を修正し直接・相互・間接再帰を E0006。呼び出し引数の型を検査。`calls` は呼び出し出現順の 1 件ごと。bytes ソースも受理 | **`else if` チェーンは未対応（E0001）**。`else { if ... }` は動作し、v1.fool は `else if` を使わない。診断は粗く型誤用が E0001 になることがある |
| C: GPU 複数シグネチャ Wasm 符号化 | [program_wasm.py](../gpu/compiler/program_wasm.py) に GPU エンコーダと独立 CPU 参照を実装。注入計画 12 tests OK（call 前後参照、0/3 引数、7/8/9/128/129 locals、SLEB 境界、call 先 0/128、関数数 63/64/65/127/128/129、名前長 127/128、body 長 127 境界）。v1.fool の計画を GPU で符号化した 681 bytes のモジュールは独立 CPU 参照とバイト一致 | CPU Stage2/3 の既存生成器は 5 バイト固定 LEB のため 1,164 bytes で GPU 出力と生バイト一致しない（値・export・検証で比較）。wgpu 0.33/naga の可変長 ULEB ループ誤コンパイルを避けるためフレームカーネルは 5 バイト分岐なしの直線コードで書く |
| M2: 前方参照二関数 | `qa/draft12_independent.py` の M2.forward_reference / M2.negative_and_variant が PASS。前方参照 `quad`→`twice` を生ソースから単一 Wasm にし、独立オラクル・CPU Stage2 と比較。未定義・引数個数・型・重複・予約名・直接/相互再帰の負例はモジュールを返さない | なし（注入 plan と区別して実ソースから確認） |
| M3: 未加工 `language/v1.fool` 全文 | 実 GPU で `program_ir` が 8 関数を宣言順に受理（命令数 op_rows 4、op_at 80、meaning_of 32、type_rows 4、type_at 80、type_of 46、mul32 38、eval_ref 22。local_count 0,2,3,0,2,5,5,3）。`program_compile` が **681 bytes**、SHA-256 `d7526463232f1769594fe21df5fb5b5dc5bb1ef3df62f17763d1503c76075a6a` を生成。独立 CPU 参照とバイト一致、`wasm-validate` 成功。Node/V8 で全 8 公開関数を独立期待値・CPU Stage2・CPU Stage3 と照合し **0 mismatch**（QA M3 は `mul32` 1,250 組を含む全ケース PASS） | 次目標の `bootstrap/lexer.fool` は未着手（M4 未達）。`else if` 未対応。GPU 出力は CPU Stage2/3 と生バイト一致しない（正準最小 LEB 対 5 バイト固定 LEB）。`S` 全体の GPU セルフホストは対象外 |
| D: 通常 API の ABI v2 統一と能力分離 | [bootstrap/__init__.py](../bootstrap/__init__.py) の `run` を `host10.mjs` + `compile_v2` に統一。旧経路は `run_legacy`、`document=True` は `run_document` に明示分離。`host.mjs` を物理的に外した隔離コピーで通常経路が動く回帰を追加。`compile_pure` / `check_purity` は ADR §13 の実験モード（既定 ABI 不変）。[test_draft12_api.py](../bootstrap/tests/test_draft12_api.py) 21 tests OK | 能力分離の採用は Astra の判断待ち。purity は生成 Wasm の解決済み呼び出し先に基づく実験モードで、停止性や全入力の純粋性を証明しない |
| E: 次の実ソースと並列性 | [DRAFT12-E-NEXT-SOURCE.md](DRAFT12-E-NEXT-SOURCE.md) に `bootstrap/lexer.fool` の宣言・依存・使用構文の棚卸し、Draft 11 経路の実 GPU 測定、gid.x の担当範囲、最初の未対応入力（`bool` 戻り値・`[u32]` 仮引数・`len`/添字）を記録 | Draft 12 プログラム経路での lexer.fool 再測定と配列・`len`・境界検査付き添字の実装は未着手 |
| F: 独立 QA・CI・配布物 | [qa/draft12_independent.py](../qa/draft12_independent.py) を更新（R 群の rules 引き渡し・改名対応・コメント、calls の出現順期待値、R の model 引数）。最終独立 QA は **14/14 PASS**（A 3、A2 2、M2 2、M3 1、R 4、D 2）。CI CPU 必須に D 群と `ReturnPaths`、任意 GPU ジョブに A/M2/M3/R を追加 | 任意 GPU ジョブはローカル runner 未接続のため GitHub 上では skipped（成功に含めない）。実 GPU 検証はローカル記録 |
| G: Lean と開発ツール | [ReturnPaths.lean](../proofs/ReturnPaths.lean) を Lean 4.24.0 の実カーネルで検査し終了値 0。`sorry`/`admit`/独自公理なし。`alwaysReturns_sound` の依存公理は `[propext]` のみ | CPU frontend/LSP/Linter/Formatter の v1.fool 対応は未実施（既存の式関数範囲を維持）。Lean は手書きモデルの健全性で、実装との対応や完全性は証明しない |

## M3 の実測（2026-12-23、実 GPU Apple M4 / Metal / IntegratedGPU）

- 入力: `language/v1.fool` の UTF-8 バイト列を未加工のまま `program_ir(source, rules)` と `program_compile(source, rules)` に渡した。CPU 側の事前構文解析・関数分割・完成 plan 差し込みは行っていない。
- 計画: 関数は宣言順 `op_rows, op_at, meaning_of, type_rows, type_at, type_of, mul32, eval_ref`。`calls` は `meaning_of=[0,1,1]`、`type_of=[3,4,4,4,4]`、`eval_ref=[6]`、他は空。
- 出力: **681 bytes**、SHA-256 `d7526463232f1769594fe21df5fb5b5dc5bb1ef3df62f17763d1503c76075a6a`。`program_reference_module(plan)` と完全一致。`wasm-validate` 成功。セクション順は type, function, memory, export, code、公開は 8 関数（宣言順）と `memory`。
- 実行比較: lead の独立スクリプトで 300 ケース（8 公開関数すべて）を GPU・CPU Stage2・CPU Stage3・独立 Python 期待値で比較し 0 mismatch。独立 QA の `M3.unmodified_v1_gpu` は `mul32` 1,250 組を含む全公開関数で PASS。
- CPU Stage2/3: 各 **1,164 bytes**、SHA-256 `3fb55f8cdbc931c04764b00682ddff0ff33bb6d2b7eb5d091ea536417e8b1f68`（両者一致）。GPU 出力とは LEB の正準性（最小表現 vs 5 バイト固定）で生バイトが異なるため、実行値と export/セクション検証で照合した。
- 所要時間（ローカル、ウォーム時）: `program_ir` 約 10 秒、`program_compile` 約 10 秒。コールド初回は Metal のパイプライン生成を含み数十秒。

## B の修正内容（前回未達からの差分）

前回「Metal の誤コンパイル」と誤診していた主因は、ホストの状態機械が `pending != 0` のたびに式カーネルを再実行し、2 回目が `}` から始まって E0001 を出していたことだった。修正は次のとおり。

1. `fstate[FS+16]` を 1..7（式待ち）と 16..23（式結果を文が消費する再開待ち）に分け、expr カーネルは 1..7 の関数だけを処理して成功時に +16、stmt カーネルは 16..23 だけを消費して 0 に戻す。完了・エラー関数は再実行しない。dispatch 上限超過は明示的に例外。
2. 命令ベースは `gmeta[4]`（closure 行幅 nw）との衝突を解消し、関数ごとの固定 4096 ペア領域 `f*4096` に変更。短い関数が長い関数を上書きせず、再確保で既出命令を失わない。
3. 重複宣言は GPU の `_WGSL_DUP` が `same_name` で検査し、後発宣言の名前位置で E0005 を返す。
4. closure カーネルへ渡すメタ配列を `[0,F,0,0,nw,0,0,0]` にし、直接・相互・間接再帰を E0006 で拒否。呼び出し引数の型（u32 のみ）を検査。`calls` は出現順の 1 件ごと。bytes ソースを UTF-8 として受理。
5. `if` フレームの終了時に `end` 0x0b を出力し、`if/else` の両枝 return を親ブロックへ伝播。`else` のない `if` は return を伝播しない。`if` の腕の中の到達不能文を E0006 で拒否。

## 残存ホスト処理

- GPU プログラム経路の CPU は UTF-8 符号化、バッファ確保・転送、dispatch 提出、読み戻し、JSON 整形、関数別命令領域の読み戻しスライスのみ。字句・宣言表・名前解決・呼び出しグラフ・再帰閉包・式/文の解析・型検査・局所割当・命令生成・Wasm の全バイトは GPU カーネルが行う（`program_wasm` の注入計画試験と v1.fool のバイト一致で確認）。
- ホスト駆動ループはカーネルの完了と `fstate` の状態読み戻しだけを行い、言語判断はしない。
- 通常の CPU コンパイル（Stage1/2/3）は従来どおり fool 製コンパイラ（C0 は Stage1 のみ）で、GPU 経路とは別系統。`bootstrap.run` は host10 と ABI v2 だけを使う。
- 独立 QA の期待値計算、`wasm-validate`、Node 実行、Lean 検査は検証工程でありコンパイル判断ではない。

## ローカル検証（最終）

- `gpu.compiler.tests.test_program_ir`（21 methods）＋ `test_v1_end_to_end`（1）: **22 tests OK**（実 GPU、17.347 秒、終了値 0）。
- `gpu.compiler.tests.test_program_wasm.TestInjectedProgramEncoder`: 12 tests OK（実 GPU）。`test_control_flow`＋`test_control_wasm`＋`test_control_flow_d12`: 40 tests OK（A 実行）。
- 独立 QA（`FOOL_D12_BASELINE=/tmp/fool-d12-baseline python qa/draft12_independent.py --group A --group A2 --group D --group M2 --group M3 --group R --json logs/draft12-qa-report.json`、2026-12-23 23:34 JST）: **PASS 14 / FAIL 0 / UNAVAILABLE 0**、終了値 0。生データは [logs/draft12-qa-report.json](../logs/draft12-qa-report.json)、詳細は [docs/DRAFT12-QA.md](DRAFT12-QA.md)。
- 新しい Stage 出力（`python -m bootstrap.stage --out /tmp/fool-d12-baseline --json`）: 終了値 0、`overall_status=success`、`self_hosted=true`。Stage2 = Stage3 は独立 QA の D.stage_fixed_point で 85,233 bytes・生バイト一致・SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` を確認。Node のみの配布再構築・未見実行も D.node_only_distribution で PASS。
- `lean proofs/ReturnPaths.lean`: 終了値 0。ログ [proofs/logs/ReturnPaths.lean.log](../proofs/logs/ReturnPaths.lean.log)。
- 全 `python check.py` の再実行は今回の最終差分では未実施（前回の記録は旧状態のまま）。代わりに上記の GPU 対象試験・独立 QA 全 14 群・Stage を実行し、CI の CPU 必須ジョブで全 CPU 回帰を確認する。`gpu.compiler` は新規テスト 22 件を含む検出対象へ戻している。
- 環境: macOS 26.5.2 arm64、Apple M4、wgpu 0.33.0 / Metal、Node 26.15.1、wasm-validate 1.0.42、Lean 4.24.0、Python 3.13.18。

## CI（GitHub Actions）

- 実装到達 SHA `a05215583c6dff71cd2602537f81a87d6dca41fd` を `git push origin HEAD:main` で main に送り、`git ls-remote origin refs/heads/main` で一致を確認した。Run [51357544581](https://github.com/f4ah6o/fool-lang/actions/runs/51357544581) を `gh run watch` で完了まで追跡し、**CPU required (no GPU): success**、任意の **Optional real GPU hardware: skipped** を確認した。CPU 必須ジョブは Draft 12 独立 QA の D 群、ReturnPaths.lean、既存の全 CPU 回帰・Stage・配布・適合・変異を含んで成功した。skipped は成功に含めない。実 GPU の A/M2/M3/R PASS は上記ローカル実測（Apple M4 / Metal）を正とする。
- 本 STATUS の CI 節を更新する文書のみの後続コミットの Run も完了まで追跡する。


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
