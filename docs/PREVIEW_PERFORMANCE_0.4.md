# Compact preview performance (0.4.x)

The 0.4.0 hardening pass added version-checked disk cache recovery on decode failure. See the [release validation record](RELEASE_VALIDATION_0.4.0.md) for new headless timings and live NAIP observations.

Measured on Windows, 2026-11-07, with the repository's Blender **5.2.2 LTS**
(d13f752e3b9c). Baseline is the working tree saved at the start of this task,
including its existing 0.4 terrain/search changes, rather than Git HEAD.

## Diagnosis and measurements

The live NAIP point coverage query at Photon's Redhaw result
(40.8975564, -82.156266) timed out
before an image export was attempted. The small requested preview size therefore
was not the cause of that delay. The baseline picker also deleted every valid
image/texture as soon as the view changed. Its single worker serialized both
providers, waiting for obsolete coverage/export requests before starting Map.
Cancellation was checked only after advancing the provider generator, allowing
another HTTP request to start before it noticed cancellation.

The existing disk caches already avoided repeat downloads. What was missing was
GPU/image reuse and scheduling that did not make Map wait for Aerial. Baseline
network operations already ran in a worker; the UI stalls attributable to local
work came from discarding/recreating images and processing an entire upload queue
in a single timer event. No terrain generation or imagery resolution changes
were needed.

| Measurement | Before | After |
| --- | ---: | ---: |
| Live USGS coverage query at Redhaw, timeout/failure | 15.146 s | 6.122 s |
| Controlled 12-tile cold provider fetch (30 ms simulated latency/request) | 395.10 ms | 393.72 ms |
| Same extent, warm disk cache | 1.49 ms; 0 requests | 1.53 ms; 0 requests |
| Cached Map ready after switching away from a blocked 1 s aerial request | 1098.80 ms | 403.26 ms |
| Image reloads on that Map revisit | 12 | 0 (12 texture hits) |
| Valid previous preview retained during switch | No | Yes |
| Longest timer batch, warmed real GPU comparison | 19.72 ms | 8.37 ms |
| Initial cached Map fully ready, warmed real GPU comparison | 380.21 ms | 581.50 ms |

The explicit live Photon search for **Redhaw, Ohio** returned five results in
**654.66 ms**, including Redhaw, Perry Township. Its cache revisit took **0.30 ms**
with zero requests. Search/geocoding was not the source of the multi-second map
delay in this sample. An initial USGS probe about 29 km south of Redhaw also
timed out (15.211 s before / 6.137 s after).

These are single-run diagnostic samples, not service throughput guarantees. The
provider fixture contains twelve visible 256 × 256 synthetic RGB PNGs (194,393
bytes per image). The same raster bytes are used for each tile to isolate the
pipeline. No automated OSM browsing, prefetch, or bulk download was performed.
The only live imagery request in each before/after run was the USGS point query;
the service failed both times, so live aerial download/decode throughput remains
unverified. Cold export latency has not been improved or claimed as measured.

An independent real-GPU stage run measured 12 image loads at **44.78 ms**, forced
PNG pixel decoding at **10.68 ms**, and texture creation after decoding at
**11.87 ms**. A separate cold process saw a **253.59 ms** texture initialization
cost. The comparison explicitly warms shared codec/GPU initialization equally
before both implementations (48.03 ms in the final comparison), so initialization
does not falsely inflate the baseline timer result. These synthetic PNG numbers
do not substitute for a live aerial image measurement.

The slower *fully complete* initial cached view is intentional upload pacing:
replacement tiles can display progressively, while uploads are spread over UI
events. Revisited textures need neither decoding nor upload. Disk cache speed and
cold network throughput are effectively unchanged; the improvement is retained
visual feedback, independent providers, and avoiding repeated Blender image work.

Raw local evidence: `dist/preview-before.json`, `dist/preview-after.json`,
`dist/preview-gpu-before.json`, `dist/preview-gpu-after.json`,
`dist/preview-picker-gpu-comparison.json`. Timing probes are in
`tools/profile_preview.py` and `tools/profile_picker.py`. The former separates
network/cache from load/decode/upload; the latter executes the actual saved and
current production picker timer methods at their respective timer cadences.
The GPU/timer comparison used the original Ohio sample extent (40.639, -82.191),
while the final live service and provider-cache rows above use the resolved
Redhaw extent. Those probes are `dist/preview-redhaw-before.json`,
`dist/preview-redhaw-after.json` and `dist/preview-search.json`.

## Implementation

- `preview.py` has a Blender-independent scheduler with one worker per provider,
  at most one latest pending view, a 250 ms debounce, immutable view snapshots,
  generation checks, and a bounded result queue. Changes invalidate results
  immediately, including during the debounce period. Closing never joins an HTTP
  worker or permits late results to touch Blender.
- Providers check cancellation before each request and between response chunks.
  The socket timeout is six seconds, with a 15-second preview budget checked
  between operations/chunks. No automatic retry loop is added. The UI reports
  errors/timeouts and offers **Retry Preview** or provider switching.
