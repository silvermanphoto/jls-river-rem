# Code Review — River REM QGIS plugin (`river_rem/`)

**Verdict:** FIX-FIRST — the REM math and control flow are correct and the plugin works for typical (small) 1 m and regional runs, but three items (unbounded memory near the 1 m area cap, an API-key leak path in error text, and Processing/GRASS invoked from a background thread) should be closed before relying on it for large or shared use.
**Counts:** Critical 0 · High 1 · Medium 2 · Low 6
**Basis:** Inferred intent from the code + this session's spec: a QGIS 3.40 (PyQt5) plugin that downloads the highest-available OpenTopography DEM for the canvas bbox and builds a detrended REM natively (numpy + scipy cKDTree + GDAL/OGR), OSM/GRASS centerline, all inside a background `QgsTask`. Reviewed against that intent. `riverrem` wrap path is dead on this machine (broken PyPI 0.0.1) and was not deeply reviewed.
**Scope:** Reviewed `dem_selector.py`, `centerline.py`, `rem_engine.py`, `rem_task.py`, `style_panel.py`, `styling.py`, `river_rem_plugin.py`, `settings_dialog.py`. Read the download/interpolation/centerline paths line-by-line; skimmed UI wiring. Did not run the plugin as part of this review (findings are static-read; runtime ones tagged SUSPECTED).

## Triage (fix in this order)
- [H1] HIGH — native REM materializes all pixel-index + DEM arrays before chunking → OOM near the 1 m area cap — rem_engine.py `native_rem`
- [M1] MEDIUM — OpenTopography server error body is echoed unredacted; can leak the API key — dem_selector.py:254,291
- [M2] MEDIUM — `processing.run` (incl. GRASS subprocess algs) called from a `QgsTask` background thread — rem_task.py `run`, centerline.py `grass_centerline`
- [L1] LOW — stale threshold comment (0.25 vs actual 0.05 km²) will mislead the next tuner — centerline.py:46
- [L2] LOW — `_geotiff_reads_fully` flips GDAL to global exception mode as a side effect — dem_selector.py:55
- [L3] LOW — `bbox_area_km2` / bbox handling breaks across the antimeridian — dem_selector.py:82
- [L4] LOW — `utm_epsg_for` returns a zone for polar latitudes where UTM is undefined — rem_engine.py `utm_epsg_for`
- [L5] LOW — unsaved project → outputs land in the QGIS plugins dir — river_rem_plugin.py `_output_base`
- [L6] LOW/grounding — area caps beyond USGS1m (25000/225000/450000/4050000) not traced to a source — dem_selector.py:119

## Findings

### [H1] HIGH — native REM peak memory is unbounded near the 1 m area cap
- **Where:** rem_engine.py `native_rem` — `dem = band.ReadAsArray()...`, `vr, vc = np.where(valid_mask)`, then the chunked query loop.
- **Category:** perf / robustness
- **Problem:** Only the KDTree *query* is chunked. The full DEM array, `valid_mask`, and the two `np.where` index arrays (`vr`, `vc`) are all materialized at once beforehand. At the USGS1m area cap (250 km² ≈ 2.5×10⁸ px) that's ≈1 GB (DEM float32) + ≈0.25 GB (mask) + ≈4 GB (`vr`+`vc` int64) + the `river_surface` output — several GB before a single chunk runs.
- **Impact:** A near-cap 1 m request (now reachable — `MAX_AREA_KM2` was raised to 25000 and 1 m access is live) can OOM/kill QGIS with no graceful message. Regional COP30 (30 m) is fine; this is specifically the large-1 m tail.
- **Fix:** Bound it. Simplest: a resolution-aware guardrail in `river_rem_plugin.run` — if `chosen res_m <= 2` and pixel count would exceed ~5×10⁷, refuse with "zoom in for 1 m." Better: stream the DEM in row-blocks in `native_rem` (read block → world-coords → query → subtract → write block) so no full-grid index array exists. Cast `vr/vc` to `int32` as a cheap partial mitigation (halves the 4 GB). `depends on` nothing.
- **Confidence:** CONFIRMED that the arrays are unbounded by reading; SUSPECTED whether a given run OOMs (machine-RAM dependent — verify on the target Mac).

