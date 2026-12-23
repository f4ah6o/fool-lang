// AST for the v0 subset accepted by Seed C0.

enum Ty {
  TyU32
  TyBool
  TyBuf
} derive(Eq)

enum Op {
  OpAdd
  OpShl
  OpShr
  OpAnd
  OpEq
  OpNe
  OpLt
  OpLe
  OpGt
  OpGe
} derive(Eq)

enum Expr {
  ELit(UInt32, Int)              // value, byte position
  EBool(Bool, Int)               // value, byte position
  EVar(String, Int)              // name, byte position
  ECall(String, Array[Expr], Int) // callee name, args, callee byte position
  ELen(Expr, Int)                // len(buf), byte position of len
  EIndex(String, Expr, Int)      // buf[index], buffer name, index, byte position of buf
  EBin(Op, Expr, Expr, Int)      // operator, left, right, operator byte position
}

enum Stmt {
  SLet(String, Ty, Expr, Int, Int)      // name, type, init, name position, type position
  SAssign(String, Expr, Int)            // name, value, name position
  SIf(Expr, Array[Stmt], Array[Stmt]?, Int) // cond, then, else?, if position
  SFor(String, Expr, Expr, Array[Stmt], Int) // var, start, end, body, for position
  SReturn(Expr, Int)                    // value, return position
}

struct Param {
  name : String
  ty : Ty
  pos : Int
}

struct FnDecl {
  name : String
  name_pos : Int
  params : Array[Param]
  ret : Ty
  body : Array[Stmt]
}

fn is_keyword(s : String) -> Bool {
  match s {
    "fn" | "let" | "if" | "else" | "for" | "in" | "return" | "true" | "false"
    | "u32" | "bool" | "len" => true
    _ => false
  }
}
