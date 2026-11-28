"""The host IR (HOST.md): a CUDA launcher's host function, read from clang's AST, and the PyTorch op it becomes.

A launcher reads tensor shapes, computes scalars and launch geometry with C++'s integer rules, checks its
inputs, picks a template instantiation at run time (an `if` on a scalar, gsplat's `dispatch::dispatch` over
a list of values), opts in to more shared memory and launches on the current stream. `read` turns one such
function into a host IR, a JSON-able dict:

    {'function': name, 'parameters': [{'name', 'kind': 'tensor'|'optional'|'scalar', 'type'}], 'body': [...]}

with statements

    {'let': name, 'type': t, 'value': e}         a local (t a C++ integer type, 'bool', 'pointer' or 'dim3')
    {'set': name, 'value': e}                     assigns a local (a dispatch's result)
    {'check': e, 'message': [...]}                TORCH_CHECK and its kin: raise unless e
    {'error': [...]}                              AT_ERROR: raise
    {'if': e, 'then': [...], 'else': [...]}       a run-time choice; a dispatch becomes a chain of them
    {'shared_limit': kernel, 'bytes': e}          cudaFuncSetAttribute(kernel, MaxDynamicSharedMemorySize, e)
    {'launch': kernel, 'grid': e, 'block': e, 'shared': e, 'arguments': [e, ...]}

and expressions as lists: ['int', v, t], ['bool', v], ['name', n], ['cast', t, e], ['unary', op, e, t],
['binary', op, a, b, t], ['cond', c, a, b], ['size', tensor, e], ['dim', tensor], ['numel', tensor],
['has_value', tensor], ['data', tensor] (a tensor's storage), ['null'], ['dim3', x, y, z].

`generate` writes the PyTorch op: the lets and checks in Python with C++'s wrap-around and truncating
division, the launch through a built qpel package's Metal host. A launch of an instantiation no package
was built for raises."""
from pathlib import Path
import json
import keyword
import os
import re

from . import clang_ast
from .c_import import Importer, instance_name

TRANSPARENT = {'ParenExpr', 'ExprWithCleanups', 'MaterializeTemporaryExpr', 'CXXBindTemporaryExpr', 'ConstantExpr'}
SILENT_CASTS = {'NoOp', 'LValueToRValue', 'UncheckedDerivedToBase', 'DerivedToBase', 'FunctionToPointerDecay',
                'BitCast', 'ArrayToPointerDecay'}
INTEGERS = {'bool': (1, False), 'char': (8, True), 'signed char': (8, True), 'unsigned char': (8, False),
            'short': (16, True), 'unsigned short': (16, False), 'int': (32, True), 'unsigned int': (32, False),
            'long': (64, True), 'unsigned long': (64, False), 'long long': (64, True), 'unsigned long long': (64, False),
            'int8_t': (8, True), 'uint8_t': (8, False), 'int16_t': (16, True), 'uint16_t': (16, False),
            'int32_t': (32, True), 'uint32_t': (32, False), 'int64_t': (64, True), 'uint64_t': (64, False),
            'size_t': (64, False), 'ptrdiff_t': (64, True)}
# sizeof of the types launchers size shared memory with (glm's vectors are tightly packed floats)
SIZES = {'float': 4, 'double': 8, 'half': 2, '__half': 2, 'int': 4, 'unsigned int': 4, 'int32_t': 4, 'uint32_t': 4,
         'int64_t': 8, 'uint64_t': 8, 'long long': 8, 'bool': 1, 'char': 1, 'int8_t': 1, 'uint8_t': 1,
         'int16_t': 2, 'uint16_t': 2, 'vec2': 8, 'vec3': 12, 'vec4': 16, 'glm::vec2': 8, 'glm::vec3': 12, 'glm::vec4': 16,
         'mat2': 16, 'mat3': 36, 'mat4': 64, 'float2': 8, 'float3': 12, 'float4': 16}
CASTS = ('ImplicitCastExpr', 'CStyleCastExpr', 'CXXStaticCastExpr', 'CXXFunctionalCastExpr')
LOGICAL = {'<', '>', '<=', '>=', '==', '!=', '&&', '||'}
DTYPES = {'float': 'float32', 'double': 'float64', 'at::Half': 'float16', 'c10::Half': 'float16', '__half': 'float16',
          'at::BFloat16': 'bfloat16', 'c10::BFloat16': 'bfloat16', 'bool': 'bool', 'int8_t': 'int8', 'uint8_t': 'uint8',
          'int16_t': 'int16', 'int': 'int32', 'int32_t': 'int32', 'int64_t': 'int64', 'long': 'int64'}
DEVICE_GUARDS = {'cudaSetDevice'}
OPERATORS = {'+', '-', '*', '/', '%', '<<', '>>', '&', '|', '^', '<', '>', '<=', '>=', '==', '!=', '&&', '||'}


