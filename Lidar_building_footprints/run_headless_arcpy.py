# -*- coding: utf-8 -*-
"""
Headless ArcPy CLI for LiDAR Building Footprints
================================================
Runs the ArcGIS Pro toolbox (LidarBuildingFootprints.pyt) completely headless
via ArcGIS Pro's standalone Python (propy.bat / arcgispro-py3) — no ArcGIS Pro
GUI required.

Examples:
  Single .laz with AOI:
    run_headless_arcpy.bat ^
      -i bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz ^
      -o Lidar_building_footprints.gdb\\Shawnigan_Buildings ^
      --aoi Lidar_building_footprints.gdb\\TEST_AOI\\TEST_AOI_Shawnigan

  Batch folder (one combined output):
    run_headless_arcpy.bat -i D:\\LidarTiles -o D:\\Out\\Buildings.gdb\\All_Buildings --recursive

  Batch folder (separate polygon FC, _points FC, and .kml per .laz tile):
    run_headless_arcpy.bat -i D:\\LidarTiles -o D:\\Out\\Buildings.gdb --per-tile
"""

import argparse
import datetime
import importlib.machinery
import importlib.util
import os
import re
import sys
import traceback


class ConsoleMessages:
    """Drop-in replacement for ArcGIS Pro's tool `messages` object with live stdout/log streaming."""

    def __init__(self, log_file=None):
        self._log_fh = open(log_file, "a", encoding="utf-8") if log_file else None

    def _emit(self, level, text):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] [{level}] {text}"
        print(line, flush=True)
        if self._log_fh:
            self._log_fh.write(line + "\n")
            self._log_fh.flush()

    def addMessage(self, text):
        self._emit("INFO", text)

    def addWarningMessage(self, text):
        self._emit("WARN", text)

    def addErrorMessage(self, text):
        self._emit("ERROR", text)

    def close(self):
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None


