# -*- coding: utf-8 -*-
"""Tests that the OpenTopography API key never reaches an error message.

They cover code review v1 finding M1: dem_selector put the server's raw
response text into the errors it raised, and those errors are shown in the
QGIS message bar and written to QgsMessageLog. If OpenTopography echoed the
request (which carries ``API_Key=...``), the key went with it. The same was
true of requests' own exception text on a network failure, which quotes the
full request URL. These tests check that

  * ``scrub_key`` removes the key (plain and URL-encoded) and any
    ``API_Key=`` value, and leaves text alone when there is no key;
  * every error ``download_dem`` raises (HTTP 400/401/403/500, an error page
    sent with a 200, a network failure, a broken stream) is free of the key,
    in its message and in its formatted traceback;
  * RemTask scrubs what it shows in the message bar and the log, even when an
    exception holding the raw key reaches it.

The network is mocked: no request is made. QGIS is replaced by small
stand-ins when it is not installed. Needs ``requests``, numpy and the GDAL/OGR
Python bindings (the libraries QGIS bundles).

Run from the repository root with either of:
    python -m unittest discover -s tests -v
    python -m pytest tests
"""

import os
import shutil
import sys
import tempfile
import traceback
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests
    HAVE_REQUESTS = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_REQUESTS = False

if HAVE_REQUESTS:
    from river_rem import dem_selector


KEY = "0123456789abcdef0123456789abcdef"   # the shape of an OpenTopography key
CANDIDATE = {"endpoint": "https://portal.opentopography.org/API/globaldem",
             "param": "demtype", "value": "COP30", "res_m": 30,
             "max_km2": 450000, "is_dsm": True}
BBOX = (43.70, 43.75, -110.75, -110.70)    # (s, n, w, e), Snake River area


def _echoed_url(key=KEY):
    """The request URL as a server or requests would quote it back."""
    return ("https://portal.opentopography.org/API/globaldem?demtype=COP30"
            "&south=43.70000000&north=43.75000000&west=-110.75000000"
            "&east=-110.70000000&outputFormat=GTiff&API_Key=" + key)


def _all_text(exc):
    """The exception's message plus its whole formatted traceback, chained
    exceptions included: everything a log line could show."""
    return str(exc) + "\n" + "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__))


class _FakeResponse:
    """Just enough of requests.Response for dem_selector._stream_one."""

    def __init__(self, status=200, text="", content_type="text/plain",
                 chunks=None, chunk_error=None):
        self.status_code = status
        self.text = text
        self.headers = {"Content-Type": content_type}
        self.url = _echoed_url()
        self._chunks = chunks or []
        self._chunk_error = chunk_error

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            yield chunk
        if self._chunk_error is not None:
            raise self._chunk_error

    def close(self):
        pass


@unittest.skipUnless(HAVE_REQUESTS, "needs the requests library")
class ScrubKeyTests(unittest.TestCase):

    def test_removes_literal_key(self):
        out = dem_selector.scrub_key("bad key " + KEY + " given", KEY)
        self.assertNotIn(KEY, out)
        self.assertEqual(out, "bad key *** given")

    def test_removes_url_encoded_key(self):
        key = "ab/cd+ef=gh&ij kl"
        text = "echo: " + requests.utils.quote(key, safe="") + " and " + key
        out = dem_selector.scrub_key(text, key)
        self.assertNotIn(key, out)
        self.assertNotIn(requests.utils.quote(key, safe=""), out)

    def test_removes_any_api_key_pair_value(self):
        # Even a value that is not the key we hold (e.g. an echo of an older
        # key) is masked when it appears as an API_Key= pair.
        out = dem_selector.scrub_key(_echoed_url("someotherkey") + "&x=1", KEY)
        self.assertNotIn("someotherkey", out)
        self.assertIn("API_Key=***&x=1", out)
        out = dem_selector.scrub_key("api_key=lowercase'", "")
        self.assertEqual(out, "api_key=***'")

    def test_empty_key_leaves_text_alone(self):
        text = "HTTP 400: area too large"
        self.assertEqual(dem_selector.scrub_key(text, ""), text)
        self.assertEqual(dem_selector.scrub_key(text, None), text)

    def test_accepts_exceptions_and_none(self):
        self.assertEqual(dem_selector.scrub_key(None, KEY), "")
        out = dem_selector.scrub_key(ValueError("x " + KEY), KEY)
        self.assertEqual(out, "x ***")


