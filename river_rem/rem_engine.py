# -*- coding: utf-8 -*-
"""
rem_engine.py — core REM (Relative Elevation Model / detrended DEM) computation.

Two code paths, with automatic fallback:

  1. WRAP path: try to drive OpenTopography's RiverREM package
     (``riverrem.REMMaker``). matplotlib is forced to the headless "Agg"
     backend *before* RiverREM is imported so nothing tries to open a GUI
     window from inside the QGIS background task. ``workers=1`` keeps RiverREM
     from spawning nested process pools (which can deadlock inside a QgsTask).

  2. NATIVE path: a self-contained reimplementation of the REM math using only
     libraries already bundled in QGIS (numpy, scipy, osgeo.gdal). This runs
     automatically whenever the wrap path can't be imported or raises.

The native path is the expected default on this machine: the only ``riverrem``
on PyPI is a broken 0.0.1 relic (bare ``import gdal`` GDAL-2 imports, an
unconditional ``import osmnx``, no ``centerline_shp`` parameter, a sub-1M-pixel
crash, and a viz step that breaks on QGIS's seaborn 0.10). ``make_rem`` tries
the wrap path only when a ``riverrem`` package is installed, so a future,
working RiverREM install is used automatically if present.

Public API (keep signatures stable — other modules call these):
    utm_epsg_for(lon, lat) -> int
    warp_to_utm(src_path, dst_path, epsg) -> str
    make_rem(dem_utm_path, centerline_shp, out_dir, progress_cb=None) -> dict
        returns {"rem_tif": str, "viz_tif": str|None, "engine": str}

All heavy work is intended to be called from QgsTask.run(); this module never
touches QgsProject / layers / the GUI.
"""

import os
import math

import numpy as np
from osgeo import gdal, ogr

# Fail loudly at import time on a truly broken GDAL python binding, but let
# scipy be imported lazily inside native_rem so this module still imports for a
# py_compile / smoke check even in an odd environment.
gdal.UseExceptions()


# --------------------------------------------------------------------------- #
# UTM zone helper
# --------------------------------------------------------------------------- #
def utm_epsg_for(lon, lat):
    """Return the EPSG code of the UTM zone containing (lon, lat).

    Northern hemisphere -> 326xx, southern -> 327xx, where xx is the 1..60 UTM
    zone number. Longitude is normalized into [-180, 180) first so antimeridian
    inputs still land in a valid zone (the caller warns on polar/antimeridian
    edge cases; this just never returns a nonsense code).
    """
    # Normalize longitude to [-180, 180).
    lon = ((float(lon) + 180.0) % 360.0) - 180.0
    # UTM zones are 6 deg wide starting at -180; zone 1 = [-180,-174).
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    if zone < 1:
        zone = 1
    elif zone > 60:
        zone = 60
    base = 32600 if float(lat) >= 0.0 else 32700
    return base + zone


# --------------------------------------------------------------------------- #
# DEM -> UTM reprojection (in-process GDAL, safe off the main thread)
# --------------------------------------------------------------------------- #
def utm_warp_args(epsg):
    """The gdalwarp arguments for the DEM -> UTM reprojection.

    These are exactly the arguments QGIS 3.40's ``gdal:warpreproject`` built
    for the parameters the plugin used to pass it (SOURCE_CRS None, bilinear,
    no NODATA, no resolution, no extent, keep the data type, no creation
    options, GeoTIFF output): QGIS ran ``gdalwarp -overwrite -t_srs EPSG:N
    -r bilinear -of GTiff <in> <out>``. There is deliberately no ``-s_srs``:
    the DEM's own embedded CRS is used, so USGS1m (which arrives in a
    projected metre CRS) works. Do not add a hard-coded 4326 here.

    Two additions since (December 2026 review): ``-dstnodata -9999``, so the
    empty wedge-shaped corners of a reprojected geographic DEM are marked
    empty even when the source carries no no-data value (without it GDAL
    fills them with 0, which reads as ground at sea level; REM-12); and
    DEFLATE compression with tiling, which shrank one run's 387 MB
    uncompressed copy (REM-11). No predictor: PREDICTOR=3 rejects the
    integer DEMs (SRTMGL3 is Int16).
    """
    return ["-overwrite", "-t_srs", "EPSG:%d" % int(epsg),
            "-r", "bilinear", "-dstnodata", "%g" % UTM_NODATA,
            "-of", "GTiff",
            "-co", "COMPRESS=DEFLATE", "-co", "TILED=YES"]


