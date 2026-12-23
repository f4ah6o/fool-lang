"""Compile the v0 implementation of the v1 expression compiler with C0."""
import base64
import json
from pathlib import Path
import subprocess

from seed.api import compile_v0, load_rules, rules_source

HERE = Path(__file__).resolve().parent


def compiler_source(rules=None):
    parts = [rules_source(rules)]
    for name in ('lexer', 'parser', 'wasm'):
        parts.append((HERE / f'{name}.fool').read_text(encoding='utf-8'))
    return '\n'.join(parts)


def compiler(rules=None):
    load_rules(rules)  # Reject ambiguous definitions before using v0 exports.
    return compile_v0(compiler_source(rules))


def run(cases, rules=None):
    request = {'wasm': base64.b64encode(compiler(rules)).decode(), 'cases': cases}
    output = subprocess.check_output(['node', HERE / 'host.mjs'],
                                     input=json.dumps(request), text=True)
    answers = json.loads(output)
    for result in answers:
        if 'modules' in result:
            result['modules'] = {k: base64.b64decode(v) for k, v in result['modules'].items()}
            continue
        if 'error' in result:
            continue
        stack = []
        for op, value in result.pop('post'):
            if op == 0:
                stack.append(['lit', 1, value])
            elif op == 0xffffffff:
                stack.append(['arg', 1, value])
            else:
                right = stack.pop()
                stack.append([op, 1, stack.pop(), right])
        body, = stack
        params = result.pop('params')
        signature = {'param': params[0]} if len(params) == 1 else {'params': params}
        result['ir'] = [{'name': result.pop('name'), **signature, 'body': body}]
        result['binary'] = base64.b64decode(result['binary'])
    return answers
