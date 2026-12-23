"""E04 の独立試験。

実行（fool/ で）:
    .venv/bin/python -m unittest research.e04.tests.test_e04 -v

実装のキー・スタック・再走査は使わず、oracle.py の操車場法パーサと Python ast を
期待値にする。E03 の原本 fool/original/fool-probe.py は、E03 の数値の再現と
固定長モデルが E03 と同じ結果・同じ比較回数になることの照合にだけ使う。
"""

from __future__ import annotations

import ast
import importlib.util
import random
import unittest
from functools import lru_cache
from pathlib import Path

from research.e04 import impl
from research.e04.tests import oracle

ORIGINAL_PATH = Path(__file__).resolve().parents[3] / "original" / "fool-probe.py"
_spec = importlib.util.spec_from_file_location("fool_probe_original_for_e04", ORIGINAL_PATH)
assert _spec is not None and _spec.loader is not None
original = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(original)

CONFIG_LABELS = [c[0] for c in impl.CONFIGS]
CONFIGS = {c[0]: c for c in impl.CONFIGS}


def random_expr(rng: random.Random, depth: int) -> str:
    """E03 と同じ生成器（変数 x,y,z、演算子 +,*、括弧は確率1/2）。"""
    if not depth or rng.random() < 0.25:
        return rng.choice("xyz")
    t = random_expr(rng, depth - 1) + rng.choice("+*") + random_expr(rng, depth - 1)
    return "(" + t + ")" if rng.random() < 0.5 else t


def check_all_configs(source: str, config_labels=CONFIG_LABELS, guard: bool = False):
    expected = oracle.parse_parents(source)
    for label in config_labels:
        out, stats = impl.run_config(source, CONFIGS[label], guard=guard)
        if out != expected:
            raise AssertionError(f"{label} mismatch on {source!r}: {out} != {expected}")
        if stats["key_comparisons_total"] != (
            stats["stack"]
            + stats["inblock_rescan"]
            + stats["block_tree_build"]
            + stats["block_tree_search"]
            + stats["hit_rescan"]
            + stats["merge"]
        ):
            raise AssertionError(f"counter sum mismatch for {label}: {stats}")
        if stats["e03_q_analog"] != stats["key_comparisons_total"]:
            raise AssertionError(f"q_analog mismatch for {label}: {stats}")


@lru_cache(maxsize=1)
def exhaustive_short() -> tuple[str, ...]:
    return tuple(oracle.generate_valid(9))


@lru_cache(maxsize=1)
def valid_max_stack() -> dict[tuple[str, int], tuple[int, str]]:
    """長さ9以下の全正しい式で、固定長モデルが実際に使った最大スロット数。"""
    best: dict[tuple[str, int], tuple[int, str]] = {}
    for label in ("fixed_1", "fixed_4", "fixed_8", "fixed_16", "fixed_32"):
        cfg = CONFIGS[label]
        width = cfg[2]
        top = 0
        witness = ""
        for source in exhaustive_short():
            _, stats = impl.run_config(source, cfg)
            if stats["max_stack"] > top:
                top = stats["max_stack"]
                witness = source
        best[("fixed", width)] = (top, witness)
    return best


class OracleTests(unittest.TestCase):
    def test_oracle_agrees_with_python_ast(self):
        rng = random.Random(20261223)
        checked = 0
        for _ in range(800):
            source = random_expr(rng, 5)
            self.assertEqual(oracle.parse_parents(source), oracle.ast_parents(source), source)
            checked += 1
        for source in oracle.generate_valid(7):
            self.assertEqual(oracle.parse_parents(source), oracle.ast_parents(source), source)
            checked += 1
        self.assertGreater(checked, 1500)

    def test_oracle_rejects_invalid(self):
        for bad in ("", "x+", "()", "x(y)", "x**y", "(x", "x)", "xy", "+x", "x y", "x*"):
            with self.assertRaises(ValueError, msg=bad):
                oracle.parse_parents(bad)


