"""rem_task.py — the background QgsTask that runs the whole REM pipeline.

Orchestration (all in run(), off the main thread):

    1. Pick the highest-available DEM candidate list (dem_selector) and try
       each in order until one downloads -> raw dem.tif (EPSG:4326 GTiff).
    2. Reproject that DEM to the local UTM zone with rem_engine.warp_to_utm
       (in-process gdal.Warp, bilinear) -> dem_utm.tif.
    3. Get a river centerline (centerline): manual layer / Overpass / GRASS.

Threading (code review v1, M2): QGIS Processing is not safe to call off the
main thread, and run() is on a worker thread. Stage 2 therefore no longer uses
processing.run("gdal:warpreproject"); it calls GDAL directly with the same
gdalwarp arguments. The GRASS centerline fallback in Stage 3 still calls
processing.run from this thread: a known, recorded risk (see
centerline.grass_centerline), not a removed one.
    4. Generate the REM (rem_engine): riverrem wrap, native scipy fallback.

run() NEVER touches QgsProject, layers, or any GUI object. It only computes,
reports progress, checks isCanceled(), and stashes results/exception. All
layer-adding + styling + message-bar reporting happens in finished(), which
the task manager calls back on the main thread.
"""

import glob
import os
import shutil
import traceback

from qgis.PyQt.QtCore import QCoreApplication

from qgis.core import (
    Qgis,
    QgsTask,
    QgsProject,
    QgsVectorLayer,
)

from . import dem_selector
from . import centerline as centerline_mod
from . import rem_engine
from . import styling


MESSAGE_CATEGORY = "RiverREM"

_CENTERLINE_LABELS = {
    "manual": "your selected layer",
    "osm": "OpenStreetMap",
    "grass": "GRASS stream network",
}


