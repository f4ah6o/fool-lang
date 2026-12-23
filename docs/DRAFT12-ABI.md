# Draft 12 task D — 通常 API の ABI v2 統一と実験的な能力分離

正本の共有契約は [spec/CONTRACT.md](../spec/CONTRACT.md)、Draft 11 の ABI 仕様は
[DRAFT11-ABI.md](DRAFT11-ABI.md) である。本書は Draft 12 の task D が決めた
Python 側の入口と、ADR §13 の実験モードの境界を記録する。既定の公開 ABI
（`compile` / `compile_v2` の意味、Stage 経路、配布物）は変更していない。

## 1. 調査: 旧 `bootstrap.run` の利用者と必要だったもの

Draft 11 までの `bootstrap.run(cases, rules)` は `bootstrap.compiler()` が C0 で
作った S を旧 `bootstrap/host.mjs` に渡し、ホスト側で v0 トークン列・式木
`ir`・`post`・`functions`・`exports` を組み立てていた。利用者は次のとおり。

| 利用者 | 必要だったもの | Draft 12 の入口 |
|---|---|---|
| `bootstrap/tests/test_control.py` | `values`、`ir`（bool 式・互換性試験）、`document=True` の S | `run_legacy`、文書は `run_document` |
| `bootstrap/tests/test_multi.py` | `ir`、`exports`、`functions`（関数名・宣言順）、旧形式のバイト列 | `run_legacy` |
| `bootstrap/tests/test_ops.py` | `values`、`binary`、旧 host の trap（`raw_host`） | `run_legacy` |
| `bootstrap/tests/test_locals.py` | `values`、`binary`（locals バイト列の検査） | `run_legacy` |
| `bootstrap/tests/test_names.py` | 旧 host の plain / extended 二経路の比較 | `run_legacy` |
| `test_integration.py` | I01/I02/I03 の `tokens`/`ir`、I04a の独立宣言と旧バイト一致、I09 | `run_legacy` / `run_document`。I08・I09 の一部と I07 は `run` |
| `bootstrap/README.md`、`README.md`、`docs/STATUS.md`、`docs/DRAFT10-*`、`docs/DRAFT11-*` | 記述のみ（コードの呼び出しなし） | lead が同期。`bootstrap/README.md` は旧 `bootstrap.run` の説明を残している |
| `bootstrap/stage.py`、`dist.py`、`test_stage.py`、`test_host10.py`、`test_draft11_abi.py`、`test_purity.py`、`test_draft11_qa.py`、`test_distribution.py` | `bootstrap.compiler()` / `abi` のみ（`run` は不使用） | 変更なし |

`bootstrap.run` はどの実装コード（`frontend`・`gpu`・`stage`・`dist`・LSP・CLI）
からも呼ばれておらず、利用者は旧形式の比較をする試験だけだった。Stage と
配布物はすでに `bootstrap.abi`（`host10.mjs` + `compile_v2`）を使っていた。

## 2. 通常の単一モジュール API（ABI v2）

`bootstrap.run(cases, rules=None, *, compiler_wasm=None)` と
`bootstrap.compile_many(cases, rules=None, *, compiler_wasm=None)` は、C0 が S から
作った Stage1 コンパイラ（`bootstrap.compiler(rules)`）を `bootstrap.abi` 経由で
`host10.mjs` に渡し、`compile_v2` を呼ぶ。旧 `host.mjs` は import も参照もせず、
失敗時のフォールバックにもしない。`rules` はケースごとの `"rules"`（パスまたは
規則テキスト）で上書きでき、S は `C0(S(rules))` として作り直す（Stage1 の
`compile_v2` は規則表を内包するため、規則の差はここで反映される）。
`compiler_wasm` を渡すと C0 を呼ばずにそのコンパイラを使う。

各ケースはソース（`str` / `bytes`）または次の辞書。

```python
{"source": str | bytes,       # または "source_base64"
 "xs": [...],                 # 任意。指定すると実行する
 "capacity": int,             # 任意。workspace 容量の上書き（status 1 の試験）
 "rules": path | text}        # 任意。呼び出しの rules より優先
```

