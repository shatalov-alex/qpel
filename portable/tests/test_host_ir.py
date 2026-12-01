"""The host IR (HOST.md, frontends/host_ir.py): gsplat's launcher of its forward rasterizer
(launch_rasterize_to_pixels_3dgs_fwd_kernel in RasterizeToPixels3DGSSerialBatchFwd.cu, unmodified) read from clang's
AST, and the PyTorch op generated from it running qpel's package of the rasterizer on the Apple GPU: the same pixels,
bit for bit, as the package's own Metal host given the plan's shapes and values by hand."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE/'tests'))
from qpel_test_support import unavailable  # noqa: E402

SOURCE = 'gsplat/gsplat/cuda/csrc/RasterizeToPixels3DGSSerialBatchFwd.cu'
LAUNCHER = 'launch_rasterize_to_pixels_3dgs_fwd_kernel'
KERNEL = 'rasterize_to_pixels_3dgs_fwd_kernel_3_16_256'
DYNAMIC_SHARED = 256 * (4 + 12 + 12)  # gsplat's host: CTA_SIZE * (sizeof(int32_t) + 2 * sizeof(vec3))


def launches(body):
    for s in body:
        if 'launch' in s:
            yield s
        for key in ('then', 'else'):
            yield from launches(s.get(key, ()))


def read_launcher():
    from frontends import corpus, host_ir
    entry = next(e for e in corpus.entries() if e['source'] == SOURCE)
    root = corpus.CORPUS
    return host_ir.read(root/SOURCE, LAUNCHER, [root/i for i in entry['include']], corpus.build_defines(entry))


def load(path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Semantics(unittest.TestCase):
    """The generated Python computes as C++ does: wrap-around, truncating division, checks."""

    def test_integers(self):
        from frontends import host_ir
        ir = {'function': 'f', 'source': 'f.cu', 'parameters': [{'name': 'a', 'kind': 'scalar', 'type': 'i32'},
                                                                {'name': 'b', 'kind': 'scalar', 'type': 'u32'}],
              'body': [{'let': 'q', 'type': 'i32', 'value': ['binary', '/', ['name', 'a'], ['int', 2, 'i32'], 'i32']},
                       {'let': 'r', 'type': 'i32', 'value': ['binary', '%', ['name', 'a'], ['int', 2, 'i32'], 'i32']},
                       {'let': 'w', 'type': 'u32', 'value': ['binary', '-', ['name', 'b'], ['int', 1, 'u32'], 'u32']},
                       {'check': ['binary', '!=', ['name', 'a'], ['int', 0, 'i32'], 'bool'], 'message': ['a is ', ['name', 'a']]},
                       {'error': ['q=', ['name', 'q'], ' r=', ['name', 'r'], ' w=', ['name', 'w']]}]}
        with tempfile.TemporaryDirectory() as work:
            try:
                import torch  # noqa: F401  (the generated module imports it)
            except ImportError:
                unavailable(self, 'gpu', 'PyTorch required')
            module = load(host_ir.generate(ir, {}, Path(work)/'op.py'), 'semantics_op')
            with self.assertRaisesRegex(ValueError, r'^q=-3 r=-1 w=4294967295$'):
                module.f(-7, 0)
            with self.assertRaisesRegex(ValueError, '^a is 0$'):
                module.f(0, 0)


    def test_lazy_messages_and_null_tests(self):
        """A check's message is computed only when it fails; a pointer tested as a bool is a null test."""
        from frontends import host_ir
        ir = {'function': 'g', 'source': 'g.cu', 'parameters': [{'name': 'o', 'kind': 'optional', 'type': 'tensor'},
                                                                {'name': 'a', 'kind': 'scalar', 'type': 'i32'}],
              'body': [{'check': ['bool', True], 'message': ['n=', ['size', 'o', ['int', 0, 'i64']]]},
                       {'let': 's', 'type': 'i32', 'value': ['binary', '<<', ['name', 'a'], ['int', 31, 'i32'], 'i32']},
                       {'let': 'c', 'type': 'i32', 'value': ['cond', ['binary', '&&', ['nonnull', ['name', 'o']],
                                                                     ['bool', True], 'bool'], ['int', 1, 'i32'], ['int', 2, 'i32']]},
                       {'error': ['s=', ['name', 's'], ' c=', ['name', 'c']]}]}
        with tempfile.TemporaryDirectory() as work:
            try:
                import torch  # noqa: F401
            except ImportError:
                unavailable(self, 'gpu', 'PyTorch required')
            module = load(host_ir.generate(ir, {}, Path(work)/'op.py'), 'lazy_op')
            with self.assertRaisesRegex(ValueError, r'^s=-2147483648 c=2$'):
                module.g(None, 1)

    def test_helpers_loops_and_conversions(self):
        """A called host function returning a tuple, std::tie's conversions, a compound assignment into a narrower
        type, a loop variable's wrap, a return inside a loop, and names the generated Python uses itself."""
        from frontends import host_ir
        ir = {'function': 'h', 'source': 'h.cu', 'parameters': [{'name': 'n', 'kind': 'scalar', 'type': 'i64'},
                                                                {'name': 'max', 'kind': 'scalar', 'type': 'i32'}],
              'functions': {'pair_0': {'name': 'pair', 'parameters': [{'name': 'a', 'kind': 'scalar', 'type': 'u64'}],
                                       'returns': ['u64', 'u64'],
                                       'body': [{'return': ['tuple', ['name', 'a'],
                                                            ['binary', '-', ['name', 'a'], ['int', 1, 'u64'], 'u64']]}]}},
              'body': [{'let': '_t', 'type': 'i64', 'value': None},
                       {'let': 'b', 'type': 'i64', 'value': None},
                       {'unpack': ['_t', 'b'], 'types': ['i64', 'i64'], 'value': ['call', 'pair_0', [['cast', 'u64', ['name', 'n']]]]},
                       {'let': 'c', 'type': 'u8', 'value': ['int', 250, 'u8']},
                       {'set': 'c', 'value': ['cast', 'u8', ['binary', '+', ['cast', 'i32', ['name', 'c']], ['int', 10, 'i32'], 'i32']]},
                       {'for': 'i', 'type': 'i8', 'begin': ['int', 126, 'i64'], 'end': ['int', 129, 'i64'],
                        'body': [{'if': ['binary', '<', ['name', 'i'], ['int', 0, 'i8'], 'bool'],
                                  'then': [{'error': ['t=', ['name', '_t'], ' b=', ['name', 'b'], ' c=', ['name', 'c'],
                                                      ' i=', ['name', 'i'], ' max=', ['name', 'max']]}], 'else': []},
                                 {'if': ['binary', '==', ['name', 'max'], ['int', 1, 'i32'], 'bool'],
                                  'then': [{'return': None}], 'else': []}]},
                       {'error': ['after the loop']}]}
        with tempfile.TemporaryDirectory() as work:
            try:
                import torch  # noqa: F401
            except ImportError:
                unavailable(self, 'gpu', 'PyTorch required')
            module = load(host_ir.generate(ir, {}, Path(work)/'op.py'), 'helpers_op')
            with self.assertRaisesRegex(ValueError, r'^t=0 b=-1 c=4 i=-128 max=7$'):
                module.h(0, 7)  # 0 - 1 in u64, then i64: -1; 250 + 10 in u8: 4; i8 126, 127, then -128
            self.assertIsNone(module.h(0, 1))  # the return leaves the function from inside the loop

    def test_continue_and_break(self):
        from frontends import host_ir
        i = ['name', 'i']
        ir = {'function': 'c', 'source': 'c.cu', 'parameters': [],
              'body': [{'let': 'seen', 'type': 'i32', 'value': ['int', 0, 'i32']},
                       {'for': 'i', 'type': 'i32', 'begin': ['int', 0, 'i64'], 'end': ['int', 9, 'i64'],
                        'body': [{'if': ['binary', '==', i, ['int', 1, 'i32'], 'bool'], 'then': [{'continue': None}], 'else': []},
                                 {'if': ['binary', '==', i, ['int', 4, 'i32'], 'bool'], 'then': [{'break': None}], 'else': []},
                                 {'set': 'seen', 'value': ['binary', '+', ['binary', '*', ['name', 'seen'], ['int', 10, 'i32'], 'i32'],
                                                            i, 'i32']}]},
                       {'error': ['seen=', ['name', 'seen']]}]}
        with tempfile.TemporaryDirectory() as work:
            try:
                import torch  # noqa: F401
            except ImportError:
                unavailable(self, 'gpu', 'PyTorch required')
            module = load(host_ir.generate(ir, {}, Path(work)/'op.py'), 'loop_op')
            with self.assertRaisesRegex(ValueError, '^seen=23$'):  # 0, (1 skipped), 2, 3, then the break at 4
                module.c()

    def test_memory(self):
        """Pointers as views to the end of their allocation, host memory and vectors as lists: C++'s out-of-bounds
        reads and writes raise."""
        from frontends import host_ir
        with tempfile.TemporaryDirectory() as work:
            try:
                import torch
            except ImportError:
                unavailable(self, 'gpu', 'PyTorch required')
            m = load(host_ir.generate({'function': 'f', 'source': 'f.cu', 'parameters': [], 'body': []}, {},
                                      Path(work)/'op.py'), 'memory_op')
            t = torch.arange(6, dtype=torch.int64)
            end = m._offset(t, 6, torch.int64)  # one past the end
            self.assertEqual(end.numel(), 0)
            self.assertEqual(m._offset(end, -2, torch.int64).tolist(), [4, 5])
            self.assertEqual(m._offset(t[1:3], 1, torch.int64).tolist(), [2, 3, 4, 5])  # the rest of the allocation
            for bad in (7, -1):
                with self.assertRaisesRegex(IndexError, 'outside its allocation'):
                    m._offset(t, bad, torch.int64)
            for p, message in ((None, 'a null pointer'), ([0], 'host memory')):
                with self.assertRaisesRegex(ValueError, message):
                    m._offset(p, 1, torch.int64)
            with self.assertRaisesRegex(ValueError, 'in torch.int32 elements on a torch.int64'):
                m._offset(t, 1, torch.int32)
            self.assertEqual(m._to_host(m._offset(t, 5, torch.int64), 8, torch.int64), [5])
            self.assertEqual(m._to_host(t, 8, torch.int32), [0, 0])
            with self.assertRaisesRegex(IndexError, 'reads 16 bytes of 8'):
                m._to_host(m._offset(t, 5, torch.int64), 16, torch.int64)
            v = m._vector(2, 0)
            m._put(v, 1, 9)
            self.assertEqual(v, [0, 9])
            for i in (2, -1):
                with self.assertRaisesRegex(IndexError, 'of 2'):
                    m._at(v, i)
            with self.assertRaisesRegex(ValueError, 'indexes device memory'):
                m._at(t, 0)
            with self.assertRaisesRegex(IndexError, 'to element 1'):
                m._put_all(v, 1, [1, 2])
            with self.assertRaisesRegex(ValueError, 'not a whole number'):
                m._alloc(6, torch.int64, 'host')
            self.assertEqual(m._alloc(16, torch.int64, 'host'), [0, 0])
            with self.assertRaisesRegex(IndexError, 'has 6 elements, the library call takes 7'):
                m._span(t, 7, torch.int64, 'keys')
            with self.assertRaisesRegex(ValueError, 'a tensor of shape'):
                m._new('empty', [-1], t, None)
            self.assertEqual(m._new('zeros', [2], t, torch.int32).dtype, torch.int32)
            with self.assertRaisesRegex(ValueError, 'non-contiguous'):
                m._to_host(t.view(2, 3).t(), 8, torch.int64)
            if torch.backends.mps.is_available():  # an output's starting values: the memory, zeros past its end
                d = t.to('mps')
                self.assertEqual(m._seed(d, 'o', torch.int64, 8).tolist(), [0, 1, 2, 3, 4, 5, 0, 0])
                self.assertEqual(m._seed(m._offset(d, 4, torch.int64), 'o', torch.int64, 1).tolist(), [4])


