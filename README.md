# fool-lang

A minimal, data-driven programming language whose compiler is **self-hosted in WebAssembly** (`Stage2 === Stage3`, zero imports), **bootstrapped natively on GPUs via WebGPU compute shaders** (`WebGPU(S) -> G0 -> G1 === Stage2 === Stage3`), and **backed by Lean 4 formal proofs**.

**[Live Interactive Demo (WebGPU + In-Browser GPU Bootstrap & Self-Hosting)](https://f4ah6o.github.io/fool-lang/)**

---

## Highlights

- **GPU-Native Multi-Function Compiler (`gpu/compiler/`)**
  Raw UTF-8 source text is tokenized, sized per function via GPU capacity estimation (`_WGSL_CAP`) and exclusive prefix sums, parsed, type-checked, call-graph-resolved (parallel call scan + bitset transitive closure for recursion detection), all-paths return-analyzed, and encoded into a validated WebAssembly 1.0 module **entirely in WGSL compute shaders**.
  - Compiles unmodified [`language/v1.fool`](language/v1.fool) (8 functions, forward references, distinct signatures) into a **681-byte** canonical Wasm module on GPU.
  - Compiles the full unmodified **203-function self-hosted compiler `S`** (6,827 lines, 324,257 bytes) — including `bool`, `[u32]` array ABI (`len`, bounds-checked `s[i]`), and 5 linear memory primitives (`mload8`, `mload32`, `mstore8`, `mstore32`, `memgrow`) — into a single **56,423-byte** Wasm module **`G0`** (SHA-256 `a571188f…`) on WebGPU.
  - Executing **`G0(S) -> G1 -> G2 -> G3`** in Node.js reaches the exact raw-byte fixed point: **`G1 == G2 == G3 == CPU Stage2 == CPU Stage3`** (**85,233 bytes**, SHA-256 `50af6458…`).
  - *Scope note*: Draft 15's 203-function GPU bootstrap in CI was verified on the Vulkan software adapter (`llvmpipe`, `adapter_type='CPU'`), and executing `G0`/`G1`/`G2` runs in the Node.js Wasm runtime (not GPU self-execution).
- **Self-Hosted Zero-Import Wasm Compiler (`bootstrap/`)**
  6,827 lines of `.fool` compile to an **85,233-byte** standalone WebAssembly module with a raw-byte-identical fixed point (`Stage2(S) === Stage3`, SHA-256 `50af6458…`).
  - **ABI v2**: caller-owned linear memory (`input` / `workspace` / `scratch`, 8-byte aligned, disjoint), **0 internal `memory.grow`**, and bit-identical output even when scratch memory is poisoned with `0xA5`, `0xFF`, or random noise.
  - **Node-only distribution**: runs with just `node`, `compiler.wasm`, `compiler.fool`, and `launcher.mjs` — no Python or MoonBit required at runtime.
  - **Experimental Capability Purity Profile**: inspects emitted Wasm opcodes (`0x28..0x40`) and propagates taint across the call graph (`0x10 call`) so memory access cannot hide behind function-name shadowing.
- **Data-Driven Language Rules (`language/v1.fool`)**
  Operator precedence, associativity, and typing rules are defined as executable `.fool` functions rather than hardcoded compiler tables. Flipping the rule table changes the compiled output without modifying compiler code.
- **Formal Verification (`proofs/`)**
  Machine-checked Lean 4.24.0 proofs covering shift-and-add multiplication (`Mul32`), table reduction (`RedAt`), all-paths return analysis (`ReturnPaths`), flat IR semantics and round-trip (`IrSemantics`, `FlatIRRoundTrip`), and both ABI v2 linear-memory & per-function exclusive prefix-sum non-overlap bounds (`CapacityBounds`).

---

## Architecture

```
                         ┌───────────────────────────┐
                         │     language/v1.fool      │
                         │  (executable rule tables) │
                         └─────────────┬─────────────┘
                                       │
          ┌────────────────────────────┼────────────────────────────┐
          ▼                            ▼                            ▼
┌───────────────────┐      ┌───────────────────────┐      ┌───────────────────┐
│  Self-Hosted Wasm │      │  WebGPU WGSL Compiler │      │   Lean 4 Proofs   │
│    (bootstrap/)   │      │    (gpu/compiler/)    │      │     (proofs/)     │
│                   │      │                       │      │                   │
│  C0(S) -> Stage1  │      │  tokenize + _WGSL_CAP │      │  Mul32            │
│  S1(S) -> Stage2  │      │  prefix-sum buffers   │      │  ReturnPaths      │
│  S2(S) == Stage3  │      │  call scan + closure  │      │  CapacityBounds   │
│  (85,233 B, 0 imp)│      │  S -> G0 (56,423 B)   │      │  FlatIRRoundTrip  │
└─────────▲─────────┘      └───────────┬───────────┘      └───────────────────┘
          │                            │
          └──── G0(S) -> G1 == G2 == G3 == Stage2/3 (85,233 B) ────┘
```

---

## Quick Start

### 1. Try in the Browser (Zero Setup)

Open **[https://f4ah6o.github.io/fool-lang/](https://f4ah6o.github.io/fool-lang/)** in a WebGPU-capable browser (Chrome, Edge, Safari) to:
1. Compile unmodified `language/v1.fool` (8 functions → 681 B), `[u32]`/`bool` slices, and linear memory primitives directly on your GPU and execute all exports live.
2. Stress-test ABI v2 dirty-scratch invariance and the Wasm-opcode capability purity profile.
3. Compile the full 203-function compiler source `S` (324 KB) on your browser GPU into `G0` (56,423 B) and run `G0(S) -> G1 === Stage2` (or `Stage2(S) === Stage3`) byte-for-byte in your browser.

### 2. Reproduce the Self-Hosted Fixed Point Locally

**Prerequisites**: Python 3.13+, Node.js 20+, `wabt` (`wasm-validate`), and MoonBit (for Seed `C0`).

```bash
# Build Stage1 -> Stage2 -> Stage3 and verify raw-byte fixed point
python -m bootstrap.stage

# Run the full test suite
pytest
```

### 3. Run the Standalone Node-Only Compiler (No Python / MoonBit)

```bash
# Build the 3-file standalone bundle (compiler.wasm, compiler.fool, launcher.mjs)
python -m bootstrap.dist --out ./dist

# Recompile the compiler with itself using only Node.js
node ./dist/launcher.mjs \
  --wasm ./dist/compiler.wasm \
  --source ./dist/compiler.fool \
  --out ./dist/rebuilt.wasm

cmp ./dist/compiler.wasm ./dist/rebuilt.wasm && echo "Stage2 == Stage3: identical bytes"
```

### 4. Compile `language/v1.fool` or Full Compiler `S` on WebGPU (Python + `wgpu`)

```bash
python - << 'EOF'
import json
from pathlib import Path
import bootstrap
from gpu.compiler.program_wasm import program_compile

rules = json.loads(Path("frontend/fixtures/v1_rules.json").read_text(encoding="utf-8"))

# 1. Unmodified language/v1.fool (8 functions -> 681 B)
v1 = Path("language/v1.fool").read_text(encoding="utf-8")
r_v1 = program_compile(v1, rules)
print(f"v1.fool: status={r_v1['status']} size={r_v1['module_size']} B sha256={r_v1['module_sha256']}")

# 2. Full 203-function self-hosted compiler S -> G0 (56,423 B)
r_g0 = program_compile(bootstrap.compiler_source(), rules)
print(f"G0 (S):  status={r_g0['status']} size={r_g0['module_size']} B sha256={r_g0['module_sha256']}")
EOF
```

---

## Repository Layout

| Directory | Role |
| :--- | :--- |
| `language/` | Core language definitions and executable rule tables (`v1.fool`) |
| `bootstrap/` | Self-hosted `.fool` compiler sources (203 fns), ABI v2 host (`host10.mjs`), stage runner, and Node-only `dist` |
| `gpu/compiler/` | WebGPU WGSL compute-shader frontend (`program_ir.py`, `wgsl.py`) and Wasm encoders (`program_wasm.py`, `wasm_wgsl.py`) |
| `proofs/` | Lean 4 formal proofs (`CapacityBounds.lean`, `ReturnPaths.lean`, `Mul32.lean`, `FlatIRRoundTrip.lean`, etc.) |
| `qa/` | Independent differential & mutation QA suites (`draft15_independent.py`, etc.) |
| `frontend/` | Expression frontend, fixtures, LSP/formatter/linter experiments |
| `docs/` | Architecture Decision Records, draft specs, QA reports, and current status ([`docs/STATUS.md`](docs/STATUS.md)) |
| `tests/` | End-to-end, conformance, ABI v2, purity, and GPU verification suites |

---

## Current Scope & Roadmap

| Area | Status | Notes |
| :--- | :--- | :--- |
| **Self-hosted Wasm (`bootstrap/`)** | Verified | 85,233 B, `Stage2 === Stage3`, ABI v2 default, zero imports |
| **GPU Compiler (`gpu/compiler/`)** | Draft 15 Complete | Compiles 203-fn full compiler `S` → `G0` (56,423 B) → `G1==G2==G3==Stage2/3` (85,233 B); CI verified on `llvmpipe` (hardware GPU verification next) |
| **Capability Purity Profile** | Experimental | Wasm opcode (`0x28..0x40`) + call-graph taint check (`program` vs `compiler`) |
| **Formal Proofs (`proofs/`)** | Verified | Lean 4.24.0 (`CapacityBounds` incl. prefix-sum non-overlap, `ReturnPaths`, `Mul32`, `RedAt`, `IrSemantics`, `FlatIRRoundTrip`) |
| **Editor Tooling (`frontend/`)** | Prototype | Currently expression-only; control-flow & multi-function parity planned |

For detailed design notes, benchmark measurements, and milestone tracking, see [`docs/STATUS.md`](docs/STATUS.md).
