# fool-lang ｜ 草案15 実装

**Draft 15 は、QA 判定欠陥を修正し、GPU コンパイラに関数別可変容量 storage buffer と線形メモリプリミティブ 5 種を実装して、未改変 `bootstrap.compiler_source()`（203 関数, 324,257 B）全体を WebGPU（ソフトウェア Vulkan `llvmpipe`）で 56,423 B の単一 Wasm `G0` へコンパイルし、Node.js Wasm ランタイムでの自己コンパイル連鎖 `G0 → G1 → G2 → G3` が CPU Stage2/Stage3 固定点（85,233 B）と完全一致することを確認した（[docs/DRAFT15-GPU-BOOTSTRAP.md](docs/DRAFT15-GPU-BOOTSTRAP.md) / [docs/DRAFT15-QA.md](docs/DRAFT15-QA.md) / [docs/DRAFT15-BENCHMARK.md](docs/DRAFT15-BENCHMARK.md)）。** 前版の規則から次版の解析・実行・編集支援・GPU 解析・Lean 検証までを、u32 の加算と乗算を題材に縦断して確かめる言語処理系の試作である。Draft 11 は ABI v2・高水位再利用・Node 単独配布物・実 GPU の `mul32` 制御フローを実装した。**Draft 13 は、GPU フロントのスコープ・bool・配列 `[u32]` ABI・`len`・境界検査付き添字・`i32.load` を実装し、未加工の `language/v1.fool + LF + bootstrap/lexer.fool`（16 関数）と、さらに `bootstrap/parser.fool` を加えた 67 関数を実 GPU で単一 Wasm にコンパイルした。生成 lexer を Node の Wasm ランタイムで実行し、実ソースのトークン列を CPU Stage2/3・独立期待値と照合した。詳細は [docs/DRAFT13-GPU-LEXER.md](docs/DRAFT13-GPU-LEXER.md) と [docs/DRAFT13-QA.md](docs/DRAFT13-QA.md)。** Draft 12 は、GPU 制御フローの全経路 return 判定を修正し（A）、GPU プログラムフロントと複数シグネチャの GPU エンコーダを完成させ（B/C）、通常の `bootstrap.run` を ABI v2 に統一し（D）、全経路 return 判定の Lean 健全性証明を加えた（G）。**実 GPU で未加工の `language/v1.fool` 全文（8 関数）を単一の 681-byte Wasm に変換し、検証・実行・独立期待値照合まで到達した（M3 PASS）**。詳細と残課題は [docs/STATUS.md](docs/STATUS.md) を正とする。線形メモリプリミティブの能力分離は実験モードとして実装し、採用は Astra の判断待ちで、既定の意味は変えていない。
現在の実装と照合した仕様は [spec/fool-spec.md](spec/fool-spec.md)、共有 API と診断は [spec/CONTRACT.md](spec/CONTRACT.md)、設計判断は [spec/ADR.md](spec/ADR.md)、試験と実装の対応は [spec/TRACE.md](spec/TRACE.md)、最新の実測と未達は [docs/STATUS.md](docs/STATUS.md) にある。
草案06の原本と過去の実験記録は [original/](original/) と [logs/](logs/) に保持し、再実行で上書きしない。

## 最短の実行例

リポジトリのルートで、Python 仮想環境と必要なツールを用意して実行する。

```sh
python -m tooling.cli check <<'EOF'
fn f(x:u32)->u32{return 1+x*2}
EOF
.venv/bin/python -m bootstrap.stage --json          # Stage1/2/3、v2 の host10 経路。値は実行ごとの manifest で確認
.venv/bin/python -m bootstrap.dist --out /tmp/fool-dist-draft11
.venv/bin/python -m unittest -v bootstrap.tests.test_draft11_abi bootstrap.tests.test_purity
.venv/bin/python bootstrap/tests/test_distribution.py -v
lean proofs/CapacityBounds.lean                       # Lean 4 の実カーネル
.venv/bin/python qa/run_conformance.py --freeze-check-only
.venv/bin/python qa/check_links.py --all-files
```

全群の入口は `python check.py` である。終了値 0 は全群成功、1 は失敗、77 は失敗なしで未実行ありを表す。GPU 実機、Lean、MoonBit、Node、WABT が揃わない環境では該当群を未実行として扱い、成功に読み替えない。

## Draft 11 の変更

