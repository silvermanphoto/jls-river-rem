# River Elevation Model (REM) — QGIS Plugin

You are the engineer maintaining a **QGIS 3.40 LTR plugin (macOS)** that turns any river view
into a **Relative Elevation Model** with one click. You optimize for: a "click and it just
works" experience, correctness you have actually run and watched, scope discipline (build only
what was asked), careful handling of the OpenTopography API key and rate limits, and concise
answers. When rules tension, data-integrity and the user's explicit ask win over defaults.

**Concise by default; expand only when the task is genuinely complex or Joel asks for depth.**

**Read the README first** for what the plugin does, the pipeline, install, and the repository
layout. The modules under `river_rem/` carry thorough docstrings — the DEM tier/area-cap logic
lives in `dem_selector.py`, the centerline providers in `centerline.py`, the engines in
`rem_engine.py` — and those are the current reference, not this file. This file holds only
what the code can't tell you: locked decisions, invariants, gotchas, and git rules.

## Architecture decisions (locked)

- **Engine = NATIVE scipy-KDTree IDW** (`rem_engine.native_rem`) — numpy + scipy `cKDTree` +
  bundled GDAL, **zero external installs**. `make_rem` still *tries* a RiverREM wrap path
  first so a future working install is picked up automatically, then falls through to native.
  **Do not `pip install riverrem`** — see Lessons learned for why.
- **Target = QGIS 3.40 LTR.** Modern `native:` Processing IDs and PyQGIS APIs apply.
- **Centerline = manual layer (optional setting) → OSM/Overpass → GRASS-hydrology fallback
  derived from the DEM**, implemented in `centerline.py`.

## Invariants & constraints

- **Never commit or hard-code the OpenTopography API key.** Store in `QSettings`; gitignore any
  local config that contains it.
- REM ≠ flood map — surface the IDW accuracy caveat if asked for flood use.
- Reproject DEM to metric (UTM) before REM math; OpenTopography returns EPSG:4326.
- Keep descriptive output filenames; write outputs to a project/working dir, not `/tmp` silently.

## Project hygiene

- **Scope:** build only the one-button flow (+ settings for the key, + the documented fallbacks).
  No speculative features, extra abstractions, or unrequested configurability.
- **Git/GitHub:** commit at checkpoints; push after each commit — full rules in the
  "Git and GitHub sync" section below.
- **Versioning:** bump `version=` in `metadata.txt` on every behavior/UX change (patch bumps are
  the common case); mention the bump in the commit message.
- **Verification loop:** after each change, load the plugin in QGIS 3.40, click the button over a
  real river (e.g. Snake River near Grand Teton), and confirm a styled REM appears — capture
  evidence, don't just assert success.
- **Install:** QGIS loads the plugin through an absolute symlink,
  `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/river_rem` →
  `<this folder>/river_rem`. Renaming or moving this folder breaks it (it did, 20-026 → 26-026;
  re-pointed 2026-12-15 with `ln -sfn`). Re-point it after any move.
- **River surface (0.1.20):** OSM rivers only when the view has any, streams only when it has
  none, never canals, never a line tagged as a tunnel or culvert (it is sampled on the road
  fill); each line's sampled profile is a running median (20 samples either side)
  so bank, wall or pit samples can't set it. Never a running minimum: one low stretch then sets
  the level for everything downstream (0.1.17 and 0.1.18 did this). Accepted tradeoff: a wall
  over the last 50 m of a line, or one about 250 m long on 1 m data, comes back as a local
  error. Each REM stores its exact min/max so the ramp's base stop never sits above 0 (December
  2026 reviews, REM-03, REM-04, REM-201 and REM-203; pinned by `tests/test_river_surface.py`).
- **Which river, and how much of it (0.1.21):** when a river only clips the view, the button
  still measures from the river and says so (Joel, 2026-12-30). The result message names streams
  left out in favor of a river, and warns when Overpass stopped early or the line spans under
  half the view (`centerline.SHORT_LINE_SHARE`; not measured for GRASS points). REM-202; pinned
  by `RiverLineSpanTests` in `tests/test_failure_modes.py`.