@unittest.skipUnless(HAVE_REQUESTS, "needs the requests library")
class DownloadDemTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_key_test_")
        self.out = os.path.join(self.tmp, "dem.tif")
        # No real pauses between retries in tests.
        self._nosleep = mock.patch.object(dem_selector, "_sleep", lambda s: None)
        self._nosleep.start()
        self.addCleanup(self._nosleep.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _download_raises(self, get_side_effect):
        with mock.patch.object(dem_selector.requests, "get",
                               side_effect=get_side_effect) as get:
            with self.assertRaises(Exception) as ctx:
                dem_selector.download_dem(CANDIDATE, BBOX, KEY, self.out)
        # The key does go to the server, as a query parameter.
        self.assertEqual(get.call_args.kwargs["params"]["API_Key"], KEY)
        return ctx.exception

    def assertKeyFree(self, exc):
        text = _all_text(exc)
        self.assertNotIn(KEY, text)
        # No recognisable fragment of the key either (a trimmed echo).
        self.assertNotIn(KEY[:12], text)
        self.assertNotIn(KEY[-12:], text)

    def test_http_error_bodies_are_scrubbed(self):
        body = "Bad request: " + _echoed_url() + " (API_Key " + KEY + ")"
        for status in (400, 401, 403, 500):
            with self.subTest(status=status):
                exc = self._download_raises(
                    lambda *a, **k: _FakeResponse(status, body))
                self.assertIsInstance(exc, requests.HTTPError)
                self.assertEqual(exc.response.status_code, status)
                self.assertIn("Server said:", str(exc))
                self.assertIn("***", str(exc))
                self.assertKeyFree(exc)

    def test_key_at_the_trim_point_leaves_no_fragment(self):
        # The detail is cut at 300 characters; a key straddling the cut must
        # not leave its first half behind.
        body = "x" * 280 + KEY + " trailing text"
        exc = self._download_raises(lambda *a, **k: _FakeResponse(400, body))
        self.assertKeyFree(exc)

    def test_error_page_sent_with_200_is_scrubbed(self):
        body = '{"error": "bad request", "url": "' + _echoed_url() + '"}'
        exc = self._download_raises(lambda *a, **k: _FakeResponse(
            200, body, content_type="application/json"))
        self.assertIsInstance(exc, RuntimeError)
        self.assertIn("instead of a GeoTIFF", str(exc))
        self.assertKeyFree(exc)

    def test_network_error_is_scrubbed(self):
        # requests quotes the whole URL, key included, in a connection error.
        def fail(*a, **k):
            raise requests.ConnectionError(
                "HTTPSConnectionPool(host='portal.opentopography.org', "
                "port=443): Max retries exceeded with url: /API/globaldem?"
                "demtype=COP30&outputFormat=GTiff&API_Key=" + KEY +
                " (Caused by NewConnectionError('Failed to establish a new "
                "connection'))")
        exc = self._download_raises(fail)
        # No reply on any attempt: the walk over datasets stops (REM-07).
        self.assertIsInstance(exc, dem_selector.DownloadAbort)
        self.assertIn("Could not reach OpenTopography", str(exc))
        self.assertIn("API_Key=***", str(exc))
        self.assertKeyFree(exc)

    def test_broken_stream_is_scrubbed(self):
        def respond(*a, **k):
            return _FakeResponse(
                200, content_type="image/tiff", chunks=[b"II*\x00" * 100],
                chunk_error=requests.exceptions.ChunkedEncodingError(
                    "Connection broken while reading " + _echoed_url()))
        exc = self._download_raises(respond)
        # A dropped stream is retried, not reported as a disk error (REM-06).
        self.assertIsInstance(exc, RuntimeError)
        self.assertNotIn("Failed writing", str(exc))
        self.assertIn("connection dropped", str(exc))
        self.assertKeyFree(exc)


# ---------------------------------------------------------------------------
# RemTask: the message bar and QgsMessageLog, with QGIS stand-ins.
# ---------------------------------------------------------------------------
class _Anything:
    """A permissive stand-in for any QGIS name the module imports."""

    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, *args, **kwargs):
        return _Anything()

    def __getattr__(self, name):
        return _Anything()


