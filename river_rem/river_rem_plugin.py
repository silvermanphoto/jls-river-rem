# -*- coding: utf-8 -*-
"""River REM — main plugin class.

Owns the toolbar/menu actions and the one-button flow entry point. The actual
download + REM compute happens off the GUI thread in RemTask (rem_task.py);
this class only:
  - reads the current canvas extent + CRS,
  - transforms it to an EPSG:4326 lat/lon bbox,
  - runs the zoom-out / zoom-in guardrails,
  - validates that an API key is present,
  - and launches RemTask via the QGIS task manager.

Nothing here blocks the UI.
"""

import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
    Qgis,
)

from .settings_dialog import SettingsDialog, get_api_key, get_use_selected_layer

# --- Guardrail tuning knobs (km^2). Joel iterates by number — keep them here. --
# Below this the view is so tight the DEM/centerline would be useless: zoom out.
MIN_AREA_KM2 = 0.05
# Above this we refuse (and it would blow past dataset caps): zoom in. Raised to
# 25,000 km^2 to unblock regional COP30 (30 m) scenes; native_rem chunks the
# interpolation so the larger pixel counts stay within memory.
MAX_AREA_KM2 = 25000.0

_PLUGIN_DIR = os.path.dirname(__file__)
_ICON_PATH = os.path.join(_PLUGIN_DIR, "icon.png")
_MENU_LABEL = "&River REM"


def _bbox_area_km2(south, north, west, east):
    """Rough lat/lon-bbox area in km^2 (cos-latitude correction at the centroid).

    Good enough for the zoom guardrails; the precise per-dataset area check
    lives in dem_selector.bbox_area_km2.
    """
    import math

    lat_mid = math.radians((south + north) / 2.0)
    # 1 deg latitude ~ 111.32 km; longitude shrinks by cos(lat).
    height_km = abs(north - south) * 111.32
    width_km = abs(east - west) * 111.32 * max(math.cos(lat_mid), 0.0)
    return height_km * width_km


