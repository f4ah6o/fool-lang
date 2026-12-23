// UTF-8 byte lexer. Positions are UTF-8 byte offsets, half-open.

enum Kind {
  KIdent
  KNum
  KLParen
  KRParen
  KLBrace
  KRBrace
  KLBracket
  KRBracket
  KColon
  KComma
  KArrow
  KDotDot
  KPlus
  KShl
  KShr
  KAmp
  KEqEq
  KNotEq
  KLt
  KLe
  KGt
  KGe
  KEq
  KStar
  KInvalid
  KEof
} derive(Eq)

struct Tok {
  kind : Kind
  start : Int
  end : Int
  text : String
}

fn ascii_slice(src : Bytes, start : Int, end : Int) -> String {
  let sb = StringBuilder()
  for i = start; i < end; i = i + 1 {
    sb.write_char(src.at(i).to_char())
  }
  sb.to_string()
}

fn is_digit(b : Int) -> Bool {
  b >= 48 && b <= 57
}

fn is_letter(b : Int) -> Bool {
  (b >= 65 && b <= 90) || (b >= 97 && b <= 122) || b == 95
}

fn is_ident_char(b : Int) -> Bool {
  is_letter(b) || is_digit(b)
}

fn tok_at(src : Bytes, kind : Kind, start : Int, end : Int) -> Tok {
  { kind: kind, start: start, end: end, text: ascii_slice(src, start, end) }
}

fn lex(src : Bytes) -> Array[Tok] {
  let out : Array[Tok] = []
  let n = src.length()
  let mut i = 0
  while i < n {
    let b = src.at(i).to_int()
    if b == 32 || b == 9 || b == 13 || b == 10 {
      i = i + 1
    } else if b == 47 && i + 1 < n && src.at(i + 1).to_int() == 47 {
      // line comment
      i = i + 2
      while i < n && src.at(i).to_int() != 10 {
        i = i + 1
      }
    } else if is_letter(b) {
      let s = i
      i = i + 1
      while i < n && is_ident_char(src.at(i).to_int()) {
        i = i + 1
      }
      out.push(tok_at(src, KIdent, s, i))
    } else if is_digit(b) {
      let s = i
      i = i + 1
      while i < n && is_digit(src.at(i).to_int()) {
        i = i + 1
      }
      out.push(tok_at(src, KNum, s, i))
    } else {
      let s = i
      let next = if i + 1 < n { src.at(i + 1).to_int() } else { -1 }
      let mut kind = KInvalid
      let mut len = 1
      if b == 40 {
        kind = KLParen
      } else if b == 41 {
        kind = KRParen
      } else if b == 123 {
        kind = KLBrace
      } else if b == 125 {
        kind = KRBrace
      } else if b == 91 {
        kind = KLBracket
      } else if b == 93 {
        kind = KRBracket
      } else if b == 58 {
        kind = KColon
      } else if b == 44 {
        kind = KComma
      } else if b == 43 {
        kind = KPlus
      } else if b == 42 {
        kind = KStar
      } else if b == 45 && next == 62 {
        kind = KArrow
        len = 2
      } else if b == 60 && next == 60 {
        kind = KShl
        len = 2
      } else if b == 60 && next == 61 {
        kind = KLe
        len = 2
      } else if b == 60 {
        kind = KLt
      } else if b == 62 && next == 62 {
        kind = KShr
        len = 2
      } else if b == 62 && next == 61 {
        kind = KGe
        len = 2
      } else if b == 62 {
        kind = KGt
      } else if b == 61 && next == 61 {
        kind = KEqEq
        len = 2
      } else if b == 61 {
        kind = KEq
      } else if b == 33 && next == 61 {
        kind = KNotEq
        len = 2
      } else if b == 38 && next == 38 {
        len = 2
        kind = KInvalid
      } else if b == 38 {
        kind = KAmp
      } else if b == 124 && next == 124 {
        len = 2
        kind = KInvalid
      } else if b == 46 && next == 46 {
        kind = KDotDot
        len = 2
      } else {
        // unsupported single character or operator; consume one UTF-8 byte
        len = 1
        kind = KInvalid
      }
      i = i + len
      if b >= 128 {
        out.push({ kind: KInvalid, start: s, end: i, text: "<non-ASCII>" })
      } else {
        out.push(tok_at(src, kind, s, i))
      }
    }
  }
  out.push({ kind: KEof, start: n, end: n, text: "" })
  out
}