class CorrectnessTests(unittest.TestCase):
    def test_exhaustive_short_all_configs(self):
        sources = exhaustive_short()
        # 長さ1,3,5,7,9の全正しい式。長さ9は N=16 なので幅8・4でも複数ブロックになる。
        self.assertEqual(len(sources), 3 + 21 + 165 + 1407 + 12711)
        for source in sources:
            check_all_configs(source)
        # 固定長モデルの最大使用量が容量を超えず、可変長参照と結果が一致することは
        # check_all_configs で確認済み。ここでは使用量の上限も確かめる。
        for (variant, width), (top, witness) in valid_max_stack().items():
            self.assertLessEqual(top, width)
            self.assertGreaterEqual(top, 1)
            self.assertTrue(witness)

    def test_exhaustive_length11_all_configs(self):
        sources = [s for s in oracle.generate_valid(11) if len(s) == 11]
        self.assertEqual(len(sources), 119721)
        for source in sources:
            check_all_configs(source)

    def test_random_fixed_seeds_all_configs(self):
        total = 0
        for seed, count, depth in ((777, 3000, 6), (42, 1000, 6), (123, 1000, 6), (20261223, 1000, 6), (99, 400, 8)):
            rng = random.Random(seed)
            for _ in range(count):
                source = random_expr(rng, depth)
                check_all_configs(source)
                total += 1
        self.assertEqual(total, 6400)

    def test_empty_and_limit_only_inputs(self):
        for source in ("", "()", "()()", "((", "))", "   ", "(())", "((()))"):
            for label in CONFIG_LABELS:
                out, stats = impl.run_config(source, CONFIGS[label], guard=True)
                self.assertEqual(out, {}, f"{label} on {source!r}")
                self.assertGreaterEqual(stats["key_comparisons_total"], 0)
        # 空入力の詰め物は E03 と同じ N=2。
        keys, n, limit = impl.build_keys("", guard=True)
        self.assertEqual(n, 2)
        self.assertEqual(keys[:], [limit, limit])
        # 長さ3の式は N=4 に埋められ、添字3の詰め物は結果に現れない。
        out, _ = impl.run_variant("x+y", "rescan", 8, guard=True)
        self.assertEqual(out, {0: 1, 1: None, 2: 1})
        self.assertNotIn(3, out)

    def test_reverse_scan_index_zero(self):
        valid = ("x", "x+y", "x+x", "x*x+x", "x+" * 7 + "x", "x+" * 15 + "x", "(" * 7 + "x+" + "x" + ")" * 7)
        for source in valid:
            check_all_configs(source, guard=True)
        # 先頭が演算子の列も添字0まで逆走査する。構文は正しくないが添字の検査になる。
        for source in ("+x", "*x+x", "+" + "x" * 8):
            for label in CONFIG_LABELS:
                out, _ = impl.run_config(source, CONFIGS[label], guard=True)
                self.assertTrue(all(isinstance(k, int) and k >= 0 for k in out))
                self.assertTrue(all(v is None or v >= 0 for v in out.values()))

    def test_sentinel_and_padding_never_selected(self):
        rng = random.Random(314159)
        samples = [random_expr(rng, 6) for _ in range(300)]
        samples += [
            "x+" * 2048 + "y",
            "x+(" * 1024 + "y" + ")" * 1024,
            "(" * 2047 + "x" + ")" * 2047 + "+y",
        ]
        for source in samples:
            keys, n, limit = impl.build_keys(source)
            real = [k for k in keys if k != limit]
            self.assertTrue(all(k < limit for k in real))
            expected_keys = {i for i, c in enumerate(source) if c in "xyz+*"}
            for label in CONFIG_LABELS:
                out, _ = impl.run_config(source, CONFIGS[label])
                self.assertEqual(set(out), expected_keys, f"{label} keys on len={len(source)}")
                for v in out.values():
                    self.assertTrue(v is None or v in expected_keys)

    def test_side_effect_free_and_deterministic(self):
        source = "x+(x*(y+x))+z*x"
        for label in CONFIG_LABELS:
            out1, stats1 = impl.run_config(source, CONFIGS[label], guard=True)
            out2, stats2 = impl.run_config(source, CONFIGS[label], guard=True)
            self.assertEqual(out1, out2)
            self.assertEqual(stats1, stats2)