REFUSED = r"""
#include <cuda_runtime.h>
#include <vector>
namespace at { struct TensorOptions {};
               struct Tensor { template <class T> T* data_ptr() const; TensorOptions options() const; };
               Tensor zeros_like(const Tensor&, TensorOptions = {}); }
void vector_copy(int n) { std::vector<long> a(n, 0); std::vector<long> b(a); }
int pick(int i) { return i; }
void index_call(int n) { std::vector<long> v(n, 0); v[pick(0)] += 1; }
struct S { int a; };
void alloc_struct(int n) { S* p = nullptr; (void)cudaMallocAsync(&p, 8, 0); }
void pointer_order(at::Tensor x, at::Tensor y) { bool b = x.data_ptr<float>() < y.data_ptr<float>(); }
void null_compare(at::Tensor x) { bool a = x.data_ptr<float>() != nullptr; bool b = nullptr == x.data_ptr<float>(); }
void like_other(at::Tensor a, at::Tensor b) { at::Tensor c = at::zeros_like(a, b.options()); }
__global__ void k(float* x) {}
void pointer_arithmetic(at::Tensor x, int n) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>() + n); }
void pointer_difference(at::Tensor x, at::Tensor y) { long d = x.data_ptr<float>() - y.data_ptr<float>(); }
void copy_to_device(at::Tensor x, at::Tensor y) { (void)cudaMemcpyAsync(x.data_ptr<float>(), y.data_ptr<float>(), 8, cudaMemcpyHostToDevice, 0); }
void loop_do(int n) { do { n -= 1; } while (n > 0); }
void launch_do(at::Tensor x) { do { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); } while (false); }
namespace cub { struct DeviceMergeSort { template <typename... A> static cudaError_t SortPairs(A...);
                                         template <typename... A> static cudaError_t StableSortPairs(A...); };
                struct DeviceScan { template <typename... A> static cudaError_t InclusiveSum(A...);
                                    template <typename... A> static cudaError_t ExclusiveSum(A...); }; }
namespace cuda { namespace std { template <class T> struct less {}; template <class T> struct greater {}; } }
#define WRAPPED(f, ...) do { size_t bytes = 0; void* temp = nullptr; (void)f(temp, bytes, __VA_ARGS__, (cudaStream_t)0); \
    (void)cudaMallocAsync(&temp, bytes, 0); (void)f(temp, bytes, __VA_ARGS__, (cudaStream_t)0); (void)cudaFreeAsync(temp, 0); } while (false)
void sort_greater(at::Tensor k, at::Tensor v, long n) {
    WRAPPED(cub::DeviceMergeSort::SortPairs, k.data_ptr<long long>(), v.data_ptr<int>(), n, ::cuda::std::greater<long long>{});
}
void sort_less(at::Tensor k, at::Tensor v, long n) {
    WRAPPED(cub::DeviceMergeSort::SortPairs, k.data_ptr<long long>(), v.data_ptr<int>(), n, ::cuda::std::less<long long>{});
}
void stable_sort(at::Tensor k, at::Tensor v, long n) {
    WRAPPED(cub::DeviceMergeSort::StableSortPairs, k.data_ptr<long long>(), v.data_ptr<int>(), n, ::cuda::std::less<long long>{});
}
void exclusive_scan(at::Tensor a, at::Tensor b, long n) { WRAPPED(cub::DeviceScan::ExclusiveSum, a.data_ptr<int>(), b.data_ptr<long long>(), n); }
void scan_resized(at::Tensor a, at::Tensor b, long n) {
    do { size_t bytes = 0; void* temp = nullptr; (void)cub::DeviceScan::InclusiveSum(temp, bytes, a.data_ptr<int>(), b.data_ptr<long long>(), n, (cudaStream_t)0);
         (void)cudaMallocAsync(&temp, bytes, 0);
         (void)cub::DeviceScan::InclusiveSum(temp, bytes, a.data_ptr<int>(), b.data_ptr<long long>(), n - 1, (cudaStream_t)0); } while (false);
}
void void_memset(at::Tensor x) { (void)cudaMemsetAsync(x.data_ptr<float>(), 0, 4, 0); }
void opt_in_success(at::Tensor x) {
    if (cudaFuncSetAttribute(k, cudaFuncAttributeMaxDynamicSharedMemorySize, 4) == cudaSuccess) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); }
}
void opt_in_guarding_launch(at::Tensor x) {
    if (cudaFuncSetAttribute(k, cudaFuncAttributeMaxDynamicSharedMemorySize, 4) != cudaSuccess) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); }
}
void if_init(int n) { if (int m = n; m > 0) {} }
void null_test(at::Tensor x) { if (static_cast<bool>(x.data_ptr<float>())) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); } }
void lambda_return(at::Tensor x, int n) {
    [&] { if (n == 0) { return; } k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); }();
    k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>());
}
void lambda_arguments(at::Tensor x, int n) { [&](int m) { k<<<dim3(m), dim3(1)>>>(x.data_ptr<float>()); }(n); }
void done() {}
void return_void_call() { return done(); }
void unsigned_storage(at::Tensor x) { k<<<dim3(1), dim3(1)>>>(reinterpret_cast<float*>(x.data_ptr<unsigned int>())); }
extern "C" void __assert_fail(const char*, const char*, unsigned int, const char*);
#define glibc_assert(e) (static_cast<bool>(e) ? void(0) : __assert_fail(#e, __FILE__, __LINE__, __func__))
void glibc_style(int n) { glibc_assert(n > 0); }
"""


