# qpel host IR (design, first slice)

A CUDA library's kernels are launched by host functions: they read tensor shapes, compute scalars and
launch geometry, pick a template instantiation at run time, opt in to more shared memory, and launch on
the current stream. qpel's PyTorch op host (frontends/torch_op.py) handles only the plainest launch,
every argument a tensor's storage, its length, a parameter or a literal. The host IR carries the rest,
so a launcher is imported unmodified, as its kernels are.

## What a host function is

A host function is a list of host statements over three kinds of values:

| Kind | What | Example (gsplat's rasterizer) |
| --- | --- | --- |
| tensor | a parameter: dtype, may be optional (`at::optional<at::Tensor>`) | `means2d`, `backgrounds` |
| scalar | a parameter or a local: `u32`, `i32`, `i64`, `bool`, from tensor queries and arithmetic | `N = packed ? 0 : means2d.size(-2)` |
| launch | a kernel instance, grid, block, dynamic shared memory, arguments | `rasterize_to_pixels_3dgs_fwd_kernel<CDIM, 16, 256><<<grid, threads, shmem_size, stream>>>(...)` |

Statements:

- `let name: type = expr`: tensor queries (`dim()`, `size(i)` with negative `i`, `numel()`, `has_value()`),
  integer arithmetic with C++'s conversions, comparisons, `?:`.
- `set name = expr`: a later assignment, such as a dispatch's result.
- `check expr, message`: `TORCH_CHECK` and `TORCH_CHECK_VALUE`; `error message`: `AT_ERROR`. Both raise
  `ValueError` with the message in the generated host. As in C++, the message is computed only when the check fails.
- `if expr, then, else`: a run-time choice, among template instantiations too (`if (tile_size == 16) ...
  else if (tile_size == 4)`). gsplat's `dispatch::dispatch(IntParam<v...>{x}, lambda)` becomes a chain of
  them, one per v, each running the lambda's instance for v and setting the dispatch's result.
- `shared_limit kernel, bytes`: `if (cudaFuncSetAttribute(..., cudaFuncAttributeMaxDynamicSharedMemorySize, n) != cudaSuccess)`
  with only an error under it: the launch after it may not ask for more. Without one, a kernel's limit is CUDA's 48 KiB.
- `launch`: the kernel instance, `grid` and `block` (dim3 expressions), the dynamic shared memory
  in bytes, and the arguments. An argument is a scalar expression, a tensor's storage
  (`t.data_ptr<T>()`, `const_data_ptr`, through `reinterpret_cast` to a vector type; the tensor must hold `T`, as
  PyTorch checks), or an optional tensor's storage or null (`opt.has_value() ? opt.value().data_ptr<T>() : nullptr`).
  A pointer tested as a bool is a null test.
- The stream (`at::cuda::getCurrentCUDAStream()`) and device guards are the PyTorch op host's: the op
  runs on PyTorch's MPS device in order.

Statements run in order; launches on the one stream are ordered as CUDA orders them.

## Lowering

The generated PyTorch op computes the lets and checks in Python with C++'s integer semantics (unsigned
wrap, truncating division), runs the branch of the instantiation the arguments choose, whose launch goes to one of the packages' kernels (named as the corpus
names instantiations, `rasterize_to_pixels_3dgs_fwd_kernel_3_16_256`), and launches it through the
package's Metal host with the shapes and values the plan needs, mapped from the launch's arguments.
The original's dynamic shared memory size is checked against the size the package was built for, which its caller
gives with the package (`generate(ir, {kernel: {'package': ..., 'dynamic_shared': bytes}}, out)`).

A construct the host IR does not carry raises `HostError` when the launcher is read; none is left out. That covers
`(void)` of anything but a name, a literal or `cudaSetDevice` (a device guard, the op host's), arithmetic on pointers,
casts other than integer and bool ones, an `if` with an initializer, and a `cudaFuncSetAttribute` compared otherwise
or guarding more than an error.

## First slice (done)

gsplat's `launch_rasterize_to_pixels_3dgs_fwd_kernel` (RasterizeToPixels3DGSSerialBatchFwd.cu, unmodified) reads
into a host IR of 46 launches (23 channel counts, tile sizes 16 and 4). Its PyTorch op, given the package of the
3-channel, 16 x 16 instance, gives every pixel of the rasterizer's cases bit for bit as the package run with the
plan's shapes and values by hand, and raises the launcher's errors for an unsupported tile size or channel count
and for an instance no package was built for (tests/test_host_ir.py).

How a launch reaches the package:

- each kernel argument is bound to the plan resource of the qpel parameter in its position;
- a buffer argument is a tensor's storage or None (an optional input left out);
- the plan's grid shape is the launch's grid (`groups` launches of `W*H*N` groups);
- every other shape comes from a buffer it sizes, as `qpel torch-op` derives it;
- the block must be the one the package was built for, and so must the dynamic shared memory, which must also fit what the launcher opted in to;
- an optional output left out (None) is left out of the package's run (`omit`);
- only packages launched over `groups` are bound, since only their grid is the launch's.

clang's unit is parsed afresh for the host IR, because the kernel importer rewrites the cached one in place.
The PyTorch stand-in's `TORCH_CHECK`, `TORCH_CHECK_VALUE` and `AT_ERROR` (frontends/include/libraries/torch/extension.h)
are calls of `qpel_host_check` and `qpel_host_error`, which the reader turns into checks with their messages.

Not yet:

- several launches per function, with tensors allocated between them (`at::empty`, `cudaMallocAsync`);
- memsets and copies, events and stream waits;
- CUDA graphs (llama.cpp);
- dispatch over several parameters or over types;
- hosts in C++ (CUDA runtime) and metal-cpp.
