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


REFUSED = r"""
#include <cuda_runtime.h>
namespace at { struct Tensor { template <class T> T* data_ptr() const; }; }
__global__ void k(float* x) {}
void pointer_arithmetic(at::Tensor x, int n) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>() + n); }
void void_memset(at::Tensor x) { (void)cudaMemsetAsync(x.data_ptr<float>(), 0, 4, 0); }
void opt_in_success(at::Tensor x) {
    if (cudaFuncSetAttribute(k, cudaFuncAttributeMaxDynamicSharedMemorySize, 4) == cudaSuccess) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); }
}
void opt_in_guarding_launch(at::Tensor x) {
    if (cudaFuncSetAttribute(k, cudaFuncAttributeMaxDynamicSharedMemorySize, 4) != cudaSuccess) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); }
}
void if_init(int n) { if (int m = n; m > 0) {} }
void null_test(at::Tensor x) { if (static_cast<bool>(x.data_ptr<float>())) { k<<<dim3(1), dim3(1)>>>(x.data_ptr<float>()); } }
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
        for function, message in (('pointer_arithmetic', r'\+ on float \*'), ('void_memset', r'\(void\) of CallExpr cudaMemsetAsync'),
                                  ('opt_in_success', '!= cudaSuccess'), ('opt_in_guarding_launch', 'guarding more than an error'),
                                  ('if_init', 'initializer')):
            with self.subTest(function), self.assertRaisesRegex(host_ir.HostError, message):
                host_ir.read(self.source, function, [], [])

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


if __name__ == '__main__':
    unittest.main(verbosity=2)