@unittest.skipUnless(shutil.which('clang'), 'clang required')
class Refused(unittest.TestCase):
    """Constructs the host IR does not carry raise HostError, never vanish from the IR."""

    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory(prefix='qpel-host-ir-')
        cls.source = Path(cls.work.name)/'launchers.cu'
        cls.source.write_text(REFUSED)

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def test_refused(self):
        from frontends import host_ir
        for function, message in (('pointer_difference', '- of pointers'), ('void_memset', r'\(void\) of CallExpr cudaMemsetAsync'),
                                  ('copy_to_device', 'cudaMemcpyHostToDevice: only copies to the host'), ('loop_do', 'a do loop'),
                                  ('launch_do', "CUDAKernelCallExpr in a do block"), ('vector_copy', 'a vector built from'),
                                  ('index_call', 'called twice'), ('alloc_struct', 'cudaMallocAsync of S elements'),
                                  ('pointer_order', '< of pointers'),
                                  ('sort_greater', 'only by less of its keys'), ('scan_resized', 'sized with other arguments'),
                                  ('opt_in_success', '!= cudaSuccess'), ('opt_in_guarding_launch', 'guarding more than an error'),
                                  ('if_init', 'initializer'), ('lambda_return', 'return inside an inlined lambda'),
                                  ('lambda_arguments', 'lambda (with parameters|called with arguments)')):
            with self.subTest(function), self.assertRaisesRegex(host_ir.HostError, message):
                host_ir.read(self.source, function, [], [])

    def test_accepted(self):
        from frontends import host_ir
        self.assertEqual(host_ir.read(self.source, 'return_void_call', [], [])['body'],
                         [{'do': ['call', 'done_0', []]}, {'return': None}])
        launch = host_ir.read(self.source, 'unsigned_storage', [], [])['body'][0]
        self.assertEqual(launch['arguments'], [['data', 'x', 'unsigned int']])
        launch = host_ir.read(self.source, 'pointer_arithmetic', [], [])['body'][0]
        self.assertEqual(launch['arguments'], [['offset', ['data', 'x', 'float'], ['cast', 'i64', ['name', 'n']], 'float']])
        stage = host_ir.read(self.source, 'sort_less', [], [])['body'][0]
        self.assertEqual((stage['library'], stage['types'], stage['compare'], host_ir.library_key(stage)),
                         ('cub::DeviceMergeSort::SortPairs', ['i64', 'i32'], 'less', 'cub::DeviceMergeSort::SortPairs<i64, i32, less>'))
        for function, key in (('stable_sort', 'cub::DeviceMergeSort::StableSortPairs<i64, i32, less>'),
                              ('exclusive_scan', 'cub::DeviceScan::ExclusiveSum<i32, i64>')):
            self.assertEqual(host_ir.library_key(host_ir.read(self.source, function, [], [])['body'][0]), key)
        tests = [s['value'] for s in host_ir.read(self.source, 'null_compare', [], [])['body']]
        self.assertEqual(tests, [['nonnull', ['data', 'x', 'float']], ['unary', '!', ['nonnull', ['data', 'x', 'float']], 'bool']])
        self.assertEqual(host_ir.read(self.source, 'like_other', [], [])['body'][0]['value'], ['new', 'zeros', None, 'a', ['of', 'b']])
        check = host_ir.read(self.source, 'glibc_style', [], [])['body'][0]
        self.assertEqual(check['message'], ['Assertion failed: n > 0'])
        self.assertEqual(check['check'][:2], ['cast', 'bool'])

    def test_a_pointer_as_bool_is_a_null_test(self):
        from frontends import host_ir
        ir = host_ir.read(self.source, 'null_test', [], [])
        self.assertEqual(ir['body'][0]['if'], ['nonnull', ['data', 'x', 'float']])


