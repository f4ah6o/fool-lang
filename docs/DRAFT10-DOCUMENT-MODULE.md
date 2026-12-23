# Draft 10 G: `document=True` の独立モジュール契約と I04 分割提案

> **統合時の追記（2026-12-23）**: この文書の S のサイズ・関数数・ハッシュは作成時点のスナップショットである。最終統合時の S は 317,158 bytes・200 関数（SHA-256 `a35bae58bab39a2598ac72c2947d36e24ea6c8e76f251722a53fbc45e16e8ea4`）。`test_integration.py` の I04 は `test_I04a_document_independent_modules` と `test_I04b_self_input_single_module` に分割済みで、`FlatIRRoundTrip.lean` は `check.py` と CI の必須群に追加済みである。以下の「未適用」「未実施」は担当 G の作業時点の記述として残す。


2026-12-23 時点の実装を読み、実際に `bootstrap.run` を呼んで確認した内容に基づく提案である。
**この文書は提案であり、`test_integration.py`・`spec/fool-spec.md`・`spec/ADR.md`・
`docs/STATUS.md`・`bootstrap/README.md` は編集していない。** 実変更は統合時に親が判断する。

## 1. 二つの経路は別の契約

`bootstrap.run(cases, rules)` の各 case は `document` の有無で二つの異なる契約に入る
（`bootstrap/host.mjs` の `run`）。

| 項目 | `document: True`（独立モジュール契約） | `document` なし／`False`（リンク済み単一モジュール） |
|---|---|---|
| 入力の単位 | トップレベル宣言ごとに分割し、**1 宣言 = 1 モジュール** | ソース全体を 1 プログラムとして扱う |
| 呼び出し・前方参照 | 他宣言の関数は見えない。別宣言への呼び出しは未定義名 error 3 | 宣言表を作り、前方参照可。未定義 error 3、引数個数 error 2、直接・相互・間接再帰 error 6 |
| モジュールの中身 | その宣言の関数だけ。観測した export は `[["a","function"]]` のように関数 1 個のみ（`memory` export なし） | type/function/memory/export/code を 1 つに結合。export は全関数名 + `memory` |
| 戻り値 | 成功時 `{"modules": {name: bytes, ...}}`。失敗時は `{"error": code, "position": 絶対バイト位置, "modules": 失敗前に完成した分}` | 成功時 `binary`・`functions`・`exports`・`values` など。失敗時 `error`・`position` |
| 重複宣言名 | 前のモジュールと同名なら error 5。位置は重複宣言の名前トークン | 宣言表で error 5（予約名 `memory` も error 5） |
| 自己入力 S との関係 | **S はこの契約の対象外**。最初の宣言間呼び出しで error 3 になるのが契約どおり | S 全体をコンパイルできる経路。Draft 09 の自己入力成功はこちら |

`document=True` は「複数宣言をリンクせず、宣言ごとに独立した小さな Wasm モジュールを作る」
ための契約である。一方の単一モジュール経路は「宣言表・呼び出しグラフ・リンクを含む 1 つの
コンパイラ Wasm を作る」契約である。**同じ `bootstrap.run` の入口を使っていても、受理する
言語も失敗条件も別物**なので、片方の失敗をもう片方の言語受容性の証拠にしてはならない。

### 1.1 実測した挙動（Draft 09 の S、52,842 bytes・112 関数）

観測時点の作業ツリーで次を確認した（S の SHA-256 は
`c569cf4f9584311585c655d38b9b9dd0f9ddf196502be9e0e821f58d4fa0a0ea`）。

