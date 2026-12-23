// Whole-program checks that are independent of code generation:
// duplicate function names and direct/indirect recursion.

fn find_fn(fns : Array[FnDecl], name : String) -> Int {
  for i = 0; i < fns.length(); i = i + 1 {
    if fns[i].name == name {
      return i
    }
  }
  -1
}

fn check_duplicate_fns(fns : Array[FnDecl]) -> String? {
  for i = 0; i < fns.length(); i = i + 1 {
    // Seed hosts require the linear memory under this exact export name.
    if fns[i].name == "memory" {
      return Some(
        "byte " + fns[i].name_pos.to_string() + ": reserved v0 memory export",
      )
    }
    for j = 0; j < i; j = j + 1 {
      if fns[i].name == fns[j].name {
        return Some(
          "byte " + fns[i].name_pos.to_string() + ": duplicate function definition '" +
          fns[i].name + "' (first defined at byte " + fns[j].name_pos.to_string() + ")",
        )
      }
    }
  }
  None
}

fn dfs_expr(fns : Array[FnDecl], state : Array[Int], e : Expr) -> String? {
  match e {
    ELit(_, _) | EBool(_, _) | EVar(_, _) => None
    ELen(arg, _) => dfs_expr(fns, state, arg)
    EIndex(_, idx, _) => dfs_expr(fns, state, idx)
    EBin(_, l, r, _) => {
      match dfs_expr(fns, state, l) {
        Some(err) => Some(err)
        None => dfs_expr(fns, state, r)
      }
    }
    ECall(name, args, pos) => {
      let j = find_fn(fns, name)
      if j >= 0 {
        if state[j] == 1 {
          return Some(
            "byte " + pos.to_string() + ": recursive call to '" + name +
            "' is not allowed in v0 (direct or indirect recursion)",
          )
        }
        if state[j] == 0 {
          state[j] = 1
          match dfs_stmts(fns, state, fns[j].body) {
            Some(err) => return Some(err)
            None => ()
          }
          state[j] = 2
        }
      }
      for i = 0; i < args.length(); i = i + 1 {
        match dfs_expr(fns, state, args[i]) {
          Some(err) => return Some(err)
          None => ()
        }
      }
      None
    }
  }
}

fn dfs_stmts(fns : Array[FnDecl], state : Array[Int], stmts : Array[Stmt]) -> String? {
  for i = 0; i < stmts.length(); i = i + 1 {
    let r = match stmts[i] {
      SLet(_, _, init, _, _) => dfs_expr(fns, state, init)
      SAssign(_, val, _) => dfs_expr(fns, state, val)
      SReturn(val, _) => dfs_expr(fns, state, val)
      SIf(cond, then_body, else_body, _) => {
        match dfs_expr(fns, state, cond) {
          Some(err) => Some(err)
          None => {
            match dfs_stmts(fns, state, then_body) {
              Some(err) => Some(err)
              None => {
                match else_body {
                  None => None
                  Some(eb) => dfs_stmts(fns, state, eb)
                }
              }
            }
          }
        }
      }
      SFor(_, start, stop, body, _) => {
        match dfs_expr(fns, state, start) {
          Some(err) => Some(err)
          None => {
            match dfs_expr(fns, state, stop) {
              Some(err) => Some(err)
              None => dfs_stmts(fns, state, body)
            }
          }
        }
      }
    }
    match r {
      Some(err) => return Some(err)
      None => ()
    }
  }
  None
}

fn check_recursion(fns : Array[FnDecl]) -> String? {
  let state : Array[Int] = []
  for i = 0; i < fns.length(); i = i + 1 {
    state.push(0)
  }
  for i = 0; i < fns.length(); i = i + 1 {
    if state[i] == 0 {
      state[i] = 1
      match dfs_stmts(fns, state, fns[i].body) {
        Some(err) => return Some(err)
        None => ()
      }
      state[i] = 2
    }
  }
  None
}

fn check_program(fns : Array[FnDecl]) -> String? {
  match check_duplicate_fns(fns) {
    Some(err) => Some(err)
    None => check_recursion(fns)
  }
}
