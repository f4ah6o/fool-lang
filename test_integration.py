"""Cross implementation tests, always using C0's live rules."""
import hashlib
from pathlib import Path
import random
import subprocess
import tempfile
import unittest

import bootstrap
from bootstrap import abi
from conformance.reference import eval_func, parse_v1
from frontend import analyze, format_source
from seed import api
from seed.wasm import run_function
import targets


BASE = 'fn f(x:u32)->u32{return 1+x*2}'
GROUP = BASE.replace('1+x', '(1+x)')
FLIP = Path('language/v1_precedence_flipped.fool')
XS = [3, 2147483648]


def validate(binary):
    subprocess.run(['wasm-validate', '-'], input=binary, check=True)


def portable(result):
    return {k: result[k] for k in ('tokens', 'ir', 'diagnostics')}


def verify_lean(ir, expected):
    code = targets.emit_lean(ir)
    for x, y in zip(XS, expected, strict=True):
        code += f'example : {targets.lean_def_name(ir)} {x} = {y} := by decide\n'
    with tempfile.TemporaryDirectory() as directory:
        p = Path(directory) / 'Check.lean'
        p.write_text(code, encoding='utf-8')
        subprocess.run(['lean', p], check=True)


class Bootstrap(unittest.TestCase):
    def test_I01_fixed_seed(self):
        with self.assertRaisesRegex(ValueError, r'^byte 27:'):
            api.compile_v0(BASE)
        digest = lambda: hashlib.sha256(api.C0_EXECUTABLE.read_bytes()).hexdigest()
        initial = digest()
        results = []
        for source, expected in [(None, [7, 1]), (FLIP, [8, 2]), (None, [7, 1])]:
            rules = api.load_rules(source)
            validate(bootstrap.compiler(source))
            ans, = bootstrap.run_legacy([dict(source=BASE, xs=XS)], source)
            validate(ans['binary'])
            ir = analyze(BASE, rules)['ir']
            self.assertEqual(ans['ir'], ir)
            self.assertEqual(ans['values'], expected)
            self.assertEqual([api.evaluate(ir, x, source) for x in XS], expected)
            self.assertEqual(targets.run_wasm(ir, XS), expected)
            text = format_source(GROUP, rules)
            self.assertEqual('(1 + x)' in text, source is None)
            self.assertEqual(analyze(text, rules)['ir'], analyze(GROUP, rules)['ir'])
            self.assertEqual(digest(), initial)
            print('I01', digest(), rules['ops'], ir, expected, repr(text))
            results.append((ir, text, ans['binary']))
        self.assertNotEqual(results[0][0], results[1][0])
        self.assertEqual(results[0], results[2])

    def test_I02_differential(self):
        rng = random.Random(12309)
        def expr(depth):
            if depth == 0 or rng.randrange(4) == 0:
                return rng.choice(['y', '0', '4294967295', str(rng.getrandbits(32))])
            body = expr(depth-1) + rng.choice('+*') + expr(depth-1)
            return '(' + body + ')' if rng.randrange(2) else body
        deep = BASE.replace('1+x*2', '('*512+'x'+')'*512)
        sources = [BASE, GROUP, 'fn truex(truex:u32)->u32{return truex}',
                   'fn truex(x:u32)->u32{return x}', deep]
        sources += ['fn poly9(y:u32)->u32{return '+expr(5)+'}' for _ in range(80)]
        xs = [0, 1, *XS, 4294967295]
        compiled = bootstrap.run_legacy([dict(source=s, xs=xs) for s in sources])
        rules = api.load_rules()
        for s, got in zip(sources, compiled, strict=True):
            with self.subTest(source=s):
                cpu = analyze(s, rules)
                # The frozen reference uses recursive descent; its own stack
                # overflows at 512. The expected identity needs no parser.
                independent = ([{'name': 'f', 'param': 'x', 'body': ['arg', 1, 0]}]
                               if s == deep else parse_v1(s))
                self.assertEqual(cpu['ir'], independent)
                self.assertEqual(got['ir'], independent)
                self.assertEqual(got['tokens'], cpu['tokens'])
                self.assertEqual(got['values'], [eval_func(independent[0], x) for x in xs])
                validate(got['binary'])
        print('I02', len(sources), 'functions x', len(xs), 'inputs; seed=12309')

    def test_I03_invalid(self):
        cases = [('1+x*', 1, 28), ('x*true', 2, 26), ('truex', 3, 24),
                 ('4294967296', 4, 24), ('x)', 1, 25), ('(x', 1, 26)]
        rows = bootstrap.run_legacy([dict(source=BASE.replace('1+x*2', e), xs=[]) for e, _, _ in cases])
        for (_, error, pos), row in zip(cases, rows, strict=True):
            self.assertEqual((row['error'], row['position']), (error, pos))
        for word in ['bool', 'u32', 'true', 'false', 'fn', 'return']:
            row, = bootstrap.run_legacy([dict(source=BASE.replace(' f(', ' '+word+'('), xs=[])])
            self.assertEqual(row['position'], 3)

    def test_I04a_document_independent_modules(self):
        # document=True keeps its Draft 09 meaning: one declaration becomes one
        # independent module.  It is tested with a small self-contained example
        # rather than by requiring S's cross-declaration calls to fail.
        first = 'fn a()->u32{return 9}'
        second = 'fn b(a:u32,b:u32)->u32{return b+a*2}'
        caller = 'fn c(x:u32)->u32{return a()+x}'
        # Document cases use the explicit independent-declaration compatibility
        # path; the single-module comparisons use the legacy oracle, whose
        # single-declaration output is byte-identical to the document modules.
        # (The normal ABI v2 path bootstrap.run emits a different, also valid
        # module encoding; see bootstrap/tests/test_draft12_api.py.)
        multi, zero, pair, dup, cross = bootstrap.run_legacy([
            dict(source='// test\n'+first+'\n'+second, document=True),
            dict(source=first, xs=[[]]), dict(source=second, xs=[[3, 5]]),
            dict(source=first+'\n'+first, document=True),
            dict(source=first+'\n'+caller, document=True)])
        self.assertEqual(multi['modules'], dict(a=zero['binary'], b=pair['binary']))
        self.assertEqual(zero['values'] + pair['values'], [9, 11])
        # The same independent modules on the explicit document path.
        doc, = bootstrap.run_document([dict(source='// test\n'+first+'\n'+second, document=True)])
        self.assertEqual(doc['modules'], multi['modules'])
        self.assertEqual(dup['error'], 5)
        self.assertEqual(cross['error'], 3)
        self.assertEqual(list(cross['modules']), ['a'])
        self.assertEqual(cross['position'], len(first)+1+caller.index('a()'))
        for binary in [*multi['modules'].values(), *cross['modules'].values()]:
            validate(binary)
        print('I04a DOCUMENT: independent modules', list(multi['modules']), 'cross-declaration call error', cross['error'])

    def test_I04b_self_input_single_module(self):
        # Draft 10: the complete compiler ABI in Stage1 compiles S itself.  The
        # resulting Stage2 is validated and used to compile and run a fresh
        # program, so success is behavioural rather than a fixed byte hash.
        s = bootstrap.compiler_source()
        stage1 = bootstrap.compiler()
        result = abi.compile(stage1, s)
        self.assertEqual(result['status'], 0, result)
        self.assertGreater(result['bytes'], 0)
        stage2 = result['binary']
        validate(stage2)
        probe = abi.compile(stage2, 'fn f(x:u32)->u32{return x+1}')
        self.assertEqual(probe['status'], 0, probe)
        validate(probe['binary'])
        self.assertEqual(run_function(probe['binary'], 'f', [41]), 42)
        print('I04b SELF-INPUT: Stage2 compiled', len(stage2), 'bytes via the fool compiler ABI; f(41)=42')

    def test_I08_memory_export(self):
        s = 'fn memory(x:u32)->u32{return x}'
        with self.assertRaisesRegex(ValueError, 'byte 3: reserved v0 memory export'):
            api.compile_v0(s)
        ir = analyze(s, api.load_rules())['ir']
        validate(targets.emit_wasm(ir))
        self.assertEqual(targets.run_wasm(ir, XS), XS)
        # `memory` as a function name is accepted by the legacy v0 oracle (the
        # single-module ABI v2 generator reserves it: error 5, docs/CONTRACT).
        row, = bootstrap.run_legacy([dict(source=s, xs=XS)])
        validate(row['binary'])
        self.assertEqual(row['values'], XS)
        refused, = bootstrap.run([dict(source=s, xs=XS)])
        self.assertEqual((refused['status'], refused['error']), (2, 5))
        self.assertNotIn('binary', refused)

    def test_I09_arity_bound(self):
        def trial(n):
            params = ','.join(f'x{i}:u32' for i in range(n))
            return dict(source='fn f('+params+')->u32{return x119}', xs=[list(range(n))])
        ok, excess, duplicate = bootstrap.run_legacy([trial(120), trial(121),
            dict(source='fn f(x:u32,x:u32)->u32{return x}', xs=[])])
        validate(ok['binary'])
        self.assertEqual(ok['values'], [119])
        self.assertEqual(excess['error'], 1)
        self.assertEqual(duplicate['error'], 5)

    def test_I10_wrong_result_type(self):
        for ty in (True, 1.0, 0, 2):
            bad = dict(name='f', param='x', body=[2, ty, ['arg', 1, 0], ['lit', 1, 1]])
            with self.assertRaises(ValueError):
                api.evaluate(bad, 3)
            for emit in (targets.emit_wasm, targets.emit_wgsl, targets.emit_lean):
                with self.assertRaises(ValueError):
                    emit(bad)


