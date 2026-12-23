// Type checking and Wasm code generation for v0.
// Wasm ABI: u32/bool are i32; [u32] is (i32 byte pointer, i32 element count).
// Every v0 function is exported by its source name; memory is exported as
// "memory" (little endian, growable, one initial page).

struct VarInfo {
  name : String
  ty : Ty
  idx : Int
  len_idx : Int
  ro : Bool
}

struct FnCtx {
  fns : Array[FnDecl]
  fi : Int
  code : Array[Byte]
  scopes : Array[Array[VarInfo]]
  mut next_local : Int
  mut err : String?
}

fn ty_name(ty : Ty) -> String {
  match ty {
    TyU32 => "u32"
    TyBool => "bool"
    TyBuf => "[u32]"
  }
}

fn expr_pos(e : Expr) -> Int {
  match e {
    ELit(_, p) => p
    EBool(_, p) => p
    EVar(_, p) => p
    ECall(_, _, p) => p
    ELen(_, p) => p
    EIndex(_, _, p) => p
    EBin(_, _, _, p) => p
  }
}

fn cerr(ctx : FnCtx, pos : Int, msg : String) -> Unit {
  match ctx.err {
    None => { ctx.err = Some("byte " + pos.to_string() + ": " + msg) }
    Some(_) => ()
  }
}

fn ctx_err(ctx : FnCtx) -> Bool {
  match ctx.err {
    None => false
    Some(_) => true
  }
}

fn put(code : Array[Byte], v : Int) -> Unit {
  code.push(v.to_byte())
}

fn put_bytes(code : Array[Byte], bytes : Array[Byte]) -> Unit {
  for i = 0; i < bytes.length(); i = i + 1 {
    code.push(bytes[i])
  }
}

fn uleb(code : Array[Byte], v : Int) -> Unit {
  let mut x = v
  while true {
    let b = x & 0x7f
    x = x >> 7
    if x == 0 {
      put(code, b)
      break
    } else {
      put(code, b | 0x80)
    }
  }
}

fn sleb32(code : Array[Byte], bits : UInt32) -> Unit {
  let mut v : Int = bits.to_int()
  while true {
    let b = v & 0x7f
    v = v >> 7
    let sign = (b & 0x40) != 0
    if (v == 0 && !sign) || (v == -1 && sign) {
      put(code, b)
      break
    } else {
      put(code, b | 0x80)
    }
  }
}

fn emit_i32_const(ctx : FnCtx, bits : UInt32) -> Unit {
  put(ctx.code, 0x41)
  sleb32(ctx.code, bits)
}

fn emit_local_get(ctx : FnCtx, idx : Int) -> Unit {
  put(ctx.code, 0x20)
  uleb(ctx.code, idx)
}

fn emit_local_set(ctx : FnCtx, idx : Int) -> Unit {
  put(ctx.code, 0x21)
  uleb(ctx.code, idx)
}

fn push_scope(ctx : FnCtx) -> Unit {
  ctx.scopes.push([])
}

fn pop_scope(ctx : FnCtx) -> Unit {
  ignore(ctx.scopes.pop())
}

fn add_var(ctx : FnCtx, v : VarInfo) -> Unit {
  let n = ctx.scopes.length()
  ctx.scopes[n - 1].push(v)
}

fn alloc_var(ctx : FnCtx, name : String, ty : Ty, ro : Bool) -> VarInfo {
  let idx = ctx.next_local
  if ty == TyBuf {
    ctx.next_local = ctx.next_local + 2
    { name: name, ty: ty, idx: idx, len_idx: idx + 1, ro: ro }
  } else {
    ctx.next_local = ctx.next_local + 1
    { name: name, ty: ty, idx: idx, len_idx: -1, ro: ro }
  }
}

fn new_temp(ctx : FnCtx) -> Int {
  let idx = ctx.next_local
  ctx.next_local = ctx.next_local + 1
  idx
}

fn lookup(ctx : FnCtx, name : String) -> VarInfo? {
  let mut i = ctx.scopes.length() - 1
  while i >= 0 {
    let scope = ctx.scopes[i]
    let mut j = scope.length() - 1
    while j >= 0 {
      if scope[j].name == name {
        return Some(scope[j])
      }
      j = j - 1
    }
    i = i - 1
  }
  None
}

