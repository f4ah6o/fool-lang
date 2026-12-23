// Recursive-descent parser for v0. The first error is recorded with its
// UTF-8 byte start and a reason; later parsing is suppressed.

struct Parser {
  toks : Array[Tok]
  mut pos : Int
  mut err : String?
}

fn perr(p : Parser, pos : Int, msg : String) -> Unit {
  match p.err {
    None => { p.err = Some("byte " + pos.to_string() + ": " + msg) }
    Some(_) => ()
  }
}

fn has_err(p : Parser) -> Bool {
  match p.err {
    None => false
    Some(_) => true
  }
}

fn peek(p : Parser) -> Tok {
  p.toks[p.pos]
}

fn peek2(p : Parser) -> Tok {
  if p.pos + 1 < p.toks.length() {
    p.toks[p.pos + 1]
  } else {
    p.toks[p.toks.length() - 1]
  }
}

fn bump(p : Parser) -> Tok {
  let t = p.toks[p.pos]
  if t.kind != KEof {
    p.pos = p.pos + 1
  }
  t
}

fn tok_desc(t : Tok) -> String {
  match t.kind {
    KEof => "end of input"
    _ => "'" + t.text + "'"
  }
}

fn is_op_kind(k : Kind) -> Bool {
  match k {
    KPlus | KShl | KShr | KAmp | KEqEq | KNotEq | KLt | KLe | KGt | KGe => true
    _ => false
  }
}

fn op_of_kind(k : Kind) -> Op? {
  match k {
    KPlus => Some(OpAdd)
    KShl => Some(OpShl)
    KShr => Some(OpShr)
    KAmp => Some(OpAnd)
    KEqEq => Some(OpEq)
    KNotEq => Some(OpNe)
    KLt => Some(OpLt)
    KLe => Some(OpLe)
    KGt => Some(OpGt)
    KGe => Some(OpGe)
    _ => None
  }
}

fn dummy_expr() -> Expr {
  ELit(0U, 0)
}

fn parse_type(p : Parser) -> Ty {
  let t = peek(p)
  if has_err(p) {
    return TyU32
  }
  match t.kind {
    KIdent => {
      if t.text == "u32" {
        ignore(bump(p))
        TyU32
      } else if t.text == "bool" {
        ignore(bump(p))
        TyBool
      } else {
        perr(p, t.start, "expected type 'u32', 'bool', or '[u32]', found " + tok_desc(t))
        TyU32
      }
    }
    KLBracket => {
      ignore(bump(p))
      let inner = peek(p)
      if inner.kind != KIdent || inner.text != "u32" {
        perr(p, inner.start, "only '[u32]' is a supported buffer type")
        TyBuf
      } else {
        ignore(bump(p))
        let close = peek(p)
        if close.kind != KRBracket {
          perr(p, close.start, "expected ']' after '[u32'")
        } else {
          ignore(bump(p))
        }
        TyBuf
      }
    }
    _ => {
      perr(p, t.start, "expected type 'u32', 'bool', or '[u32]', found " + tok_desc(t))
      TyU32
    }
  }
}

fn parse_u32_literal(text : String, pos : Int, p : Parser) -> UInt32 {
  let bs = @utf8.encode(text)
  let mut v : UInt32 = 0U
  let mut overflow = false
  for i = 0; i < bs.length(); i = i + 1 {
    let d = (bs.at(i).to_int() - 48).to_uint()
    if v > 429496729U || (v == 429496729U && d > 5U) {
      overflow = true
    } else {
      v = v * 10U + d
    }
  }
  if overflow {
    perr(p, pos, "integer literal '" + text + "' does not fit in u32 (0..4294967295)")
    0U
  } else {
    v
  }
}

fn report_bad_token(p : Parser, t : Tok) -> Bool {
  if t.kind == KStar {
    perr(p, t.start, "operator '*' is not supported by v0: multiplication is a v1 feature")
    true
  } else if t.kind == KInvalid {
    if t.text == "<non-ASCII>" {
      perr(p, t.start, "non-ASCII byte outside a comment is not allowed in v0 source")
    } else if t.text == "!" || t.text == "|" || t.text == "^" || t.text == "~" || t.text == "/" || t.text == "%" || t.text == "-" {
      perr(p, t.start, "operator '" + t.text + "' is not supported by v0")
    } else if t.text == "&&" || t.text == "||" {
      perr(p, t.start, "logical operator '" + t.text + "' is not supported by v0")
    } else {
      perr(p, t.start, "unexpected character '" + t.text + "' in v0 source")
    }
    true
  } else {
    false
  }
}