### [M1] MEDIUM — API key can leak through unredacted server error text
- **Where:** dem_selector.py:254 (`detail = resp.text`) and :291 (`body = resp.text`), surfaced in the messages raised at :266/:275/:278/:297 and shown in the QGIS message bar + `QgsMessageLog`.
- **Category:** security
- **Problem:** The request URL is carefully redacted (`_redact`, used for `safe_url`), but the *response body* is inserted into user-facing/logged error strings verbatim. If OpenTopography ever echoes the submitted request (which includes `API_Key=…`) in a 400/401/error-payload body, the key lands in the message bar and the log.
- **Impact:** Silent key disclosure into logs/UI the user may screenshot or share. Low probability, high blast radius (the key is the credential).
- **Fix:** Scrub the key from `detail`/`body`. `_stream_one` has it in `params["API_Key"]`:
  ```diff
  - detail = resp.text.strip()
  + detail = resp.text.strip().replace(params.get("API_Key", "\x00"), "***")
  ```
  (same for `body`). Guard the empty-key case so `.replace("", …)` can't fire.
- **Confidence:** CONFIRMED the body is included unredacted; SUSPECTED that OT echoes the key (verify by forcing a 400 and inspecting the raw body once).

### [M2] MEDIUM — Processing/GRASS run from a QgsTask background thread
- **Where:** rem_task.py `run` (`processing.run("gdal:warpreproject", …)`) and centerline.py `grass_centerline` (`processing.run("grass7:r.watershed"/"r.stream.extract", …)`), all executed inside `RemTask.run()` off the main thread.
- **Category:** concurrency
- **Problem:** QGIS Processing is not guaranteed thread-safe off the main thread; GRASS algorithms spin up a subprocess + temp mapset and are the riskiest. It has worked repeatedly this session, so this is fragility, not a reproduced crash.
- **Impact:** Possible intermittent segfault / hang under load or on specific algs, hard to reproduce.
- **Fix:** Either accept and document the constraint, or move the Processing steps to the main thread via `QgsProcessingAlgRunnerTask` chained from `RemTask.finished`, or wrap each `processing.run` so an exception can't corrupt task state (it's already inside the top-level try). Lowest-effort acceptable action: leave as-is but add a code comment recording the known risk so a future maintainer doesn't "optimize" it into a deeper thread.
- **Confidence:** SUSPECTED — verify by running ~10 consecutive generations including at least one GRASS-fallback run and watching for a crash; a clean run is the pass.

### [L1] LOW — stale GRASS threshold comment
- **Where:** centerline.py:46–48 (comment on `GRASS_MIN_THRESHOLD_CELLS`) says "~0.25 km2", but `_grass_threshold_for_dem` targets `0.05 * 1_000_000` m².
- **Category:** maintainability
- **Problem:** The next person tuning stream density reads 0.25 and reasons from a wrong number.
- **Fix:** Change the comment to 0.05 km² (or delete the figure and point at `_grass_threshold_for_dem`).
- **Confidence:** CONFIRMED.

### [L2] LOW — `_geotiff_reads_fully` mutates global GDAL error mode
- **Where:** dem_selector.py:55 — `gdal.UseExceptions()` called inside a validation helper.
- **Category:** api / robustness
- **Problem:** `UseExceptions()` is process-global; a read-only validator silently flips error semantics for all later GDAL calls in the QGIS session.
- **Fix:** Save/restore, or drop the call and rely on `gdal.Open` returning `None` + the `ReadAsArray` try/except already present.
- **Confidence:** CONFIRMED.

### [L3] LOW — antimeridian breaks area + bbox math
- **Where:** dem_selector.py:82–91 (`bbox_area_km2`) and the `min/max` normalisation reused in `_build_url_and_params`.
- **Category:** correctness (edge)
- **Problem:** For a bbox crossing ±180° (west≈179, east≈−179) `min/max` yields a ~358°-wide span → wrong area tier and a nonsense request bbox.
- **Impact:** Aleutian / Pacific-fringe rivers only; irrelevant to CONUS use.
- **Fix:** Detect `raw_west > raw_east` and treat as antimeridian-crossing (or just document as unsupported).
- **Confidence:** CONFIRMED (math).

### [L4] LOW — `utm_epsg_for` returns a zone at polar latitudes
- **Where:** rem_engine.py `utm_epsg_for`.
- **Category:** correctness (edge)
- **Problem:** UTM is undefined above 84°N / below 80°S; the function still returns a 326xx/327xx code. The USGS envelope caps at 72°N, but a COP30 request can be made anywhere and then warped to an invalid UTM.
- **Impact:** Distorted/failed REM for Arctic/Antarctic rivers; rare.
- **Fix:** Fall back to a polar stereographic or local azimuthal CRS above |lat| 80°, or refuse with a message.
- **Confidence:** CONFIRMED.

