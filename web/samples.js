// Curated Draft 12 interactive presets for GPU Multi-Function Program Compiler & ABI v2 / Purity Labs.

export const UNMODIFIED_V1_FOOL = `// fool v1 rules, written in the v0 subset accepted by Seed C0.
//
// Operator table rows are [ASCII byte, precedence, direction, meaning ID].
// A larger precedence binds tighter. Direction 0 is left associative and
// direction 1 is right associative.
// Type table rows are [meaning ID, left type, right type, result type].
// Type IDs: 0 = undetermined, 1 = u32, 2 = bool.
// Meaning IDs: 1 = Add, 2 = Mul.
//
// The tables are data returned by v0 functions; the host only reads the
// exported Wasm functions and never keeps a second operator table.

fn op_rows() -> u32 {
  return 2
}

fn op_at(row: u32, col: u32) -> u32 {
  if col == 0 {
    if row == 0 { return 43 } // '+'
    if row == 1 { return 42 } // '*'
  }
  if col == 1 {
    if row == 0 { return 10 }
    if row == 1 { return 20 }
  }
  if col == 2 {
    if row == 0 { return 0 }
    if row == 1 { return 0 }
  }
  if col == 3 {
    if row == 0 { return 1 }
    if row == 1 { return 2 }
  }
  return 4294967295
}

// Meaning ID for an ASCII operator byte, or 0 when the symbol is not in the
// operator table.
fn meaning_of(symbol: u32) -> u32 {
  for row in 0..op_rows() {
    if op_at(row, 0) == symbol {
      return op_at(row, 3)
    }
  }
  return 0
}

fn type_rows() -> u32 {
  return 2
}

fn type_at(row: u32, col: u32) -> u32 {
  if col == 0 {
    if row == 0 { return 1 }
    if row == 1 { return 2 }
  }
  if col == 1 {
    if row == 0 { return 1 }
    if row == 1 { return 1 }
  }
  if col == 2 {
    if row == 0 { return 1 }
    if row == 1 { return 1 }
  }
  if col == 3 {
    if row == 0 { return 1 }
    if row == 1 { return 1 }
  }
  return 4294967295
}

// Type judgement: result type ID for (meaning, left type, right type), or 0
// when no row of the type table matches.
fn type_of(meaning: u32, left: u32, right: u32) -> u32 {
  for row in 0..type_rows() {
    if type_at(row, 0) == meaning {
      if type_at(row, 1) == left {
        if type_at(row, 2) == right {
          return type_at(row, 3)
        }
      }
    }
  }
  return 0
}

// Multiplication of two u32 values by shift-and-add, wrapping modulo 2^32.
fn mul32(a: u32, b: u32) -> u32 {
  let acc: u32 = 0
  for i in 0..32 {
    if ((b >> i) & 1) == 1 {
      acc = acc + (a << i)
    }
  }
  return acc
}

// Reference evaluation of one binary operator meaning.
fn eval_ref(meaning: u32, a: u32, b: u32) -> u32 {
  if meaning == 1 {
    return a + b
  }
  if meaning == 2 {
    return mul32(a, b)
  }
  return 0
}`;