fn parse_atom(p : Parser) -> Expr {
  if has_err(p) {
    return dummy_expr()
  }
  let t = peek(p)
  match t.kind {
    KNum => {
      ignore(bump(p))
      ELit(parse_u32_literal(t.text, t.start, p), t.start)
    }
    KLParen => {
      ignore(bump(p))
      let e = parse_expr(p)
      if has_err(p) {
        return e
      }
      let close = peek(p)
      if close.kind != KRParen {
        if !report_bad_token(p, close) {
          perr(p, close.start, "expected ')' to close parenthesized expression, found " + tok_desc(close))
        }
      } else {
        ignore(bump(p))
      }
      e
    }
    KIdent => {
      if t.text == "true" {
        ignore(bump(p))
        EBool(true, t.start)
      } else if t.text == "false" {
        ignore(bump(p))
        EBool(false, t.start)
      } else if is_keyword(t.text) && t.text != "len" {
        perr(p, t.start, "unexpected keyword '" + t.text + "' where an expression is required")
        dummy_expr()
      } else if t.text == "len" {
        ignore(bump(p))
        let lp = peek(p)
        if lp.kind != KLParen {
          perr(p, lp.start, "builtin 'len' must be called as len(buffer)")
          dummy_expr()
        } else {
          ignore(bump(p))
          let arg = parse_expr(p)
          if has_err(p) {
            return dummy_expr()
          }
          let rp = peek(p)
          if rp.kind != KRParen {
            if !report_bad_token(p, rp) {
              perr(p, rp.start, "expected ')' after len argument, found " + tok_desc(rp))
            }
          } else {
            ignore(bump(p))
          }
          ELen(arg, t.start)
        }
      } else {
        ignore(bump(p))
        let nt = peek(p)
        if nt.kind == KLParen {
          ignore(bump(p))
          let args : Array[Expr] = []
          if peek(p).kind != KRParen {
            let mut more = true
            while more && !has_err(p) {
              args.push(parse_expr(p))
              if has_err(p) {
                more = false
              } else if peek(p).kind == KComma {
                ignore(bump(p))
                if peek(p).kind == KRParen {
                  perr(p, peek(p).start, "expected expression after ',' in call to '" + t.text + "'")
                  more = false
                }
              } else {
                more = false
              }
            }
          }
          if has_err(p) {
            return dummy_expr()
          }
          let rp = peek(p)
          if rp.kind != KRParen {
            if !report_bad_token(p, rp) {
              perr(p, rp.start, "expected ')' after arguments to '" + t.text + "', found " + tok_desc(rp))
            }
          } else {
            ignore(bump(p))
          }
          ECall(t.text, args, t.start)
        } else if nt.kind == KLBracket {
          ignore(bump(p))
          let idx = parse_expr(p)
          if has_err(p) {
            return dummy_expr()
          }
          let rb = peek(p)
          if rb.kind != KRBracket {
            if !report_bad_token(p, rb) {
              perr(p, rb.start, "expected ']' after index expression, found " + tok_desc(rb))
            }
          } else {
            ignore(bump(p))
          }
          EIndex(t.text, idx, t.start)
        } else {
          EVar(t.text, t.start)
        }
      }
    }
    KStar | KInvalid => {
      ignore(report_bad_token(p, t))
      dummy_expr()
    }
    _ => {
      if is_op_kind(t.kind) {
        perr(p, t.start, "unexpected operator '" + t.text + "' where an expression is required; nested binary expressions require parentheses")
      } else {
        perr(p, t.start, "expected expression, found " + tok_desc(t))
      }
      dummy_expr()
    }
  }
}

fn parse_expr(p : Parser) -> Expr {
  let left = parse_atom(p)
  if has_err(p) {
    return left
  }
  let t = peek(p)
  match op_of_kind(t.kind) {
    Some(op) => {
      ignore(bump(p))
      let right = parse_atom(p)
      if has_err(p) {
        return left
      }
      EBin(op, left, right, t.start)
    }
    None => left
  }
}

fn parse_block(p : Parser) -> Array[Stmt] {
  let stmts : Array[Stmt] = []
  if has_err(p) {
    return stmts
  }
  let lb = peek(p)
  if lb.kind != KLBrace {
    if !report_bad_token(p, lb) {
      perr(p, lb.start, "expected '{' to start a block, found " + tok_desc(lb))
    }
    return stmts
  }
  ignore(bump(p))
  while !has_err(p) && peek(p).kind != KRBrace && peek(p).kind != KEof {
    stmts.push(parse_stmt(p))
  }
  if has_err(p) {
    return stmts
  }
  let rb = peek(p)
  if rb.kind != KRBrace {
    if !report_bad_token(p, rb) {
      perr(p, rb.start, "expected '}' to close block, found " + tok_desc(rb))
    }
  } else {
    ignore(bump(p))
  }
  stmts
}

