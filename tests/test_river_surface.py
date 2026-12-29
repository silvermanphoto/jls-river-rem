# -*- coding: utf-8 -*-
"""Tests for which waterways set the river surface, and how (code review
2026-12, REM-03, REM-201, REM-203), and for the exact statistics written with each REM (REM-04).

  * The Overpass query keeps rivers when the view has any, streams only when
    it has none, never canals, and never a line mapped as a tunnel or culvert.
  * Each line's sampled profile is a running median, so a sample on a bank or
    canyon wall cannot raise the river surface, and a pit or a low stretch
    cannot lower it for the rest of the line.
  * A second waterway on a bench 60 m above the river no longer marks the
    ground below the bench as more than 10 m under water.
  * native_rem stores the REM's exact minimum and maximum.

Everything is synthetic: no network, no QGIS, no API key.

Run from the repository root with either of:
    python -m unittest discover -s tests -v
    python -m pytest tests
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

try:
    from osgeo import gdal, ogr, osr
    import scipy.spatial  # noqa: F401
    import requests  # noqa: F401
    HAVE_DEPS = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_DEPS = False

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if HAVE_DEPS:
    from river_rem import centerline, rem_engine


NODATA = -9999.0
EPSG_UTM = 32612
ORIGIN_X, ORIGIN_Y = 520000.0, 4835000.0
NX, NY = 400, 300
RIVER_ROW = 150
BENCH_ROW = 40


def _terrain():
    """A valley falling 1 m per 100 m downstream (+x), walls rising 0.5 m per
    metre from the river, and a flat bench at 160 m across rows 20-60."""
    yy, xx = np.mgrid[0:NY, 0:NX].astype("float64")
    dem = 100.0 - 0.01 * xx + 0.5 * np.abs(yy - RIVER_ROW)
    bench = (yy >= 20) & (yy <= 60)
    dem[bench] = np.maximum(dem[bench], 160.0)
    return dem.astype("float32")


def _write_dem(path, dem):
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(EPSG_UTM)
    ds = gdal.GetDriverByName("GTiff").Create(path, NX, NY, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((ORIGIN_X, 1.0, 0.0, ORIGIN_Y, 0.0, -1.0))
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.WriteArray(dem)
    band.SetNoDataValue(NODATA)
    ds = None


def _write_lines(path, rows, reverse=False):
    """One LineString per row, drawn downstream (+x) unless ``reverse``."""
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(EPSG_UTM)
    ds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(path)
    layer = ds.CreateLayer("lines", srs, ogr.wkbLineString)
    for row in rows:
        line = ogr.Geometry(ogr.wkbLineString)
        xs = [0.5, NX / 2.0, NX - 0.5]
        if reverse:
            xs = xs[::-1]
        for x in xs:
            line.AddPoint_2D(ORIGIN_X + x, ORIGIN_Y - (row + 0.5))
        feat = ogr.Feature(layer.GetLayerDefn())
        feat.SetGeometry(line)
        layer.CreateFeature(feat)
    ds = None


def _rem(path):
    ds = gdal.Open(path)
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray()
    stats = band.GetStatistics(True, False)
    ds = None
    return np.ma.masked_equal(arr, NODATA), stats


class _Resp:
    def __init__(self, elements):
        self._payload = {"elements": elements}

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _way(kind, lat, **tags):
    return {"type": "way", "tags": dict(tags, waterway=kind),
            "geometry": [{"lat": lat, "lon": -110.70},
                         {"lat": lat, "lon": -110.60}]}


@unittest.skipUnless(HAVE_DEPS, "needs numpy, scipy, requests and GDAL/OGR")
class RiverSurfaceTests(unittest.TestCase):

    def setUp(self):
        gdal.UseExceptions()
        self.tmp = tempfile.mkdtemp(prefix="river_rem_surface_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- which waterways --------------------------------------------------

    def _overpass(self, elements):
        out = os.path.join(self.tmp, "osm_%d.shp" % len(os.listdir(self.tmp)))
        with mock.patch.object(centerline.requests, "post",
                               lambda *a, **k: _Resp(elements)):
            path = centerline.overpass_centerline(37.0, 38.0, -111.0, -110.0, out)
        if path is None:
            return None
        ds = ogr.Open(path)
        lats = sorted(round(f.GetGeometryRef().GetY(0), 3) for f in ds.GetLayer(0))
        ds = None
        return lats

    def test_rivers_win_over_streams_and_canals(self):
        lats = self._overpass([_way("river", 37.5), _way("stream", 37.6),
                               _way("canal", 37.7)])
        self.assertEqual(lats, [37.5])

    def test_streams_only_when_no_river(self):
        lats = self._overpass([_way("stream", 37.6), _way("canal", 37.7)])
        self.assertEqual(lats, [37.6])

    def test_canal_alone_is_no_centerline(self):
        self.assertIsNone(self._overpass([_way("canal", 37.7)]))

    def test_query_never_asks_for_canals(self):
        self.assertNotIn("canal", centerline.WATERWAY_REGEX)

    def test_tunnels_and_culverts_are_skipped(self):
        lats = self._overpass([_way("stream", 37.5),
                               _way("stream", 37.6, tunnel="culvert"),
                               _way("stream", 37.7, tunnel="yes"),
                               _way("stream", 37.8, tunnel="no")])
        self.assertEqual(lats, [37.5, 37.8])

    def test_only_tunnels_falls_through_to_grass(self):
        dem_path = os.path.join(self.tmp, "dem_utm.tif")
        _write_dem(dem_path, _terrain())

        def grass(dem, out_shp):
            _write_lines(out_shp, [RIVER_ROW])
            return out_shp

        info = {}
        reply = _Resp([_way("stream", 37.5, tunnel="culvert")])
        with mock.patch.object(centerline.requests, "post",
                               lambda *a, **k: reply), \
                mock.patch.object(centerline, "grass_centerline", grass):
            path = centerline.get_centerline(
                (37.0, 38.0, -111.0, -110.0), dem_path, info=info)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(info, {"source": "grass"})

    # --- profile along the line -------------------------------------------

    def test_profile_drops_short_spikes_and_pits(self):
        truth = np.linspace(20.0, 10.0, 101).astype("float32")
        z = truth.copy()
        z[30:33] += 50.0
        z[60:63] -= 8.0
        ids = np.zeros(z.size, dtype="int64")
        got = rem_engine._smooth_profiles(z, ids)
        self.assertLess(float(np.abs(got - truth).max()), 0.35)

    def test_profile_does_not_depend_on_drawing_direction(self):
        z = np.linspace(20.0, 10.0, 101).astype("float32")
        z[30:33] += 50.0
        ids = np.zeros(z.size, dtype="int64")
        self.assertEqual(rem_engine._smooth_profiles(z[::-1], ids).tolist(),
                         rem_engine._smooth_profiles(z, ids)[::-1].tolist())

    def test_points_are_left_alone(self):
        z = np.array([5, 50, 4], dtype="float32")
        ids = np.array([-1, -1, -1], dtype="int64")
        self.assertEqual(rem_engine._smooth_profiles(z, ids).tolist(),
                         [5, 50, 4])

    # --- whole engine ----------------------------------------------------

    def _run(self, name, dem, rows, reverse=False):
        work = os.path.join(self.tmp, name)
        os.makedirs(work)
        dem_path = os.path.join(work, "dem_utm.tif")
        shp = os.path.join(work, "centerline.shp")
        _write_dem(dem_path, dem)
        _write_lines(shp, rows, reverse=reverse)
        result = rem_engine.native_rem(dem_path, shp, work)
        return _rem(result["rem_tif"])

    def test_bench_stream_no_longer_floods_the_valley_side(self):
        dem = _terrain()
        # What the old query produced: the river and the bench stream.
        both, _ = self._run("both", dem, [RIVER_ROW, BENCH_ROW])
        # What the new query produces for the same view: the river alone.
        river, _ = self._run("river", dem, [RIVER_ROW])
        self.assertGreater(float((both < -10).mean()), 0.05)
        self.assertLess(float((river < -10).mean()), 0.005)

    def test_wall_samples_do_not_raise_the_surface(self):
        dem = _terrain()
        # The line runs over a 50 m rock wall for 12 m mid-valley.
        dem[RIVER_ROW, 200:212] += 50.0
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                rem, _ = self._run("wall_%s" % reverse, dem, [RIVER_ROW],
                                   reverse=reverse)
                self.assertLess(float((rem < -10).mean()), 0.005)
                self.assertGreater(float(rem.min()), -1.0)

    def test_a_hole_does_not_lower_the_river_downstream(self):
        dem = _terrain()
        # An 8 m deep, 11 m wide hole under the line, upstream of the middle.
        dem[RIVER_ROW - 5:RIVER_ROW + 6, 100:111] -= 8.0
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                rem, _ = self._run("hole_%s" % reverse, dem, [RIVER_ROW],
                                   reverse=reverse)
                river = np.abs(np.asarray(rem[RIVER_ROW]))
                self.assertLess(float(river[111:].max()), 0.2)
                self.assertLess(float(river[:100].max()), 0.2)

    def test_a_long_low_stretch_stays_local(self):
        dem = _terrain()
        # Two elevation surveys: the river reads 5 m low from column 80 to
        # 239, longer than the median's window, then right again.
        dem[:, 80:240] -= 5.0
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                rem, _ = self._run("low_%s" % reverse, dem, [RIVER_ROW],
                                   reverse=reverse)
                river = np.abs(np.asarray(rem[RIVER_ROW]))
                self.assertLess(float(np.median(river[260:])), 0.2)
                # Just after the step the window still holds low samples, so
                # the median leans low by up to 0.4 m there.
                self.assertLess(float(river[300:].max()), 0.5)

    def test_exact_statistics_are_stored(self):
        rem, stats = self._run("stats", _terrain(), [RIVER_ROW])
        self.assertIsNotNone(stats)
        self.assertAlmostEqual(stats[0], float(rem.min()), places=3)
        self.assertAlmostEqual(stats[1], float(rem.max()), places=3)


if __name__ == "__main__":
    unittest.main()
