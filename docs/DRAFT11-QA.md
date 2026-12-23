# Draft 11 独立 QA 記録

## 範囲と再現

担当 F（qa-draft11）が、実装者テストから独立した
[`bootstrap/tests/test_draft11_qa.py`](../bootstrap/tests/test_draft11_qa.py) を新規に作成し、
実コンパイラ Wasm と [`bootstrap/host10.mjs`](../bootstrap/host10.mjs) で検証した。
実装・既存テスト・凍結入力は編集していない。コミットや push も行っていない。

```sh
python3 bootstrap/tests/test_draft11_qa.py -v
# あるいは事前に生成したコンパイラ Wasm を指定:
FOOL_QA_COMPILER=/path/to/compiler.wasm python3 bootstrap/tests/test_draft11_qa.py -v
```

テストは標準ライブラリの `unittest` と Node の `WebAssembly`、WABT の `wasm-validate` だけを使う。
`bootstrap.abi`、Stage ランナー、実装固有の QA ヘルパー、Python フロントエンドは読み込まない。
コンパイラの取得だけは汎用ビルダー `bootstrap.compiler()` または明示的オーバーライド
`FOOL_QA_COMPILER` に限定した。独立した任意精度 Python モデルは
`workspace_required(n) = 0xffffffff (n > 4194304), 96 + 24*n (それ以外)`、
`scratch_required(n) = 0xffffffff (n > 4194304), 672 + 386*n (それ以外)` である。
Node のカスタムハーネスはバイト配置、ガード、Wasm export 呼び出し、結果の読み出しだけを担う。

## 結果（2026-12-23、最終再実行）

| 群 | 状態 | 件数・実測 |
|---|---|---:|
| `CapacityModel` | **PASS** | 1 test、境界と乱数を合わせて **83 lengths**。workspace/scratch 両 export が独立モデルと全件一致。問い合わせ後の線形メモリは 1 ページのまま |
| `InvalidAndGuards` | **PASS** | 4 tests。長さ超過・u32 wrap 入力/ワークスペース/スクラッチ・scratch 過小の 7 要求が status 3、メモリ不増・ガード未破壊。capacity 0/1/8/16/31 と 32/必要直前は status 1、必要長は PROBE 118 / SMALL 118 / LARGE 169 bytes、ちょうど 32+必要長で成功 |
| `ReuseAndMemory` | **PASS** | 4 tests。**同一 host10 プロセス・同一インスタンスで 1,227 回**（必須 1,000 回超）の混合呼び出し。全件を新規インスタンスの結果と照合 |
| `DistributionOnly` | **PASS** | 1 test。配布物のみを新規の空ディレクトリへコピーし、Node で S を再構築。**85,233 bytes が配布 compiler.wasm と生バイト一致**（SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）。未見プログラムの値 [5, 26, 10405, 1] を独立計算と一致。欠落 Wasm は exit 2、空 PATH でも Node 直接実行は exit 0 |
| `GpuControl` | **PASS**（2026-12-23 再実行） | 1 test。実 GPU の Metal アダプタ（Apple M4、IntegratedGPU）で、未改変の `language/v1.fool` の `mul32` を GPU 制御 Wasm API でコンパイル。モジュール 116 bytes、SHA-256 `990433418a19aa46e66b106bf2b8d94cf17e31f30cf7a6503aba48511f04e1e2`、`wasm-validate` 成功。境界 10 組 + 固定乱数 1,100 組 = **1,110 組**の積の下位 32 ビットを Python 任意精度と全件比較し一致。Node 実行を確認。コンパイル実測 5.545 秒 |

