"""The host IR (HOST.md): a CUDA launcher's host function, read from clang's AST, and the PyTorch op it becomes.

A launcher reads tensor shapes, computes scalars and launch geometry with C++'s integer rules, checks its
inputs, picks a template instantiation at run time (an `if` on a scalar, gsplat's `dispatch::dispatch` over
a list of values), opts in to more shared memory and launches on the current stream. `read` turns one such
function into a host IR, a JSON-able dict:

    {'function': name, 'parameters': [{'name', 'kind': 'tensor'|'optional'|'scalar', 'type'}], 'body': [...]}

with statements

    {'let': name, 'type': t, 'value': e}         a local (t a C++ integer type, 'bool', 'pointer' or 'dim3'); e may be None
    {'set': name, 'value': e}                     assigns a local
    {'unpack': [names], 'types': [t], 'value': e}  std::tie(a, b) = e, a tuple
    {'for': name, 'type': t, 'begin': e, 'end': e, 'body': [...]}   for (auto name : c10::irange(begin, end))
    {'return': e or None}, {'do': e}              return; a call for its effect
    {'check': e, 'message': [...]}                TORCH_CHECK and its kin: raise unless e
    {'error': [...]}                              AT_ERROR: raise
    {'if': e, 'then': [...], 'else': [...]}       a run-time choice; a dispatch becomes a chain of them
    {'shared_limit': kernel, 'bytes': e}          cudaFuncSetAttribute(kernel, MaxDynamicSharedMemorySize, e)
    {'launch': kernel, 'grid': e, 'block': e, 'shared': e, 'arguments': [e, ...]}
    {'store': v, 'index': e, 'value': e}          v[i] = e of a vector or host memory
    {'alloc': place, 'bytes': e, 'element': T, 'memory': 'device'|'host'}   cudaMalloc(Async), cudaMallocHost
    {'copy': place, 'source': e, 'bytes': e, 'element': T}   cudaMemcpy(Async) to the host
    {'library': f, 'types': [...], 'arguments': {name: e}, 'compare'?}   CUB's device-wide f, a qpel library package
    {'continue': None}, {'break': None}

(a place ['name', n] or ['index', v, e]; a let's type may also be 'tensor' or 'vector'), and expressions as lists: ['int', v, t], ['bool', v], ['name', n], ['cast', t, e], ['unary', op, e, t],
['binary', op, a, b, t], ['cond', c, a, b], ['size', tensor, e], ['dim', tensor], ['numel', tensor],
['has_value', tensor], ['data', tensor, T] (a tensor's storage as data_ptr<T>), ['nonnull', e], ['null'],
['dim3', x, y, z], ['call', key, [args]] (a host function in the IR's 'functions'), ['builtin', name, args...]
(std::min, std::max, std::bit_width), ['tuple', e...] (std::make_tuple), ['index', v, e], ['offset', p, e, T] (p + e in
T's elements), ['vector', n, fill], ['new', 'empty'|'zeros', shape or None, like, dtype or None] (at::empty, at::zeros_like).

`generate` writes the PyTorch op: the lets and checks in Python with C++'s wrap-around and truncating
division, the launch through a built qpel package's Metal host, a library stage through qpel's package of the call.
A launch of an instantiation, or a library call, no package was built for raises."""
from pathlib import Path
import json
import builtins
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
DTYPES.update({'long long': 'int64', 'signed char': 'int8', 'unsigned char': 'uint8', 'short': 'int16',
               'unsigned short': 'uint16', 'unsigned int': 'uint32', 'uint32_t': 'uint32'})
DEVICE_GUARDS = {'cudaSetDevice'}
STREAM_JOINS = {'merge_streams'}  # gsplat's join of its per-device streams: the op runs on one queue, in order
BUILTINS = {'min': 2, 'max': 2, 'bit_width': 1}  # std::min, std::max, std::bit_width
STREAM_TYPES = ('CUDAStream', 'cudaStream_t', 'CUstream_st')
OPERATORS = {'+', '-', '*', '/', '%', '<<', '>>', '&', '|', '^', '<', '>', '<=', '>=', '==', '!=', '&&', '||'}
# at::ScalarType's constants, as PyTorch dtypes
SCALAR_TYPES = {'kBool': 'bool', 'kByte': 'uint8', 'kUInt8': 'uint8', 'kChar': 'int8', 'kInt8': 'int8', 'kShort': 'int16',
                'kInt16': 'int16', 'kInt': 'int32', 'kInt32': 'int32', 'kLong': 'int64', 'kInt64': 'int64',
                'kHalf': 'float16', 'kFloat16': 'float16', 'kBFloat16': 'bfloat16', 'kFloat': 'float32',
                'kFloat32': 'float32', 'kDouble': 'float64', 'kFloat64': 'float64'}
FACTORIES = {'empty': 'empty', 'zeros': 'zeros', 'empty_like': 'empty', 'zeros_like': 'zeros'}  # at:: tensor factories
# freeing memory and waiting for a stream: PyTorch's allocator frees a buffer once unused, and the op runs on one
# queue in order, where reading a value back waits for the work before it
FREES = {'cudaFree', 'cudaFreeAsync', 'cudaFreeHost', 'cudaStreamSynchronize', 'cudaDeviceSynchronize'}
ALLOCATIONS = {'cudaMalloc': 'device', 'cudaMallocAsync': 'device', 'cudaMallocHost': 'host'}
# CUB's device-wide calls the host IR runs as qpel library packages (frontends/library.py): their arguments after the
# temporary storage, named as the packages' resources
LIBRARY = {'cub::DeviceScan::InclusiveSum': ('in', 'out', 'n'), 'cub::DeviceScan::ExclusiveSum': ('in', 'out', 'n'),
           'cub::DeviceMergeSort::SortPairs': ('keys', 'values', 'n', 'compare'),
           'cub::DeviceMergeSort::StableSortPairs': ('keys', 'values', 'n', 'compare')}
ELEMENTS = {'float': 'f32'}  # pointee types besides the integers, as qpel's element names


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
    while callee.get('kind') == 'ImplicitCastExpr' and callee.get('castKind') == 'BuiltinFnToFnPtr':
        callee = _strip(callee['inner'][0])
    if callee.get('kind') == 'DeclRefExpr':
        return callee.get('referencedDecl', {})
    return None


def _pointee(text):
    """The element type of a pointer type ('int *' -> 'int'), or None."""
    found = re.fullmatch(r'(.*?)\s*\*\s*(__restrict__|__restrict|restrict)?', ' '.join(re.sub(r'\b(const|volatile)\b', '', text).split()))
    return found.group(1).strip() if found else None


def _element(text):
    """A C++ element type as qpel names it ('int' -> 'i32', 'float' -> 'f32'), or None."""
    return integer_type(text) if integer_type(text) not in (None, 'bool') else ELEMENTS.get(text.strip())


