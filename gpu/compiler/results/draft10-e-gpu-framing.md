# Draft 10 E: GPU-written Wasm module framing — measurements

- Environment: macOS-26.5.2-arm64-arm-64bit-Mach-O / arm64, Python 3.13.18
- Adapter: Apple M4 / backend Metal / IntegratedGPU
- Command: `.venv/bin/python -m gpu.compiler.framing_measure`
- Rule table: `seed.api.load_rules()`
- Timing: wall-clock median of the complete real-GPU `wasm_plan` call (warm; 7 runs). Not a speed-up claim.

## Framing boundary cases

| case | note | functions | expr bytes | module bytes | frame disp. | total disp. | median ms | module == CPU reference | sha256 (first 16) |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| contract_example | single function, small module | 1 | 8 | 55 | 5 | 15 | 25.19 | PASS | `25b2080ac82fd406` |
| body_len_127 | expr 125 bytes -> body_len 127 (1-byte body ULEB) | 1 | 125 | 173 | 5 | 17 | 25.495 | PASS | `d574a615ce5d67f5` |
| body_len_128 | expr 126 bytes -> body_len 128 (2-byte body ULEB) | 1 | 126 | 175 | 5 | 17 | 25.269 | PASS | `4476babb88b9f4d3` |
| code_payload_127 | code payload 127 bytes (1-byte section ULEB) | 1 | 123 | 170 | 5 | 17 | 26.477 | PASS | `ff091f70579a99e0` |
| code_payload_128 | code payload 128 bytes (2-byte section ULEB) | 1 | 124 | 172 | 5 | 17 | 27.392 | PASS | `4c6339a9ecfb2bf5` |
| export_payload_127 | export name len 114 -> export payload 127 | 1 | 5 | 165 | 5 | 14 | 28.514 | PASS | `3c9370298bdce5b6` |
| export_payload_128 | export name len 115 -> export payload 128 | 1 | 5 | 167 | 5 | 14 | 25.544 | PASS | `b2e99523deddfe3e` |
| export_name_len_127 | export name length ULEB boundary 127 | 1 | 5 | 179 | 5 | 14 | 25.799 | PASS | `6e279946cd9c3390` |
| export_name_len_128 | export name length ULEB boundary 128 | 1 | 5 | 181 | 5 | 14 | 25.48 | PASS | `83e74bf9541427ff` |
| functions_126 | function payload 127; export index < 128 | 126 | 630 | 1947 | 19 | 35 | 33.348 | PASS | `f024a61a77404076` |
| functions_127 | function payload 128; export index < 128 | 127 | 635 | 1965 | 19 | 35 | 29.908 | PASS | `fa72bdb979f11a2a` |
| functions_128 | vector count 128 ULEB 2 bytes; export index 127/128 | 128 | 640 | 1983 | 19 | 35 | 27.792 | PASS | `ca09a57a780ec046` |
| functions_129 | export index 128 needs 2-byte ULEB | 129 | 645 | 2000 | 21 | 37 | 27.747 | PASS | `c21d4d153938b659` |
| memory_named_function_second | memory export renamed $memory | 3 | 15 | 84 | 9 | 20 | 25.5 | PASS | `051537d58ee5141f` |
| long_name_1000 | source-byte-sized name with only 13 tokens | 1 | 5 | 1053 | 5 | 14 | 25.772 | PASS | `e921d0d014d74b2a` |
| u32_literal_boundaries | SLEB width boundaries inside framed bodies | 8 | 27 | 138 | 11 | 23 | 25.239 | PASS | `bfa385a0e0c5ab6b` |

All modules above were produced with `status=ok`, `bytes_emitted=true`, `module_framed=true`; every byte was written by the GPU `wasm_frame_*` kernels and read back by the host.

## CPU/GPU diagnostic comparison (observed)

| source | GPU | CPU | GPU plan |
|---|---|---|---|
| `fn f(x:u32)->u32{return 1+x*}}` | E0001 [28,28) e | E0001 [28,28) e, E0001 [29,30) e | rejected |
| `fn f(x:u32)->u32{return 1+x)}}` | E0001 [27,27) e | E0001 [27,27) e, E0001 [29,30) e | rejected |
| `fn f(x:u32)->u32{return 1+x*} fn g(y:u32)->u32{return y*}}` | E0001 [28,28) e, E0001 [56,56) e | E0001 [28,28) e, E0001 [56,56) e, E0001 [57,58) e | rejected |
| `fn f(x:u32)->u32{return 1++2}` | E0001 [26,27) e, E0001 [27,27) e | E0001 [26,27) e, E0001 [27,27) e | rejected |
| `fn f(x:u32)->u32{return true+1}` | E0002 [24,28) e | E0002 [24,28) e | rejected |
| `fn f(x:u32)->u32{return 1+x*4294967296}` | E0004 [28,38) e | E0004 [28,38) e | rejected |
| `fn f(x:u32)->u32{return 1+x*2} fn f(y:u32)->u32{return y}` | E0005 [34,35) e | E0005 [34,35) e | rejected |
| `fn f(x:u32)->u32{return x} // tail` | E0001 [27,28) e | — | rejected |
| `fn f(x:u32)->u32{return x} /* tail */` | E0001 [27,28) e | — | rejected |
| `fn f(x:u32)->u32{return x*1}` | — | W0001 [24,27) w | ok |
| `fn f(x:u32)->u32{return x} é` | E0001 [27,28) e | E0001 [27,29) e | rejected |

`e` = error, `w` = warning. GPU positions are UTF-8 byte offsets; CPU positions are code-point offsets.

## Valid input range

- GPU: ASCII subset without comments; u32 one-argument functions, decimal u32 literals, `+`/`*`, parentheses, variables, bool literal type errors. Comments are rejected as `E0001`; `W0001` is not emitted; non-ASCII diagnostic ranges are byte-based. Diagnostics suppress lowering/framing (`status=rejected`, no module).
- CPU reference (`frontend.analyze` + `wasm_wgsl`): same core subset, but comments are trivia and `W0001` is emitted as a warning; error diagnostics use code-point offsets and recover multiple errors inside one function. The CPU reference is used only for comparison and GPU-free reproduction, not as a source of bytes for the GPU path.

See `gpu/compiler/tests/test_wasm_framing.py` (F01–F08) for the assertions behind these records.
