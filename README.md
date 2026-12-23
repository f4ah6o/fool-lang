# fool-lang ｜ 草案09 実装

前版の規則から次版の解析・実行・編集支援・GPU 解析・Lean 検証までを、u32 の加算と乗算を題材に縦断して確かめる言語処理系の試作である。
現在の実装と照合した仕様は [spec/fool-spec.md](spec/fool-spec.md)、共有 API と診断は [spec/CONTRACT.md](spec/CONTRACT.md)、設計判断は [spec/ADR.md](spec/ADR.md)、試験と実装の対応は [spec/TRACE.md](spec/TRACE.md)、最新の実測と未達は [docs/STATUS.md](docs/STATUS.md) にある。
草案06の原本と過去の実験記録は [original/](original/) と [logs/](logs/) に保持し、再実行で上書きしない。

## 最短の実行例

リポジトリのルートで、Python 仮想環境と必要なツールを用意して実行する。

```sh
python -m tooling.cli check <<'EOF'
fn f(x:u32)->u32{return 1+x*2}
EOF
.venv/bin/python qa/run_conformance.py --freeze-check-only
.venv/bin/python qa/check_links.py
python -m bootstrap.stage --json   # Stage1/2/3。現在は成功・Stage2/3 生バイト一致
```

全群の入口は `python check.py` である。終了値 0 は全群成功、1 は失敗、77 は失敗なしで未実行ありを表す。GPU 実機、Lean、MoonBit、Node、WABT が揃わない環境では該当群を未実行として扱い、成功に読み替えない。

## 構成

| パス | 役割 |
|---|---|
| `frontend/` | CPU の字句・構文・型解析、Formatter、Linter、深さ 1,024 の明示上限 |
| `tooling/` | CLI と stdio LSP。`didChange` の原子的公開と UTF-16 位置変換を含む |
| `targets/` | 契約 1.0 の IR を検証し、Wasm・WGSL・Lean の 3 出力と評価を行う |
| `seed/`、`bootstrap/`、`language/` | MoonBit 製の最小 Seed C0、fool 製の次版コンパイラ、規則表、Stage1/2/3 再現ランナー。Draft 09 で Stage2/3 が一致し、Node だけで再構築できる |
| `gpu/compiler/` | 生ソースを実 GPU の WGSL で解析する経路と、GPU 上の Wasm 後置配置・命令バイト生成（セクション枠は CPU） |
| `conformance/`、`qa/` | 凍結した独立期待値、適合試験、変異試験、リンク検査、P1 独立回帰 |
| `proofs/` | Lean 4 の既存証明。対象範囲と未証明範囲は [proofs/README.md](proofs/README.md) に明記 |
| `spec/`、`docs/` | 仕様、共有契約、設計判断、対応表、現在の状態 |
| `logs/`、`original/` | 過去の実測証跡と草案06の原本。追跡ファイルとして保持する |

**実機と代替経路の区別**: WGSL の実行は wgpu が選ぶ実 GPU アダプタで行い、アダプタ種別を記録する。ソフトウェアアダプタや GPU なしは実機証跡として扱わない。Wasm は Node の V8 と WABT で独立に検証・実行する。Lean は実際のカーネルで検査する。GPU 上で命令バイトまで計算するが、Wasm モジュールのセクション枠・セクション長・export 名・locals・end は CPU が付けるため、完全な GPU モジュール生成とは呼ばない。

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
    print(result['ir'], result['values'])  # [7, 1] → [8, 2] → [7, 1]
PY
```

この例は GPU と Lean を使わずに [v0 で書いた解析器と Wasm 生成器](bootstrap/README.md) を呼ぶ。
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
| WebGPU | wgpu 0.33.0、NumPy 2.5.5、Metal、Apple M4 IntegratedGPU | GPU 解析と生成 WGSL の実行 |
| Lean | 4.24.0、標準ライブラリ | 生成した具体例と二つの一般定理群 |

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
python -m unittest -v test_integration
python qa/run_conformance.py --freeze-check-only
python qa/run_conformance.py --json logs/qa.json
python qa/mutation_check.py --json logs/mutations.json
python -m unittest -v research.e04.tests.test_e04
```

次の二つは測定記録を更新する。
同じ環境でも時間は変動するため、同一の時間値を要求しない。

```sh
python -m research.e04.bench
python -m gpu.compiler.measure --scale full
```

E04 の [CSV](research/e04/results/e04_bench.csv) と [全サンプル](research/e04/results/e04_bench.json)、GPU の [生データ](gpu/compiler/results/measurements.json) と [工程別の表](gpu/compiler/results/measurements.md) を参照。
前者は並列化を想定した CPU 上の比較、後者は実 GPU でのホスト往復込みの測定であり、両者の比は高速化率ではない。
