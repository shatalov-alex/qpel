# Changelog

Notable changes to qpel, by milestone. Dates are when the milestone was reached on `main`.
The IR has its own version (currently 23), recorded in every program and launch plan;
older programs keep building.

## [Unreleased]

### Added
- **gsplat's spherical-harmonics gradients** (`spherical_harmonics_bwd_kernel`, `spherical_harmonics_l1_plus_bwd_kernel`,
  unmodified): `std::array` locals, cooperative groups of coalesced threads read as the calling thread alone (one
  of the executions CUDA allows), assignments through pointers to glm vectors, atomic adds through pointer locals,
  and helper copies specialised to the constants their callers pass. Bit for bit with the original on the CPU
  simulator; on the Apple GPU within a stated bound (tests/test_gsplat_sh_backward.py).
  The same changes import gsplat's `reduce_packed_view_direction_gradients` and mmcv's `roi_pool_backward_cuda_kernel`
  and `rotated_feature_align_backward_kernel`. Coverage 385 of 2364.
- **Labeled partitions of a warp** (`cg::labeled_partition(cg::tiled_partition<32>(cg::this_thread_block()), label)`,
  gsplat's camera-id groups): a kernel that only sums values over such a group, directly or through helpers such as
  `warpSum`, and lets the group's rank-0 thread add the sums atomically is read with each thread adding its own values:
  the same sums, their float additions in another order (an adaptation; every other use is refused). The simulator's
  cooperative groups now build real tiles and labeled partitions for originals (tests/test_labeled_partition.py: bit
  for bit on the CPU simulator and the Apple GPU with exact inputs, within the float error of the sums otherwise).
  `atomicAdd_system` is an atomic add, which imports gsplat's `add_counts_kernel`. Coverage 386 of 2364.
- `differential.simulate.Program(sequential=True)`: an original whose file has barriers in other kernels runs its
  threads one after another, so its atomic additions come in the order qpel's do.
- **Exact software doubles** (frontends/soft_double.py, NUMERICS.md): double arithmetic in an imported kernel
  (`+ - * /`, comparisons, negation, conversions from and to float and the integer types up to 32 bits) is
  computed in qpel functions on the double's 64 bits held in a `u64`, rounded to nearest even with subnormals kept,
  so both platforms give IEEE double's results bit for bit (tests/test_soft_double.py, against numpy on the CPU
  simulator and the Apple GPU). Double locals, buffers and math functions, and doubles made integers, are still
  refused. With it 14 more mmcv kernels import (11 of them gradients: RoI align and pooling, bezier align).
- **gsplat's EWA projection gradients** (`projection_ewa_3dgs_fused_bwd_kernel` and the packed one, unmodified;
  tests/test_gsplat_projection_backward.py): the compensation's gradient in software doubles, the gaussians' and
  cameras' sums over labeled partitions. Its labels leave out the batch, so with more than one batch a warp
  spanning two adds one batch's gradients into the other's (shown by the test); qpel gives each batch its own,
  compared with the original run one batch at a time. On the CPU simulator the gaussians' gradients are bit for
  bit and the cameras' within the float error of their sums; on the Apple GPU within 2 MATH_ULPS times that.
- A Metal kernel whose parameters and presence flags would pass Metal's 31 buffers gets its presence flags packed
  in one buffer after its parameters (the generated host binds them the same way).
- An atomic address through nested `+`/`-` (`v_viewmats + i * 4 + j`). Coverage 402 of 2364.
- **gsplat's 2DGS projection and its gradient** (`projection_2dgs_fused_fwd_kernel`, `projection_2dgs_fused_bwd_kernel`
  and the packed ones, unmodified; tests/test_gsplat_projection_2dgs.py): glm's converting constructors given double
  constants (`mat3(scale[0], 0.0, 0.0, ...)`) convert each constant to float at import, exactly as glm does, so no
  double code is left. The forward kernel is bit for bit with the original on the CPU simulator and within
  MATH_ULPS on the Apple GPU; the gradient within the float error of its sums (compared one batch at a time, as
  the EWA gradient is). Coverage 406 of 2364.