class Hardware(unittest.TestCase):
    def test_I05_execution(self):
        import gpu.compiler as gpu
        for s, source, expected in [(BASE, None, [7, 1]), (GROUP, None, [8, 2]),
                                    (BASE, FLIP, [8, 2]), (BASE, None, [7, 1])]:
            rules = api.load_rules(source)
            cpu = analyze(s, rules)
            device = gpu.analyze_detailed(s, rules)
            self.assertEqual(portable(cpu), portable(device))
            for ir in [cpu['ir'], device['ir']]:
                self.assertEqual(targets.run_wasm(ir, XS), expected)
                self.assertEqual(targets.run_wgsl(ir, XS), expected)
                verify_lean(ir, expected)
            print('I05', s, rules['ops'], expected, device['details']['adapter'],
                  'dispatches:', device['details']['dispatches'], 'output:', targets.adapter_info())

    def test_I06_order(self):
        import gpu.compiler as gpu
        rules = api.load_rules()
        for body in ['x+2', 'x*true', '1+x*', '4294967296']:
            other = 'fn g(x:u32)->u32{return '+body+'}'
            for src in (BASE+'\n'+other, other+'\n'+BASE):
                expected = portable(analyze(src, rules))
                self.assertEqual(portable(analyze(src, rules, reverse=True)), expected)
                self.assertEqual(portable(gpu.analyze(src, rules)), expected)


