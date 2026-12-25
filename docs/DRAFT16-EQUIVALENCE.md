# Draft 16: Compiler Structural Equivalence (`G0` vs `C1`)

本書は、M3（P1-05）として実装した独立 Wasm 1.0 パーサ・正規化比較器 `qa/wasm_equivalence.py` により、GPU コンパイラ出力 `G0` と CPU Stage1 コンパイラ出力 `C1`（いずれも未加工 `bootstrap.compiler_source()`, 203 関数, 324,257 B から生成）の全 203 関数を構造解析した結果を記録する。

---

## 1. 比較対象バイナリ

| 対象 | 生成主体 | バイト数 | SHA-256 |
|---|---|---:|---|
| `G0` | GPU コンパイラ（`program_ir.py` + `program_wasm.py`, `llvmpipe`） | 56,423 B | `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e` |
| `C1` | CPU Seed コンパイラ（MoonBit `C0` → `stage1.wasm`） | 56,423 B | `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c` |

両バイナリは **総バイト数が完全に同一（56,423 B）** でありながら SHA-256 が異なる。Draft 15 時点では「ローカル変数番号付けの違いによる差異ではないか」という推測にとどまっていたが、Draft 16 の実測解析により正確な原因を特定した。

---

## 2. セクション別比較結果

| セクション | `G0` サイズ | `C1` サイズ | バイト一致 |
|---|---:|---:|---|
| Section Order | `[1, 3, 5, 7, 10]` | `[1, 3, 5, 7, 10]` | **一致** |
| Type (id=1) | 1,548 B | 1,548 B | **100% 一致** |
| Function (id=3) | 280 B | 280 B | **100% 一致** |
| Memory (id=5) | 3 B | 3 B | **100% 一致** |
| Export (id=7) | 2,769 B | 2,769 B | **100% 一致** |
| Code (id=10) | 51,800 B | 51,800 B | 関数単位で差異あり（サイズ同一） |

---

## 3. 203 関数の分類結果（`qa/wasm_equivalence.py`）

`qa/wasm_equivalence.py` は各関数を Wasm 1.0 命令列にデコードし、パラメータ固定の正準全単射ローカル変数リネーミングを適用したうえで 5 分類する。

| 分類 | 関数数 | 割合 |
|---|---:|---:|
| `IDENTICAL` | **92** | 45.3% |
| `LOCAL_RENAMING_EQUIVALENT` | **0** | 0.0% |
| `STRUCTURALLY_DIFFERENT` | **111** | 54.7% |
| `UNSUPPORTED` | **0** | 0.0% |
| `INVALID` | **0** | 0.0% |
| **合計** | **203** | **100.0%** |

全 111 件の `STRUCTURALLY_DIFFERENT` 関数はいずれも **命令数および関数本体バイト長が `G0` と `C1` で完全に一致** していた。

---

## 4. 111 関数の差異の根本原因（実測による特定）

Draft 15 の推測（単なるローカル変数リネーミング差）とは異なり、実際の差異は以下の **2 種類の命令順序 lowering パターン** によるものであることをデコード済み命令列から確認した。

### パターン A: `for i in lo..hi` ヘッダの初期化順序

- **`G0`（GPU コンパイラ）**: `<lo>; local.set i; <hi>; local.set bound`
- **`C1`（CPU `C0`）**: `<lo>; <hi>; local.set bound; local.set i`
- 実例: `[2] meaning_of`（両者とも 32 命令・同一バイト長）

### パターン B: `arr[idx]` 境界検査における `local.get base` の配置位置

- **`G0`（GPU コンパイラ）**: 境界検査（`if unreachable end`）の **前** に `local.get base` をスタックへ積む
- **`C1`（CPU `C0`）**: 境界検査（`if unreachable end`）の **後** に `local.get base` をスタックへ積む
- 実例: `[11] resume_at`（両者とも 114 命令・同一バイト長）

---

## 5. 意味的同等性の位置づけと判定フィールドの分離

- `G0` と `C1` はともに未加工 `compiler_source()` をコンパイルして **完全に同一の `G1 == C2`（85,233 B, SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）** を生成し、さらに `module116`（9 ケース）および構造化差分テスト 1,000 件で 0 mismatch を達成している。
- 一方で、上記パターン A・B の機械的な意味保存証明は Draft 16 では未実装であり、`LOCAL_RENAMING_EQUIVALENT`（改名同値）へ強引に丸めることはせず `STRUCTURALLY_DIFFERENT` として誠実に報告する。これら 2 パターンの Lean 4 意味保存証明は Draft 20 の対象としてロードマップ（`docs/ROADMAP.md`）へ位置づけた。
- `qa/wasm_equivalence.py` および `qa/draft16_independent.py`（`group_equivalence`）では、以下の 3 概念を独立したフィールドとして分離している：
  - `structural_comparison_complete`: 両モジュールの関数数が一致し、`UNSUPPORTED == 0` かつ `INVALID == 0` で全関数の構造比較が完了したこと。
  - `matches_known_diff_profile`: 非 Code セクション完全一致かつ、既知の差分プロファイル（命令数・定数・演算子マルチセットが一致する `instruction_order_or_local_mismatch` のみ、かつ `STRUCTURALLY_DIFFERENT <= 111`）に収まり、未説明の差分増加・定数変異・演算子変異がないこと。
  - `semantic_equivalence_proven`: 全非 Code セクション一致かつ `STRUCTURALLY_DIFFERENT == 0` の場合のみ `true`。111 関数が未証明の `G0` vs `C1` 比較では必ず `false` となる。

---

## 6. 非 Code セクション厳密検査と負例検証

- `qa/wasm_equivalence.py` は Code セクション（ID 10）以外の **すべての非 Code セクション** について、順序・個数・セクション ID・payload バイト列の完全一致を検証し、差分箇所を `differing_non_code_sections` / `differing_non_code_section_names`（例: `["Memory"]`）として報告する。
- Custom セクション（ID 0）を含む完全一致を `non_code_sections_byte_identical`（`non_code_sections_identical` の実体）、Custom セクションを除外した標準非 Code セクション一致を `non_code_standard_sections_identical` として明示的に区別する。
- Type・Function（型参照）・Memory・Export・両側の関数数は個別に報告する。
- `bootstrap/tests/test_draft16_equivalence.py` にて、Memory 初期ページ数変異（`1 -> 2`）、Type 変異、Function 型参照変異、Export 変異、セクション欠落、余分な Custom / 標準セクション、破損 Wasm、命令定数変異、演算子変異、および未説明差分増加の負例テストを常時検証する。