fn lookup_current(ctx : FnCtx, name : String) -> VarInfo? {
  let scope = ctx.scopes[ctx.scopes.length() - 1]
  for i = 0; i < scope.length(); i = i + 1 {
    if scope[i].name == name {
      return Some(scope[i])
    }
  }
  None
}

fn compile_expr(ctx : FnCtx, e : Expr) -> Ty {
  if ctx_err(ctx) {
    return TyU32
  }
  match e {
    ELit(v, _) => {
      emit_i32_const(ctx, v)
      TyU32
    }
    EBool(b, _) => {
      emit_i32_const(ctx, if b { 1U } else { 0U })
      TyBool
    }
    EVar(name, pos) => {
      match lookup(ctx, name) {
        None => {
          cerr(ctx, pos, "undefined variable '" + name + "'")
          TyU32
        }
        Some(v) => {
          if v.ty == TyBuf {
            cerr(ctx, pos, "buffer '" + name + "' cannot be used as a scalar value; use " + name + "[i] or len(" + name + ")")
            TyU32
          } else {
            emit_local_get(ctx, v.idx)
            v.ty
          }
        }
      }
    }
    ELen(arg, pos) => {
      match arg {
        EVar(name, apos) => {
          match lookup(ctx, name) {
            None => {
              cerr(ctx, apos, "undefined buffer '" + name + "' in len(" + name + ")")
              TyU32
            }
            Some(v) => {
              if v.ty != TyBuf {
                cerr(ctx, apos, "len expects a [u32] buffer, but '" + name + "' has type " + ty_name(v.ty))
                TyU32
              } else {
                emit_local_get(ctx, v.len_idx)
                TyU32
              }
            }
          }
        }
        _ => {
          cerr(ctx, expr_pos(arg), "len expects a [u32] parameter name in v0")
          TyU32
        }
      }
    }
    EIndex(name, idx, pos) => {
      match lookup(ctx, name) {
        None => {
          cerr(ctx, pos, "undefined buffer '" + name + "'")
          TyU32
        }
        Some(v) => {
          if v.ty != TyBuf {
            cerr(ctx, pos, "indexing requires a [u32] buffer, but '" + name + "' has type " + ty_name(v.ty))
            TyU32
          } else {
            let it = compile_expr(ctx, idx)
            if ctx_err(ctx) {
              return TyU32
            }
            if it != TyU32 {
              cerr(ctx, expr_pos(idx), "buffer index must have type u32, found " + ty_name(it))
              return TyU32
            }
            let tmp = new_temp(ctx)
            // index value is on the stack: store it once, then bounds-check.
            emit_local_set(ctx, tmp)
            emit_local_get(ctx, tmp)
            emit_local_get(ctx, v.len_idx)
            put(ctx.code, 0x4f) // i32.ge_u
            put(ctx.code, 0x04) // if
            put(ctx.code, 0x40) // void
            put(ctx.code, 0x00) // unreachable: index >= len
            put(ctx.code, 0x0b) // end if
            emit_local_get(ctx, v.idx)
            emit_local_get(ctx, tmp)
            emit_i32_const(ctx, 2U)
            put(ctx.code, 0x74) // i32.shl
            put(ctx.code, 0x6a) // i32.add
            put(ctx.code, 0x28) // i32.load align=2 offset=0
            put(ctx.code, 0x02)
            put(ctx.code, 0x00)
            TyU32
          }
        }
      }
    }
    EBin(op, left, right, pos) => {
      let lt = compile_expr(ctx, left)
      if ctx_err(ctx) {
        return TyU32
      }
      let rt = compile_expr(ctx, right)
      if ctx_err(ctx) {
        return TyU32
      }
      match op {
        OpAdd | OpShl | OpShr | OpAnd => {
          if lt != TyU32 || rt != TyU32 {
            cerr(
              ctx,
              pos,
              "operator requires u32 and u32, found " + ty_name(lt) + " and " + ty_name(rt),
            )
            TyU32
          } else {
            let opcode = match op {
              OpAdd => 0x6a
              OpShl => 0x74
              OpShr => 0x76
              _ => 0x71 // i32.and
            }
            put(ctx.code, opcode)
            TyU32
          }
        }
        OpEq | OpNe => {
          if lt != rt || (lt != TyU32 && lt != TyBool) {
            cerr(
              ctx,
              pos,
              "equality requires two operands of the same type (u32 or bool), found " +
              ty_name(lt) + " and " + ty_name(rt),
            )
            TyBool
          } else {
            put(ctx.code, if op == OpEq { 0x46 } else { 0x47 })
            TyBool
          }
        }
        OpLt | OpLe | OpGt | OpGe => {
          if lt != TyU32 || rt != TyU32 {
            cerr(
              ctx,
              pos,
              "ordering comparison requires u32 and u32, found " + ty_name(lt) + " and " + ty_name(rt),
            )
            TyBool
          } else {
            let opcode = match op {
              OpLt => 0x49 // i32.lt_u
              OpLe => 0x4d // i32.le_u
              OpGt => 0x4b // i32.gt_u
              _ => 0x4f // i32.ge_u
            }
            put(ctx.code, opcode)
            TyBool
          }
        }
      }
    }
    ECall(name, args, pos) => {
      // Draft 10 generic linear-memory primitives.  They are deliberately
      // tiny: address/value are u32, all offsets are byte addresses.  mstore*
      // returns 0; mload* returns the loaded little-endian value.
      if name == "mload8" || name == "mstore8" || name == "mload32" || name == "mstore32" || name == "memgrow" {
        let want_n = if name == "mload8" || name == "mload32" || name == "memgrow" { 1 } else { 2 }
        if args.length() != want_n {
          cerr(ctx, pos, "'" + name + "' expects " + want_n.to_string() + " argument(s), got " + args.length().to_string())
          return TyU32
        }
        for i = 0; i < args.length(); i = i + 1 {
          if ctx_err(ctx) {
            return TyU32
          }
          let at = compile_expr(ctx, args[i])
          if !ctx_err(ctx) && at != TyU32 {
            cerr(ctx, expr_pos(args[i]), "'" + name + "' expects u32, found " + ty_name(at))
          }
        }
        if ctx_err(ctx) {
          return TyU32
        }
        if name == "memgrow" {
          put(ctx.code, 0x40) // memory.grow
          put(ctx.code, 0x00) // memory index 0; returns previous page count or -1
        } else if name == "mload8" {
          put(ctx.code, 0x2d) // i32.load8_u
          put(ctx.code, 0x00) // align 1
          put(ctx.code, 0x00) // offset 0
        } else if name == "mload32" {
          put(ctx.code, 0x28) // i32.load
          put(ctx.code, 0x02) // align 4
          put(ctx.code, 0x00) // offset 0
        } else if name == "mstore8" {
          put(ctx.code, 0x3a) // i32.store8
          put(ctx.code, 0x00)
          put(ctx.code, 0x00)
          emit_i32_const(ctx, 0U)
        } else {
          put(ctx.code, 0x36) // i32.store
          put(ctx.code, 0x02)
          put(ctx.code, 0x00)
          emit_i32_const(ctx, 0U)
        }
        return TyU32
      }
      let j = find_fn(ctx.fns, name)
      if j < 0 {
        cerr(ctx, pos, "undefined function '" + name + "'")
        return TyU32
      }
      let params = ctx.fns[j].params
      if args.length() != params.length() {
        cerr(
          ctx,
          pos,
          "function '" + name + "' expects " + params.length().to_string() +
          " argument(s), got " + args.length().to_string(),
        )
        return TyU32
      }
      for i = 0; i < args.length(); i = i + 1 {
        if ctx_err(ctx) {
          return TyU32
        }
        let want = params[i].ty
        let arg = args[i]
        if want == TyBuf {
          match arg {
            EVar(aname, apos) => {
              match lookup(ctx, aname) {
                None => cerr(ctx, apos, "undefined buffer argument '" + aname + "'")
                Some(v) => {
                  if v.ty != TyBuf {
                    cerr(
                      ctx,
                      apos,
                      "argument " + (i + 1).to_string() + " of '" + name + "' expects [u32], found " + ty_name(v.ty),
                    )
                  } else {
                    emit_local_get(ctx, v.idx)
                    emit_local_get(ctx, v.len_idx)
                  }
                }
              }
            }
            _ => {
              cerr(
                ctx,
                expr_pos(arg),
                "argument " + (i + 1).to_string() + " of '" + name + "' expects a [u32] buffer parameter name",
              )
            }
          }
        } else {
          let at = compile_expr(ctx, arg)
          if !ctx_err(ctx) && at != want {
            cerr(
              ctx,
              expr_pos(arg),
              "argument " + (i + 1).to_string() + " of '" + name + "' expects " + ty_name(want) + ", found " + ty_name(at),
            )
          }
        }
      }
      if ctx_err(ctx) {
        return TyU32
      }
      put(ctx.code, 0x10) // call
      uleb(ctx.code, j)
      ctx.fns[j].ret
    }
  }
}