class HostError(ValueError):
    """A construct of the host function the host IR does not carry, with where it is."""


def _type(node):
    t = node.get('type', {})
    return t.get('desugaredQualType') or t.get('qualType', '')


def integer_type(text):
    """'u32'-style name for a C++ integer type, 'bool', or None."""
    text = re.sub(r'\b(const|volatile)\b', '', text).replace('std::', '').strip()
    text = ' '.join(text.split())
    if text == 'bool':
        return 'bool'
    if text in INTEGERS:
        bits, signed = INTEGERS[text]
        return ('i' if signed else 'u') + str(bits)
    return None


def _where(node):
    line = node.get('range', {}).get('begin', {}).get('line') or node.get('loc', {}).get('line')
    return f' (line {line})' if line else ''


def _strip(node):
    while True:
        kind = node.get('kind')
        if kind in TRANSPARENT or (kind == 'ImplicitCastExpr' and node.get('castKind') in SILENT_CASTS) or \
                (kind in ('CXXReinterpretCastExpr', 'CStyleCastExpr', 'CXXStaticCastExpr') and node.get('castKind') == 'BitCast') or \
                (kind == 'CXXFunctionalCastExpr' and node.get('castKind') == 'NoOp') or \
                (kind == 'CXXConstructExpr' and len(node.get('inner', ())) == 1 and 'dim3' in _type(node)):
            node = node['inner'][0]
            continue
        return node


def _callee(node):
    """The declaration a CallExpr calls, or None."""
    callee = _strip(node['inner'][0])
    if callee.get('kind') == 'DeclRefExpr':
        return callee.get('referencedDecl', {})
    return None


def _templates(unit):
    """{clang id of a kernel instantiation: its qpel name}, {clang id of a lambda's operator() instance: it}, and
    {clang id of dispatch::IntParam<v...>::contains: [v...]}."""
    kernels, methods, contains = {}, {}, {}

    def visit(node):
        if not isinstance(node, dict):
            return
        if node.get('kind') == 'ClassTemplateSpecializationDecl' and node.get('name') == 'IntParam':
            values = [int(v['value']) for a in node.get('inner', ()) if a.get('kind') == 'TemplateArgument'
                      for v in (a.get('inner', ()) if a.get('isPack') else [a]) if 'value' in v]
            for m in node.get('inner', ()):
                if m.get('kind') == 'CXXMethodDecl' and m.get('name') == 'contains':
                    contains[m['id']] = values
        if node.get('kind') == 'FunctionTemplateDecl':
            uses = [d for d in node.get('inner', ()) if d.get('kind') == 'FunctionDecl'
                    and any(c.get('kind') == 'CUDAGlobalAttr' for c in d.get('inner', ()))
                    and any(c.get('kind') == 'TemplateArgument' for c in d.get('inner', ()))]
            for d in uses:
                kernels[d['id']] = node['name'] if len(uses) == 1 else \
                    instance_name(node['name'], Importer.template_arguments(None, d))
        if node.get('kind') == 'CXXMethodDecl' and node.get('name') == 'operator()':
            methods[node['id']] = node
        for c in node.get('inner', ()) or ():
            visit(c)
    visit(unit)
    return kernels, methods, contains


def _constants(method):
    """A lambda instance's std::integral_constant<T, v> template arguments, as (T, v)."""
    out = []
    for c in method.get('inner', ()):
        found = c.get('kind') == 'TemplateArgument' and \
            re.fullmatch(r'std::integral_constant<([^,]+),\s*(-?\d+)>', c.get('type', {}).get('qualType', ''))
        if found:
            out.append((integer_type(found.group(1)), int(found.group(2))))
    return out


def _template_values(method):
    """A lambda instance's template arguments: a value, or the v of std::integral_constant<T, v>."""
    out = []
    for c in method.get('inner', ()):
        if c.get('kind') != 'TemplateArgument':
            continue
        if 'value' in c:
            out.append(int(c['value']))
        else:
            found = re.fullmatch(r'std::integral_constant<[^,]+,\s*(-?\d+)>', c.get('type', {}).get('qualType', ''))
            out.append(int(found.group(1)) if found else None)
    return out