# Empty-cell value written by the UTM warp (REM-12).
UTM_NODATA = -9999.0


def warp_to_utm(src_path, dst_path, epsg):
    """Reproject ``src_path`` to UTM ``epsg`` (bilinear) into ``dst_path``.

    Runs GDAL's own warper in-process (``gdal.Warp``, the library function the
    ``gdalwarp`` program calls) with ``utm_warp_args``. It replaces
    ``processing.run("gdal:warpreproject", ...)``, because RemTask.run() is on
    a background QgsTask thread and QGIS Processing is not safe to call there
    (code review v1, M2). gdal.Warp needs no Processing framework and is safe
    to call from a worker thread on datasets that thread opened itself. With
    the same arguments it writes the same file the algorithm wrote; the
    parity test in tests/test_utm_warp.py compares the two byte for byte.

    Raises RuntimeError when GDAL fails or writes nothing.
    """
    ds = gdal.Warp(dst_path, src_path, options=utm_warp_args(epsg))
    if ds is None:  # only when GDAL exceptions are off
        raise RuntimeError(
            "gdal.Warp returned no dataset: %s" % gdal.GetLastErrorMsg())
    ds = None  # close: flushes the GeoTIFF to disk
    if not os.path.exists(dst_path):
        raise RuntimeError("gdal.Warp wrote no output file.")
    return dst_path


# --------------------------------------------------------------------------- #
# Public entry point: try RiverREM, fall back to native
# --------------------------------------------------------------------------- #
def make_rem(dem_utm_path, centerline_shp, out_dir, progress_cb=None):
    """Build a REM from a UTM-projected DEM and a centerline shapefile.

    Tries the RiverREM wrap path first; on ImportError or *any* runtime error
    it falls back to the native scipy-KDTree IDW implementation. The native
    path always produces a usable REM as long as numpy/scipy/gdal are present
    (they are bundled in QGIS), so make_rem only raises if the native path
    itself fails (e.g. an unreadable DEM or an empty centerline).

    Args:
        dem_utm_path:   path to the DEM already reprojected to a metric UTM CRS.
        centerline_shp: path to a LineString shapefile (river centerline) in the
                        same CRS as the DEM. Required — we always supply it
                        (osmnx is bypassed upstream).
        out_dir:        directory to write outputs into.
        progress_cb:    optional callable(percent_float_0_100) for progress.

    Returns:
        dict: {"rem_tif": <path>, "viz_tif": <path or None>, "engine": "riverrem"|"native"}
    """
    os.makedirs(out_dir, exist_ok=True)

    def _progress(p):
        if progress_cb is not None:
            try:
                progress_cb(float(p))
            except Exception:
                # Progress reporting must never break the computation.
                pass

    _progress(1.0)

    # Without a riverrem package, go straight to the native engine: the wrap
    # path below would switch matplotlib's backend for the whole QGIS session
    # (closing other plugins' figures) only to fail on the import (December
    # 2026 review, REM-16).
    import importlib.util
    try:
        has_riverrem = importlib.util.find_spec("riverrem") is not None
    except (ImportError, ValueError):
        has_riverrem = False
    if not has_riverrem:
        return native_rem(
            dem_utm_path, centerline_shp, out_dir, progress_cb=progress_cb
        )

    # ----- Path 1: wrap RiverREM -------------------------------------------- #
    try:
        # Force a headless matplotlib backend BEFORE riverrem (or anything it
        # pulls in) imports pyplot, so no GUI window is attempted from the
        # background task. Wrapped in its own try so a missing matplotlib just
        # routes us to the native path rather than crashing.
        import matplotlib
        matplotlib.use("Agg")

        from riverrem.REMMaker import REMMaker  # may ImportError on broken pkg

        _progress(5.0)

        # The modern RiverREM signature. ``centerline_shp`` bypasses osmnx.
        rem_maker = REMMaker(
            dem=dem_utm_path,
            out_dir=out_dir,
            centerline_shp=centerline_shp,
            workers=1,  # never spawn nested pools inside a QgsTask
        )

        rem_maker.make_rem()
        _progress(70.0)

        # make_png=False -> we only want the GeoTIFF hillshade-color blend;
        # QGIS styles the raw REM itself.
        rem_maker.make_rem_viz(make_png=False)
        _progress(95.0)

        rem_tif = _find_output(out_dir, dem_utm_path, "_REM.tif")
        viz_tif = _find_output(out_dir, dem_utm_path, "_hillshade-color.tif")

        if rem_tif is None:
            # RiverREM "succeeded" but produced nothing we can find — treat as a
            # failure and fall through to the native path.
            raise RuntimeError("RiverREM produced no _REM.tif output")

        _progress(100.0)
        return {"rem_tif": rem_tif, "viz_tif": viz_tif, "engine": "riverrem"}

    except Exception:
        # ImportError (no/broken riverrem) or any runtime error -> native path.
        # We intentionally swallow the specific exception here; the native path
        # is the supported default and will report its own errors if it fails.
        _progress(5.0)
        return native_rem(
            dem_utm_path, centerline_shp, out_dir, progress_cb=progress_cb
        )


