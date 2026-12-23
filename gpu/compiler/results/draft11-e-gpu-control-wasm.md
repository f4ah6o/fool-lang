# Draft 11 task-4 evidence: GPU control-flow Wasm encoder + unmodified mul32

Generated: 2026-12-23T14:31:53+0900

- Adapter: **Apple M4**, backend **Metal**, adapter_type **IntegratedGPU** (real GPU, not software).
- Source: `language/v1.fool` lines 88–96, 153 bytes, sha256 `1370c01339d141343a61d7b7dc9b687dde91e967cf86fdeafc1930fe716099cc`, unmodified=True.
- Module: 116 bytes, sha256 `990433418a19aa46e66b106bf2b8d94cf17e31f30cf7a6503aba48511f04e1e2`, bytes equal independent CPU reference: **True**; wasm-validate: **VALID**; dispatches: 13.
- Node/V8 executed **1200 pairs** against arbitrary-precision `(a*b)&0xffffffff`: **1200/1200 PASS**, mismatches=0 (includes 0, 1, 2^31, 2^32-1, high-bit values and fixed-seed random).
- Work split: `gpu_computed` lists GPU kernels (tokenize/parse/typecheck/control lowering, instruction lengths/ULEB/SLEB, prefix scans, offsets, totals, instruction bytes, locals declaration, type/function/memory/export/code sections, full module bytes); `cpu_computed` = WebGPU host duties only (buffer allocation/upload of GPU-produced plan arrays, dispatch encoding, readback). The CPU reference builder (`wasm_wgsl.ctrl_reference_module`) is test-only and was not called on the GPU path.

## Timings (wall clock, ms, includes transfers)

- cold first call: 6033.998 ms; warm median: 36.133 ms (min 34.342, max 40.789); samples: [6033.998, 40.789, 35.991, 36.133, 37.159, 36.045, 37.605, 34.995, 36.763, 34.342, 34.604, 37.564]
- encoder stage host-observed ms (fresh): `{"control_ops": 0.049459, "scan_u32": 0.078875, "control_offsets": 0.015416, "control_totals": 0.024208, "control_bytes": 0.01675, "scan_body_entries": 0.0005, "control_frame_plan": 0.023417, "scan_export_entries": 0.000208, "control_frame_functions": 0.022416, "control_frame_bodies": 0.025291, "submit": 0.082625, "total_encode": 0.354708}`
- encoder dispatches fresh: 13
- Note: GPU hardware timestamps are not used; stage_ms measure host dispatch-encoding time, not GPU kernel time.

## Boundary sources (GPU frontend + encoder + Node)

```json
{
  "compile": {
    "if_else": {
      "status": "ok",
      "module_size": 63,
      "validate_ok": true,
      "validate_msg": ""
    },
    "for_zero": {
      "status": "ok",
      "module_size": 94,
      "validate_ok": true,
      "validate_msg": ""
    },
    "for_32": {
      "status": "ok",
      "module_size": 94,
      "validate_ok": true,
      "validate_msg": ""
    },
    "ops": {
      "status": "ok",
      "module_size": 62,
      "validate_ok": true,
      "validate_msg": ""
    },
    "cmp": {
      "status": "ok",
      "module_size": 148,
      "validate_ok": true,
      "validate_msg": ""
    }
  },
  "execution": {
    "if_else": [
      7,
      9,
      9
    ],
    "for_zero": [
      0
    ],
    "for_32": [
      496
    ],
    "ops": {
      "cases": [
        [
          3,
          255,
          1
        ],
        [
          4294967295,
          255,
          31
        ],
        [
          305419896,
          15,
          4
        ]
      ],
      "got": [
        3,
        0,
        0
      ],
      "expected": [
        3,
        0,
        0
      ]
    },
    "cmp": {
      "cases": [
        [
          1,
          1
        ],
        [
          1,
          2
        ],
        [
          2,
          1
        ],
        [
          0,
          4294967295
        ]
      ],
      "got": [
        3,
        3,
        3,
        3
      ],
      "expected": [
        3,
        3,
        3,
        3
      ]
    }
  }
}
```

## Injected-plan tests (separate from end-to-end)

`gpu/compiler/tests/test_control_wasm.py` has 10 injected-plan encoder tests (hand-written plans, clearly marked NOT end-to-end) and 1 end-to-end unmodified mul32 test; all 11 passed on the real GPU.

## Disassembly (wasm2wat)

```wat
(module
  (type (;0;) (func (param i32 i32) (result i32)))
  (func (;0;) (type 0) (param i32 i32) (result i32)
    (local i32 i32 i32)
    i32.const 0
    local.set 2
    i32.const 0
    local.set 3
    i32.const 32
    local.set 4
    block  ;; label = @1
      loop  ;; label = @2
        local.get 3
        local.get 4
        i32.ge_u
        br_if 1 (;@1;)
        local.get 1
        local.get 3
        i32.shr_u
        i32.const 1
        i32.and
        i32.const 1
        i32.eq
        if  ;; label = @3
          local.get 2
          local.get 0
          local.get 3
          i32.shl
          i32.add
          local.set 2
        end
        local.get 3
        i32.const 1
        i32.add
        local.set 3
        br 0 (;@2;)
      end
    end
    local.get 2
    return
    unreachable)
  (memory (;0;) 1)
  (export "mul32" (func 0))
  (export "memory" (memory 0)))

```
