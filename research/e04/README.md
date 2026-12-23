# E04 比較実験 ── 固定長8スロットとブロック内再走査

共有契約 1.0。草案07 第17節の測定方法と生データを示す。
仕様への追記案・判断待ち事項は [spec/proposals/E04.md](../../spec/proposals/E04.md) に置いた。
このディレクトリのコードは **研究用の Python モデル** であり、v0 実装でも GPU 実装でもない。

**差戻し対応（2026-12-23）**: `fixed_w` の記憶域が `[0] * capacity` の Python リストだったため、
伸縮できない `ctypes.c_uint32 * capacity` 配列に変更し、試験とベンチマークを再実行して
文書・生データを差し替えた。`dynamic_w`・`seq` は従来どおり Python の可変長リスト。

## 実行環境（2026-12-23、Asia/Tokyo）

- macOS 26.5.2 arm64、Apple M4
- Python 3.13.18（`fool/.venv/bin/python`、`-O` なし、`sys.flags.optimize == 0`）
- 外部パッケージなし。標準ライブラリのみ。
- 実行基点は `fool/`。

## 再現コマンド

```sh
cd fool

# 1. E03 原本の再実行（最適化なし）。E03 の比較回数が仕様の表と一致することを確認。
.venv/bin/python fool-probe.py > research/e04/results/probe_original.log

# 2. 独立試験（oracle.py の操車場法パーサと Python ast を期待値に使う）
.venv/bin/python -m unittest research.e04.tests.test_e04 -v \
  > research/e04/results/test_e04.log 2>&1

# 3. 生ベンチマーク（時間7回の中央値、メモリは別1回の tracemalloc ピーク）
.venv/bin/python -m research.e04.bench > research/e04/results/bench_e04.log 2>&1
```

2026-12-23 の実行結果:

| コマンド | 終了コード | 結果 | 所要時間の目安 |
|---|---:|---|---:|
| `fool-probe.py` | 0 | PASS（E01〜E03。E03 の比較回数9件が仕様表と一致） | 約0.5秒 |
| `unittest research.e04.tests.test_e04` | 0 | 14 tests OK | 約26秒 |
| `python -m research.e04.bench` | 0 | 式576行、前処理72行、小関数16行を出力 | 約90秒 |

## ファイル

| パス | 内容 |
|---|---|
| [impl.py](impl.py) | 共通前処理（E02/E03 の深さ計算・キー・区間木）と、動的リストスタック・ctypes 固定長スロット・ブロック内再走査・逐次基準のモデル。全キー比較を種類別に計数 |
| [bench.py](bench.py) | 6種類の式入力、2048個の小関数列、前処理のみの時間、生 JSON/CSV の出力 |
| [tests/oracle.py](tests/oracle.py) | 実装から独立した操車場法パーサ（再帰なし）。Python ast 照合用の参照も含む |
| [tests/test_e04.py](tests/test_e04.py) | 独立試験。全列挙、固定シード乱数、E03 原本との照合、空入力、添字0、番兵、容量境界 |
| [results/e04_bench.json](results/e04_bench.json) | 生データ。全時間サンプル、計数内訳、ピークメモリ、局所状態、正誤 |
| [results/e04_bench.csv](results/e04_bench.csv) | 式入力576行の要約（1行1入力×構成） |
| [results/test_e04.log](results/test_e04.log) | 独立試験のログ |
| [results/probe_original.log](results/probe_original.log) | E03 原本の再実行ログ |
| [results/bench_e04.log](results/bench_e04.log) | ベンチマーク実行ログ |

生データの SHA-256（2026-12-23 の実行）:

```text
f309e959906628aa8e9dc16a115afbe8aa99efff976258237359e3f64d39a89e  results/e04_bench.json
a8a63d5b2ec032b324f445d17038da5406e0473b0d9d3dbb71dd49221ab358fc  results/e04_bench.csv
55d8b3772afad413e9b49bd1b5a6488d8a4fbec6f12edb47ef76ff9d8443fb09  results/probe_original.log
e1f52bf25a373d7c6a01db43805913d6354a436812e0c8bab5e4b7a130271144  results/test_e04.log
```

## モデルの読み方（過大解釈を防ぐための注意）

- `dynamic_w`: E03 と同じ Python 可変長リストの単調スタック。
- `fixed_w`: 長さ `w` の **`ctypes.c_uint32 * w` 配列（伸縮不可）** を確保し、`top` と容量検査だけで
  積み下ろしする固定長スロットのモデル。リストではないので `append`/`pop` を持たず、
  容量を超える添字代入 `arr[w] = ...` は `IndexError` になる。書き込み前に `top < capacity` を
  検査し、超えたら `OverflowError`。実機 GPU の局所配列そのものではない。
  `stats["stack_storage"]` と生データの `stack_storage` 列に記憶域の種別を記録する。