fn parse_if(p : Parser) -> Stmt {
  let if_tok = bump(p)
  let cond = parse_expr(p)
  if has_err(p) {
    return SIf(cond, [], None, if_tok.start)
  }
  let then_body = parse_block(p)
  if has_err(p) {
    return SIf(cond, then_body, None, if_tok.start)
  }
  let mut else_body : Array[Stmt]? = None
  let nt = peek(p)
  if nt.kind == KIdent && nt.text == "else" {
    ignore(bump(p))
    let after = peek(p)
    if after.kind == KLBrace {
      let b = parse_block(p)
      else_body = Some(b)
    } else if after.kind == KIdent && after.text == "if" {
      let nested = parse_if(p)
      else_body = Some([nested])
    } else {
      perr(p, after.start, "expected '{' or 'if' after 'else', found " + tok_desc(after))
    }
  }
  SIf(cond, then_body, else_body, if_tok.start)
}

fn parse_stmt(p : Parser) -> Stmt {
  if has_err(p) {
    return SReturn(dummy_expr(), 0)
  }
  let t = peek(p)
  match t.kind {
    KIdent => {
      if t.text == "let" {
        let let_tok = bump(p)
        let name_tok = peek(p)
        if name_tok.kind != KIdent || is_keyword(name_tok.text) {
          perr(p, name_tok.start, "expected local variable name after 'let', found " + tok_desc(name_tok))
          return SReturn(dummy_expr(), let_tok.start)
        }
        ignore(bump(p))
        let colon = peek(p)
        if colon.kind != KColon {
          perr(p, colon.start, "expected ':' after local variable name '" + name_tok.text + "', found " + tok_desc(colon))
          return SReturn(dummy_expr(), let_tok.start)
        }
        ignore(bump(p))
        let ty_pos = peek(p).start
        let ty = parse_type(p)
        if has_err(p) {
          return SReturn(dummy_expr(), let_tok.start)
        }
        let eq = peek(p)
        if eq.kind != KEq {
          perr(p, eq.start, "expected '=' in let declaration of '" + name_tok.text + "', found " + tok_desc(eq))
          return SReturn(dummy_expr(), let_tok.start)
        }
        ignore(bump(p))
        let init = parse_expr(p)
        SLet(name_tok.text, ty, init, name_tok.start, ty_pos)
      } else if t.text == "if" {
        parse_if(p)
      } else if t.text == "for" {
        let for_tok = bump(p)
        let var_tok = peek(p)
        if var_tok.kind != KIdent || is_keyword(var_tok.text) {
          perr(p, var_tok.start, "expected loop variable name after 'for', found " + tok_desc(var_tok))
          return SReturn(dummy_expr(), for_tok.start)
        }
        ignore(bump(p))
        let in_tok = peek(p)
        if in_tok.kind != KIdent || in_tok.text != "in" {
          perr(p, in_tok.start, "expected 'in' after loop variable '" + var_tok.text + "', found " + tok_desc(in_tok))
          return SReturn(dummy_expr(), for_tok.start)
        }
        ignore(bump(p))
        let start = parse_expr(p)
        if has_err(p) {
          return SReturn(dummy_expr(), for_tok.start)
        }
        let dots = peek(p)
        if dots.kind != KDotDot {
          perr(p, dots.start, "expected '..' in for range, found " + tok_desc(dots))
          return SReturn(dummy_expr(), for_tok.start)
        }
        ignore(bump(p))
        let stop = parse_expr(p)
        if has_err(p) {
          return SReturn(dummy_expr(), for_tok.start)
        }
        let body = parse_block(p)
        SFor(var_tok.text, start, stop, body, for_tok.start)
      } else if t.text == "return" {
        let ret_tok = bump(p)
        let val = parse_expr(p)
        SReturn(val, ret_tok.start)
      } else if t.text == "else" {
        perr(p, t.start, "unexpected 'else' without a preceding if")
        SReturn(dummy_expr(), t.start)
      } else {
        let start_pos = t.start
        if peek2(p).kind == KEq {
          ignore(bump(p))
          ignore(bump(p))
          let val = parse_expr(p)
          SAssign(t.text, val, start_pos)
        } else {
          let e = parse_expr(p)
          if !has_err(p) {
            perr(p, start_pos, "expression statements are not allowed in v0; bind the value with let or return it")
          }
          ignore(e)
          SReturn(dummy_expr(), start_pos)
        }
      }
    }
    _ => {
      let e = parse_expr(p)
      if !has_err(p) {
        perr(p, t.start, "expected a statement, found " + tok_desc(t) + "; v0 has no expression statements")
      }
      ignore(e)
      SReturn(dummy_expr(), t.start)
    }
  }
}

