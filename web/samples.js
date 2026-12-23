// Curated Draft 11 interactive presets for GPU Control Flow & ABI v2 Labs.

export const GPU_PRESETS = [
  {
    id: 'mul32',
    label: 'mul32 (v1.fool unmodified)',
    badge: 'Draft 11 Hero',
    description: 'language/v1.fool の mul32 を無改変でそのまま WebGPU 上でコンパイル → 116 bytes Wasm',
    defaultArgs: [12345, 6789],
    isMul32: true,
    source: `// Unmodified mul32 from language/v1.fool (Draft 11 GPU Control Flow)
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
    id: 'popcount32',
    label: 'popcount32',
    badge: 'for + if + bitops',
    description: '32-bit 整数の立っているビット数を GPU 生成 Wasm ループでカウント',
    defaultArgs: [0xdeadbeef],
    source: `// Count set bits in a 32-bit unsigned integer
fn popcount32(x: u32) -> u32 {
  let count: u32 = 0
  for i in 0..32 {
    if ((x >> i) & 1) == 1 {
      count = count + 1
    }
  }
  return count
}`,
  },
  {
    id: 'bitrev32',
    label: 'bit_reverse32',
    badge: 'shift + branch',
    description: '32 ビット左右反転を GPU 上の制御フロー解析で Wasm 化',
    defaultArgs: [0x80000001],
    source: `// Reverse all 32 bits of x
fn bit_reverse32(x: u32) -> u32 {
  let r: u32 = 0
  for i in 0..32 {
    r = r << 1
    if ((x >> i) & 1) == 1 {
      r = r + 1
    }
  }
  return r
}`,
  },
  {
    id: 'fib_iter',
    label: 'fib(n)',
    badge: 'dynamic for bound',
    description: '実行時変数 n を上限とする for 0..n ループ（隠し上限一時変数を GPU が自動割当）',
    defaultArgs: [20],
    source: `// Iterative Fibonacci with dynamic upper bound
fn fib(n: u32) -> u32 {
  let a: u32 = 0
  let b: u32 = 1
  for i in 0..n {
    let next: u32 = a + b
    a = b
    b = next
  }
  return a
}`,
  },
  {
    id: 'rule_flip',
    label: 'Rule Flip (+ > *)',
    badge: 'Data-Driven Rules',
    description: '演算子優先順位テーブルを GPU バッファ経由で反転し、同じソースから別 Wasm を生成',
    defaultArgs: [10],
    source: `// Flip (+ > *) toggle to change precedence on the GPU!
// Normal: 2 + (3 * x) = 32  |  Flipped: (2 + 3) * x = 50
fn expr(x: u32) -> u32 {
  return 2 + 3 * x
}`,
  },
];

export const ABI_PRESETS = [
  {
    id: 'v1_mul32_redat',
    label: 'mul32 + red_at (v1.fool)',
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
    id: 'unseen_probe',
    label: 'unseen_probe (dist check)',
    source: `// Same probe used by bootstrap.dist self-check
fn unseen_probe(x: u32) -> u32 {
  let acc: u32 = 0
  for i in 1..x {
    acc = acc + i * 3
  }
  return acc + 7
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
  {
    id: 'fact_rec',
    label: 'fact (recursion)',
    source: `// Recursive factorial (wrapping u32)
fn fact(n: u32) -> u32 {
  if n <= 1 {
    return 1
  }
  return n * fact(n - 1)
}`,
  },
];