| 入力 | モード | 結果 |
|---|---|---|
| `fn a()->u32{return 9}` 単体 | 単一（document なし） | 54 bytes、`xs=[[]]` で `[9]` |
| `// test\n` + `a` + `\n` + `fn b(a:u32,b:u32)->u32{return b+a*2}` | `document=True` | `modules` は `a`: 54 bytes、`b`: 62 bytes。単体コンパイルのバイト列と一致。`a` の export は `[["a","function"]]` |
| 同上の `b` 単体 | 単一 | 62 bytes、`xs=[[3,5]]` で `[11]` |
| `first + '\n' + first` | `document=True` | `error=5`、`position=25`（2 個目の `fn a` の名前 `a` の位置）、`modules` は最初の `a` のみ |
| `fn a()->u32{return 9}\nfn c(x:u32)->u32{return a()+x}` | `document=True` | `error=3`、`position=46`（`c` の本体内の `a()` の位置）、`modules` は `a` のみ |
| 同上 | 単一 | 成功。`exports=['a','c','memory']`、`xs=[{"fn":"c","args":[4]}]` で `[13]` |
| `fn f(x:u32)->u32{return f(x)}` | `document=True` | `error=6`、`position=24`（単一宣言内の自己呼び出しは再帰として拒否） |
| S 全体 | 単一（document なし） | 成功。29,910 bytes、関数 112、export 113（112 関数 + `memory`） |
| S 全体 | `document=True` | `error=3`、`position=1131`、`modules` は `op_rows` と `op_at` の 2 個。`meaning_of` の `for row in 0..op_rows()` の `op_rows()` が他宣言への呼び出し |

Draft 10 の作業ツリーで観測した S（213,556 bytes・116 関数・SHA-256
`3988b71241fa3c0decec34b6eb7f1c9050e6527bc04c317943f50c8ccd6b5e19`）でも、単一モジュールは
成功して 116 関数・45,383 bytes、`document=True` は `error=3`・`position=1131`・
`modules=['op_rows','op_at']` だった。数値は観測時点のものであり、S の更新で変わり得る。

`document=True` のエラー位置は呼び出しトークンや重複名の位置であり、`error=3` は
「独立モジュールから他宣言は見えない」ことの直接の帰結である。S の `op_rows()` の位置
1,131 は S の内容が変われば動く。これを恒久的な期待値にしてはならない。

## 2. 現行 I04 の問題点

現行 `test_integration.py` の `test_I04_self_input` は 1 メソッドで次を同時に検査している。

1. 小さな独立宣言の `document=True` が単体コンパイルと一致すること、重複 error 5。
2. S に `document=True` を適用すると `modules` が `['op_rows','op_at']`、`error=3`、
   `position` が `s.index('op_rows()', s.index('for row in'))` に一致すること。
3. S に単一モジュール経路を適用すると成功し、`functions` の先頭 3 名が
   `['op_rows','op_at','meaning_of']`、関数数 39 以上、`wasm-validate` 成功であること。

問題は次の 3 点。

- **契約の混同**: 1 と 3 は別契約の正しさ、2 は独立モジュール契約の当然の帰結である。
  1 つのテスト名 `self_input` の下に置くと、2 の失敗が「S をコンパイルできない」と読める。
- **永続要件への固定**: 2 の `op_rows` という関数名と `error=3`・特定バイト位置を要求している。
  S の関数名・順序・内容が変わると、言語能力と無関係にテストが壊れる。逆に document モードを
  将来リンク方式に変えた場合も、このテストが設計変更を止めてしまう。
- **弱い自己入力検査**: 3 の `len(names) >= 39` と先頭 3 名だけでは、S の宣言が増えたときに
  取りこぼしを検出できない。`single_result` が本当に S 全体を関数表に載せたかは、
  S の宣言一覧と照合する方がよい。

## 3. 提案: I04 を二つの必須試験に分ける

`test_integration.py` の `Bootstrap` クラスに次の 2 テストを置く（`I04` 番号は分割後も
追跡しやすいよう `I04a` / `I04b` とする）。上記の 2 は必須試験から外し、必要な場合は
第 4 節の非ゲート診断に残す。

### 3.1 `test_I04a_document_independent_modules` — 独立モジュール契約の小さな例