def _templates(unit):
    """{clang id of a kernel instantiation: its qpel name}, {clang id of a lambda's operator() instance: it}, and
    {clang id of dispatch::IntParam<v...>::contains: [v...]}."""
    kernels, methods, contains = {}, {}, {}
    bodies = {}  # clang id of a host function with a body: it
    typedefs = {}  # an integer typedef's name: its type
    owners = {}  # clang id of a static member function: 'namespace::Class' it belongs to (cub::DeviceScan)

    def visit(node, scope=()):
        if not isinstance(node, dict):
            return
        if node.get('kind') in ('NamespaceDecl', 'CXXRecordDecl', 'ClassTemplateSpecializationDecl') and node.get('name'):
            scope = scope + (node['name'],)
        if node.get('kind') == 'CXXMethodDecl' and scope:
            owners[node['id']] = '::'.join(scope)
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
        if node.get('kind') == 'FunctionDecl' and any(c.get('kind') == 'CompoundStmt' for c in node.get('inner', ())) and \
                not any(c.get('kind') == 'CUDAGlobalAttr' for c in node.get('inner', ())) and \
                (not any(c.get('kind') == 'CUDADeviceAttr' for c in node.get('inner', ())) or
                 any(c.get('kind') == 'CUDAHostAttr' for c in node.get('inner', ()))):  # host or __host__ __device__
            bodies[node['id']] = node
        if node.get('kind') in ('TypedefDecl', 'TypeAliasDecl') and integer_type(_type(node)):
            typedefs[node['name']] = _type(node) if typedefs.get(node['name'], _type(node)) == _type(node) else ''  # ambiguous
        for c in node.get('inner', ()) or ():
            visit(c, scope)
    visit(unit)
    return kernels, methods, contains, bodies, typedefs, owners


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
    def __init__(self, unit, function, shared=None):
        if shared is None:
            kernels, methods, contains, bodies, typedefs, owners = _templates(unit)
            shared = {'kernels': kernels, 'methods': methods, 'contains': contains, 'bodies': bodies,
                      'typedefs': typedefs, 'owners': owners, 'functions': {}, 'keys': {}}
        self.shared = shared
        self.kernels, self.methods, self.contains = shared['kernels'], shared['methods'], shared['contains']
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
        self.lambda_depth = 0  # inlined lambdas being read: a return in them is not the function's
        self.loops = 0  # loops being read: a continue or break must be in one
        self.options = {}  # a TensorOptions local: (the tensor it was taken from, its dtype or None)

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
        if kind == 'ImplicitCastExpr' and raw.get('castKind') == 'ConstructorConversion' and 'dim3' in _type(raw):
            return self.expr(raw['inner'][0])  # an integer as a launch's dim3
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
        if kind == 'BinaryOperator' and node.get('opcode') in ('+', '-') and _pointee(_type(node)):
            return self.offset(node)
        if kind == 'BinaryOperator' and node.get('opcode') in ('==', '!=') and any(_pointee(_type(c)) for c in node['inner']):
            a, b = (self.expr(c) for c in node['inner'])
            if ['null'] in (a, b):  # p == nullptr, p != nullptr: a null test
                test = ['nonnull', b if a == ['null'] else a]
                return test if node['opcode'] == '!=' else ['unary', '!', test, 'bool']
        if kind == 'BinaryOperator' and any(_pointee(_type(c)) for c in node['inner']):
            raise HostError(f'{node.get("opcode")} of pointers{_where(node)}')
        if kind == 'ArraySubscriptExpr':
            return self.index(node['inner'][0], node['inner'][1])
        if kind == 'CXXOperatorCallExpr' and _strip(node['inner'][0]).get('referencedDecl', {}).get('name') == 'operator[]':
            return self.index(node['inner'][1], node['inner'][2])
        if kind == 'CallExpr' and (_callee(node) or {}).get('name') in FACTORIES and \
                (_callee(node) or {}).get('id') not in self.shared['bodies']:
            return self.factory(node)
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
        if kind == 'CallExpr' and (_callee(node) or {}).get('name') in BUILTINS and \
                len(node['inner']) - 1 == BUILTINS[_callee(node)['name']]:
            return ['builtin', _callee(node)['name']] + [self.expr(a) for a in node['inner'][1:]]
        if kind == 'CallExpr' and (_callee(node) or {}).get('name') == 'make_tuple':
            return ['tuple'] + [self.expr(a) for a in node['inner'][1:]]
        if kind == 'CallExpr' and (_callee(node) or {}).get('id') in self.shared['bodies']:
            return ['call', self.translate(_callee(node)['id']), [self.expr(a) for a in node['inner'][1:]]]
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
                    found = re.fullmatch(r'(.*?)\s*\*', ' '.join(re.sub(r'\bconst\b', '', _type(node)).split()))
                    return ['data', tensor, found.group(1) if found else None]
                return [method, tensor]
        if kind in ('CXXTemporaryObjectExpr', 'CXXConstructExpr', 'InitListExpr') and 'dim3' in _type(node):
            parts = [self.expr(c) for c in node.get('inner', ()) if c.get('kind') != 'CXXDefaultArgExpr']
            if not 1 <= len(parts) <= 3:
                raise HostError(f'a dim3 of {len(parts)} values{_where(node)}')
            return ['dim3'] + parts + [['int', 1, 'u32']] * (3 - len(parts))
        raise HostError(f'{kind} is not in the host IR yet{_where(node)}')

    def offset(self, node):
        """p + k, k + p or p - k: a pointer k elements on, in units of its element type."""
        a, b = node['inner']
        if _pointee(_type(a)):
            pointer, k = a, self.expr(b)
        elif node['opcode'] == '+':
            pointer, k = b, self.expr(a)
        else:
            raise HostError(f'an integer minus a pointer{_where(node)}')
        k = ['cast', 'i64', k]
        if node['opcode'] == '-':
            k = ['unary', '-', k, 'i64']
        element = _pointee(_type(node))
        if element not in DTYPES:
            raise HostError(f'arithmetic on a pointer to {element}{_where(node)}')
        return ['offset', self.expr(pointer), k, element]

    def index(self, base, i):
        """v[i] of a std::vector local or a host pointer: v's i-th element."""
        b = _strip(base)
        name = b.get('referencedDecl', {}).get('name')
        if b.get('kind') != 'DeclRefExpr' or name not in self.names or name in self.tensors:
            raise HostError(f'a subscript of {b.get("kind")} {name or ""}{_where(base)}')
        return ['index', name, ['cast', 'i64', self.expr(i)]]

    def lvalue(self, node):
        """An assignment's target: ['name', n] of a local, or ['index', v, i] of a vector's or host pointer's element."""
        n = _strip(node)
        if n.get('kind') == 'ArraySubscriptExpr' or (n.get('kind') == 'CXXOperatorCallExpr' and
                                                     _strip(n['inner'][0]).get('referencedDecl', {}).get('name') == 'operator[]'):
            return self.expr(n)
        return ['name', self.local(n)]

    def scalar_type(self, node):
        name = _strip(node).get('referencedDecl', {}).get('name')
        if name not in SCALAR_TYPES:
            raise HostError(f'the dtype {name}{_where(node)}')
        return SCALAR_TYPES[name]

    def options_of(self, node):
        """TensorOptions: t.options(), a local of them, or them .dtype(at::kX): (t, the dtype or None)."""
        n = _strip(node)
        if n.get('kind') == 'CXXConstructExpr' and len(n.get('inner', ())) == 1:  # a copy
            n = _strip(n['inner'][0])
        if n.get('kind') == 'DeclRefExpr' and n.get('referencedDecl', {}).get('name') in self.options:
            return self.options[n['referencedDecl']['name']]
        if n.get('kind') == 'CXXMemberCallExpr':
            member = _strip(n['inner'][0])
            if member.get('name') == 'options' and len(n['inner']) == 1:
                return self.tensor(member['inner'][0]), None
            if member.get('name') == 'dtype' and len(n['inner']) == 2:
                return self.options_of(member['inner'][0])[0], self.scalar_type(n['inner'][1])
        raise HostError(f'tensor options from {n.get("kind")}{_where(node)}')

    def dims(self, node):
        """An IntArrayRef written as a braced list, {a, b}: its values."""
        n = _strip(node)
        while n.get('kind') in ('CXXConstructExpr', 'CXXStdInitializerListExpr', 'ImplicitCastExpr') and \
                len(n.get('inner', ())) == 1:
            n = _strip(n['inner'][0])
        if n.get('kind') != 'InitListExpr':
            raise HostError(f'a tensor shape of {n.get("kind")}{_where(node)}')
        return [['cast', 'i64', self.expr(c)] for c in n.get('inner', ())]

    def factory(self, node):
        """at::empty(shape, options), at::zeros(shape, options), at::empty_like(t[, options]), at::zeros_like(t[, options]):
        ['new', 'empty'|'zeros', shape or None (t's), the tensor whose device (and dtype, without one) it takes, dtype]."""
        name = _callee(node)['name']
        args = [a for a in node['inner'][1:] if a.get('kind') != 'CXXDefaultArgExpr']
        if name.endswith('_like'):
            if not 1 <= len(args) <= 2:
                raise HostError(f'at::{name} of {len(args)} arguments{_where(node)}')
            like = self.tensor(args[0])
            if len(args) == 1:
                return ['new', FACTORIES[name], None, like, None]
            source, dtype = self.options_of(args[1])  # other options carry their own tensor's dtype
            return ['new', FACTORIES[name], None, like, dtype if dtype or source == like else ['of', source]]
        if len(args) != 2:
            raise HostError(f'at::{name} without a tensor\'s options: a CPU tensor{_where(node)}')
        like, dtype = self.options_of(args[1])
        return ['new', FACTORIES[name], self.dims(args[0]), like, dtype]

    @staticmethod
    def result(node, logical):
        t = integer_type(_type(node))
        if t is None or (t == 'bool') != logical:
            raise HostError(f'{node.get("opcode")} on {_type(node)}{_where(node)}')
        return t

    def translate(self, decl_id):
        """A host function the host function calls, read into the IR's functions once: its key there."""
        keys, functions = self.shared['keys'], self.shared['functions']
        if decl_id not in keys:
            decl = self.shared['bodies'][decl_id]
            keys[decl_id] = key = f'{decl["name"]}_{len(keys)}'
            sub = Reader(None, decl, self.shared)
            returns = self.returns(decl)
            body = next(c for c in decl['inner'] if c.get('kind') == 'CompoundStmt')
            functions[key] = {'name': decl['name'], 'parameters': sub.parameters, 'returns': returns,
                              'body': sub.block(body.get('inner', ()))}
        return keys[decl_id]

    def returns(self, decl):
        """What a function returns: 'void', an integer type, 'tensor', or a list of them (a std::tuple)."""
        ret = _type(decl).split('(')[0].strip()
        found = re.fullmatch(r'(?:std::)?tuple<(.*)>', ret)
        typedefs = self.shared['typedefs']

        def value(t):
            t = t.strip()
            if re.fullmatch(r'(at::)?Tensor', t):
                return 'tensor'
            return integer_type(t) or integer_type(typedefs.get(t.split('::')[-1], ''))
        if found:
            returns = [value(t) for t in found.group(1).split(',')]
        else:
            returns = 'void' if ret == 'void' else value(ret)
        if returns is None or (isinstance(returns, list) and None in returns):
            raise HostError(f'{decl["name"]} returns {ret}{_where(decl)}')
        return returns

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
        if any(c.get('kind') == 'ParmVarDecl' for c in method.get('inner', ())):
            raise HostError(f'a lambda with parameters{_where(method)}')
        self.constants.append(_constants(method))
        self.lambda_depth += 1
        try:
            nodes = body.get('inner', ())
            out = []
            for i, n in enumerate(nodes):
                if n.get('kind') == 'ReturnStmt':  # inlined, a lambda's return can only be its last statement
                    if i != len(nodes) - 1:
                        raise HostError(f'a return inside a lambda before its end{_where(n)}')
                    if n.get('inner'):
                        value = _strip(n['inner'][0])
                        if 'void' not in _type(value):
                            raise HostError(f'a lambda returning {_type(value)}{_where(n)}')
                        out.extend(self.statement(n['inner'][0]))
                    continue
                out.extend(self.statement(n))
            return out
        finally:
            self.lambda_depth -= 1
            self.constants.pop()

    def statement(self, node):
        kind = node.get('kind')
        if kind == 'CompoundStmt':
            return self.block(node.get('inner', ()))
        if kind in ('NullStmt',):
            return []
        if kind in ('ContinueStmt', 'BreakStmt'):
            if not self.loops:
                raise HostError(f'{kind} outside a loop{_where(node)}')
            return [{'continue' if kind == 'ContinueStmt' else 'break': None}]
        if kind == 'DoStmt':
            return [self.library(node)]
        if kind == 'ReturnStmt':
            if self.lambda_depth:
                raise HostError(f'a return inside an inlined lambda, before its end{_where(node)}')
            if node.get('inner') and _type(_strip(node['inner'][0])).strip() == 'void':  # return f(); of a void f
                return self.statement(node['inner'][0]) + [{'return': None}]
            return [{'return': self.expr(node['inner'][0]) if node.get('inner') else None}]
        if kind == 'CXXForRangeStmt':
            return [self.range_for(node)]
        if kind == 'DeclStmt':
            out = []
            for d in node.get('inner', ()):
                if d.get('kind') in ('TypeAliasDecl', 'TypedefDecl', 'UsingDecl'):
                    continue  # `using scalar_t = float` of a type dispatch: the type is already in the AST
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
        if kind == 'ConditionalOperator' and 'void' in _type(node):
            return [self.assertion(node)]
        if kind in ('BinaryOperator', 'CompoundAssignOperator') and node.get('opcode', '').endswith('=') and \
                node['opcode'] not in LOGICAL:
            return [self.assignment(node)]
        if kind == 'CXXOperatorCallExpr' and _strip(node['inner'][0]).get('referencedDecl', {}).get('name') == 'operator=':
            target = _strip(node['inner'][1])
            if target.get('kind') == 'DeclRefExpr' and target.get('referencedDecl', {}).get('name') in self.tensors:
                return [{'set': target['referencedDecl']['name'], 'value': self.expr(node['inner'][2])}]  # t = at::empty(...)
            return [self.unpack(node)]
        if kind == 'CStyleCastExpr' and node.get('castKind') == 'ToVoid':
            x = _strip(node['inner'][0])
            if x.get('kind') in ('DeclRefExpr', 'IntegerLiteral', 'CXXBoolLiteralExpr') or \
                    (x.get('kind') == 'CallExpr' and (_callee(x) or {}).get('name') in DEVICE_GUARDS):
                return []  # (void)x; C10_CUDA_CHECK(cudaSetDevice(d)): the op runs on PyTorch's MPS device
            if x.get('kind') == 'CallExpr' and self.runtime(x) is not None:
                return self.runtime(x)  # C10_CUDA_CHECK(cudaMallocAsync(...))
            raise HostError(f'(void) of {x.get("kind")} {(_callee(x) or {}).get("name", "")}{_where(node)}')
        if kind == 'CallExpr':
            callee = (_callee(node) or {}).get('name')
            args = node['inner'][1:]
            if callee == 'qpel_host_check':
                return [{'check': self.expr(args[0]), 'message': self.message(args[1:])}]
            if callee == 'qpel_host_error':
                return [{'error': self.message(args)}]
            if callee in STREAM_JOINS:
                return []
            if self.runtime(node) is not None:
                return self.runtime(node)
            if (_callee(node) or {}).get('id') in self.shared['bodies']:
                return [{'do': self.expr(node)}]
        if kind == 'CXXMemberCallExpr' or kind == 'CXXOperatorCallExpr':
            member = _strip(node['inner'][0])
            if member.get('name') == 'operator()' and member.get('referencedMemberDecl') in self.methods:
                return self.lambda_body(self.methods[member['referencedMemberDecl']])
            ref = member.get('referencedDecl', {})
            if ref.get('name') == 'operator()' and ref.get('id') in self.methods:  # [&] { ... }(): a type dispatch's case
                if len(node['inner']) > 2:
                    raise HostError(f'a lambda called with arguments{_where(node)}')
                return self.lambda_body(self.methods[ref['id']])
        if kind == 'CUDAKernelCallExpr':
            return [self.launch(node)]
        raise HostError(f'{kind} is not a host IR statement yet{_where(node)}')

    def assertion(self, node):
        """assert(x), as Apple's C library writes it, `__builtin_expect(!(x), 0) ? __assert_rtn(f, file, line, "x") : (void)0`,
        or glibc's, `static_cast<bool>(x) ? void(0) : __assert_fail("x", file, line, f)`."""
        condition, then, other = node['inner']

        def bare(n):
            n = _strip(n)
            while n.get('kind') in ('ImplicitCastExpr', 'CXXStaticCastExpr', 'CXXFunctionalCastExpr') and n.get('inner') and \
                    (n.get('kind') == 'ImplicitCastExpr' or n.get('castKind') in ('NoOp', 'IntegralToBoolean', 'ToVoid')):
                n = _strip(n['inner'][0])
            return n

        def failing(n):
            n = bare(n)
            return n if n.get('kind') == 'CallExpr' and (_callee(n) or {}).get('name') in ('__assert_rtn', '__assert_fail') else None

        def text(call, index):
            found = [json.loads(_strip(a)['value']) for a in call['inner'][1:] if _strip(a).get('kind') == 'StringLiteral']
            return 'Assertion failed: ' + (found[index] if found else '')
        expect = bare(condition)
        call = failing(then)
        if call is not None and expect.get('kind') == 'CallExpr' and (_callee(expect) or {}).get('name') == '__builtin_expect':
            negated = bare(expect['inner'][1])
            if negated.get('kind') != 'UnaryOperator' or negated.get('opcode') != '!':
                raise HostError(f'an assertion of another form{_where(node)}')
            return {'check': self.expr(negated['inner'][0]), 'message': [text(call, -1)]}
        call = failing(other)
        if call is not None and bare(then).get('kind') in ('IntegerLiteral', 'CXXFunctionalCastExpr', 'CStyleCastExpr', 'ParenExpr'):
            inner = _strip(condition)
            if inner.get('kind') == 'CXXStaticCastExpr' and 'bool' in _type(inner):
                inner = inner['inner'][0]
            return {'check': ['cast', 'bool', self.expr(inner)], 'message': [text(call, 0)]}
        raise HostError(f'a conditional statement{_where(node)}')

    def local(self, node):
        node = _strip(node)
        name = node.get('referencedDecl', {}).get('name')
        if node.get('kind') != 'DeclRefExpr' or name not in self.names or name in self.tensors:
            raise HostError(f'an assignment to {node.get("kind")} {name or ""}{_where(node)}')
        return name

    def assignment(self, node):
        target, value = node['inner']
        place, t = self.lvalue(target), integer_type(_type(target))
        if t is None and not (place[0] == 'index' and _pointee(_type(target)) and node['opcode'] == '='):
            raise HostError(f'an assignment of {_type(target)}{_where(node)}')

        def assign(v):
            if place[0] == 'index':
                return {'store': place[1], 'index': place[2], 'value': v if t is None else ['cast', t, v]}
            return {'set': place[1], 'value': v}
        if node['opcode'] == '=':
            return assign(self.expr(value))
        op = node['opcode'][:-1]
        if op not in OPERATORS - LOGICAL:
            raise HostError(f'{node["opcode"]}{_where(node)}')
        def computed(key):  # clang's types of a compound assignment: the left side converted, the operation's result
            return integer_type(node.get(key, {}).get('desugaredQualType') or node.get(key, {}).get('qualType', ''))
        work, lhs = computed('computeResultType'), computed('computeLHSType')
        if work is None or lhs is None:
            raise HostError(f'{node["opcode"]} computed in {node.get("computeResultType")}{_where(node)}')
        if place[0] == 'index' and 'call' in json.dumps(place[2]):
            raise HostError(f'{node["opcode"]} on an element whose index calls a function: it would be called twice{_where(node)}')
        left = ['cast', work, ['cast', lhs, place]]
        return assign(['cast', t, ['binary', op, left, ['cast', work, self.expr(value)], work]])

    def unpack(self, node):
        """std::tie(a, b) = e: the tuple e's values into the locals a and b, converted to their types."""
        _, tie, value = node['inner']
        tie = _strip(tie)
        if tie.get('kind') != 'CallExpr' or (_callee(tie) or {}).get('name') != 'tie':
            raise HostError(f'an assignment operator call{_where(node)}')
        names = [self.local(a) for a in tie['inner'][1:]]
        types = [integer_type(_type(_strip(a))) for a in tie['inner'][1:]]
        if None in types:
            raise HostError(f'std::tie of {types}{_where(node)}')
        return {'unpack': names, 'types': types, 'value': self.expr(value)}

    def range_for(self, node):
        """for (auto i : c10::irange(n)) or irange(b, n)."""
        inner = node['inner']
        ranged = next(c for c in inner if c and c.get('kind') == 'DeclStmt')['inner'][0]
        call = _strip(ranged['inner'][-1])
        if call.get('kind') != 'CallExpr' or (_callee(call) or {}).get('name') != 'irange':
            raise HostError(f'a range for over {_type(ranged)}{_where(node)}')
        bounds = [self.expr(a) for a in call['inner'][1:]]
        begin, end = (bounds if len(bounds) == 2 else [['int', 0, 'i64']] + bounds)
        var = inner[-2]['inner'][0]
        t = integer_type(_type(var))
        if t is None:
            raise HostError(f'a loop variable of type {_type(var)}{_where(node)}')
        self.names.add(var['name'])
        self.loops += 1
        try:
            body = self.statement(inner[-1])
        finally:
            self.loops -= 1
        return {'for': var['name'], 'type': t, 'begin': begin, 'end': end, 'body': body}

    def declaration(self, d):
        name = d['name']
        init = d.get('inner', [None])[-1] if d.get('inner') else None
        if any(k in _type(d) for k in STREAM_TYPES):
            return []  # the stream: the op host's, PyTorch's MPS queue
        t = _type(d)
        if re.fullmatch(r'(const\s+)?(at::|c10::)?TensorOptions', t.strip()):
            self.options[name] = self.options_of(init)
            return []
        if re.fullmatch(r'(const\s+)?(at::)?Tensor', t.strip()):
            self.tensors.add(name)
            self.names.add(name)
            bare = _strip(init) if init else None
            empty = bare is None or (bare.get('kind') == 'CXXConstructExpr' and not bare.get('inner'))
            return [{'let': name, 'type': 'tensor', 'value': None if empty else self.expr(init)}]
        found = re.fullmatch(r'(const\s+)?std::(__1::)?vector<(.+)>', t.strip())
        if found:
            element = found.group(3).strip()
            if not (integer_type(element) or _pointee(element)):
                raise HostError(f'a vector of {element}{_where(d)}')
            construct = _strip(init) if init else {}
            args = [a for a in construct.get('inner', ()) if a.get('kind') != 'CXXDefaultArgExpr']
            if construct.get('kind') != 'CXXConstructExpr' or not 1 <= len(args) <= 2 or integer_type(_type(args[0])) in (None, 'bool'):
                raise HostError(f'a vector built from {construct.get("kind")} of {[_type(a) for a in args]}{_where(d)}')
            if len(args) == 2 and not (integer_type(_type(args[1])) if integer_type(element) else
                                       _pointee(_type(args[1])) or _strip(args[1]).get('kind') == 'CXXNullPtrLiteralExpr'):
                raise HostError(f'a vector of {element} filled with {_type(args[1])}{_where(d)}')
            fill = self.expr(args[1]) if len(args) == 2 else (['null'] if _pointee(element) else ['int', 0, integer_type(element)])
            self.names.add(name)
            return [{'let': name, 'type': 'vector', 'value': ['vector', ['cast', 'i64', self.expr(args[0])], fill]}]
        if init is None:
            if integer_type(_type(d)) is None:
                raise HostError(f'{name} has no value{_where(d)}')
            self.names.add(name)
            return [{'let': name, 'type': integer_type(_type(d)), 'value': None}]
        if _strip(init).get('kind') == 'LambdaExpr':
            return []  # its instances are inlined where they are called
        dispatch = self.dispatch(name, init)
        if dispatch is not None:
            return dispatch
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

    def runtime(self, call):
        """A CUDA runtime call the host IR carries, as statements, or None: an allocation, a copy back to the host, or a
        free or a wait (none: see FREES)."""
        name = (_callee(call) or {}).get('name')
        args = [a for a in call['inner'][1:] if a.get('kind') != 'CXXDefaultArgExpr']
        if name in FREES:
            return []
        if name in ALLOCATIONS:
            address = _strip(args[0])
            if address.get('kind') != 'UnaryOperator' or address.get('opcode') != '&':
                raise HostError(f'{name} into {address.get("kind")}{_where(call)}')
            element = _pointee(_type(address['inner'][0]))
            if element not in DTYPES:
                raise HostError(f'{name} of {element} elements{_where(call)}')
            return [{'alloc': self.lvalue(address['inner'][0]), 'bytes': ['cast', 'u64', self.expr(args[1])],
                     'element': element, 'memory': ALLOCATIONS[name]}]
        if name in ('cudaMemcpy', 'cudaMemcpyAsync'):
            direction = args[3]
            while direction.get('kind') in ('ImplicitCastExpr', 'ParenExpr') and direction.get('inner'):
                direction = direction['inner'][0]
            direction = direction.get('referencedDecl', {}).get('name')
            if direction != 'cudaMemcpyDeviceToHost':
                raise HostError(f'{name} {direction}: only copies to the host are in the host IR yet{_where(call)}')
            target = _strip(args[0])
            if target.get('kind') == 'UnaryOperator' and target.get('opcode') == '&':
                place, element = self.lvalue(target['inner'][0]), _type(target['inner'][0])
                if place[0] == 'name' and integer_type(element) is None:
                    raise HostError(f'a copy into {element}{_where(call)}')
            elif target.get('kind') == 'DeclRefExpr' and _pointee(_type(target)):  # a host buffer
                place, element = ['index', self.local(target), ['int', 0, 'i64']], _pointee(_type(target))
            else:
                raise HostError(f'a copy into {target.get("kind")}{_where(call)}')
            element = ' '.join(re.sub(r'\b(const|volatile)\b', '', element).split())
            if element not in DTYPES:
                raise HostError(f'a copy of {element} elements{_where(call)}')
            return [{'copy': place, 'source': self.expr(args[1]), 'bytes': ['cast', 'u64', self.expr(args[2])],
                     'element': element}]
        return None

    def library(self, node):
        """gsplat's CUB_WRAPPER_ASYNC and its kin, `do { size_t bytes = 0; void *temp = nullptr; f(temp, bytes, args...);
        cudaMallocAsync(&temp, bytes, s); f(temp, bytes, args...); cudaFreeAsync(temp, s); } while (false)`: CUB's
        device-wide f, sized and then run, as one library stage."""
        body, condition = node['inner']
        c = _strip(condition)
        if c.get('kind') not in ('CXXBoolLiteralExpr', 'IntegerLiteral') or c.get('value') not in (False, '0'):
            raise HostError(f'a do loop{_where(node)}')
        if body.get('kind') != 'CompoundStmt':
            raise HostError(f'a do loop of one statement{_where(node)}')
        temps, calls = set(), []

        def temp(n):
            n = _strip(n)
            if n.get('kind') == 'UnaryOperator' and n.get('opcode') == '&':
                n = _strip(n['inner'][0])
            return n.get('kind') == 'DeclRefExpr' and n.get('referencedDecl', {}).get('name') in temps
        for n in body.get('inner', ()):
            if n.get('kind') == 'DeclStmt':
                for d in n.get('inner', ()):
                    init = d.get('inner', [None])[-1] if d.get('inner') else None
                    if d.get('kind') != 'VarDecl' or init is None or self.expr(init) not in (['null'], ['cast', 'u64', ['int', 0, 'i32']]):
                        raise HostError(f'{d.get("name")} in a do block: only CUB\'s wrapper of a library call\'s block is read{_where(d)}')
                    temps.add(d['name'])
                continue
            x = _strip(n)
            if x.get('kind') == 'CStyleCastExpr' and x.get('castKind') == 'ToVoid':
                x = _strip(x['inner'][0])
            callee = _callee(x) if x.get('kind') == 'CallExpr' else None
            if callee is None:
                raise HostError(f'{x.get("kind")} in a do block: only CUB\'s wrapper of a library call\'s block is read{_where(n)}')
            if callee.get('name') in ('cudaMalloc', 'cudaMallocAsync', 'cudaFree', 'cudaFreeAsync') and temp(x['inner'][1]):
                continue  # the temporary storage: the library package's own scratch
            full = f'{self.shared["owners"].get(callee.get("id"), "")}::{callee.get("name")}'
            if full not in LIBRARY or not (temp(x['inner'][1]) and temp(x['inner'][2])):
                raise HostError(f'{full.lstrip(":")} in a do block: only CUB\'s wrapper of a library call\'s block, as '
                                f'CUB_WRAPPER_ASYNC writes it, is read{_where(n)}')
            calls.append((full, x))
        if len(calls) != 2 or calls[0][0] != calls[1][0]:
            raise HostError(f'a library call\'s block of {len(calls)} calls{_where(node)}')
        first, second = (self.library_call(*c) for c in calls)
        if first != second:
            raise HostError(f'{calls[0][0]} sized with other arguments than it runs with{_where(node)}')
        return second

    def library_call(self, full, call):
        """f(temp, bytes, args..., stream) of a CUB device-wide f: {'library': f, 'types': [pointer elements],
        'arguments': {name: expression}}, the arguments named as the library package's resources."""
        args = [a for a in call['inner'][3:] if a.get('kind') != 'CXXDefaultArgExpr']
        if args and any(k in _type(args[-1]) or k in _type(_strip(args[-1])) for k in STREAM_TYPES):
            args = args[:-1]
        names = LIBRARY[full]
        if len(args) != len(names):
            raise HostError(f'{full} of {len(args)} arguments{_where(call)}')
        out = {'library': full, 'types': [], 'arguments': {}}
        for name, a in zip(names, args):
            if name == 'compare':
                found = re.fullmatch(r'(::)?(cuda::)?std::less<(.+)>', _type(_strip(a)).strip())
                if not found or integer_type(found.group(3)) != out['types'][0]:
                    raise HostError(f'{full} by {_type(_strip(a))}: only by less of its keys{_where(call)}')
                out['compare'] = 'less'
            elif name == 'n':
                out['arguments'][name] = ['cast', 'i64', self.expr(a)]
            else:
                element = _element(_pointee(_type(a)) or '')
                if element is None:
                    raise HostError(f'{full}: {name} of type {_type(a)}{_where(call)}')
                out['types'].append(element)
                out['arguments'][name] = self.expr(a)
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
    body = reader.block(body.get('inner', ()))
    return {'function': function, 'source': Path(path).name, 'parameters': reader.parameters, 'returns': reader.returns(decl),
            'body': body, 'functions': reader.shared['functions']}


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


