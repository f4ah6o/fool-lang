"""Compile the v0 implementation of the v1 expression compiler with C0."""
import base64
import json
from pathlib import Path
import subprocess

from seed.api import compile_v0, load_rules, rules_source

HERE = Path(__file__).resolve().parent


def compiler_source(rules=None):
    parts = [rules_source(rules)]
    for name in ('lexer', 'parser', 'wasm', 'module', 'driver'):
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
        if 'functions' in result:
            # Multi-declaration single-module result: per-function `post` is
            # kept under `functions`; the legacy `ir` shape is single-function.
            result['binary'] = base64.b64decode(result['binary'])
            continue
        # `post` is present only for a body that is a single return expression.
        # Control-flow bodies have no expression tree; callers check `values`.
        post = result.pop('post', None)
        params = result.pop('params')
        name = result.pop('name')
        if post is not None:
            stack = []
            for op, value in post:
                if op == 0:
                    stack.append(['lit', 1, value])
                elif op == 9:
                    stack.append(['lit', 2, 1])
                elif op == 10:
                    stack.append(['lit', 2, 0])
                elif op == 0xffffffff:
                    stack.append(['arg', 1, value])
                else:
                    right = stack.pop()
                    type_id = 2 if 3 <= op <= 8 else 1
                    stack.append([op, type_id, stack.pop(), right])
            body, = stack
            signature = {'param': params[0]} if len(params) == 1 else {'params': params}
            result['ir'] = [{'name': name, **signature, 'body': body}]
        result['binary'] = base64.b64decode(result['binary'])
    return answers