- `rescan_w`: 局所スタックなし。各位置から自分のブロック内を近い側から再走査し、
  候補がなければスタック方式と **同じ区間木** で最寄りのブロックを探し、その近い端から再走査する。
- `seq`: 全体を1ブロックとする逐次基準。区間木は作らず、可変長スタックを使う。
- すべての方式で、深さ計算（E02 の排他的累積和）、キー生成、ブロック最小値の区間木の構築は
  同じコードを通る。結果は `{位置: 親位置または None}` の Python 辞書で、出力バッファへの
  書き込みはモデル化していない。
- 時間は `run_config` 全体（前処理・探索・結果辞書）の7回中央値。入力生成と oracle 照合は除外。
  生データには7回の全サンプルと最小値も保存する。共有マシンの負荷で外れ値が混じることがあるため、
  中央値だけでなくサンプルを確認できるようにした。メモリは別の1回を `tracemalloc` で測ったピークで、結果辞書を含む。固定長モデルでは1回の呼び出しごとに
  ctypes 配列を確保する費用も計上される（2048小関数では fixed_* のピークが約7 KiB、
  他は約3.5〜3.9 KiB）。時間・メモリはこの Python 環境の参考値であり、GPU や v0 の性能予測ではない。
- キー比較は実装の `keys[a] < keys[b]` などの回数。E03 の `q` と同じくくりで、
  区間木の構築（ブロック最小値 `(b-1)*m` 回と内部節点 `m-1` 回、和は `n-1`）を含む。
  `e03_q_analog` はこの互換計数で、`dynamic_w` では原本 `parents` の `q` と一致する。
- 数値の詳細な比較・反例・判断案は [spec/proposals/E04.md](../../spec/proposals/E04.md) を参照。

## 独立試験が確認した範囲

- 長さ9以下の正しい式 14,307 個を、16構成すべてで oracle と比較（228,912 件の照合）。
- 長さ11の正しい式 119,721 個を、16構成すべてで oracle と比較。
- 固定シード乱数 6,400 式（種 777, 42, 123, 20261223, 99。深さ6〜8）を16構成で比較。
- Python ast との oracle 照合 1,500 件超、不正式11件の拒否。
- 空入力・括弧だけ・空白だけの入力で全構成が `{}` を返すこと。空入力の詰め物は N=2。
- 逆走査で負の添字を読まないこと（`CheckedKeys` が範囲外で例外、`guard=True` で全構成実行）。
- 番兵 `(N+2,0,0)` が実キーより大きく、詰め物や括弧位置が結果に現れないこと。
- 固定長記憶域が非伸縮であること: `new_fixed_stack(w)` が `ctypes.Array`、`len == w`、
  `sizeof == 4*w`、`append`/`pop` なし、`arr[w] = ...` で `IndexError`。`dynamic_w` は
  `Python list (dynamic)`、`fixed_w` は `ctypes.c_uint32 * w (non-resizable)` と記録されること。
- 容量境界: `'x' * w` で `max_stack == w`、容量 `w-1` で `OverflowError`（変更後も同じ）。
  正しい式でも観測最大を使い切る証人で容量を1減らすと溢れること
  （例: 幅8の `x*x*x*x*(x)` は最大5、容量4で `OverflowError`）。
- 固定長モデルが動的参照と同じ結果・同じ計数になること（乱数200式×5幅）。
- E03 の3入力×6幅で、動的モデルの結果と計数が原本と全件一致すること。
  仕様 E03 表の9件（平坦/右入れ子/深い括弧 × 幅1/8/N）も一致。

## 未実行・限界

- v0 での実行、MoonBit Seed との接続、GPU（実機・ソフトウェアアダプタとも）での実行は未実施。
  E04 の数値はすべて逐次 Python のモデル計測。
- 実際のスレッド同期・dispatch・barrier は計測していない。同期回数は仕様案では設計上の見積りとして
  区別して記す。
- 構文検査、字句解析、シンボル解決、診断、出力バッファへの書き込みは対象外。
- 入力は E03 と同じ ASCII 部分集合（変数 x,y,z、演算子 +,*、括弧、詰め物）。空白は番兵として扱うが、
  正しい式の oracle は空白を拒否するため、ベンチマーク入力に空白は使っていない。
- 外部一次資料は Pareas の公開 README と修士論文の書誌情報まで確認した。論文本文は
  取得できなかった（theses.liacs.nl が HTTP 502）。詳細は仕様案の一次資料節を参照。