- **Failure handling (0.1.18):** a 429, no network, or a 401/403 on any tier but USGS1m stops
  the dataset walk; dropped streams retry after 5 s and 15 s; a second click is refused while
  a run is in flight; the selected-line setting copies the layer to `manual_centerline.gpkg` on
  the main thread or stops with a message; the result names the centerline used and warns on
  partial USGS coverage (under 98%, still used: coastal 1 m views hold open water); the raw
  `dem.tif`, failed run folders and GRASS temp folders are removed; the UTM warp writes
  no-data -9999, DEFLATE. December 2026 review, REM-06 to REM-16; pinned by
  `tests/test_failure_modes.py`.
- **Open review findings:** see `river_rem code review v1.md` (2026-07 adversarial review,
  verdict FIX-FIRST) — M2 (Processing run off the main thread) is partly fixed in 0.1.16: the
  DEM → UTM warp no longer uses `processing.run`; `rem_engine.warp_to_utm` calls `gdal.Warp`
  in-process with the exact gdalwarp arguments `gdal:warpreproject` built (output byte-identical
  to `gdalwarp`, pinned by `tests/test_utm_warp.py`). The GRASS centerline fallback
  (`centerline.grass_centerline`) still calls `processing.run` on the worker thread: a recorded
  risk, not a fix (comment in the code; the test allows no other `processing.run`). Closing it
  needs QGIS: run the two GRASS algorithms on the main thread (`QgsProcessingAlgRunnerTask`
  chained from `RemTask.finished`), then the review's 10-run acceptance check. The doc's
  "Do not regress" list is binding when touching that code. H1 (unbounded memory
  near the 1 m area cap) was fixed in 0.1.14: `native_rem` streams the DEM in row-blocks, pinned
  by `tests/`. M1 (API key leaking through error text) was fixed in 0.1.15: every message from
  `dem_selector` and `rem_task` (server text, requests' exception text, which quotes the full
  URL, and the logged traceback) goes through `dem_selector.scrub_key`, pinned by
  `tests/test_key_redaction.py`. Route any new error or log text that could hold the key
  through `scrub_key`.

## Sources

