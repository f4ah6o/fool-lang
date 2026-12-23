# 統合記録 ｜ 草案10（2026-12-23）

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