export const GPU_PRESETS = [
  {
    id: 'v1_full',
    label: 'language/v1.fool 全文 (8関数 → 681 B)',
    badge: 'Draft 12 M3 Hero',
    description: '無改変 language/v1.fool 全 8 関数（相互呼び出し・異シグネチャ）を GPU で 1 モジュール 681 bytes Wasm へ直接生成',
    defaultArgsByFn: {
      op_rows: [],
      op_at: [1, 0],
      meaning_of: [42],
      type_rows: [],
      type_at: [0, 3],
      type_of: [2, 1, 1],
      mul32: [12345, 6789],
      eval_ref: [2, 12345, 6789],
    },
    source: UNMODIFIED_V1_FOOL,
  },
  {
    id: 'm2_forward_ref',
    label: 'M2 前方参照 (quad → twice, 82 B)',
    badge: 'Forward Ref',
    description: '宣言前に定義された twice を quad から呼び出し（GPU 宣言表 + コールグラフ解決 → 82 bytes）',
    defaultArgsByFn: {
      quad: [21],
      twice: [21],
    },
    source: `// Draft 12 M2: forward reference across functions in a single GPU module
fn quad(x: u32) -> u32 {
  return twice(twice(x))
}

fn twice(x: u32) -> u32 {
  return x + x
}`,
  },
  {
    id: 'mul32',
    label: 'mul32 単体 (116 B)',
    badge: 'Single Fn',
    description: 'language/v1.fool の mul32 単体（GPU Control Flow / Fallback でも動作）',
    defaultArgsByFn: {
      mul32: [12345, 6789],
    },
    source: `// Unmodified mul32 from language/v1.fool
fn mul32(a: u32, b: u32) -> u32 {
  let acc: u32 = 0
  for i in 0..32 {
    if ((b >> i) & 1) == 1 {
      acc = acc + (a << i)
    }
  }
  return acc
}`,
  },
  {
    id: 'err_return_paths',
    label: '全経路 return 検査 (E0006 拒否)',
    badge: 'Task A + Lean 4',
    description: 'else の無い if は必ず return しないため GPU が E0006 で拒否（Lean 4 ReturnPaths.lean で健全性証明済）',
    source: `// Draft 12 Task A: all-paths return analysis on GPU
// Missing return when x == 0 -> rejected with E0006 at closing '}'
fn maybe_return(x: u32) -> u32 {
  if x > 0 {
    return x + 1
  }
}`,
  },
  {
    id: 'err_mutual_rec',
    label: '相互再帰サイクル検出 (E0006 拒否)',
    badge: 'Bitset Closure',
    description: 'GPU ビットセット推移閉包で a -> b -> a の相互再帰サイクルを検出して E0006 拒否',
    source: `// Draft 12 M2: mutual recursion detected by GPU bitset transitive closure
fn ping(x: u32) -> u32 {
  return pong(x)
}

fn pong(x: u32) -> u32 {
  return ping(x)
}`,
  },
  {
    id: 'rule_flip',
    label: 'Rule Flip (+ > *)',
    badge: 'Data-Driven Rules',
    description: '演算子優先順位テーブルを GPU バッファ経由で反転し、同じソースから別 Wasm を生成',
    defaultArgsByFn: {
      expr: [10],
    },
    source: `// Flip (+ > *) toggle to change precedence on the GPU!
// Normal: 2 + (3 * x) = 32  |  Flipped: (2 + 3) * x = 50
fn expr(x: u32) -> u32 {
  return 2 + 3 * x
}`,
  },
];

export const ABI_PRESETS = [
  {
    id: 'purity_shadow',
    label: 'Purity: mload8 シャドーイング (PURE PASS)',
    source: `// Draft 12 ADR §13: Capability purity inspects Wasm opcodes (0x28..0x40),
// NOT function names! A pure function named \`mload8\` passes \`program\` profile.
fn mload8(x: u32) -> u32 {
  return x + 42
}

fn run(n: u32) -> u32 {
  return mload8(n) * 2
}`,
  },
  {
    id: 'purity_tainted',
    label: 'Purity: 間接メモリアクセス汚染 (REJECTED)',
    source: `// Draft 12 ADR §13: \`entry\` has no direct memory op, but calls \`peek\`,
// which emits i32.load (0x28). Call-graph taint flags \`entry\` as error=8 (purity).
fn peek(addr: u32) -> u32 {
  return mload32(addr)
}

fn entry(x: u32) -> u32 {
  return peek(0) + x
}`,
  },
  {
    id: 'v1_mul32_sum',
    label: 'mul32 + sum_squares',
    source: `// Full fool-lang functions compiled via ABI v2 (zero memgrow)
fn mul32(a: u32, b: u32) -> u32 {
  let acc: u32 = 0
  for i in 0..32 {
    if ((b >> i) & 1) == 1 {
      acc = acc + (a << i)
    }
  }
  return acc
}

fn sum_squares(n: u32) -> u32 {
  let acc: u32 = 0
  for i in 1..n {
    acc = acc + mul32(i, i)
  }
  return acc
}`,
  },
  {
    id: 'collatz',
    label: 'collatz_steps (while + if)',
    source: `// Count Collatz steps until reaching 1
fn collatz_steps(n: u32) -> u32 {
  let x: u32 = n
  let steps: u32 = 0
  while x > 1 {
    if (x & 1) == 0 {
      x = x >> 1
    } else {
      x = x * 3 + 1
    }
    steps = steps + 1
  }
  return steps
}`,
  },
];