def _seed(t, name, dtype, count):
    """An output's starting values: the memory the launch passes, as count elements of dtype (zeros past its end,
    which are never stored back), so what the kernel leaves unwritten keeps its values, as in CUDA."""
    flat = _flat(t, name, dtype)
    if flat.numel() >= count:
        return flat[:count].clone()
    return torch.cat([flat, torch.zeros(count - flat.numel(), dtype=dtype, device=flat.device)])


def _store(t, name, result):
    _tensor(t, name)
    if not t.is_contiguous():
        raise ValueError(name + " must be contiguous: the kernel writes it in place")
    flat = t.view(-1).view(torch.uint8)
    flat.copy_(result.contiguous().view(torch.uint8)[:flat.numel()])


def _elements(t, unit):
    return (max(1, t.numel() * t.element_size() // unit), 1, 1)


def _bit_width(v):
    return int(v).bit_length()


def _scalar(v, t):
    """A launch argument as the package's value of type t."""
    return float(v) if t.startswith("f") else _w(int(v), t)


def _at(v, i):
    """v[i] of a std::vector or of host memory, a list; C++ would read out of bounds where this raises."""
    if not isinstance(v, list):
        raise ValueError("the host function indexes " + ("a null pointer" if v is None else "device memory") + " on the host")
    if not 0 <= i < len(v):
        raise IndexError("element " + str(i) + " of " + str(len(v)))
    return v[i]


def _put(v, i, x):
    _at(v, i)
    v[i] = x


def _vector(n, fill):
    if n < 0:
        raise ValueError("a vector of " + str(n) + " elements")
    return [fill] * n


def _alloc(nbytes, dtype, memory):
    """cudaMalloc and its kin: device memory as a tensor (its values undefined, as CUDA leaves them), host memory as a list."""
    if nbytes % dtype.itemsize:
        raise ValueError(str(nbytes) + " bytes are not a whole number of " + str(dtype) + " elements")
    if memory == "host":
        return [0] * (nbytes // dtype.itemsize)
    return torch.empty(nbytes // dtype.itemsize, dtype=dtype, device="mps")


def _offset(p, k, dtype):
    """p + k, k elements of dtype on: the rest of p's allocation from there, a view of it."""
    if not isinstance(p, torch.Tensor):
        raise ValueError("pointer arithmetic on " + ("a null pointer" if p is None else "host memory"))
    if p.dtype != dtype or not p.is_contiguous():
        raise ValueError("pointer arithmetic in " + str(dtype) + " elements on a " + ("non-contiguous " if not p.is_contiguous() else "") + str(p.dtype) + " tensor")
    start = p.storage_offset() + k
    total = p.untyped_storage().nbytes() // p.element_size()
    if not 0 <= start <= total:
        raise IndexError("a pointer " + str(k) + " elements on is outside its allocation")
    return p.as_strided((total - start,), (1,), start)


def _span(p, n, dtype, name):
    """The first n elements of dtype at p, a view, for a library call over them."""
    if not isinstance(p, torch.Tensor):
        raise ValueError(name + " is " + ("a null pointer" if p is None else "host memory"))
    if p.dtype != dtype or not p.is_contiguous():
        raise ValueError(name + " holds " + str(p.dtype) + ", the library call reads " + str(dtype))
    p = p.view(-1)
    if p.numel() < n:
        raise IndexError(name + " has " + str(p.numel()) + " elements, the library call takes " + str(n))
    return p[:n]


def _to_host(src, nbytes, dtype):
    """cudaMemcpy(..., cudaMemcpyDeviceToHost): nbytes at src as a list of dtype values."""
    if not isinstance(src, torch.Tensor):
        raise ValueError("a copy to the host from " + ("a null pointer" if src is None else "host memory"))
    if nbytes % dtype.itemsize:
        raise ValueError(str(nbytes) + " bytes are not a whole number of " + str(dtype) + " elements")
    if not src.is_contiguous():
        raise ValueError("a copy to the host from a non-contiguous tensor's storage")
    raw = src.view(-1).view(torch.uint8)
    if raw.numel() < nbytes:
        raise IndexError("the copy reads " + str(nbytes) + " bytes of " + str(raw.numel()))
    return raw[:nbytes].cpu().view(dtype).tolist()


def _put_all(v, i, values):
    if not isinstance(v, list) or not 0 <= i or i + len(values) > len(v):
        raise IndexError("a copy of " + str(len(values)) + " elements to element " + str(i) + " of host memory")
    v[i:i + len(values)] = values


def _one(values):
    if len(values) != 1:
        raise ValueError("a copy of " + str(len(values)) + " elements into one local")
    return values[0]


def _new(fill, shape, like, dtype):
    """at::empty, at::zeros (shape, like's device) and at::empty_like, at::zeros_like (shape None)."""
    dtype = like.dtype if dtype is None else dtype
    if shape is None:
        return (torch.zeros_like if fill == "zeros" else torch.empty_like)(like, dtype=dtype)
    if any(d < 0 for d in shape):
        raise ValueError("a tensor of shape " + str(shape))
    return (torch.zeros if fill == "zeros" else torch.empty)(shape, dtype=dtype, device=like.device)
'''


RESERVED = set(dir(builtins)) | {'torch', 'Path', 'importlib'}


def _identifier(name):
    """A C++ name as a Python one. A keyword, a builtin, a module name of the op, or a name starting with `_` (the
    generated code's own temporaries and helpers) gets a trailing `_`."""
    name = re.sub(r'\W', '_', name)
    return name + '_' if keyword.iskeyword(name) or name in RESERVED or name.startswith('_') else name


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
        if op == 'tuple':
            return '(' + ''.join(self.e(p) + ', ' for p in x[1:]) + ')'
        if op == 'call':
            return f'_f_{x[1]}(' + ', '.join(self.e(a) for a in x[2]) + ')'
        if op == 'builtin':
            name = {'min': 'min', 'max': 'max', 'bit_width': '_bit_width'}[x[1]]
            return f'{name}(' + ', '.join(self.e(a) for a in x[2:]) + ')'
        if op == 'index':
            return f'_at({_identifier(x[1])}, {self.e(x[2])})'
        if op == 'offset':
            return f'_offset({self.e(x[1])}, {self.e(x[2])}, {self.dtype(x[3])})'
        if op == 'vector':
            return f'_vector({self.e(x[1])}, {self.e(x[2])})'
        if op == 'new':
            shape = 'None' if x[2] is None else '[' + ', '.join(self.e(d) for d in x[2]) + ']'
            dtype = 'None' if x[4] is None else f'{_identifier(x[4][1])}.dtype' if isinstance(x[4], list) else 'torch.' + x[4]
            return f'_new({x[1]!r}, {shape}, {_identifier(x[3])}, {dtype})'
        raise HostError(f'expression {op}')

    @staticmethod
    def dtype(t):
        if t not in DTYPES:
            raise HostError(f'no PyTorch dtype for {t}')
        return 'torch.' + DTYPES[t]

    def block(self, statements, depth):
        pad = '    ' * depth
        if not statements:
            self.lines.append(pad + 'pass')
        for s in statements:
            if 'let' in s and s['value'] is None:
                self.lines.append(f'{pad}{_identifier(s["let"])} = None  # declared without a value')
            elif 'let' in s:
                self.lines.append(f'{pad}{_identifier(s["let"])} = {self.e(s["value"])}')
            elif 'return' in s:
                self.lines.append(f'{pad}return {self.returned(s["return"])}')
            elif 'do' in s:
                self.lines.append(f'{pad}{self.e(s["do"])}')
            elif 'unpack' in s:
                self.lines.append(f'{pad}_t = {self.e(s["value"])}')
                for i, (name, t) in enumerate(zip(s['unpack'], s['types'])):
                    self.lines.append(f'{pad}{_identifier(name)} = _w(_t[{i}], {t!r})')
            elif 'for' in s:
                v = _identifier(s['for'])
                self.lines.append(f'{pad}for {v} in range({self.e(s["begin"])}, {self.e(s["end"])}):')
                self.lines.append(f'{pad}    {v} = _w({v}, {s["type"]!r})')
                self.block(s['body'], depth + 1)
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
            elif 'store' in s:
                self.lines.append(f'{pad}_put({_identifier(s["store"])}, {self.e(s["index"])}, {self.e(s["value"])})')
            elif 'alloc' in s:
                value = f'_alloc({self.e(s["bytes"])}, {self.dtype(s["element"])}, {s["memory"]!r})'
                self.lines.append(f'{pad}{self.assign(s["alloc"], value)}')
            elif 'copy' in s:
                values = f'_to_host({self.e(s["source"])}, {self.e(s["bytes"])}, {self.dtype(s["element"])})'
                place = s['copy']
                if place[0] == 'index':
                    self.lines.append(f'{pad}_put_all({_identifier(place[1])}, {self.e(place[2])}, {values})')
                else:
                    t = integer_type(s['element'])
                    self.lines.append(f'{pad}{_identifier(place[1])} = _w(_one({values}), {t!r})')
            elif 'continue' in s or 'break' in s:
                self.lines.append(pad + ('continue' if 'continue' in s else 'break'))
            elif 'library' in s:
                self.library(s, depth)
            else:
                raise HostError(f'statement {sorted(s)}')

    def assign(self, place, value):
        if place[0] == 'index':
            return f'_put({_identifier(place[1])}, {self.e(place[2])}, {value})'
        return f'{_identifier(place[1])} = {value}'

    def returned(self, value):
        returns = self.returns
        if value is None or returns in (None, 'void'):
            if value is not None:
                raise HostError(f'{self.ir["function"]} returns a value')
            return 'None'
        def value_of(v, t):
            return v if t == 'tensor' else f'_w({v}, {t!r})'
        if isinstance(returns, list):
            if value[0] == 'tuple':
                return '(' + ''.join(value_of(self.e(v), t) + ', ' for v, t in zip(value[1:], returns)) + ')'
            return '(lambda _v: (' + ''.join(value_of(f'_v[{i}]', t) + ', ' for i, t in enumerate(returns)) + f'))({self.e(value)})'
        return value_of(self.e(value), returns)

    def message(self, parts):
        return ', '.join(repr(p) if isinstance(p, str) else self.e(p) for p in parts)

    @staticmethod
    def shared_name(kernel):
        return '_limit_' + re.sub(r'\W', '_', kernel)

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
        block_shape = tuple(stage['blockShape']) if 'blockShape' in stage else (stage['blockSize'], 1, 1)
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
                 f'if _b{n} != {block_shape!r}:',
                 f'    _fail("{kernel} was built for blocks of {block_shape}, the launch has ", _b{n})',
                 f'_s{n} = {self.e(s["shared"])}',
                 f'if _s{n} != {self.packages[kernel].get("dynamic_shared", 0)}:',
                 f'    _fail("{kernel} was built for {self.packages[kernel].get("dynamic_shared", 0)} bytes of dynamic shared '
                 f'memory, the launch asks for ", _s{n})',
                 f'if _s{n} > {self.shared_name(kernel)}:',
                 f'    _fail("the launch asks for ", _s{n}, " bytes of dynamic shared memory, more than it opted in to")',
                 f'_in{n}, _shape{n}, _val{n}, _out{n}, _omit{n}, _init{n} = {{}}, {{}}, {{}}, [], [], {{}}']
        tensors = {}  # resource -> Python expression of the tensor (or None)
        nulls = []  # inputs the kernel never tests for null, which the launch may pass null
        seeded = []  # outputs: the package's buffer starts from the memory's values, which the kernel may leave unwritten
        for param, arg in zip(parameters, s['arguments']):
            r = resources[binding[param]]
            value = self.e(arg)
            if r['kind'] in ('input', 'inout', 'output'):
                local = f'_a{n}_{re.sub(r"[^A-Za-z0-9_]", "_", r["name"])}'  # the argument, computed once
                lines.append(f'{local} = {value}')
                tensors[r['name']] = value = local
                dtype = BUFFER_TYPES[element(r['type'])]
                if r['kind'] in ('input', 'inout'):
                    lines += [f'if {value} is not None:',
                              f'    _in{n}[{r["name"]!r}] = _flat({value}, {r["name"]!r}, torch.{dtype})']
                    if not r.get('optional'):
                        nulls.append((r, value, dtype))
                if r['kind'] in ('inout', 'output'):
                    lines += [f'if {value} is not None:', f'    _out{n}.append(({value}, {r["name"]!r}))']
                if r['kind'] == 'output':
                    seeded.append((r, value, dtype))
                if r['kind'] == 'output' and r.get('optional'):  # left out; one the kernel needs is written and dropped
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
        elif stage.get('domain', 'threads') != 'threads':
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
        for r, value, dtype in nulls:  # null where the kernel never tests it: zeros, which the original's threads never read
            if r.get('per') or r.get('length') or not r.get('extent'):
                raise HostError(f'{kernel}: {r["name"]} may be null, but its length is not its extent')
            count = f'_shape{n}[{r["extent"]!r}][0] * _shape{n}[{r["extent"]!r}][1] * _shape{n}[{r["extent"]!r}][2] * {r.get("scale", 1)}'
            lines += [f'if {value} is None:',
                      f'    _in{n}[{r["name"]!r}] = torch.zeros(max(1, {count}), dtype=torch.{dtype}, device="mps")']
        if stage.get('domain', 'threads') == 'threads':  # one thread per element of the grid's shape, in blocks
            block = block_shape
            lines += [f'_d{n} = _shape{n}[{stage["grid"]!r}]',
                      f'if tuple(-(-_d{n}[_i] // {block!r}[_i]) for _i in range(3)) != tuple(_g{n}):',
                      f'    _fail("{kernel} runs ", _d{n}, " threads in blocks of {block}, the launch a grid of ", _g{n})']
        for r, value, dtype in seeded:
            if r.get('per') or r.get('length') or not r.get('extent'):
                raise HostError(f'{kernel}: the output {r["name"]} is not sized by its extent alone')
            count = f'_shape{n}[{r["extent"]!r}][0] * _shape{n}[{r["extent"]!r}][1] * _shape{n}[{r["extent"]!r}][2] * {r.get("scale", 1)}'
            lines += [f'if {value} is not None:',
                      f'    _init{n}[{r["name"]!r}] = _seed({value}, {r["name"]!r}, torch.{dtype}, {count})']
        lines += [f'_r{n} = _host({folder!r}).run(_in{n}, _shape{n}, _val{n}, omit=_omit{n}, initial=_init{n})',
                  f'for _t, _name in _out{n}:',
                  f'    _store(_t, _name, _r{n}[_name])']
        self.lines += [pad + line for line in lines if line is not None]

    def library(self, s, depth):
        """A CUB device-wide call through qpel's library package of it (frontends/library.py): its buffers the first n
        elements at its pointers, n its shape."""
        pad = '    ' * depth
        key = library_key(s)
        if key not in self.packages:
            self.lines.append(f'{pad}raise ValueError({f"no qpel package was built for {key}"!r})')
            return
        from generate_metal_host import BUFFER_TYPES
        from qpel_types import element
        package = Path(self.packages[key]['package'])
        plan = json.loads((package/'generated/pipeline.json').read_text())
        resources = {r['name']: r for r in plan['resources']}
        pointers = [name for name in LIBRARY[s['library']] if name not in ('n', 'compare')]
        for name, t in zip(pointers, s['types']):
            if name not in resources or element(resources[name]['type']) != t:
                raise HostError(f'{package.name} is not a package of {key}: its {name} is {resources.get(name, {}).get("type")}')
        if resources.get('n', {}).get('kind') != 'shape':
            raise HostError(f'{package.name} is not a package of {key}: it has no shape n')
        self.launches += 1
        n = self.launches
        folder = os.path.relpath(package/'generated', self.out.parent)
        lines = [f'_n{n} = {self.e(s["arguments"]["n"])}',
                 f'if _n{n} < 0:', f'    _fail("{s["library"]} of ", _n{n}, " items")',
                 f'if _n{n} > 0:  # CUB does nothing for none; a package\'s buffers are never empty',
                 f'    _in{n} = {{}}']
        outputs = []
        for name in pointers:
            r = resources[name]
            local = f'_a{n}_{name}'
            lines.append(f'    {local} = _span({self.e(s["arguments"][name])}, _n{n}, torch.{BUFFER_TYPES[element(r["type"])]}, {name!r})')
            if r['kind'] in ('input', 'inout'):
                lines.append(f'    _in{n}[{name!r}] = {local}')
            if r['kind'] in ('inout', 'output'):
                outputs.append((local, name))
        lines.append(f'    _r{n} = _host({folder!r}).run(_in{n}, {{"n": (_n{n}, 1, 1)}}, {{}})')
        lines += [f'    _store({local}, {name!r}, _r{n}[{name!r}])' for local, name in outputs]
        self.lines += [pad + line for line in lines]

    def helpers(self):
        """The host functions the launcher calls, as Python functions."""
        out = []
        for key, f in self.ir.get('functions', {}).items():
            if any(True for _ in _launches(f['body'])):
                raise HostError(f'{f["name"]} launches a kernel: launches inside called host functions are not in the host IR yet')
            self.lines, self.returns = [], f['returns']
            params = [_identifier(p['name']) for p in f['parameters']]
            self.lines.append(f'def _f_{key}({", ".join(params)}):')
            self.lines.append(f'    """{f["name"]} of the host function\'s source."""')
            self.parameters(f['parameters'])
            self.block(f['body'], 1)
            out.append('\n'.join(self.lines) + '\n')
        return '\n\n'.join(out)

    def parameters(self, parameters):
        for p in parameters:
            if p['kind'] == 'tensor':
                self.lines.append(f'    _tensor({_identifier(p["name"])}, {p["name"]!r})')
            elif p['kind'] == 'optional':
                self.lines.append(f'    if {_identifier(p["name"])} is not None:')
                self.lines.append(f'        _tensor({_identifier(p["name"])}, {p["name"]!r})')
            else:
                self.lines.append(f'    {_identifier(p["name"])} = _w({_identifier(p["name"])}, {p["type"]!r})')

    def function(self):
        ir = self.ir
        params = [_identifier(p['name']) for p in ir['parameters']]
        self.returns = ir.get('returns')
        self.lines = [f'def {_identifier(ir["function"])}({", ".join(params)}):',
                      f'    """{ir["function"]} ({ir["source"]}), from its host IR, on the Apple GPU."""']
        self.parameters(ir['parameters'])
        launched = sorted({s['launch'] for s in _launches(ir['body']) if s['launch'] in self.packages})
        self.lines += [f'    {self.shared_name(k)} = 49152  # CUDA\'s dynamic shared memory without an opt-in' for k in launched]
        self.block(ir['body'], 1)
        return '\n'.join(self.lines) + '\n'


def library_key(s):
    """The name a library statement's package is given by in generate's packages: the call and its element types,
    with its order for a sort ('cub::DeviceScan::InclusiveSum<i32, i64>', 'cub::DeviceMergeSort::SortPairs<i64, i32, less>')."""
    return f'{s["library"]}<{", ".join(s["types"] + ([s["compare"]] if "compare" in s else []))}>'


def _launches(body):
    for s in body:
        if 'launch' in s:
            yield s
        for key in ('then', 'else', 'body'):
            yield from _launches(s.get(key, ()))


def generate(ir, packages, out):
    """Write the PyTorch op of a host IR to `out`. packages: {kernel: {'package': folder of a built qpel package
    (program.qpel.json, generated/), 'dynamic_shared': bytes of dynamic shared memory it was built for}}."""
    out = Path(out)
    emitter = Emitter(ir, packages, out)
    helpers = emitter.helpers()
    text = PRELUDE + '\n\n' + (helpers + '\n\n' if helpers else '') + emitter.function()
    out.write_text(text)
    return out
