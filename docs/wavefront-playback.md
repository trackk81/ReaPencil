# Experimental wavefront playback

Open Renderer → ReaPencil Preview □ → Arnold Real-Time Surface & RTX → Playback engine.
Classic is the default. Wavefront has separate choices for direct light reuse (DI),
diffuse indirect reuse (GI), and both. The choice is stored in the Maya
optionVar `reaPencilWavePlayback` and does not modify the scene.

The first wavefront playback after a shader or driver change can pause for
minutes during pipeline compilation. The shader popup shows elapsed time and the fraction of completed steps. A single step can take most of the time. Hide dismisses the popup while compilation continues. Scrubbing, progressive refinement and
editing use the existing integrator. The wavefront path applies to one-sample
playback with a fresh accumulation buffer. If the driver cannot allocate the
buffers or the internal image exceeds 4,194,240 pixels, it falls back to Classic.
The additional buffer allocation is approximately 1,528 bytes per internal pixel.
The allocation guard reserves 2 GiB beyond these buffers. The actual DXGI budget
can change during a session.

## Integrator

The normal build uses tools/build_wavefront.py to split the existing HLSL
integrator into nine work kernels. Schedule produces ExecuteIndirect
arguments including zero groups for empty queues. The eleventh kernel,
GroupPaths, stably partitions secondary hits in blocks of 256 by material
or medium. The surface shader uses an ordered bit mask of quad lights for
ray hits with up to 32 lights and a full scan for larger sets. MIS still
uses the full light count.

1. Generate creates one path per pixel. Intersect traces it and partitions
   the work between Volume and Shade. An empty segment ending at a volume
   boundary goes directly to the next intersection with the original crossing
   limit and ray offsets. Segments inside a volume still integrate to the exit.
2. Volume integrates mesh media, atmospheric fog, absorption and scattering.
   A path continues at a boundary, terminates, or proceeds to Shade.
   The optional twelfth kernel, VolumeUniform, replaces Volume when no
   density field is mapped and atmospheric fog is off. It retains step
   counts, interior scattering and shadow queries. Missing optional bytecode
   or a failed optional pipeline creation leaves the full Volume path active.
   Use `rp_toon_uniform_volume(0)` to force the general path for comparisons,
   1 to re-enable automatic selection and `rp_toon_uniform_volume_active()`
   to check the last wavefront dispatch. The volume queue counter excludes
   empty crossings handled during intersection.
3. Shade handles misses and evaluates surface materials. Light generates
   direct-light work for those materials. Shade stores primary guides only
   on primary rays, with albedo, roughness and normal updates also allowed
   on transmitted guide rays.
4. Shadow traces individual analytical, mesh and sky visibility rays. Each
   work item owns a separate slot for its diffuse and specular contributions.
   Scatter gathers slots in sample order before clamping, GI reuse and BSDF
   sampling. Non-shadow-casting lights skip the visibility dispatch.
5. Subsurface runs selected random walks and handles exit lighting. Only
   one stage appends a given path to the next intersection queue. Resolve
   writes the image and DLSS guides.

Each ray, volume, shading, material or SSS queue holds at most one item
per pixel. The shadow queue allows eight analytic samples plus one sky
sample and uses a two-dimensional dispatch for large counts. Internal
visibility queries used by volume estimators, SSS exit lighting, GI
reconnection and toon shading remain in their respective kernels.

DI keeps four deterministic primary lights and resamples the other eligible
light identities. It re-evaluates importance, linking and visibility for the
current surface. GI reconnects one diffuse segment to a secondary hit and
reuses its direct diffuse outgoing radiance. It excludes specular chains,
sky misses and medium crossings. Both support an adjacent active GPU lane
and reprojected previous-frame candidates. Geometry rejection, limited history,
Jacobian rejection and weight limits are heuristics. Bias, correlated noise,
brightness changes and ghosting are possible. GI temporal reuse is suppressed
when the light buffer changes. DI re-evaluates changed lights. History banks
are invalidated on discontinuities, view changes, mode changes and resizing.

## Validation

Build with tools/build_toon.ps1 and DXC, then run tests/test_wavefront.py
and the Maya standalone tests. Updating the shared material or ray code
requires rebuilding the wavefront kernels too. The optional environment variable
`REATOON_WAVE_PROBE=1` enables a readback strip of 8192 internal pixels in
the middle of the image. Leave this unset during normal use.

During live playback the low byte of rp_toon_wave_status() indicates the mode
(0 Classic, 1 Wavefront, 2 DI, 3 GI, 4 both). Bit 8 indicates sequential history
and bit 9 indicates fallback. With the probe enabled, rp_toon_wave_samples()
and rp_toon_wave_reuse() report packed DI (low 16 bits) and GI (high 16 bits)
pixel counts for the preceding frame. A reused pixel had more than one
represented candidate. This does not imply a different sample won. Exclude
cached image replay and the first frames of each sequence from comparisons.

With the probe enabled, rp_toon_wave_queue_count(index) returns frame-wide
counts for volume segments (0), SSS walks (1) and surface shadow rays (2)
from the preceding GPU submission. Ignore samples at discontinuities,
during image replay or when the low byte of the status is zero.

## GPU stage measurements

Set `REATOON_WAVE_TIMING=1` before starting Maya to allocate D3D12 timestamp
resources. Read `rp_toon_wave_ns(stage, row)` with two unsigned arguments
and an unsigned result in nanoseconds after completed playback submissions.
Stages 0 through 9 are Generate, Intersect, Shade, Light, Resolve, Schedule,
Volume, Shadow, Scatter and Subsurface. Row 24 sums a stage. Rows 0 through
23 identify dispatch iterations, including medium boundary transitions.
Generate and Resolve use row 0. Timing supports at most 14 configured bounces.

Values include synchronization and GroupPaths in the corresponding consumer.
The sum excludes DLSS, post processing, Maya work and presentation. Measure
timeline FPS separately with timing disabled. `rp_toon_wave_timing(0)` stops
recording and leaves the last measured values available. Pass 1 to resume.
For A/B tests `rp_toon_wave_grouping(flags)` accepts bit 0 for surfaces, bit 1
for media and bit 2 to include primary hits. The default is 3.

## Playback synchronization

In overlapping playback without the vertex cache, the viewport reads Maya
mesh and instance data before waiting to reuse the upload buffer. The CPU
vertex mirror is authoritative for the complete dirty span, including gaps.
The renderer copies this span in parallel blocks of 16,384 vertices.
A previous-frame presentation uses a separate DX12 completion value for
staging writes. The interop signal for GL display can precede rendering
and must never be used to decide whether the upload buffer is writable.
A vertex-cache miss also waits before replacing the upload snapshot.

The last-frame profile reports `dynCpu` for CPU mesh work, `instRead` for
instance collection, `stageWait` for staging acquisition and commit, and
`stageCopy` for the parallel copy, all in milliseconds. These are included
in `rtxSync`. The staging fields apply to the deferred upload path only.
`rtxGl` measures CPU submission, not display latency. For frame pacing use
successive Maya panel post-render callbacks matched to timeline frames.
Separate the first frame's setup time and cached loop replays from fresh
rendering. Record the fraction of intervals over 33.33 ms as well as FPS.