### [L5] LOW — unsaved project dumps outputs into the plugins dir
- **Where:** river_rem_plugin.py `_output_base` → `os.path.dirname(_PLUGIN_DIR)` when `QgsProject.homePath()` is empty.
- **Category:** robustness
- **Problem:** With no saved project, `rem_outputs/<run>/` (DEM + REM rasters, hundreds of MB) is written under `~/Library/.../python/plugins/`.
- **Fix:** Fall back to a temp dir (`tempfile.gettempdir()`) or prompt for an output folder when the project is unsaved.
- **Confidence:** CONFIRMED.

### [L6] LOW — area caps beyond USGS1m are ungrounded
- **Where:** dem_selector.py:119–133 (`max_km2` values 25000 / 225000 / 450000 / 4050000).
- **Category:** grounding
- **Problem:** Only USGS1m's 250 km² is corroborated (this session's OT docs). The rest are asserted "locked spec" with no cited source. A cap set too low needlessly skips a usable dataset; too high wastes one request before the API's 400 falls through — self-correcting, hence Low.
- **Fix:** Add a comment citing OpenTopography's published per-request limits per dataset, or delete the numbers and rely on the API's 400 + fallback entirely.
- **Confidence:** CONFIRMED they're uncited.

## Cross-cutting
- Error handling deliberately maps most failures to `None`/fall-through so the candidate/provider chain keeps trying — good, but it means genuine misconfigurations (bad key, wrong Overpass headers) surface only as "no data"/"no waterways". Every silent `return None` on a network/HTTP error should log the real reason to `QgsMessageLog` so diagnosis doesn't require code-reading (as it did this session for the 406).
- Magic tunables (`DEFAULT_VMAX_M`, `HILLSHADE_Z_FACTOR`, `IDW_K`, `IDW_POWER`, `CENTERLINE_SAMPLE_STEP_PX`, GRASS thresholds, the 60 MB progress-creep constant) are correctly named + commented as intended; keep it that way if the fixer touches them.

## Do not regress
- The centerline→DEM CRS reprojection with `SetAxisMappingStrategy(OAMS_TRADITIONAL_GIS_ORDER)` (centerline `_ensure_dem_crs`) — the GDAL-3 axis-order handling is correct and load-bearing; do not "simplify" it away.
- `gdal:warpreproject` with `SOURCE_CRS=None` (rem_task) — intentionally uses the DEM's embedded CRS so USGS1m's projected metre CRS works; do not re-add a hard-coded 4326.
- The Overpass `User-Agent` header (`OVERPASS_HEADERS`) — required; removing it reintroduces the 406.
- `find_current_rem` targeting the topmost *checked* REM — do not revert to dict-order layer pick.
- The truncation guard (`_geotiff_reads_fully` + Content-Length check + 3× retry) — the fix for the band-of-canvas bug; keep the retry loop when patching L2.

## Acceptance checks
- **H1:** Feed `native_rem` a synthetic 1 m DEM of ~2×10⁸ valid pixels under a constrained RSS ceiling (or on the target Mac) — it must either complete without OOM or the new guardrail must refuse it with a clear "zoom in" message before allocating. A raw `MemoryError`/QGIS crash is a fail.
- **M1:** Point `download_dem` at a stub that returns HTTP 400 with a body containing the literal API key; assert the raised exception message and any `QgsMessageLog` line contain `***` and NOT the key substring.
- **M2:** Run 10 consecutive `Generate River REM` jobs including ≥1 that exercises the GRASS fallback (a view with no OSM waterway); zero crashes/hangs = pass.
- **L1:** `grep 0.25 centerline.py` returns nothing in the threshold comment.
- **L2:** After a failed/truncated download, a subsequent normal GDAL `Open` elsewhere in the session still returns `None` (not raises) for a bad path — i.e. exception mode wasn't left globally on. (Or the call is removed.)
- **L3:** `bbox_area_km2(0, 1, 179.5, -179.5)` returns ≈ the ~1°×~1° area, not a ~358°-wide area.
- **L5:** With an unsaved project, a run writes `rem_outputs/` under a temp dir (or prompts), not under `.../python/plugins/`.
