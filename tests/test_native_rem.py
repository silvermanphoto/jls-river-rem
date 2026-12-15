# -*- coding: utf-8 -*-
"""Tests for the native REM engine (rem_engine.native_rem).

They cover code review v1 finding H1: native_rem used to read the whole DEM and
build whole-grid mask and pixel-index arrays before interpolating, so its peak
memory grew with the grid (several GB near the USGS1m 250 km2 cap). It now
streams the DEM in row-blocks. These tests check that

  * the output is identical to the whole-grid computation, and
  * peak memory stays flat as the grid grows.

Everything is synthetic and small: no network, no QGIS, no API key. They need
numpy, scipy and the GDAL/OGR Python bindings, the libraries QGIS bundles.

Run from the repository root with either of:
    python -m unittest discover -s tests -v
    python -m pytest tests
"""

import os
import shutil
import sys
import tempfile
import tracemalloc
import unittest

import numpy as np

try:
    from osgeo import gdal, ogr, osr
    import scipy.spatial  # noqa: F401  (native_rem imports it lazily)
    HAVE_DEPS = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_DEPS = False

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if HAVE_DEPS:
    from river_rem import rem_engine


NODATA = -9999.0
EPSG_UTM = 32612              # UTM 12N (Grand Teton area); any metric CRS works
ORIGIN_X, ORIGIN_Y = 520000.0, 4835000.0
PIXEL_M = 1.0                 # a "1 m" DEM