- **ABI v2**: [bootstrap/driver.fool](bootstrap/driver.fool) に `compile_v2(input_ptr, input_len, workspace_ptr, capacity, scratch_ptr, scratch_len)` と `scratch_required(input_len)` を追加した。旧 `compile` v1 は互換のため残す。`MAX_SOURCE_BYTES = 4,194,304`、上限内は `workspace_required(L) = 96 + 24L`・`scratch_required(L) = 672 + 386L`、上限超過は両方 `0xffffffff`。入出力・scratch は呼び出し側が互いに重ならない範囲で用意し、scratch の前回内容に依存せず、`compile_v2` は `memgrow` しない。32 バイトヘッダ、status 0/1/2/3、容量不足時の値、取得関数の寿命は [docs/DRAFT11-ABI.md](docs/DRAFT11-ABI.md) と [spec/CONTRACT.md](spec/CONTRACT.md) が正本。
- **最小ホストと反復の高水位**: [bootstrap/host10.mjs](bootstrap/host10.mjs) は v2 の export を要求し、入力・ワークスペース・scratch を8バイト整列で配置する。呼び出し前に足りないページだけを確保し、高水位内の次の呼び出しは成長させない。呼び出し中に線形メモリが増えれば失敗させる。[bootstrap/abi.py](bootstrap/abi.py) はその薄いラッパー。旧 `host.mjs` は比較・文書モードの probe 用で、フォールバックしない。
- **配布物と自己再構築**: `.venv/bin/python -m bootstrap.dist --out /tmp/fool-dist-draft11` は Stage2 `compiler.wasm`、S `compiler.fool`、ランチャー `launcher.mjs`、利用説明 `README.md`、`manifest.json`、`SHA256SUMS` を作る。別ディレクトリで `node launcher.mjs --wasm compiler.wasm --source compiler.fool --out rebuilt.wasm` を実行し、`cmp compiler.wasm rebuilt.wasm` で生バイト一致を確認する。配布物の利用に Python・MoonBit・開発ツリー・ネットワークは要らない。コマンドと詳細は [bootstrap/README.md](bootstrap/README.md)、テストは [test_distribution.py](bootstrap/tests/test_distribution.py)（11 tests OK）。
- **純粋性の測定と提案**: 通常ソースから線形メモリの五つのプリミティブを直接・間接に呼べること、呼び出し間の状態、同名利用者関数が組込みに隠れることを [test_purity.py](bootstrap/tests/test_purity.py)（定義 8 件）と [docs/DRAFT11-PURITY.md](docs/DRAFT11-PURITY.md) に記録した。`program` / `compiler` の能力分離は提案であり、既定のコンパイル意味・Stage は変更しない（[ADR §13](spec/ADR.md)）。
- **容量モデルの Lean 証明**: [proofs/CapacityBounds.lean](proofs/CapacityBounds.lean) は上限内の容量クエリが u32 に収まり、上限超過が sentinel になることを Lean の `Nat` モデルで示す。実 Wasm との対応は独立 QA が確認する。範囲と依存公理は [proofs/README.md](proofs/README.md) §6。
- **GPU 制御フロー（Draft 11 から継続）**: `gpu.compiler.control_ir` と `gpu.compiler.control_wasm` は維持する。実 GPU の Apple M4 / Metal で未加工 `mul32` を **116 bytes** の Wasm にし、独立 CPU 参照とバイト一致、`wasm-validate` 成功、Node の 1,200 組を確認した。Draft 12 で全経路 return 判定を CPU ドライバに合わせて修正した（A）。
- **Draft 12 の変更（A/B/C/D/G）**: 詳細と実測は [docs/STATUS.md](docs/STATUS.md)、GPU の共有契約は [docs/DRAFT12-GPU-CONTROL-IR.md](docs/DRAFT12-GPU-CONTROL-IR.md)、ABI は [docs/DRAFT12-ABI.md](docs/DRAFT12-ABI.md)、独立 QA は [docs/DRAFT12-QA.md](docs/DRAFT12-QA.md)、E の棚卸しは [docs/DRAFT12-E-NEXT-SOURCE.md](docs/DRAFT12-E-NEXT-SOURCE.md)、G は [docs/DRAFT12-G-EVIDENCE.md](docs/DRAFT12-G-EVIDENCE.md) を正とする。

Stage の実測（2026-12-23、`python -m bootstrap.stage --json`、終了値 0、manifest schema `fool-stage-manifest/2`）:

