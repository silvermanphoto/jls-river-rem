# -*- coding: utf-8 -*-
"""Tests for the December 2026 review's Medium findings on failure modes.

  * REM-06: a connection dropped mid-download is retried, with pauses.
  * REM-07: a rate limit, no network, or a rejected key stops the walk over
    datasets after the fewest requests.
  * REM-09: an Overpass failure is told apart from "no waterways", and the
    result names the centerline used.
  * REM-11: the raw download, failed run folders and GRASS temp folders are
    removed.
  * REM-13: the share of a USGS download that holds data is measured and a
    partial one is reported.
  * REM-16: without riverrem, make_rem leaves matplotlib alone.
  * REM-202: a river line over less than half the view, an Overpass reply cut
    short, and streams left out in favor of a river are named in the result.

Everything is synthetic: no network, no QGIS window, no API key (QGIS names
are replaced by the stand-ins in test_key_redaction). Run from the
repository root with:
    python -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import test_key_redaction as _kr   # QGIS stand-ins, KEY, BBOX, _FakeResponse

try:
    import numpy as np
    import requests
    from osgeo import gdal, osr
    HAVE_DEPS = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_DEPS = False

if HAVE_DEPS:
    from river_rem import dem_selector, rem_engine


def _tiff_response():
    """A 200 GeoTIFF reply whose stream breaks after one chunk."""
    return _kr._FakeResponse(
        200, content_type="image/tiff", chunks=[b"II*\x00" * 100],
        chunk_error=requests.exceptions.ChunkedEncodingError("broken"))


def _write_dem(path, epsg=32612, nx=40, ny=30, fill=100.0, nodata=None,
               empty_cols=0):
    ds = gdal.GetDriverByName("GTiff").Create(path, nx, ny, 1,
                                              gdal.GDT_Float32)
    ds.SetGeoTransform((500000.0, 10.0, 0, 4000000.0, 0, -10.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds.SetProjection(srs.ExportToWkt())
    arr = np.full((ny, nx), fill, dtype=np.float32)
    band = ds.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(nodata)
        if empty_cols:
            arr[:, :empty_cols] = nodata
    band.WriteArray(arr)
    ds = None


@unittest.skipUnless(HAVE_DEPS, "needs numpy, requests and GDAL")
class DownloadRetryTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_retry_test_")
        self.sleeps = []
        p = mock.patch.object(dem_selector, "_sleep", self.sleeps.append)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dropped_stream_is_retried_with_pauses(self):
        with mock.patch.object(dem_selector.requests, "get",
                               side_effect=lambda *a, **k: _tiff_response()) \
                as get:
            with self.assertRaises(RuntimeError) as ctx:
                dem_selector.download_dem(_kr.CANDIDATE, _kr.BBOX, _kr.KEY,
                                          os.path.join(self.tmp, "dem.tif"))
        self.assertEqual(get.call_count, 3)
        self.assertEqual(self.sleeps, [5.0, 15.0])
        self.assertNotIn("Failed writing", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, dem_selector.DownloadAbort)

    def test_valid_share(self):
        full = os.path.join(self.tmp, "full.tif")
        half = os.path.join(self.tmp, "half.tif")
        _write_dem(full, nodata=-999999.0)
        _write_dem(half, nodata=-999999.0, empty_cols=20)
        self.assertAlmostEqual(dem_selector.valid_share(full), 1.0)
        self.assertAlmostEqual(dem_selector.valid_share(half), 0.5, places=2)
        self.assertIsNone(dem_selector.valid_share(
            os.path.join(self.tmp, "missing.tif")))


@unittest.skipUnless(HAVE_DEPS and _kr._have_rem_task_deps(),
                     "needs requests, numpy and the GDAL Python bindings")
class RemTaskFailureTests(unittest.TestCase):
    """RemTask.run() under the QGIS stand-ins."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_task_fail_test_")
        self.out_root = os.path.join(self.tmp, "rem_run")
        self.shown, self.logged = [], []
        stand_ins = {}
        try:
            import qgis.core  # noqa: F401  (real QGIS: use it as it is)
        except ImportError:
            stand_ins = _kr._qgis_stand_ins(self.shown, self.logged)
        self._modules = mock.patch.dict(sys.modules, stand_ins)
        self._modules.start()
        for name in ("river_rem.rem_task", "river_rem.styling",
                     "river_rem.centerline"):
            sys.modules.pop(name, None)
        from river_rem import rem_task
        self.rem_task = rem_task
        self.real_qgis = not stand_ins
        p = mock.patch.object(dem_selector, "_sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self._modules.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self):
        return self.rem_task.RemTask(
            bbox4326=_kr.BBOX, api_key=_kr.KEY, out_root=self.out_root,
            use_selected_layer=False, manual_layer=None)

    def _run_with_get(self, side_effect):
        task = self._task()
        with mock.patch.object(dem_selector.requests, "get",
                               side_effect=side_effect) as get:
            ok = task.run()
        self.assertFalse(ok)
        self.assertNotIn(_kr.KEY, task.exc)
        return task, get.call_count

    def test_rate_limit_stops_after_one_request(self):
        task, calls = self._run_with_get(
            lambda *a, **k: _kr._FakeResponse(429, "slow down"))
        self.assertEqual(calls, 1)
        self.assertIn("rate limit", task.exc.strip().splitlines()[-1])

    def test_offline_stops_after_the_first_dataset(self):
        def fail(*a, **k):
            raise requests.ConnectionError("no route to host")
        task, calls = self._run_with_get(fail)
        self.assertEqual(calls, 3)   # three attempts at one dataset only
        self.assertIn("Could not reach OpenTopography", task.exc)

    def test_rejected_key_stops_after_usgs1m(self):
        task, calls = self._run_with_get(
            lambda *a, **k: _kr._FakeResponse(401, "unauthorized"))
        # USGS1m is passed over (academic-only); a 401 on USGS10m means the
        # key itself is wrong.
        self.assertEqual(calls, 2)
        self.assertIn("rejected the API key",
                      task.exc.strip().splitlines()[-1])

    def test_area_errors_still_walk_every_dataset(self):
        n = len(dem_selector.candidate_datasets(*_kr.BBOX))
        task, calls = self._run_with_get(
            lambda *a, **k: _kr._FakeResponse(400, "too big"))
        self.assertEqual(calls, n)
        self.assertIn("All DEM candidates failed", task.exc)

    def test_raw_download_removed_and_failed_run_folder_discarded(self):
        seen = {}

        def fake_download(cand, bbox, api_key, dem_path, progress_cb=None):
            _write_dem(dem_path, nodata=-999999.0)
            seen["coverage_source"] = dem_path

        def fake_centerline(bbox, dem_utm_path, manual_layer=None, info=None):
            seen["dem_exists"] = os.path.exists(
                os.path.join(self.out_root, "dem.tif"))
            seen["utm_exists"] = os.path.exists(dem_utm_path)
            raise RuntimeError("stop after Stage 2")

        task = self._task()
        with mock.patch.object(dem_selector, "download_dem", fake_download), \
                mock.patch.object(self.rem_task.centerline_mod,
                                  "get_centerline", fake_centerline), \
                mock.patch.object(self.rem_task.rem_engine, "utm_epsg_for",
                                  lambda lon, lat: 32612):
            self.assertFalse(task.run())
        self.assertFalse(seen["dem_exists"])
        self.assertTrue(seen["utm_exists"])
        if not self.real_qgis:
            task.finished(False)
            self.assertFalse(os.path.exists(self.out_root))

    def test_run_folder_with_a_rem_is_kept(self):
        os.makedirs(self.out_root)
        open(os.path.join(self.out_root, "dem_utm_REM.tif"), "wb").close()
        self.rem_task._discard_failed_run(self.out_root)
        self.assertTrue(os.path.exists(self.out_root))

    def test_success_message_names_centerline_and_coverage(self):
        task = self._task()
        task.results = {"dataset": "USGS1m", "res_m": 1, "engine": "native",
                        "centerline": "grass",
                        "overpass_failure": "timed out", "coverage": 0.9}
        msg, warn = task.success_message()
        self.assertIn("centerline: GRASS", msg)
        self.assertIn("timed out", msg)
        self.assertIn("covers only 90%", msg)
        self.assertTrue(warn)
        task.results = {"dataset": "USGS1m", "res_m": 1, "engine": "native",
                        "centerline": "osm", "coverage": 1.0}
        msg, warn = task.success_message()
        self.assertIn("centerline: OpenStreetMap", msg)
        self.assertFalse(warn)


@unittest.skipUnless(HAVE_DEPS, "needs numpy, requests and GDAL")
class CenterlineSourceTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_centerline_src_")
        stand_ins = {}
        try:
            import qgis.core  # noqa: F401
        except ImportError:
            stand_ins = _kr._qgis_stand_ins([], [])
        self.processing_calls = []
        proc = mock.MagicMock()
        proc.run.side_effect = lambda alg, params, *a, **k: \
            self.processing_calls.append(alg)
        stand_ins["processing"] = proc
        self._modules = mock.patch.dict(sys.modules, stand_ins)
        self._modules.start()
        sys.modules.pop("river_rem.centerline", None)
        from river_rem import centerline
        self.centerline = centerline

    def tearDown(self):
        self._modules.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _overpass_status(self, post):
        status = {}
        with mock.patch.object(self.centerline.requests, "post", post):
            path = self.centerline.overpass_centerline(
                37.0, 38.0, -111.0, -110.0,
                os.path.join(self.tmp, "c.shp"), status=status)
        return path, status

    def test_timeout_is_a_failure(self):
        def post(*a, **k):
            raise requests.Timeout("slow")
        path, status = self._overpass_status(post)
        self.assertIsNone(path)
        self.assertEqual(status.get("failure"), "timed out")

    def test_remark_is_a_failure(self):
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"remark": "runtime error: timeout",
                                  "elements": []}
        path, status = self._overpass_status(lambda *a, **k: resp)
        self.assertIsNone(path)
        self.assertEqual(status.get("failure"), "server stopped early")

    def test_empty_view_is_not_a_failure(self):
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"elements": []}
        path, status = self._overpass_status(lambda *a, **k: resp)
        self.assertIsNone(path)
        self.assertNotIn("failure", status)

    def test_get_centerline_reports_grass_after_overpass_failure(self):
        grass_out = os.path.join(self.tmp, "grass.shp")
        open(grass_out, "w").close()

        def post(*a, **k):
            raise requests.Timeout("slow")
        info = {}
        with mock.patch.object(self.centerline.requests, "post", post), \
                mock.patch.object(self.centerline, "grass_centerline",
                                  lambda dem, out: grass_out):
            self.centerline.get_centerline(
                (37.0, 38.0, -111.0, -110.0),
                os.path.join(self.tmp, "dem_utm.tif"), info=info)
        self.assertEqual(info["source"], "grass")
        self.assertEqual(info["overpass_failure"], "timed out")

    def test_grass_temp_folder_is_removed(self):
        made = []
        real_mkdtemp = tempfile.mkdtemp

        def mkdtemp(*a, **k):
            d = real_mkdtemp(dir=self.tmp, *a, **k)
            made.append(d)
            return d
        dem = os.path.join(self.tmp, "dem_utm.tif")
        _write_dem(dem)
        with mock.patch.object(self.centerline.tempfile, "mkdtemp", mkdtemp):
            self.centerline.grass_centerline(
                dem, os.path.join(self.tmp, "g.shp"))
        self.assertEqual(len(made), 1)
        self.assertEqual(len(self.processing_calls), 2)
        self.assertFalse(os.path.exists(made[0]))