@unittest.skipUnless(shutil.which('clang'), 'clang required')
class Read(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = read_launcher()

    def test_parameters(self):
        kinds = {p['name']: p['kind'] for p in self.ir['parameters']}
        self.assertEqual(kinds['backgrounds'], 'optional')
        self.assertEqual(kinds['tile_size'], 'scalar')
        self.assertEqual(kinds['renders'], 'tensor')

    def test_every_instantiation_is_a_launch(self):
        found = list(launches(self.ir['body']))
        self.assertEqual(len(found), 46)  # gsplat's 23 channel counts, tile sizes 16 and 4
        one = next(s for s in found if s['launch'] == KERNEL)
        self.assertEqual(len(one['arguments']), 20)
        self.assertEqual(one['grid'], ['name', 'grid'])

    def test_no_local_paths(self):
        self.assertNotIn(str(Path.home()), json.dumps(self.ir))


@unittest.skipUnless(shutil.which('clang++'), 'clang++ required')
class AppleGPU(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import torch
            if not torch.backends.mps.is_available():
                raise unittest.SkipTest('no Apple GPU (PyTorch MPS)')
        except ImportError:
            raise unittest.SkipTest('PyTorch required for the Apple GPU tests')
        from differential import matrix
        from frontends import host_ir
        cls.work = tempfile.TemporaryDirectory(prefix='qpel-host-ir-')
        work = Path(cls.work.name)
        source = next(s for s in matrix.sources() if s[0] == 'gsplat_rasterize_fwd' and s[1].suffix == '.cu')
        name, path, dialect, plan, include, grids, options = source
        (work/'raster').mkdir()
        cls.built = matrix.Prepared(name, path, dialect, plan, include, options, work/'raster')
        package = cls.built.generated.parent
        cls.op = load(host_ir.generate(read_launcher(), {KERNEL: {'package': package, 'dynamic_shared': DYNAMIC_SHARED}},
                                       work/'ops.py'), 'gsplat_host_ops')
        cls.host = matrix.load_host(cls.built.generated)

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def tensors(self, case, channels=3):
        """gsplat's tensors for a case: [I, N, 2] means, [I, th, tw] offsets, [I, H, W, 3] renders, ..."""
        import numpy as np
        import torch
        v, s = case.values, case.shapes
        images, n = v['I'], v['N']
        tw, th, _ = s['tiles']
        width, height = v['image_width'], v['image_height']

        def t(name, shape, dtype):
            count = int(np.prod(shape)) * torch.tensor([], dtype=dtype).element_size()  # the plan's buffers may be padded
            data = np.ascontiguousarray(case.inputs[name]).view(np.uint8)[:count]
            if count == 0:
                return torch.empty(shape, dtype=dtype, device='mps')
            return torch.from_numpy(data.copy()).view(dtype).reshape(shape).to('mps')
        inputs = {'means2d': t('means2d', (images, n, 2), torch.float32), 'conics': t('conics', (images, n, 3), torch.float32),
                  'colors': t('colors', (images, n, channels), torch.float32),
                  'opacities': t('opacities', (images, n), torch.float32),
                  'backgrounds': t('backgrounds', (images, channels), torch.float32) if 'backgrounds' in case.inputs else None,
                  'masks': t('masks', (images, th, tw), torch.bool) if 'masks' in case.inputs else None,
                  'image_width': width, 'image_height': height, 'tile_size': 16,
                  'isect_offsets': t('isect_offsets', (images, th, tw), torch.int64),
                  'flatten_ids': t('flatten_ids', (v['n_isects'],), torch.int32),
                  'renders': torch.zeros((images, height, width, channels), dtype=torch.float32, device='mps'),
                  'alphas': torch.zeros((images, height, width, 1), dtype=torch.float32, device='mps'),
                  'last_ids': torch.zeros((images, height, width), dtype=torch.int32, device='mps')}
        return inputs

    def test_the_op_is_the_package(self):
        """Every case of the rasterizer's matrix: the op's pixels are the package's, bit for bit."""
        import numpy as np
        from differential import metal
        for case in self.built.cases():
            with self.subTest(case.label):
                args = self.tensors(case)
                self.op.launch_rasterize_to_pixels_3dgs_fwd_kernel(**args)
                want = metal.run_generated(self.host, self.built.plan, case)
                for got, name in ((args['renders'], 'render_colors'), (args['alphas'], 'render_alphas'), (args['last_ids'], 'last_ids')):
                    w = np.asarray(want[name]).reshape(-1).view(np.uint8)
                    g = got.cpu().numpy().reshape(-1).view(np.uint8)
                    np.testing.assert_array_equal(g, w[:len(g)])

    def test_the_launchers_checks(self):
        case = self.built.cases()[1]
        with self.assertRaisesRegex(ValueError, 'Unsupported tile_size 8'):
            self.op.launch_rasterize_to_pixels_3dgs_fwd_kernel(**dict(self.tensors(case), tile_size=8))
        with self.assertRaisesRegex(ValueError, 'no qpel package was built for rasterize_to_pixels_3dgs_fwd_kernel_4_16_256'):
            args = self.tensors(case)
            import torch
            args['colors'] = torch.cat([args['colors'], args['colors'][..., :1]], -1)
            self.op.launch_rasterize_to_pixels_3dgs_fwd_kernel(**args)
        with self.assertRaisesRegex(ValueError, 'conics holds torch.int32, the launcher reads it as torch.float32'):
            args = self.tensors(case)
            args['conics'] = args['conics'].view(torch.int32)
            self.op.launch_rasterize_to_pixels_3dgs_fwd_kernel(**args)
        with self.assertRaisesRegex(ValueError, 'Unsupported number of color channels: 7'):
            args = self.tensors(case)
            args['colors'] = args['colors'].repeat(1, 1, 3)[..., :7].contiguous()
            self.op.launch_rasterize_to_pixels_3dgs_fwd_kernel(**args)


INTERSECT = 'gsplat/gsplat/cuda/csrc/IntersectTile.cu'


def intersect_plan():
    """gsplat's tile intersection kernel alone, as launch_intersect_tile_kernels launches it: the counting pass's
    plan (corpus/gsplat/plans/intersect_tile_count) without its scan, the intersections' ids outputs sized by their
    own shape."""
    plan = json.loads((HERE/'corpus/gsplat/plans/intersect_tile_count.plan.json').read_text())
    renamed = {'unused_isect_ids': 'isect_ids', 'unused_flatten_ids': 'flatten_ids'}
    resources = []
    for r in plan['resources']:
        if r['name'] == 'cumsum':
            continue
        r = dict(r, name=renamed.get(r['name'], r['name']))
        if r['name'] in ('isect_ids', 'flatten_ids'):
            r.update(kind='output', extent='isects')
        resources.append(r)
    resources.append({'name': 'isects', 'kind': 'shape', 'type': 'shape3', 'extent': None})
    stage = dict(plan['stages'][0], bindings=[dict(b, resource=renamed.get(b['resource'], b['resource']))
                                              for b in plan['stages'][0]['bindings']])
    return dict(plan, module='gsplat_intersect_tile', resources=resources, stages=[stage])


def bits_for_count(n):
    return 0 if n <= 1 else (n - 1).bit_length()


def read_intersect():
    from frontends import corpus, host_ir
    entry = next(e for e in corpus.entries() if e['source'] == INTERSECT)
    return host_ir.read(corpus.CORPUS/INTERSECT, 'launch_intersect_tile_kernels', [corpus.CORPUS/i for i in entry['include']],
                        corpus.build_defines(entry))


@unittest.skipUnless(shutil.which('clang'), 'clang required')
class IntersectRead(unittest.TestCase):
    def test_read(self):
        ir = read_intersect()
        self.assertEqual(sorted(f['name'] for f in ir['functions'].values()),
                         ['aligned_chunk', 'bits_for_count', 'ceil_div', 'chunk', 'device_count'])
        loop = next(s for s in ir['body'] if 'for' in s)
        self.assertEqual(len(list(launches(loop['body']))), 1)
        self.assertTrue(any(s.get('message') == ['Assertion failed: image_n_bits + tile_n_bits <= 32'] for s in ir['body']))
        self.assertNotIn(str(Path.home()), json.dumps(ir))


@unittest.skipUnless(shutil.which('clang++'), 'clang++ required')
class IntersectLauncher(unittest.TestCase):
    """gsplat's launch_intersect_tile_kernels (IntersectTile.cu, unmodified): its helpers (chunk, bits_for_count,
    ceil_div), its loop over devices, its type dispatch, its early return and its assert, read into the host IR; the
    op running gsplat's two passes (counting, then the intersections' ids) gives the package's outputs, bit for bit,
    as the package run with the values the launcher computes."""

    @classmethod
    def setUpClass(cls):
        try:
            import torch
            if not torch.backends.mps.is_available():
                raise unittest.SkipTest('no Apple GPU (PyTorch MPS)')
        except ImportError:
            raise unittest.SkipTest('PyTorch required for the Apple GPU tests')
        from differential import matrix
        from frontends import corpus, host_ir
        from frontends.c_import import import_source
        from qpel import compile_program
        from qpel_ir import Lowering, validate
        cls.work = tempfile.TemporaryDirectory(prefix='qpel-host-ir-intersect-')
        work = Path(cls.work.name)
        entry = next(e for e in corpus.entries() if e['source'] == INTERSECT)
        include = [corpus.CORPUS/i for i in entry['include']]
        program, _ = import_source(corpus.CORPUS/INTERSECT, plan=intersect_plan(), include=include,
                                   defines=corpus.build_defines(entry), kernels=['intersect_tile_kernel'])
        validate(program)
        (work/'p.json').write_text(json.dumps(program))
        compile_program(work/'p.json', work/'build')
        cls.plan = Lowering(program).plan()
        cls.host = matrix.load_host(work/'build/package/generated')
        cls.ir = read_intersect()
        cls.op = load(host_ir.generate(cls.ir, {'intersect_tile_kernel': {'package': work/'build/package'}}, work/'ops.py'),
                      'gsplat_intersect_ops')

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def by_hand(self, data, images, n, tw, th, cum=None):
        """The package run with what the launcher computes: one device, so one chunk of every gaussian."""
        from differential import metal
        from differential.simulate import Case
        n_tiles = tw * th
        values = {'offset': 0, 'packed': 0, 'I': images, 'N': n, 'nnz': 0, 'tile_size': 16, 'tile_width': tw,
                  'tile_height': th, 'tile_n_bits': bits_for_count(n_tiles), 'image_n_bits': bits_for_count(images),
                  'key_start': 0, 'key_end': images * n_tiles}
        inputs = {k: data[k] for k in ('means2d', 'radii', 'depths', 'conics', 'opacities', 'image_ids', 'gaussian_ids')}
        total = 1
        omit = ['tile_mask']
        if cum is None:
            omit += ['cum_tiles_per_gauss', 'isect_ids', 'flatten_ids']
        else:
            inputs['cum_tiles_per_gauss'] = cum
            total = int(cum[-1])
            omit += ['tiles_per_gauss']
        case = Case({'gaussians': (images * n, 1, 1), 'tiles': (images * n_tiles, 1, 1), 'isects': (max(total, 1), 1, 1)},
                    inputs, values, omit=omit)
        optional = {r['name'] for r in self.plan['resources'] if r.get('optional')}
        case.omit &= optional
        return metal.run_generated(self.host, self.plan, case)

    def test_both_passes(self):
        import numpy as np
        import torch
        from test_gsplat_intersect import scene, scenes
        for seed, (label, images, width, height, n, masked, away) in enumerate(scenes()):
            if masked:
                continue  # the launcher passes no tile mask
            with self.subTest(label):
                _, data, settings, _ = scene(seed, images, width, height, n, False, away)
                tw, th = settings['tile_width'], settings['tile_height']

                def mps(name, shape, dtype):
                    return torch.from_numpy(np.ascontiguousarray(data[name]).copy()).view(dtype).reshape(shape).to('mps')
                args = dict(means2d=mps('means2d', (images, n, 2), torch.float32), radii=mps('radii', (images, n, 2), torch.int32),
                            depths=mps('depths', (images, n), torch.float32), conics=mps('conics', (images, n, 3), torch.float32),
                            opacities=mps('opacities', (images, n), torch.float32), image_ids=None, gaussian_ids=None,
                            I=images, tile_size=16, tile_width=tw, tile_height=th, cum_tiles_per_gauss=None)
                tiles = torch.zeros((images, n), dtype=torch.int32, device='mps')
                self.op.launch_intersect_tile_kernels(**args, tiles_per_gauss=tiles, isect_ids=None, flatten_ids=None)
                want = self.by_hand(data, images, n, tw, th)
                np.testing.assert_array_equal(tiles.cpu().numpy().reshape(-1), want['tiles_per_gauss'].view(np.int32)[:images * n])
                cum = np.cumsum(tiles.cpu().numpy().reshape(-1).astype(np.int64))
                total = int(cum[-1])
                if not total:
                    continue
                # three elements more than the kernel writes: they keep their values, as in CUDA
                isect_ids = torch.full((total + 3,), -7, dtype=torch.int64, device='mps')
                flatten_ids = torch.full((total + 3,), -7, dtype=torch.int32, device='mps')
                self.op.launch_intersect_tile_kernels(**dict(args, cum_tiles_per_gauss=torch.from_numpy(cum).to('mps')),
                                                      tiles_per_gauss=None, isect_ids=isect_ids, flatten_ids=flatten_ids)
                want = self.by_hand(data, images, n, tw, th, cum)
                np.testing.assert_array_equal(isect_ids.cpu().numpy()[:total], want['isect_ids'].view(np.int64)[:total])
                np.testing.assert_array_equal(flatten_ids.cpu().numpy()[:total], want['flatten_ids'].view(np.int32)[:total])
                self.assertEqual(isect_ids[total:].tolist() + flatten_ids[total:].tolist(), [-7] * 6)

    def test_nothing_to_do_returns(self):
        """No gaussians: the launcher returns before its launch, which would refuse the float radii."""
        import torch
        empty = torch.empty((1, 0, 2), dtype=torch.float32, device='mps')
        self.op.launch_intersect_tile_kernels(empty, torch.empty((1, 0, 2), dtype=torch.float32, device='mps'),
                                              torch.empty((1, 0), dtype=torch.float32, device='mps'), None, None, None, None,
                                              1, 16, 2, 2, None, None, None, None)

    def test_the_assert(self):
        import torch
        z = torch.zeros((1, 1, 2), dtype=torch.float32, device='mps')
        with self.assertRaisesRegex(ValueError, r'Assertion failed: image_n_bits \+ tile_n_bits <= 32'):
            self.op.launch_intersect_tile_kernels(z, torch.zeros((1, 1, 2), dtype=torch.int32, device='mps'),
                                                  torch.zeros((1, 1), dtype=torch.float32, device='mps'), None, None, None, None,
                                                  1 << 20, 16, 1 << 7, 1 << 7, None, None, None, None)


PIPELINE = 'intersect_tile_kernels_privateuseone'


def add_counts_plan():
    """gsplat's add_counts_kernel: a device's counts added into tiles_per_gauss, one thread per gaussian."""
    return {'schema': 2, 'module': 'gsplat_add_counts',
            'resources': [{'name': 'gaussians', 'kind': 'shape', 'type': 'shape3', 'extent': None},
                          {'name': 'local_counts', 'kind': 'input', 'type': 'buffer<i32, read>', 'extent': 'gaussians'},
                          {'name': 'tiles_per_gauss', 'kind': 'inout', 'type': 'buffer<i32, atomic>', 'extent': 'gaussians'}],
            'stages': [{'kernel': 'add_counts_kernel', 'grid': 'gaussians', 'blockSize': 256, 'completionBarrier': True,
                        'bindings': [{'parameter': 'count', 'resource': 'gaussians'},
                                     {'parameter': 'local_counts', 'resource': 'local_counts'},
                                     {'parameter': 'tiles_per_gauss', 'resource': 'tiles_per_gauss'}]}]}


def read_pipeline():
    from frontends import corpus, host_ir
    entry = next(e for e in corpus.entries() if e['source'] == INTERSECT)
    return host_ir.read(corpus.CORPUS/INTERSECT, PIPELINE, [corpus.CORPUS/i for i in entry['include']],
                        corpus.build_defines(entry))


def walk(body):
    for s in body:
        yield s
        for key in ('then', 'else', 'body'):
            yield from walk(s.get(key, ()))


@unittest.skipUnless(shutil.which('clang'), 'clang required')
class PipelineRead(unittest.TestCase):
    def test_read(self):
        ir = read_pipeline()
        self.assertEqual(ir['returns'], ['tensor', 'tensor', 'tensor'])
        statements = list(walk(ir['body']))
        self.assertEqual([s['launch'] for s in statements if 'launch' in s],
                         ['intersect_tile_kernel', 'add_counts_kernel', 'intersect_tile_kernel'])
        self.assertEqual([(s['library'], s['types']) for s in statements if 'library' in s],
                         [('cub::DeviceScan::InclusiveSum', ['i32', 'i64']), ('cub::DeviceMergeSort::SortPairs', ['i64', 'i32'])])
        self.assertEqual([(s['memory'], s['element']) for s in statements if 'alloc' in s],
                         [('host', 'int64_t'), ('device', 'int'), ('device', 'long long')])
        self.assertEqual(sum('copy' in s for s in statements), 1)
        self.assertEqual(sum('continue' in s for s in statements), 1)
        self.assertNotIn(str(Path.home()), json.dumps(ir))


@unittest.skipUnless(shutil.which('clang++'), 'clang++ required')
class IntersectPipeline(unittest.TestCase):
    """gsplat's intersect_tile_kernels_privateuseone (IntersectTile.cu, unmodified): tensors allocated between launches,
    device memory from cudaMallocAsync in vectors, CUB's scan and merge sort as qpel's library packages, the total copied
    back to the host and the second pass sized by it. Its outputs are the counting pass's counts and the emitting pass's
    ids, bit for bit as the packages run by hand, sorted by key (stably) when asked."""

    by_hand = IntersectLauncher.by_hand

    @classmethod
    def setUpClass(cls):
        try:
            import torch
            if not torch.backends.mps.is_available():
                raise unittest.SkipTest('no Apple GPU (PyTorch MPS)')
        except ImportError:
            raise unittest.SkipTest('PyTorch required for the Apple GPU tests')
        from differential import matrix
        from frontends import corpus, host_ir, library
        from frontends.c_import import import_source
        from qpel import compile_program
        from qpel_ir import Lowering, validate
        cls.work = tempfile.TemporaryDirectory(prefix='qpel-host-ir-pipeline-')
        work = Path(cls.work.name)
        entry = next(e for e in corpus.entries() if e['source'] == INTERSECT)
        include, defines = [corpus.CORPUS/i for i in entry['include']], corpus.build_defines(entry)

        def build(name, source, plan, **more):
            folder = work/name
            folder.mkdir()
            program, _ = import_source(source, plan=plan, **more)
            validate(program)
            (folder/'p.json').write_text(json.dumps(program))
            compile_program(folder/'p.json', folder/'build')
            return folder/'build/package', program

        packages = {}
        packages['intersect_tile_kernel'], program = build('intersect', corpus.CORPUS/INTERSECT, intersect_plan(),
                                                           include=include, defines=defines, kernels=['intersect_tile_kernel'])
        cls.plan = Lowering(program).plan()
        cls.host = matrix.load_host(packages['intersect_tile_kernel']/'generated')
        packages['add_counts_kernel'], _ = build('add_counts', corpus.CORPUS/INTERSECT, add_counts_plan(),
                                                 include=include, defines=defines, kernels=['add_counts_kernel'])
        for key, (text, plan) in (('cub::DeviceScan::InclusiveSum<i32, i64>', library.device_scan('i64', source='i32')),
                                  ('cub::DeviceMergeSort::SortPairs<i64, i32, less>', library.device_merge_sort_pairs('i64', 'i32'))):
            source = work/(plan['module'] + '.cu')
            source.write_text(text)
            packages[key], _ = build(plan['module'], source, plan)
        cls.ir = read_pipeline()
        cls.op = load(host_ir.generate(cls.ir, {k: {'package': v} for k, v in packages.items()}, work/'ops.py'),
                      'gsplat_intersect_pipeline_ops')

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def arguments(self, data, images, n, tw, th, sort):
        import numpy as np
        import torch

        def mps(name, shape, dtype):
            return torch.from_numpy(np.ascontiguousarray(data[name]).copy()).view(dtype).reshape(shape).to('mps')
        return dict(means2d=mps('means2d', (images, n, 2), torch.float32), radii=mps('radii', (images, n, 2), torch.int32),
                    depths=mps('depths', (images, n), torch.float32), conics=mps('conics', (images, n, 3), torch.float32),
                    opacities=mps('opacities', (images, n), torch.float32), image_ids=None, gaussian_ids=None,
                    I=images, tile_size=16, tile_width=tw, tile_height=th, sort=sort)

    def test_the_pipeline(self):
        import numpy as np
        from test_gsplat_intersect import scene, scenes
        for seed, (label, images, width, height, n, masked, away) in enumerate(scenes()):
            if masked:
                continue  # the launcher passes no tile mask
            _, data, settings, _ = scene(seed, images, width, height, n, False, away)
            tw, th = settings['tile_width'], settings['tile_height']
            counts = self.by_hand(data, images, n, tw, th)['tiles_per_gauss'].view(np.int32)[:images * n]
            cum = np.cumsum(counts.astype(np.int64))
            total = int(cum[-1])
            if total:
                emitted = self.by_hand(data, images, n, tw, th, cum)
                isect_ids = emitted['isect_ids'].view(np.int64)[:total]
                flatten_ids = emitted['flatten_ids'].view(np.int32)[:total]
            else:
                isect_ids, flatten_ids = np.zeros(0, np.int64), np.zeros(0, np.int32)
            for sort in (False, True):
                with self.subTest(label, sort=sort):
                    tiles, ids, flat = self.op.intersect_tile_kernels_privateuseone(**self.arguments(data, images, n, tw, th, sort))
                    self.assertEqual(tuple(tiles.shape), (images, n))
                    np.testing.assert_array_equal(tiles.cpu().numpy().reshape(-1), counts)
                    order = np.argsort(isect_ids, kind='stable') if sort else np.arange(total)
                    np.testing.assert_array_equal(ids.cpu().numpy(), isect_ids[order])
                    np.testing.assert_array_equal(flat.cpu().numpy(), flatten_ids[order])

    def test_nothing_to_intersect(self):
        """No gaussians, and gaussians whose radii are zero: empty ids, from either early return."""
        import torch
        for n, radius in ((0, 0), (3, 0)):
            with self.subTest(n=n):
                z = torch.zeros((1, n, 2), dtype=torch.float32, device='mps')
                radii = torch.full((1, n, 2), radius, dtype=torch.int32, device='mps')
                tiles, ids, flat = self.op.intersect_tile_kernels_privateuseone(
                    z, radii, torch.ones((1, n), dtype=torch.float32, device='mps'), None, None, None, None, 1, 16, 2, 2, True)
                self.assertEqual((tuple(tiles.shape), tiles.dtype), ((1, n), torch.int32))
                self.assertEqual((tuple(ids.shape), ids.dtype, tuple(flat.shape), flat.dtype), ((0,), torch.int64, (0,), torch.int32))
                self.assertFalse(tiles.any().item())


if __name__ == '__main__':
    unittest.main(verbosity=2)