class Editor(unittest.TestCase):
    def test_I07_edit_to_execution(self):
        from tooling.tests.test_lsp import LspClient
        c = LspClient()
        uri = 'file:///integration.fool'
        doc = dict(uri=uri)
        def point(i):
            return dict(line=0, character=i)
        def diagnostics(v):
            params = c.expect_publish(uri)['params']
            self.assertEqual(params['version'], v)
            print('I07', v, params['diagnostics'])
            return params['diagnostics']
        try:
            c.initialize()
            text = BASE
            c.notify('textDocument/didOpen', dict(textDocument=dict(**doc, languageId='fool', version=1, text=text)))
            self.assertEqual(diagnostics(1), [])
            for v, end, replacement in [(2, 29, ''), (3, 28, '2')]:
                change = dict(range=dict(start=point(28), end=point(end)), text=replacement)
                c.notify('textDocument/didChange', dict(textDocument=dict(**doc, version=v), contentChanges=[change]))
                text = text[:28] + replacement + text[end:]
                self.assertEqual([d['code'] for d in diagnostics(v)], ['E0001'] if v == 2 else [])
            edit, = c.request('textDocument/formatting', dict(textDocument=doc, options=dict(tabSize=2, insertSpaces=True)))['result']
            self.assertEqual(edit['range'], dict(start=point(0), end=point(len(text))))
            c.notify('textDocument/didChange', dict(textDocument=dict(**doc, version=4), contentChanges=[dict(range=edit['range'], text=edit['newText'])]))
            self.assertEqual(diagnostics(4), [])
            self.assertEqual(c.shutdown_and_exit(), 0)
        finally:
            c.close()
        text = edit['newText']
        rules = api.load_rules()
        self.assertEqual(text, format_source(text, rules))
        ir = analyze(text, rules)['ir']
        self.assertEqual(ir, parse_v1(BASE))
        self.assertEqual(targets.run_wasm(ir, XS), [7, 1])
        self.assertEqual(bootstrap.run([dict(source=text, xs=XS)])[0]['values'], [7, 1])
        print('I07 formatted source', repr(text), 'Wasm [7, 1]')