# --------------------------------------------------------------------------- #
# Native REM implementation (numpy + scipy.spatial.cKDTree IDW + gdal)
# --------------------------------------------------------------------------- #
#
# Tunable knobs — Joel iterates by number, so these are plain named constants,
# not buried in calc() chains.
#
# Where these differ from RiverREM. Checked 2026-12-24 against
# riverrem/REMMaker.py at commit b6e81d6 (2025-04-16),
# https://github.com/OpenTopography/RiverREM/blob/main/riverrem/REMMaker.py
# (December 2026 review, REM-14). Any change to the values goes to Joel with
# before-and-after pictures of one run.
#
# Spacing (in DEM pixels) between samples taken along the centerline: a fixed
# spacing chosen for this plugin, with no outside source. RiverREM instead
# spreads at most interp_pts = 1,000 samples over the whole river length, so
# its spacing grows with the river. Here every 5 px, plus every vertex of the
# line, is a sample.
CENTERLINE_SAMPLE_STEP_PX = 5.0
# k nearest centerline samples used in the IDW interpolation of river-surface
# elevation. A fixed value chosen for this plugin. RiverREM estimates k per
# river (estimate_k: 2% of the sampled river pixels times 1 + 4*tanh(sinuosity
# - 1), clamped to 5..100). With samples every 5 px, 20 neighbors span at most
# about 100 px of river, so one bad sample (a bridge deck) weighs more here.
IDW_K = 20
# IDW power. 1.0 is RiverREM's own: its interp_river_elev weights by
# 1 / distance ("IDW with power = 1").
IDW_POWER = 1.0
# Small offset added to distances so a query point coincident with a sample
# doesn't divide by zero. Plugin-specific. (RiverREM's eps = 0.1 is a different
# thing: the error tolerance of its approximate KD-tree query.)
IDW_EPS = 1e-6
# Pixels per block of the native engine. Bounds peak memory: the DEM is read,
# interpolated and written one row-block of about this many pixels at a time,
# and each IDW query holds only (chunk x k) distance/index/weight arrays. No
# array the size of the whole grid is ever built, so a near-cap 1 m request
# (USGS1m, 250 km2 = 2.5e8 px) needs no more RAM than a small one. Measured
# peak at 1e6 and k=20: about 0.95 GB of numpy arrays (mostly the float64
# query temporaries), whatever the grid size; the cost scales with this value.
NATIVE_CHUNK_PIXELS = 1_000_000