| 段 | 生成元 | サイズ | SHA-256 |
|---|---|---:|---|
| S | `bootstrap.compiler_source()`（6,827 行） | 324,257 bytes | `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446` |
| Stage1 | C0(S) | 56,423 bytes | `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c` |
| Stage2 | Stage1(S) | 85,233 bytes | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |
| Stage3 | Stage2(S) | 85,233 bytes | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |

Stage2 と Stage3 は生バイトまで一致し、Stage1・Stage2・Stage3 はすべて `wasm-validate` に成功した。`overall_status=success`、`self_hosted=true` で、`fixed_point`・`seed_free`・`semantic_host_free`・`stage_conformance` はすべて `ok`。Stage2/3 の生成には host10 と v2 だけを使い、C0・MoonBit・旧 host.mjs の言語処理は使わない。数値は実行ごとの manifest を正とし、固定期待値にしない。判定の定義と出力構造は [bootstrap/README.md](bootstrap/README.md) を参照。Draft 10 の記録（S 317,158、Stage1 55,677、Stage2/3 84,109 bytes）は [docs/STATUS.md](docs/STATUS.md) の過去節に残す。

Stage2/3 の生成には host10.mjs だけを使い、C0・MoonBit・旧 host.mjs の言語処理は使わない。`document=True` の文書モードは宣言ごとに独立したモジュールを作る別契約であり、S は他宣言を呼び出すため旧 host では error 3（byte 1,131）で止まる。これは単一モジュール経路の失敗ではなく、Stage 成果物にも影響しない（[docs/DRAFT10-DOCUMENT-MODULE.md](docs/DRAFT10-DOCUMENT-MODULE.md)）。

## 構成

| パス | 役割 |
|---|---|
| `frontend/` | CPU の字句・構文・型解析、Formatter、Linter、深さ 1,024 の明示上限 |
| `tooling/` | CLI と stdio LSP。`didChange` の原子的公開と UTF-16 位置変換を含む |
| `targets/` | 契約 1.0 の IR を検証し、Wasm・WGSL・Lean の 3 出力と評価を行う |
| `seed/`、`bootstrap/`、`language/` | MoonBit 製の最小 Seed C0、fool 製の次版コンパイラ（`driver.fool` がコンパイル全体を担う）、規則表、Stage1/2/3 再現ランナー、v2 最小ホスト `host10.mjs` と `abi.py`、`dist.py` の配布ビルダ。ABI 契約は `docs/DRAFT11-ABI.md`、容量証明は `proofs/CapacityBounds.lean` |
| `gpu/compiler/` | 実 GPU の WGSL で生ソースを解析・Wasm 生成する式関数経路と、Draft 11 の制御フロー計画 `control_ir`・GPU 符号化 `control_wasm`。実 GPU の未加工 `mul32` は完成 Wasm と Node 実行を確認。受理範囲は CPU と同一ではない |
| `conformance/`、`qa/` | 凍結した独立期待値、適合試験、変異試験、リンク検査、P1 独立回帰、Draft 11 QA の案内と実測レポート |
| `proofs/` | Lean 4 の証明。Draft 11 で容量モデルの [CapacityBounds.lean](proofs/CapacityBounds.lean) を追加。対象範囲と未証明範囲は [proofs/README.md](proofs/README.md) に明記 |
| `spec/`、`docs/` | 仕様、共有契約、設計判断、対応表、現在の状態、Draft 11 の ABI・純粋性・QA・GPU 制御 IR と Draft 10 の証跡 |
| `logs/`、`original/` | 過去の実測証跡と草案06の原本。追跡ファイルとして保持する |

**実機と代替経路の区別**: WGSL の実行は wgpu が選ぶ実 GPU アダプタで行い、アダプタ種別を記録する。ソフトウェアアダプタや GPU なしは実機証跡として扱わない。Wasm は Node の V8 と WABT で独立に検証・実行する。Lean は実際のカーネルで検査する。既存の GPU 経路は後置配置・命令バイト・モジュール枠を書き、CPU の `assemble_module` を使わないが、受理するのは ASCII・コメントなし・一引数 u32 の式関数に限られ、CPU と受理範囲・診断が一致しない。Draft 11 の制御フローは別 API で、注入計画の GPU 符号化と実 GPU の `mul32` 完成コンパイルを別々に判定する。

## 最短の実行手順

以降の実行基点はこのディレクトリとする。
MoonBit のネイティブビルド用 C ツールチェーン、MoonBit、Node、WABT、Lean を利用できるようにする。
WebGPU が利用できる場合は Python に wgpu と NumPy を入れる。
この環境で作成済みの `.venv` を使う場合、環境作成とインストールは不要である。