- **gsplat's rasterizer gradient** (`rasterize_to_pixels_3dgs_bwd_kernel` for 3 channels, unmodified;
  tests/test_gsplat_rasterize_backward.py): a warp of the whole thread block (`cg::tiled_partition<32>(block)`) is
  qpel's subgroup (frontends/warps.py): `cg::reduce` over it a subgroup reduction, `any`/`all` a subgroup or/and,
  `thread_rank()` the lane, and a helper's warp parameter (`warpSum(v, warp)`) is dropped. Dynamic shared memory
  carved at an offset known only at launch (`&id_batch[block_size]`) is one shared array per view, each length
  given at import. `dim3` locals are three unsigned locals; `bool b = 0` is `false`; a glm vector buffer added to
  atomically through `(float *)(v)` is an atomic buffer of floats. Subgroup operations now accept a block whose x
  size divides 32 (a 16 x 16 tile) as well as multiples of 32: its warps are full on both platforms. The simulator's
  warp tiles gained `any`, `all`, `ballot` and a real `reduce`, and `Program.background` runs a simulation at
  background priority. Within the float error of the gradients' sums on the CPU simulator and the Apple GPU.
- **gsplat's 2DGS rasterizer and its gradient** (`rasterize_to_pixels_2dgs_fwd_kernel` and `..._bwd_kernel` for 3
  channels, unmodified; tests/test_gsplat_rasterize_2dgs.py): the forward bit for bit with the original on the CPU
  simulator and within 4 MATH_ULPS eps of each output on the Apple GPU, the gradient within the float error of its sums
  on both. A shared view carved from another of its own type (`&rgbs_batch[block_size * CDIM]`) is shared memory of its
  own as a cast one is, when declared in the kernel's body at an offset the same in every thread (`&tile[threadIdx.x]`
  stays a pointer into tile; tests/test_carved_views.py). A kernel may now have 28 KiB of shared memory (16 KiB before):
  the forward's views of 256 ids and 4 x 256 `vec3` take 17 KiB on Metal, whose `float3` is 16 bytes. A kernel past
  Metal's 31 buffers even with its presence flags packed takes its scalar values as the words of one buffer (CORE.md,
  optional buffers): the gradient has 25 buffers and 9 values. The larger shared memory also imports bitsandbytes' 4-bit
  `kQuantizeBlockwise` kernels of 2048 and 4096 elements and mmcv's `chamfer_distance_forward_cuda_kernel`. Coverage 414
  of 2364.

- **Survey lengths for launch-sized shared memory** (`shared` in a corpus.json entry): a kernel whose only blocker is
  shared memory the launch sizes counts when it validates with the lengths its host gives. A length is a number or an
  expression in the kernel's template arguments, read from its name by the entry's `kernel_args` pattern (gsplat's
  gradients: `rgbs_batch` is `256*CDIM`). It adds gsplat's forward rasterizers in every channel count and tile size,
  their gradients up to the channel counts whose shared memory fits in 28 KiB (in qpel's layout, where Metal's float3 takes
  16 bytes) (3DGS 10 of 23, 2DGS 7 of 23; the rest
  are recorded invalid), both `rasterize_to_indices` kernels, llama.cpp's `cumsum_kernel` and 16 Metal kernels (sums,
  norms, argsort, conv transpose, `mul_mm_id_map0`). Coverage 519 of 2364.
- **The host IR, first slice** (HOST.md, frontends/host_ir.py): a launcher's host function read from clang's AST
  (tensor queries, integer locals with C++'s conversions, `TORCH_CHECK` and `AT_ERROR`, `if` on scalars, gsplat's
  `dispatch::dispatch` over channel counts, the lambda instances it calls, `cudaFuncSetAttribute` for dynamic shared
  memory, launches with their grid, block and shared memory) and turned into a PyTorch op that runs built qpel
  packages on the Apple GPU. gsplat's `launch_rasterize_to_pixels_3dgs_fwd_kernel`, unmodified, gives every pixel of
  the rasterizer's cases bit for bit as the package run by hand, and raises the launcher's own errors
  (tests/test_host_ir.py). The PyTorch stand-in's `TORCH_CHECK`, `TORCH_CHECK_VALUE` and `AT_ERROR` became calls the
  host IR reads.
- **The host IR, second slice**: the host functions a launcher calls (read once into the IR's functions, tuples
  returned and unpacked with `std::tie`), assignments, `return`, `assert`, loops over `c10::irange` (one device on
  Metal), a type dispatch's immediately called lambda, stream locals, integer launch grids, and packages over the
  threads domain, whose grid the launch's must equal. gsplat's `launch_intersect_tile_kernels`, unmodified, runs both
  of gsplat's passes (counting, then the intersections' ids) bit for bit as the package run by hand.