class _StubTask:
    CanCancel = 1

    def __init__(self, *args, **kwargs):
        pass

    def setProgress(self, value):
        pass

    def isCanceled(self):
        return False


def _qgis_stand_ins(shown, logged):
    """sys.modules entries for qgis.*, processing, that record what the task
    shows in the message bar (``shown``) and writes to the log (``logged``)."""

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        mod.__getattr__ = lambda attr: _Anything()   # any other imported name
        return mod

    class MessageLog:
        @staticmethod
        def logMessage(message, tag="", level=None):
            logged.append(message)

    class MessageBar:
        def pushMessage(self, title, text, level=None, duration=0):
            shown.append(text)

    class Iface:
        def messageBar(self):
            return MessageBar()

    qgis = module("qgis")
    pyqt = module("qgis.PyQt")
    return {
        "qgis": qgis,
        "qgis.core": module("qgis.core", QgsTask=_StubTask,
                            QgsMessageLog=MessageLog),
        "qgis.PyQt": pyqt,
        "qgis.PyQt.QtCore": module("qgis.PyQt.QtCore"),
        "qgis.PyQt.QtGui": module("qgis.PyQt.QtGui"),
        "qgis.utils": module("qgis.utils", iface=Iface()),
        "processing": module("processing"),
    }


def _have_rem_task_deps():
    try:
        import numpy  # noqa: F401
        from osgeo import gdal, ogr, osr  # noqa: F401
    except ImportError:  # pragma: no cover - depends on the environment
        return False
    return HAVE_REQUESTS


@unittest.skipUnless(_have_rem_task_deps(),
                     "needs requests, numpy and the GDAL Python bindings")
class RemTaskTests(unittest.TestCase):
    """RemTask.run() collects each DEM failure and RemTask.finished() shows
    the last line in the message bar and the whole traceback in the log."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rem_task_key_test_")
        self.shown, self.logged = [], []
        stand_ins = {}
        try:
            import qgis.core  # noqa: F401  (real QGIS: use it as it is)
        except ImportError:
            stand_ins = _qgis_stand_ins(self.shown, self.logged)
        # Import rem_task fresh under the stand-ins; patch.dict puts sys.modules
        # back afterwards, so nothing leaks into the other tests.
        self._modules = mock.patch.dict(sys.modules, stand_ins)
        self._modules.start()
        for name in ("river_rem.rem_task", "river_rem.styling",
                     "river_rem.centerline"):
            sys.modules.pop(name, None)
        from river_rem import rem_task
        self.rem_task = rem_task
        self.real_qgis = not stand_ins

    def tearDown(self):
        self._modules.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_failing_task(self, download_side_effect):
        task = self.rem_task.RemTask(
            bbox4326=BBOX, api_key=KEY, out_root=self.tmp,
            use_selected_layer=False, manual_layer=None)
        with mock.patch.object(self.rem_task.dem_selector, "download_dem",
                               side_effect=download_side_effect):
            self.assertFalse(task.run())
        return task

    def _check_reports(self, task):
        self.assertIn("All DEM candidates failed", task.exc)
        self.assertIn("***", task.exc)
        self.assertNotIn(KEY, task.exc)
        if self.real_qgis:  # pragma: no cover - only inside QGIS
            return
        task.finished(False)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(len(self.logged), 1)
        for text in self.shown + self.logged:
            self.assertIn("***", text)
            self.assertNotIn(KEY, text)

    def test_raw_key_in_an_exception_is_scrubbed(self):
        # As if some download path forgot to scrub: the task still must.
        def fail(*a, **k):
            raise RuntimeError("server said: " + _echoed_url() + " " + KEY)
        self._check_reports(self._run_failing_task(fail))

    def test_real_download_path_through_the_task(self):
        # download_dem itself, with requests mocked to a 400 that echoes the key.
        body = "Invalid request " + _echoed_url()
        real_download = self.rem_task.dem_selector.download_dem
        with mock.patch.object(
                self.rem_task.dem_selector.requests, "get",
                side_effect=lambda *a, **k: _FakeResponse(400, body)):
            task = self._run_failing_task(real_download)
        self._check_reports(task)


if __name__ == "__main__":
    unittest.main()