```sh
# 初回のみ。Python 3.13 と uv を使う例
uv venv .venv --python 3.13
uv pip install --python .venv/bin/python wgpu==0.33.0 numpy==2.5.5
```

```sh
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
unset PYTHONOPTIMIZE FOOL_C0_EXE FOOL_LEAN FOOL_NODE
python check.py
```

全試験の入口は [check.py](check.py) である。
原本と再現実験のハッシュ、依存検査、各処理系、Lean、実結合、独立適合試験、E04、隔離コピーでの変異試験を順に実行する。
初回の C₀ ビルドは `seed.api` が行う。
変異試験はコピーごとに再ビルドするため数分かかる。
性能の再測定は合否の条件ではなく、別コマンドにした。

各コマンド、秒数、終了値は [logs/summary.json](logs/summary.json)、出力は `logs/群名.log` に保存する。
再実行で同名の記録は更新される。
`0` は全群成功、`1` は失敗あり、`77` は失敗なしで未実行ありを表す。
依存検査自体が失敗したときは実際の終了値も残す。
アダプタがなければ GPU 解析と実機結合を未実行とし、可能な CPU 試験を続ける。
ソフトウェアアダプタが選ばれた場合は実行先を [adapter.log](logs/adapter.log) で確認し、実 GPU での測定とは区別する。
Lean を含め、未検査の工程を合格に読み替えない。

## 乗算を試す

```sh
printf 'fn f(x:u32)->u32{return 1+x*2}' | python -m tooling.cli check
printf 'fn f(x:u32)->u32{return 1+x*2}' | python -m tooling.cli format
printf 'fn f(x:u32)->u32{return x*1}' | python -m tooling.cli lint
python - <<'PY'
from pathlib import Path
from seed import api
import bootstrap
src = 'fn f(x:u32)->u32{return 1+x*2}'
try:
    api.compile_v0(src)
except ValueError as e:
    print(e)  # byte 27: ...
for rules in (None, Path('language/v1_precedence_flipped.fool'), None):
    result, = bootstrap.run([{'source': src, 'xs': [3, 2147483648]}], rules)
    print(result['values'])  # [7, 1] → [8, 2] → [7, 1]
    legacy, = bootstrap.run_legacy([{'source': src}], rules)
    print(legacy['ir'])      # 旧式木が必要な比較用の明示的な互換入口
PY
```

この例は GPU と Lean を使わず、`bootstrap.run` は C0 で作った Stage1 コンパイラを `host10.mjs` と ABI v2 で呼ぶ。旧 `ir`/`post`/トークンが必要な比較は `run_legacy`、`document=True` の独立宣言契約は `run_document` を明示的に使う（[docs/DRAFT12-ABI.md](docs/DRAFT12-ABI.md)）。ABI v2・配布物・純粋性の確認コマンドは [bootstrap/README.md](bootstrap/README.md) と [docs/STATUS.md](docs/STATUS.md)。
生ソースを GPU に送る経路と、型付き IR を WGSL にする経路を両方試すには `python -m unittest -v test_integration.Hardware` を実行する。
LSP サーバーは `python -m tooling.lsp` で起動し、標準入出力で JSON-RPC を受け付ける。
自動クライアントで試すには `python -m unittest -v test_integration.Editor` を使う。

## 確認環境

| 対象 | 今回の環境 | 用途 |
|---|---|---|
| OS、CPU | macOS 26.5.2、arm64、Apple M4、論理 CPU 10 | ホスト、CPU 比較 |
| Python | 3.13.18、最適化なし | 試験と連携。原実験は Python 3.10 以上。 |
| MoonBit | moon 0.1.20261126、moonc v1.0.0-rc1+3c0520448 | C₀ の native ビルド |
| WABT、Node | wasm-validate 1.0.42、Node 26.15.1 | Wasm の静的検証と独立ランタイムでの実行 |
| WebGPU | wgpu 0.33.0、NumPy 2.5.5、Metal、Apple M4 IntegratedGPU | GPU 解析、Wasm モジュール生成、生成 WGSL の実行、制御フロー `mul32` の実 GPU エンドツーエンド |
| Lean | 4.24.0、標準ライブラリ | 生成した具体例と一般定理群（`Mul32`、`RedAt`、`IrSemantics`、`FlatIRRoundTrip`、`CapacityBounds`） |