fn stmt_definitely_returns(s : Stmt) -> Bool {
  match s {
    SReturn(_, _) => true
    SIf(_, then_body, Some(else_body), _) => {
      stmts_definitely_return(then_body) && stmts_definitely_return(else_body)
    }
    _ => false
  }
}

fn stmts_definitely_return(stmts : Array[Stmt]) -> Bool {
  for i = 0; i < stmts.length(); i = i + 1 {
    if stmt_definitely_returns(stmts[i]) {
      return true
    }
  }
  false
}

fn compile_stmt(ctx : FnCtx, s : Stmt) -> Unit {
  if ctx_err(ctx) {
    return
  }
  match s {
    SLet(name, ty, init, npos, tpos) => {
      if ty == TyBuf {
        cerr(ctx, tpos, "local buffer variables are not supported in v0; [u32] is a read-only parameter type")
        return
      }
      match lookup_current(ctx, name) {
        Some(_) => {
          cerr(ctx, npos, "duplicate local variable '" + name + "' in the same block")
          return
        }
        None => ()
      }
      let it = compile_expr(ctx, init)
      if ctx_err(ctx) {
        return
      }
      if it != ty {
        cerr(
          ctx,
          expr_pos(init),
          "type mismatch in let '" + name + "': declared " + ty_name(ty) + ", initializer has type " + ty_name(it),
        )
        return
      }
      let v = alloc_var(ctx, name, ty, false)
      add_var(ctx, v)
      emit_local_set(ctx, v.idx)
    }
    SAssign(name, val, npos) => {
      match lookup(ctx, name) {
        None => {
          cerr(ctx, npos, "assignment to undefined variable '" + name + "'")
        }
        Some(v) => {
          if v.ro {
            cerr(ctx, npos, "cannot assign to read-only variable '" + name + "' (parameters and for variables are read-only)")
          } else {
            let vt = compile_expr(ctx, val)
            if ctx_err(ctx) {
              return
            }
            if vt != v.ty {
              cerr(
                ctx,
                expr_pos(val),
                "type mismatch in assignment to '" + name + "': variable has type " +
                ty_name(v.ty) + ", value has type " + ty_name(vt),
              )
            } else {
              emit_local_set(ctx, v.idx)
            }
          }
        }
      }
    }
    SIf(cond, then_body, else_body, _) => {
      let ct = compile_expr(ctx, cond)
      if ctx_err(ctx) {
        return
      }
      if ct != TyBool {
        cerr(ctx, expr_pos(cond), "if condition must have type bool, found " + ty_name(ct))
        return
      }
      put(ctx.code, 0x04) // if
      put(ctx.code, 0x40) // void
      push_scope(ctx)
      compile_stmts(ctx, then_body)
      pop_scope(ctx)
      match else_body {
        None => ()
        Some(eb) => {
          put(ctx.code, 0x05) // else
          push_scope(ctx)
          compile_stmts(ctx, eb)
          pop_scope(ctx)
        }
      }
      put(ctx.code, 0x0b) // end if
    }
    SFor(name, start, stop, body, _) => {
      let st = compile_expr(ctx, start)
      if ctx_err(ctx) {
        return
      }
      if st != TyU32 {
        cerr(ctx, expr_pos(start), "for range start must have type u32, found " + ty_name(st))
        return
      }
      let et = compile_expr(ctx, stop)
      if ctx_err(ctx) {
        return
      }
      if et != TyU32 {
        cerr(ctx, expr_pos(stop), "for range end must have type u32, found " + ty_name(et))
        return
      }
      // Stack: start, stop. Allocate loop locals and initialize them once.
      let iv = alloc_var(ctx, name, TyU32, true)
      let end_idx = new_temp(ctx)
      emit_local_set(ctx, end_idx) // pop stop
      emit_local_set(ctx, iv.idx)  // pop start
      push_scope(ctx)
      add_var(ctx, iv)
      put(ctx.code, 0x02) // block
      put(ctx.code, 0x40) // void
      put(ctx.code, 0x03) // loop
      put(ctx.code, 0x40) // void
      emit_local_get(ctx, iv.idx)
      emit_local_get(ctx, end_idx)
      put(ctx.code, 0x4f) // i32.ge_u
      put(ctx.code, 0x0d) // br_if
      put(ctx.code, 0x01) // break out of block
      compile_stmts(ctx, body)
      if !ctx_err(ctx) {
        emit_local_get(ctx, iv.idx)
        emit_i32_const(ctx, 1U)
        put(ctx.code, 0x6a) // i32.add
        emit_local_set(ctx, iv.idx)
        put(ctx.code, 0x0c) // br
        put(ctx.code, 0x00)
      }
      put(ctx.code, 0x0b) // end loop
      put(ctx.code, 0x0b) // end block
      pop_scope(ctx)
    }
    SReturn(val, _) => {
      let vt = compile_expr(ctx, val)
      if ctx_err(ctx) {
        return
      }
      let want = ctx.fns[ctx.fi].ret
      if vt != want {
        cerr(
          ctx,
          expr_pos(val),
          "return type mismatch in '" + ctx.fns[ctx.fi].name + "': expected " + ty_name(want) + ", found " + ty_name(vt),
        )
        return
      }
      put(ctx.code, 0x0f) // return
    }
  }
}

