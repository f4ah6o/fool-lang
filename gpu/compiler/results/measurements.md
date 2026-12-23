# GPU コンパイラ計測結果

生成: 2026-12-23T01:25:24+09:00

## 環境

- platform: `macOS-26.5.2-arm64-arm-64bit-Mach-O` / `arm64`
- Python 3.13.18 / wgpu-py 0.33.0 / numpy 2.5.5
- adapter: device=`Apple M4` backend=`Metal` adapter_type=`IntegratedGPU`
- 規則: `seed.api.load_rules()` → `{"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}`
- 種別: 実GPU（Apple M4 統合GPU、Metal）。ソフトウェアアダプタではない。

## コールドスタート

- Engine生成（アダプタ・デバイス・規則バッファ）: 286.568 ms
- 初回 analyze（WGSLモジュール/パイプラインの遅延生成を含む）: 424.220 ms
- 初回で生成されたパイプライン数: 19

## ウォーム実行（analyze と同じ読み戻し経路、デバッグ用AST読み戻しなし）

| ケース | バイト | トークン | 関数 | dispatch | 回数 | 中央値 ms | 最小 ms | 最大 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| contract_example_30B | 30 | 17 | 1 | 29 | 50 | 18.306 | 15.444 | 24.801 |
| flat_plus_256_terms | 650 | 523 | 1 | 49 | 30 | 20.025 | 18.051 | 25.724 |
| flat_plus_1024_terms | 2532 | 2059 | 1 | 57 | 20 | 31.057 | 29.624 | 40.658 |
| flat_plus_4096_terms | 10059 | 8203 | 1 | 65 | 10 | 53.464 | 52.187 | 61.177 |
| nested_parens_256 | 538 | 525 | 1 | 49 | 30 | 17.017 | 15.724 | 23.018 |
| nested_parens_1024 | 2074 | 2061 | 1 | 57 | 20 | 23.850 | 20.996 | 27.157 |
| nested_parens_4096 | 8218 | 8205 | 1 | 65 | 10 | 32.311 | 30.725 | 37.214 |
| mixed_about_1KB | 880 | 597 | 1 | 49 | 30 | 22.921 | 20.506 | 25.150 |
| mixed_about_4KB | 3461 | 2263 | 1 | 57 | 20 | 29.517 | 27.052 | 35.020 |
| many_functions_64 | 2092 | 1088 | 64 | 57 | 20 | 21.415 | 18.596 | 25.667 |
| many_functions_512 | 17700 | 8704 | 512 | 69 | 10 | 24.783 | 23.550 | 29.655 |
| flat_plus_16384_terms | 40165 | 32779 | 1 | 73 | 5 | 147.006 | 142.185 | 162.882 |
| many_functions_2048 | 73556 | 34816 | 2048 | 77 | 5 | 43.256 | 42.797 | 65.858 |
| mixed_about_16KB | 13790 | 8929 | 1 | 65 | 10 | 48.507 | 46.034 | 69.341 |

## 内訳（各ケースの中央値、ms）

| ケース | host_setup_upload | phase1_encode_submit | phase1_readback | phase2_setup_upload | phase2_encode_submit | readback_tokens | readback_state_diags | readback_ir | 合計 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| contract_example_30B | 0.517 | 1.371 | 3.453 | 0.322 | 0.527 | 5.144 | 5.114 | 1.787 | 18.125 |
| flat_plus_256_terms | 0.263 | 1.117 | 3.311 | 0.169 | 0.276 | 6.557 | 5.001 | 3.293 | 19.907 |
| flat_plus_1024_terms | 0.270 | 1.183 | 3.282 | 0.159 | 0.232 | 12.955 | 4.949 | 7.617 | 30.837 |
| flat_plus_4096_terms | 0.191 | 0.783 | 3.295 | 0.096 | 0.142 | 28.880 | 4.862 | 15.089 | 53.170 |
| nested_parens_256 | 0.264 | 1.152 | 3.308 | 0.158 | 0.258 | 5.002 | 4.927 | 1.685 | 16.910 |
| nested_parens_1024 | 0.697 | 3.110 | 3.577 | 0.376 | 0.582 | 7.764 | 5.361 | 1.856 | 23.450 |
| nested_parens_4096 | 0.759 | 3.215 | 3.526 | 0.341 | 0.517 | 16.099 | 5.479 | 1.903 | 31.415 |
| mixed_about_1KB | 0.522 | 2.073 | 3.472 | 0.290 | 0.466 | 6.876 | 5.174 | 3.608 | 22.560 |
| mixed_about_4KB | 0.332 | 1.515 | 3.306 | 0.182 | 0.295 | 11.576 | 5.029 | 6.868 | 29.273 |
| many_functions_64 | 0.456 | 1.976 | 3.422 | 0.245 | 0.365 | 5.328 | 5.081 | 3.535 | 21.025 |
| many_functions_512 | 0.219 | 0.973 | 3.303 | 0.173 | 0.166 | 5.993 | 5.006 | 8.145 | 24.437 |
| flat_plus_16384_terms | 0.305 | 0.925 | 3.340 | 0.087 | 0.140 | 78.863 | 4.946 | 56.831 | 145.736 |
| many_functions_2048 | 0.296 | 0.967 | 3.326 | 0.277 | 0.131 | 10.230 | 5.199 | 21.589 | 42.140 |
| mixed_about_16KB | 0.198 | 0.819 | 3.280 | 0.094 | 0.145 | 26.265 | 4.910 | 11.862 | 47.398 |

## 注意

- All timings are wall-clock on the reported adapter; no CPU-vs-GPU speedup is claimed.
- phase1_encode_submit / phase2_encode_submit only encode and submit; they return before the GPU necessarily finishes.
- phase1_readback includes waiting for phase 1 GPU completion plus transfer of meta/func_starts.
- readback_tokens is the first readback of phase 2, so it includes waiting for parse/IR/typecheck completion plus transfer.
- readback_state_diags, readback_ir are subsequent transfer/assembly costs after phase 2 has completed.
- analyze() skips the debug AST-node readback; these measurements use include_details=False, the same path as analyze().
- readback and transfer are included in total_ms.

## 関数処理順の逆転（parser / emit_ir / typecheck の invocation→関数番号を逆順）

| ケース | 関数数 | 全観測結果が正順と一致 |
|---|---:|---|
| contract_example_30B | 1 | PASS |
| flat_plus_256_terms | 1 | PASS |
| flat_plus_1024_terms | 1 | PASS |
| flat_plus_4096_terms | 1 | PASS |
| nested_parens_256 | 1 | PASS |
| nested_parens_1024 | 1 | PASS |
| nested_parens_4096 | 1 | PASS |
| mixed_about_1KB | 1 | PASS |
| mixed_about_4KB | 1 | PASS |
| many_functions_64 | 64 | PASS |
| many_functions_512 | 512 | PASS |
| flat_plus_16384_terms | 1 | PASS |
| many_functions_2048 | 2048 | PASS |
| mixed_about_16KB | 1 | PASS |
