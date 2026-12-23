# Draft 10 G 実装メモ: Lean 強化・構文対応表・文書モジュール契約

> **統合時の追記（2026-12-23）**: この文書の S のサイズ・関数数・ハッシュは作成時点のスナップショットである。最終統合時の S は 317,158 bytes・200 関数（SHA-256 `a35bae58bab39a2598ac72c2947d36e24ea6c8e76f251722a53fbc45e16e8ea4`）。`test_integration.py` の I04 は `test_I04a_document_independent_modules` と `test_I04b_self_input_single_module` に分割済みで、`FlatIRRoundTrip.lean` は `check.py` と CI の必須群に追加済みである。以下の「未適用」「未実施」は担当 G の作業時点の記述として残す。


担当 G（言語仕様とツール、Lean）。ツリーは `tree-31ffb6f9f2b5ffcf`「Draft 10 実装」。
変更は新規ファイルの追加だけで、既存の `spec/fool-spec.md`・`spec/ADR.md`・`docs/STATUS.md`・
`bootstrap/README.md`・`proofs/README.md`・`test_integration.py` は編集していない。

## 1. 追加・変更したファイル

| ファイル | 内容 |
|---|---|
| `proofs/FlatIRRoundTrip.lean`（新規） | `IrSemantics.lean` の Flat IR モデルに対する一般定理 12 件。lowering の `WF` と `buildTable` による木の復元、汎用定理の適用 |
| `proofs/logs/FlatIRRoundTrip.lean.log`（新規） | Lean 4.24.0 の実行出力（`#print axioms`）。終了値 0 |
| `docs/DRAFT10-SYNTAX-MATRIX.md`（新規） | CPU・GPU・bootstrap・LSP・Formatter・Linter の構文対応表と自己入力との差分 |
| `docs/DRAFT10-DOCUMENT-MODULE.md`（新規） | `document=True` の独立モジュール契約と単一モジュールの区別、I04 分割提案（コード付き） |
| `docs/DRAFT10-G-EVIDENCE.md`（新規） | 本ファイル。検証結果と統合時の反映事項 |

## 2. Lean: Flat IR の lowering が汎用定理の前提を満たすこと

### 2.1 既存モデルと強化点

`proofs/IrSemantics.lean` は、旧式木 → Flat IR の評価一致（`evalFlat_lower`）と、任意の
`WF` な Flat IR → 旧式木の評価一致（`evalFlat_eq_eval_tree`）を別々に証明していた。しかし
「lowering が `WF` を満たすこと」と「lowering した表から木を再構成すると元の木に戻ること」は
未証明だった。`proofs/FlatIRRoundTrip.lean` はこの二つを全 `Expr` について証明し、二つの
定理群を接続する。

| 定理 | 内容 |
|---|---|
| `wf_append` | `WF k (xs ++ ys) ↔ WF k xs ∧ WF (k + xs.length) ys` |
| `wf_singleton` | `WF k [n] ↔ nodeWF k n` |
| `lowerFrom_wf` | `∀ base, WF base (lowerFrom base e)`（`e` に仮定なし） |
| `lower_wf` | `WF 0 (lower e)` |
| `lower_root_lt` | `(lower e).length - 1 < (lower e).length` |
| `buildTable_append` | `buildTable` の連結準同型 |
| `buildTable_single` | 1 ノードの構築はその添字にノード木を書く |
| `buildTable_preserves_below` | `j < k` なら構築は `j` を変えない |
| `buildTable_lowerFrom` | `buildTable tbl base (lowerFrom base e) (base + length - 1) = e`（任意の初期表 `tbl`） |
| `buildTable_lower` | `buildTable (fun _ => .lit 0) 0 (lower e) (length - 1) = e` |
| `evalFlat_lower_eq_eval_tree` | 汎用 `evalFlat_eq_eval_tree` を `lower e` に適用した系 |
| `evalFlat_lower_via_tree` | `evalFlat (lower e) (length - 1) x = eval e x` を汎用定理経由で再導出 |

`lowerFrom` は `targets/flat_ir.py` の `_lower_typed` の、`buildTable` は `_build_typed` の、
`WF` は `_check_structure` のオペランド規則の Lean 側の写しである。したがって「実装の
lowering に相当する規則が常に構造検査の前提を満たし、構築器が元の木を復元する」ことを
一般に示したことになる。