def native_rem(dem_utm_path, centerline_shp, out_dir, progress_cb=None):
    """In-house REM: sample DEM along the centerline, IDW-interpolate the river
    surface across the whole grid with a scipy cKDTree, subtract from the DEM.

    Uses only QGIS-bundled libraries (numpy, scipy, osgeo.gdal). Writes
    ``<demstem>_REM.tif`` (Float32, same grid/CRS as the input DEM, NoData
    preserved). ``viz_tif`` is None — QGIS applies the pseudocolor itself.

    Memory: the DEM is streamed in full-width row-blocks of about
    NATIVE_CHUNK_PIXELS pixels (read block -> world coords -> query ->
    subtract -> write block), so peak memory does not grow with the grid size
    (code review v1, H1). The result is identical to interpolating the whole
    grid at once: every pixel's IDW query is independent of its neighbours.

    Returns:
        dict: {"rem_tif": <path>, "viz_tif": None, "engine": "native"}
    """
    from scipy.spatial import cKDTree  # bundled in QGIS; lazy import

    def _progress(p):
        if progress_cb is not None:
            try:
                progress_cb(float(p))
            except Exception:
                pass

    # ----- 1. Open the DEM grid (metadata only; pixels are streamed) ------- #
    ds = gdal.Open(dem_utm_path, gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError("native_rem: cannot open DEM %r" % dem_utm_path)

    band = ds.GetRasterBand(1)
    nx = ds.RasterXSize
    ny = ds.RasterYSize
    gt = ds.GetGeoTransform()       # (ox, px_w, rot1, oy, rot2, px_h)
    proj = ds.GetProjection()
    nodata = band.GetNoDataValue()
    _progress(15.0)

    # Pixel size (metres, since DEM is UTM). gt[1] is +west->east, gt[5] is
    # negative (north->south); use magnitudes.
    px_w = abs(gt[1])
    px_h = abs(gt[5])
    pixel_size = (px_w + px_h) / 2.0
    if pixel_size <= 0:
        pixel_size = 1.0  # degenerate guard; shouldn't happen for a real DEM

    # ----- 2. Sample DEM elevations along the centerline ------------------- #
    # World-coordinate sample points, densified along every line segment at
    # ~CENTERLINE_SAMPLE_STEP_PX pixel spacing.
    sample_xy, sample_line = _densify_centerline(
        centerline_shp, step_m=CENTERLINE_SAMPLE_STEP_PX * pixel_size,
        with_line_ids=True,
    )
    if sample_xy.shape[0] == 0:
        ds = None
        raise RuntimeError("native_rem: centerline produced no sample points")

    _progress(30.0)

    # Convert world XY -> array (row, col), then read DEM elevation there.
    inv_gt = gdal.InvGeoTransform(gt)
    if inv_gt is None:
        ds = None
        raise RuntimeError("native_rem: DEM geotransform is not invertible")

    cols = np.floor(inv_gt[0] + inv_gt[1] * sample_xy[:, 0] + inv_gt[2] * sample_xy[:, 1]).astype(int)
    rows = np.floor(inv_gt[3] + inv_gt[4] * sample_xy[:, 0] + inv_gt[5] * sample_xy[:, 1]).astype(int)

    # Keep only samples that fall inside the grid AND on a valid DEM pixel.
    # The elevations are read block by block, never as one whole-grid array.
    in_grid = (cols >= 0) & (cols < nx) & (rows >= 0) & (rows < ny)
    s_xy = sample_xy[in_grid]
    s_line = sample_line[in_grid]
    s_rows = rows[in_grid]
    s_cols = cols[in_grid]
    block_rows = _block_rows(nx)
    sample_z, on_valid = _read_dem_samples(
        band, s_rows, s_cols, nodata, block_rows
    )
    s_xy = s_xy[on_valid]
    sample_z = sample_z[on_valid]
    s_line = s_line[on_valid]
    # A water surface only falls downstream: a raw DEM cell under a line that
    # sits on a bank or canyon wall must not raise the river surface there.
    sample_z = _monotonic_profiles(sample_z, s_line)

    if s_xy.shape[0] == 0:
        ds = None
        raise RuntimeError(
            "native_rem: no centerline samples fell on valid DEM pixels"
        )

    _progress(45.0)

    # ----- 3-5. Stream: read block -> IDW river surface -> REM -> write ---- #
    # Build the KDTree on river-surface sample positions, then, one row-block
    # at a time, query every valid DEM pixel for its k nearest samples,
    # inverse-distance-weight their elevations, subtract that river surface
    # from the DEM and write the block. Only one block of pixels and one
    # NATIVE_CHUNK_PIXELS x k query exist at once.
    tree = cKDTree(s_xy)

    k = int(min(IDW_K, s_xy.shape[0]))
    if k < 1:
        k = 1

    out_nodata = -9999.0
    stem = os.path.splitext(os.path.basename(dem_utm_path))[0]
    rem_tif = os.path.join(out_dir, "%s_REM.tif" % stem)

    driver = gdal.GetDriverByName("GTiff")
    out_ds = driver.Create(
        rem_tif, nx, ny, 1, gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "TILED=YES"],
    )
    try:
        out_ds.SetGeoTransform(gt)
        out_ds.SetProjection(proj)
        out_band = out_ds.GetRasterBand(1)
        out_band.SetNoDataValue(out_nodata)

        # Whole output tiles per block where the block is tall enough, so
        # GDAL writes each compressed tile once.
        tile_h = out_band.GetBlockSize()[1]
        block_rows = _block_rows(nx, tile_h)
        chunk = int(NATIVE_CHUNK_PIXELS)

        # Exact statistics, gathered as the blocks stream past. GDAL's own
        # approximate statistics sample a few tiles and can miss the river,
        # which put the color ramp out of order (code review 2026-12, REM-04).
        st_n = 0
        st_min = math.inf
        st_max = -math.inf
        st_sum = 0.0
        st_sumsq = 0.0

        for row0 in range(0, ny, block_rows):
            h = min(block_rows, ny - row0)
            dem = band.ReadAsArray(0, row0, nx, h).astype("float32")
            valid = _valid_mask(dem, nodata)
            rem = np.full((h, nx), out_nodata, dtype="float32")

            vr, vc = np.nonzero(valid)     # block-local row/col of valid pixels
            for start in range(0, vr.shape[0], chunk):
                end = min(start + chunk, vr.shape[0])
                br = vr[start:end]
                cc = vc[start:end]
                rc = br + row0             # grid row
                # Pixel-centre world coords for this chunk (rotation-free DEMs).
                qx = gt[0] + (cc + 0.5) * gt[1] + (rc + 0.5) * gt[2]
                qy = gt[3] + (cc + 0.5) * gt[4] + (rc + 0.5) * gt[5]
                q_xy = np.column_stack([qx, qy])

                # scipy 1.5.x uses n_jobs=; newer renamed it workers=.
                # _kdtree_query tries both, then neither — works across the
                # scipy versions QGIS ships.
                dist, idx = _kdtree_query(tree, q_xy, k)
                if k == 1:
                    dist = dist[:, None]
                    idx = idx[:, None]

                w = 1.0 / np.power(dist + IDW_EPS, IDW_POWER)  # inverse-distance
                neigh_z = sample_z[idx]                        # (chunk, k)
                river_surface = (np.sum(w * neigh_z, axis=1)
                                 / np.sum(w, axis=1)).astype("float32")

                # REM = DEM - interpolated river surface.
                rem[br, cc] = (dem[br, cc] - river_surface).astype("float32")

            out_band.WriteArray(rem, 0, row0)

            vals = rem[valid].astype("float64")
            if vals.size:
                st_n += vals.size
                st_min = min(st_min, float(vals.min()))
                st_max = max(st_max, float(vals.max()))
                st_sum += float(vals.sum())
                st_sumsq += float(np.dot(vals, vals))

            # Progress across the streamed sweep: 45% -> 95%.
            _progress(45.0 + 50.0 * ((row0 + h) / float(ny)))

        if st_n:
            mean = st_sum / st_n
            std = math.sqrt(max(0.0, st_sumsq / st_n - mean * mean))
            out_band.SetStatistics(st_min, st_max, mean, std)
        out_band.FlushCache()
        out_band = None
        out_ds = None
    except BaseException:
        # Never leave a half-written REM behind for the caller to load.
        out_band = None
        out_ds = None
        ds = None
        try:
            driver.Delete(rem_tif)
        except Exception:
            pass
        raise
    ds = None  # close input DEM

    _progress(100.0)
    return {"rem_tif": rem_tif, "viz_tif": None, "engine": "native"}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _valid_mask(dem, nodata):
    """Boolean mask of valid DEM pixels (not NoData and finite)."""
    if nodata is not None:
        return np.isfinite(dem) & (dem != nodata)
    return np.isfinite(dem)


