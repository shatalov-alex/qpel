# qpel host IR (design, three slices)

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
| tensor local | allocated by the function, possibly returned | `at::Tensor tiles_per_gauss = at::zeros_like(depths, opt.dtype(at::kInt))` |
| vector, memory | a `std::vector` local; device memory (a pointer); host memory | `std::vector<int64_t *> device_cumsum(device_count, nullptr)` |

Statements:

- `let name: type = expr`: tensor queries (`dim()`, `size(i)` with negative `i`, `numel()`, `has_value()`),
  integer arithmetic with C++'s conversions, comparisons, `?:`.
- `let name: type` without a value: a local declared before it is assigned (`int64_t offset, count;`).
- `set name = expr`: an assignment, compound ones too (`+=`, computed in C++'s type for them), and a dispatch's result.
- `unpack names, types = expr`: `std::tie(a, b) = f(...)`, a tuple's values converted to the locals' types.
- `for name: type in begin..end, body`: `for (auto i : c10::irange(n))`. `c10::cuda::device_count()` is 1, so a
  launcher's loop over devices runs once, its one chunk every element.
- `return [expr]`; `do expr`: a call of a host function for its effect.
- `check`, from `assert(x)` too, as Apple's C library or glibc writes it (its message `Assertion failed: x`).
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
- `let t: tensor = new`: `at::empty({n}, opts)`, `at::zeros(...)`, `at::empty_like(t[, opts])`, `at::zeros_like(...)`,
  the options a tensor's (`t.options()`, a local of them, `.dtype(at::kInt)`); `at::Tensor t;` then `t = at::empty(...)`.
- `let v: vector = vector(n, fill)`: `std::vector<T> v(n, x)` of integers or pointers; `v[i]` reads, `v[i] = x` stores.
- `alloc place, bytes, T, device|host`: `cudaMalloc`, `cudaMallocAsync` (device memory, T's elements) and
  `cudaMallocHost` (host memory), into a pointer local or a vector's element.
- `copy place, source, bytes, T`: `cudaMemcpy` and `cudaMemcpyAsync` with `cudaMemcpyDeviceToHost`, into `&v[i]`, a
  host pointer or an integer local.
- `library f, types, arguments`: CUB's device-wide `f` written as gsplat's `CUB_WRAPPER_ASYNC` writes it, `do { size_t
  bytes = 0; void *temp = nullptr; f(temp, bytes, args..., stream); cudaMallocAsync(&temp, bytes, stream); f(temp,
  bytes, args..., stream); cudaFreeAsync(temp, stream); } while (false)`: `cub::DeviceScan::InclusiveSum` and
  `ExclusiveSum` (in, out, n) and `cub::DeviceMergeSort::SortPairs` and `StableSortPairs` (keys, values, n, by
  `less` of the key type). The sizing call must take the arguments the running call takes.
- `continue` and `break` in a loop.
- Pointer arithmetic: `p + k`, `k + p`, `p - k` on a pointer to a type with a PyTorch dtype, `p` a tensor's storage,
  device memory, or a vector's element holding one; `p == nullptr` and `p != nullptr` are null tests.
- The stream (`at::cuda::getCurrentCUDAStream()`) and device guards are the PyTorch op host's: the op
  runs on PyTorch's MPS device in order. So are frees (`cudaFree`, `cudaFreeAsync`, `cudaFreeHost`) and waits
  (`cudaStreamSynchronize`, `cudaDeviceSynchronize`): PyTorch frees a buffer once nothing holds it, and a copy back
  to the host waits for the work queued before it.

Statements run in order; launches on the one stream are ordered as CUDA orders them.

The host functions a launcher calls (gsplat's `chunk`, `bits_for_count`, `ceil_div`) are read once into the IR's
`functions`, `{key: {'name', 'parameters', 'returns', 'body'}}`, and called with `['call', key, [args]]`; they
return integers or tuples of them (`std::make_tuple`). `std::min`, `std::max` and `std::bit_width` are builtins.
A type dispatch (`AT_DISPATCH_FLOATING_TYPES`, which qpel's stand-in instantiates for float) is the lambda it calls
immediately; its `using scalar_t = float` is already in the AST's types, and `data_ptr<scalar_t>` checks the dtype.
A stream local and `merge_streams()` (gsplat's join of its per-device streams) are the op host's: one queue, in order.
An inlined lambda may return only as its last statement, and takes no arguments. In the generated Python a C++ name
that is a Python keyword or builtin, or starts with `_` (the op's own temporaries), gets a trailing `_`; so may the op's
keyword arguments.

## Lowering

The generated PyTorch op computes the lets and checks in Python with C++'s integer semantics (unsigned
wrap, truncating division), runs the branch of the instantiation the arguments choose, whose launch goes to one of the packages' kernels (named as the corpus
names instantiations, `rasterize_to_pixels_3dgs_fwd_kernel_3_16_256`), and launches it through the
package's Metal host with the shapes and values the plan needs, mapped from the launch's arguments.
The original's dynamic shared memory size is checked against the size the package was built for, which its caller
gives with the package (`generate(ir, {kernel: {'package': ..., 'dynamic_shared': bytes}}, out)`).

A construct the host IR does not carry raises `HostError` when the launcher is read; none is left out. That covers
`(void)` of anything but a name, a literal, `cudaSetDevice` (a device guard, the op host's) or a runtime call above,
other operations on pointers (their difference, their order), a vector built other than from a count and a fill of
its element type, a compound assignment to an element whose index calls a function, casts other than integer and bool ones, an `if` with an initializer, a
`cudaFuncSetAttribute` compared otherwise or guarding more than an error, copies other than to the host, a `do` loop
other than a library call's block, and a sort by other than `less`.

Memory in the generated op: device memory is a PyTorch tensor on the MPS device, its values undefined as CUDA leaves
them; a pointer is a view from its element to the end of its allocation, so `p + k` and `p - k` stay inside it or
raise, as do a copy reading past it and a library call over more elements than it holds. Host memory and vectors are
Python lists, indexed in bounds or raising. A pointer argument of a launch is bound as a tensor argument is, the
package's extents from the view's length.
A library stage runs the qpel package of its call (frontends/library.py, LIBRARIES.md), given to `generate` under
`host_ir.library_key(statement)`, such as `cub::DeviceScan::InclusiveSum<i32, i64>`, on the first n elements at its
pointers. qpel's scan adds in the output's type; its merge sort is stable, one of the orders CUB's `SortPairs`, which
is not, may give.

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
- a package over `groups` takes the launch's grid as its grid shape; one over threads (one thread per element of its
  grid's shape, in blocks) must run the launch's grid: `ceil(shape / block)` in each dimension equals it;
- a buffer the kernel never tests for null, which the launch passes null (gsplat's ids of packed inputs when unpacked),
  is bound to zeros of its extent, which the original's threads never read; an output so passed is written and dropped.
- an output starts from the values of the memory the launch passes (the Metal host's `run(..., initial=...)`), so what
  the kernel leaves unwritten keeps its values, as in CUDA, and the whole buffer is stored back.
  A misuse that would fault in CUDA (a packed call without its ids) computes on those zeros instead.

clang's unit is parsed afresh for the host IR, because the kernel importer rewrites the cached one in place.
The PyTorch stand-in's `TORCH_CHECK`, `TORCH_CHECK_VALUE` and `AT_ERROR` (frontends/include/libraries/torch/extension.h)
are calls of `qpel_host_check` and `qpel_host_error`, which the reader turns into checks with their messages.

## Second slice (done)

gsplat's `launch_intersect_tile_kernels` (IntersectTile.cu, unmodified): its helpers, its loop over devices, its type
dispatch, its early return and its assert read into the host IR. Its PyTorch op, given a package of
`intersect_tile_kernel` alone (the counting plan without its scan), runs both of gsplat's passes, counting each
gaussian's tiles and then writing the intersections' ids, bit for bit as the package run with the values the
launcher computes; with nothing to intersect it returns, and the assert raises (tests/test_host_ir.py).

## Third slice (done)

gsplat's `intersect_tile_kernels_privateuseone` (IntersectTile.cu, unmodified): three launches of two kernels, the
tensors and device memory allocated between them, its vectors of per-device pointers and counts, the scan of the
counts and the merge sort of the intersections as library stages, the total copied back to the host and the
intersections' tensors sized by it, its `continue`, its two early returns and its tuple of tensors. Its PyTorch op,
given packages of `intersect_tile_kernel`, `add_counts_kernel`, qpel's scan of `int` into `long long` and qpel's merge
sort of `long long` keys and `int` values, gives the counts and the intersections' ids bit for bit as the packages run
by hand, in gsplat's order or sorted by key (tests/test_host_ir.py).

Not yet:

- a launch inside a called host function;
- memsets, copies to the device and between devices, events and stream waits;
- CUB's radix sorts and other device-wide calls, and a library call not written as gsplat's wrapper writes it;
- CUDA graphs (llama.cpp);
- dispatch over several parameters, or over several types (the stand-in instantiates float alone);
- hosts in C++ (CUDA runtime) and metal-cpp.