### 2.2 依存公理（Lean 4.24.0 の `#print axioms`、実際の出力）

| 定理 | 依存公理 |
|---|---|
| `wf_append`, `lower_root_lt`, `buildTable_append`, `buildTable_preserves_below`, `buildTable_lowerFrom`, `buildTable_lower` | `[propext, Quot.sound]` |
| `wf_singleton`, `buildTable_single` | `[propext]` |
| `lowerFrom_wf`, `lower_wf`, `evalFlat_lower_eq_eval_tree`, `evalFlat_lower_via_tree` | `[propext, Classical.choice, Quot.sound]` |

`sorry`・`admit`・`native_decide`・独自公理は無い。`Classical.choice` は `omega` を使う
証明に現れる Lean 標準の公理であり、既存 `Mul32.lean` の `mul32_eq_mul` と同じ扱いである。
結論を仮定する公理は含まれない。

### 2.3 証明対象と未証明範囲

- 証明対象は Lean 内の `Expr`・`FlatNode`・`lowerFrom`・`WF`・`buildTable`・`eval`・`evalFlat`
  の関係である。
- `targets/flat_ir.py` の Python 実装そのものの全入力正しさは証明していない。Lean モデルと
  Python の一致は既存の固定 6 例の `decide` と一時的な乱数照合（`IrSemantics.lean` の記録）に
  よる。本ファイルも固定例の sanity check（`lower exprF` の `WF`、長さ 5、`exprDeepLeft` の
  評価 42）だけを追加した。
- 正準後置順・単一根・到達可能性・版/format/位置/名前の検証は `WF` に含めず、証明範囲外。
- Wasm/WGSL/GPU 生成、bootstrap の S、CPU フロントエンド、`mul32`、`red_at` は対象外。
- 実 GPU は本作業環境で利用でき、GPU の受理・拒否は実測した。Lean も実際のカーネルで
  実行して終了値 0 を確認した。

### 2.4 再現コマンド

```sh
export PATH="$PWD/.cache/lean/bin:$PATH"
mkdir -p /tmp/fool-lean-olean
lean -o /tmp/fool-lean-olean/GeneratedExamples.olean proofs/GeneratedExamples.lean
LEAN_PATH=/tmp/fool-lean-olean lean -o /tmp/fool-lean-olean/IrSemantics.olean proofs/IrSemantics.lean
LEAN_PATH=/tmp/fool-lean-olean lean proofs/FlatIRRoundTrip.lean   # 終了値 0
```

出力は `proofs/logs/FlatIRRoundTrip.lean.log` と同じ。既存の `Mul32.lean`・`RedAt.lean`・
`GeneratedExamples.lean`・`IrSemantics.lean` は変更していない。

## 3. 構文対応表の要点

詳細は `docs/DRAFT10-SYNTAX-MATRIX.md`。自己入力 S（Draft 10 作業ツリーで 116 関数・
213,556 bytes）が使う構文は、`fn`（0〜8 引数、`u32`/`bool`/`[u32]`）、`let`（型注釈付き）、
代入、`if`/`else`、有界 `for`、`return`、`+` `*` `<<` `>>` `&`、比較 6 種、`..`、`len`、
添字、呼び出し、`//` 行コメントである。`else if`・`while`・`break`・`continue`・`match`・
`struct`・`enum`・`/`・`%`・単項演算子・`|`・`^`・`&&`・`||`・複合代入は使っていない。

- **bootstrap だけ**がこの拡張部分集合を受理する。S 全体の単一モジュールコンパイルは成功した
  （Draft 09 S: 112 関数・29,910 bytes。Draft 10 作業ツリー S: 116 関数・45,383 bytes。
  いずれも `wasm-validate` 成功、`exports` は全関数 + `memory`）。
- **CPU / LSP / Formatter / Linter** は式関数 1 個の `return` のみ。S は先頭の 0 引数
  `op_rows()` で E0001。Draft 10 S では `analyze` が IR 0・E0001 18,846 件、`format_source` は
  原文不変を返した。LSP は同じ E0001 診断を返し、整形は `[]` になる。
- **GPU** は生ソース式関数専用。S は byte 0 の `//` で E0001。コメントを外しても `let`・`if`・
  `for`・`[u32]`・呼び出し・比較・シフトを受理しない（実 GPU で `gpu.compiler.analyze` を実行）。