class Reader:
    def __init__(self, unit, function):
        self.kernels, self.methods, self.contains = _templates(unit)
        self.function = function
        self.parameters = []
        for p in function.get('inner', ()):
            if p.get('kind') != 'ParmVarDecl':
                continue
            t = _type(p)
            if re.search(r'\boptional<\s*at::Tensor\s*>', t):
                kind = 'optional'
            elif re.search(r'\b(at::)?Tensor\b', t):
                kind = 'tensor'
            elif integer_type(t):
                kind = 'scalar'
            else:
                raise HostError(f'parameter {p["name"]} of type {t} is not a tensor, an optional tensor or an integer')
            self.parameters.append({'name': p['name'], 'kind': kind, 'type': integer_type(t) or 'tensor'})
        self.tensors = {p['name'] for p in self.parameters if p['kind'] != 'scalar'}
        self.names = {p['name'] for p in self.parameters}
        self.constants = []  # (T, v) of the std::integral_constant arguments of the enclosing lambda instances

    # expressions
    def tensor(self, node):
        node = _strip(node)
        if node.get('kind') == 'CXXMemberCallExpr' and _strip(node['inner'][0]).get('name') == 'value':
            node = _strip(_strip(node['inner'][0])['inner'][0])  # opt.value()
        if node.get('kind') == 'DeclRefExpr' and node.get('referencedDecl', {}).get('name') in self.tensors:
            return node['referencedDecl']['name']
        raise HostError(f'{node.get("kind")} is not a tensor parameter{_where(node)}')

    def expr(self, node):
        raw = node
        kind = raw.get('kind')
        if kind == 'ImplicitCastExpr' and raw.get('castKind') in ('IntegralCast', 'IntegralToBoolean', 'BooleanToIntegral'):
            t = integer_type(_type(raw))
            if t is None:
                raise HostError(f'a cast to {_type(raw)}{_where(raw)}')
            return ['cast', t, self.expr(raw['inner'][0])]
        if kind in CASTS and raw.get('castKind') == 'PointerToBoolean':
            return ['nonnull', self.expr(raw['inner'][0])]
        if kind == 'ImplicitCastExpr' and raw.get('castKind') == 'NullToPointer':
            return ['null']
        node = _strip(raw)
        if node is not raw:
            return self.expr(node)
        if kind == 'CXXFunctionalCastExpr' and node.get('castKind') == 'ConstructorConversion' and 'dim3' in _type(node):
            return self.expr(node['inner'][0])  # dim3(x)
        if kind in CASTS and kind != 'ImplicitCastExpr':
            if node.get('castKind') == 'NoOp' and integer_type(_type(node)):
                return self.expr(node['inner'][0])
            if node.get('castKind') not in ('IntegralCast', 'IntegralToBoolean', 'BooleanToIntegral') or \
                    not integer_type(_type(node)):
                raise HostError(f'a {node.get("castKind")} cast to {_type(node)}{_where(node)}')
            return ['cast', integer_type(_type(node)), self.expr(node['inner'][0])]
        if kind == 'IntegerLiteral':
            return ['int', int(node['value']), integer_type(_type(node)) or 'i64']
        if kind == 'CXXBoolLiteralExpr':
            return ['bool', bool(node['value'])]
        if kind == 'CXXNullPtrLiteralExpr':
            return ['null']
        if kind == 'SubstNonTypeTemplateParmExpr':
            return self.expr(node['inner'][-1])
        if kind == 'DeclRefExpr':
            name = node.get('referencedDecl', {}).get('name')
            if name in self.names:
                return ['name', name]
            if name == 'value' and self.constants:  # ChannelsT::value, ChannelsT a std::integral_constant<T, v>
                t = integer_type(_type(node.get('referencedDecl', node)))
                found = [v for ts in self.constants for u, v in ts if u == t]
                if len(found) != 1:
                    raise HostError(f'value of type {t} is not one integral_constant argument of the lambdas{_where(node)}')
                return ['int', found[0], t]
            raise HostError(f'{name} is not a parameter or local of the host function{_where(node)}')
        if kind == 'UnaryOperator' and node.get('opcode') in ('-', '!', '~', '+'):
            return ['unary', node['opcode'], self.expr(node['inner'][0]), self.result(node, node['opcode'] == '!')]
        if kind == 'BinaryOperator' and node.get('opcode') in OPERATORS:
            a, b = (self.expr(c) for c in node['inner'])
            return ['binary', node['opcode'], a, b, self.result(node, node['opcode'] in LOGICAL)]
        if kind == 'ConditionalOperator':
            return ['cond'] + [self.expr(c) for c in node['inner']]
        if kind == 'UnaryExprOrTypeTraitExpr' and node.get('name') == 'sizeof':
            arg = re.sub(r'\bconst\b', '', node.get('argType', {}).get('qualType', '')).strip()
            if arg not in SIZES:
                raise HostError(f'sizeof({arg}) is not known to the host IR{_where(node)}')
            return ['int', SIZES[arg], 'u64']
        if kind == 'CallExpr' and (_callee(node) or {}).get('id') in self.contains and len(node['inner']) == 2:
            x = ['cast', 'i64', self.expr(node['inner'][1])]
            out = ['bool', False]
            for v in reversed(self.contains[_callee(node)['id']]):
                out = ['binary', '||', ['binary', '==', x, ['int', v, 'i64'], 'bool'], out, 'bool']
            return out
        if kind == 'CXXMemberCallExpr':
            member = _strip(node['inner'][0])
            method = member.get('name')
            if method in ('size', 'dim', 'numel', 'has_value', 'data_ptr', 'const_data_ptr', 'mutable_data_ptr'):
                tensor = self.tensor(member['inner'][0])
                if method == 'size':
                    return ['size', tensor, self.expr(node['inner'][1])]
                if method.endswith('data_ptr'):
                    found = re.search(r'([\w:]+)\s*\*\s*$', re.sub(r'\bconst\b', '', _type(node)).strip())
                    return ['data', tensor, found.group(1) if found else None]
                return [method, tensor]
        if kind in ('CXXTemporaryObjectExpr', 'CXXConstructExpr', 'InitListExpr') and 'dim3' in _type(node):
            parts = [self.expr(c) for c in node.get('inner', ()) if c.get('kind') != 'CXXDefaultArgExpr']
            if not 1 <= len(parts) <= 3:
                raise HostError(f'a dim3 of {len(parts)} values{_where(node)}')
            return ['dim3'] + parts + [['int', 1, 'u32']] * (3 - len(parts))
        raise HostError(f'{kind} is not in the host IR yet{_where(node)}')

    @staticmethod
    def result(node, logical):
        t = integer_type(_type(node))
        if t is None or (t == 'bool') != logical:
            raise HostError(f'{node.get("opcode")} on {_type(node)}{_where(node)}')
        return t

    def message(self, nodes):
        out = []
        for n in nodes:
            s = _strip(n)
            if s.get('kind') == 'StringLiteral':
                out.append(json.loads(s['value']))
            else:
                out.append(self.expr(n))
        return out

    # statements
    def block(self, nodes):
        out = []
        for n in nodes:
            out.extend(self.statement(n))
        return out

    def lambda_body(self, method):
        body = next(c for c in method.get('inner', ()) if c.get('kind') == 'CompoundStmt')
        self.constants.append(_constants(method))
        try:
            return self.block(body.get('inner', ()))
        finally:
            self.constants.pop()

    def statement(self, node):
        kind = node.get('kind')
        if kind == 'CompoundStmt':
            return self.block(node.get('inner', ()))
        if kind in ('NullStmt',):
            return []
        if kind == 'DeclStmt':
            out = []
            for d in node.get('inner', ()):
                if d.get('kind') != 'VarDecl':
                    raise HostError(f'{d.get("kind")} in a declaration{_where(d)}')
                out.extend(self.declaration(d))
            return out
        if kind == 'IfStmt':
            if node.get('hasInit') or node.get('hasVar') or node.get('isConsteval'):
                raise HostError(f'an if with an initializer or a declaration{_where(node)}')
            inner = node['inner']
            condition = inner[0]
            then = self.statement(inner[1])
            other = self.statement(inner[2]) if node.get('hasElse') else []
            limit = self.shared_limit(condition)
            if limit:
                if other or not all('error' in t or 'check' in t for t in then):
                    raise HostError(f'cudaFuncSetAttribute guarding more than an error{_where(node)}')
                return [limit]  # its error branch is the shared memory check on Metal's side
            return [{'if': self.expr(condition), 'then': then, 'else': other}]
        node = _strip(node)
        kind = node.get('kind')
        if kind == 'CStyleCastExpr' and node.get('castKind') == 'ToVoid':
            x = _strip(node['inner'][0])
            if x.get('kind') in ('DeclRefExpr', 'IntegerLiteral', 'CXXBoolLiteralExpr') or \
                    (x.get('kind') == 'CallExpr' and (_callee(x) or {}).get('name') in DEVICE_GUARDS):
                return []  # (void)x; C10_CUDA_CHECK(cudaSetDevice(d)): the op runs on PyTorch's MPS device
            raise HostError(f'(void) of {x.get("kind")} {(_callee(x) or {}).get("name", "")}{_where(node)}')
        if kind == 'CallExpr':
            callee = (_callee(node) or {}).get('name')
            args = node['inner'][1:]
            if callee == 'qpel_host_check':
                return [{'check': self.expr(args[0]), 'message': self.message(args[1:])}]
            if callee == 'qpel_host_error':
                return [{'error': self.message(args)}]
        if kind == 'CXXMemberCallExpr' or kind == 'CXXOperatorCallExpr':
            member = _strip(node['inner'][0])
            if member.get('name') == 'operator()' and member.get('referencedMemberDecl') in self.methods:
                return self.lambda_body(self.methods[member['referencedMemberDecl']])
        if kind == 'CUDAKernelCallExpr':
            return [self.launch(node)]
        raise HostError(f'{kind} is not a host IR statement yet{_where(node)}')

    def declaration(self, d):
        name = d['name']
        init = d.get('inner', [None])[-1] if d.get('inner') else None
        if init is None:
            raise HostError(f'{name} has no value{_where(d)}')
        if _strip(init).get('kind') == 'LambdaExpr':
            return []  # its instances are inlined where they are called
        dispatch = self.dispatch(name, init)
        if dispatch is not None:
            return dispatch
        t = _type(d)
        self.names.add(name)
        if 'dim3' in t:
            return [{'let': name, 'type': 'dim3', 'value': self.expr(init)}]
        if t.rstrip().endswith('*'):
            return [{'let': name, 'type': 'pointer', 'value': self.expr(init)}]
        if integer_type(t):
            return [{'let': name, 'type': integer_type(t), 'value': self.expr(init)}]
        raise HostError(f'{name} of type {t}{_where(d)}')

    def dispatch(self, name, init):
        """gsplat's `dispatch::dispatch(dispatch::IntParam<v...>{x}, lambda)`: the lambda's instance for the v
        that equals x, or none (the result false)."""
        call = _strip(init)
        if call.get('kind') != 'CallExpr' or (_callee(call) or {}).get('name') != 'dispatch':
            return None
        args = call['inner'][1:]
        values = re.search(r'IntParam<([-\d,\s]+)>', _type(_strip(call['inner'][0])))
        if len(args) != 2 or not values:
            raise HostError(f'a dispatch over {len(args) - 1} parameters{_where(call)}')
        spec = _strip(args[0])
        if spec.get('kind') == 'InitListExpr':
            spec = spec['inner'][0]
        scalar = self.expr(spec)
        target = _strip(args[1])
        if target.get('kind') == 'CallExpr':  # std::move(lambda)
            target = _strip(target['inner'][-1])
        lambda_type = _type(target)
        instances = {}
        for method in self.methods.values():
            vals = _template_values(method)
            parent = method.get('_qpel_parent_type')
            if len(vals) == 1 and vals[0] is not None and parent == lambda_type:
                instances[vals[0]] = method
        self.names.add(name)
        out = [{'let': name, 'type': 'bool', 'value': ['bool', False]}]
        chain = out
        for v in (int(x) for x in values.group(1).split(',')):
            if v not in instances:
                raise HostError(f'the dispatch value {v} has no instance of the lambda{_where(call)}')
            case = {'if': ['binary', '==', ['cast', 'i64', scalar], ['int', v, 'i64'], 'bool'],
                    'then': self.lambda_body(instances[v]) + [{'set': name, 'value': ['bool', True]}], 'else': []}
            chain.append(case)
            chain = case['else']
        return out

    def shared_limit(self, condition):
        """`cudaFuncSetAttribute(kernel, cudaFuncAttributeMaxDynamicSharedMemorySize, n) != cudaSuccess`."""
        c = _strip(condition)
        compare = None
        if c.get('kind') == 'BinaryOperator':
            compare, c = c, _strip(c['inner'][0])
        if c.get('kind') != 'CallExpr' or (_callee(c) or {}).get('name') != 'cudaFuncSetAttribute':
            return None
        success = compare['inner'][1] if compare else {}
        while success.get('kind') in ('ImplicitCastExpr', 'ParenExpr') and success.get('inner'):
            success = success['inner'][0]
        if compare is None or compare.get('opcode') != '!=' or success.get('referencedDecl', {}).get('name') != 'cudaSuccess':
            raise HostError(f'cudaFuncSetAttribute other than `!= cudaSuccess`{_where(c)}')
        kernel, attribute, size = c['inner'][1:4]
        while attribute.get('kind') in ('ImplicitCastExpr', 'ParenExpr') and attribute.get('inner'):
            attribute = attribute['inner'][0]
        if attribute.get('referencedDecl', {}).get('name') != 'cudaFuncAttributeMaxDynamicSharedMemorySize':
            raise HostError(f'cudaFuncSetAttribute of another attribute{_where(c)}')
        return {'shared_limit': self.kernel(kernel), 'bytes': self.expr(size)}

    def kernel(self, node):
        decl = _strip(node).get('referencedDecl', {})
        if decl.get('id') in self.kernels:
            return self.kernels[decl['id']]
        if decl.get('name'):
            return decl['name']
        raise HostError(f'a launch of something other than a kernel{_where(node)}')

    def launch(self, node):
        inner = node['inner']
        config = inner[1]
        grid, block = (self.expr(c) for c in config['inner'][1:3])
        shared = self.expr(config['inner'][3]) if len(config['inner']) > 3 and \
            config['inner'][3].get('kind') != 'CXXDefaultArgExpr' else ['int', 0, 'u64']
        for n in (grid, block):
            if n[0] == 'name' or n[0] == 'dim3':
                continue
            raise HostError(f'launch geometry {n[0]}{_where(node)}')
        return {'launch': self.kernel(inner[0]), 'grid': grid, 'block': block, 'shared': shared,
                'arguments': [self.expr(a) for a in inner[2:]]}