def _write_dem(path, nx, ny, nodata_patch=True):
    """A synthetic valley: a plane sloping downstream plus cross-valley
    relief and a little deterministic texture. Optionally a NoData block."""
    yy, xx = np.mgrid[0:ny, 0:nx].astype("float64")
    dem = (2000.0 - 0.01 * xx
           + 0.002 * (yy - ny / 2.0) ** 2 / max(ny, 1)
           + 0.5 * np.sin(xx / 7.0) * np.cos(yy / 11.0)).astype("float32")
    if nodata_patch:
        dem[ny // 5: ny // 5 + max(2, ny // 10),
            nx // 3: nx // 3 + max(2, nx // 8)] = NODATA
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(EPSG_UTM)
    ds = gdal.GetDriverByName("GTiff").Create(path, nx, ny, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((ORIGIN_X, PIXEL_M, 0.0, ORIGIN_Y, 0.0, -PIXEL_M))
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.WriteArray(dem)
    band.SetNoDataValue(NODATA)
    band.FlushCache()
    ds = None


def _write_centerline(path, nx, ny):
    """A meandering line across the valley that starts and ends outside the
    grid and crosses the NoData block, so both sample filters are exercised."""
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(EPSG_UTM)
    ds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(path)
    layer = ds.CreateLayer("centerline", srs, ogr.wkbLineString)
    line = ogr.Geometry(ogr.wkbLineString)
    for t in np.linspace(-0.1, 1.1, 60):
        col = t * nx
        row = ny * (0.25 + 0.1 * np.sin(t * 9.0)) if t < 0.5 else ny * (0.5 + 0.2 * np.sin(t * 7.0))
        line.AddPoint_2D(ORIGIN_X + col * PIXEL_M, ORIGIN_Y - row * PIXEL_M)
    feat = ogr.Feature(layer.GetLayerDefn())
    feat.SetGeometry(line)
    layer.CreateFeature(feat)
    feat = None
    ds = None


def _whole_grid_reference(dem_path, centerline_shp):
    """The pre-fix algorithm: read the whole DEM, interpolate every valid pixel
    in one pass. Used only as the expected answer on small grids."""
    from scipy.spatial import cKDTree

    ds = gdal.Open(dem_path)
    band = ds.GetRasterBand(1)
    nx, ny = ds.RasterXSize, ds.RasterYSize
    gt = ds.GetGeoTransform()
    nodata = band.GetNoDataValue()
    dem = band.ReadAsArray().astype("float32")
    ds = None
    valid = np.isfinite(dem) & (dem != nodata)

    pixel_size = (abs(gt[1]) + abs(gt[5])) / 2.0
    xy, ids = rem_engine._densify_centerline(
        centerline_shp, step_m=rem_engine.CENTERLINE_SAMPLE_STEP_PX * pixel_size,
        with_line_ids=True)
    inv = gdal.InvGeoTransform(gt)
    cols = np.floor(inv[0] + inv[1] * xy[:, 0] + inv[2] * xy[:, 1]).astype(int)
    rows = np.floor(inv[3] + inv[4] * xy[:, 0] + inv[5] * xy[:, 1]).astype(int)
    keep = (cols >= 0) & (cols < nx) & (rows >= 0) & (rows < ny)
    xy, rows, cols, ids = xy[keep], rows[keep], cols[keep], ids[keep]
    keep = valid[rows, cols]
    xy, rows, cols, ids = xy[keep], rows[keep], cols[keep], ids[keep]
    # The river surface only falls downstream along each line (REM-03).
    z = rem_engine._monotonic_profiles(dem[rows, cols], ids)

    tree = cKDTree(xy)
    k = int(min(rem_engine.IDW_K, xy.shape[0]))
    vr, vc = np.where(valid)
    qx = gt[0] + (vc + 0.5) * gt[1] + (vr + 0.5) * gt[2]
    qy = gt[3] + (vc + 0.5) * gt[4] + (vr + 0.5) * gt[5]
    dist, idx = tree.query(np.column_stack([qx, qy]), k=k)
    if k == 1:
        dist, idx = dist[:, None], idx[:, None]
    w = 1.0 / np.power(dist + rem_engine.IDW_EPS, rem_engine.IDW_POWER)
    surface = (np.sum(w * z[idx], axis=1) / np.sum(w, axis=1)).astype("float32")
    rem = np.full((ny, nx), -9999.0, dtype="float32")
    rem[vr, vc] = (dem[vr, vc] - surface).astype("float32")
    return rem


def _read(path):
    ds = gdal.Open(path)
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray()
    meta = (ds.RasterXSize, ds.RasterYSize, ds.GetGeoTransform(),
            band.GetNoDataValue(), band.DataType)
    ds = None
    return arr, meta


@unittest.skipUnless(HAVE_DEPS, "needs numpy, scipy and the GDAL/OGR bindings")
class NativeRemTests(unittest.TestCase):

    def setUp(self):
        gdal.UseExceptions()
        self.tmp = tempfile.mkdtemp(prefix="river_rem_test_")
        self._saved_chunk = rem_engine.NATIVE_CHUNK_PIXELS

    def tearDown(self):
        rem_engine.NATIVE_CHUNK_PIXELS = self._saved_chunk
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inputs(self, name, nx, ny):
        work = os.path.join(self.tmp, name)
        os.makedirs(work)
        dem = os.path.join(work, "dem_utm.tif")
        shp = os.path.join(work, "centerline.shp")
        _write_dem(dem, nx, ny)
        _write_centerline(shp, nx, ny)
        out = os.path.join(work, "out")
        os.makedirs(out)          # make_rem creates it before calling native_rem
        return dem, shp, out

    def test_streamed_output_identical_to_whole_grid(self):
        # Chunk sizes chosen to hit every streaming path: one block for the
        # whole grid; one row per block with several query chunks per row
        # (grid wider than a chunk); and tile-aligned blocks (512 of 700 rows)
        # with a short last block.
        cases = [
            ("one_block", 150, 120, 1_000_000),
            ("row_blocks_split_rows", 150, 120, 50),
            ("tile_aligned", 40, 700, 40 * 600),
        ]
        for name, nx, ny, chunk in cases:
            with self.subTest(case=name):
                dem, shp, out = self._inputs(name, nx, ny)
                expected = _whole_grid_reference(dem, shp)
                rem_engine.NATIVE_CHUNK_PIXELS = chunk
                result = rem_engine.native_rem(dem, shp, out)
                self.assertEqual(result["engine"], "native")
                self.assertIsNone(result["viz_tif"])
                got, meta = _read(result["rem_tif"])
                self.assertEqual(meta[0:2], (nx, ny))
                self.assertEqual(meta[2], (ORIGIN_X, PIXEL_M, 0.0, ORIGIN_Y, 0.0, -PIXEL_M))
                self.assertEqual(meta[3], -9999.0)
                self.assertEqual(meta[4], gdal.GDT_Float32)
                # Bit-identical, NoData pixels included.
                self.assertTrue(np.array_equal(got, expected))
                self.assertTrue((got == -9999.0).any())     # the NoData block survived
                self.assertTrue((got != -9999.0).any())

    def test_peak_memory_does_not_grow_with_grid(self):
        # Same chunk size, a 9x larger grid. Before the fix, peak memory held
        # the whole DEM, its mask, two int64 index arrays and two more
        # whole-grid float32 arrays (about 29 bytes per pixel), so it grew
        # about 9x here. Now it is bounded by the chunk.
        rem_engine.NATIVE_CHUNK_PIXELS = 4_000
        peaks = {}
        for name, n in (("small", 400), ("large", 1200)):
            dem, shp, out = self._inputs(name, n, n)
            tracemalloc.start()
            try:
                rem_engine.native_rem(dem, shp, out)
                peaks[name] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

        # Measured on 2026-12-09: before the fix 7.7 MB -> 54.0 MB; after,
        # about 3.5 MB for both grids.
        full_grid_float32 = 1200 * 1200 * 4      # one whole-grid array, 5.76 MB
        self.assertLess(peaks["large"], full_grid_float32,
                        "peak %d bytes: native_rem holds whole-grid arrays" % peaks["large"])
        self.assertLess(peaks["large"], 2.0 * peaks["small"],
                        "peak grew from %d to %d bytes with a 9x larger grid"
                        % (peaks["small"], peaks["large"]))

    def test_no_valid_samples_raises_and_writes_nothing(self):
        dem, shp, out = self._inputs("all_nodata", 60, 50)
        ds = gdal.Open(dem, gdal.GA_Update)
        ds.GetRasterBand(1).Fill(NODATA)
        ds = None
        with self.assertRaises(RuntimeError):
            rem_engine.native_rem(dem, shp, out)
        self.assertFalse(os.path.exists(os.path.join(out, "dem_utm_REM.tif")))


if __name__ == "__main__":
    unittest.main()