`lean` は PATH 上のものを使える。
この作業環境では [Lean 4.24.0 の配布物](https://github.com/leanprover/lean4/releases/tag/v4.24.0) の arm64 macOS 版を `.cache/lean` に展開した。
処理系の配布物、仮想環境、ビルドキャッシュはソースに含めない。

## 個別実行

```sh
python fool-probe.py
python seed/tests/test_seed.py
python -m unittest discover -s frontend/tests -t . -v
python -m unittest discover -s tooling/tests -t . -v
python -m unittest discover -s gpu/compiler/tests -t . -v
python -m targets.test_targets
lean proofs/Mul32.lean
lean proofs/RedAt.lean
lean proofs/GeneratedExamples.lean
lean proofs/CapacityBounds.lean
python -m unittest -v test_integration
python -m unittest -v bootstrap.tests.test_names
python -m unittest -v bootstrap.tests.test_host10
python -m unittest -v bootstrap.tests.test_draft11_abi
python -m unittest -v bootstrap.tests.test_purity
python -m unittest -v bootstrap.tests.test_distribution
python bootstrap/tests/test_draft11_qa.py -v
python bootstrap/tests/test_draft10_qa.py --require
python qa/run_conformance.py --freeze-check-only
python qa/run_conformance.py --json logs/qa.json
python qa/mutation_check.py --json logs/mutations.json
python -m unittest -v research.e04.tests.test_e04
```

`FlatIRRoundTrip.lean` は `IrSemantics.olean` を要する。ビルド手順は [proofs/README.md](proofs/README.md) を参照。

次の二つは測定記録を更新する。
同じ環境でも時間は変動するため、同一の時間値を要求しない。

```sh
python -m research.e04.bench
python -m gpu.compiler.measure --scale full
```

E04 の [CSV](research/e04/results/e04_bench.csv) と [全サンプル](research/e04/results/e04_bench.json)、GPU の [生データ](gpu/compiler/results/measurements.json) と [工程別の表](gpu/compiler/results/measurements.md) を参照。
前者は並列化を想定した CPU 上の比較、後者は実 GPU でのホスト往復込みの測定であり、両者の比は高速化率ではない。

## Draft 11 の限界

- ABI v2 は呼び出し側の配置・容量・scratch の義務を前提とする。上限超過・過小 scratch・折り返しは失敗で、呼び出し側が範囲外を勝手に読み書きできる前提にはしない。v1 は互換経路であり、毎回 `memgrow` で成長する。旧ホスト・文書モードの独立宣言契約と CPU フロント/LSP/Formatter/Linter の受理範囲は拡張していない。
- `mload*` / `mstore*` / `memgrow` の能力分離は未実装の提案であり、通常ソースの副作用・組込みシャドウを禁止した仕様ではない。Astra の判断待ち。
- 配布物は Node で利用でき、再構築は同じ S の固定点と未見プログラムの実行で確かめる。Stage サイズ・ハッシュは実行ごとの manifest の記録であり、全入力の正しさの機械証明ではない。CI の最新状態は [docs/STATUS.md](docs/STATUS.md) を参照。
- `CapacityBounds.lean` は容量クエリの Lean モデルを証明し、Wasm の割当・ポインタ重なり・コンパイル結果の正しさは対象外。`ReturnPaths.lean` は全経路 return 判定の手書きモデルについての健全性証明で、CPU/GPU 実装との対応は独立試験で検査する。
- Draft 13 の GPU プログラム経路は `v1.fool + LF + lexer.fool`（16 関数）と `parser.fool` を含む 67 関数のコンパイルまで到達した。生成 lexer は CPU 上の Node/V8 Wasm ランタイムで実行して字句列を照合済みであり、GPU 上での lexer 実行や GPU セルフホストは未達・対象外である。`else if` チェーンは未対応（E0001）、CPU frontend/LSP/Formatter/Linter の v1/lexer 対応、Draft 14 では 67 関数 Wasm を同一 Node/V8 インスタンス上で字句解析→構文解析まで直結実行し、`v1.fool` / `lexer.fool` / `parser.fool` 全文（67 宣言・未消費 0）で CPU Stage2/Stage3・手書き golden と完全一致させた（[docs/DRAFT14-GPU-PARSER-EXEC.md](docs/DRAFT14-GPU-PARSER-EXEC.md)）。次段の `bootstrap.compiler_source()` 全文は `wasm.fool` 込みの 72 関数まで到達し、`module.fool` の `_MAX_LOCALS = 128` 超過および `driver.fool` の線形メモリプリミティブが未達。到達範囲と未達は [docs/STATUS.md](docs/STATUS.md) を正とする。