def _mark_lambda_parents(node, record_type=None):
    """Remember, on each operator() instance, the type of the lambda it belongs to."""
    if not isinstance(node, dict):
        return
    if node.get('kind') == 'LambdaExpr':
        record_type = _type(node)
    if node.get('kind') == 'CXXMethodDecl' and record_type:
        node['_qpel_parent_type'] = record_type
    for c in node.get('inner', ()) or ():
        _mark_lambda_parents(c, record_type)


def find_function(unit, name):
    found = []

    def visit(node):
        if not isinstance(node, dict):
            return
        if node.get('kind') == 'FunctionDecl' and node.get('name') == name and \
                any(c.get('kind') == 'CompoundStmt' for c in node.get('inner', ())):
            found.append(node)
            return
        for c in node.get('inner', ()) or ():
            visit(c)
    visit(unit)
    if len(found) != 1:
        raise HostError(f'{len(found)} definitions of {name}')
    return found[0]


def read(path, function, include=(), defines=()):
    """The host IR of one host function of a CUDA source."""
    # its own parse, not clang_ast.parse's cached unit: the kernel importer rewrites that unit's nodes in place
    unit, _ = clang_ast._parse(Path(path), 'cuda', tuple(include), tuple(defines))
    decl = find_function(unit, function)
    _mark_lambda_parents(decl)
    reader = Reader(unit, decl)
    body = next(c for c in decl['inner'] if c.get('kind') == 'CompoundStmt')
    return {'function': function, 'source': Path(path).name, 'parameters': reader.parameters,
            'body': reader.block(body.get('inner', ()))}