最終コマンドは終了値 **0**、`Ran 11 tests in 78.178s`、`OK`（skip なし）。
CPU 必須の 10 tests と GPU の 1 test の計 **11 tests が PASS** である。
GPU の再実行は `.venv/bin/python bootstrap/tests/test_draft11_qa.py --gpu-only -v` で行い、
同単独実行も終了値 0、`Ran 1 test in 5.896s`、`OK`。GPU の証跡は
`logs/draft11-qa-report.json` の `gpu_control`（1,110 組、モジュール 116 bytes、SHA-256、アダプタ、コンパイル時間）に保存した。
証跡は新規の [`logs/draft11-qa-report.json`](../logs/draft11-qa-report.json) に保存した。
このレポートには、capacity 83 件、再利用の全呼び出しのページ数・メモリ値・結果ハッシュ、
fresh インスタンス参照ハッシュ、配布物のハッシュと負の対照の終了値が入る。

### 同一インスタンスの再利用

混合系列は small valid、large valid（ループとコメントを含む）、構文/型/名前エラー、
capacity 不足（0、31、32、必要直前）、通常容量、空入力、再試行を混在させた。
`memory_before == memory_after` を全 1,227 呼び出しで確認し、入力・ワークスペース・スクラッチの
8 バイト整列と非重複も確認した。開始時 1 ページ、最大 1 ページ、最大通過後の残り **1,209 呼び出し**で
`memory.buffer.byteLength` は 65,536 bytes のまま不増。小→大→小、同一 S の 3 回反復、
異なる容量による出力位置変更、非ゼロ入力ポインタのネイティブ呼び出しも別テストで PASS。
独立実行で得た結果のハッシュは SMALL `418b6215…30a2`、LARGE `06f5ab53…30a2`、
S `50af6458…dc72`。レポートの `result_hashes` と fresh 参照のハッシュが全件一致。

### 境界とガードの確認内容

- `n = 0, 1, 2, 15, 16, 178956966, 178956967, 178956968, 4194303, 4194304, 4194305, 2147483648, 4294967294, 4294967295` と固定乱数を Wasm export に直接渡し、巨大な入力バッファを確保せずに検査した。
- 長さ超過・u32 wrap・過小 scratch の要求は、容量に巨大値（0xfffffff0 など）を手動指定しても status 3 で拒否された。宣言した入出力領域外の 0xA5 ガード、入力不変、メモリ不増を確認した。
- 全長合法な `scratch_len = scratch_required(n) - 1`、capacity 0/31/32/通常は status 3。必要ヘッダを収める capacity 32 以上では status 1 のヘッダ（必要長、0xffffffff、位置 0、status 1、予約 0）とちょうど必要容量での成功を確認した。capacity < 32 のヘッダ内容は契約上未指定なので値を要求しない。

## 残る反例・未達と注意

1. **GPU の範囲**: 仮想環境の `numpy` / `wgpu` を必要とするため、システム Python ではこの 1 test が skipped になる（製品 FAIL ではない）。`.venv/bin/python` の再実行では 11 tests すべて PASS した。実 GPU の検証は未改変 `mul32` と制御 Wasm API の範囲であり、S 全体の GPU セルフホストを主張しない。初回に 180 秒を超えて停止した試行は D/E 修正前の過渡的失敗であり、最終 PASS とは別に記録する。
2. **v1 互換経路の性質**: 旧 `compile` export は互換用に残り、旧テストの確認では呼び出しごとに `memgrow` で伸びる。v2 の `host10` は v1 export を使わず、上記の 1,227 回は不増だった。v1 自体を bounded と解釈しないこと。
3. **ハーネス開発中の一時事象**: 作業中に並行編集で `bootstrap.compiler()` が一時的に `byte 306295: operator '-' is not supported by v0` を返したが、abi-driver の修正後に再構築して全 CPU テスト PASS。実装の不具合として残していない。`DistributionOnly` は `launcher.mjs` を正式な配布名として受け入れ、旧名の `host10.mjs` も互換探索する。
4. **配布の負の対照**: 欠落 Wasm の exit 2 と空 PATH の Node 直接実行 exit 0 を確認。完全な OS コンテナ隔離、ネットワーク遮断、リポジトリ非表示はこのテストでは証明していない。`PYTHONPATH=""` は環境に設定した。
5. **最終差分**: 本 QA の変更は新規のテスト、本記録、新規レポートの 3 ファイル。他担当の未コミット変更は保持している。