fn compile_stmts(ctx : FnCtx, stmts : Array[Stmt]) -> Unit {
  for i = 0; i < stmts.length(); i = i + 1 {
    if ctx_err(ctx) {
      return
    }
    compile_stmt(ctx, stmts[i])
  }
}

struct CompiledFn {
  body : Array[Byte]
  extra_locals : Int
}

fn compile_function(fns : Array[FnDecl], fi : Int) -> Result[CompiledFn, String] {
  let f = fns[fi]
  let ctx : FnCtx = {
    fns: fns,
    fi: fi,
    code: [],
    scopes: [],
    next_local: 0,
    err: None,
  }
  push_scope(ctx) // parameter scope
  for i = 0; i < f.params.length(); i = i + 1 {
    let p = f.params[i]
    let v = alloc_var(ctx, p.name, p.ty, true)
    add_var(ctx, v)
  }
  let param_slots = ctx.next_local
  push_scope(ctx) // function body block
  compile_stmts(ctx, f.body)
  pop_scope(ctx)
  pop_scope(ctx)
  if ctx_err(ctx) {
    return Err(match ctx.err { Some(e) => e; None => "internal error" })
  }
  if !stmts_definitely_return(f.body) {
    return Err(
      "byte " + f.name_pos.to_string() +
      ": function '" + f.name + "' does not return a value on every path (a trailing return is required)",
    )
  }
  put(ctx.code, 0x00) // unreachable fallback; all paths already return
  put(ctx.code, 0x0b) // end of function body
  let extra = ctx.next_local - param_slots
  let body : Array[Byte] = []
  if extra > 0 {
    uleb(body, 1) // one local declaration group
    uleb(body, extra)
    put(body, 0x7f) // i32
  } else {
    uleb(body, 0)
  }
  put_bytes(body, ctx.code)
  Ok({ body: body, extra_locals: extra })
}