# Python

PRELUDE = '''# Generated by qpel from a host function's host IR (frontends/host_ir.py, HOST.md) and qpel packages.
# Edit the program or the generator, not this file.
import importlib.util
from pathlib import Path
import torch

_HOSTS = {}


def _host(folder):
    if folder not in _HOSTS:
        spec = importlib.util.spec_from_file_location("qpel_metal_host_" + str(len(_HOSTS)), Path(__file__).parent / folder / "metal_host.py")
        host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(host)
        _HOSTS[folder] = host
    return _HOSTS[folder]


def _w(v, t):
    """v as C++ stores it in the integer type t: wrapped to its bits, signed or not."""
    if t == "bool":
        return bool(v)
    bits = int(t[1:])
    v = int(v) & ((1 << bits) - 1)
    return v - (1 << bits) if t[0] == "i" and v >> (bits - 1) else v


def _div(a, b, t):
    if b == 0:
        raise ZeroDivisionError("integer division by zero in the host function")
    q = abs(a) // abs(b)
    return _w(q if (a < 0) == (b < 0) else -q, t)


def _mod(a, b, t):
    return _w(a - b * _div(a, b, "i64"), t)


def _fail(*message):
    raise ValueError("".join(str(m) for m in message))


def _data(t, name, dtype):
    """t.data_ptr<T>(): the tensor must hold T, as PyTorch checks."""
    if t is not None and t.dtype != dtype:
        raise ValueError(name + " holds " + str(t.dtype) + ", the launcher reads it as " + str(dtype))
    return t


def _tensor(t, name):
    if not isinstance(t, torch.Tensor):
        raise TypeError(name + " must be a tensor")
    if t.device.type != "mps":
        raise ValueError(name + " must be on the mps device")
    return t


def _flat(t, name, dtype):
    t = _tensor(t, name).contiguous().view(-1)
    if t.numel() == 0:  # a package's buffers are never empty: one element no thread reads
        return torch.zeros(1, dtype=dtype, device=t.device)
    if t.element_size() != dtype.itemsize:
        t = t.view(torch.uint8).view(dtype) if (t.numel() * t.element_size()) % dtype.itemsize == 0 else None
        if t is None:
            raise ValueError(name + " is not a whole number of the kernel's elements")
        return t
    return t.view(dtype)


def _store(t, name, result):
    _tensor(t, name)
    if not t.is_contiguous():
        raise ValueError(name + " must be contiguous: the kernel writes it in place")
    flat = t.view(-1).view(torch.uint8)
    flat.copy_(result.contiguous().view(torch.uint8)[:flat.numel()])


def _elements(t, unit):
    return (max(1, t.numel() * t.element_size() // unit), 1, 1)


def _scalar(v, t):
    """A launch argument as the package's value of type t."""
    return float(v) if t.startswith("f") else _w(int(v), t)
'''