- OSM yields fresh cached visible tiles first, then missing center tiles first.
  It retains its existing disk paths, expiry, ETag/Last-Modified revalidation,
  atomic writes, identifying User-Agent, and 20-visible-tile cap. A 304 preserves
  the file identity, allowing texture reuse too. Existing USGS export cache keys
  and seven-day lifetime are unchanged.
- The picker keeps the last complete layer, overlays validated replacement
  images progressively, and commits the new complete layer only on success.
  Old layers are reprojected geographically during pan/zoom. A distant search
  temporarily shows a labeled previous view; selection hit testing uses that
  displayed view rather than treating old imagery as the new location.
  Attribution follows the displayed layers, including mixed-provider transitions.
- A session LRU reuses Blender images/GPU textures by provider, imagery key, file
  modification time and size. It targets 48 entries and eight million pixels,
  pinning the displayed and arriving layers until they can be replaced safely.
  Cancellation/close frees Blender resources on the main thread.
- Image uploads stay on Blender's main thread, with an eight-millisecond batch
  budget and an 80 ms timer. A single decode/upload is indivisible. Idle timers
  do not redraw the viewport, and clicks outside the map pass to normal tools.
  Recent request/cache/network timings and load/upload timings are bounded in
  `ACTIVE_PICKER.preview.metrics` and `ACTIVE_PICKER.preview_timings` for diagnosis.

OSM use remains limited to the user's visible map, with attribution and HTTP
caching, following the [OSM tile policy](https://operations.osmfoundation.org/policies/tiles/).
USGS imagery remains distinct from imported terrain imagery; the coverage query
is retained to distinguish missing coverage from an empty/transparent export.

## Compact UI and compatibility

The existing native viewport overlay and sidebar are retained. Default map
dimensions are **640 × 384 px**, down from 768 × 512, with **Map W / H** controls
in the same sidebar. Preferred dimensions survive reopening the picker within
the Blender session; they are clamped to the available region and avoid the
sidebar/tool shelf. No area type, workspace, window size or fullscreen state is
changed. Headers/status fit the map width, full status wraps in the sidebar,
and coordinate/dimension controls remain accessible there.

This is a draw-handler overlay, not an independently resizable OS window or popup.
Blender supplies no native window resize handle for it. The explicit dimensions
provide resizing without replacing the integration. Cross-session user preference
persistence and an on-map resize grip are not implemented. Extremely small
regions cannot contain every header/control; use the existing sidebar and resize
the native region as appropriate. No project terrain properties, saved enum
identifiers, geographic transforms, selection bounds, import or replacement code
are changed by these preview fixes.

## Verification

- The original 100-test Python suite passed before changes (12 optional raster
  tests skipped in the base Python environment).
- The final **113-test suite passed with no skips** in 12.79 s, with
  `dist/geodeps312` on `PYTHONPATH`, enabling the optional Rasterio/pyproj
  regressions as well as 13 focused preview tests.
- `python tools/blender.py test --geodeps dist/geodeps313` validates/builds the
  extension, installs it in an isolated profile, and runs search/commit/cancel,
  the new preview integration check, terrain/site smoke tests, packed saved-site
  reopening, and M2 GeoTIFF acquisition/replacement/rollback/coverage/save tests.
  All of those checks passed; output is in `dist/preview-blender-tests.txt`.
- Preview tests cover rapid locations and provider switching, cancellation before
  and during HTTP reads, late responses/close, cache reuse/304s, only new visible
  tiles downloading, cached tiles preceding slow requests, timeout/deadline and
  malformed/failed responses, nonblocking timers, resource eviction/cleanup,
  idle redraw suppression, selection/terrain setting preservation and compact
  region/sidebar bounds.
- The foreground timing probe used real `gpu.texture.from_image`. Headless preview
  integration uses real Blender RNA/image loading with GPU upload stubbed because
  background mode has no graphics context. It does not claim to test GPU drawing.
- Native capture of the isolated GUI check returned a blank window, so visual/DPI
  acceptance is **not certified**. `tests/blender_preview_gui.py` provides an
  opt-in factory-startup offline check; `docs/MANUAL_TESTING.md` lists the remaining
  interaction checks. Only Blender 5.2.2 was executed; later versions were not.

## Remaining limitations and follow-up

`urllib` cannot safely preempt DNS resolution or an active socket call. Cancelled
work is discarded and stops before its next request; a new view on the *same*
provider may still wait for that provider's current socket call. Map and Aerial
have independent workers, so one provider cannot hold the other behind it. Socket
and overall budgets are cooperative, not a hard OS-level wall-clock deadline.

The live USGS service still needs a successful catalog/export retest when it
recovers. Do not remove coverage validation or substitute a different source
silently. Connection reuse or modest tile concurrency could be evaluated against
real interactive measurements later; no dependency or parallel tile downloader
was introduced here. First-time driver initialization and individual Blender
decode/upload calls can exceed the batch budget. DPI/layout and long real-world
pan/zoom sessions remain manual acceptance work.