fn append_section(out : Array[Byte], id : Int, content : Array[Byte]) -> Unit {
  put(out, id)
  uleb(out, content.length())
  put_bytes(out, content)
}

fn section_type(fns : Array[FnDecl]) -> Array[Byte] {
  let s : Array[Byte] = []
  uleb(s, fns.length())
  for i = 0; i < fns.length(); i = i + 1 {
    put(s, 0x60) // func type
    let f = fns[i]
    let mut nparams = 0
    for j = 0; j < f.params.length(); j = j + 1 {
      if f.params[j].ty == TyBuf {
        nparams = nparams + 2
      } else {
        nparams = nparams + 1
      }
    }
    uleb(s, nparams)
    for j = 0; j < nparams; j = j + 1 {
      put(s, 0x7f) // i32
    }
    uleb(s, 1) // one result
    put(s, 0x7f) // i32
  }
  s
}

fn section_function(fns : Array[FnDecl]) -> Array[Byte] {
  let s : Array[Byte] = []
  uleb(s, fns.length())
  for i = 0; i < fns.length(); i = i + 1 {
    uleb(s, i) // type index equals function index
  }
  s
}

fn section_memory() -> Array[Byte] {
  let s : Array[Byte] = []
  uleb(s, 1) // one memory
  put(s, 0x00) // no maximum: host may grow
  uleb(s, 1) // one initial page (64 KiB)
  s
}

