# Draft 12 pending GPU program-frontend tests（未達・自動検出の対象外）

このディレクトリは、Draft 12 の B（GPU プログラムフロント `program_ir`）と M2/M3 の
未達を記録する試験と再開用のコマンドを保存する。`__init__.py` を置かず、
`python -m unittest discover -s gpu/compiler/tests -t .` の自動検出から外している。
PASS として数えない。実装が直ったら `gpu/compiler/tests/` 直下へ戻して実行する。

```sh
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
# 35 methods, currently failing (program_ir rejects all inputs)
.venv/bin/python -m unittest discover -s gpu/compiler/tests/pending -t . -p 'test_program_ir.py' -v
# end-to-end v1.fool (also currently failing)
.venv/bin/python -m unittest discover -s gpu/compiler/tests/pending -t . -p 'test_v1_end_to_end.py' -v
```

現状（2026-12-23）: split `_WGSL_FRONT` は Metal で約 6.4 秒でコンパイル・実行できるが、
`program_ir("fn f()->u32 { return 1 }")` が `E0001 (23..24)` を返す。最小の再現は
`/tmp/min_repro.py`、詳細は [docs/STATUS.md](../../../../docs/STATUS.md)。
