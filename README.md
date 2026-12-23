# fool-lang

A minimal, data-driven programming language whose compiler is **self-hosted in WebAssembly** (`Stage2 === Stage3`, zero imports), **compiled natively on GPUs via WebGPU compute shaders**, and **backed by Lean 4 formal proofs**.

**[Live Interactive Demo (WebGPU + In-Browser Self-Hosting)](https://f4ah6o.github.io/fool-lang/)**

---

## Highlights

- **GPU-Native Multi-Function Compiler (`gpu/compiler/`)**
  Raw UTF-8 source text is tokenized, parsed, type-checked, call-graph-resolved (with bitset transitive closure for recursion detection), all-paths return-analyzed, and encoded into a validated WebAssembly 1.0 module **entirely in WGSL compute shaders**.
  - Compiles unmodified [`language/v1.fool`](language/v1.fool) (all 8 functions, forward references, and distinct signatures) into a single **681-byte** canonical Wasm module on GPU — byte-identical to an independent CPU reference encoder.
- **Self-Hosted Zero-Import Wasm Compiler (`bootstrap/`)**
  6,827 lines of `.fool` compile to an **85,233-byte** standalone WebAssembly module with a raw-byte-identical fixed point (`Stage2(S) === Stage3`, SHA-256 `50af6458…`).
  - **ABI v2**: caller-owned linear memory (`input` / `workspace` / `scratch`, 8-byte aligned, disjoint), **0 internal `memory.grow`**, and bit-identical output even when scratch memory is poisoned with `0xA5`, `0xFF`, or random noise.
  - **Node-only distribution**: runs with just `node`, `compiler.wasm`, `compiler.fool`, and `launcher.mjs` — no Python or MoonBit required at runtime.
  - **Experimental Capability Purity Profile**: inspects emitted Wasm opcodes (`0x28..0x40`) and propagates taint across the call graph (`0x10 call`) so memory access cannot hide behind function-name shadowing.
- **Data-Driven Language Rules (`language/v1.fool`)**
  Operator precedence, associativity, and typing rules are defined as executable `.fool` functions rather than hardcoded compiler tables. Flipping the rule table changes the compiled output without modifying compiler code.
- **Formal Verification (`proofs/`)**
  Machine-checked Lean 4 proofs covering shift-and-add multiplication (`Mul32`), table reduction (`RedAt`), all-paths return analysis (`ReturnPaths`), flat IR semantics and round-trip (`IrSemantics`, `FlatIRRoundTrip`), and ABI v2 linear-memory capacity bounds (`CapacityBounds`).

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
│  C0(S) -> Stage1  │      │  tokenize + scan      │      │  Mul32            │
│  S1(S) -> Stage2  │      │  decl + call graph    │      │  ReturnPaths      │
│  S2(S) == Stage3  │      │  program_ir frontend  │      │  CapacityBounds   │
│  (85,233 B, 0 imp)│      │  program_wasm -> 681B │      │  FlatIRRoundTrip  │
└───────────────────┘      └───────────────────────┘      └───────────────────┘
```

---

## Quick Start

### 1. Try in the Browser (Zero Setup)

Open **[https://f4ah6o.github.io/fool-lang/](https://f4ah6o.github.io/fool-lang/)** in a WebGPU-capable browser (Chrome, Edge, Safari) to:
1. Compile unmodified `language/v1.fool` (8 functions) to a 681-byte Wasm module directly on your GPU and execute all 8 exports.
2. Stress-test ABI v2 dirty-scratch invariance and the Wasm-opcode capability purity profile.
3. Recompile the 324 KB compiler source `S` inside your browser to verify `Stage2(S) === Stage3` byte-for-byte.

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

### 4. Compile `language/v1.fool` on a Real GPU (Python + `wgpu`)

```bash
python - << 'EOF'
import json
from pathlib import Path
from gpu.compiler.program_wasm import program_compile

source = Path("language/v1.fool").read_text(encoding="utf-8")
rules = json.loads(Path("frontend/fixtures/v1_rules.json").read_text(encoding="utf-8"))
res = program_compile(source, rules)
print(f"status={res['status']} size={res['module_size']} B sha256={res['module_sha256']}")
EOF
```

---

## Repository Layout

| Directory | Role |
| :--- | :--- |
| `language/` | Core language definitions and executable rule tables (`v1.fool`) |
| `bootstrap/` | Self-hosted `.fool` compiler sources, ABI v2 host (`host10.mjs`), stage runner, and Node-only `dist` |
| `gpu/compiler/` | WebGPU WGSL compute-shader frontend (`program_ir.py`, `wgsl.py`) and Wasm encoders (`program_wasm.py`, `wasm_wgsl.py`) |
| `proofs/` | Lean 4 formal proofs (`ReturnPaths.lean`, `Mul32.lean`, `CapacityBounds.lean`, `FlatIRRoundTrip.lean`, etc.) |
| `frontend/` | Expression frontend, fixtures, LSP/formatter/linter experiments |
| `docs/` | Architecture Decision Records, draft specs, QA reports, and current status ([`docs/STATUS.md`](docs/STATUS.md)) |
| `tests/` | End-to-end, conformance, ABI v2, purity, and GPU verification suites |

---

## Current Scope & Roadmap

| Area | Status | Notes |
| :--- | :--- | :--- |
| **Self-hosted Wasm (`bootstrap/`)** | Verified | 85,233 B, `Stage2 === Stage3`, ABI v2 default, zero imports |
| **GPU Compiler (`gpu/compiler/`)** | M3 Complete | Full unmodified `language/v1.fool` (8 fns → 681 B Wasm); next: `else if` chains & M4 slices/arrays for `bootstrap/lexer.fool` |
| **Capability Purity Profile** | Experimental | Wasm opcode (`0x28..0x40`) + call-graph taint check (`program` vs `compiler`) |
| **Formal Proofs (`proofs/`)** | Verified | Lean 4.24.0 (`ReturnPaths`, `Mul32`, `RedAt`, `CapacityBounds`, `IrSemantics`, `FlatIRRoundTrip`) |
| **Editor Tooling (`frontend/`)** | Prototype | Currently expression-only; control-flow & multi-function parity planned |

For detailed design notes, benchmark measurements, and milestone tracking, see [`docs/STATUS.md`](docs/STATUS.md).
