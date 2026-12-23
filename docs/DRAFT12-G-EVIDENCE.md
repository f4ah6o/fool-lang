# Draft 12 G evidence — Lean return-path soundness and tool status

## Lean (executed, PASS)

- File: [proofs/ReturnPaths.lean](../proofs/ReturnPaths.lean)
- Command: `lean proofs/ReturnPaths.lean` with Lean 4.24.0; exit 0.
- Log: [proofs/logs/ReturnPaths.lean.log](../proofs/logs/ReturnPaths.lean.log)
- No `sorry`, `admit`, or user-declared axiom in the file.
- Main theorem: `Fool.ReturnPaths.alwaysReturns_sound`. `#print axioms` reports
  only `[propext]`.
- Model: a small statement language (`ret`, `assign`, `seq`, `ite` with optional
  `else`, `forLoop`). `alwaysReturns` mirrors the CPU driver / GPU frontend
  rules: `ret` true; `assign` false; `seq a b` = `alwaysReturns a ||
  (!alwaysReturns a && alwaysReturns b)`; `if` without else false; `if/else`
  both arms; `for` false. `WF` forbids a statement after a definitely returning
  statement. `Run` is a big-step relation (`true` = returned, `false` = fell
  through); loops may stop with zero iterations. The theorem proves: on a
  well-formed statement, `alwaysReturns s = true` implies no finite `Run`
  falls through.
- Limits: this is a hand-written model. It does not prove correspondence with
  the Wasm driver or WGSL shader, does not cover completeness, and does not
  model diagnostics, positions, type checking or expression evaluation.

## CPU frontend / LSP / Linter / Formatter (not completed)

- Baseline (before any Draft 12 tool changes): frontend tests 53 OK, tooling
  tests 43 OK. `frontend.analyze(mul32)` = 7 E0001, first at byte (17,18) `b`
  (the `: u32` parameter annotation). `frontend.analyze(v1.fool)` = 226 E0001,
  first at byte (567,568) `)`.
- CLI `check`/`format`/`lint` returned 0 and `format` left both inputs
  unchanged (non-destructive) in the baseline probe.
- No CPU frontend/LSP/Linter/Formatter extension was merged in this revision;
  the Draft 10 expression-only acceptance range remains. v1.fool acceptance by
  the CPU frontend/LSP/Formatter/Linter is therefore **未実行/未達**, not PASS.
