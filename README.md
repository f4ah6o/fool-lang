# fool 草案07

[言語仕様書](spec/fool-spec.md)の第11節にある u32 乗算を、前版の規則から次版の解析、実行、編集支援まで通すための試作である。
最初に [試験と実装の対応表](spec/TRACE.md)、[設計判断](spec/ADR.md)、[共有契約](spec/CONTRACT.md)、[統合記録](docs/STATUS.md) を参照できる。
原本は [original](original/) に保存した。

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