- **The host IR, third slice**: several launches per function with tensors allocated between them (`at::empty`,
  `at::zeros_like` and their kin, with a tensor's options and dtype), `std::vector` locals, device and host memory
  (`cudaMallocAsync`, `cudaMallocHost`), pointer arithmetic, copies back to the host (`cudaMemcpyAsync`), `continue`
  and `break`, tensors returned in a tuple, and CUB's device-wide calls as library stages, run through qpel's
  library packages of them (`cub::DeviceScan::InclusiveSum` and `ExclusiveSum`, `cub::DeviceMergeSort::SortPairs` and
  `StableSortPairs` by less, written as gsplat's `CUB_WRAPPER_ASYNC` does). gsplat's
  `intersect_tile_kernels_privateuseone`, unmodified, gives the counting pass's counts and the intersections' ids, as
  the packages run by hand, sorted when asked (tests/test_host_ir.py).
- The generated Metal and CUDA hosts' `run` takes `initial=`: an output named there starts from those values (in a
  copy), so what the kernels leave unwritten keeps them. The host IR's ops seed every output from the memory the
  launch passes, as CUDA leaves unwritten memory alone.

### Fixed
- The host IR read a compound assignment's types from a field clang does not write (`computationResultType`), so it
  refused every compound assignment of a real launcher; it now reads `computeLHSType` and `computeResultType`.
- The wheel now ships frontends/coalesced.py and frontends/soft_double.py.

## [0.7.0] — 2026-11-23

The first release on PyPI (`pip install qpel`). It contains Phases 3–6 and the Phase 7 work so far.
Phase 7 continues after this release.

### Added
- **Device-wide CUB as qpel pipelines** (LIBRARIES.md): `DeviceScan::InclusiveSum`/`ExclusiveSum`,
  `DeviceRadixSort::SortPairs`, `DeviceSegmentedRadixSort::SortPairs` and `DeviceMergeSort::SortPairs`
  by less, written as plain CUDA, imported like any source and expanded from library stages of a
  launch plan. Scratch buffers sized per tile (IR version 21). Integer scans and stable sorts have
  one result, so they are checked bit for bit against numpy, and against NVIDIA's CUB on GPGPU-Sim
  and on a Tesla T4 (2026-11-23, after the release: every row passed).
- **gsplat's forward pass on the Apple GPU:** gsplat's unmodified projection (all three camera
  models), covariance, spherical harmonics (the K = 16 kernel and the generic ones), tile
  intersection (count, scan, emit, sort, offsets) and rasterisation, chained as gsplat's host does
  (tests/test_gsplat_forward.py). Each stage is bit for bit with the original on the CPU simulator.
- **glm read by running glm's own code** (frontends/glm.py): constructors, operators and functors
  inlined symbolically, so every scalar is glm's arithmetic in glm's order.
- **IR versions 22 and 23:** `math.atan2` and `math.rsqrt`, within stated ulp bounds.
- Importer: constant arrays passed to helpers, wide `reinterpret_cast` copies, variable-template
  traits, alias templates (`at::opmath_type`), default arguments, grids sized by products and
  conditionals of arguments, enum arguments.
- `differential/hardware.py` runs the library pipelines and the gsplat pilots on the T4 as well
  (`differential/extra_rows.py`).

### Fixed
- The pip package: `qpel_opt` and the importer's helper modules (`facades`, `glm`, `records`, ...) were
  missing from the wheel since they were added; `packaging/build_wheel.py` now fails when a packaged
  module imports a repository module the package lacks.

## Phase 6 — 2026-11-22

### Added
- **Matrix tiles (IR versions 13 to 15):** `matrix<f32|f16, 8, 8>` held by a subgroup, with fill,
  load, store (row- and column-major) and multiply-accumulate; arrays of matrices. Metal uses
  `simdgroup_matrix`, CUDA the `mma.sync` layout (f16 on tensor cores, `m16n8k8`). WMMA fragments
  and Metal's simdgroup matrices import.
- **llama.cpp's `kernel_mul_mm` and `kernel_mul_mm_id`, unmodified,** for f32, f16 and all 22
  quantised formats (IR versions 18 and 19: byte views, local unions, f16/u16 bitcasts, large
  constant tables), bit for bit with the original on the Apple GPU.
- **Pilots:** gsplat's rasteriser and bitsandbytes' quantisation and dequantisation, against the
  originals on the CPU simulator, the Apple GPU, GPGPU-Sim and the T4.
- **Vectorised loads** (`qpel_opt.py`) and paired f16 multiply chains as one `m16n8k8`.
- **Benchmarks v1:** on the T4, 83 CUDA originals against qpel's CUDA, x1.00 geometric mean;
  Metal timings of the pilots.
- **`fast_exp`** (IR version 20): CUDA's `__expf` kept as itself, with its own bound.

### Found
- GPGPU-Sim had no `mma.sync`, crashed on f16 WMMA and let a nested PTX register block clobber
  its function's predicate: fixed in `qpel-mma.patch`, `qpel-wmma.patch` and `qpel-scopes.patch`,
  the last two submitted upstream (accel-sim PRs #159 and #160).

## Phase 5 — 2026-11-16

### Added
- **GPGPU-Sim `ldmatrix`** (`gpgpusim/qpel-ldmatrix.patch`, image `qpel15`, with a self-test check):
  Triton's PTX uses it for transposed `tl.dot` operands and 2D layouts. Triton attention backward
  (preprocess, dK/dV, dQ) joins the corpus; all 49 Triton kernels run as Triton's PTX on GPGPU-Sim.
- **Liger-Kernel as a Triton corpus** (`portable/corpus/liger`, BSD-2, vendored unmodified):
  twenty-seven kernels (norms, gated activations, softmax, RoPE, DyT, KL divergence, TVD, fused cross
  entropy; forward and backward) pass Triton's interpreter against qpel's CUDA (CPU simulator) and
  Metal (Apple GPU), and Liger's own PTX on GPGPU-Sim (all but one, which uses `ldmatrix`). Early
  returns and `tl.debug_barrier()` are read. The Triton frontend reads libdevice `rsqrt`, int64
  program ids, offsets and loop indices; Triton corpora are listed in `frontends/triton/corpora.py`.
- **Subgroup operations (IR version 5):** `qpel.subgroup_lane|index|size`; `qpel.shuffle`,
  `shuffle_xor`, `shuffle_down` and `shuffle_up`; and `qpel.subgroup_add|min|max|and|or|xor`.
  Reductions use one fixed butterfly order, so float sums have the same bits on every backend.
  Every lane must take part; this is checked through helper functions. CUDA uses
  `__shfl_*_sync`; Metal uses `simd_shuffle*` and the SIMD-group builtins.
- The CUDA simulator runs warp operations (shuffles, `__ballot_sync`, `__any_sync`,
  `__all_sync`, `__syncwarp`), and the Metal-on-CPU runner runs SIMD-group functions.
- The importers read CUDA `__shfl_*_sync` (full mask, width 32) and `warpSize`, and Metal
  `simd_shuffle*`, `simd_sum|min|max|and|or|xor` and the SIMD-group builtins.
- Shared memory declared in an inner block is moved to the kernel's top.
- llama.cpp `argmax_f32` is a corpus program and passes both behaviour rows.

- GPGPU-Sim image `qpel12` with `gpgpusim/qpel-shfl.patch`: two warp shuffle bugs fixed. Every
  `shfl.sync` read 0, and in functional mode every warp used warp 0's threads. The self-test now
  covers idx, bfly, down and up. Submitted upstream as accel-sim PR #156.
- **Threadgroup memory sized by the host:** a Metal kernel parameter
  `threadgroup T* p [[threadgroup(n)]]` imports as shared memory of the length the import is
  given (`import_source(shared={'p': N})`, `"shared"` in a corpus program), as function constants
  are specialised. Without a length the import reports `dynamic-shared`. To run the unmodified
  original, the parameter becomes a kernel-scope `threadgroup T p[N]` (`metal_text.sized_threadgroups`),
  which is what the host's `setThreadgroupMemoryLength` gives it.
- Metal thread builtins read by subscript (`tgpig[0]`, `ntg[1]`) import as `.x`, `.y`, `.z`.
  14 more llama.cpp Metal kernels import (126 → 140 of 719).
- llama.cpp `kernel_conv_transpose_2d_f32_f32` (threadgroup memory, a barrier) is a corpus
  program and passes both behaviour rows: the unmodified original on the Apple GPU against
  qpel's CUDA on the simulator and qpel's Metal, bit for bit.
- The Metal-on-CPU runner runs explicit template instantiations (`template [[host_name("x")]]
  kernel void f<float>(...)`).
- **Shared views (IR version 5):** `shared<T>`, a thread's pointer into its group's shared memory
  (CUDA `T*`, Metal `threadgroup T*`): locals (`let row: shared<f32> = tile + 32u;`) and helper
  parameters, indexed like the array. Reads through a view count as varying for the barrier and
  subgroup checks. The importers read Metal `threadgroup T*` locals and helper parameters and
  CUDA pointers that start from shared memory.
- Untyped threadgroup memory (`threadgroup char*`) that every use casts to one type imports as
  shared memory of that type. llama.cpp `kernel_mul_mm_id_map0_ne20_4` (MoE expert routing:
  views into it, barriers in a loop) is a corpus program and passes both rows on the Apple GPU.
  The corpus report counts 16 more kernels that need only a threadgroup length.
- Corpus program inputs can be integers in a range (`"i32 0..7"`).
- **CUDA dynamic shared memory** (`extern __shared__ T s[];`) imports with a given length, and the
  originals run with it on the simulator, GPGPU-Sim and NVIDIA hardware.
- **CUDA helpers reading thread builtins** get them as parameters (`thread_idx_x`, ...), passed by
  their callers. Also: constexpr calls returning a constant, `if constexpr` in template
  instances, `(void)` statements, `*p = v` stores. 18 more llama.cpp Metal kernels import (158 of
  719); 17 more need only a shared-memory length.
- llama.cpp `cumsum_kernel` (dynamic shared memory, a warp scan helper, barriers in a loop) is a
  corpus program and passes both rows: the unmodified CUDA on the simulator against qpel's CUDA
  and qpel's Metal on the Apple GPU.
- **Atomics (IR version 6):** `atomic.max`, `and`, `or`, `xor` and `exchange` on u32/i32; atomic
  `f32` buffers (load, store, add, exchange); atomic `u64` buffers (add, min, max, as statements,
  since Metal's 64-bit atomics give no result). Metal has no 64-bit add, so qpel's Metal adds in
  two 32-bit halves with a carry, exact once the kernel is done; a kernel therefore does not both
  add and take min/max of 64-bit atomics (checked). The float atomic load reads the stored bits.
  The importers read the CUDA and Metal spellings, including `atomicSub` and `atomicExch` whose
  result is used. Programs with float atomics get quarter-integer test inputs, whose sums are exact
  in any order. The `atomics` fixture passes against an oracle on the CPU simulator, the
  Metal-on-CPU runner and the Apple GPU, and both importers give it back.
- **Bitcasts (IR version 6):** `bitcast<T>(e)` reads an f32's bits as u32 or i32 and back (CUDA
  `__float_as_uint` and the others, Metal `as_type<T>`).
- **Metal compare-exchange loops** (`atomic_compare_exchange_weak_explicit`) import as qpel
  compare-and-swap, re-run every iteration of the loop they control. A capped counter and a
  modular sum written that way pass on the Metal-on-CPU runner and the Apple GPU (the unmodified
  original and qpel's Metal) and on the CUDA simulator (qpel's CUDA).
- **CUB block scans and reductions** (LIBRARIES.md): `cub::BlockScan` (raking, raking-memoize and
  warp-scans algorithms; inclusive and exclusive sums and scans, with or without the block total)
  and `cub::BlockReduce` (`Sum`, `Reduce`, full or partial tiles) with `cub::Sum`, `Max` and
  `Min`, one int, unsigned int or float per thread. qpel's own `<cub/cub.cuh>` writes them as
  library functions in CUB 2.5's order of operations; the importer inlines each method call
  (`frontends/facades.py`) and imports the functions. `tests/cub_blocks.cu` agrees bit for bit with
  NVIDIA's CUB on GPGPU-Sim (56 runs) and with qpel's CUDA and Metal; llama.cpp's
  `cumsum_cub_kernel` passes on the CPU simulator, the Apple GPU and GPGPU-Sim (coverage 159/719).
- **Barriers in helper functions (IR version 7):** `qpel.barrier()` may be in a helper that Groups
  kernels call; the uniformity check covers the helper and its calls. `barrier_count` stays in
  kernels.
- Corpus entries may set the macros their real build sets (`"defines"`); the importer reads enum
  template arguments of kernels it calls back (`(cub::BlockScanAlgorithm)0`), `T()` and local
  `typedef`s.

- **Extensions corpus:** mamba (`selective_scan`), pytorch_sparse, mmcv (`ops/csrc`) and gsplat (with glm),
  unmodified at pinned commits with licences and `SHA256SUMS`; the coverage report gives each repository
  its own number (mmcv 65/473, gsplat 2/206, pytorch_sparse 2/22, mamba 0/480; 228/1900 overall).
  Corpus entries can set a language standard (`"standard"`). The PyTorch, CUDA, cooperative-groups and
  libcu++ stand-ins cover what these libraries include; a source clang still rejects is recorded as such.
  Kernels in a library's headers count when the source's host code launches them.

- **mmcv pilots:** `nms_cuda` and `roi_align_forward_cuda_kernel`, unmodified, pass the CPU
  simulator, the Apple GPU and GPGPU-Sim (hand-written plans, case generators with valid RoIs and
  clustered boxes). The importer reads double that is float in disguise as float where the bits
  are the same (NUMERICS.md), `a = b = c` and comma statements, `bool` kernel arguments and `bool*`
  buffers, `sizeof`, constants from library headers, and helper `T*` parameters passed shared
  memory as `shared<T>`. Coverage 250 of 1902 (mmcv 84 of 475, pytorch_sparse 4 of 22).

### Fixed
- **Importing is memory-bounded.** A survey of the extension sources ran one clang per core and read
  each AST whole; mamba's host launcher alone is 100 GB of JSON, and the Mac ran out of memory and
  restarted. clang's JSON is now streamed with limits per declaration and per source (oversized
  declarations are skipped and reported as `ast-too-large`), and surveys run two sources at once.
- A CUDA `__shared__` scalar (`__shared__ float carry;`) was imported as each thread's own local;
  it is now group memory (`shared<T, 1>`). No earlier corpus program had one.
- GPGPU-Sim image `qpel13`: the shuffle fix of `qpel12` wrote the in-range predicate of
  `shfl.sync d|p` inverted (GPGPU-Sim's predicates are zero flags), which CUB's inline PTX reads;
  the self-test now checks it. Also pushed to upstream PR #156 as a third commit.
- The CPU simulator compiles originals whose other kernels have launch-sized `extern __shared__`
  arrays, and calls kernels whose template arguments name a namespace.
- Metal kernels instantiated from templates got numbered names (`kernel_argsort_f32_i32_0`)
  instead of their `host_name` after the first non-ASCII character of ggml-metal.metal: the
  importer sliced the file by clang's byte offsets as characters. 471 kernel names changed.
- The Metal-on-CPU runner gave every thread its own copy of qpel's shared memory
  (`QPEL_SHARED`), the barrier counter and the workgroup-sum scratch, so a qpel Metal kernel
  using them ran wrong on the CPU (never on the GPU).
- The Metal-on-CPU runner can run kernels with a shape argument (`constant uint3&`).

### Found
- Apple's `simd_sum` on float32 adds in a different order from CUDA's shuffle-down sum, so
  results differ in the last bits. A float `simd_sum` therefore imports as qpel's fixed-order sum,
  and the import records the change (NUMERICS.md, Subgroups).

## Phase 4 — 2026-11-14 (release steps pending)

### Added
- **`qpel verify original port`:** a port (CUDA or Metal, hand-written or AI-generated) against
  its original on the same cases. The port is read only for its kernel signatures, so it need
  not import to qpel. The cases include edge values (NaN, infinities, signed zeros, limits;
  subnormals where neither side is Metal). It reports the first difference per case, writes a
  JSON report, and exits 0, 1 or 2. Ships in the wheel (`qpel[verify]`).
  `differential/compare.py` holds the comparison shared with the behaviour rows.
- **Argument mapping in `qpel verify`:** port arguments match the original's by name, by a
  field of the original's argument struct, or by position within buffers and scalars. A Metal
  `constant Args&` struct is filled from separate CUDA scalars. `--arg PORT=EXPR` sets one
  explicitly, and `--value` and `--constant` set original scalars and Metal function constants.
  Byte buffers are accepted for any element type, and integer widths are converted. Unused and
  zeroed arguments are listed.
- **`--dispatch groups`:** a Metal port gets whole threadgroups, as ggml's Metal host launches them.
- **`--nvidia` in `qpel verify`:** CUDA sides run on GPGPU-Sim, all cases in one container.
- **Metal on the CPU (`differential/metal_cpu.py`, `--metal cpu|preflight`):** a Metal source
  runs in the CUDA simulator through generated wrappers (Metal types, atomics and math in
  `include/metal_cpu.h`), where each case has a timeout (`--timeout`). `preflight` uses the Apple
  GPU only after every case finished on the CPU: a Metal kernel that never ends cannot be stopped
  on the GPU, and repeated hangs can restart the machine. The simulator builds with
  `-fno-finite-loops`, so a loop that never ends times out instead of being optimised away.
- **`qpel mcp`:** an MCP server (JSON-RPC on stdio) with `verify` and `translate` tools, for AI
  porting agents. `qpel version`.
- **Ports written outside qpel (`corpus/ports.json`, `python3 -m differential.ports`):**
  - llama.cpp's hand-written Metal backend against its CUDA backend: 21 of 23 operations agree.
    `leaky_relu` gives NaN for ±inf inputs on Metal, and `hardswish` differs in the last bit.
  - Metal ports of nine TRELLIS.2 o-voxel kernels, written by an AI model from the CUDA alone
    (`ports/trellis2/`): all agree bit for bit, on the CPU and on the Apple GPU.

### Fixed
- The Metal runner sent element counts as 32 bits whatever the argument's type; a
  `constant ulong& N` read garbage, and a hash-table probe on it never ended.
- A case on the CPU simulator that runs too long is reported as a failed case (it did not
  finish within N s), not as an exception that stopped the run.

## Phase 3 — 2026-11-14

### Added
- **CUDA benchmarks v0 (`differential/bench_cuda.py`):** on the Kaggle T4, every CUDA original
  against qpel's CUDA. Inputs are generated on the GPU machine and launches timed with CUDA
  events. All 65 give the same outputs; geometric mean x1.00, range x0.78 to x1.97 (TRELLIS.2
  render, open). TRELLIS.2's hash tables and rasteriser get vectorised benchmark-size cases.
- **NVIDIA hardware run (2026-11-14):** 998/998 behaviour-row cases, the self-test and 21/21
  CuPy host fixtures on a Tesla T4. TRELLIS.2's render passes there, so its GPGPU-Sim failure is
  the simulator's.
- **Benchmarks v0 (`differential/bench.py`):** every Metal original against qpel's Metal at
  8M threads on the Apple GPU, the two sides alternating; all 39 timed, none slower,
  geometric mean x0.93 in two runs (M4 Pro).
  Special case generators (`grid_stride`, `sam2_cc`, `scale_offset`) take shapes, so they scale.
- **pip packaging (not published):** `portable/packaging/build_wheel.py` builds a `qpel` wheel and
  sdist (0.4.0.dev0, `qpel` command, `[mps]` extra) and checks the wheel in a new environment.
- **`qpel.py torch-op`:** PyTorch operations from a package and the original extension's
  launch code (`generated/torch_ops.py`), one per `<<<>>>` launch, run on `mps` tensors with
  in-place outputs like the launch. 21 of TRELLIS.2 o-voxel's 25 programs get one.
- **First pilot, TRELLIS.2 o-voxel** (corpus/trellis2): the Z-order and Hilbert serialisation
  kernels, the 32-bit-key hash insert and every hash lookup import and pass the behaviour rows
  (CPU simulator, Apple GPU, GPGPU-Sim). The 64-bit-key insert is refused: Metal has no 64-bit
  compare-and-swap.
- **PyTorch extension stand-ins** for the importer (`frontends/include/libraries`): torch,
  ATen, c10, pybind11, cuBLAS declarations and `cooperative_groups.h`.
- **IR version 4:** thread-private local arrays (`array<T, N>`), compare-and-swap
  (`atomic.cas`, feature `atomic_cas`) and `inout` resources (filled by the caller, updated
  by the kernels, returned).
- **Buffers of different sizes in one dispatch:** a buffer may be sized by any shape the kernel
  receives. The importer reads sizes from the original's launch (`t.size(0)` next to
  `t.data_ptr<T>()`) and from buffers indexed together; the hash tables are now tested larger
  than their key lists.
- **Vectors and reference parameters (IR v4):** `vec<T, N>` values (i32, u32, f32; 2 to 4), copied,
  passed and returned, with `.x .y .z .w`; CUDA's `int4`/`float3`/`make_float3` and Metal's vectors
  import to them and print back. Helper parameters may be `ref` (CUDA `T&`, Metal `thread T&`); a
  non-const C++ reference was previously read as a copy.
- **Shared memory and barriers (IR v4):** `shared<T, N>`, `qpel.barrier()`, `qpel.barrier_count(c)`
  in Groups kernels, with a static check that every thread of a group reaches each barrier.
  The CPU simulator runs a block's threads together for sources with barriers.
- **GPGPU-Sim `bar.red` (`__syncthreads_count/and/or`):** four simulator bugs fixed in
  `qpel-fixes.patch` and checked by its self-test (parse assertion; counts never reset; never
  delivered in functional mode; `and`/`or` predicates inverted), submitted upstream as
  accel-sim/gpgpu-sim_distribution#155. Every TRELLIS.2 program passes the NVIDIA rows except `render`,
  which GPGPU-Sim still gets wrong for the original too (skipped; for the T4 run).
- **TRELLIS.2 pilot ported:** `render` passes the rows, so every o-voxel kernel but the two
  64-bit-key inserts runs from qpel on CUDA and Metal.
- **TRELLIS.2 rasteriser, 3 of 4 kernels:** preprocess (camera projection, float math bit-exact
  on both GPUs), duplicateWithKeys and identifyTileRanges pass the rows, with vector buffers
  (`int4*`), fixed-length buffers (`[16]`) and per-program launch plans.
- **Scaled buffers:** a
  buffer may hold k elements per element of its extent (`in M * 4`). The eight 3D hash kernels
  of TRELLIS.2 pass the behaviour rows (coverage 111 to 119 of 719 kernels).
- **Compare-and-swap under contention:** up to 50,000 threads inserting colliding and repeated
  keys into small TRELLIS.2 hash tables on the Apple GPU; every run must give a valid table.
- The CPU simulator ends every buffer at an inaccessible page: an access past a buffer's end
  stops the run instead of passing unnoticed.
- **Unit tests for every component** (353, from 168): behaviour rows per original source
  (examples, SAM 2, all 52 llama.cpp programs), fuzz regressions, declared features per
  fixture, the whole-corpus coverage floor and the Apple GPU fixture tests. GPGPU-Sim rows
  with `QPEL_NVIDIA=1`; `QPEL_REQUIRE` makes a missing capability fail instead of skip.

### Changed
- `check_all.py` runs the behaviour rows, coverage floor and Apple GPU tests through the unit
  tests; `--gpu` and `--nvidia` now make those capabilities required.
- Importing several kernels of one large file walks its call graph once, and Metal originals
  compile only the template instantiations they run (behaviour rows: 176 s to about 80 s).

## [0.3.0] — 2026-11-12 — Phase 2

### Added
- **IR version 3:** types as terms (`u8` … `i64`, `f16`, `bf16`, `f32`,
  `buffer<T, read|write|atomic>`), `Cast` and `Constant` at every width, and saturating
  float → integer conversion.
- **Real-world corpus:** a pinned llama.cpp slice. 28 CUDA operations and 24 Metal
  specialisations import unmodified and pass every behaviour row; 101 of 691 corpus kernels
  import.
- **Explicit launch geometry** (`groups`), template instantiations, library-header device
  functions, argument structs, buffer views and Metal function constants.
- **Math functions:** exact ones (bit-identical) and bounded ones (≤ 4 ulp).
- **Text syntax** (`.qpel`): a printer and parser that round-trip (`TEXT.md`).
- **Declared features:** each program records what it uses, and the build enables only that.
- **Differential fuzzing** across the CPU simulator, Apple GPUs and GPGPU-Sim.
- **NVIDIA execution on GPGPU-Sim** in Docker: 720 cases pass. Eleven simulator bugs were
  fixed and submitted upstream (accel-sim/gpgpu-sim_distribution#153, #154).
- **NVIDIA hardware run** (`differential/hardware.py`): the same 720 cases, the simulator
  self-test and the generated CuPy host's fixture tests pass on a Tesla T4. Programs are
  built here for x86-64; the GPU machine only runs them (`--kaggle`, or `--bundle-only`).
- `gpu_tests/run_gpu_tests.py --device cuda` runs the fixture tests through the CuPy host.
- The compiler, the CUDA importer and the CPU simulator run on Linux (clang 18 with libstdc++) as well
  as macOS; without Xcode, the Metal paths are reported as skipped.

### Changed
- float32 arithmetic is rounded operation by operation on both backends (f32-strict-v1),
  instead of being left open to contraction.

### Fixed
- Apple Metal miscompiles unsigned division by a constant dividend close to 2^32; the Metal
  backend now works around it.
- Metal's `round` drops the sign of a zero result; the Metal backend restores it.
- The importer dropped i32 → i64 widenings, and turned unsigned literals converted to
  `int` into invalid literals.

## [0.2.0] — 2026-11-11 — Phase 1

### Added
- Offline Clang-based CUDA and Metal importers (JSON AST), with per-construct diagnostics.
- IR version 2: `else`, `for`/`break`/`continue`, signed `i32`, shifts, scalar arguments,
  2D/3D kernels.
- A round-trip matrix covering all five rows, including behaviour rows against
  unmodified originals (CPU simulator and Apple GPU).
- SAM 2 connected components imported unmodified and run on the Apple GPU.

### Changed
- JetBrains MPS became export-only; the Python compiler is the single code generator.

## [0.1.0] — 2026-10-19 — Phase 0

### Added
- The qpel MPS language and the portable Python compiler: IR validation, CUDA and Metal
  lowering, generated Python hosts (PyTorch/Metal, CuPy/CUDA).
- `check_all.py`, the nvcc compile check in Docker, and GPU tests that run in place.

[Unreleased]: https://github.com/shatalov-alex/qpel/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/shatalov-alex/qpel/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/shatalov-alex/qpel/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/shatalov-alex/qpel/releases/tag/v0.1.0