S を一切使わず、独立宣言だけで契約を固定する。

```python
    def test_I04a_document_independent_modules(self):
        first = 'fn a()->u32{return 9}'
        second = 'fn b(a:u32,b:u32)->u32{return b+a*2}'
        multi, zero, pair, dup = bootstrap.run([
            dict(source='// test\n' + first + '\n' + second, document=True),
            dict(source=first, xs=[[]]), dict(source=second, xs=[[3, 5]]),
            dict(source=first + '\n' + first, document=True),
        ])
        self.assertEqual(multi['modules'], dict(a=zero['binary'], b=pair['binary']))
        self.assertEqual(zero['values'] + pair['values'], [9, 11])
        self.assertEqual(dup['error'], 5)
        self.assertEqual(dup['position'],
                         (first + '\n' + first).index('a', len(first) + 1))
        for binary in multi['modules'].values():
            validate(binary)
        # 独立モジュール契約では、別宣言の関数は見えない。これは不具合ではなく契約。
        caller = 'fn c(x:u32)->u32{return a()+x}'
        cross = first + '\n' + caller
        doc, single = bootstrap.run([
            dict(source=cross, document=True),
            dict(source=cross, xs=[dict(fn='c', args=[4])]),
        ])
        self.assertEqual(list(doc['modules']), ['a'])
        self.assertEqual(doc['error'], 3)
        self.assertEqual(doc['position'], len(first) + 1 + caller.index('a()'))
        self.assertEqual(single['values'], [13])
        self.assertEqual(single['exports'], ['a', 'c', 'memory'])
```

ポイント:

- `multi['modules']` が単体コンパイルの `binary` とバイト一致すること、値が `[9, 11]` に
  なること、重複が error 5 で検出されることを見る。位置は S ではなく入力文字列から計算する。
- 別宣言呼び出しが `document=True` で error 3、単一モジュールで成功して `[13]` になることを
  対で確認する。これが二つの契約の境界を固定する。**document モードをリンク方式に変えるなら
  このアサーションが意図的に落ちるので、契約変更として ADR を書き、テストも同時に更新する。**
- export の有無（document モードのモジュールが関数だけを export し `memory` を持たないこと）を
  契約に含めるなら、`WebAssembly.Module.exports` を読む補助を足す。現行 I04 はここを検査して
  いないので、必須にするかは契約文書で決める。

### 3.2 `test_I04b_self_input_single_module` — S 全体の単一モジュール成功

自己入力の成功試験は単一モジュール経路だけに対して行う。

```python
    def test_I04b_self_input_single_module(self):
        import re
        s = bootstrap.compiler_source()
        single_result, = bootstrap.run([dict(source=s, xs=[])])
        self.assertNotIn('error', single_result)
        validate(single_result['binary'])
        names = [item['name'] for item in single_result['functions']]
        declarations = re.findall(r'^fn\s+([A-Za-z_][A-Za-z0-9_]*)', s, re.M)
        self.assertEqual(names, declarations)
        self.assertEqual(names[:3], ['op_rows', 'op_at', 'meaning_of'])
        self.assertEqual(single_result['exports'], names + ['memory'])
        self.assertGreater(len(single_result['binary']), 0)
```

ポイント:

- `error` がないこと、生成 Wasm が `wasm-validate` を通ること、関数表が S のトップレベル
  `fn` 宣言の一覧と順序まで一致すること、export が全関数 + `memory` であることを見る。
- 関数数は S から導出するので、S に宣言が増えても固定値を更新する必要がない。先頭 3 名の
  スポット検査は残してよいが、唯一の件数検査にしない。バイト数・SHA-256 は固定期待値に
  しない（Draft 10 で ABI や生成物が変わる）。
- この試験は「S を C0 でコンパイルした Wasm が S を受理し、1 モジュールにリンクした」ことの
  成功試験である。Stage2/3 の固定点一致は `bootstrap/stage.py` 側の試験が担う。