- 差分の優先順は、GPU の行コメント、CPU 共通の字句（`[` `]` `..` と複数文字演算子、キーワード）、
  宣言・型（0〜N 引数・bool・`[u32]`）、文（`let`・代入・`if`/`else`・`for`・複数文・早期 return）、
  式（呼び出し・`len`・添字・比較・シフト・`&`）、Formatter/LSP/Linter の拡張構文対応。

## 4. `document=True` と I04 分割提案の要点

詳細と提案コードは `docs/DRAFT10-DOCUMENT-MODULE.md`。

- `document=True` は **1 宣言 = 1 独立モジュール**。他宣言の関数は見えず、別宣言呼び出しは
  error 3、重複名は error 5。モジュールの export は観測上その関数のみ（`memory` なし）。
- `document` なしは **リンク済み単一モジュール**。前方参照・呼び出し・引数個数・再帰検査を行い、
  type/function/memory/export/code を 1 つに結合し、全関数 + `memory` を export する。
- 自己入力 S の成功は単一モジュール経路の成果。S に `document=True` を適用すると、Draft 09 S・
  Draft 10 作業ツリー S のどちらでも `error=3`・`position=1131`・`modules=['op_rows','op_at']`
  になった。これは独立モジュール契約の帰結であり、言語の未達ではない。
- 提案: `test_I04_self_input` を `I04a_document_independent_modules`（小さな独立例と別宣言呼び出しの
  境界）と `I04b_self_input_single_module`（S 全体の成功、関数表を S の宣言一覧と照合）に分割。
  S の `document=True` は必須試験から外し、残すなら関数名・バイト位置を固定しない非ゲート診断
  `I04c` にする。
- 提案コードの `I04a` と `I04b` のアサーションは、`test_integration.py` を編集せずに独立スクリプトで
  実行し、**両方 PASS** した（Draft 10 作業ツリー S は 116 関数・45,383 bytes、関数名一覧と
  export 一覧が S の宣言と一致）。`I04c` も現行 S で `error=3`・`position=1131` を確認した。

## 5. 統合時に親が反映する事項

| 対象 | 反映案 |
|---|---|
| `spec/fool-spec.md` | `document=True` と単一モジュールを別契約として記載。受理構文の範囲を実装別に注記 |
| `spec/CONTRACT.md` | `document` フラグの戻り値・エラー位置・export 集合、CPU の式関数契約と拡張構文の境界 |
| `spec/ADR.md` | document モードをリンク方式に変えるかの判断と、I04a の別宣言呼び出しが契約テストであること |
| `docs/STATUS.md` | 「文書ドライバは byte 1,131 で失敗」を未達ではなく独立モジュール契約の差として説明。自己入力成功は単一モジュール経路と明記。S の数値・位置は固定期待値にしない |
| `bootstrap/README.md` | `document=True` の独立モジュール契約の節。S には単一モジュールを使うこと |
| `test_integration.py` | I04 を `I04a` / `I04b` に分割（本作業では未適用） |
| `proofs/README.md` | `FlatIRRoundTrip.lean` の実行コマンド（`IrSemantics.olean` が必要）と定理・公理・範囲の追記 |
| CI の Lean 群 | `IrSemantics.olean` を経由する `FlatIRRoundTrip.lean` の検査を追加するか検討 |

## 6. 実行結果の要約

| 検査 | 結果 |
|---|---|
| Lean 4.24.0 で `proofs/FlatIRRoundTrip.lean` | 終了値 0、12 定理、`sorry` なし。公理は `propext` / `Quot.sound` / 一部 `Classical.choice` |
| 既存 `GeneratedExamples.lean`・`IrSemantics.lean` の olean 作成 | 終了値 0（出力は既存どおり） |
| 提案 I04a の独立スクリプト実行 | PASS（独立モジュール一致・重複 error 5・別宣言呼び出し error 3・単一モジュール `[13]`） |
| 提案 I04b の独立スクリプト実行（Draft 10 S） | PASS（116 関数、45,383 bytes、`wasm-validate` 成功、関数一覧・export 一致） |
| GPU `gpu.compiler.analyze`（実アダプタ） | S は E0001@0、拡張構文は最初の非対応位置で E0001（構文対応表の根拠） |
| `test_integration.py` の実変更 | 未実施（提案のみ） |
| 既存文書の実変更 | 未実施（反映事項を本ファイルに記載） |