def _identifier(name):
    name = re.sub(r'\W', '_', name)
    return name + '_' if keyword.iskeyword(name) else name


class Emitter:
    def __init__(self, ir, packages, out):
        self.ir, self.packages, self.out = ir, packages, Path(out)
        self.lines = []
        self.launches = 0

    def e(self, x):
        op = x[0]
        if op == 'int':
            return str(x[1])
        if op == 'bool':
            return 'True' if x[1] else 'False'
        if op == 'name':
            return _identifier(x[1])
        if op == 'null':
            return 'None'
        if op == 'nonnull':
            return f'({self.e(x[1])} is not None)'
        if op == 'cast':
            return f'_w({self.e(x[2])}, {x[1]!r})'
        if op == 'unary':
            if x[1] == '!':
                return f'(not {self.e(x[2])})'
            return f'_w({x[1]}{self.e(x[2])}, {x[3]!r})' if x[1] != '+' else self.e(x[2])
        if op == 'binary':
            o, a, b, t = x[1], self.e(x[2]), self.e(x[3]), x[4]
            if o in ('&&', '||'):
                return f'({a} {"and" if o == "&&" else "or"} {b})'
            if o in ('<', '>', '<=', '>=', '==', '!='):
                return f'({a} {o} {b})'
            if o == '/':
                return f'_div({a}, {b}, {t!r})'
            if o == '%':
                return f'_mod({a}, {b}, {t!r})'
            return f'_w({a} {o} {b}, {t!r})'
        if op == 'cond':
            return f'({self.e(x[2])} if {self.e(x[1])} else {self.e(x[3])})'
        if op == 'size':
            return f'{_identifier(x[1])}.size({self.e(x[2])})'
        if op == 'dim':
            return f'{_identifier(x[1])}.dim()'
        if op == 'numel':
            return f'{_identifier(x[1])}.numel()'
        if op == 'has_value':
            return f'({_identifier(x[1])} is not None)'
        if op == 'data':
            if x[2] not in DTYPES:
                raise HostError(f'{x[1]}.data_ptr<{x[2]}>: no PyTorch dtype for {x[2]}')
            return f'_data({_identifier(x[1])}, {x[1]!r}, torch.{DTYPES[x[2]]})'
        if op == 'dim3':
            return '(' + ', '.join(self.e(p) for p in x[1:]) + ')'
        raise HostError(f'expression {op}')

    def block(self, statements, depth):
        pad = '    ' * depth
        if not statements:
            self.lines.append(pad + 'pass')
        for s in statements:
            if 'let' in s:
                self.lines.append(f'{pad}{_identifier(s["let"])} = {self.e(s["value"])}')
            elif 'set' in s:
                self.lines.append(f'{pad}{_identifier(s["set"])} = {self.e(s["value"])}')
            elif 'check' in s:  # the message is computed only when the check fails, as in C++
                self.lines.append(f'{pad}if not {self.e(s["check"])}:')
                self.lines.append(f'{pad}    _fail({self.message(s["message"])})')
            elif 'error' in s:
                self.lines.append(f'{pad}_fail({self.message(s["error"])})')
            elif 'if' in s:
                self.lines.append(f'{pad}if {self.e(s["if"])}:')
                self.block(s['then'], depth + 1)
                if s['else']:
                    self.lines.append(f'{pad}else:')
                    self.block(s['else'], depth + 1)
            elif 'shared_limit' in s:
                self.lines.append(f'{pad}{self.shared_name(s["shared_limit"])} = {self.e(s["bytes"])}')
            elif 'launch' in s:
                self.launch(s, depth)
            else:
                raise HostError(f'statement {sorted(s)}')

    def message(self, parts):
        return ', '.join(repr(p) if isinstance(p, str) else self.e(p) for p in parts)

    @staticmethod
    def shared_name(kernel):
        return '_limit_' + _identifier(kernel)

    def launch(self, s, depth):
        pad = '    ' * depth
        kernel = s['launch']
        if kernel not in self.packages:
            self.lines.append(f'{pad}raise ValueError({f"no qpel package was built for {kernel}"!r})')
            return
        from generate_metal_host import BUFFER_TYPES
        from qpel_types import element
        from .torch_op import kernel_parameters, _bytes
        package = Path(self.packages[kernel]['package'])
        plan = json.loads((package/'generated/pipeline.json').read_text())
        program = json.loads((package/'program.qpel.json').read_text())
        stage = plan['stages'][0]
        if len(plan['stages']) != 1 or stage['kernel'] != kernel:
            raise HostError(f'{package.name} is not a package of the one kernel {kernel}')
        parameters = kernel_parameters(program, kernel)
        if len(parameters) != len(s['arguments']):
            raise HostError(f'{kernel}: {len(s["arguments"])} arguments for {len(parameters)} parameters')
        resources = {r['name']: r for r in plan['resources']}
        binding = {b['parameter']: b['resource'] for b in stage['bindings']}
        self.launches += 1
        n = self.launches
        folder = os.path.relpath(package/'generated', self.out.parent)
        lines = [f'_g{n} = {self.e(s["grid"])}', f'_b{n} = {self.e(s["block"])}',
                 f'if _b{n} != {tuple(stage["blockShape"])!r}:',
                 f'    _fail("{kernel} was built for blocks of {tuple(stage["blockShape"])}, the launch has ", _b{n})',
                 f'_s{n} = {self.e(s["shared"])}',
                 f'if _s{n} != {self.packages[kernel].get("dynamic_shared", 0)}:',
                 f'    _fail("{kernel} was built for {self.packages[kernel].get("dynamic_shared", 0)} bytes of dynamic shared '
                 f'memory, the launch asks for ", _s{n})',
                 f'if _s{n} > {self.shared_name(kernel)}:',
                 f'    _fail("the launch asks for ", _s{n}, " bytes of dynamic shared memory, more than it opted in to")',
                 f'_in{n}, _shape{n}, _val{n}, _out{n}, _omit{n} = {{}}, {{}}, {{}}, [], []']
        tensors = {}  # resource -> Python expression of the tensor (or None)
        for param, arg in zip(parameters, s['arguments']):
            r = resources[binding[param]]
            value = self.e(arg)
            if r['kind'] in ('input', 'inout', 'output'):
                tensors[r['name']] = value
                dtype = BUFFER_TYPES[element(r['type'])]
                if r['kind'] in ('input', 'inout'):
                    lines += [f'if {value} is not None:',
                              f'    _in{n}[{r["name"]!r}] = _flat({value}, {r["name"]!r}, torch.{dtype})']
                if r['kind'] in ('inout', 'output'):
                    lines += [f'if {value} is not None:', f'    _out{n}.append(({value}, {r["name"]!r}))']
                if r['kind'] == 'output':
                    lines += [f'else:', f'    _omit{n}.append({r["name"]!r})']
            elif r['kind'] == 'value':
                lines.append(f'_val{n}[{r["name"]!r}] = _scalar({value}, {r["type"]!r})')
            elif r['kind'] == 'shape':
                lines.append(f'_shape{n}[{r["name"]!r}] = ({value}, 1, 1)')
            else:
                raise HostError(f'{param} is {r["kind"]} memory in the package, but the original passes it')
        if stage.get('domain') == 'groups':
            groups = stage.get('groups')
            if groups != ['W*H*N', '1', '1']:
                raise HostError(f'{kernel}: groups {groups}')
            lines += [f'if _g{n}[1] != 1 or _g{n}[2] != 1:', f'    _fail("a launch grid of ", _g{n})',
                      f'_shape{n}[{stage["grid"]!r}] = (_g{n}[0], 1, 1)']
        else:  # the package derives its grid from its shapes; the launch's would go unchecked
            raise HostError(f'{kernel}: a package over the {stage.get("domain")} domain')
        for r in plan['resources']:
            if r['kind'] != 'shape' or r['name'] == (stage['grid'] if stage.get('domain') == 'groups' else None):
                continue
            sized = [(tensors[b['name']], _bytes(b)) for b in plan['resources'] if b.get('extent') == r['name']
                     and b['name'] in tensors and not b.get('length') and not b.get('per')]
            if not sized:
                if r['name'] not in {binding[p] for p in parameters}:
                    raise HostError(f'{kernel}: nothing at the launch gives the shape {r["name"]}')
                continue
            options = ' or '.join(f'(_elements({t}, {b}) if {t} is not None else None)' for t, b in sized)
            lines.append(f'_shape{n}.setdefault({r["name"]!r}, {options} or (1, 1, 1))')
        lines += [f'_r{n} = _host({folder!r}).run(_in{n}, _shape{n}, _val{n}, omit=_omit{n})',
                  f'for _t, _name in _out{n}:',
                  f'    _store(_t, _name, _r{n}[_name])']
        self.lines += [pad + line for line in lines if line is not None]

    def function(self):
        ir = self.ir
        params = [_identifier(p['name']) for p in ir['parameters']]
        self.lines = [f'def {_identifier(ir["function"])}({", ".join(params)}):',
                      f'    """{ir["function"]} ({ir["source"]}), from its host IR, on the Apple GPU."""']
        for p in ir['parameters']:
            if p['kind'] == 'tensor':
                self.lines.append(f'    _tensor({_identifier(p["name"])}, {p["name"]!r})')
            elif p['kind'] == 'optional':
                self.lines.append(f'    if {_identifier(p["name"])} is not None:')
                self.lines.append(f'        _tensor({_identifier(p["name"])}, {p["name"]!r})')
            else:
                self.lines.append(f'    {_identifier(p["name"])} = _w({_identifier(p["name"])}, {p["type"]!r})')
        launched = sorted({s['launch'] for s in _launches(ir['body']) if s['launch'] in self.packages})
        self.lines += [f'    {self.shared_name(k)} = 49152  # CUDA\'s dynamic shared memory without an opt-in' for k in launched]
        self.block(ir['body'], 1)
        return '\n'.join(self.lines) + '\n'


def _launches(body):
    for s in body:
        if 'launch' in s:
            yield s
        for key in ('then', 'else'):
            yield from _launches(s.get(key, ()))


def generate(ir, packages, out):
    """Write the PyTorch op of a host IR to `out`. packages: {kernel: {'package': folder of a built qpel package
    (program.qpel.json, generated/), 'dynamic_shared': bytes of dynamic shared memory it was built for}}."""
    out = Path(out)
    text = PRELUDE + '\n\n' + Emitter(ir, packages, out).function()
    out.write_text(text)
    return out
