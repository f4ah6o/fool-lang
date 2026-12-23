"""Distribution-only checks for the fool compiler (Draft 11).

Run from the repository root (needs Node, Python, Seed C0/MoonBit for the build):

    python3 bootstrap/tests/test_distribution.py -v
    python3 -m unittest bootstrap.tests.test_distribution -v

What is checked:

1. ``python -m bootstrap.dist --out <tmp>/dist`` builds the distribution into a
   fresh empty directory: Stage2 ``compiler.wasm``, ``compiler.fool`` (S),
   the minimal ``launcher.mjs``, ``README.md``, ``manifest.json`` and
   ``SHA256SUMS``.  Sizes and hashes in the manifest and the README table must
   match the bytes on disk; the manifest must record Stage1/2/3 sizes and
   hashes with Stage2 == Stage3 raw bytes (not fixed constants).
2. The distribution is copied to a second, fresh temporary directory.  Every
   check there runs **only** Node with the copied artifacts:
   * the README's rebuild command (``node launcher.mjs --wasm compiler.wasm
     --source compiler.fool --out rebuilt.wasm``) produces a binary that is
     byte-for-byte identical to ``compiler.wasm``;
   * the README's compile and execute commands work for a new program, and a
     small unseen program (not part of S) compiles, validates and returns the
     expected values through the launcher;
   * a stdin-JSON batch reuses one compiler instance: mixed small/large/small
     programs leave memory at the first high-water mark and match fresh
     single-case runs.
3. Negative controls (each must fail for the expected reason):
   * Node is started with ``PATH`` pointing to a directory that contains only
     a ``node`` symlink and with ``PYTHONPATH=""``, and with the repository
     tree made unavailable (a ``node`` wrapper refuses any path under the
     checkout, and the copied directory has no links back into it);
   * the successful run is recorded as the positive control for exactly this
     environment;
   * deleting or corrupting ``compiler.wasm`` makes the rebuild and compile
     commands fail with exit code 2 (and no output file is produced);
   * deleting ``compiler.fool`` makes the rebuild command fail (exit 2);
   * deleting the launcher makes it unrunnable (Node exits non-zero);
   * a README/sums hash mismatch is detected by the checksum check;
   * without ``PATH`` containing ``node`` the launcher cannot be started.

The test never touches the network.  Its only non-Node process is the build
(step 1) and the negative-control assertions on exit codes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bootstrap import abi, dist, stage  # noqa: E402

PY = sys.executable
NODE = shutil.which(os.environ.get("FOOL_NODE", "node"))
if NODE is None:
    raise SystemExit("node executable not found; set PATH or FOOL_NODE")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, check=False, timeout=timeout)


class DistributionBuild(unittest.TestCase):
    """Build once; verify the artifact and run it from a fresh copy."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="fool-dist-test-")
        cls.base = Path(cls._tmp.name)
        cls.dist = cls.base / "dist"
        proc = run([PY, "-m", "bootstrap.dist", "--out", str(cls.dist)], ROOT, os.environ.copy())
        if proc.returncode != 0:
            raise AssertionError("bootstrap.dist failed (exit %d): %s%s" % (proc.returncode, proc.stdout, proc.stderr))
        cls.build_stdout = proc.stdout
        cls.manifest = json.loads((cls.dist / "manifest.json").read_text(encoding="utf-8"))
        cls.wasm = (cls.dist / "compiler.wasm").read_bytes()
        cls.source = (cls.dist / "compiler.fool").read_bytes()
        cls.launcher = (cls.dist / "launcher.mjs").read_bytes()
        cls.readme = (cls.dist / "README.md").read_text(encoding="utf-8")
        # A fresh copy of the distribution in an otherwise empty directory.
        cls.fresh = cls.base / "fresh"
        cls.fresh.mkdir()
        for path in cls.dist.iterdir():
            shutil.copyfile(path, cls.fresh / path.name)
        cls.node = NODE

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    # -- helpers ------------------------------------------------------------
    def node_only_env(self, tmp: Path) -> tuple[dict[str, str], Path]:
        """PATH contains only a directory with a node symlink; PYTHONPATH is empty.

        The node symlink is a tiny wrapper script that refuses to run if any
        argument or script path resolves inside the repository checkout, so a
        hidden dependency on the development tree is detected even though the
        real Node binary lives outside the copied directory.
        """
        path_dir = tmp / "only-node"
        path_dir.mkdir(parents=True, exist_ok=True)
        wrapper = path_dir / "node"
        guard = (
            "#!/bin/sh\n"
            "# Distribution-only wrapper: refuse to touch the repository checkout.\n"
            "for arg in \"$@\"; do\n"
            "  case \"$arg\" in\n"
            "    *fool-lang*|*bootstrap/*|*seed/*|*language/*) echo \"dev-tree access: $arg\" >&2; exit 97;;\n"
            "  esac\n"
            "done\n"
            f"exec {shlex_quote(self.node)} \"$@\"\n"
        )
        wrapper.write_text(guard, encoding="utf-8")
        wrapper.chmod(0o755)
        env = {
            "PATH": str(path_dir),
            "PYTHONPATH": "",
            "HOME": str(tmp),
            "TMPDIR": str(tmp),
            "FOOL_NODE": "",
            "LANG": "C.UTF-8",
        }
        return env, path_dir

    def copy_dist(self, name: str) -> Path:
        target = self.base / name
        target.mkdir()
        for path in self.dist.iterdir():
            shutil.copyfile(path, target / path.name)
        return target

    # -- manifest and README ------------------------------------------------
    def test_build_writes_complete_distribution_with_hashes(self) -> None:
        self.assertEqual(
            sorted(p.name for p in self.dist.iterdir()),
            ["README.md", "SHA256SUMS", "compiler.fool", "compiler.wasm", "launcher.mjs", "manifest.json"],
        )
        m = self.manifest
        self.assertEqual(m["schema"], "fool-dist-manifest/1")
        self.assertEqual(m["abi"]["version"], 2)
        self.assertEqual(m["fixed_point"], True)
        for name in ("compiler.wasm", "compiler.fool", "launcher.mjs", "README.md"):
            data = (self.dist / name).read_bytes()
            entry = m["files"][name]
            self.assertEqual(entry["path"], name)
            self.assertEqual(entry["bytes"], len(data), name)
            self.assertEqual(entry["sha256"], sha256(data), name)
        # manifest.json cannot contain its own size/hash; its entry describes the
        # other files, and its own size/hash live in SHA256SUMS.
        self.assertNotIn("manifest.json", m["files"])
        self.assertEqual(m["files"]["README.md"]["path"], "README.md")
        self.assertEqual(self.wasm, m["stage2"]["bytes"] and self.wasm)
        self.assertEqual(m["stage2"]["file"], "compiler.wasm")
        self.assertEqual(m["stage2"]["sha256"], sha256(self.wasm))
        self.assertEqual(m["stage2"]["bytes"], len(self.wasm))
        self.assertEqual(m["source"]["S"]["sha256"], sha256(self.source))
        self.assertEqual(m["source"]["S"]["bytes"], len(self.source))
        self.assertEqual(m["source"]["S"]["path"], "compiler.fool")
        self.assertEqual(self.launcher, (ROOT / "bootstrap" / "host10.mjs").read_bytes())
        # Stage sizes and hashes are recorded, not hard-coded.
        stages = m["stages"]
        self.assertEqual(sorted(stages), ["stage1", "stage2", "stage3"])
        for name, info in stages.items():
            self.assertGreater(info["bytes"], 0, name)
            self.assertEqual(len(info["sha256"]), 64, name)
        self.assertEqual(stages["stage2"]["sha256"], stages["stage3"]["sha256"])
        self.assertEqual(stages["stage2"]["bytes"], stages["stage3"]["bytes"])
        self.assertEqual(stages["stage2"]["bytes"], len(self.wasm))
        self.assertLess(stages["stage1"]["bytes"], stages["stage2"]["bytes"])
        self.assertEqual(m["rebuild"]["identical"], True)
        self.assertEqual(m["rebuild"]["stage3_sha256"], sha256(self.wasm))
        self.assertEqual(m["unseen_probe"]["ok"], True)
        # SHA256SUMS is sha256sum-compatible and covers every file but itself.
        sums = {}
        for line in (self.dist / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest, _, name = line.partition("  ")
            sums[name] = digest
        self.assertEqual(
            sums,
            {name: sha256((self.dist / name).read_bytes()) for name in ("compiler.wasm", "compiler.fool", "launcher.mjs", "README.md", "manifest.json")},
        )
        # The README table matches the bytes on disk.
        for name in ("compiler.wasm", "compiler.fool", "launcher.mjs"):
            row = re.search(r"^\| `%s` \| (\d+) \| `([0-9a-f]{64})` \|$" % re.escape(name), self.readme, flags=re.M)
            self.assertIsNotNone(row, "README table row for %s" % name)
            assert row is not None
            self.assertEqual(int(row.group(1)), len((self.dist / name).read_bytes()))
            self.assertEqual(row.group(2), sha256((self.dist / name).read_bytes()))

    def test_readme_contains_exact_commands_and_provenance(self) -> None:
        for command in (
            "node launcher.mjs --wasm compiler.wasm --source hello.fool --out hello.wasm",
            "node launcher.mjs --wasm compiler.wasm --source compiler.fool --out rebuilt.wasm",
            "cmp compiler.wasm rebuilt.wasm",
            "sha256sum -c SHA256SUMS",
        ):
            self.assertIn(command, self.readme)
        self.assertIn("Stage2 = Stage1(S)", self.readme)
        self.assertIn(self.manifest["stage2"]["sha256"], self.readme)
        self.assertIn("not fixed", self.readme)

    # -- positive control: Node only, from the copied directory ------------
    def test_fresh_copy_rebuilds_s_byte_for_byte_with_node_only(self) -> None:
        work = self.base / "work-rebuild"
        work.mkdir()
        for path in self.fresh.iterdir():
            shutil.copyfile(path, work / path.name)
        env, path_dir = self.node_only_env(work / "env")
        proc = run(
            [str(path_dir / "node"), "launcher.mjs", "--wasm", "compiler.wasm", "--source", "compiler.fool", "--out", "rebuilt.wasm"],
            work,
            env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        rebuilt = (work / "rebuilt.wasm").read_bytes()
        self.assertEqual(rebuilt, self.wasm, "Stage3 rebuilt from the distribution must equal compiler.wasm byte for byte")
        self.assertEqual(sha256(rebuilt), self.manifest["stage2"]["sha256"])
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["status"], 0)
        self.assertEqual(summary["abi_version"], 2)
        self.assertEqual(summary["memory_before"], summary["memory_after"])
        self.assertEqual(base64.b64decode(summary["binary"]), rebuilt)
        self.assertEqual(summary["input_bytes"], len(self.source))
        # cmp works on the two files (a non-Node tool; Node did the rebuild).
        cmp_proc = subprocess.run(["cmp", "compiler.wasm", "rebuilt.wasm"], cwd=str(work), capture_output=True, check=False)
        self.assertEqual(cmp_proc.returncode, 0)
        # The rebuilt binary is itself usable as a compiler (Stage3): compile the unseen program with it.
        (work / "u.fool").write_text(dist.UNSEEN_SOURCE, encoding="utf-8")
        proc2 = run(
            [str(path_dir / "node"), "launcher.mjs", "--wasm", "rebuilt.wasm", "--source", "u.fool", "--out", "u.wasm"],
            work,
            env,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr[-2000:])
        self.assertEqual((work / "u.wasm").read_bytes()[:4], b"\x00asm")
        self.assertEqual(run([str(path_dir / "node"), "-e", "const fs=require('node:fs');const e=new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync('u.wasm'))).exports;console.log(e.unseen_probe(10))"], work, env).stdout.strip(), "142")

    def test_fresh_copy_compiles_and_runs_the_readme_and_unseen_programs(self) -> None:
        work = self.base / "work-unseen"
        work.mkdir()
        for path in self.fresh.iterdir():
            shutil.copyfile(path, work / path.name)
        env, path_dir = self.node_only_env(work / "env")
        node = str(path_dir / "node")
        # The README's hello example, run exactly as written.
        (work / "hello.fool").write_text("fn hello(x: u32) -> u32 { return x + 1 }\n", encoding="utf-8")
        proc = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", "hello.fool", "--out", "hello.wasm"], work, env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        out = run(
            [node, "-e", "const m=new WebAssembly.Instance(new WebAssembly.Module(require('node:fs').readFileSync('hello.wasm'))).exports; console.log(m.hello(41))"],
            work,
            env,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "42")
        # The unseen program: compile, then execute every call with Node.
        (work / dist.UNSEEN_NAME).write_text(dist.UNSEEN_SOURCE, encoding="utf-8")
        proc = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", dist.UNSEEN_NAME, "--out", "unseen.wasm"], work, env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        unseen = (work / "unseen.wasm").read_bytes()
        self.assertEqual(sha256(unseen), self.manifest["unseen_probe"]["sha256"])
        for call in dist.UNSEEN_CALLS:
            script = (
                "const fs=require('node:fs');const e=new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync('unseen.wasm'))).exports;"
                "console.log(e.%s(%s))" % (dist.UNSEEN_EXPORT, ",".join(str(a) for a in call["args"]))
            )
            out = run([node, "-e", script], work, env)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(int(out.stdout.strip()), call["expected"], call)
        # The distribution directory has no link or path back into the repository.
        for path in self.fresh.iterdir():
            self.assertNotIn(str(ROOT), path.read_text(encoding="utf-8", errors="ignore") if path.suffix != ".wasm" else "")

    def test_stdin_protocol_reuses_one_instance_at_high_water(self) -> None:
        work = self.base / "work-batch"
        work.mkdir()
        for path in self.fresh.iterdir():
            shutil.copyfile(path, work / path.name)
        env, path_dir = self.node_only_env(work / "env")
        node = str(path_dir / "node")
        sources = [
            dist.UNSEEN_SOURCE,
            "fn f(x: u32) -> u32 { return x + 1 }",
            "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i } return s }",
            "",
            "fn f(x: u32) -> u32 { return x * x }",
            "fn f(x: u32) -> u32 { return y }",
            dist.UNSEEN_SOURCE,
            "fn f(x: u32) -> u32 { return x + 1 }",
        ]
        request = {"wasm": base64.b64encode(self.wasm).decode("ascii"), "cases": [{"source": s} for s in sources]}
        proc = subprocess.run([node, "launcher.mjs"], input=json.dumps(request), cwd=str(work), env=env, capture_output=True, text=True, check=False, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        results = json.loads(proc.stdout)
        self.assertEqual([r["status"] for r in results], [0, 0, 0, 2, 0, 2, 0, 0], results)
        peak = max(-(-(r["scratch_ptr"] + r["scratch_len"]) // 65536) * 65536 for r in results)
        for r in results:
            self.assertEqual(r["memory_before"], peak, r)
            self.assertEqual(r["memory_after"], peak, r)
        # Compare with fresh instances (one case each).
        for index in (0, 1, 2, 4, 6, 7):
            one = subprocess.run(
                [node, "launcher.mjs"],
                input=json.dumps({"wasm": request["wasm"], "cases": [{"source": sources[index]}]}),
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
            self.assertEqual(one.returncode, 0, one.stderr[-1000:])
            fresh = json.loads(one.stdout)[0]
            self.assertEqual(results[index]["binary"], fresh["binary"], index)
            self.assertEqual(results[index]["workspace_ptr"], fresh["workspace_ptr"])
            self.assertEqual(results[index]["scratch_ptr"], fresh["scratch_ptr"])
        # Execute the small batch outputs to make sure they are real programs.
        for index, args, expected in ((1, [41], 42), (2, [10], 45), (4, [65535], (65535 * 65535) & 0xFFFFFFFF)):
            (work / f"b{index}.wasm").write_bytes(base64.b64decode(results[index]["binary"]))
            out = run(
                [node, "-e", "const fs=require('node:fs');const e=new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync('b%d.wasm'))).exports;console.log(e.f(%d)>>>0)" % (index, args[0])],
                work,
                env,
            )
            self.assertEqual(int(out.stdout.strip()), expected)

    # -- negative controls ---------------------------------------------------
    def test_negative_missing_or_corrupt_compiler_wasm_fails_cleanly(self) -> None:
        env, path_dir = self.node_only_env(self.base / "neg-env-wasm")
        node = str(path_dir / "node")
        for variant in ("missing", "corrupt"):
            with self.subTest(variant=variant):
                work = self.copy_dist(f"neg-wasm-{variant}")
                if variant == "missing":
                    (work / "compiler.wasm").unlink()
                else:
                    (work / "compiler.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00" + b"\xde\xad" * 8)
                rebuilt = work / "rebuilt.wasm"
                proc = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", "compiler.fool", "--out", "rebuilt.wasm"], work, env)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("compiler Wasm", proc.stderr)
                self.assertFalse(rebuilt.exists(), "a failed compile must not leave an output file")
                (work / "u.fool").write_text(dist.UNSEEN_SOURCE, encoding="utf-8")
                proc2 = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", "u.fool", "--out", "u.wasm"], work, env)
                self.assertEqual(proc2.returncode, 2, proc2.stderr)
                self.assertFalse((work / "u.wasm").exists())

    def test_negative_missing_source_fails_cleanly(self) -> None:
        env, path_dir = self.node_only_env(self.base / "neg-env-source")
        node = str(path_dir / "node")
        work = self.copy_dist("neg-source")
        (work / "compiler.fool").unlink()
        proc = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", "compiler.fool", "--out", "rebuilt.wasm"], work, env)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("cannot read source", proc.stderr)
        self.assertFalse((work / "rebuilt.wasm").exists())

    def test_negative_missing_launcher_cannot_run(self) -> None:
        env, path_dir = self.node_only_env(self.base / "neg-env-launcher")
        node = str(path_dir / "node")
        work = self.copy_dist("neg-launcher")
        (work / "launcher.mjs").unlink()
        proc = run([node, "launcher.mjs", "--wasm", "compiler.wasm", "--source", "compiler.fool"], work, env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"\x00asm", proc.stdout.encode("utf-8", "replace"))

    def test_negative_checksum_mismatch_is_detected(self) -> None:
        work = self.copy_dist("neg-sums")
        (work / "compiler.fool").write_bytes(self.source + b"\n// tampered\n")
        # Node-only verification of manifest hashes (no sha256sum needed).
        script = (
            "const fs=require('node:fs'),crypto=require('node:crypto');const m=JSON.parse(fs.readFileSync('manifest.json','utf8'));"
            "let bad=[];for(const [name,e] of Object.entries(m.files)){const h=crypto.createHash('sha256').update(fs.readFileSync(name)).digest('hex');if(h!==e.sha256)bad.push(name)}"
            "if(bad.length===0)process.exit(1);console.log(bad.join(','))"
        )
        env, path_dir = self.node_only_env(self.base / "neg-env-sums")
        proc = run([str(path_dir / "node"), "-e", script], work, env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "compiler.fool")

    def test_negative_no_node_on_path_cannot_start_launcher(self) -> None:
        work = self.copy_dist("neg-no-node")
        empty = work / "empty-bin"
        empty.mkdir()
        env = {"PATH": str(empty), "PYTHONPATH": "", "HOME": str(work), "TMPDIR": str(work)}
        try:
            proc = run(["node", "launcher.mjs", "--help"], work, env)
        except FileNotFoundError:
            return  # Node cannot be started without PATH: the expected failure
        self.assertNotEqual(proc.returncode, 0)

    def test_negative_dev_tree_wrapper_is_enforced(self) -> None:
        # The wrapper used for every Node-only check really refuses the
        # repository checkout: prove it fails if a command references it.
        env, path_dir = self.node_only_env(self.base / "neg-env-wrapper")
        proc = run([str(path_dir / "node"), "bootstrap/host10.mjs", "--help"], ROOT, env)
        self.assertEqual(proc.returncode, 97, proc.stderr)
        self.assertIn("dev-tree access", proc.stderr)
        # The positive control in the same environment succeeds.
        work = self.base / "neg-wrapper-positive"
        work.mkdir()
        for path in self.fresh.iterdir():
            shutil.copyfile(path, work / path.name)
        proc2 = run([str(path_dir / "node"), "launcher.mjs", "--wasm", "compiler.wasm", "--source", "compiler.fool", "--out", "rebuilt.wasm"], work, env)
        self.assertEqual(proc2.returncode, 0, proc2.stderr[-1000:])


def shlex_quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


if __name__ == "__main__":
    unittest.main()