@unittest.skipUnless(HAVE_DEPS, "needs numpy, requests and GDAL")
class RiverLineSpanTests(unittest.TestCase):
    """REM-202: a whole run with made-up inputs, and the message it gives."""

    BBOX = (37.0, 37.08, -111.0, -110.9)     # south, north, west, east
    CREEK = ("stream", [(-111.0, 37.04), (-110.9, 37.04)])
    RIVER_ACROSS = ("river", [(-111.01, 37.03), (-110.89, 37.05)])
    RIVER_IN_CORNER = ("river", [(-110.92, 36.99), (-110.89, 37.015)])

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_span_")
        stand_ins = {}
        try:
            import qgis.core  # noqa: F401
        except ImportError:
            stand_ins = _kr._qgis_stand_ins([], [])
        self._modules = mock.patch.dict(sys.modules, stand_ins)
        self._modules.start()
        for name in ("river_rem.rem_task", "river_rem.centerline"):
            sys.modules.pop(name, None)
        from river_rem import rem_task
        self.rem_task = rem_task
        self.centerline = rem_task.centerline_mod

    def tearDown(self):
        self._modules.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _download(self, cand, bbox, api_key, dem_path, progress_cb=None):
        s, n, w, e = self.BBOX
        ds = gdal.GetDriverByName("GTiff").Create(dem_path, 100, 80, 1,
                                                  gdal.GDT_Float32)
        ds.SetGeoTransform((w, (e - w) / 100, 0, n, 0, -(n - s) / 80))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).Fill(100.0)
        ds = None

    def _make_rem(self, dem, line, out_dir, progress_cb=None):
        rem = os.path.join(out_dir, "dem_utm_REM.tif")
        open(rem, "wb").close()
        return {"rem_tif": rem, "engine": "native"}

    def _message(self, ways, remark=None, manual=None):
        payload = {"elements": [
            {"type": "way", "tags": dict(tags[0] if tags else {},
                                         waterway=kind),
             "geometry": [{"lon": x, "lat": y} for x, y in pts]}
            for kind, pts, *tags in ways]}
        if remark:
            payload["remark"] = remark
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
        grass = os.path.join(self.tmp, "grass.shp")
        open(grass, "w").close()
        task = self.rem_task.RemTask(self.BBOX, _kr.KEY, self.tmp,
                                     manual is not None, manual)
        with mock.patch.object(self.centerline.requests, "post",
                               lambda *a, **k: resp), \
                mock.patch.object(self.centerline, "grass_centerline",
                                  lambda dem, out: grass), \
                mock.patch.object(self.rem_task.dem_selector, "download_dem",
                                  self._download), \
                mock.patch.object(self.rem_task.rem_engine, "utm_epsg_for",
                                  lambda lon, lat: 32612), \
                mock.patch.object(self.rem_task.rem_engine, "make_rem",
                                  self._make_rem), \
                mock.patch.object(self.rem_task, "QgsVectorLayer"):
            self.assertTrue(task.run(), task.exc)
        return task.success_message()

    def test_river_in_a_corner_is_kept_and_reported(self):
        msg, warn = self._message([self.CREEK, self.RIVER_IN_CORNER])
        self.assertIn("the river line spans only 8% of the view", msg)
        self.assertIn("heights far from it are unreliable", msg)
        self.assertIn("measured from the river, not the mapped streams", msg)
        self.assertTrue(warn)

    def test_river_across_the_view_is_quiet(self):
        msg, warn = self._message([self.RIVER_ACROSS])
        self.assertNotIn("spans only", msg)
        self.assertNotIn("incomplete", msg)
        self.assertNotIn("streams", msg)
        self.assertFalse(warn)

    def test_streams_left_out_are_named_without_a_warning(self):
        msg, warn = self._message([self.CREEK, self.RIVER_ACROSS])
        self.assertIn("measured from the river, not the mapped streams", msg)
        self.assertNotIn("spans only", msg)
        self.assertFalse(warn)

    def test_north_south_river_counts_by_height(self):
        msg, warn = self._message(
            [("river", [(-110.95, 37.09), (-110.95, 36.99)])])
        self.assertNotIn("spans only", msg)
        self.assertFalse(warn)

    def test_remark_with_lines_says_the_reply_was_incomplete(self):
        msg, warn = self._message([self.RIVER_ACROSS], remark="runtime error")
        self.assertIn("incomplete", msg)
        self.assertNotIn("spans only", msg)
        self.assertTrue(warn)
        msg, warn = self._message(
            [("river", [(-111.0, 37.04), (-110.97, 37.04)])],
            remark="runtime error")
        self.assertIn("incomplete", msg)
        self.assertIn("spans only 30% of the view", msg)
        self.assertTrue(warn)

    def test_remark_with_no_usable_line_is_a_failure(self):
        msg, warn = self._message(
            [self.CREEK + ({"tunnel": "culvert"},)], remark="runtime error")
        self.assertIn("server stopped early", msg)
        self.assertNotIn("incomplete", msg)
        self.assertNotIn("spans only", msg)      # GRASS: not measured
        self.assertTrue(warn)

    def test_short_hand_drawn_line_is_reported(self):
        line = os.path.join(self.tmp, "manual.shp")
        self.centerline._write_lines_shapefile(
            [[(-111.0, 37.04), (-110.98, 37.04)]], line)
        msg, warn = self._message([], manual=line)
        self.assertIn("your selected layer", msg)
        self.assertIn("spans only 20% of the view", msg)
        self.assertTrue(warn)


@unittest.skipUnless(HAVE_DEPS, "needs numpy, requests and GDAL")
class MakeRemBackendTests(unittest.TestCase):

    def test_no_riverrem_leaves_matplotlib_alone(self):
        try:
            import matplotlib
        except ImportError:  # pragma: no cover
            self.skipTest("needs matplotlib")
        before = matplotlib.get_backend()
        sentinel = {"rem_tif": "x", "viz_tif": None, "engine": "native"}
        with mock.patch.object(rem_engine, "native_rem",
                               return_value=sentinel) as native, \
                mock.patch.object(matplotlib, "use") as use, \
                mock.patch("importlib.util.find_spec", return_value=None), \
                tempfile.TemporaryDirectory(prefix="rem_mpl_") as out_dir:
            out = rem_engine.make_rem("dem.tif", "c.shp", out_dir)
        self.assertIs(out, sentinel)
        native.assert_called_once()
        use.assert_not_called()
        self.assertEqual(matplotlib.get_backend(), before)


if __name__ == "__main__":
    unittest.main()
