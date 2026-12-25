"""Run the full suite, without silently accepting missing tools or skipped groups."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
LOG = ROOT / 'logs'
PY = sys.executable


def portable(text):
    return text.replace(str(ROOT), '.').replace(str(Path.home()), '~')


def original():
    for path, expected in [('original/fool-spec.md', 'da5835e9bd6c8d5cb5e21a40c68630531fe35e47a7e467b89d913d11a569f77d'),
                           ('original/fool-probe.py', '03ec1e0f24535bfef675d3a7511d782a05bf3525ff47714b14d50f0ae74b6b6c'),
                           ('fool-probe.py', '03ec1e0f24535bfef675d3a7511d782a05bf3525ff47714b14d50f0ae74b6b6c')]:
        actual = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        print(path, actual)
        if actual != expected:
            raise ValueError('different bytes: '+path)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the full fool-lang verification suite.')
    parser.add_argument('--log-dir', type=Path, default=None,
                        help='Directory to write logs/JSON reports without overwriting ./logs')
    args = parser.parse_args(argv)
    log_dir = args.log_dir.resolve() if args.log_dir else LOG

    os.chdir(ROOT)
    log_dir.mkdir(parents=True, exist_ok=True)
    os.environ.pop('PYTHONOPTIMIZE', None)
    os.environ.pop('FOOL_C0_EXE', None)
    os.environ.pop('FOOL_LEAN', None)
    os.environ.pop('FOOL_NODE', None)
    os.environ['PATH'] = str(ROOT / '.cache/lean/bin') + os.pathsep + os.environ['PATH']
    os.environ['PYTHONUTF8'] = '1'
    results = []
    available = {}

    def run(name, cmd_args, requires=(), probe=False, report=None, category='cpu'):
        start = time.monotonic()
        cmd = shlex.join(['python' if a == PY else a for a in cmd_args])
        missing = [d for d in requires if not available.get(d, False)]
        if missing:
            code, text = 77, 'missing: '+', '.join(missing)
        else:
            try:
                p = subprocess.run(cmd_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   encoding='utf-8', errors='replace')
                code, text = p.returncode, p.stdout
            except FileNotFoundError as exc:
                code, text = 77, str(exc)
        if not code and ('integration not run:' in text or re.search(r'OK \(skipped=|Ran 0 tests', text)):
            code = 77
        if report:
            path = log_dir / report
            if missing:
                path.write_text(json.dumps(dict(status='UNAVAILABLE', missing=missing))+'\n')
            elif path.exists():
                path.write_text(portable(path.read_text()))
                if not code:
                    data = json.loads(path.read_text())
                    if name == 'mutations':
                        if len(data['mutations']) != 13 or any(row.get('unavailable_count') for row in data['mutations']):
                            code = 77
                    elif not data['results'] or data['summary']['UNAVAILABLE']:
                        code = 77
            elif not code:
                code = 1
        status = 'PASS' if not code else 'UNAVAILABLE' if code == 77 or probe else 'FAIL'
        duration = round(time.monotonic()-start, 3)
        line = f'{name}: {status} (exit {code}, {duration}s)'
        print(line, flush=True)
        (log_dir / (name+'.log')).write_text('$ '+cmd+'\n'+portable(text)+'\n'+line+'\n', encoding='utf-8')
        results.append(dict(name=name, category=category, command=cmd, status=status, exit=code, seconds=duration))
        available[name] = status == 'PASS'

    (log_dir / 'environment.txt').write_text(platform.platform()+'\n'+sys.version+'\n'+str(os.cpu_count())+' logical CPUs\n')
    run('original', [PY, '-c', 'from check import original; original()'], category='cpu')
    for tool in ('moon', 'moonc', 'wasm-validate', 'node', 'lean'):
        run(tool, [tool, {'moon': 'version', 'moonc': '-v'}.get(tool, '--version')], probe=True, category='probe')
    run('adapter', [PY, '-c', 'import numpy,wgpu; print(numpy.__version__,wgpu.__version__); '
        'a=wgpu.gpu.request_adapter_sync(power_preference="high-performance"); print(dict(a.info)); a.request_device_sync()'], probe=True, category='probe')
    base = ('moon', 'moonc', 'node', 'wasm-validate')
    full = (*base, 'adapter', 'lean')
    unit = [PY, '-m', 'unittest', '-v']
    run('probe', [PY, 'fool-probe.py'], category='cpu')
    run('seed', [PY, 'seed/tests/test_seed.py'], base, category='cpu')
    for name in ('control', 'multi', 'ops', 'locals', 'names'):
        run('bootstrap-'+name, [PY, 'bootstrap/tests/test_'+name+'.py'], base, category='cpu')
    run('stage', [PY, 'bootstrap/tests/test_stage.py'], base, category='cpu')
    run('host10', [PY, 'bootstrap/tests/test_host10.py'], base, category='cpu')
    run('draft10-qa', [PY, 'bootstrap/tests/test_draft10_qa.py', '--require'], base, category='cpu')
    run('bootstrap-purity', [PY, 'bootstrap/tests/test_purity.py'], base, category='cpu')
    run('draft11-abi', [PY, 'bootstrap/tests/test_draft11_abi.py'], base, category='cpu')
    run('distribution', [PY, 'bootstrap/tests/test_distribution.py'], base, category='cpu')
    run('draft11-qa', [PY, 'bootstrap/tests/test_draft11_qa.py'], base, category='cpu')
    # Draft 12–15 CPU-only and saved-Wasm replay QA (no GPU dependency)
    run('draft12-cpu', [PY, 'qa/draft12_independent.py', '--group', 'D', '--json', str(log_dir / 'draft12-cpu.json')], base, report='draft12-cpu.json', category='cpu')
    run('draft13-cpu', [PY, 'qa/draft13_independent.py', '--group', 'model', '--group', 'struct', '--json', str(log_dir / 'draft13-cpu.json')], base, report='draft13-cpu.json', category='cpu')
    run('draft14-qa-negative', [*unit, 'bootstrap/tests/test_draft14_qa_negative.py'], base, category='cpu')
    run('draft14-cpu-replay', [PY, 'qa/draft14_independent.py', '--group', 'model', '--group', 'struct', '--group', 'replay', '--json', str(log_dir / 'draft14-cpu-replay.json')], base, report='draft14-cpu-replay.json', category='replay')
    run('draft15-cpu-replay', [PY, 'qa/draft15_independent.py', '--group', 'model', '--group', 'struct', '--group', 'replay', '--group', 'mutation', '--json', str(log_dir / 'draft15-cpu-replay.json')], base, report='draft15-cpu-replay.json', category='replay')
    run('draft16-cpu-replay', [PY, 'qa/draft16_independent.py', '--group', 'model', '--group', 'qa-negative', '--group', 'mutation', '--group', 'struct', '--group', 'replay', '--group', 'equivalence', '--group', 'differential', '--group', 'browser', '--json', str(log_dir / 'draft16-cpu-replay.json')], base, report='draft16-cpu-replay.json', category='replay')
    run('draft16-qa-unit', [PY, 'bootstrap/tests/test_draft16_qa.py', '-v'], base, category='cpu')
    # Draft 12–15 live WebGPU QA
    run('draft14-gpu', [PY, 'qa/draft14_independent.py', '--group', 'gpu', '--json', str(log_dir / 'draft14-gpu.json')], (*base, 'adapter'), report='draft14-gpu.json', category='gpu')
    run('draft15-gpu', [PY, 'qa/draft15_independent.py', '--group', 'capacity', '--group', 'memory', '--group', 'gpu', '--group', 'bootstrap', '--group', 'fixedpoint', '--json', str(log_dir / 'draft15-gpu.json')], (*base, 'adapter'), report='draft15-gpu.json', category='gpu')
    run('draft16-gpu', [PY, 'qa/draft16_independent.py', '--group', 'capacity', '--group', 'memory', '--group', 'gpu', '--group', 'bootstrap', '--group', 'fixedpoint', '--group', 'benchmark', '--json', str(log_dir / 'draft16-gpu.json')], (*base, 'adapter'), report='draft16-gpu.json', category='gpu')
    for pkg, needs, cat in [('frontend', base, 'cpu'), ('tooling', base, 'cpu'), ('gpu.compiler', (*base, 'adapter'), 'gpu')]:
        run(pkg, [PY, '-m', 'unittest', 'discover', '-v', '-s', pkg.replace('.', '/')+'/tests', '-t', '.'], needs, category=cat)
    run('targets', [PY, '-m', 'targets.test_targets'], base, category='cpu')
    for path in ('Mul32', 'RedAt', 'GeneratedExamples', 'CapacityBounds', 'ReturnPaths', 'LocalRenaming'):
        run(path, ['lean', 'proofs/'+path+'.lean'], ['lean'], category='lean')
    run('FlatIRRoundTrip', ['bash', '-c', 'tmp=$(mktemp -d); trap \'rm -rf "$tmp"\' EXIT; lean -o "$tmp/GeneratedExamples.olean" proofs/GeneratedExamples.lean && LEAN_PATH="$tmp" lean -o "$tmp/IrSemantics.olean" proofs/IrSemantics.lean && LEAN_PATH="$tmp" lean proofs/FlatIRRoundTrip.lean'], ['lean'], category='lean')
    run('integration', [*unit, 'test_integration.Bootstrap', 'test_integration.Editor'], base, category='cpu')
    run('hardware', [*unit, 'test_integration.Hardware'], full, category='gpu')
    qa = [PY, 'qa/run_conformance.py', '--json', str(log_dir / 'qa.json')]
    if not all(available[d] for d in full):
        for suite in ('freeze', 'placement', 'seed', 'frontend', 'cli', 'lsp'):
            qa.extend(['--suite', suite])
        run('cpu-conformance', qa, base, report='qa.json', category='cpu')
        run('conformance', [PY, 'qa/run_conformance.py'], full, category='gpu')
    else:
        run('conformance', qa, full, report='qa.json', category='gpu')
    run('p1', [PY, 'qa/check_p1.py'], category='cpu')
    run('e04', [*unit, 'research.e04.tests.test_e04'], category='cpu')
    run('mutations', [PY, 'qa/mutation_check.py', '--json', str(log_dir / 'mutations.json')], (*full, 'conformance'), report='mutations.json', category='gpu')
    counts = {s: sum(t['status']==s for t in results) for s in ('PASS', 'FAIL', 'UNAVAILABLE')}
    result = 1 if counts['FAIL'] else 77 if counts['UNAVAILABLE'] else 0
    print(counts, 'exit:', result)
    (log_dir / 'summary.json').write_text(json.dumps(dict(counts=counts, exit=result, runs=results), indent=2)+'\n')
    return result


if __name__ == '__main__':
    raise SystemExit(main())
