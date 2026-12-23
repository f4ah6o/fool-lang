"""Run the full suite, without silently accepting missing tools or skipped groups."""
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


def main():
    os.chdir(ROOT)
    LOG.mkdir(exist_ok=True)
    os.environ.pop('PYTHONOPTIMIZE', None)
    os.environ.pop('FOOL_C0_EXE', None)
    os.environ.pop('FOOL_LEAN', None)
    os.environ.pop('FOOL_NODE', None)
    os.environ['PATH'] = str(ROOT / '.cache/lean/bin') + os.pathsep + os.environ['PATH']
    os.environ['PYTHONUTF8'] = '1'
    results = []
    available = {}

    def run(name, args, requires=(), probe=False, report=None):
        start = time.monotonic()
        cmd = shlex.join(['python' if a == PY else a for a in args])
        missing = [d for d in requires if not available.get(d, False)]
        if missing:
            code, text = 77, 'missing: '+', '.join(missing)
        else:
            try:
                p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   encoding='utf-8', errors='replace')
                code, text = p.returncode, p.stdout
            except FileNotFoundError as exc:
                code, text = 77, str(exc)
        if not code and ('integration not run:' in text or re.search(r'OK \(skipped=|Ran 0 tests', text)):
            code = 77
        if report:
            path = LOG / report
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
        (LOG / (name+'.log')).write_text('$ '+cmd+'\n'+portable(text)+'\n'+line+'\n', encoding='utf-8')
        results.append(dict(name=name, command=cmd, status=status, exit=code, seconds=duration))
        available[name] = status == 'PASS'

    (LOG / 'environment.txt').write_text(platform.platform()+'\n'+sys.version+'\n'+str(os.cpu_count())+' logical CPUs\n')
    run('original', [PY, '-c', 'from check import original; original()'])
    for tool in ('moon', 'moonc', 'wasm-validate', 'node', 'lean'):
        run(tool, [tool, {'moon': 'version', 'moonc': '-v'}.get(tool, '--version')], probe=True)
    run('adapter', [PY, '-c', 'import numpy,wgpu; print(numpy.__version__,wgpu.__version__); '
        'a=wgpu.gpu.request_adapter_sync(power_preference="high-performance"); print(dict(a.info)); a.request_device_sync()'], probe=True)
    base = ('moon', 'moonc', 'node', 'wasm-validate')
    full = (*base, 'adapter', 'lean')
    unit = [PY, '-m', 'unittest', '-v']
    run('probe', [PY, 'fool-probe.py'])
    run('seed', [PY, 'seed/tests/test_seed.py'], base)
    for name in ('control', 'multi', 'ops', 'locals', 'names'):
        run('bootstrap-'+name, [PY, 'bootstrap/tests/test_'+name+'.py'], base)
    run('stage', [PY, 'bootstrap/tests/test_stage.py'], base)
    run('host10', [PY, 'bootstrap/tests/test_host10.py'], base)
    run('draft10-qa', [PY, 'bootstrap/tests/test_draft10_qa.py', '--require'], base)
    run('bootstrap-purity', [PY, 'bootstrap/tests/test_purity.py'], base)
    run('draft11-abi', [PY, 'bootstrap/tests/test_draft11_abi.py'], base)
    run('distribution', [PY, 'bootstrap/tests/test_distribution.py'], base)
    run('draft11-qa', [PY, 'bootstrap/tests/test_draft11_qa.py'], base)
    for pkg, needs in [('frontend', base), ('tooling', base), ('gpu.compiler', (*base, 'adapter'))]:
        run(pkg, [PY, '-m', 'unittest', 'discover', '-v', '-s', pkg.replace('.', '/')+'/tests', '-t', '.'], needs)
    run('targets', [PY, '-m', 'targets.test_targets'], base)
    for path in ('Mul32', 'RedAt', 'GeneratedExamples', 'CapacityBounds', 'ReturnPaths'):
        run(path, ['lean', 'proofs/'+path+'.lean'], ['lean'])
    run('FlatIRRoundTrip', ['bash', '-c', 'tmp=$(mktemp -d); trap \'rm -rf "$tmp"\' EXIT; lean -o "$tmp/GeneratedExamples.olean" proofs/GeneratedExamples.lean && LEAN_PATH="$tmp" lean -o "$tmp/IrSemantics.olean" proofs/IrSemantics.lean && LEAN_PATH="$tmp" lean proofs/FlatIRRoundTrip.lean'], ['lean'])
    run('integration', [*unit, 'test_integration.Bootstrap', 'test_integration.Editor'], base)
    run('hardware', [*unit, 'test_integration.Hardware'], full)
    qa = [PY, 'qa/run_conformance.py', '--json', 'logs/qa.json']
    if not all(available[d] for d in full):
        for suite in ('freeze', 'placement', 'seed', 'frontend', 'cli', 'lsp'):
            qa.extend(['--suite', suite])
        run('cpu-conformance', qa, base, report='qa.json')
        run('conformance', [PY, 'qa/run_conformance.py'], full)
    else:
        run('conformance', qa, full, report='qa.json')
    run('p1', [PY, 'qa/check_p1.py'])
    run('e04', [*unit, 'research.e04.tests.test_e04'])
    run('mutations', [PY, 'qa/mutation_check.py', '--json', 'logs/mutations.json'], (*full, 'conformance'), report='mutations.json')
    counts = {s: sum(t['status']==s for t in results) for s in ('PASS', 'FAIL', 'UNAVAILABLE')}
    result = 1 if counts['FAIL'] else 77 if counts['UNAVAILABLE'] else 0
    print(counts, 'exit:', result)
    (LOG / 'summary.json').write_text(json.dumps(dict(counts=counts, exit=result, runs=results), indent=2)+'\n')
    return result


if __name__ == '__main__':
    raise SystemExit(main())
