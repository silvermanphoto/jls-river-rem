# -*- coding: utf-8 -*-
"""Tests for the DEM -> UTM warp and the Processing left on the worker thread.

They cover code review v1 finding M2: RemTask.run() runs on a background
QgsTask thread and called ``processing.run("gdal:warpreproject", ...)`` there,
and QGIS Processing is not safe off the main thread. The warp now calls GDAL
in-process (``rem_engine.warp_to_utm``). These tests check that

  * warp_to_utm passes exactly the gdalwarp arguments QGIS 3.40's
    gdal:warpreproject built for the plugin's parameters, with no -s_srs
    (the review's "do not regress": use the DEM's own embedded CRS);
  * its output file is byte-identical to the ``gdalwarp`` program's output
    for those arguments (what the Processing algorithm ran), for a COP30-like
    EPSG:4326 DEM, an SRTM-like EPSG:4269 Int16 DEM, a USGS1m-like DEM that
    arrives in a projected UTM CRS, and a southern-hemisphere DEM;
  * RemTask.run() warps without calling processing.run, and a warp failure
    reaches the message bar and log with the API key scrubbed;
  * the GRASS centerline fallback is the only processing.run left in the
    plugin (the recorded risk), and an error raised there returns None
    instead of breaking the task.

No network and no QGIS: QGIS is replaced by the stand-ins from
test_key_redaction when it is not installed. The parity tests need the
``gdalwarp`` program on PATH and are skipped without it.

Run from the repository root with either of:
    python -m unittest discover -s tests -v
    python -m pytest tests
"""

import ast
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

try:
    from osgeo import gdal, osr
    HAVE_GDAL = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_GDAL = False

if HAVE_GDAL:
    from river_rem import rem_engine

import test_key_redaction as _kr   # QGIS stand-ins, KEY, BBOX


GDALWARP = shutil.which("gdalwarp")