def _load_pyt_module(pyt_path):
    """Load LidarBuildingFootprints.pyt directly as a Python module."""
    loader = importlib.machinery.SourceFileLoader("lidar_bldg_pyt", pyt_path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _sanitize_fc_name(name):
    """Return a valid File Geodatabase feature class name from a tile filename."""
    stem = os.path.splitext(os.path.basename(name))[0]
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", stem)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"bldg_{cleaned}"
    return cleaned[:100]


def _ensure_parent_gdb(out_path):
    """Create the target File Geodatabase automatically if it does not yet exist."""
    import arcpy

    # Walk path to find a .gdb segment
    norm = os.path.abspath(out_path)
    cur = norm
    gdb_path = None
    while cur:
        parent, name = os.path.split(cur)
        if name.lower().endswith(".gdb"):
            gdb_path = cur
            break
        if parent == cur:
            break
        cur = parent

    if gdb_path and not arcpy.Exists(gdb_path):
        gdb_parent, gdb_name = os.path.split(gdb_path)
        os.makedirs(gdb_parent, exist_ok=True)
        arcpy.management.CreateFileGDB(gdb_parent, gdb_name)


def _run_single(pyt_mod, input_paths, out_fc, args, messages):
    """Populate ExtractBuildingFootprints parameters and execute headless."""
    import arcpy

    _ensure_parent_gdb(out_fc)

    tool = pyt_mod.ExtractBuildingFootprints()
    params = tool.getParameterInfo()

    if input_paths:
        params[pyt_mod.IDX_IN_LIDAR].values = [os.path.abspath(p) for p in input_paths]
    params[pyt_mod.IDX_OUT_FOOTPRINTS].value = os.path.abspath(out_fc)
    params[pyt_mod.IDX_AUTO_FETCH_LIDARBC].value = args.fetch_lidarbc
    if args.lidarbc_year:
        params[pyt_mod.IDX_LIDARBC_YEAR].value = str(args.lidarbc_year)
    params[pyt_mod.IDX_MAX_DOWNLOAD_TILES].value = args.max_download_tiles
    params[pyt_mod.IDX_CLASS_MODE].value = args.mode
    params[pyt_mod.IDX_CELL_SIZE].value = args.cell_size
    params[pyt_mod.IDX_MIN_AREA].value = args.min_area
    params[pyt_mod.IDX_MIN_HEIGHT].value = args.min_height
    params[pyt_mod.IDX_REGULARIZE].value = not args.no_regularize
    params[pyt_mod.IDX_REG_METHOD].value = args.reg_method
    params[pyt_mod.IDX_REG_TOLERANCE].value = args.reg_tolerance
    params[pyt_mod.IDX_DETECT_CIRCLES].value = not args.no_detect_circles
    params[pyt_mod.IDX_VEG_FILTER_MODE].value = args.veg_filter
    if args.imagery:
        params[pyt_mod.IDX_IN_IMAGERY].value = os.path.abspath(args.imagery)
    params[pyt_mod.IDX_MAX_VEG_FRAC].value = args.max_veg_fraction
    params[pyt_mod.IDX_BRIDGE_FILTER].value = not args.no_bridge_filter
    params[pyt_mod.IDX_CONTEXT_FILTER].value = not args.no_context_filter
    if args.roads:
        params[pyt_mod.IDX_IN_ROADS].value = os.path.abspath(args.roads)
    params[pyt_mod.IDX_CONTEXT_SMALL_AREA].value = args.context_small_area
    params[pyt_mod.IDX_CONTEXT_MAX_DIST].value = args.context_max_dist
    params[pyt_mod.IDX_CLASSIFY_METHOD].value = args.classify_method
    params[pyt_mod.IDX_RECLASS_VEG].value = not args.no_reclass_veg
    params[pyt_mod.IDX_FILL_HOLES].value = args.fill_holes
    params[pyt_mod.IDX_COMPUTE_HEIGHTS].value = not args.no_heights
    params[pyt_mod.IDX_RECURSIVE].value = args.recursive
    params[pyt_mod.IDX_KEEP_INTERMEDIATES].value = args.keep_intermediates

    if args.aoi:
        aoi_abs = os.path.abspath(args.aoi)
        if os.path.splitext(aoi_abs)[1].lower() in (".kml", ".kmz", ".geojson", ".json"):
            params[pyt_mod.IDX_AOI_FILE].value = aoi_abs
        else:
            params[pyt_mod.IDX_AOI_BOUNDARY].value = aoi_abs
    if args.epsg:
        params[pyt_mod.IDX_SPATIAL_REF].value = arcpy.SpatialReference(args.epsg)
    if args.scratch_folder:
        os.makedirs(args.scratch_folder, exist_ok=True)
        params[pyt_mod.IDX_SCRATCH_FOLDER].value = os.path.abspath(args.scratch_folder)

    tool.execute(params, messages)


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Run LiDAR Building Footprints extraction headless using ArcGIS Pro's ArcPy.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-i",
        "--input",
        nargs="+",
        default=None,
        help="One or more .laz/.las/.zlas files or folders (optional if using --fetch-lidarbc with --aoi).",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        help=(
            "Output polygon feature class path (e.g. C:\\out\\Buildings.gdb\\footprints), "
            "or a .gdb path when using --per-tile. Automatically creates <name>_points and <name>.kml."
        ),
    )
    parser.add_argument(
        "--aoi",
        default=None,
        help="Optional Area of Interest polygon feature class / shapefile path (required with --fetch-lidarbc).",
    )
    parser.add_argument(
        "--fetch-lidarbc",
        action="store_true",
        help="Auto-download overlapping .laz tiles from BC LidarBC Open Data (nrs.objectstore.gov.bc.ca/gdwuts) for --aoi.",
    )
    parser.add_argument(
        "--lidarbc-year",
        default=None,
        help="Optional 4-digit acquisition year to prefer when using --fetch-lidarbc (default: newest available).",
    )
    parser.add_argument(
        "--max-download-tiles",
        type=int,
        default=64,
        help="Safety limit on the maximum number of LidarBC tiles to auto-download (0 = unlimited).",
    )
    parser.add_argument(
        "--mode",
        choices=["AUTO", "USE_EXISTING_CLASS6", "FORCE_RECLASSIFY"],
        default="AUTO",
        help="Building classification mode.",
    )
    parser.add_argument(
        "--cell-size",
        type=float,
        default=0.5,
        help="Raster cell size in map units.",
    )
    parser.add_argument(
        "--min-area",
        default="10 SquareMeters",
        help="Minimum building footprint area (ArcGIS areal unit string).",
    )
    parser.add_argument(
        "--min-height",
        default="2.0 Meters",
        help="Minimum rooftop height above ground (ArcGIS linear unit string).",
    )
    parser.add_argument(
        "--no-regularize",
        action="store_true",
        help="Skip 3D Analyst RegularizeBuildingFootprint.",
    )
    parser.add_argument(
        "--reg-method",
        choices=["RIGHT_ANGLES", "RIGHT_ANGLES_AND_DIAGONALS", "ANY_ANGLES", "CIRCLE"],
        default="RIGHT_ANGLES",
        help="Regularization method.",
    )
    parser.add_argument(
        "--reg-tolerance",
        type=float,
        default=1.0,
        help="Regularization tolerance in map units.",
    )
    parser.add_argument(
        "--no-detect-circles",
        action="store_true",
        help="Disable automatic circular structure detection (silos/tanks).",
    )
    parser.add_argument(
        "--veg-filter",
        choices=["AUTO_OPEN_IMAGERY", "LOCAL_IMAGERY", "NONE"],
        default="AUTO_OPEN_IMAGERY",
        help="Spectral vegetation filter mode (auto-downloads GeoBC WMS / Esri World Imagery into scratch by default).",
    )
    parser.add_argument(
        "--imagery",
        default=None,
        help="Path to local 3-band RGB or 4-band RGB+NIR orthophoto (used when --veg-filter LOCAL_IMAGERY).",
    )
    parser.add_argument(
        "--max-veg-fraction",
        type=float,
        default=0.60,
        help="Drop candidate polygons whose spectral vegetation fraction exceeds this value (0-1).",
    )
    parser.add_argument(
        "--no-bridge-filter",
        action="store_true",
        help="Disable bridge/overpass filtering (BC MoTI / DRA / Rail WFS + offline abutment-ramp check).",
    )
    parser.add_argument(
        "--no-context-filter",
        action="store_true",
        help="Disable rural contextual isolation filter for tiny polygons deep in timber.",
    )
    parser.add_argument(
        "--roads",
        default=None,
        help="Optional roads/access polyline feature class for contextual isolation filtering.",
    )
    parser.add_argument(
        "--context-small-area",
        default="25 SquareMeters",
        help="Small polygon area threshold for isolation filter.",
    )
    parser.add_argument(
        "--context-max-dist",
        default="150 Meters",
        help="Maximum distance from a larger building or road for small structures.",
    )
    parser.add_argument(
        "--classify-method",
        choices=["AGGRESSIVE", "STANDARD"],
        default="AGGRESSIVE",
        help="ClassifyLasBuilding sensitivity method.",
    )
    parser.add_argument(
        "--no-reclass-veg",
        action="store_true",
        help="Do not reset Class 3/4/5/12 points to Class 1 before ClassifyLasBuilding.",
    )
    parser.add_argument(
        "--fill-holes",
        default="10 SquareMeters",
        help="Fill interior roof holes smaller than this area (use '0 SquareMeters' to disable).",
    )
    parser.add_argument(
        "--no-heights",
        action="store_true",
        help="Skip Ground DTM / roof elevation & building height attribution.",
    )
    parser.add_argument(
        "--epsg",
        type=int,
        default=None,
        help="Optional EPSG code to override missing spatial reference.",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Include subfolders when input is a folder.",
    )
    parser.add_argument(
        "--per-tile",
        action="store_true",
        help=(
            "Process each discovered LiDAR file independently into --output (which should be a .gdb path), "
            "producing <tile>, <tile>_points, and <tile>.kml for each file."
        ),
    )
    parser.add_argument(
        "--scratch-folder",
        default=None,
        help="Optional local SSD scratch folder (defaults to system TEMP).",
    )
    parser.add_argument(
        "--keep-intermediates",
        action="store_true",
        help="Keep temporary LAS dataset and intermediate rasters.",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Optional path to append timestamped log messages.",
    )
    return parser