fn section_export(fns : Array[FnDecl]) -> Array[Byte] {
  let s : Array[Byte] = []
  uleb(s, fns.length() + 1)
  for i = 0; i < fns.length(); i = i + 1 {
    let name = @utf8.encode(fns[i].name)
    uleb(s, name.length())
    for j = 0; j < name.length(); j = j + 1 {
      s.push(name[j])
    }
    put(s, 0x00) // function export
    uleb(s, i)
  }
  let mem = @utf8.encode("memory")
  uleb(s, mem.length())
  for j = 0; j < mem.length(); j = j + 1 {
    s.push(mem[j])
  }
  put(s, 0x02) // memory export
  uleb(s, 0)
  s
}

fn section_code(bodies : Array[Array[Byte]]) -> Array[Byte] {
  let s : Array[Byte] = []
  uleb(s, bodies.length())
  for i = 0; i < bodies.length(); i = i + 1 {
    uleb(s, bodies[i].length())
    put_bytes(s, bodies[i])
  }
  s
}

fn build_module(fns : Array[FnDecl], compiled : Array[CompiledFn]) -> Bytes {
  let bodies : Array[Array[Byte]] = []
  for i = 0; i < compiled.length(); i = i + 1 {
    bodies.push(compiled[i].body)
  }
  let out : Array[Byte] = []
  put(out, 0x00) // \0asm
  put(out, 0x61)
  put(out, 0x73)
  put(out, 0x6d)
  put(out, 0x01)
  put(out, 0x00)
  put(out, 0x00)
  put(out, 0x00)
  append_section(out, 1, section_type(fns))
  append_section(out, 3, section_function(fns))
  append_section(out, 5, section_memory())
  append_section(out, 7, section_export(fns))
  append_section(out, 10, section_code(bodies))
  Bytes::from_array(out.unsafe_view(start=0, end=out.length()))
}

pub fn compile(source : String) -> Result[Bytes, String] {
  match parse_source(source) {
    Err(e) => Err(e)
    Ok(fns) => {
      match check_program(fns) {
        Some(e) => Err(e)
        None => {
          let compiled : Array[CompiledFn] = []
          for i = 0; i < fns.length(); i = i + 1 {
            match compile_function(fns, i) {
              Err(e) => return Err(e)
              Ok(c) => compiled.push(c)
            }
          }
          Ok(build_module(fns, compiled))
        }
      }
    }
  }
}

pub fn to_hex(bytes : Bytes) -> String {
  let digits = "0123456789abcdef"
  let sb = StringBuilder()
  for i = 0; i < bytes.length(); i = i + 1 {
    let v = bytes.at(i).to_int()
    sb.write_char(digits.get_char(v / 16).unwrap())
    sb.write_char(digits.get_char(v % 16).unwrap())
  }
  sb.to_string()
}