def _write_dem(path, epsg, geotransform, nx, ny, gdal_type, nodata):
    """A synthetic sloping valley with a NoData hole, in ``epsg``."""
    yy, xx = np.mgrid[0:ny, 0:nx].astype("float64")
    dem = 2000.0 - 0.3 * xx + 0.1 * yy + 5.0 * np.sin(xx / 9.0)
    dem[ny // 6: ny // 6 + 10, nx // 4: nx // 4 + 15] = nodata
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds = gdal.GetDriverByName("GTiff").Create(path, nx, ny, 1, gdal_type)
    ds.SetGeoTransform(geotransform)
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(nodata)
    band.WriteArray(dem)
    ds = None
    return path


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _epsg_of(path):
    ds = gdal.Open(path)
    srs = osr.SpatialReference(wkt=ds.GetProjection())
    ds = None
    srs.AutoIdentifyEPSG()
    return int(srs.GetAuthorityCode(None))


# Inputs shaped like what OpenTopography returns, and the UTM zone the task
# would pick for each (rem_engine.utm_epsg_for at the bbox centre).
ARC_SEC = 1.0 / 3600.0
INPUTS = {
    # COP30: EPSG:4326, Float32, NoData -9999 (Snake River near Grand Teton).
    "cop30_4326": (4326, (-110.75, ARC_SEC, 0, 43.75, 0, -ARC_SEC),
                   180, 180, "Float32", -9999.0, (-110.725, 43.725)),
    # SRTM-like: EPSG:4269 (NAD83 geographic), Int16, NoData -32768.
    "srtm_4269_int16": (4269, (-110.75, 3 * ARC_SEC, 0, 43.75, 0, -3 * ARC_SEC),
                        90, 90, "Int16", -32768.0, (-110.675, 43.675)),
    # USGS1m: a projected metre CRS (NAD83 / UTM 12N), 1 m pixels, Float32.
    "usgs1m_26912": (26912, (520000.0, 1.0, 0, 4840000.0, 0, -1.0),
                     300, 240, "Float32", -999999.0, (-110.75, 43.71)),
    # Southern hemisphere (Chile): EPSG:4326 -> 327xx.
    "south_4326": (4326, (-71.60, ARC_SEC, 0, -39.80, 0, -ARC_SEC),
                   120, 120, "Float32", -9999.0, (-71.583, -39.817)),
}


def _make_input(tmp, name):
    epsg, gt, nx, ny, type_name, nodata, lonlat = INPUTS[name]
    path = os.path.join(tmp, name + ".tif")
    _write_dem(path, epsg, gt, nx, ny, gdal.GetDataTypeByName(type_name), nodata)
    return path, rem_engine.utm_epsg_for(*lonlat)


@unittest.skipUnless(HAVE_GDAL, "needs the GDAL Python bindings")
class WarpArgsTests(unittest.TestCase):

    def test_arguments_are_the_processing_algorithms(self):
        # QGIS 3.40 gdal:warpreproject (python/plugins/processing/algs/gdal/
        # warp.py, getConsoleCommands) built exactly this for SOURCE_CRS None,
        # TARGET_CRS EPSG:32612, RESAMPLING 1, NODATA -9999, TARGET_RESOLUTION
        # None, TARGET_EXTENT None, MULTITHREADING False, DATA_TYPE 0,
        # OPTIONS "COMPRESS=DEFLATE|TILED=YES" and a .tif OUTPUT, followed by
        # the input and output paths (December 2026 review, REM-11, REM-12).
        self.assertEqual(
            rem_engine.utm_warp_args(32612),
            ["-overwrite", "-t_srs", "EPSG:32612", "-r", "bilinear",
             "-dstnodata", "-9999", "-of", "GTiff",
             "-co", "COMPRESS=DEFLATE", "-co", "TILED=YES"])

    def test_empty_corners_are_marked_empty(self):
        # REM-12: a geographic DEM with no no-data value, warped to UTM, gets
        # a no-data value and no corner cell of elevation 0.
        tmp = tempfile.mkdtemp(prefix="rem_nodata_test_")
        try:
            src = os.path.join(tmp, "dem.tif")
            ds = gdal.GetDriverByName("GTiff").Create(
                src, 300, 300, 1, gdal.GDT_Float32)
            ds.SetGeoTransform((-111.5, 0.01, 0, 44.5, 0, -0.01))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            ds.SetProjection(srs.ExportToWkt())
            ds.GetRasterBand(1).WriteArray(
                np.full((300, 300), 1500.0, dtype=np.float32))
            ds = None
            out = os.path.join(tmp, "dem_utm.tif")
            rem_engine.warp_to_utm(src, out, 32612)
            ds = gdal.Open(out)
            band = ds.GetRasterBand(1)
            self.assertEqual(band.GetNoDataValue(), -9999.0)
            data = band.ReadAsArray()
            self.assertEqual(int((data == 0).sum()), 0)
            self.assertGreater(int((data == -9999.0).sum()), 0)
            self.assertEqual(
                ds.GetMetadata("IMAGE_STRUCTURE").get("COMPRESSION"),
                "DEFLATE")
            ds = None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_integer_dem_warps(self):
        # SRTMGL3 is Int16: the creation options must accept it.
        tmp = tempfile.mkdtemp(prefix="rem_int16_test_")
        try:
            src = os.path.join(tmp, "dem.tif")
            ds = gdal.GetDriverByName("GTiff").Create(
                src, 50, 50, 1, gdal.GDT_Int16)
            ds.SetGeoTransform((-111.5, 0.01, 0, 44.5, 0, -0.01))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            ds.SetProjection(srs.ExportToWkt())
            ds.GetRasterBand(1).WriteArray(np.full((50, 50), 1500, np.int16))
            ds = None
            out = os.path.join(tmp, "dem_utm.tif")
            rem_engine.warp_to_utm(src, out, 32612)
            self.assertTrue(os.path.exists(out))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_source_crs_is_forced(self):
        # Do not regress (review): the DEM's own embedded CRS is used.
        self.assertNotIn("-s_srs", rem_engine.utm_warp_args(32612))


@unittest.skipUnless(HAVE_GDAL, "needs the GDAL Python bindings")
class WarpToUtmTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_utm_warp_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(GDALWARP, "needs the gdalwarp program on PATH")
    def test_output_is_byte_identical_to_gdalwarp(self):
        for name in INPUTS:
            with self.subTest(name):
                src, epsg = _make_input(self.tmp, name)
                cli_out = os.path.join(self.tmp, name + "_cli.tif")
                py_out = os.path.join(self.tmp, name + "_py.tif")
                subprocess.run(
                    [GDALWARP] + rem_engine.utm_warp_args(epsg)
                    + [src, cli_out],
                    check=True, capture_output=True)
                rem_engine.warp_to_utm(src, py_out, epsg)

                a, b = gdal.Open(cli_out), gdal.Open(py_out)
                self.assertEqual(a.GetGeoTransform(), b.GetGeoTransform())
                self.assertEqual(a.GetProjection(), b.GetProjection())
                self.assertEqual((a.RasterXSize, a.RasterYSize),
                                 (b.RasterXSize, b.RasterYSize))
                ba, bb = a.GetRasterBand(1), b.GetRasterBand(1)
                self.assertEqual(ba.DataType, bb.DataType)
                self.assertEqual(ba.GetNoDataValue(), bb.GetNoDataValue())
                self.assertTrue(np.array_equal(ba.ReadAsArray(),
                                               bb.ReadAsArray()))
                a = b = ba = bb = None
                self.assertEqual(_sha256(cli_out), _sha256(py_out))

    def test_uses_the_dems_own_crs(self):
        # A USGS1m-like input already in a projected metre CRS lands in the
        # target UTM zone at the same place (NAD83 and WGS84 differ by about
        # a metre here), keeps its 1 m pixels, and keeps real data.
        src, epsg = _make_input(self.tmp, "usgs1m_26912")
        out = os.path.join(self.tmp, "out.tif")
        rem_engine.warp_to_utm(src, out, epsg)
        self.assertEqual(epsg, 32612)
        self.assertEqual(_epsg_of(out), 32612)
        ds = gdal.Open(out)
        gt = ds.GetGeoTransform()
        self.assertAlmostEqual(gt[0], 520000.0, delta=5.0)
        self.assertAlmostEqual(gt[3], 4840000.0, delta=5.0)
        self.assertAlmostEqual(gt[1], 1.0, delta=0.01)
        band = ds.GetRasterBand(1)
        data = band.ReadAsArray()
        self.assertGreater(int((data != band.GetNoDataValue()).sum()),
                           0.9 * 300 * 240 - 150)
        ds = None

    def test_geographic_input_becomes_utm(self):
        src, epsg = _make_input(self.tmp, "cop30_4326")
        out = os.path.join(self.tmp, "out.tif")
        rem_engine.warp_to_utm(src, out, epsg)
        self.assertEqual(_epsg_of(out), 32612)
        ds = gdal.Open(out)
        self.assertEqual(ds.GetRasterBand(1).GetNoDataValue(), -9999.0)
        self.assertEqual(ds.GetRasterBand(1).DataType, gdal.GDT_Float32)
        ds = None

    def test_failure_raises(self):
        with self.assertRaises(RuntimeError):
            rem_engine.warp_to_utm(os.path.join(self.tmp, "missing.tif"),
                                   os.path.join(self.tmp, "out.tif"), 32612)


def _recording_processing(calls, fail=False):
    """A ``processing`` stand-in that records every run() call."""
    mod = types.ModuleType("processing")

    def run(alg_id, params, *args, **kwargs):
        calls.append(alg_id)
        if fail:
            raise RuntimeError("stand-in Processing failure")
        return {}

    mod.run = run
    return mod


@unittest.skipUnless(_kr._have_rem_task_deps(),
                     "needs requests, numpy and the GDAL Python bindings")
class RemTaskWarpTests(unittest.TestCase):
    """RemTask.run() Stage 2 under the QGIS stand-ins."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_task_warp_test_")
        self.shown, self.logged = [], []
        self.processing_calls = []
        stand_ins = {}
        try:
            import qgis.core  # noqa: F401  (real QGIS: use it as it is)
        except ImportError:
            stand_ins = _kr._qgis_stand_ins(self.shown, self.logged)
        stand_ins["processing"] = _recording_processing(self.processing_calls)
        self._modules = mock.patch.dict(sys.modules, stand_ins)
        self._modules.start()
        for name in ("river_rem.rem_task", "river_rem.styling",
                     "river_rem.centerline"):
            sys.modules.pop(name, None)
        from river_rem import rem_task
        self.rem_task = rem_task
        self.real_qgis = "qgis.core" not in stand_ins

    def tearDown(self):
        self._modules.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self):
        return self.rem_task.RemTask(
            bbox4326=_kr.BBOX, api_key=_kr.KEY, out_root=self.tmp,
            use_selected_layer=False, manual_layer=None)

    def _fake_download(self, cand, bbox, api_key, dem_path, progress_cb=None):
        epsg, gt, nx, ny, type_name, nodata, _ = INPUTS["cop30_4326"]
        _write_dem(dem_path, epsg, gt, nx, ny,
                   gdal.GetDataTypeByName(type_name), nodata)

    def test_warp_runs_without_processing(self):
        seen = {}

        def stop_at_centerline(bbox, dem_utm_path, manual_layer=None, **kwargs):
            seen["dem_utm_path"] = dem_utm_path
            seen["exists"] = os.path.exists(dem_utm_path)
            raise RuntimeError("stop after Stage 2")

        task = self._task()
        with mock.patch.object(self.rem_task.dem_selector, "download_dem",
                               side_effect=self._fake_download), \
                mock.patch.object(self.rem_task.centerline_mod,
                                  "get_centerline",
                                  side_effect=stop_at_centerline):
            self.assertFalse(task.run())
        self.assertIn("stop after Stage 2", task.exc)
        self.assertTrue(seen["exists"])
        self.assertEqual(_epsg_of(seen["dem_utm_path"]), 32612)
        self.assertEqual(self.processing_calls, [])

    def test_warp_failure_is_reported_with_the_key_scrubbed(self):
        def fail(*a, **k):
            raise RuntimeError("warp failed for " + _kr._echoed_url())

        task = self._task()
        with mock.patch.object(self.rem_task.dem_selector, "download_dem",
                               side_effect=self._fake_download), \
                mock.patch.object(self.rem_task.rem_engine, "warp_to_utm",
                                  side_effect=fail):
            self.assertFalse(task.run())
        self.assertIn("DEM reprojection to UTM failed", task.exc)
        self.assertIn("***", task.exc)
        self.assertNotIn(_kr.KEY, task.exc)
        if self.real_qgis:  # pragma: no cover - only inside QGIS
            return
        task.finished(False)
        self.assertEqual(len(self.shown), 1)
        self.assertIn("DEM reprojection to UTM failed", self.shown[0])
        for text in self.shown + self.logged:
            self.assertNotIn(_kr.KEY, text)


class ProcessingCallSitesTests(unittest.TestCase):
    """The GRASS fallback is the recorded risk; nothing else may join it."""

    def test_only_the_grass_fallback_calls_processing_run(self):
        pkg = os.path.join(ROOT, "river_rem")
        found = []
        for fname in sorted(os.listdir(pkg)):
            if not fname.endswith(".py"):
                continue
            with open(os.path.join(pkg, fname), encoding="utf-8") as f:
                tree = ast.parse(f.read(), fname)
            for func in ast.walk(tree):
                if not isinstance(func, (ast.FunctionDef,
                                         ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(func):
                    if (isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "run"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "processing"):
                        found.append((fname, func.name,
                                      ast.literal_eval(node.args[0])))
        self.assertEqual(sorted(set(found)), [
            ("centerline.py", "_grass_points", "grass7:r.stream.extract"),
            ("centerline.py", "_grass_points", "grass7:r.watershed"),
        ])


@unittest.skipUnless(HAVE_GDAL and _kr.HAVE_REQUESTS,
                     "needs requests and the GDAL Python bindings")
class GrassFallbackTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_grass_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_processing_error_returns_none(self):
        # The review's floor for the GRASS calls: an error raised inside
        # Processing must not escape and break the task's state.
        from river_rem import centerline
        src, _ = _make_input(self.tmp, "usgs1m_26912")
        calls = []
        with mock.patch.dict(sys.modules, {
                "processing": _recording_processing(calls, fail=True)}):
            out = centerline.grass_centerline(
                src, os.path.join(self.tmp, "centerline.shp"))
        self.assertIsNone(out)
        self.assertEqual(calls, ["grass7:r.watershed"])


if __name__ == "__main__":
    unittest.main()
