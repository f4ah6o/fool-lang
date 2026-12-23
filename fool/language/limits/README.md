# v0 に足りない機能の最小例

ここには Seed C0 が**拒否する**最小の v0 ソースを置く。v0 にない機能を黙って
導入していないことを、`seed/tests/test_seed.py` の `TestLimitsFixtures` が
それぞれの診断理由まで検査する。

| ファイル | 足りない機能 | C0 の診断（要旨） |
|---|---|---|
| `left_recursion.fool` | 再帰（左再帰を含む） | `recursive call to 'f' is not allowed in v0` |
| `mutual_recursion.fool` | 間接再帰 | `recursive call to 'f' ... (direct or indirect recursion)` |
| `local_array.fool` | 局所配列 | `local buffer variables are not supported` |
| `dynamic_heap.fool` | 動的ヒープ・確保 | `local buffer variables are not supported`（確保構文自体がない） |
| `multiplication_syntax.fool` | 乗算 `*` | `operator '*' is not supported by v0` |
| `subtraction_syntax.fool` | 減算 `-` | `operator '-' is not supported by v0` |
| `modulo_syntax.fool` | 剰余 `%` | `operator '%' is not supported by v0` |

`*` は括弧の有無によらず演算子位置で拒否する。v1 の規則と参照評価は
`language/v1.fool` に v0 の範囲（加算・シフト・ビット積・比較・有限 for・
非再帰呼び出し）だけで書いてある。乗算の意味は `mul32` の shift-and-add で
表現する。左再帰や動的ヒープ、局所配列は導入していない。
