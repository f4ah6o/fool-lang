// Node/V8 driver for Draft 14 GPU/CPU lexer + parser execution QA.
//
// Reads one JSON request from stdin and writes one JSON response to stdout.
// The driver performs NO lexical or syntactic decisions of its own: it
// marshals UTF-8 bytes and u32 arrays into the Wasm module's linear memory,
// invokes the module's exported lexer and parser functions inside the same
// instance, enforces progress/termination/canary invariants, and returns
// normalized tokens, declaration parse results, expression trees, diagnostics,
// and export call counts.
import fs from "node:fs";

const U32 = (v) => Number(v) >>> 0;
const PAGE = 65536;
const DEFAULT_CANARY = 0xdeadbeef;

function fail(message) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(message) }));
}

function runModule(input) {
  const bytes = Buffer.from(input.wasm, "base64");
  const mod = new WebAssembly.Module(bytes);
  const inst = new WebAssembly.Instance(mod, {});
  const ex = inst.exports;
  const mem = ex.memory;
  if (!(mem instanceof WebAssembly.Memory)) {
    throw new Error("module exports no memory");
  }

  const exportCalls = Object.create(null);
  function call(name, args) {
    const fn = ex[name];
    if (typeof fn !== "function") {
      throw new Error("missing export " + name);
    }
    exportCalls[name] = (exportCalls[name] || 0) + 1;
    const raw = fn(...args.map(U32));
    return U32(raw);
  }

  function ensureBytes(endByte) {
    if (endByte > 0xffffffff) throw new RangeError("Wasm address space overflow");
    if (endByte > mem.buffer.byteLength) {
      const grow = Math.ceil((endByte - mem.buffer.byteLength) / PAGE);
      if (grow > 0) mem.grow(grow);
    }
  }

  // Run one source case on this instance with configurable memory layout and
  // boundary canaries. Each put() refreshes the Uint32Array view after any
  // memory.grow so stale detached ArrayBuffer views are never used.
  function runCase(c) {
    const layout = c.layout || {};
    const mut = c.mutations || {};
    const canaryVal = layout.canary === undefined ? DEFAULT_CANARY : U32(layout.canary);
    const useCanary = layout.canary !== null;
    const baseStart = U32(layout.base || 0);
    const mode = layout.mode || "default";

    let free = mode === "high_grow" ? Math.max(baseStart, 65536 + 16) : baseStart;
    if (free % 4 !== 0) throw new Error("base must be 4-byte aligned");
    const canaries = [];
    let growCount = 0;

    function put(arr) {
      const n = arr.length;
      if (useCanary && free > 0) {
        // Leading canary word immediately before the array.
        const prePtr = free;
        free += 4;
        const prevLen = mem.buffer.byteLength;
        ensureBytes(free);
        if (mem.buffer.byteLength !== prevLen) growCount++;
        new DataView(mem.buffer).setUint32(prePtr, canaryVal, true);
        canaries.push(prePtr);
      }
      const ptr = free;
      free += n * 4;
      const tailPtr = free;
      if (useCanary) free += 4;
      const prevLen = mem.buffer.byteLength;
      ensureBytes(free);
      if (mem.buffer.byteLength !== prevLen) growCount++;
      const view = new Uint32Array(mem.buffer, ptr, n);
      for (let k = 0; k < n; k++) view[k] = U32(arr[k]);
      if (useCanary) {
        new DataView(mem.buffer).setUint32(tailPtr, canaryVal, true);
        canaries.push(tailPtr);
      }
      return [ptr, n];
    }

    function checkCanaries() {
      if (!useCanary) return { ok: true, checked: 0 };
      const dv = new DataView(mem.buffer);
      for (const addr of canaries) {
        const got = dv.getUint32(addr, true);
        if (got !== canaryVal) {
          return { ok: false, addr, expected: canaryVal, got };
        }
      }
      return { ok: true, checked: canaries.length };
    }

    const srcBytes = Buffer.from(c.source, "utf8");
    const sArr = Array.from(srcBytes);
    const src = put(sArr);
    const [sPtr, sLen] = src;

    // M1: Lexer -> parser input arrays (s, a, b, t) following bootstrap/host.mjs.
    const tokens = [];
    const starts = [];
    const ends = [];
    const symbols = [];
    const resumeTrace = [];
    let lexError = null;

    const guard = Math.max(8, sLen * 2 + 16);
    let lexSteps = 0;
    for (let i = 0; i < sLen; i++) {
      if (++lexSteps > guard) {
        lexError = "lexer progress guard exceeded";
        break;
      }
      const i2 = call("resume_at", [sPtr, sLen, i]);
      resumeTrace.push([i, i2]);
      if (i2 > sLen) {
        lexError = `resume_at returned ${i2} > len ${sLen}`;
        break;
      }
      if (i2 < i) {
        lexError = `resume_at moved backwards: ${i2} < ${i}`;
        break;
      }
      i = i2;
      if (i === sLen) break;

      const te = call("token_end", [sPtr, sLen, i]);
      if (te > sLen) {
        lexError = `token_end returned ${te} > len ${sLen}`;
        break;
      }
      if (te === 0) {
        if (mut.leak_whitespace) {
          const e = i + 1;
          const kind = call("token_kind", [sPtr, sLen, i, e]);
          const sym = call("symbol", [sPtr, sLen, i, e]);
          starts.push(i);
          ends.push(e);
          symbols.push(sym);
          tokens.push([kind, i, e]);
        }
        continue;
      }
      if (te <= i) {
        lexError = `token_end did not advance: ${te} <= ${i}`;
        break;
      }
      const kind = call("token_kind", [sPtr, sLen, i, te]);
      if (mut.drop_invalid && kind === 4) {
        continue;
      }
      const sym = call("symbol", [sPtr, sLen, i, te]);
      const st = mut.shift_span ? i + 1 : i;
      const en = mut.shift_span ? Math.min(sLen, te + 1) : te;
      starts.push(st);
      ends.push(en);
      symbols.push(sym);
      tokens.push([kind, st, en]);
    }

    if (lexError) {
      return {
        name: c.name || "",
        ok: false,
        error: lexError,
        tokens,
        symbols,
        canaries: checkCanaries(),
      };
    }

    // Allocate global token arrays (in reverse order when mode === "reverse").
    let tG, aG, bG;
    if (mode === "reverse") {
      bG = put(ends);
      aG = put(starts);
      tG = put(symbols);
    } else {
      tG = put(symbols);
      aG = put(starts);
      bG = put(ends);
    }

    // Helper: inspect expression tree [lo, hi) on a declaration slice using
    // range functions, plus whole-tail wrappers when wholeTail === true.
    function analyzeExpr(tp, ap, bp, ts, lo, hi, count, wholeTail) {
      const n = hi - lo;
      if (n <= 0) return { ok: false, error: "empty expression range" };
      // Check if expression contains a call or array index or len() — those are
      // outside the flat binary-expression tree interface (depth_at_r/parent_at_r).
      for (let k = lo; k < hi; k++) {
        const sym = ts[k];
        if (sym === 21 || sym === 91 || sym === 93) {
          return { ok: true, flat: false, lo, hi, reason: "extended_atom" };
        }
        if (sym === 2 && k + 1 < hi && ts[k + 1] === 40) {
          const cse = call("call_span_end", [...tp, k, hi]);
          return { ok: true, flat: false, lo, hi, reason: "call", call_span_end: cse };
        }
      }

      const depths = [];
      const tags = [];
      for (let k = 0; k < n; k++) {
        depths.push(call("depth_at_r", [...tp, lo, hi, lo + k]));
        tags.push(call("node_tag_r", [...tp, lo, hi, lo + k]));
      }
      const dp = put(depths);
      const parents = [];
      for (let k = 0; k < n; k++) {
        let p = tags[k] ? call("parent_at_r", [...tp, ...dp, lo, hi, lo + k]) : 0;
        if (mut.swap_parent && tags[k] && n > 1) {
          p = (p + 1) % hi;
        }
        parents.push(p);
      }
      const pp = put(parents);

      // Postorder traversal with cycle / bounds / step-limit guard.
      const post = [];
      const visited = new Set();
      let pos = call("first_leaf_r", [...tp, lo, hi]);
      let steps = 0;
      const expectedNodes = tags.filter((x) => x !== 0).length;
      while (pos < hi) {
        if (pos < lo) {
          return { ok: false, error: `postorder pos ${pos} < lo ${lo}` };
        }
        if (visited.has(pos)) {
          return { ok: false, error: `postorder cycle at ${pos}` };
        }
        if (++steps > n) {
          return { ok: false, error: `postorder exceeded ${n} steps` };
        }
        visited.add(pos);
        const tag = tags[pos - lo];
        if (!tag) {
          return { ok: false, error: `postorder visited non-node at ${pos}` };
        }
        const m = call("meaning", [tag]);
        const imm = call("immediate", [...src, ...ap, ...bp, ...tp, pos, count]);
        post.push([pos, tag, m, imm]);
        pos = call("next_post_r", [...tp, ...pp, lo, hi, pos]);
      }
      if (pos !== hi) {
        return { ok: false, error: `postorder ended at ${pos} != hi ${hi}` };
      }
      if (steps !== expectedNodes) {
        return {
          ok: false,
          error: `postorder visited ${steps} nodes != expected ${expectedNodes}`,
        };
      }

      // Optional whole-tail wrapper check (depth_at, node_tag, parent_at,
      // first_leaf, next_post) when the expression is the tail [lo, len(ts)).
      let wholeTailMatch = null;
      if (wholeTail) {
        const wtDepths = [];
        const wtTags = [];
        for (let i = 0; i < ts.length; i++) {
          wtDepths.push(call("depth_at", [...tp, lo, i]));
          wtTags.push(i >= lo ? call("node_tag", [...tp, lo, i]) : 0);
        }
        const wtDp = put(wtDepths.slice(lo));
        const wtParents = [];
        for (let i = 0; i < ts.length; i++) {
          wtParents.push(wtTags[i] ? call("parent_at", [...tp, ...wtDp, lo, i]) : 0);
        }
        const wtPp = put(wtParents);
        const wtPost = [];
        let wpos = call("first_leaf", [...tp, lo]);
        let wsteps = 0;
        while (wpos < ts.length) {
          if (wpos < lo || ++wsteps > n) {
            return { ok: false, error: `whole-tail traversal invalid at ${wpos}` };
          }
          const wtag = wtTags[wpos];
          wtPost.push([
            wpos,
            wtag,
            call("meaning", [wtag]),
            call("immediate", [...src, ...ap, ...bp, ...tp, wpos, count]),
          ]);
          wpos = call("next_post", [...tp, ...wtPp, wpos]);
        }
        wholeTailMatch =
          JSON.stringify(wtDepths.slice(lo)) === JSON.stringify(depths) &&
          JSON.stringify(wtTags.slice(lo)) === JSON.stringify(tags) &&
          JSON.stringify(wtParents.slice(lo)) === JSON.stringify(parents) &&
          JSON.stringify(wtPost) === JSON.stringify(post);
        if (!wholeTailMatch) {
          return { ok: false, error: "whole-tail wrapper mismatch with range version" };
        }
      }

      return {
        ok: true,
        flat: true,
        lo,
        hi,
        depths,
        tags,
        parents,
        post,
        whole_tail_match: wholeTailMatch,
      };
    }

    // M2: Split into declarations via declaration_end and parse every declaration.
    const declarations = [];
    let consumed = 0;
    let firstDiag = null;
    let parseFatal = null;

    if (symbols.length === 0) {
      // Empty token stream: call validate on empty slice to confirm E0001 at 0.
      if (!mut.skip_parser) {
        const err = call("validate", [...src, ...aG, ...bG, ...tG, 0]);
        const idx = err ? call("validate", [...src, ...aG, ...bG, ...tG, 1]) : 0;
        const pos = mut.shift_diag ? 1 : (starts[idx] ?? sLen);
        firstDiag = err ? { code: err, token_index: idx, position: pos } : null;
      }
    } else {
      let declGuard = 0;
      for (let ds = 0; ds < symbols.length; ) {
        if (++declGuard > symbols.length + 1) {
          parseFatal = "declaration_end progress guard exceeded";
          break;
        }
        const de = call("declaration_end", [...tG, ds]);
        if (de <= ds || de > symbols.length) {
          parseFatal = `invalid declaration_end(${ds}) = ${de} (len=${symbols.length})`;
          break;
        }
        const ts = symbols.slice(ds, de);
        const as = starts.slice(ds, de);
        const bs = ends.slice(ds, de);
        const tp = put(ts);
        const ap = put(as);
        const bp = put(bs);
        const dargs = [...src, ...ap, ...bp, ...tp];
        const sliceEndByte = de < starts.length ? starts[de] : sLen;

        if (mut.skip_parser) {
          declarations.push({ ds, de, path: "skipped", ok: true, error: 0 });
          ds = de;
          consumed = de;
          continue;
        }

        const isExt = call("is_extended", [...tp]);
        if (isExt === 0) {
          // Normal path: validate + stmt_kind/expr_end/match_brace/else_*/stmt_returns + expression trees.
          const err = call("validate", [...dargs, 0]);
          if (err !== 0) {
            const idx = call("validate", [...dargs, 1]);
            const adjIdx = mut.shift_diag ? idx + 1 : idx;
            const bytePos = adjIdx < as.length ? as[adjIdx] : sliceEndByte;
            const diag = { code: err, token_index: ds + adjIdx, position: bytePos };
            if (!firstDiag) firstDiag = diag;
            declarations.push({ ds, de, path: "normal", ok: false, diag });
          } else {
            const bodyStart = call("validate", [...dargs, 2]);
            const paramCount = call("validate", [...dargs, 3]);
            const retType = call("validate", [...dargs, 4]);
            const paramTypes = [];
            for (let k = 0; k < paramCount; k++) {
              paramTypes.push(call("param_type", [...tp, k]));
            }
            const bodyEnd = ts.length - 1;
            const stmts = [];
            const exprs = [];

            function walkNormalBlock(s, e) {
              let steps = 0;
              let anyReturns = false;
              for (let i = s; i < e; ) {
                if (++steps > e - s + 1) {
                  parseFatal = `normal block loop guard at ${i}`;
                  return false;
                }
                const kind = call("stmt_kind", [...tp, i]);
                if (kind === 1) {
                  const hi = call("expr_end", [...tp, i + 1, e]);
                  if (hi <= i + 1 || hi > e) {
                    parseFatal = `normal return expr_end invalid: ${hi}`;
                    return false;
                  }
                  const isSingleWholeTail =
                    s === bodyStart && e === bodyEnd && i === bodyStart && hi === bodyEnd;
                  // For whole-tail check, construct a slice ending at hi (without trailing '}').
                  let exRes;
                  if (isSingleWholeTail) {
                    const subTs = ts.slice(0, hi);
                    const subAs = as.slice(0, hi);
                    const subBs = bs.slice(0, hi);
                    const subTp = put(subTs);
                    const subAp = put(subAs);
                    const subBp = put(subBs);
                    exRes = analyzeExpr(subTp, subAp, subBp, subTs, i + 1, hi, paramCount, true);
                  } else {
                    exRes = analyzeExpr(tp, ap, bp, ts, i + 1, hi, paramCount, false);
                  }
                  if (!exRes.ok) {
                    parseFatal = exRes.error;
                    return false;
                  }
                  exprs.push(exRes);
                  const ret = call("stmt_returns", [...tp, i, e, 0, 0]);
                  if (ret === 1) anyReturns = true;
                  stmts.push({ kind: "return", lo: i + 1, hi, returns: ret === 1 });
                  i = hi;
                } else if (kind === 2) {
                  const condEnd = call("expr_end", [...tp, i + 1, e]);
                  if (condEnd <= i + 1 || condEnd >= e) {
                    parseFatal = `normal if cond expr_end invalid: ${condEnd}`;
                    return false;
                  }
                  const condRes = analyzeExpr(tp, ap, bp, ts, i + 1, condEnd, paramCount, false);
                  if (!condRes.ok) {
                    parseFatal = condRes.error;
                    return false;
                  }
                  exprs.push(condRes);
                  const thenEnd = call("match_brace", [...tp, condEnd, e]);
                  if (thenEnd >= e) {
                    parseFatal = `normal match_brace invalid: ${thenEnd}`;
                    return false;
                  }
                  const thenRet = walkNormalBlock(condEnd + 1, thenEnd) ? 1 : 0;
                  if (parseFatal) return false;
                  const es = call("else_start", [...tp, i, e]);
                  let elseRet = 0;
                  let ee = 0;
                  if (es) {
                    ee = call("else_end", [...tp, i, e]);
                    elseRet = walkNormalBlock(es, ee) ? 1 : 0;
                    if (parseFatal) return false;
                  }
                  const ret = call("stmt_returns", [...tp, i, e, thenRet, elseRet]);
                  if (ret === 1) anyReturns = true;
                  const nextI = call("stmt_end", [...tp, i, e]);
                  if (nextI <= i || nextI > e) {
                    parseFatal = `normal stmt_end invalid: ${nextI}`;
                    return false;
                  }
                  stmts.push({
                    kind: "if",
                    cond: [i + 1, condEnd],
                    then: [condEnd + 1, thenEnd],
                    else: es ? [es, ee] : null,
                    returns: ret === 1,
                  });
                  i = nextI;
                } else {
                  parseFatal = `unexpected normal stmt_kind=${kind} at ${i}`;
                  return false;
                }
              }
              return anyReturns;
            }

            const returnsAll = walkNormalBlock(bodyStart, bodyEnd);
            if (parseFatal) break;
            declarations.push({
              ds,
              de,
              path: "normal",
              ok: true,
              body_start: bodyStart,
              param_count: paramCount,
              param_types: paramTypes,
              ret_type: retType,
              returns: returnsAll,
              stmt_count: stmts.length,
              exprs,
            });
          }
        } else {
          // Extended path: ext_validate + ext_param_pos + ext_check_block + ext_check_expr + flat expr trees.
          const err = call("ext_validate", [...dargs, 0]);
          if (err !== 0) {
            const idx = call("ext_validate", [...dargs, 1]);
            const adjIdx = mut.shift_diag ? idx + 1 : idx;
            const bytePos = adjIdx < as.length ? as[adjIdx] : sliceEndByte;
            const diag = { code: err, token_index: ds + adjIdx, position: bytePos };
            if (!firstDiag) firstDiag = diag;
            declarations.push({ ds, de, path: "extended", ok: false, diag });
          } else {
            const bodyStart = call("ext_validate", [...dargs, 2]);
            const paramCount = call("ext_validate", [...dargs, 3]);
            const retType = call("ext_validate", [...dargs, 4]);
            const paramPositions = [];
            for (let k = 0; k < paramCount; k++) {
              paramPositions.push(call("ext_param_pos", [...tp, k]));
            }
            const bodyEnd = ts.length - 1;
            // Direct check of ext_check_block (must agree with ext_validate == 0).
            const blkErr = call("ext_check_block", [...dargs, bodyStart, bodyEnd, 0]);
            if (blkErr !== 0) {
              parseFatal = `ext_check_block returned ${blkErr} after ext_validate succeeded`;
              break;
            }
            const exprs = [];
            let stmtCount = 0;
            let i = bodyStart;
            let steps = 0;
            while (i < bodyEnd) {
              if (++steps > bodyEnd - bodyStart + 2) {
                parseFatal = `extended block loop guard at ${i}`;
                break;
              }
              const tok = ts[i];
              if (tok === 5) {
                // return <expr>
                const ce = call("expr_end", [...tp, i + 1, bodyEnd]);
                const ecode = call("ext_check_expr", [...dargs, i + 1, ce, 0]);
                if (ecode !== 0) { parseFatal = `ext_check_expr return failed: ${ecode}`; break; }
                const exRes = analyzeExpr(tp, ap, bp, ts, i + 1, ce, paramCount, false);
                if (!exRes.ok) { parseFatal = exRes.error; break; }
                exprs.push(exRes);
                stmtCount++;
                i = ce;
              } else if (tok === 18) {
                // let name : ty = <expr>
                const ce = call("expr_end", [...tp, i + 5, bodyEnd]);
                const ecode = call("ext_check_expr", [...dargs, i + 5, ce, 0]);
                if (ecode !== 0) { parseFatal = `ext_check_expr let failed: ${ecode}`; break; }
                const exRes = analyzeExpr(tp, ap, bp, ts, i + 5, ce, paramCount, false);
                if (!exRes.ok) { parseFatal = exRes.error; break; }
                exprs.push(exRes);
                stmtCount++;
                i = ce;
              } else if (tok === 16) {
                // for v in lo..hi { ... }
                const se = call("expr_end", [...tp, i + 3, bodyEnd]);
                const e1 = call("ext_check_expr", [...dargs, i + 3, se, 0]);
                if (e1 !== 0) { parseFatal = `ext_check_expr for-lo failed: ${e1}`; break; }
                const ee = call("expr_end", [...tp, se + 1, bodyEnd]);
                const e2 = call("ext_check_expr", [...dargs, se + 1, ee, 0]);
                if (e2 !== 0) { parseFatal = `ext_check_expr for-hi failed: ${e2}`; break; }
                const close = call("match_brace", [...tp, ee, bodyEnd]);
                if (close >= bodyEnd) { parseFatal = `ext for match_brace invalid: ${close}`; break; }
                stmtCount++;
                i = ee + 1;
              } else if (tok === 14) {
                // if <cond> { ... }
                const ce = call("expr_end", [...tp, i + 1, bodyEnd]);
                const ecode = call("ext_check_expr", [...dargs, i + 1, ce, 0]);
                if (ecode !== 0) { parseFatal = `ext_check_expr if failed: ${ecode}`; break; }
                const close = call("match_brace", [...tp, ce, bodyEnd]);
                if (close >= bodyEnd) { parseFatal = `ext if match_brace invalid: ${close}`; break; }
                stmtCount++;
                i = ce + 1;
              } else if (tok === 2 && i + 1 < bodyEnd && ts[i + 1] === 61) {
                // name = <expr>
                const ce = call("expr_end", [...tp, i + 2, bodyEnd]);
                const ecode = call("ext_check_expr", [...dargs, i + 2, ce, 0]);
                if (ecode !== 0) { parseFatal = `ext_check_expr assign failed: ${ecode}`; break; }
                const exRes = analyzeExpr(tp, ap, bp, ts, i + 2, ce, paramCount, false);
                if (!exRes.ok) { parseFatal = exRes.error; break; }
                exprs.push(exRes);
                stmtCount++;
                i = ce;
              } else if (tok === 125) {
                // Closing brace of nested if / else / for
                const open = call("open_of", [...tp, i, bodyStart]);
                const bkind = call("block_kind", [...tp, open, bodyStart]);
                if (bkind === 1) {
                  i = i + 1;
                } else if (i + 1 < bodyEnd && ts[i + 1] === 15) {
                  if (i + 2 < bodyEnd && ts[i + 2] === 123) {
                    const c2 = call("match_brace", [...tp, i + 2, bodyEnd]);
                    if (c2 >= bodyEnd) { parseFatal = `ext else match_brace invalid: ${c2}`; break; }
                    i = i + 3;
                  } else {
                    i = i + 2;
                  }
                } else {
                  i = i + 1;
                }
              } else {
                parseFatal = `unexpected extended token ${tok} at ${i}`;
                break;
              }
            }
            if (parseFatal) break;
            declarations.push({
              ds,
              de,
              path: "extended",
              ok: true,
              body_start: bodyStart,
              param_count: paramCount,
              param_positions: paramPositions,
              ret_type: retType,
              stmt_count: stmtCount,
              exprs,
            });
          }
        }

        ds = de;
        consumed = de;
      }
    }

    const canaryResult = checkCanaries();
    const ok = !parseFatal && canaryResult.ok;
    return {
      name: c.name || "",
      ok,
      error: parseFatal || (!canaryResult.ok ? "canary corrupted" : null),
      bytes: sLen,
      token_count: tokens.length,
      tokens,
      symbols,
      consumed_tokens: consumed,
      unconsumed_tokens: symbols.length - consumed,
      declaration_count: declarations.length,
      accepted: ok && firstDiag === null,
      first_diag: firstDiag,
      declarations,
      canaries: canaryResult,
      grow_count: growCount,
      memory_bytes: mem.buffer.byteLength,
    };
  }

  const caseResults = (input.cases || []).map(runCase);

  // Optional decimal(check=0/1) probes to verify value==1 vs overflow separation.
  const decimalResults = [];
  for (const p of input.decimal_probes || []) {
    const srcBytes = Buffer.from(p.source, "utf8");
    const base = U32(p.base || 0);
    const endByte = base + srcBytes.length * 4;
    ensureBytes(endByte);
    const view = new Uint32Array(mem.buffer, base, srcBytes.length);
    for (let k = 0; k < srcBytes.length; k++) view[k] = srcBytes[k];
    const i = U32(p.i);
    const end = U32(p.end);
    const val = call("decimal", [base, srcBytes.length, i, end, 0]);
    const ovf = call("decimal", [base, srcBytes.length, i, end, 1]);
    decimalResults.push({ source: p.source, i, end, value: val, overflow: ovf });
  }

  return {
    ok: true,
    cases: caseResults,
    decimal_probes: decimalResults,
    export_calls: exportCalls,
    memory_bytes: mem.buffer.byteLength,
  };
}

try {
  const input = JSON.parse(fs.readFileSync(0, "utf8"));
  const out = runModule(input);
  process.stdout.write(JSON.stringify(out));
} catch (e) {
  fail((e && e.stack) || e);
}