`document` や `ir`/`post` などの旧専用キーは `run` では `ValueError` になり、
`run_document` / `run_legacy` を案内する。返り値は入力順の辞書のリスト。

| フィールド | 成功（status 0） | 容量不足（1） | ソース拒否（2） | 不正要求（3） |
|---|---|---|---|---|
| `ok` | `True` | `False` | `False` | `False` |
| `status` | 0 | 1 | 2 | 3 |
| `error` | 0 | `0xffffffff` | 1〜7（下表） | `0xffffffff` |
| `error_name` | `None` | `"capacity"`（`capacity >= 32`）または `"invalid_request"`（`capacity < 32` でヘッダ未書込） | `"syntax"` 〜 `"read_only_assignment"` | `"invalid_request"` |
| `position` | 0 | 0 | 最初のエラーの UTF-8 バイト位置 | 0 |
| `binary` | Wasm の `bytes` | なし | なし | なし |
| `values` | `xs` 指定時のみ `u32` のリスト | なし | なし | なし |
| その他 | `bytes`（出力長）、`required_bytes`（status 1 で既知なら）、`message`（失敗時）、launcher の領域情報 | 同左 | `message` | `message` |

launcher の領域情報（成功時は常に、失敗時も launcher が返した範囲で含まれる）:
`abi_version`（2）、`input_ptr`、`input_bytes`、`workspace_ptr`、`capacity`、
`workspace_required`、`scratch_ptr`、`scratch_len`、`scratch_required`、
`memory_before`、`memory_after`。入力・workspace・scratch は `host10.mjs` が
8 バイト整列で分離し、呼び出し前に必要なページだけを確保する。`compile_v2` は
呼び出し中に `memgrow` しない（Draft 11 の契約どおり）。

`error` と `error_name`:

| `error` | `error_name` |
|---:|---|
| 1 | `syntax` |
| 2 | `type` |
| 3 | `name` |
| 4 | `integer_range` |
| 5 | `duplicate` |
| 6 | `control_flow` |
| 7 | `read_only_assignment` |
| 8 | `purity`（実験モード `compile_pure` のみ。§5） |

`compile_source(source, rules=None, *, compiler_wasm=None, capacity=None)` は 1 件を
コンパイルだけして結果辞書を返す。`compile_many` は実行しない（`values` なし）。
`xs` の記述は旧 API と同じで、値または引数リストは宣言順先頭の関数を呼び、
`{"fn": name, "args": [...]}` は名前付き export を呼ぶ。`[u32]` 引数には `u32`
の配列を渡す。実行は Node（`seed.wasm.run_calls`、配列引数のときだけ同梱の
最小実行スクリプト）で、生成モジュールを新しいインスタンスに載せて export を
呼ぶだけであり、言語処理はしない。trap は `seed.wasm.WasmTrap` として上がる。
`ir`・`post`・`tokens`・`functions`・`exports` は通常経路の結果に含まれない。

旧 API との値の互換性: 通常経路の生成 Wasm は Draft 11 以降の S（`driver.fool`
の `compile_v2`）が作るものと同じで、旧 host の短い LEB とメモリ節なしの出力とは
バイト列が異なる（どちらも `wasm-validate` を通り、値は同じ）。バイト一致を
断言していた旧試験は明示的な互換経路（`run_legacy`）に移した。

## 3. 明示的な互換経路

どちらも旧 `bootstrap/host.mjs` を宣言された道具として使う比較用の経路であり、
通常の `run` からは呼ばれない。

- `run_legacy(cases, rules=None)` — 旧 `bootstrap.run` の戻り値そのまま。
  `tokens`（v0 の `[kind, start, end]` 列）、単一 return 式の本体に対する `ir`
  （`post` を Python 側で式木に組み直したもの）、複数宣言や制御構文での
  `functions`/`exports`/`post`、旧 host が生成した `binary`、`values` を返す。
  ケースの `document=True` は §4 の文書経路になる。