def _skip_reason(exc):
    """A terse reason a DEM candidate was skipped, for the message bar."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "academic access required"
    if status == 429:
        return "rate-limited"
    if status == 400:
        return "area too large"
    text = str(exc).lower()
    if "empty" in text or "no coverage" in text:
        return "no coverage here"
    return "unavailable"


def _status_of(exc):
    return getattr(getattr(exc, "response", None), "status_code", None)


def _stop_reason(exc, cand):
    """The message to stop the dataset walk with, or None to try the next one.

    A rate limit or a network failure is not something a coarser dataset
    avoids, and a rejected key fails on every tier; walking on only spends
    more of the daily quota (December 2026 review, REM-07). A 401/403 is
    passed over only on USGS1m, the one tier gated to academic keys.
    """
    if isinstance(exc, dem_selector.DownloadAbort):
        return str(exc)
    status = _status_of(exc)
    if status == 429:
        return ("OpenTopography's rate limit was reached (HTTP 429). Wait, "
                "or try again tomorrow; no further datasets were requested.")
    if status in (401, 403) and cand.get("value") != "USGS1m":
        return ("OpenTopography rejected the API key for %s (HTTP %s). Check "
                "the key in River REM Settings." % (cand.get("value"), status))
    return None


def _discard_failed_run(out_root):
    """Remove a run folder that holds no REM, so failed or canceled runs leave
    nothing behind (December 2026 review, REM-11). The folder is this run's
    own, made by the plugin for it; a folder with a REM is never touched."""
    try:
        if out_root and os.path.isdir(out_root) \
                and not glob.glob(os.path.join(out_root, "*_REM.tif")):
            shutil.rmtree(out_root, ignore_errors=True)
    except Exception:
        pass


class RemTask(QgsTask):
    """Runs DEM download -> UTM warp -> centerline -> REM in the background."""

    def __init__(self, bbox4326, api_key, out_root, use_selected_layer, manual_layer):
        """
        bbox4326: (south, north, west, east) in EPSG:4326.
        api_key: OpenTopography API key (passed as a query param downstream).
        out_root: project-level rem_outputs/<slug>_<timestamp>/ folder for this run.
        use_selected_layer: bool — if True, prefer the user's selected line layer.
        manual_layer: path to the manual centerline file, or None. The plugin
            writes the chosen line layer (its selected features when there is
            a selection) to <run folder>/manual_centerline.gpkg on the MAIN
            thread before the task starts, so run() reads a plain file and
            never a live layer (December 2026 review, REM-10).
        """
        super().__init__("Generate River REM", QgsTask.CanCancel)

        self.bbox4326 = bbox4326
        self.api_key = api_key
        self.out_root = out_root
        self.use_selected_layer = use_selected_layer

        self.manual_centerline_path = None
        if use_selected_layer and isinstance(manual_layer, str) and manual_layer:
            self.manual_centerline_path = manual_layer

        self.results = None   # dict on success (see below)
        self.exc = None       # str traceback on failure
        # Current stage's progress band; _progress_cb maps a 0..100 sub-progress
        # into this so download/REM callbacks advance the bar within their phase.
        self._stage_lo = 0.0
        self._stage_hi = 100.0

    # -- helpers --------------------------------------------------------------

    def _progress_cb(self, sub):
        """Map a 0..100 sub-progress (from the download or REM helper) into the
        current stage's band [_stage_lo, _stage_hi] so the bar advances smoothly
        within each phase instead of jumping or sitting frozen."""
        try:
            lo, hi = self._stage_lo, self._stage_hi
            self.setProgress(max(0.0, min(100.0, lo + (hi - lo) * float(sub) / 100.0)))
        except Exception:
            pass

    # -- main work (background thread) ---------------------------------------

    def run(self):
        """Heavy lifting. Returns True on success, False on failure/cancel.

        Stores self.results on success and self.exc on failure. Absolutely no
        QgsProject / layer / GUI access here.
        """
        try:
            south, north, west, east = self.bbox4326
            os.makedirs(self.out_root, exist_ok=True)

            # ---- Stage 1: download the highest-available DEM ----------------
            self.setProgress(2.0)
            if self.isCanceled():
                return False

            candidates = dem_selector.candidate_datasets(south, north, west, east)
            if not candidates:
                raise RuntimeError(
                    "No DEM dataset fits this bounding box. Zoom in to a "
                    "smaller area and try again."
                )

            dem_path = os.path.join(self.out_root, "dem.tif")
            chosen = None
            errors = []
            skipped = []   # higher-res datasets tried-and-skipped before success
            self._stage_lo, self._stage_hi = 2.0, 35.0   # download phase band
            for cand in candidates:
                if self.isCanceled():
                    return False
                try:
                    dem_selector.download_dem(
                        cand, (south, north, west, east),
                        self.api_key, dem_path, progress_cb=self._progress_cb,
                    )
                    chosen = cand
                    break
                except Exception as e:  # try the next coarser dataset
                    label = "%s@%sm" % (
                        cand.get("value", "?"), cand.get("res_m", "?"))
                    # Scrub the API key again here, whatever raised (review M1).
                    errors.append("%s: %s" % (
                        label, dem_selector.scrub_key(e, self.api_key)))
                    stop = _stop_reason(e, cand)
                    if stop:
                        raise RuntimeError(
                            "DEM download stopped:\n  " + "\n  ".join(errors)
                            + "\n" + dem_selector.scrub_key(stop, self.api_key)
                        ) from None
                    skipped.append("%s (%s)" % (
                        cand.get("value", "?"), _skip_reason(e)))
                    continue

            if chosen is None:
                raise RuntimeError(
                    "All DEM candidates failed:\n  " + "\n  ".join(errors)
                )

            # A USGS download can be valid yet cover only part of the view (a
            # border river, open water). It is kept, and the share is reported
            # in the result message (December 2026 review, REM-13).
            coverage = None
            if chosen.get("endpoint") == dem_selector.USGSDEM_ENDPOINT:
                coverage = dem_selector.valid_share(dem_path)

            self.setProgress(35.0)
            if self.isCanceled():
                return False

            # ---- Stage 2: reproject DEM -> local UTM (metric) ---------------
            centroid_lon = (west + east) / 2.0
            centroid_lat = (south + north) / 2.0
            utm_epsg = rem_engine.utm_epsg_for(centroid_lon, centroid_lat)

            dem_utm_path = os.path.join(self.out_root, "dem_utm.tif")
            # In-process gdal.Warp, not processing.run("gdal:warpreproject"):
            # this is a background thread, where QGIS Processing is not safe
            # (code review v1, M2). warp_to_utm passes the exact gdalwarp
            # arguments the algorithm built, with no -s_srs, so the DEM's OWN
            # embedded CRS is used: OpenTopography returns global DEMs in
            # EPSG:4326/4269 but USGS1m comes in a projected metre CRS (UTM).
            # Do not hard-code 4326 or move this back into Processing.
            try:
                rem_engine.warp_to_utm(dem_path, dem_utm_path, utm_epsg)
            except Exception as e:
                raise RuntimeError(
                    "DEM reprojection to UTM failed: %s"
                    % dem_selector.scrub_key(e, self.api_key)) from None
            if not os.path.exists(dem_utm_path):
                raise RuntimeError("DEM reprojection to UTM failed (no output).")
            # The raw download is not used after the warp; dem_utm.tif is kept
            # for the hillshade and the Style panel (December 2026 review,
            # REM-11).
            try:
                os.remove(dem_path)
            except OSError:
                pass

            self.setProgress(50.0)
            if self.isCanceled():
                return False

            # ---- Stage 3: river centerline ----------------------------------
            manual_layer = None
            if self.manual_centerline_path:
                # The file the plugin wrote from the chosen layer. The user
                # asked for it, so an unusable file stops the run rather than
                # quietly using OpenStreetMap (December 2026 review, REM-10).
                manual_layer = QgsVectorLayer(
                    self.manual_centerline_path, "manual_centerline", "ogr"
                )
                if not manual_layer.isValid() \
                        or not os.path.exists(self.manual_centerline_path):
                    raise RuntimeError(
                        "The selected centerline layer could not be read "
                        "back from %s." % self.manual_centerline_path)
                # Pass the plain path: get_centerline reads files only.
                manual_layer = self.manual_centerline_path

            # Known risk (code review v1, M2): when there is no manual layer
            # and Overpass finds no waterway, get_centerline falls back to
            # GRASS through processing.run, still on this worker thread. See
            # centerline.grass_centerline before changing this.
            centerline_info = {}
            centerline_shp = centerline_mod.get_centerline(
                (south, north, west, east),
                dem_utm_path,
                manual_layer=manual_layer,
                info=centerline_info,
            )
            if not centerline_shp or not os.path.exists(centerline_shp):
                raise RuntimeError(
                    "Could not obtain a river centerline (OSM/Overpass empty, "
                    "GRASS fallback failed, no manual layer)."
                )

            self.setProgress(60.0)
            if self.isCanceled():
                return False

            # ---- Stage 4: make the REM --------------------------------------
            self._stage_lo, self._stage_hi = 60.0, 100.0   # REM compute band
            rem_out = rem_engine.make_rem(
                dem_utm_path,
                centerline_shp,
                self.out_root,
                progress_cb=self._progress_cb,
            )
            if not rem_out or not rem_out.get("rem_tif") \
                    or not os.path.exists(rem_out["rem_tif"]):
                raise RuntimeError("REM generation produced no output raster.")

            self.setProgress(100.0)

            # ---- Stash results for finished() (main thread) -----------------
            self.results = {
                "rem_tif": rem_out.get("rem_tif"),
                "viz_tif": rem_out.get("viz_tif"),
                "dataset": chosen.get("value"),
                "res_m": chosen.get("res_m"),
                "is_dsm": chosen.get("is_dsm", False),
                "engine": rem_out.get("engine", "unknown"),
                "out_dir": self.out_root,
                "skipped": skipped,   # higher-res datasets that were unavailable
                "coverage": coverage,  # share of the USGS DEM holding data
                # Which centerline set the river surface (REM-09).
                "centerline": centerline_info.get("source"),
                "overpass_failure": centerline_info.get("overpass_failure"),
                # How far that line can be trusted (REM-202).
                "centerline_partial": centerline_info.get("partial"),
                "streams_dropped": centerline_info.get("streams_dropped"),
                "centerline_span": centerline_info.get("span"),
            }
            return True

        except Exception:
            # Capture the full traceback as a string; surface it in finished().
            # It reaches the message bar and QgsMessageLog, so the API key is
            # scrubbed from it (code review v1, M1).
            self.exc = dem_selector.scrub_key(
                traceback.format_exc(), self.api_key)
            return False

    def success_message(self):
        """(text, is_warning) for the message bar after a successful run."""
        r = self.results or {}
        dsm_note = " (DSM)" if r.get("is_dsm") else ""
        res = r.get("res_m")
        res_txt = ("%s m" % res) if res is not None else "?"
        msg = "Used %s @ %s%s via %s" % (
            r.get("dataset", "?"), res_txt, dsm_note, r.get("engine", "?"))
        warn = False
        source = r.get("centerline")
        if source:
            msg += ", centerline: %s" % _CENTERLINE_LABELS.get(source, source)
            if source == "grass" and r.get("overpass_failure"):
                msg += " (OpenStreetMap failed: %s)" % r["overpass_failure"]
                warn = True
        if r.get("streams_dropped"):
            msg += " — measured from the river, not the mapped streams"
        if r.get("centerline_partial"):
            msg += (" — OpenStreetMap's reply was incomplete; part of the "
                    "river may be missing")
            warn = True
        span = r.get("centerline_span")
        if span is not None and span < centerline_mod.SHORT_LINE_SHARE:
            msg += (" — the river line spans only %.0f%% of the view; heights "
                    "far from it are unreliable" % (100.0 * span))
            warn = True
        coverage = r.get("coverage")
        if coverage is not None and coverage < dem_selector.PARTIAL_COVERAGE_SHARE:
            msg += " — elevation data covers only %.0f%% of the view" % (
                100.0 * coverage)
            warn = True
        skipped = r.get("skipped") or []
        if skipped:
            msg += " — skipped higher-res: " + ", ".join(skipped)
            warn = True
        return msg, warn

    # -- callback (MAIN thread) ----------------------------------------------

    def finished(self, result):
        """Add + style layers and report to the message bar — MAIN thread only.

        `result` is the bool run() returned. On success we add the raw REM
        (styled) and, if present, the riverrem viz on top, then post an info
        message naming the dataset/resolution/engine actually used. On failure
        or cancel we post a warning with the captured error (non-blocking).
        """
        from qgis.utils import iface  # imported here so the module imports clean

        if result and self.results:
            try:
                styling.load_results(self.results)
            except Exception:
                # Don't let a styling hiccup swallow the success message.
                pass

            msg, warn = self.success_message()
            level = Qgis.Warning if warn else Qgis.Info
            if iface is not None:
                iface.messageBar().pushMessage(
                    "River REM", msg, level=level, duration=14
                )
            return

        # Failure / cancellation path. A run folder with no REM is removed.
        _discard_failed_run(self.out_root)
        if self.isCanceled():
            detail = "Canceled before completion."
        else:
            detail = self.exc or "Unknown error (no traceback captured)."

        # Keep the message bar line short; the full traceback goes to the log.
        first_line = detail.strip().splitlines()[-1] if detail.strip() else detail
        if iface is not None:
            iface.messageBar().pushMessage(
                "River REM", "Failed: %s" % first_line,
                level=Qgis.Warning, duration=0,
            )
        QgsProject.instance()  # touch to keep import used; harmless on main thread
        # Log full detail for debugging.
        try:
            from qgis.core import QgsMessageLog
            QgsMessageLog.logMessage(detail, MESSAGE_CATEGORY, level=Qgis.Warning)
        except Exception:
            pass

    @staticmethod
    def tr(message):
        return QCoreApplication.translate("RemTask", message)