def _block_rows(nx, tile_h=1):
    """Rows per streamed block: about NATIVE_CHUNK_PIXELS pixels of a grid nx
    pixels wide, at least one row, and a whole number of output tiles
    (tile_h rows) when a block is at least one tile tall."""
    rows = max(1, int(NATIVE_CHUNK_PIXELS) // max(1, int(nx)))
    if tile_h > 1 and rows >= tile_h:
        rows -= rows % tile_h
    return rows


def _read_dem_samples(band, rows, cols, nodata, block_rows):
    """Read DEM elevations at the given (row, col) pixels without loading the
    whole grid.

    Samples are grouped by row-block and each group reads only the window that
    spans its own rows and columns (at most block_rows x grid width pixels).

    Returns:
        (z, ok): float32 elevations and a boolean mask of samples on valid
        (non-NoData, finite) pixels, both in the order of ``rows``/``cols``.
    """
    n = rows.shape[0]
    z = np.zeros(n, dtype="float32")
    ok = np.zeros(n, dtype=bool)
    if n == 0:
        return z, ok
    group = rows // block_rows
    order = np.argsort(group, kind="stable")
    bounds = np.flatnonzero(np.diff(group[order])) + 1
    for sel in np.split(order, bounds):
        r = rows[sel]
        c = cols[sel]
        r0 = int(r.min())
        c0 = int(c.min())
        win = band.ReadAsArray(
            c0, r0, int(c.max()) - c0 + 1, int(r.max()) - r0 + 1
        ).astype("float32")
        vals = win[r - r0, c - c0]
        z[sel] = vals
        ok[sel] = _valid_mask(vals, nodata)
    return z, ok


def _kdtree_query(tree, query_xy, k):
    """cKDTree.query across scipy versions (workers vs n_jobs vs neither)."""
    try:
        return tree.query(query_xy, k=k, workers=-1)
    except TypeError:
        pass
    try:
        return tree.query(query_xy, k=k, n_jobs=-1)
    except TypeError:
        pass
    return tree.query(query_xy, k=k)


def _monotonic_profiles(z, line_ids):
    """Make the elevation profile of each line fall monotonically downstream.

    Samples of one line arrive in drawing order. OpenStreetMap draws waterways
    downstream; a hand-drawn line may run either way, so each line's direction
    is taken from its own samples (the median of its first quarter against
    the median of its last quarter), and each sample is replaced by the
    running minimum from the upstream end. Samples with a negative id (GRASS
    channel points, which have no order) are left as they are.
    (Code review 2026-12, REM-03.)
    """
    z = np.asarray(z, dtype="float32").copy()
    for lid in np.unique(line_ids):
        if lid < 0:
            continue
        idx = np.flatnonzero(line_ids == lid)
        if idx.size < 2:
            continue
        prof = z[idx]
        q = max(1, idx.size // 4)
        if np.median(prof[-q:]) > np.median(prof[:q]):
            # Drawn upstream: run the minimum from the far end.
            z[idx] = np.minimum.accumulate(prof[::-1])[::-1]
        else:
            z[idx] = np.minimum.accumulate(prof)
    return z


def _densify_centerline(centerline_shp, step_m, with_line_ids=False):
    """Read every LineString in the shapefile and return an (M, 2) array of
    world XY points sampled along the lines at ~step_m spacing.

    Reads with OGR (bundled). Handles LineString and MultiLineString. Always
    includes each segment's endpoints so short segments still contribute a
    sample.

    With ``with_line_ids`` it returns ``(xy, ids)``: ``ids`` gives, for each
    point, the index of the single LineString it came from, in drawing order,
    or -1 for a point geometry.
    """
    if step_m <= 0:
        step_m = 1.0

    ds = ogr.Open(centerline_shp)
    if ds is None:
        raise RuntimeError(
            "_densify_centerline: cannot open centerline %r" % centerline_shp
        )
    layer = ds.GetLayer(0)

    pts = []
    ids = []
    counter = [0]
    feat = layer.GetNextFeature()
    while feat is not None:
        geom = feat.GetGeometryRef()
        if geom is not None:
            _collect_line_points(geom, step_m, pts, ids, counter)
        feat = layer.GetNextFeature()
    ds = None

    if not pts:
        xy = np.empty((0, 2), dtype="float64")
    else:
        xy = np.asarray(pts, dtype="float64")
    if with_line_ids:
        return xy, np.asarray(ids, dtype="int64")
    return xy


def _collect_line_points(geom, step_m, out, ids=None, counter=None):
    """Recursively densify a geometry into out (list of [x,y]).

    Handles (Multi)LineString (densified at step_m) and also Point/MultiPoint —
    the GRASS DEM-derived provider supplies channel sample points directly rather
    than a polyline, and those are used as-is.
    """
    gtype = geom.GetGeometryType()
    # Normalize away the Z/M flags so 2.5D geometries are handled the same.
    flat = ogr.GT_Flatten(gtype) if hasattr(ogr, "GT_Flatten") else gtype

    if ids is None:
        ids = []
    if counter is None:
        counter = [0]

    if flat == ogr.wkbPoint:
        out.append([geom.GetX(), geom.GetY()])
        ids.append(-1)
        return

    if flat == ogr.wkbLineString:
        n = geom.GetPointCount()
        if n == 0:
            return
        start = len(out)
        prev = geom.GetPoint_2D(0)
        out.append([prev[0], prev[1]])
        for i in range(1, n):
            cur = geom.GetPoint_2D(i)
            seg_len = math.hypot(cur[0] - prev[0], cur[1] - prev[1])
            if seg_len > step_m:
                # Insert intermediate points at step_m spacing along the segment.
                n_steps = int(seg_len // step_m)
                for s in range(1, n_steps + 1):
                    t = (s * step_m) / seg_len
                    out.append([
                        prev[0] + t * (cur[0] - prev[0]),
                        prev[1] + t * (cur[1] - prev[1]),
                    ])
            out.append([cur[0], cur[1]])
            prev = cur
        ids.extend([counter[0]] * (len(out) - start))
        counter[0] += 1
    else:
        # MultiLineString / GeometryCollection — recurse into parts.
        for i in range(geom.GetGeometryCount()):
            child = geom.GetGeometryRef(i)
            if child is not None:
                _collect_line_points(child, step_m, out, ids, counter)


def _find_output(out_dir, dem_path, suffix):
    """Locate a RiverREM output file ending in `suffix` for the given DEM.

    RiverREM names outputs ``<demstem><suffix>`` (e.g. ``dem_utm_REM.tif``).
    We first look for the exact expected name, then fall back to any file in
    out_dir ending with the suffix (RiverREM versions vary the stem slightly).
    Returns an absolute path or None.
    """
    stem = os.path.splitext(os.path.basename(dem_path))[0]
    expected = os.path.join(out_dir, "%s%s" % (stem, suffix))
    if os.path.isfile(expected):
        return expected
    try:
        candidates = [
            os.path.join(out_dir, f)
            for f in os.listdir(out_dir)
            if f.endswith(suffix)
        ]
    except OSError:
        return None
    return candidates[0] if candidates else None