class FixedCapacityTests(unittest.TestCase):
    def test_fixed_storage_is_non_resizable_ctypes_array(self):
        import ctypes

        for w in impl.WIDTHS:
            arr = impl.new_fixed_stack(w)
            self.assertIsInstance(arr, ctypes.Array)
            self.assertEqual(len(arr), w)
            self.assertEqual(ctypes.sizeof(arr), 4 * w)  # c_uint32 の w スロット
            self.assertFalse(hasattr(arr, "append"))
            self.assertFalse(hasattr(arr, "pop"))
            arr[w - 1] = w - 1
            self.assertEqual(arr[w - 1], w - 1)
            with self.assertRaises(IndexError):
                arr[w] = 1  # 容量を超える添字代入はできない
        zero = impl.new_fixed_stack(0)
        self.assertEqual(len(zero), 0)
        with self.assertRaises(IndexError):
            zero[0] = 1
        # 動的版は従来どおり Python リストで、固定長モデルとは別物であること。
        _, dyn_stats = impl.run_stack("x+x", 8, None)
        _, fix_stats = impl.run_stack("x+x", 8, 8)
        self.assertEqual(dyn_stats["stack_storage"], "Python list (dynamic)")
        self.assertEqual(fix_stats["stack_storage"], "ctypes.c_uint32 * 8 (non-resizable)")
        self.assertTrue(dyn_stats["stack_storage"] != fix_stats["stack_storage"])

    def test_full_capacity_is_used_and_overflow_is_detected(self):
        # 'x'*w はキーが単調増加するので、幅 w の1ブロックでスロットを w 個使う。
        for w in impl.WIDTHS:
            out, stats = impl.run_stack("x" * w, w, capacity=w, guard=True)
            self.assertEqual(stats["max_stack"], w)
            self.assertTrue(stats["stack_storage"].startswith("ctypes.c_uint32 *"))
            # 2個目以降は直前の x よりキーが大きいので、pop せず成功比較1回で積む。
            # 左右2方向をそれぞれ走査するので 2*(w-1) 回。
            self.assertEqual(stats["stack"], 2 * (w - 1))
            with self.assertRaises(OverflowError):
                impl.run_stack("x" * w, w, capacity=w - 1, guard=True)
        out, stats = impl.run_stack("x" * 8, 8, capacity=8, guard=True)
        self.assertEqual(stats["max_stack"], 8)
        self.assertEqual(len(out), 8)

    def test_valid_expression_reaches_observed_maximum_and_overflows_below_it(self):
        observed = valid_max_stack()
        for (variant, width), (top, witness) in observed.items():
            out, stats = impl.run_stack(witness, width, capacity=width)
            self.assertEqual(stats["max_stack"], top, witness)
            self.assertEqual(out, oracle.parse_parents(witness))
            with self.assertRaises(OverflowError):
                impl.run_stack(witness, width, capacity=top - 1)
        # 正しい式でも幅8で最大何スロット使うかを明示（結果は REPORT に記録）。
        self.assertIn(("fixed", 8), observed)

    def test_fixed_equals_dynamic_reference(self):
        rng = random.Random(8888)
        for _ in range(200):
            source = random_expr(rng, 6)
            for w in impl.WIDTHS:
                dyn, ds = impl.run_stack(source, w, None)
                fix, fs = impl.run_stack(source, w, w)
                self.assertEqual(dyn, fix)
                for key in ("stack", "block_tree_build", "block_tree_search", "hit_rescan", "merge", "key_comparisons_total", "e03_q_analog"):
                    self.assertEqual(ds[key], fs[key], f"{key} width={w} on {source}")
                self.assertEqual(fs["max_stack"], ds["max_stack"])
                self.assertLessEqual(fs["max_stack"], w)


class E03ReproductionTests(unittest.TestCase):
    def test_dynamic_matches_original_counts_and_results(self):
        inputs = [
            ("flat", "x+" * 2048 + "y"),
            ("right", "x+(" * 1024 + "y" + ")" * 1024),
            ("deep", "(" * 2047 + "x" + ")" * 2047 + "+y"),
        ]
        expected_q = {
            ("flat", 1): 44027,
            ("flat", 8): 33274,
            ("flat", 1 << 30): 14333,
            ("right", 1): 29774,
            ("right", 8): 22605,
            ("right", 1 << 30): 7165,
            ("deep", 1): 8254,
            ("deep", 8): 8246,
            ("deep", 1 << 30): 4,
        }
        for name, source in inputs:
            for w in (1, 4, 8, 16, 32, 1 << 30):
                orig_out, orig_q = original.parents(source, w)
                out, stats = impl.run_stack(source, w, None)
                self.assertEqual(out, orig_out, f"{name} w={w}")
                self.assertEqual(stats["key_comparisons_total"], orig_q, f"{name} w={w}")
                if (name, w) in expected_q:
                    self.assertEqual(orig_q, expected_q[(name, w)], f"E03 table {name} w={w}")
            # 固定長8と再走査8も同じ結果になる。
            expected = oracle.parse_parents(source)
            for label in ("fixed_8", "rescan_8", "fixed_32", "rescan_32", "seq"):
                out, _ = impl.run_config(source, CONFIGS[label])
                self.assertEqual(out, expected, f"{name} {label}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