class RiverRemPlugin:
    """The QGIS plugin object QGIS instantiates via classFactory."""

    def __init__(self, iface):
        self.iface = iface
        self.actions = []
        self._action_run = None
        self._action_settings = None
        self._action_style = None
        self._style_panel = None
        self._task = None
        # True while a RemTask is queued or running: a second click is refused
        # (December 2026 review, REM-08).
        self._busy = False

    # -- lifecycle -------------------------------------------------------------

    def initGui(self):  # noqa: N802 (QGIS-mandated name)
        """Add the toolbar button + menu items. Idempotent-safe per QGIS lifecycle."""
        icon = QIcon(_ICON_PATH) if os.path.exists(_ICON_PATH) else QIcon()

        # Main one-button action: toolbar + plugin menu.
        self._action_run = QAction(icon, "Generate River REM", self.iface.mainWindow())
        self._action_run.setToolTip(
            "Build a Relative Elevation Model for the current map view"
        )
        self._action_run.triggered.connect(self.run)
        self.iface.addToolBarIcon(self._action_run)
        self.iface.addPluginToRasterMenu(_MENU_LABEL, self._action_run)
        self.actions.append(self._action_run)

        # Live Style panel action: plugin menu only.
        self._action_style = QAction(
            "River REM Style…", self.iface.mainWindow()
        )
        self._action_style.setToolTip(
            "Palette + hillshade controls for the loaded REM (no re-download)"
        )
        self._action_style.triggered.connect(self.open_style_panel)
        self.iface.addPluginToRasterMenu(_MENU_LABEL, self._action_style)
        self.actions.append(self._action_style)

        # Settings action: plugin menu only.
        self._action_settings = QAction(
            "River REM Settings…", self.iface.mainWindow()
        )
        self._action_settings.triggered.connect(self.open_settings)
        self.iface.addPluginToRasterMenu(_MENU_LABEL, self._action_settings)
        self.actions.append(self._action_settings)

    def unload(self):
        """Remove everything initGui added. Safe to call even if partially set up."""
        for action in self.actions:
            try:
                self.iface.removePluginRasterMenu(_MENU_LABEL, action)
            except Exception:
                pass
            try:
                self.iface.removeToolBarIcon(action)
            except Exception:
                pass
        self.actions = []
        self._action_run = None
        self._action_settings = None
        self._action_style = None
        if self._style_panel is not None:
            try:
                self.iface.removeDockWidget(self._style_panel)
                self._style_panel.deleteLater()
            except Exception:
                pass
            self._style_panel = None

    # -- settings --------------------------------------------------------------

    def open_settings(self):
        """Show the settings dialog (API key + centerline override)."""
        dlg = SettingsDialog(self.iface.mainWindow())
        dlg.exec_()

    # -- live style panel ------------------------------------------------------

    def _ensure_style_panel(self):
        """Lazily create + dock the live Style panel."""
        if self._style_panel is None:
            from .style_panel import StylePanel
            from qgis.PyQt.QtCore import Qt

            self._style_panel = StylePanel(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self._style_panel)
        return self._style_panel

    def open_style_panel(self):
        """Show the Style panel and point it at the current REM."""
        panel = self._ensure_style_panel()
        panel.show()
        panel.raise_()
        panel.refresh_target()

    # -- the one-button flow ---------------------------------------------------

    def run(self):
        """Read the canvas, validate, and launch the background REM task."""
        if self._busy:
            self._message(
                "A River REM is already being built. Wait for it to finish.",
                level=Qgis.Warning,
            )
            return

        api_key = get_api_key()
        if not api_key:
            # No key -> open settings and tell the user why, then stop.
            self._message(
                "Set your OpenTopography API key in River REM Settings first.",
                level=Qgis.Warning,
            )
            self.open_settings()
            # Re-check: if they just entered it, proceed; otherwise bail quietly.
            api_key = get_api_key()
            if not api_key:
                return

        # Current canvas extent + CRS -> EPSG:4326 bbox.
        canvas = self.iface.mapCanvas()
        extent = canvas.extent()
        src_crs = canvas.mapSettings().destinationCrs()
        dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
        transform = QgsCoordinateTransform(
            src_crs, dst_crs, QgsProject.instance().transformContext()
        )

        try:
            bbox = transform.transformBoundingBox(extent)
        except Exception as exc:  # pragma: no cover - defensive on exotic CRS
            self._message(
                "Could not transform the map extent to lat/lon: {}".format(exc),
                level=Qgis.Critical,
            )
            return

        # QgsRectangle: xMin/xMax = west/east, yMin/yMax = south/north.
        west = bbox.xMinimum()
        east = bbox.xMaximum()
        south = bbox.yMinimum()
        north = bbox.yMaximum()

        if north <= south or east <= west:
            self._message(
                "The current map view has no area. Zoom to a river and try again.",
                level=Qgis.Warning,
            )
            return

        # Zoom-out / zoom-in guardrails.
        area_km2 = _bbox_area_km2(south, north, west, east)
        if area_km2 > MAX_AREA_KM2:
            self._message(
                "This view covers ~{:,.0f} km² — too large for a REM. "
                "Zoom in to under {:,.0f} km² and try again.".format(
                    area_km2, MAX_AREA_KM2
                ),
                level=Qgis.Warning,
            )
            return
        if area_km2 < MIN_AREA_KM2:
            self._message(
                "This view is tiny (~{:.3f} km²). Zoom out a little so the "
                "DEM and centerline have something to work with.".format(area_km2),
                level=Qgis.Warning,
            )
            return

        # Outputs go beside the saved project. With no saved project there is
        # nowhere sensible to write (the old fallback was QGIS's own plugins
        # folder), so ask for a save (December 2026 review, REM-11).
        if not self._output_base():
            self._message(
                "Save the QGIS project first: River REM writes its files to a "
                "rem_outputs folder beside the project.",
                level=Qgis.Warning,
            )
            return

        # Optional manual centerline: the active line layer, only if the toggle
        # is on. It must be a usable line layer, or the run stops and says so
        # (December 2026 review, REM-10).
        use_selected = get_use_selected_layer()
        line_layer = None
        if use_selected:
            line_layer = self.iface.activeLayer()
            problem = self._line_layer_problem(line_layer)
            if problem:
                self._message(problem, level=Qgis.Warning)
                return

        # Output root: a per-run rem_outputs/<slug>_<timestamp>/ subfolder so we
        # never litter the user's project directory with bare dem.tif/REM files.
        out_root = self._run_output_dir(south, north, west, east)

        manual_layer = None
        if line_layer is not None:
            manual_layer, error = self._write_manual_centerline(line_layer, out_root)
            if error:
                try:
                    os.rmdir(out_root)   # still empty: nothing was written
                except OSError:
                    pass
                self._message(error, level=Qgis.Warning)
                return

        # Build + launch the task. RemTask owns all heavy work and touches
        # layers/QgsProject only in finished() on the main thread.
        from .rem_task import RemTask

        task = RemTask(
            bbox4326=(south, north, west, east),
            api_key=api_key,
            out_root=out_root,
            use_selected_layer=use_selected,
            manual_layer=manual_layer,
        )
        # Keep a reference so the task isn't garbage-collected mid-run.
        self._task = task
        # When the REM finishes loading, pop the live Style panel on the new layer.
        task.taskCompleted.connect(self.open_style_panel)
        # Clear the busy flag on either ending. The slot never touches the
        # finished task: the task manager deletes it.
        task.taskCompleted.connect(self._clear_busy)
        task.taskTerminated.connect(self._clear_busy)
        self._busy = True
        if not QgsApplication.taskManager().addTask(task):
            self._busy = False

        self._message(
            "Building River REM for the current view… (running in the background)",
            level=Qgis.Info,
        )

    # -- helpers ---------------------------------------------------------------

    def _clear_busy(self, *args):
        self._busy = False
        self._task = None

    @staticmethod
    def _line_layer_problem(layer):
        """Why ``layer`` can't be the manual centerline, or None if it can."""
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            return ("The setting to use your selected line layer is on, but "
                    "the highlighted layer is not a line layer. Highlight the "
                    "river line in the Layers panel, or turn the setting off.")
        if layer.geometryType() != QgsWkbTypes.LineGeometry:
            return ("The highlighted layer '%s' holds no lines. Highlight the "
                    "river line layer, or turn the setting off." % layer.name())
        if not layer.crs().isValid():
            return ("The highlighted layer '%s' has no coordinate reference "
                    "system. Set one in its properties and try again."
                    % layer.name())
        return None

    @staticmethod
    def _write_manual_centerline(layer, out_root):
        """Write ``layer`` (its selected features when there is a selection,
        unsaved edits included) to <out_root>/manual_centerline.gpkg on the
        main thread. Returns (path, None) or (None, error message)."""
        path = os.path.join(out_root, "manual_centerline.gpkg")
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "GPKG"
        opts.layerName = "manual_centerline"
        opts.onlySelectedFeatures = layer.selectedFeatureCount() > 0
        result = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, QgsProject.instance().transformContext(), opts)
        if result[0] != QgsVectorFileWriter.NoError or not os.path.exists(path):
            return None, ("Could not copy the layer '%s' for River REM: %s"
                          % (layer.name(), result[1] or "unknown error"))
        return path, None

    def _output_base(self):
        """Base dir for rem_outputs/: the saved project's dir, or None when the
        project has never been saved."""
        return QgsProject.instance().homePath() or None

    def _run_output_dir(self, south, north, west, east):
        """Create and return a per-run rem_outputs/<lat>_<lon>_<timestamp>/ folder.

        Keeps each run's DEM / centerline / REM together and out of the user's
        project directory. Lat/lon are the bbox centre, signed, so the folder is
        self-describing.
        """
        import datetime

        lat = (south + north) / 2.0
        lon = (west + east) / 2.0
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = "rem_{:.4f}_{:.4f}_{}".format(lat, lon, stamp)
        run_dir = os.path.join(self._output_base(), "rem_outputs", slug)
        os.makedirs(run_dir, exist_ok=True)
        return run_dir

    def _message(self, text, level=None):
        """Push a non-blocking message to the QGIS message bar."""
        if level is None:
            level = Qgis.Info
        self.iface.messageBar().pushMessage("River REM", text, level=level, duration=8)