## 4. S の `document=True` はどう扱うか

**推奨: 必須試験から外し、`docs/STATUS.md` に既知の契約差として 1 行残す。**
例えば「`document=True` は宣言ごとの独立モジュール契約であり、S は宣言間呼び出しを含むため
対象外。単一モジュール経路は S 全体をコンパイルする」と書く。特定の関数名・バイト位置は
書かない（観測記録として残すなら日付と S のハッシュを添える）。

非ゲートの診断として残したい場合は、次のように「どちらでもよいが静かに壊れない」検査にする。

```python
    def test_I04c_document_probe_is_diagnostic_only(self):
        import re
        s = bootstrap.compiler_source()
        result, = bootstrap.run([dict(source=s, document=True)])
        declarations = re.findall(r'^fn\s+([A-Za-z_][A-Za-z0-9_]*)', s, re.M)
        if 'error' not in result:
            # document モードがリンク方式へ変わった場合。ADR と I04a の更新が先。
            self.skipTest('document mode now links declarations')
        self.assertEqual(result['error'], 3)
        self.assertLessEqual(len(result['modules']), len(declarations))
        self.assertTrue(0 < result['position'] < len(s.encode('utf-8')))
        # どの関数で最初に失敗したか、何バイト目かは S の変更に委ねる。
```

この `I04c` は「独立モジュール契約のままなら error 3 で止まる」ことだけを見て、関数名や
位置を固定しない。`skipTest` は document モードがリンク方式に変わったときに静かに通り、
その場合は `I04a` の別宣言呼び出しの期待値を更新する必要があることを思い出させる。
CI の必須群に入れるなら、`expectedFailure` ではなく通常のテストとしてこの形にする。

## 5. 統合時に更新する既存文書への反映事項（提案）

| 文書 | 反映してほしい内容 |
|---|---|
| `spec/fool-spec.md` | `document=True` と単一モジュールを別契約として明記。前者は宣言ごとの独立モジュールで、他宣言の関数を解決しないこと。後者は宣言表・呼び出しグラフ・リンクを含むこと |
| `spec/CONTRACT.md` | `bootstrap.run` の `document` フラグの意味、成功時の `modules` 形状、失敗時の `error`/`position`、重複名の位置、モジュールの export 集合（関数のみか `memory` を含むか）を追記 |
| `spec/ADR.md` | 「document モードをリンク方式に変えない」または「変えるなら別バージョンにする」という判断を記録。I04a の別宣言呼び出しが契約テストであることを紐付ける |
| `docs/STATUS.md` | 「文書ドライバは S の byte 1,131 で失敗」を未達ではなく契約差として説明。自己入力成功は単一モジュール経路の成果であることを明記。固定位置は書かない |
| `bootstrap/README.md` | 独立モジュール契約の節を追加し、`document=True` の例と、S には単一モジュールを使うことを明記 |
| `test_integration.py` | 本提案の `I04a` / `I04b` へ分割。`I04c` は任意。`test_I04_self_input` は削除または改名 |

## 6. 未実施・限界

- 本提案のテストコードは**まだ `test_integration.py` に適用していない**。他担当との競合を避ける
  ため、提案と根拠の文書化に留めた。
- 実測は Draft 09 の S に対するものである。Draft 10 で S が 116 関数以上に増えている間は、
  `document=True` の最初の失敗位置・部分モジュールの内容は変わり得る。`I04b` の宣言一覧照合は
  S の内容に追従する。
- `document=True` のモジュールが `memory` を export しないこと、重複名の位置が名前トークンで
  あることは観測事実であり、契約文書で確定するまでは規範とはみなさない。
- 単一モジュール経路の呼び出しグラフ検査（未定義・引数個数・再帰）や ABI の詳細は
  `docs/DRAFT10-ABI.md` と各担当の文書に譲る。