def main():
    args = build_arg_parser().parse_args()
    messages = ConsoleMessages(log_file=args.log_file)

    try:
        try:
            import arcpy  # noqa: F401
        except ImportError:
            messages.addErrorMessage(
                "Could not import arcpy. Run this script using ArcGIS Pro's Python "
                "(e.g. run_headless_arcpy.bat or propy.bat)."
            )
            return 2

        pyt_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "LidarBuildingFootprints.pyt"
        )
        if not os.path.isfile(pyt_path):
            messages.addErrorMessage(f"Toolbox not found: {pyt_path}")
            return 2

        pyt_mod = _load_pyt_module(pyt_path)

        if not args.input and not args.fetch_lidarbc:
            messages.addErrorMessage(
                "Specify -i/--input local LiDAR files OR --fetch-lidarbc with --aoi."
            )
            return 2
        if args.fetch_lidarbc and not args.aoi:
            messages.addErrorMessage("--aoi is required when using --fetch-lidarbc.")
            return 2

        if args.per_tile:
            if not args.input:
                messages.addErrorMessage("--per-tile requires local -i/--input files or folder.")
                return 2
            lidar_files = pyt_mod._discover_lidar_files(args.input, recursive=args.recursive)
            if not lidar_files:
                messages.addErrorMessage("No .laz, .las, or .zlas files found for --per-tile batch.")
                return 1

            out_gdb = os.path.abspath(args.output)
            if not out_gdb.lower().endswith(".gdb"):
                messages.addErrorMessage(
                    "When using --per-tile, --output must be a File Geodatabase path ending in .gdb."
                )
                return 2
            _ensure_parent_gdb(out_gdb)

            messages.addMessage(f"Starting per-tile batch for {len(lidar_files)} file(s) -> {out_gdb}")
            failures = []
            for idx, lfile in enumerate(lidar_files, start=1):
                fc_name = _sanitize_fc_name(lfile)
                out_fc = os.path.join(out_gdb, fc_name)
                messages.addMessage(
                    f"=== Tile {idx}/{len(lidar_files)}: {os.path.basename(lfile)} -> {fc_name} ==="
                )
                try:
                    _run_single(pyt_mod, [lfile], out_fc, args, messages)
                except Exception as exc:
                    messages.addErrorMessage(f"Tile failed ({os.path.basename(lfile)}): {exc}")
                    failures.append((lfile, str(exc)))

            if failures:
                messages.addWarningMessage(
                    f"Batch completed with {len(failures)} failure(s) out of {len(lidar_files)} tile(s)."
                )
                return 1
            messages.addMessage(f"Batch completed cleanly for all {len(lidar_files)} tile(s).")
            return 0

        _run_single(pyt_mod, args.input, args.output, args, messages)
        return 0

    except Exception as exc:
        messages.addErrorMessage(f"Unhandled error: {exc}")
        traceback.print_exc()
        return 1
    finally:
        messages.close()


if __name__ == "__main__":
    sys.exit(main())