fn parse_fn(p : Parser) -> FnDecl {
  let fn_tok = bump(p)
  let name_tok = peek(p)
  if name_tok.kind != KIdent || is_keyword(name_tok.text) {
    perr(p, name_tok.start, "expected function name after 'fn', found " + tok_desc(name_tok))
    return { name: "", name_pos: fn_tok.start, params: [], ret: TyU32, body: [] }
  }
  ignore(bump(p))
  let lp = peek(p)
  if lp.kind != KLParen {
    perr(p, lp.start, "expected '(' after function name '" + name_tok.text + "', found " + tok_desc(lp))
    return { name: name_tok.text, name_pos: name_tok.start, params: [], ret: TyU32, body: [] }
  }
  ignore(bump(p))
  let params : Array[Param] = []
  if peek(p).kind != KRParen {
    let mut more = true
    while more && !has_err(p) {
      let pn = peek(p)
      if pn.kind != KIdent || is_keyword(pn.text) {
        perr(p, pn.start, "expected parameter name, found " + tok_desc(pn))
        more = false
      } else {
        ignore(bump(p))
        let mut dup = false
        for j = 0; j < params.length(); j = j + 1 {
          if params[j].name == pn.text {
            dup = true
          }
        }
        if dup {
          perr(p, pn.start, "duplicate parameter '" + pn.text + "'")
          more = false
        } else {
          let colon = peek(p)
          if colon.kind != KColon {
            perr(p, colon.start, "expected ':' after parameter '" + pn.text + "', found " + tok_desc(colon))
            more = false
          } else {
            ignore(bump(p))
            let ty = parse_type(p)
            params.push({ name: pn.text, ty: ty, pos: pn.start })
            if !has_err(p) {
              let sep = peek(p)
              if sep.kind == KComma {
                ignore(bump(p))
                if peek(p).kind == KRParen {
                  perr(p, peek(p).start, "expected parameter after ','")
                  more = false
                }
              } else {
                more = false
              }
            } else {
              more = false
            }
          }
        }
      }
    }
  }
  if has_err(p) {
    return { name: name_tok.text, name_pos: name_tok.start, params: params, ret: TyU32, body: [] }
  }
  let rp = peek(p)
  if rp.kind != KRParen {
    perr(p, rp.start, "expected ')' after parameters of '" + name_tok.text + "', found " + tok_desc(rp))
    return { name: name_tok.text, name_pos: name_tok.start, params: params, ret: TyU32, body: [] }
  }
  ignore(bump(p))
  let arrow = peek(p)
  if arrow.kind != KArrow {
    perr(p, arrow.start, "expected '->' after parameter list of '" + name_tok.text + "', found " + tok_desc(arrow))
    return { name: name_tok.text, name_pos: name_tok.start, params: params, ret: TyU32, body: [] }
  }
  ignore(bump(p))
  let ret_pos = peek(p).start
  let ret = parse_type(p)
  if has_err(p) {
    return { name: name_tok.text, name_pos: name_tok.start, params: params, ret: ret, body: [] }
  }
  if ret == TyBuf {
    perr(p, ret_pos, "return type '[u32]' is not supported by v0; return u32 or bool")
    return { name: name_tok.text, name_pos: name_tok.start, params: params, ret: ret, body: [] }
  }
  let body = parse_block(p)
  { name: name_tok.text, name_pos: name_tok.start, params: params, ret: ret, body: body }
}

fn parse_program(p : Parser) -> Array[FnDecl] {
  let fns : Array[FnDecl] = []
  while !has_err(p) && peek(p).kind != KEof {
    let t = peek(p)
    if t.kind == KIdent && t.text == "fn" {
      fns.push(parse_fn(p))
    } else {
      perr(p, t.start, "expected a function declaration starting with 'fn', found " + tok_desc(t))
    }
  }
  fns
}

fn parse_source(source : String) -> Result[Array[FnDecl], String] {
  let src = @utf8.encode(source)
  let toks = lex(src)
  let p : Parser = { toks: toks, pos: 0, err: None }
  let fns = parse_program(p)
  match p.err {
    Some(e) => Err(e)
    None => Ok(fns)
  }
}