- `run_document(cases, rules=None)` — 独立宣言契約。ケースは
  `{"source": ..., "document": True}`（`document` は省略不可で `True` のみ）。
  最上位の宣言ごとに独立したモジュールを作り、成功した宣言は `modules`
  （`{名前: bytes}`）、最初の失敗では `error`/`position` を返す。他の宣言の関数を
  呼ぶ宣言は単体では解決できないため、S は従来どおり `meaning_of` が `op_rows` を
  呼ぶ byte 1131 で error 3 になり、`modules` に `op_rows` と `op_at` が残る。
  これは単一モジュール経路の失敗ではなく、別契約である（ADR §08）。
  通常の `run` に `document=True` を渡すと `ValueError` になる。

## 4. 旧 host 不在での回帰

`bootstrap/tests/test_draft12_api.py` の `LegacyHostAbsent` は、`bootstrap/` を
一時ディレクトリへコピーし、**`host.mjs` を物理的に置かず**（コピー対象にも
しない）、空の cwd から `PYTHONPATH` で隔離パッケージを import した子プロセスで
次を確かめる。

- `bootstrap.run` と `bootstrap.compile_many` が成功し、`values` と Wasm を返す。
- 結果に `ir`/`post`/`tokens` がない。
- `document=True` は `run` が `ValueError` で拒否する。
- `run_legacy` は明示的に旧 host を要求して失敗する（Node の `MODULE_NOT_FOUND`）。

加えて白箱で、`run` の本体（`_compile_groups` 経由）に `host.mjs` への参照が
ないことを静的に検査する。追跡中の実ファイルは改名しない。

## 5. 実験的な能力分離（ADR §13、Astra の判断待ち）

既定の `run` / `compile_source` / `compile_v2` / Stage / 配布物は何も変えて
いない。プリミティブを呼ぶ通常ソースは従来どおり既定 ABI で受理される
（`test_draft12_api.py::test_default_abi_still_accepts_primitives`）。
そのうえで、呼び出し側が明示的に選ぶ実験モードを追加した。

```python
from bootstrap import compile_pure, check_purity

result = compile_pure(source, rules=None, *, compiler_wasm=None,
                      profile="program", roots=None)
```

- `profile="program"`（`compile_pure` の既定）: コンパイルは ABI v2 のまま行い、
  生成 Wasm を**解決済み呼び出し先**の水準で検査する。線形メモリ操作に到達
  できる export があると status 2、`error` 8、`error_name` `"purity"`、
  `position` 0 で拒否し、`binary` を返さない。`purity` に報告が入る。
- `profile="compiler"`: コンパイラ構築用のプロファイル。プリミティブを許可し、
  `status` 0 で `binary` を返す。`purity` は記述のみ。S の自己再構築はこちらで
  行う（S は常にプリミティブを使うため、`program` では S を拒否する）。
  同じ S から作った Stage1 を `compile_v2` で呼ぶ既定経路と `compiler`
  プロファイルの出力はバイト一致し、Stage2→Stage3 の固定点も変わらない。

### 何を検査するか

`check_purity(binary, roots=None, *, profile="program")` は生成 Wasm の関数本体を
復号し、`call` をその**関数インデックス**（＝コンパイラが解決した呼び出し先）で
分類する。名前の綴りでは判定しない。

- 本体に線形メモリの opcode（`i32.load*`/`store*`、`memory.size`/`grow`）を
  含む関数を汚染済みとし、呼び出しグラフに沿って不動点まで伝播する。五つの
  プリミティブの呼び出しは、生成器がその opcode を直接埋め込むか、opcode だけの
  関数にするので、どちらも検出される。演算と混在する本体は `"memory_op"`、
  opcode 1 個だけの本体はその名前（`mload8` など）で報告する。
- 名前を偽装できない: 利用者が `fn mload8(x)->x+1` を宣言しても、呼び出しは
  現行規則どおりプリミティブに解決されるので拒否される。逆に、利用者関数
  `fn memgrow(x)->x+1` 自身の本体は純粋で汚染されない。名前だけで拒否する
  実装はこの二つを取り違える。
- 報告は `{"profile", "violations", "tainted", "primitives", "reachable",
  "unreachable", "checked"}`。違反は `{"function", "primitive", "target",
  "path"}` で、`path` は違反関数からプリミティブまでの関数インデックス列。