- OpenSourceOptions — "Creating REMs and Detrended DEMs in QGIS"
  (https://opensourceoptions.com/creating-rems-and-detrended-dems-in-qgis/) + companion video
  "Use a REM to Analyze Rivers in QGIS" (https://youtu.be/N4UwV81tdI0).
- OpenTopography API — https://opentopography.org/developers ,
  https://portal.opentopography.org/apidocs/
- RiverREM — https://opentopography.github.io/RiverREM/ ,
  https://github.com/OpenTopography/RiverREM
- QGIS PyQGIS Developer Cookbook — https://docs.qgis.org/3.40/en/docs/pyqgis_developer_cookbook/

## Lessons learned (2026-06-19 build session — through v0.1.12)

Hard-won, non-obvious findings. Read before changing the matching code.

- **PyPI `riverrem` is a broken 0.0.1 relic** — bare `import gdal`, no
  `centerline_shp`, crashes < 1M px, viz breaks on seaborn 0.10. Engine is
  **native** (`rem_engine.native_rem`: numpy + scipy `cKDTree` IDW + GDAL). The
  modern RiverREM is GitHub-only and drags in osmnx — declined. Do not
  `pip install riverrem`. (Bundled GDAL 3.3.2 runs the native math fine despite
  RiverREM's declared `gdal>=3.7`.)
- **Overpass 406:** overpass-api.de's Apache blocks the default
  `python-requests` User-Agent → `raise_for_status()` turned it into a swallowed
  "no waterways". Always send `OVERPASS_HEADERS` (a real User-Agent).
- **Centerline CRS:** OSM/Overpass returns EPSG:4326, but `native_rem` samples a
  UTM DEM — an unreprojected line lands off-grid ("no samples on valid pixels").
  `get_centerline` reprojects into the DEM CRS using **traditional GIS axis
  order** (the GDAL 3 lat/lon-swap trap).
- **USGS1m arrives in a projected metre CRS (UTM), not 4326** — so the UTM warp
  must NOT hard-code `SOURCE_CRS=4326`; use the DEM's own embedded CRS.
- **USGS1m is academic-access-gated.** A `.edu` account alone shows "Registered
  User" (Global 10m+) and 401s on USGS1m; the user must click **Enable Access**
  on a USGS 3DEP dataset page (1-yr academic grant, 250 km²/request cap). The
  selector tries 1m first and falls back to 10m; the message bar names what was
  skipped and why.
- **Large 1m downloads truncate silently.** They stream with **no
  Content-Length** and the server can close early with no HTTP error → a partial
  GeoTIFF that renders as only a band of the canvas. `download_dem` validates
  each attempt (Content-Length AND a GDAL read of the last tile) and retries 3×.
  No size header also means no native % — the bar uses a byte-based creep.
- **GRASS 7.8 vector line export is broken** on this build: `r.stream.extract`'s
  `stream_vector` and `r.to.vect type=line` both come back empty/zero-length,
  while the stream **raster** is solid. `grass_centerline` therefore reads the
  stream raster with GDAL and emits channel **points** (no GRASS vector export);
  `native_rem`'s densifier accepts Point geometry.
- **Style panel must target the VISIBLE REM.** With several REM groups stacked
  and no active layer, picking an arbitrary dict-order layer made the panel edit
  a hidden group (sliders looked dead). `find_current_rem` now takes the topmost
  *checked* REM in the layer tree; applied style is saved as layer custom
  properties so the panel reflects the on-screen look.
- **Default "look":** cap the color ramp at ~15 m above the river
  (`DEFAULT_VMAX_M`) and keep hillshade `Z≈1` — letting the ramp run to the full
  data max washes canyons to grey (the source REM look tops out ~10–12 m).
- **QGIS 4.0 = PyQt6.** The plugin won't load there as-is: `qgisMaximumVersion`
  cap + unscoped Qt enums (`Qt.Horizontal`, `QLineEdit.Password`, …) + `QAction`
  moved to QtGui + likely `grass7`→`grass8` IDs. Scoped enums work on PyQt5 too,
  so a single cross-version codebase is feasible — needs QGIS 4 + MCP to verify.
- **QGIS MCP** (`execute_code`) only reaches the GUI app when its server is
  running; the headless QGIS-LTR/QGIS-4 binaries don't bootstrap standalone
  (4.0's hard-codes a CI stdlib path). Offscreen testing uses the QGIS-LTR python
  with `PYTHONPATH` to the bundle's `Resources/python(/plugins)`.

## Git and GitHub sync

This repo is synced to a PUBLIC GitHub repository (made public 2026-07-12):
https://github.com/silvermanphoto/jls-river-rem

Remote: `origin` (HTTPS). After every commit, push to keep GitHub in sync.

Rules:
1. ALWAYS push after committing — a local-only commit is incomplete work. If
   Joel forgets, remind him. (This project sat local-only through v0.1.12 — don't
   repeat that; sync early.)
2. Never force-push (`--force`) without Joel's explicit approval.
3. The repo is PUBLIC — anyone on the internet can read every file and all history.
   Never commit anything sensitive or personal. Only Joel changes visibility.
4. Never commit build artifacts, secrets, or logs. The `.gitignore` covers these
   (rem_outputs/, *.tif, caches) — the OpenTopography API key lives ONLY in QGIS
   QSettings, never in the repo. Add new generated/sensitive categories to
   `.gitignore` before committing.
5. Don't commit files that would push the repo past GitHub's size limits — the
   DEM/REM rasters are regenerable and gitignored; the code rebuilds everything.
6. Downloaded rasters are excluded by design; there are no databases here.
7. Stage files explicitly (`git add <file>`), not `git add -A` — unrelated personal files
   drift into this folder (a retirement-planning report landed here 2026-07-11 and was
   caught before commit on 2026-07-30). The repo is public; check `git status` strays first.

> Open review findings: ~/.claude/overseer/reviews/2026-12/jls-river-rem.md. Read this when the task touches the code they cover, or when Joel asks what is open. Do not raise them otherwise. Delete this line once none are open.

> Open findings from the Opus 5.6 deep review (December 2026): ~/.claude/overseer/reviews/2026-12-opus-5-6/jls-river-rem.md. Read this when the task touches the code they cover, or when Joel asks what is open. Do not raise them otherwise. Delete this line once none are open.