- `roots=None` は export から到達できる全関数を検査する。生成器は全利用者関数を
  export するので、宣言された関数はすべて検査される。`roots=[名前]` はその
  export から到達できる範囲だけを検査し、範囲外の関数は `unreachable` に
  記録する。いずれも export から到達できない死んだ関数は `unreachable` として
  不純でも拒否しない（現行生成器ではこの集合は通常空）。未呼び出しの純粋な
  利用者関数は汚染されない。呼び出し文は言語にないため、辺は式内の呼び出しだけ。

### 純粋性が成立する範囲と限界

`program` プロファイルで保証するのは「検査対象の export から、生成 Wasm の
関数呼び出しグラフをたどって、線形メモリの load/store/grow/size に到達しない」
ことだけである。fool の純粋な式・制御構文・利用者関数（ローカル変数、`if`、
`for`、`[u32]` の読み取りを含む）はメモリ opcode を出さないので通る。次は
対象外であり、純粋性の保証には含めない。

- 実行時 trap（ゼロ除算はなく、添字範囲外の `unreachable` など）や終了性は
  保証しない。
- `roots` で範囲を絞ったときは、範囲外の export から汚染関数を呼べるモジュール
  を拒否しない。利用者は `roots=None`（既定）を使うのが安全である。
- 生成 Wasm の復号は fool の生成する部分集合（線形命令列と単純な制御ブロック）
  を前提にした最小のもので、任意の Wasm の検証器ではない。ABI v2 の出力以外
  （手で編集した Wasm など）には使わない。
- キャッシュや外部 I/O など Wasm の線形メモリ以外の観測可能な状態は fool の
  生成コードに存在しないが、この検査はそれを証明するものではない。
- 検査はコンパイル後の Wasm に対して行うため、ソース拒否（status 2）と
  純粋性拒否（status 2、`error` 8）は同じ status の別 `error` である。
  `error` 8 は既定の ABI 文書（Draft 11）にはなく、この実験モード固有である。

### Astra の判断待ち

- `program` を既定の公開 ABI にするか（その場合の既存ソースの扱い）。
- 同名の利用者宣言とプリミティブの衝突をどう扱うか（現行は組込みが優先）。
- `error` 8 と拒否位置（現行は 0、最初の違反呼び出しの名前トークンを提案）を
  共有契約に採るか。
- `compile_v2` にプロファイル引数を追加するか、この Python 側の別入口で足りるか。
  後者は既定 ABI を一切変えないので、今回の範囲ではこちらを採用した。

## 6. 決定と未決のまとめ

| 項目 | 状態 |
|---|---|
| `bootstrap.run` / `compile_many` / `compile_source` を ABI v2（`abi` + `host10.mjs`）に統一 | 決定・実装済み |
| 通常経路が旧 `host.mjs` を参照しないこと、旧 host 不在での動作 | 決定・回帰済み |
| `document=True` を `run_document`、旧 `tokens`/`ir`/`post` を `run_legacy` に明示分離 | 決定・実装済み |
| `program` / `compiler` 能力分離を実験モード（`compile_pure`、`check_purity`）として追加 | 実装済み・既定には不採用（Astra 判断待ち） |
| `compile` / `compile_v2` の意味、Stage 経路、配布物 | 変更なし |
| 既定 ABI へのプロファイル統合、`error` 8 の共有契約化 | 未決（Astra） |

## 7. 再現コマンド

```sh
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
.venv/bin/python -m unittest bootstrap.tests.test_draft12_api
.venv/bin/python -m unittest bootstrap.tests.test_control bootstrap.tests.test_multi \
  bootstrap.tests.test_ops bootstrap.tests.test_locals bootstrap.tests.test_names \
  bootstrap.tests.test_draft11_abi bootstrap.tests.test_purity bootstrap.tests.test_host10 \
  bootstrap.tests.test_stage bootstrap.tests.test_distribution bootstrap.tests.test_draft12_api
.venv/bin/python -m unittest test_integration.Bootstrap test_integration.Editor
```
