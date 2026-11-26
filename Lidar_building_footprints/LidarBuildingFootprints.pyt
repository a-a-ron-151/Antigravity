# -*- coding: utf-8 -*-
"""
ArcGIS Pro Python Toolbox: LiDAR Building Footprints
====================================================
Extracts and regularizes building footprint polygons from LAZ / LAS / ZLAS
point cloud files in ArcGIS Pro using 3D Analyst and Spatial Analyst.

Workflow:
  1. Discover input .laz / .las / .zlas files (single file, multiple files,
     or folder / recursive batch).
  2. Build a LAS Dataset and inspect ASPRS point classification statistics.
  3. Auto-detect ASPRS Class 6 (Building):
       - If present (and mode is AUTO or USE_EXISTING_CLASS6): read the source
         .laz directly without decompression.
       - If absent (or mode is FORCE_RECLASSIFY): convert to uncompressed .las
         in a fast local scratch directory, run Classify LAS Ground if Class 2
         is absent, and run Classify LAS Building (3D Analyst).
  4. Rasterize Class 6 building points, apply 8-neighbor majority filtering to
     remove single-pixel noise/pinholes without merging adjacent buildings, and
     convert to polygons.
  5. Filter polygons by minimum building area and optionally fill small
     interior roof holes (skylights/vents).
  6. Regularize footprints into crisp architectural geometry using 3D Analyst
     Regularize Building Footprint.
  7. Optionally derive bare-earth Ground DTM (Class 2) and calculate per-building
     roof elevations and height-above-ground attributes (ready for 3D extrusion).
"""

import csv
import html
import json
import math
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import arcpy


# ---------------------------------------------------------------------------
# Parameter index constants
# ---------------------------------------------------------------------------
IDX_IN_LIDAR = 0
IDX_OUT_FOOTPRINTS = 1
IDX_AOI_BOUNDARY = 2
IDX_AOI_SELECTED_ONLY = 3
IDX_AOI_FILE = 4
IDX_AUTO_FETCH_LIDARBC = 5
IDX_LIDARBC_YEAR = 6
IDX_MAX_DOWNLOAD_TILES = 7
IDX_CLASS_MODE = 8
IDX_CELL_SIZE = 9
IDX_MIN_AREA = 10
IDX_MIN_HEIGHT = 11
IDX_REGULARIZE = 12
IDX_REG_METHOD = 13
IDX_REG_TOLERANCE = 14
IDX_DETECT_CIRCLES = 15
IDX_VEG_FILTER_MODE = 16
IDX_IN_IMAGERY = 17
IDX_MAX_VEG_FRAC = 18
IDX_BRIDGE_FILTER = 19
IDX_CONTEXT_FILTER = 20
IDX_IN_ROADS = 21
IDX_CONTEXT_SMALL_AREA = 22
IDX_CONTEXT_MAX_DIST = 23
IDX_CLASSIFY_METHOD = 24
IDX_RECLASS_VEG = 25
IDX_FILL_HOLES = 26
IDX_COMPUTE_HEIGHTS = 27
IDX_SPATIAL_REF = 28
IDX_RECURSIVE = 29
IDX_SCRATCH_FOLDER = 30
IDX_KEEP_INTERMEDIATES = 31
IDX_OUT_POINTS = 32
IDX_OUT_KML = 33

LIDARBC_BUCKET_URL = "https://nrs.objectstore.gov.bc.ca/gdwuts"
DATABC_WFS_URL = "https://openmaps.gov.bc.ca/geo/pub/ows"
DATABC_MOTI_BRIDGES_LAYER = "pub:WHSE_IMAGERY_AND_BASE_MAPS.MOT_ROAD_STRUCTURE_SP"
DATABC_DRA_ROADS_LAYER = "pub:WHSE_BASEMAPPING.DRA_DGTL_ROAD_ATLAS_MPAR_SP"
DATABC_RAIL_LAYER = "pub:WHSE_BASEMAPPING.GBA_RAILWAY_TRACKS_SP"
NTS_250K_LETTERS = [
    ["d", "c", "b", "a"],  # row 0 (South)
    ["e", "f", "g", "h"],  # row 1
    ["l", "k", "j", "i"],  # row 2
    ["m", "n", "o", "p"],  # row 3 (North)
]

VALID_LIDAR_EXTENSIONS = (".laz", ".las", ".zlas")
MIN_CLASS_POINTS_THRESHOLD = 50

ASPRS_CLASS_NAMES = {
    0: "Created / Never Classified",
    1: "Unclassified",
    2: "Ground",
    3: "Low Vegetation",
    4: "Medium Vegetation",
    5: "High Vegetation",
    6: "Building",
    7: "Low Point (Noise)",
    8: "Model Key-Point",
    9: "Water",
    10: "Rail",
    11: "Road Surface",
    12: "Overlap / Reserved",
    13: "Wire - Guard",
    14: "Wire - Conductor",
    15: "Transmission Tower",
    16: "Wire-Structure Connector",
    17: "Bridge Deck",
    18: "High Noise",
}

AREA_TO_SQM = {
    "squaremeters": 1.0,
    "squaremeter": 1.0,
    "sqmeters": 1.0,
    "sqm": 1.0,
    "m2": 1.0,
    "squarefeet": 0.09290304,
    "squarefoot": 0.09290304,
    "squarefeetint": 0.09290304,
    "squarefeetus": 0.09290341161327483,
    "sqft": 0.09290304,
    "squareyards": 0.83612736,
    "squarekilometers": 1_000_000.0,
    "squaremiles": 2_589_988.110336,
    "hectares": 10_000.0,
    "hectare": 10_000.0,
    "acres": 4_046.8564224,
    "acre": 4_046.8564224,
    "ares": 100.0,
    "squarecentimeters": 0.0001,
    "squaremillimeters": 0.000001,
    "squareinches": 0.00064516,
}

LINEAR_TO_METERS = {
    "meters": 1.0,
    "meter": 1.0,
    "m": 1.0,
    "feet": 0.3048,
    "foot": 0.3048,
    "feetint": 0.3048,
    "feetus": 1200.0 / 3937.0,
    "ft": 0.3048,
    "yards": 0.9144,
    "kilometers": 1000.0,
    "miles": 1609.344,
    "centimeters": 0.01,
    "millimeters": 0.001,
    "inches": 0.0254,
}


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
def _parse_multivalue_paths(param):
    """Extract a clean list of filesystem paths from a multiValue parameter."""
    raw_items = []
    if getattr(param, "values", None):
        for item in param.values:
            val = getattr(item, "value", item)
            if val is not None:
                text = str(val).strip()
                if text:
                    raw_items.append(text)
    elif getattr(param, "valueAsText", None):
        raw_text = param.valueAsText.strip()
        if raw_text:
            raw_items = [
                p.strip()
                for p in re.split(r";(?=(?:[^'\"]*['\"][^'\"]*['\"])*[^'\"]*$)", raw_text)
            ]

    cleaned = []
    for item in raw_items:
        path = item.strip()
        if (path.startswith("'") and path.endswith("'")) or (
            path.startswith('"') and path.endswith('"')
        ):
            path = path[1:-1]
        if path:
            cleaned.append(path)
    return cleaned


def _bcgs_tile_for_lonlat(lon, lat):
    """
    Compute the BCGS 1:2,500 LidarBC quadtree tile identifier and geographic
    bounding box containing (lon, lat) in WGS 84 degrees.

    Returns:
        (nts_1m, nts_250k, nts_20k, tile_id, (t_lon0, t_lat0, t_lon1, t_lat1))
        e.g. ('092', '092b', '092b062', 'bc_092b062_2_2_3', (-123.65, 48.6125, -123.625, 48.625))
    """
    col = int(math.floor((-lon - 48.0) / 8.0))
    row = int(math.floor((lat - 40.0) / 4.0))
    nts_1m = f"{col * 10 + row:03d}"

    blk_lon_max = -(48.0 + 8.0 * col)
    blk_lon_min = blk_lon_max - 8.0
    blk_lat_min = 40.0 + 4.0 * row

    r250 = max(0, min(3, int(math.floor(lat - blk_lat_min))))
    c250 = max(0, min(3, int(math.floor((lon - blk_lon_min) / 2.0))))
    letter = NTS_250K_LETTERS[r250][c250]
    nts_250k = f"{nts_1m}{letter}"

    s250_lon_min = blk_lon_min + 2.0 * c250
    s250_lat_min = blk_lat_min + 1.0 * r250

    c20 = max(0, min(9, int(math.floor((lon - s250_lon_min) / 0.2))))
    r20 = max(0, min(9, int(math.floor((lat - s250_lat_min) / 0.1))))
    sheet_num = r20 * 10 + c20 + 1
    nts_20k = f"{nts_250k}{sheet_num:03d}"

    s20_lon_min = s250_lon_min + 0.2 * c20
    s20_lat_min = s250_lat_min + 0.1 * r20

    col8 = max(0, min(7, int(math.floor((lon - s20_lon_min) / 0.025))))
    row8 = max(0, min(7, int(math.floor((lat - s20_lat_min) / 0.0125))))

    q_digits = []
    for bit in (2, 1, 0):
        q = 1 + ((col8 >> bit) & 1) + 2 * ((row8 >> bit) & 1)
        q_digits.append(str(q))

    tile_id = f"bc_{nts_20k}_{'_'.join(q_digits)}"
    t_lon0 = s20_lon_min + col8 * 0.025
    t_lat0 = s20_lat_min + row8 * 0.0125
    return nts_1m, nts_250k, nts_20k, tile_id, (t_lon0, t_lat0, t_lon0 + 0.025, t_lat0 + 0.0125)


def _s3_list_gdwuts(prefix, delimiter=None, timeout=30):
    """Query BC LidarBC public S3 bucket (`nrs.objectstore.gov.bc.ca/gdwuts`) with pagination."""
    common_prefixes = []
    objects = []
    token = None

    while True:
        params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        if delimiter:
            params["delimiter"] = delimiter
        if token:
            params["continuation-token"] = token
        url = f"{LIDARBC_BUCKET_URL}/?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url, headers={"User-Agent": "ArcGISPro-LidarBuildingFootprints/1.0"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()

        root = ET.fromstring(xml_bytes)
        ns_match = re.match(r"(\{[^}]+\})", root.tag)
        ns = ns_match.group(1) if ns_match else ""

        for cp in root.findall(f"{ns}CommonPrefixes"):
            p_el = cp.find(f"{ns}Prefix")
            if p_el is not None and p_el.text:
                common_prefixes.append(p_el.text)

        for item in root.findall(f"{ns}Contents"):
            k_el = item.find(f"{ns}Key")
            s_el = item.find(f"{ns}Size")
            if k_el is not None and k_el.text:
                size_b = int(s_el.text) if (s_el is not None and s_el.text) else 0
                objects.append((k_el.text, size_b))

        trunc_el = root.find(f"{ns}IsTruncated")
        if trunc_el is not None and (trunc_el.text or "").lower() == "true":
            tok_el = root.find(f"{ns}NextContinuationToken")
            token = tok_el.text if tok_el is not None else None
            if not token:
                break
        else:
            break

    return common_prefixes, objects


def _discover_lidarbc_tiles(aoi_boundary, preferred_year, max_tiles, messages):
    """
    Discover overlapping LidarBC .laz tile metadata from
    `https://nrs.objectstore.gov.bc.ca/gdwuts/` for the given AOI polygon layer
    WITHOUT downloading yet (so tiles can be streamed one-by-one to keep scratch
    disk usage constant). Returns list of (key, size_bytes, year).
    """
    sr_4326 = arcpy.SpatialReference(4326)

    # Read AOI polygons in WGS 84 for exact intersection testing
    aoi_geoms_4326 = []
    min_lon = min_lat = float("inf")
    max_lon = max_lat = float("-inf")
    with arcpy.da.SearchCursor(aoi_boundary, ["SHAPE@"], spatial_reference=sr_4326) as scur:
        for (geom,) in scur:
            if geom is None or geom.area <= 0:
                continue
            aoi_geoms_4326.append(geom)
            ext = geom.extent
            min_lon = min(min_lon, ext.XMin)
            min_lat = min(min_lat, ext.YMin)
            max_lon = max(max_lon, ext.XMax)
            max_lat = max(max_lat, ext.YMax)

    if not aoi_geoms_4326:
        raise arcpy.ExecuteError(
            "Area of Interest layer contains no valid polygons for LidarBC tile discovery."
        )

    # Pad by ~50 m (0.0005 deg) so buildings near tile boundaries get complete +25 m buffer coverage
    pad_deg = 0.0005
    min_lon -= pad_deg
    min_lat -= pad_deg
    max_lon += pad_deg
    max_lat += pad_deg

    # Enumerate intersecting 1:2,500 BCGS quadtree cells
    needed_by_250k = {}  # (nts_1m, nts_250k) -> {nts_20k: set(tile_id)}
    visited_tiles = set()

    step_lon = 0.025
    step_lat = 0.0125
    cur_lon = math.floor(min_lon / step_lon) * step_lon + 0.5 * step_lon
    while cur_lon <= max_lon + step_lon * 0.5:
        cur_lat = math.floor(min_lat / step_lat) * step_lat + 0.5 * step_lat
        while cur_lat <= max_lat + step_lat * 0.5:
            nts_1m, nts_250k, nts_20k, tile_id, (t0x, t0y, t1x, t1y) = _bcgs_tile_for_lonlat(
                cur_lon, cur_lat
            )
            if tile_id not in visited_tiles:
                visited_tiles.add(tile_id)
                tile_poly = arcpy.Polygon(
                    arcpy.Array(
                        [
                            arcpy.Point(t0x - pad_deg, t0y - pad_deg),
                            arcpy.Point(t0x - pad_deg, t1y + pad_deg),
                            arcpy.Point(t1x + pad_deg, t1y + pad_deg),
                            arcpy.Point(t1x + pad_deg, t0y - pad_deg),
                            arcpy.Point(t0x - pad_deg, t0y - pad_deg),
                        ]
                    ),
                    sr_4326,
                )
                if any(not tile_poly.disjoint(g) for g in aoi_geoms_4326):
                    needed_by_250k.setdefault((nts_1m, nts_250k), {}).setdefault(nts_20k, set()).add(
                        tile_id
                    )
            cur_lat += step_lat
        cur_lon += step_lon

    total_needed = sum(len(tids) for sheets in needed_by_250k.values() for tids in sheets.values())
    if total_needed == 0:
        raise arcpy.ExecuteError(
            "Could not compute intersecting BCGS tiles for the specified AOI. "
            "Verify the AOI is inside British Columbia."
        )

    messages.addMessage(
        f"Searching BC LidarBC Open Data (nrs.objectstore.gov.bc.ca/gdwuts) for "
        f"{total_needed} intersecting BCGS tile(s)"
        + (f" (year={preferred_year})" if preferred_year else " (newest available year)")
        + "..."
    )

    matched = {}  # tile_id -> (key, size_bytes, year)
    pref_yr = str(preferred_year).strip() if preferred_year else ""

    for (nts_1m, nts_250k), sheets_map in sorted(needed_by_250k.items()):
        year_prefixes, _ = _s3_list_gdwuts(f"{nts_1m}/{nts_250k}/", delimiter="/")
        years = []
        for yp in year_prefixes:
            parts = yp.strip("/").split("/")
            if len(parts) >= 3 and re.match(r"^\d{4}$", parts[2]):
                years.append(parts[2])
        years.sort(reverse=True)
        if pref_yr:
            years = [y for y in years if y == pref_yr]

        for yr in years:
            for nts_20k, tile_ids in sorted(sheets_map.items()):
                remaining = [tid for tid in tile_ids if tid not in matched]
                if not remaining:
                    continue
                _, objs = _s3_list_gdwuts(f"{nts_1m}/{nts_250k}/{yr}/pointcloud/bc_{nts_20k}_")
                for key, size_b in objs:
                    if not key.lower().endswith(".laz") or size_b < 1024:
                        continue
                    fname = key.rsplit("/", 1)[-1].lower()
                    for tid in remaining:
                        if tid in matched:
                            continue
                        # Match exact 1:2,500 tile (bc_092b062_2_2_3_...) or coarser parent tile
                        if fname.startswith(f"{tid}_"):
                            matched[tid] = (key, size_b, yr)
                            break

    if not matched:
        raise arcpy.ExecuteError(
            "No LidarBC .laz point cloud tiles were found on nrs.objectstore.gov.bc.ca/gdwuts "
            f"covering your AOI"
            + (f" for year {pref_yr}." if pref_yr else ".")
        )

    matched_list = sorted(matched.values(), key=lambda x: x[0])
    total_dl_bytes = sum(sz for _, sz, _ in matched_list)

    if max_tiles > 0 and len(matched_list) > max_tiles:
        raise arcpy.ExecuteError(
            f"Your AOI intersects {len(matched_list)} LidarBC .laz tiles ({_format_bytes(total_dl_bytes)}), "
            f"which exceeds the safety limit of {max_tiles} tiles. Use a smaller AOI or increase "
            "'Max Auto-Download Tiles' (or set to 0 for unlimited) under BC LidarBC Auto-Download."
        )

    messages.addMessage(
        f"Found {len(matched_list)} LidarBC tile(s) totaling {_format_bytes(total_dl_bytes)} "
        "(will download & process one tile at a time to keep scratch disk usage low):"
    )
    for key, sz, yr in matched_list:
        messages.addMessage(f"  [{yr}] {key.rsplit('/', 1)[-1]} ({_format_bytes(sz)})")

    return matched_list


def _download_single_lidarbc_tile(key, size_bytes, dest_dir, tile_idx, total_tiles, messages):
    """Download a single LidarBC .laz tile into `dest_dir` with retries and progress logging."""
    os.makedirs(dest_dir, exist_ok=True)
    fname = key.rsplit("/", 1)[-1]
    local_path = os.path.join(dest_dir, fname)
    url = f"{LIDARBC_BUCKET_URL}/{urllib.parse.quote(key, safe='/')}"

    messages.addMessage(
        f"  Downloading ({tile_idx}/{total_tiles}): {fname} ({_format_bytes(size_bytes)})..."
    )
    arcpy.SetProgressorLabel(f"Tile {tile_idx}/{total_tiles}: Downloading {fname}...")

    t_dl = time.time()
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "ArcGISPro-LidarBuildingFootprints/1.0"}
            )
            with urllib.request.urlopen(req, timeout=180) as resp, open(local_path, "wb") as out_fh:
                chunk_sz = 4 * 1024 * 1024
                bytes_done = 0
                next_report = 350 * 1024 * 1024
                while True:
                    buf = resp.read(chunk_sz)
                    if not buf:
                        break
                    out_fh.write(buf)
                    bytes_done += len(buf)
                    if bytes_done >= next_report:
                        pct = (100.0 * bytes_done / size_bytes) if size_bytes > 0 else 0.0
                        messages.addMessage(
                            f"    ... {_format_bytes(bytes_done)} / {_format_bytes(size_bytes)} ({pct:.0f}%)"
                        )
                        next_report += 350 * 1024 * 1024
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                messages.addWarningMessage(
                    f"  Download interrupted ({exc}); retry {attempt + 2}/3..."
                )
    if last_err is not None:
        raise arcpy.ExecuteError(f"Failed to download LidarBC tile {fname}: {last_err}")

    dt = max(time.time() - t_dl, 0.1)
    mbps = (os.path.getsize(local_path) / (1024 * 1024)) / dt
    messages.addMessage(f"    Downloaded in {dt:.1f}s ({mbps:.1f} MB/s).")
    return local_path


def _ensure_aoi_polygon_template():
    """
    Locate or create a Polygon .lyrx schema template for `GPFeatureRecordSetLayer`
    so ArcGIS Pro displays the interactive pencil button with Polygon / Freehand /
    Rectangle / Circle sketch templates. Checks for a custom `aoi_polygon_template.lyrx`
    next to the .pyt first; otherwise generates one in local TEMP with a CIM polygon
    editing template embedded.
    """
    custom_lyrx = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "aoi_polygon_template.lyrx"
    )
    if os.path.isfile(custom_lyrx):
        return custom_lyrx

    tpl_dir = os.path.join(tempfile.gettempdir(), "lidar_bldg_tpl")
    tpl_shp = os.path.join(tpl_dir, "aoi_polygon_template_v2.shp")
    tpl_lyrx = os.path.join(tpl_dir, "aoi_polygon_template_v2.lyrx")
    if os.path.isfile(tpl_lyrx) and os.path.isfile(tpl_shp):
        return tpl_lyrx

    prev_add = arcpy.env.addOutputsToMap
    prev_ow = arcpy.env.overwriteOutput
    tmp_lyr = "aoi_polygon_tpl_lyr_tmp"
    try:
        arcpy.env.addOutputsToMap = False
        arcpy.env.overwriteOutput = True
        os.makedirs(tpl_dir, exist_ok=True)
        if not os.path.isfile(tpl_shp):
            arcpy.management.CreateFeatureclass(
                out_path=tpl_dir,
                out_name="aoi_polygon_template_v2.shp",
                geometry_type="POLYGON",
                spatial_reference=arcpy.SpatialReference(4326),
            )
        arcpy.management.MakeFeatureLayer(tpl_shp, tmp_lyr)
        arcpy.management.SaveToLayerFile(tmp_lyr, tpl_lyrx, "ABSOLUTE")

        # Embed an explicit Polygon editing template into the .lyrx CIM JSON
        try:
            with open(tpl_lyrx, "r", encoding="utf-8") as fh:
                cim_doc = json.load(fh)
            for lyr_def in cim_doc.get("layerDefinitions", []):
                if lyr_def.get("type") == "CIMFeatureLayer":
                    lyr_def["autoGenerateFeatureTemplates"] = True
                    if not lyr_def.get("featureTemplates"):
                        lyr_def["featureTemplates"] = [
                            {
                                "type": "CIMRowTemplate",
                                "name": "AOI Polygon",
                                "defaultToolGUID": "{8f79967b-66a0-4a1c-b884-f44bc7e26921}",
                            }
                        ]
            with open(tpl_lyrx, "w", encoding="utf-8") as fh:
                json.dump(cim_doc, fh, indent=2)
        except Exception:
            pass

        return tpl_lyrx
    except Exception:
        return tpl_shp if os.path.isfile(tpl_shp) else None
    finally:
        try:
            if arcpy.Exists(tmp_lyr):
                arcpy.management.Delete(tmp_lyr)
        except Exception:
            pass
        arcpy.env.addOutputsToMap = prev_add
        arcpy.env.overwriteOutput = prev_ow


def _resolve_aoi_feature_class(
    aoi_param_val, aoi_param_text, aoi_file_path, use_selected_only, work_root, work_gdb, messages
):
    """
    Materialize an AOI polygon feature class from:
      - An interactively drawn GPFeatureRecordSetLayer (freehand/polygon sketch on map)
        or selected map layer / .gdb / .shp feature class (honoring or bypassing map
        selection based on `use_selected_only`), and/or
      - An uploaded AOI file (.kml, .kmz, .geojson, .json, .shp).
    Repairs self-intersections common in freehand sketches. Returns the scratch FC path
    or None if no valid polygons were supplied.
    """
    aoi_parts = []

    if aoi_param_val is not None:
        drawn_fc = os.path.join(work_gdb, "aoi_drawn_or_layer")
        copy_source = aoi_param_val
        is_interactive_sketch = False

        try:
            desc = arcpy.Describe(aoi_param_val)
            dtype = getattr(desc, "dataType", "")
            cat_path = getattr(desc, "catalogPath", "") or ""
            fid_set = (getattr(desc, "FIDSet", "") or "").strip()
            is_interactive_sketch = (
                dtype in ("FeatureSet", "RecordSet")
                or cat_path.lower().startswith("in_memory")
                or cat_path.lower().startswith("memory")
                or "aoi_polygon_template" in cat_path.lower()
            )

            if dtype == "FeatureLayer" and not is_interactive_sketch:
                sel_ids = [x for x in fid_set.split(";") if x.strip()] if fid_set else []
                if use_selected_only:
                    if not sel_ids:
                        raise arcpy.ExecuteError(
                            "'Use Only Selected Features from AOI Layer' is checked, but no features "
                            "are currently selected in the AOI layer. Select one or more polygons on "
                            "the map or uncheck that option."
                        )
                    messages.addMessage(
                        f"Using {len(sel_ids):,} selected feature(s) from AOI layer."
                    )
                    copy_source = aoi_param_val
                else:
                    if sel_ids and cat_path and arcpy.Exists(cat_path):
                        messages.addMessage(
                            f"AOI layer has {len(sel_ids):,} selected feature(s), but 'Use Only Selected "
                            "Features' is unchecked — using all features in the AOI layer."
                        )
                        copy_source = cat_path
            elif use_selected_only and not is_interactive_sketch:
                messages.addWarningMessage(
                    "'Use Only Selected Features' only applies to map layers (not datasets browsed directly "
                    "from disk) — using all features in the specified AOI feature class."
                )
        except arcpy.ExecuteError:
            raise
        except Exception:
            pass

        try:
            try:
                arcpy.management.CopyFeatures(copy_source, drawn_fc)
            except Exception:
                if aoi_param_text and str(copy_source) != str(aoi_param_text):
                    arcpy.management.CopyFeatures(aoi_param_text, drawn_fc)
                else:
                    raise
            raw_cnt = int(arcpy.management.GetCount(drawn_fc)[0])
            if raw_cnt > 0:
                arcpy.management.RepairGeometry(drawn_fc, delete_null="DELETE_NULL")
                valid_cnt = int(arcpy.management.GetCount(drawn_fc)[0])
                if valid_cnt > 0:
                    messages.addMessage(f"Loaded {valid_cnt:,} AOI polygon(s) from map sketch / layer.")
                    aoi_parts.append(drawn_fc)
        except Exception as exc:
            messages.addWarningMessage(f"Could not read AOI layer/sketch ({exc}).")

    if aoi_file_path:
        ext = os.path.splitext(aoi_file_path)[1].lower()
        uploaded_fc = os.path.join(work_gdb, "aoi_uploaded")
        if ext in (".kml", ".kmz"):
            kml_dir = os.path.join(work_root, "aoi_kml")
            os.makedirs(kml_dir, exist_ok=True)
            arcpy.conversion.KMLToLayer(aoi_file_path, kml_dir, "uploaded_aoi", "NO_CONVERT")
            kml_gdb = os.path.join(kml_dir, "uploaded_aoi.gdb")
            poly_fcs = []
            for dirpath, _, filenames in arcpy.da.Walk(
                kml_gdb, datatype="FeatureClass", type="Polygon"
            ):
                for fn in filenames:
                    fc = os.path.join(dirpath, fn)
                    if int(arcpy.management.GetCount(fc)[0]) > 0:
                        poly_fcs.append(fc)
            if not poly_fcs:
                raise arcpy.ExecuteError(
                    f"Uploaded KML/KMZ file contains no polygon features: {aoi_file_path}"
                )
            if len(poly_fcs) == 1:
                arcpy.management.CopyFeatures(poly_fcs[0], uploaded_fc)
            else:
                arcpy.management.Merge(poly_fcs, uploaded_fc)
            arcpy.management.RepairGeometry(uploaded_fc, delete_null="DELETE_NULL")
            aoi_parts.append(uploaded_fc)
        elif ext in (".geojson", ".json"):
            arcpy.conversion.JSONToFeatures(aoi_file_path, uploaded_fc, "POLYGON")
            if int(arcpy.management.GetCount(uploaded_fc)[0]) == 0:
                raise arcpy.ExecuteError(
                    f"Uploaded GeoJSON/JSON file contains no polygon features: {aoi_file_path}"
                )
            arcpy.management.RepairGeometry(uploaded_fc, delete_null="DELETE_NULL")
            aoi_parts.append(uploaded_fc)
        else:
            arcpy.management.CopyFeatures(aoi_file_path, uploaded_fc)
            if int(arcpy.management.GetCount(uploaded_fc)[0]) == 0:
                raise arcpy.ExecuteError(
                    f"Uploaded AOI file contains no polygon features: {aoi_file_path}"
                )
            arcpy.management.RepairGeometry(uploaded_fc, delete_null="DELETE_NULL")
            aoi_parts.append(uploaded_fc)
        messages.addMessage(f"Loaded uploaded AOI file: {os.path.basename(aoi_file_path)}")

    if not aoi_parts:
        return None
    if len(aoi_parts) == 1:
        return aoi_parts[0]

    # Merge drawn + uploaded AOIs into one unified polygon FC in the first part's CRS
    base_sr = arcpy.Describe(aoi_parts[0]).spatialReference
    aligned = [aoi_parts[0]]
    for idx, part_fc in enumerate(aoi_parts[1:], start=1):
        part_sr = arcpy.Describe(part_fc).spatialReference
        if base_sr and part_sr and base_sr.name != part_sr.name:
            reproj = os.path.join(work_gdb, f"aoi_aligned_{idx}")
            arcpy.management.Project(part_fc, reproj, base_sr)
            aligned.append(reproj)
        else:
            aligned.append(part_fc)
    merged_aoi = os.path.join(work_gdb, "aoi_merged")
    arcpy.management.Merge(aligned, merged_aoi)
    arcpy.management.RepairGeometry(merged_aoi, delete_null="DELETE_NULL")
    return merged_aoi


def _discover_lidar_files(input_paths, recursive=False):
    """Resolve input files and folders into a deduplicated list of LiDAR files."""
    discovered = []
    seen = set()

    def _add_if_valid(filepath):
        ext = os.path.splitext(filepath)[1].lower()
        if ext in VALID_LIDAR_EXTENSIONS and os.path.isfile(filepath):
            norm = os.path.normcase(os.path.abspath(filepath))
            if norm not in seen:
                seen.add(norm)
                discovered.append(os.path.abspath(filepath))

    for raw_path in input_paths:
        if os.path.isfile(raw_path):
            _add_if_valid(raw_path)
        elif os.path.isdir(raw_path):
            if recursive:
                for root, _, files in os.walk(raw_path):
                    for fname in sorted(files):
                        _add_if_valid(os.path.join(root, fname))
            else:
                for fname in sorted(os.listdir(raw_path)):
                    _add_if_valid(os.path.join(raw_path, fname))

    return discovered


def _parse_area_to_sqm(unit_str, meters_per_unit=1.0):
    """Convert an ArcGIS GPArealUnit string (e.g. '15 SquareMeters') to square meters."""
    if unit_str is None:
        return 0.0
    text = str(unit_str).strip()
    if not text:
        return 0.0
    parts = text.split(None, 1)
    value = float(parts[0])
    if len(parts) == 1:
        return value * (meters_per_unit ** 2)
    unit_key = re.sub(r"[\s_\-\.]+", "", parts[1]).lower()
    if unit_key in ("unknown", ""):
        return value * (meters_per_unit ** 2)
    factor = AREA_TO_SQM.get(unit_key)
    if factor is None:
        if "foot" in unit_key or "feet" in unit_key:
            factor = 0.09290304
        elif "hectare" in unit_key:
            factor = 10_000.0
        elif "acre" in unit_key:
            factor = 4_046.8564224
        else:
            factor = 1.0
    return value * factor


def _parse_linear_to_meters(unit_str, meters_per_unit=1.0):
    """Convert an ArcGIS GPLinearUnit string (e.g. '2.5 Meters') to meters."""
    if unit_str is None:
        return 0.0
    text = str(unit_str).strip()
    if not text:
        return 0.0
    parts = text.split(None, 1)
    value = float(parts[0])
    if len(parts) == 1:
        return value * meters_per_unit
    unit_key = re.sub(r"[\s_\-\.]+", "", parts[1]).lower()
    if unit_key in ("unknown", ""):
        return value * meters_per_unit
    factor = LINEAR_TO_METERS.get(unit_key)
    if factor is None:
        if "foot" in unit_key or "feet" in unit_key:
            factor = 0.3048
        else:
            factor = 1.0
    return value * factor


def _parse_las_stats_csv(csv_path):
    """
    Parse an ArcGIS LasDatasetStatistics CSV report into a dict of
    {asprs_class_code (int): point_count (int)}.

    Handles all ArcGIS Pro output variants, including:
        Category,Item,Pt_Cnt,Percent,...
        ClassCodes,2_Ground,45000000,23.7,...
        ClassCodes,6_Building,12500000,6.6,...
        Classification,Ground (2),45000000,...
        Classification,Building (6),12500000,...
    """
    class_counts = {}
    if not os.path.isfile(csv_path):
        return class_counts

    with open(csv_path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        header = None
        cat_idx = 0
        item_idx = 1
        cnt_idx = 2

        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue

            cells = [c.strip() for c in row]

            if header is None:
                lower = [c.lower() for c in cells]
                if any("category" in c for c in lower) and (
                    any("item" in c for c in lower) or any("pt_cnt" in c or "count" in c for c in lower)
                ):
                    header = lower
                    cat_idx = next(
                        (i for i, c in enumerate(lower) if c == "category"),
                        next((i for i, c in enumerate(lower) if "category" in c), 0),
                    )
                    item_idx = next(
                        (i for i, c in enumerate(lower) if c == "item"),
                        next((i for i, c in enumerate(lower) if "class" in c and i != cat_idx), 1),
                    )
                    cnt_idx = next(
                        (i for i, c in enumerate(lower) if c in ("pt_cnt", "point_count", "ptcnt", "count")),
                        next(
                            (
                                i
                                for i, c in enumerate(lower)
                                if ("pt_cnt" in c or "point_count" in c or "ptcnt" in c)
                                and not any(k in c for k in ("synth", "key", "withheld", "overlap"))
                            ),
                            2,
                        ),
                    )
                    continue

            if len(cells) <= max(cat_idx, item_idx, cnt_idx):
                continue

            category = cells[cat_idx].lower()
            if "class" not in category:
                continue

            item_text = cells[item_idx]
            # Match formats: '6_Building', '6 - Building', '6', 'Building (6)', 'Class 6'
            match = (
                re.match(r"^(\d+)(?:[_\s\-].*)?$", item_text)
                or re.search(r"\((\d+)\)\s*$", item_text)
                or re.search(r"(?i)\bclass\s*(\d+)\b", item_text)
            )
            if not match:
                continue

            class_code = int(match.group(1))
            cnt_text = cells[cnt_idx].replace(",", "").strip()
            try:
                pt_count = int(round(float(cnt_text)))
            except ValueError:
                continue

            class_counts[class_code] = class_counts.get(class_code, 0) + pt_count

    return class_counts


def _read_file_preview(path, max_lines=15):
    """Return the first few lines of a text file for diagnostic logging."""
    if not os.path.isfile(path):
        return ""
    lines = []
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for _ in range(max_lines):
            line = fh.readline()
            if not line:
                break
            lines.append(line.rstrip("\r\n"))
    return "\n".join(lines)


def _format_bytes(num_bytes):
    """Return a human-readable size string."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _is_raster_all_nodata(raster_path):
    """Return True if the raster contains only NoData cells."""
    try:
        prop = arcpy.management.GetRasterProperties(raster_path, "ALLNODATA").getOutput(0)
        return str(prop).strip() == "1"
    except Exception:
        return False


def _remove_small_holes_from_polygon(geom, min_hole_area_sqm, sr, area_method="PLANAR"):
    """
    Return a polygon geometry with interior hole rings smaller than
    `min_hole_area_sqm` removed. Works at all ArcGIS Pro license levels.
    """
    if geom is None or geom.partCount == 0 or min_hole_area_sqm <= 0:
        return geom

    rebuilt_parts = []
    modified = False

    for part_idx in range(geom.partCount):
        part = geom.getPart(part_idx)
        rings = []
        current_ring = []
        for pt in part:
            if pt is None:
                if current_ring:
                    rings.append(current_ring)
                    current_ring = []
            else:
                current_ring.append(pt)
        if current_ring:
            rings.append(current_ring)

        if not rings:
            continue

        outer_poly = arcpy.Polygon(arcpy.Array(rings[0]), sr)
        if len(rings) > 1:
            for hole_pts in rings[1:]:
                if len(hole_pts) < 4:
                    modified = True
                    continue
                hole_poly = arcpy.Polygon(arcpy.Array(hole_pts), sr)
                hole_area = hole_poly.getArea(area_method, "SQUAREMETERS")
                if hole_area >= min_hole_area_sqm:
                    outer_poly = outer_poly.difference(hole_poly)
                else:
                    modified = True

        rebuilt_parts.append(outer_poly)

    if not modified or not rebuilt_parts:
        return geom

    merged = rebuilt_parts[0]
    for p in rebuilt_parts[1:]:
        merged = merged.union(p)
    return merged


def _ensure_output_schema(fc_path, include_heights=True):
    """Add standardized building footprint attribute fields (all <= 10 chars for SHP/GDB compatibility)."""
    existing = {f.name.upper() for f in arcpy.ListFields(fc_path)}

    fields_to_add = [
        ("BLDG_ID", "LONG", "Building ID", None),
        ("Area_SqM", "DOUBLE", "Area (sq m)", None),
        ("Perim_M", "DOUBLE", "Perimeter (m)", None),
        ("Shape_Type", "TEXT", "Shape Type", 12),
        ("Veg_Frac", "DOUBLE", "Vegetation Fraction (0-1)", None),
    ]
    if include_heights:
        fields_to_add.extend([
            ("Ground_Z", "DOUBLE", "Ground Elevation (Z units)", None),
            ("Roof_MinZ", "DOUBLE", "Roof Min Elevation (Z units)", None),
            ("Roof_MaxZ", "DOUBLE", "Roof Max Elevation (Z units)", None),
            ("Roof_MeanZ", "DOUBLE", "Roof Mean Elevation (Z units)", None),
            ("Bldg_Ht", "DOUBLE", "Building Max Height (Z units)", None),
            ("Mean_Ht", "DOUBLE", "Building Mean Height (Z units)", None),
        ])
    fields_to_add.append(("Source_Las", "TEXT", "Source LiDAR", 120))

    for fname, ftype, alias, length in fields_to_add:
        if fname.upper() not in existing:
            arcpy.management.AddField(
                in_table=fc_path,
                field_name=fname,
                field_type=ftype,
                field_length=length,
                field_alias=alias,
            )


def _is_circular_building(geom):
    """
    Detect circular structures (grain silos, water tanks, round barns) on
    rasterized polygons using convex-hull compactness + solidity, which is
    immune to pixel-staircase perimeter inflation.
    """
    if geom is None or geom.area <= 0:
        return False
    try:
        hull = geom.convexHull()
        if hull is None or hull.area <= 0 or hull.length <= 0:
            return False
        hull_compactness = (4.0 * math.pi * hull.area) / (hull.length ** 2)
        solidity = geom.area / hull.area
        return hull_compactness >= 0.90 and solidity >= 0.88
    except Exception:
        return False


def _write_world_file(pgw_path, xmin, ymax, px_x, px_y):
    """Write a 6-line ESRI world file (.pgw) for a georeferenced PNG tile."""
    with open(pgw_path, "w", encoding="ascii") as fh:
        fh.write(f"{px_x:.10f}\n")
        fh.write("0.0\n")
        fh.write("0.0\n")
        fh.write(f"{-px_y:.10f}\n")
        fh.write(f"{xmin + 0.5 * px_x:.10f}\n")
        fh.write(f"{ymax - 0.5 * px_y:.10f}\n")


def _fetch_imagery_png(source, xmin, ymin, xmax, ymax, width, height, timeout=30):
    """Fetch a single georeferenced PNG tile in EPSG:3857 from a public open imagery endpoint."""
    if source == "GEOBC":
        params = urllib.parse.urlencode(
            {
                "SERVICE": "WMS",
                "VERSION": "1.1.1",
                "REQUEST": "GetMap",
                "LAYERS": "IMAGES",
                "STYLES": "",
                "FORMAT": "image/png",
                "SRS": "EPSG:3857",
                "BBOX": f"{xmin:.4f},{ymin:.4f},{xmax:.4f},{ymax:.4f}",
                "WIDTH": str(width),
                "HEIGHT": str(height),
            }
        )
        url = f"https://openmaps.gov.bc.ca/ecwp/ecw_wms.dll?{params}"
    else:
        params = urllib.parse.urlencode(
            {
                "bbox": f"{xmin:.4f},{ymin:.4f},{xmax:.4f},{ymax:.4f}",
                "bboxSR": "3857",
                "imageSR": "3857",
                "size": f"{width},{height}",
                "format": "png",
                "f": "image",
            }
        )
        url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/export?{params}"

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ArcGISPro-LidarBuildingFootprints/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()

    # Validate PNG magic bytes (reject WMS XML ServiceException or HTML error pages)
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{source} did not return a valid PNG image.")
    return data


def _download_open_imagery(extent, sr, work_root, target_res_m, messages):
    """
    Automatically download free, public sub-meter RGB orthophoto imagery covering
    `extent` into `work_root` (tries BC GeoBC WMS first inside BC, falling back
    to Esri World Imagery globally). Returns (projected_tif_path, source_label)
    or (None, None) if offline/unavailable.
    """
    sr_4326 = arcpy.SpatialReference(4326)
    sr_3857 = arcpy.SpatialReference(3857)

    ext_poly = arcpy.Polygon(
        arcpy.Array(
            [
                arcpy.Point(extent.XMin, extent.YMin),
                arcpy.Point(extent.XMin, extent.YMax),
                arcpy.Point(extent.XMax, extent.YMax),
                arcpy.Point(extent.XMax, extent.YMin),
                arcpy.Point(extent.XMin, extent.YMin),
            ]
        ),
        sr,
    )
    ext_4326 = ext_poly.projectAs(sr_4326).extent
    ext_3857 = ext_poly.projectAs(sr_3857).extent

    # Pad 15 m in Web Mercator for clean boundary coverage
    xmin = ext_3857.XMin - 15.0
    ymin = ext_3857.YMin - 15.0
    xmax = ext_3857.XMax + 15.0
    ymax = ext_3857.YMax + 15.0
    span_x = xmax - xmin
    span_y = ymax - ymin
    if span_x <= 0 or span_y <= 0:
        return None, None

    # Compute tile grid (max 2048 px per request, max 4x4 tiles to keep downloads fast)
    max_tile_px = 2048
    max_tiles_axis = 4
    px_res = max(float(target_res_m), 0.5)
    total_w = max(64, int(math.ceil(span_x / px_res)))
    total_h = max(64, int(math.ceil(span_y / px_res)))

    max_dim = max_tile_px * max_tiles_axis
    if total_w > max_dim or total_h > max_dim:
        scale = max(total_w / max_dim, total_h / max_dim)
        total_w = max(64, int(round(total_w / scale)))
        total_h = max(64, int(round(total_h / scale)))

    nx = max(1, int(math.ceil(total_w / max_tile_px)))
    ny = max(1, int(math.ceil(total_h / max_tile_px)))

    in_bc = (
        ext_4326.XMax >= -139.5
        and ext_4326.XMin <= -114.0
        and ext_4326.YMax >= 48.0
        and ext_4326.YMin <= 60.2
    )
    sources_to_try = ["GEOBC", "ESRI_WORLD_IMAGERY"] if in_bc else ["ESRI_WORLD_IMAGERY"]

    img_dir = os.path.join(work_root, "open_imagery")
    os.makedirs(img_dir, exist_ok=True)

    for source in sources_to_try:
        try:
            tile_paths = []
            dx = span_x / nx
            dy = span_y / ny
            tw = max(64, int(round(total_w / nx)))
            th = max(64, int(round(total_h / ny)))

            for ix in range(nx):
                for iy in range(ny):
                    tx0 = xmin + ix * dx
                    tx1 = tx0 + dx
                    ty0 = ymin + iy * dy
                    ty1 = ty0 + dy
                    png_bytes = _fetch_imagery_png(source, tx0, ty0, tx1, ty1, tw, th)
                    tile_png = os.path.join(img_dir, f"{source.lower()}_{ix}_{iy}.png")
                    with open(tile_png, "wb") as fh:
                        fh.write(png_bytes)
                    _write_world_file(
                        os.path.splitext(tile_png)[0] + ".pgw",
                        tx0,
                        ty1,
                        (tx1 - tx0) / tw,
                        (ty1 - ty0) / th,
                    )
                    arcpy.management.DefineProjection(tile_png, sr_3857)
                    tile_paths.append(tile_png)

            prev_ext = arcpy.env.extent
            try:
                arcpy.env.extent = None
                if len(tile_paths) == 1:
                    src_3857 = tile_paths[0]
                else:
                    src_3857 = os.path.join(img_dir, "mosaic_3857.tif")
                    arcpy.management.MosaicToNewRaster(
                        input_rasters=tile_paths,
                        output_location=img_dir,
                        raster_dataset_name_with_extension="mosaic_3857.tif",
                        coordinate_system_for_the_raster=sr_3857,
                        pixel_type="8_BIT_UNSIGNED",
                        number_of_bands=3,
                        mosaic_method="LAST",
                    )

                out_tif = os.path.join(img_dir, "open_imagery_proj.tif")
                arcpy.management.ProjectRaster(
                    in_raster=src_3857,
                    out_raster=out_tif,
                    out_coor_system=sr,
                    resampling_type="BILINEAR",
                )
            finally:
                arcpy.env.extent = prev_ext
            label = "GeoBC Public Orthophoto WMS" if source == "GEOBC" else "Esri World Imagery"
            messages.addMessage(
                f"  Downloaded {label} ({total_w}x{total_h} px, {nx*ny} tile(s)) into scratch."
            )
            return out_tif, label
        except Exception as exc:
            messages.addWarningMessage(f"  Could not fetch imagery from {source}: {exc}")

    return None, None


def _get_band_float_raster(raster_path, band_idx_1based):
    """Return a single 1-based band as a float Spatial Analyst Raster object."""
    ras = arcpy.Raster(raster_path)
    if hasattr(ras, "getRasterBands"):
        return arcpy.sa.Float(ras.getRasterBands([band_idx_1based])[0])
    return arcpy.sa.Float(arcpy.Raster(os.path.join(raster_path, f"Band_{band_idx_1based}")))


def _compute_vegetation_mask(imagery_path, work_root, sr, extent, messages):
    """
    Generate a binary 0/1 vegetation mask from a 4-band (RGB+NIR -> NDVI) or
    3-band (RGB -> Green Leaf Index) orthophoto raster.
    """
    desc = arcpy.Describe(imagery_path)
    band_count = int(getattr(desc, "bandCount", 0) or 0)
    if band_count < 3:
        messages.addWarningMessage(
            f"Imagery has only {band_count} band(s); at least 3 bands (RGB) are required for vegetation filtering."
        )
        return None

    # Clip/project local imagery to processing extent & CRS for fast zonal stats
    img_work = imagery_path
    img_sr = getattr(desc, "spatialReference", None)
    if img_sr and sr and img_sr.name != sr.name:
        proj_img = os.path.join(work_root, "local_imagery_proj.tif")
        arcpy.management.ProjectRaster(
            in_raster=imagery_path,
            out_raster=proj_img,
            out_coor_system=sr,
            resampling_type="BILINEAR",
        )
        img_work = proj_img

    veg_mask_path = os.path.join(work_root, "spectral_veg_mask.tif")

    if band_count >= 4:
        red = _get_band_float_raster(img_work, 1)
        nir = _get_band_float_raster(img_work, 4)
        denom = nir + red
        ndvi = arcpy.sa.Con(denom > 0, (nir - red) / denom, 0.0)
        veg_mask = arcpy.sa.Con(ndvi > 0.25, 1, 0)
        veg_mask.save(veg_mask_path)
        del veg_mask, ndvi, denom, nir, red
        messages.addMessage("  Computed 4-band NDVI spectral vegetation mask (NDVI > 0.25).")
    else:
        r = _get_band_float_raster(img_work, 1)
        g = _get_band_float_raster(img_work, 2)
        b = _get_band_float_raster(img_work, 3)
        denom = (2.0 * g) + r + b
        gli = arcpy.sa.Con(denom > 0, ((2.0 * g) - r - b) / denom, 0.0)
        veg_mask = arcpy.sa.Con(gli > 0.08, 1, 0)
        veg_mask.save(veg_mask_path)
        del veg_mask, gli, denom, b, g, r
        messages.addMessage("  Computed 3-band RGB Green Leaf Index vegetation mask (GLI > 0.08).")

    return veg_mask_path


def _extents_overlap(ext_a, ext_b, pad=0.0):
    """Fast 2D bounding-box overlap test between two ArcPy Extent objects."""
    return not (
        ext_a.XMax + pad < ext_b.XMin
        or ext_b.XMax + pad < ext_a.XMin
        or ext_a.YMax + pad < ext_b.YMin
        or ext_b.YMax + pad < ext_a.YMin
    )


def _compute_ombr_axes(geom):
    """
    Compute the Oriented Minimum Bounding Rectangle (OMBR) of an ArcPy Polygon.
    Returns (cx, cy, ux, uy, vx, vy, half_L, half_W) where u is the major-axis
    unit vector, v is the minor-axis unit vector, and half_L >= half_W > 0;
    or None if degenerate.
    """
    try:
        hull = geom.convexHull()
        part = hull.getPart(0) if hull and hull.partCount > 0 else None
        if not part:
            return None
        pts = [(pt.X, pt.Y) for pt in part if pt is not None]
        if len(pts) < 3:
            return None
        if pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(pts) < 3:
            return None

        best_area = float("inf")
        best_res = None
        n = len(pts)
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            dx, dy = x2 - x1, y2 - y1
            elen = math.hypot(dx, dy)
            if elen <= 1e-9:
                continue
            ex, ey = dx / elen, dy / elen
            nx, ny = -ey, ex
            us = [px * ex + py * ey for px, py in pts]
            vs = [px * nx + py * ny for px, py in pts]
            umin, umax = min(us), max(us)
            vmin, vmax = min(vs), max(vs)
            w_u = umax - umin
            w_v = vmax - vmin
            area = w_u * w_v
            if area < best_area and w_u > 0 and w_v > 0:
                best_area = area
                uc = 0.5 * (umin + umax)
                vc = 0.5 * (vmin + vmax)
                cx = uc * ex + vc * nx
                cy = uc * ey + vc * ny
                if w_u >= w_v:
                    best_res = (cx, cy, ex, ey, nx, ny, 0.5 * w_u, 0.5 * w_v)
                else:
                    best_res = (cx, cy, nx, ny, -ex, -ey, 0.5 * w_v, 0.5 * w_u)
        return best_res
    except Exception:
        return None


def _fetch_databc_wfs_lines(
    layer_name,
    min_lon,
    min_lat,
    max_lon,
    max_lat,
    sr,
    work_gdb,
    out_name,
    messages,
    exclude_road_classes=None,
    max_features=12000,
):
    """
    Query a public DataBC WFS 2.0.0 polyline layer on openmaps.gov.bc.ca
    for the given WGS84 bbox, save to `work_gdb/out_name` projected into `sr`,
    and return (fc_path, feature_count). Fails gracefully with (None, 0) if offline.
    """
    sr_wgs = arcpy.SpatialReference(4326)
    page_size = 2000
    start_idx = 0
    raw_lines = []
    excl = {c.lower() for c in (exclude_road_classes or ())}

    while len(raw_lines) < max_features:
        params = {
            "service": "WFS",
            "version": "2.0.0",
            "request": "GetFeature",
            "typeNames": layer_name,
            "outputFormat": "application/json",
            "srsName": "EPSG:4326",
            "bbox": f"{min_lat:.6f},{min_lon:.6f},{max_lat:.6f},{max_lon:.6f},urn:ogc:def:crs:EPSG::4326",
            "count": str(page_size),
            "startIndex": str(start_idx),
        }
        url = f"{DATABC_WFS_URL}?{urllib.parse.urlencode(params)}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LidarBuildingFootprints/1.0"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            if start_idx == 0:
                messages.addWarningMessage(
                    f"  DataBC WFS query failed for {layer_name} ({exc}); continuing offline."
                )
            break

        feats = payload.get("features") or []
        if not feats:
            break

        for feat in feats:
            props = feat.get("properties") or {}
            if excl:
                rcls = str(props.get("ROAD_CLASS") or "").strip().lower()
                if rcls in excl:
                    continue
            geom = feat.get("geometry") or {}
            gtype = geom.get("type")
            coords = geom.get("coordinates") or []
            if gtype == "LineString" and len(coords) >= 2:
                raw_lines.append([coords])
            elif gtype == "MultiLineString" and coords:
                valid_parts = [p for p in coords if len(p) >= 2]
                if valid_parts:
                    raw_lines.append(valid_parts)

        if len(feats) < page_size:
            break
        start_idx += len(feats)

    if not raw_lines:
        return None, 0

    wgs_fc = os.path.join(work_gdb, f"{out_name}_wgs")
    if arcpy.Exists(wgs_fc):
        arcpy.management.Delete(wgs_fc)
    arcpy.management.CreateFeatureclass(work_gdb, f"{out_name}_wgs", "POLYLINE", spatial_reference=sr_wgs)

    inserted = 0
    with arcpy.da.InsertCursor(wgs_fc, ["SHAPE@"]) as icur:
        for parts in raw_lines:
            arr_parts = arcpy.Array()
            for part_coords in parts:
                arr_pts = arcpy.Array([arcpy.Point(float(c[0]), float(c[1])) for c in part_coords])
                if len(arr_pts) >= 2:
                    arr_parts.add(arr_pts)
            if len(arr_parts) > 0:
                icur.insertRow([arcpy.Polyline(arr_parts, sr_wgs)])
                inserted += 1

    if inserted == 0:
        return None, 0

    proj_fc = os.path.join(work_gdb, out_name)
    if arcpy.Exists(proj_fc):
        arcpy.management.Delete(proj_fc)
    arcpy.management.Project(wgs_fc, proj_fc, sr)
    return proj_fc, inserted


def _filter_bridge_polygons_network(
    fc_path, sr, meters_per_unit, user_roads_fc, work_gdb, messages
):
    """
    Remove bridge & overpass false positives using:
      1. Official BC MoTI Road Structures (MOT_ROAD_STRUCTURE_SP) via DataBC WFS
         (drops polygons within 4 m of a MoTI bridge/overpass).
      2. Through-traversal by BC Digital Road Atlas (DRA) roads, BC Railway tracks,
         and/or user-supplied roads (drops polygons where a road/rail centerline
         cuts cleanly through the polygon interior).
    Returns (removed_count, auto_dra_roads_fc).
    """
    oid_field = arcpy.Describe(fc_path).OIDFieldName
    fc_ext = arcpy.Describe(fc_path).extent
    sr_wgs = arcpy.SpatialReference(4326)
    ext_poly = arcpy.Polygon(
        arcpy.Array(
            [
                arcpy.Point(fc_ext.XMin, fc_ext.YMin),
                arcpy.Point(fc_ext.XMax, fc_ext.YMin),
                arcpy.Point(fc_ext.XMax, fc_ext.YMax),
                arcpy.Point(fc_ext.XMin, fc_ext.YMax),
                arcpy.Point(fc_ext.XMin, fc_ext.YMin),
            ]
        ),
        sr,
    ).projectAs(sr_wgs)
    w_ext = ext_poly.extent
    pad_deg = 0.0025
    min_lon, min_lat = w_ext.XMin - pad_deg, w_ext.YMin - pad_deg
    max_lon, max_lat = w_ext.XMax + pad_deg, w_ext.YMax + pad_deg

    in_bc = not (max_lon < -140.0 or min_lon > -113.0 or max_lat < 48.0 or min_lat > 60.5)

    moti_fc = None
    dra_fc = None
    rail_fc = None

    if in_bc:
        moti_fc, moti_cnt = _fetch_databc_wfs_lines(
            DATABC_MOTI_BRIDGES_LAYER, min_lon, min_lat, max_lon, max_lat, sr, work_gdb, "bc_moti_bridges", messages
        )
        dra_fc, dra_cnt = _fetch_databc_wfs_lines(
            DATABC_DRA_ROADS_LAYER,
            min_lon,
            min_lat,
            max_lon,
            max_lat,
            sr,
            work_gdb,
            "bc_dra_roads",
            messages,
            exclude_road_classes=("driveway",),
        )
        rail_fc, rail_cnt = _fetch_databc_wfs_lines(
            DATABC_RAIL_LAYER, min_lon, min_lat, max_lon, max_lat, sr, work_gdb, "bc_rail_tracks", messages
        )
        messages.addMessage(
            f"  DataBC WFS loaded {moti_cnt:,} MoTI bridge(s), {dra_cnt:,} DRA road(s), {rail_cnt:,} rail track(s)."
        )

    moti_geoms = []
    if moti_fc and arcpy.Exists(moti_fc):
        with arcpy.da.SearchCursor(moti_fc, ["SHAPE@"]) as scur:
            for (g,) in scur:
                if g is not None:
                    moti_geoms.append((g, g.extent))

    traversal_geoms = []
    for line_fc in (dra_fc, rail_fc):
        if line_fc and arcpy.Exists(line_fc):
            with arcpy.da.SearchCursor(line_fc, ["SHAPE@"]) as scur:
                for (g,) in scur:
                    if g is not None:
                        traversal_geoms.append((g, g.extent))

    if user_roads_fc and arcpy.Exists(user_roads_fc):
        user_roads_proj = os.path.join(work_gdb, "user_roads_bridge_proj")
        arcpy.management.Project(user_roads_fc, user_roads_proj, sr)
        with arcpy.da.SearchCursor(user_roads_proj, ["SHAPE@"]) as scur:
            for (g,) in scur:
                if g is not None:
                    traversal_geoms.append((g, g.extent))

    if not moti_geoms and not traversal_geoms:
        return 0, dra_fc

    mpu = meters_per_unit if meters_per_unit > 0 else 1.0
    moti_tol_map = 4.0 / mpu
    min_inside_map = 2.5 / mpu

    bridge_oids = set()
    moti_hits = 0
    trav_hits = 0

    with arcpy.da.SearchCursor(fc_path, [oid_field, "SHAPE@"]) as scur:
        for oid, poly in scur:
            if poly is None or poly.area <= 0:
                continue
            p_ext = poly.extent

            # Pass A: Direct match to official BC MoTI bridge/overpass structure
            hit_moti = False
            for mg, m_ext in moti_geoms:
                if _extents_overlap(p_ext, m_ext, pad=moti_tol_map):
                    if poly.distanceTo(mg) <= moti_tol_map:
                        hit_moti = True
                        break
            if hit_moti:
                bridge_oids.add(oid)
                moti_hits += 1
                continue

            # Pass B: Road / Rail centerline cutting cleanly through polygon interior
            if traversal_geoms:
                hit_lines = []
                for lg, l_ext in traversal_geoms:
                    if _extents_overlap(p_ext, l_ext, pad=0.5 / mpu):
                        if not poly.disjoint(lg):
                            hit_lines.append(lg)
                if hit_lines:
                    combined = hit_lines[0]
                    for extra in hit_lines[1:]:
                        combined = combined.union(extra)
                    clipped = poly.intersect(combined, 2)
                    inside_len = clipped.length if clipped else 0.0
                    if inside_len >= min_inside_map:
                        b_pts = poly.boundary().intersect(combined, 1)
                        crossings = b_pts.pointCount if b_pts else 0
                        ombr = _compute_ombr_axes(poly)
                        short_side = (2.0 * ombr[7]) if ombr else math.sqrt(poly.area)
                        if crossings >= 2 or inside_len >= 0.55 * short_side:
                            bridge_oids.add(oid)
                            trav_hits += 1

    if bridge_oids:
        with arcpy.da.UpdateCursor(fc_path, [oid_field]) as ucur:
            for (oid,) in ucur:
                if oid in bridge_oids:
                    ucur.deleteRow()

    messages.addMessage(
        f"  Network bridge filter removed {len(bridge_oids):,} bridge/overpass polygon(s) "
        f"({moti_hits:,} MoTI bridge match, {trav_hits:,} road/rail traversal)."
    )
    return len(bridge_oids), dra_fc


def _filter_bridge_polygons_abutment(fc_path, ground_dtm_path, sr, meters_per_unit, work_gdb, messages):
    """
    Offline pure-LiDAR bridge fallback using bare-earth DTM:
    For elongated candidate polygons (aspect >= 2.5, width <= 22 m, length >= 8 m),
    probe bare-earth DTM elevation 2.5 m outside BOTH short ends and BOTH long sides.
    A bridge smoothly meets ground at BOTH short-end abutments (|deck_z - end_z| <= 1.2 m)
    while dropping steeply (>= 2.0 m) along BOTH long sides — distinguishing unmapped
    private bridges from barns, mobile homes, and hillside walk-out houses.
    """
    if not ground_dtm_path or not arcpy.Exists(ground_dtm_path):
        return 0

    avail_fields = {f.name.upper() for f in arcpy.ListFields(fc_path)}
    if "ROOF_MEANZ" not in avail_fields:
        return 0

    oid_field = arcpy.Describe(fc_path).OIDFieldName
    mpu = meters_per_unit if meters_per_unit > 0 else 1.0
    d_off = 2.5 / mpu

    probes = []  # (oid, roof_z, role, x, y)
    candidates = {}

    with arcpy.da.SearchCursor(fc_path, [oid_field, "Roof_MeanZ", "SHAPE@"]) as scur:
        for oid, r_mean, poly in scur:
            if poly is None or r_mean is None or math.isnan(r_mean):
                continue
            ombr = _compute_ombr_axes(poly)
            if not ombr:
                continue
            cx, cy, ux, uy, vx, vy, half_L, half_W = ombr
            length_m = 2.0 * half_L * mpu
            width_m = 2.0 * half_W * mpu
            if width_m <= 0.1 or length_m < 8.0 or width_m > 22.0:
                continue
            if (length_m / width_m) < 2.5:
                continue
            candidates[oid] = float(r_mean)
            for sign, role in ((1.0, "endA"), (-1.0, "endB")):
                for extra in (0.0, 1.5 / mpu):
                    dist = half_L + d_off + extra
                    probes.append((oid, role, cx + sign * dist * ux, cy + sign * dist * uy))
            for sign, role in ((1.0, "sideL"), (-1.0, "sideR")):
                for along in (-0.25 * half_L, 0.0, 0.25 * half_L):
                    dist = half_W + d_off
                    probes.append(
                        (oid, role, cx + along * ux + sign * dist * vx, cy + along * uy + sign * dist * vy)
                    )

    if not probes:
        return 0

    probe_fc = os.path.join(work_gdb, "bridge_abutment_probes")
    if arcpy.Exists(probe_fc):
        arcpy.management.Delete(probe_fc)
    arcpy.management.CreateFeatureclass(work_gdb, "bridge_abutment_probes", "POINT", spatial_reference=sr)
    arcpy.management.AddField(probe_fc, "CAND_OID", "LONG")
    arcpy.management.AddField(probe_fc, "ROLE", "TEXT", field_length=10)

    with arcpy.da.InsertCursor(probe_fc, ["SHAPE@", "CAND_OID", "ROLE"]) as icur:
        for oid, role, px, py in probes:
            icur.insertRow([arcpy.PointGeometry(arcpy.Point(px, py), sr), int(oid), role])

    sampled_fc = os.path.join(work_gdb, "bridge_abutment_sampled")
    if arcpy.Exists(sampled_fc):
        arcpy.management.Delete(sampled_fc)
    arcpy.sa.ExtractValuesToPoints(probe_fc, ground_dtm_path, sampled_fc, "INTERPOLATE", "VALUE_ONLY")

    by_oid = {}
    with arcpy.da.SearchCursor(sampled_fc, ["CAND_OID", "ROLE", "RASTERVALU"]) as scur:
        for oid, role, val in scur:
            if val is None or math.isnan(val) or val <= -9000:
                continue
            by_oid.setdefault(oid, {}).setdefault(role, []).append(float(val))

    bridge_oids = set()
    for oid, roof_z in candidates.items():
        roles = by_oid.get(oid) or {}
        if not all(k in roles for k in ("endA", "endB", "sideL", "sideR")):
            continue
        end_a_z = max(roles["endA"])
        end_b_z = max(roles["endB"])
        side_l_vals = sorted(roles["sideL"])
        side_r_vals = sorted(roles["sideR"])
        side_l_z = side_l_vals[len(side_l_vals) // 2]
        side_r_z = side_r_vals[len(side_r_vals) // 2]

        ends_flush = abs(roof_z - end_a_z) <= 1.2 and abs(roof_z - end_b_z) <= 1.2
        sides_drop = (roof_z - side_l_z) >= 2.0 and (roof_z - side_r_z) >= 2.0
        if ends_flush and sides_drop:
            bridge_oids.add(oid)

    if bridge_oids:
        with arcpy.da.UpdateCursor(fc_path, [oid_field]) as ucur:
            for (oid,) in ucur:
                if oid in bridge_oids:
                    ucur.deleteRow()

    if bridge_oids:
        messages.addMessage(
            f"  Offline abutment-ramp check removed {len(bridge_oids):,} unmapped bridge polygon(s)."
        )
    return len(bridge_oids)


def _filter_isolated_small_buildings(
    fc_path, small_area_sqm, max_dist_m, roads_fc, sr, meters_per_unit, work_gdb, messages
):
    """
    Remove small polygons (< small_area_sqm) that sit farther than `max_dist_m`
    from BOTH any larger primary building (>= small_area_sqm) AND any optional
    road/access feature. Preserves isolated small structures if no primary
    buildings or roads exist in the processing extent.
    """
    oid_field = arcpy.Describe(fc_path).OIDFieldName
    primary_geoms = []
    small_items = []

    with arcpy.da.SearchCursor(fc_path, [oid_field, "Area_SqM", "SHAPE@"]) as scur:
        for oid, area_sqm, geom in scur:
            if geom is None:
                continue
            if (area_sqm or 0.0) >= small_area_sqm:
                primary_geoms.append((geom, geom.extent))
            else:
                small_items.append((oid, geom, geom.extent))

    if not small_items:
        return 0

    road_geoms = []
    if roads_fc:
        roads_proj = os.path.join(work_gdb, "roads_projected")
        arcpy.management.Project(roads_fc, roads_proj, sr)
        with arcpy.da.SearchCursor(roads_proj, ["SHAPE@"]) as rcur:
            for (rgeom,) in rcur:
                if rgeom is not None:
                    road_geoms.append((rgeom, rgeom.extent))

    context_geoms = primary_geoms + road_geoms
    if not context_geoms:
        messages.addMessage(
            "  Contextual filter: no primary buildings (>= "
            f"{small_area_sqm:.1f} sq m) or roads found in extent — retaining all small structures."
        )
        return 0

    max_dist_map = max_dist_m / (meters_per_unit if meters_per_unit > 0 else 1.0)
    isolated_oids = set()

    for oid, geom, g_ext in small_items:
        near_context = False
        for ref_geom, ref_ext in context_geoms:
            if _extents_overlap(g_ext, ref_ext, pad=max_dist_map):
                if geom.distanceTo(ref_geom) <= max_dist_map:
                    near_context = True
                    break
        if not near_context:
            isolated_oids.add(oid)

    if isolated_oids:
        with arcpy.da.UpdateCursor(fc_path, [oid_field]) as ucur:
            for (oid,) in ucur:
                if oid in isolated_oids:
                    ucur.deleteRow()

    return len(isolated_oids)


def _delete_temp_fields(fc_path, keep_names):
    """Remove intermediate RasterToPolygon / RegularizeBuildingFootprint fields cleanly."""
    keep_upper = {k.upper() for k in keep_names}
    drop_candidates = {"ID", "GRIDCODE", "ORIG_FID", "STATUS"}
    to_drop = [
        f.name
        for f in arcpy.ListFields(fc_path)
        if not f.required
        and f.name.upper() not in keep_upper
        and f.name.upper() in drop_candidates
    ]
    if to_drop:
        try:
            arcpy.management.DeleteField(fc_path, to_drop)
        except Exception:
            pass


def _resolve_derived_paths(out_footprints):
    """
    Derive the companion point feature class path (<out>_points in the same
    geodatabase / folder) and .kml path (<out>.kml in the directory containing
    the .gdb, or alongside a shapefile).
    """
    out_dir, out_name = os.path.split(out_footprints)
    stem, ext = os.path.splitext(out_name)
    out_points = os.path.join(out_dir, f"{stem}_points{ext}")

    kml_dir = out_dir
    cur = out_dir
    while cur:
        parent, name = os.path.split(cur)
        if name.lower().endswith(".gdb"):
            kml_dir = parent
            break
        if parent == cur:
            break
        cur = parent

    out_kml = os.path.join(kml_dir, f"{stem}.kml")
    return out_points, out_kml


def _create_building_points(polygon_fc, out_points, sr, include_heights=True):
    """
    Create a companion point feature class with one guaranteed-interior point
    (labelPoint) per building footprint, preserving all building attributes.
    Works at all ArcGIS Pro license levels (Basic, Standard, Advanced).
    """
    if arcpy.Exists(out_points):
        arcpy.management.Delete(out_points)

    poly_sr = arcpy.Describe(polygon_fc).spatialReference
    target_sr = (
        poly_sr
        if (poly_sr and getattr(poly_sr, "name", "") not in ("", "Unknown"))
        else sr
    )

    out_dir, out_name = os.path.split(out_points)
    arcpy.management.CreateFeatureclass(
        out_path=out_dir,
        out_name=out_name,
        geometry_type="POINT",
        spatial_reference=target_sr,
    )
    _ensure_output_schema(out_points, include_heights=include_heights)

    # Use the actual CRS of out_points (handles outputs saved inside a Feature Dataset
    # whose CRS, e.g. BC Albers EPSG:3005, differs from the input LiDAR UTM CRS).
    out_sr = arcpy.Describe(out_points).spatialReference or target_sr

    attr_fields = ["BLDG_ID", "Area_SqM", "Perim_M", "Shape_Type", "Veg_Frac"]
    if include_heights:
        attr_fields.extend(
            ["Ground_Z", "Roof_MinZ", "Roof_MaxZ", "Roof_MeanZ", "Bldg_Ht", "Mean_Ht"]
        )
    attr_fields.append("Source_Las")

    existing_poly_fields = {f.name.upper() for f in arcpy.ListFields(polygon_fc)}
    active_fields = [f for f in attr_fields if f.upper() in existing_poly_fields]
    cursor_fields = ["SHAPE@"] + active_fields

    pt_count = 0
    with arcpy.da.SearchCursor(
        polygon_fc, cursor_fields, spatial_reference=out_sr
    ) as scur, arcpy.da.InsertCursor(out_points, cursor_fields) as icur:
        for row in scur:
            geom = row[0]
            if geom is None or geom.area <= 0:
                continue
            pt = geom.labelPoint
            if pt is None:
                pt = geom.trueCentroid
            if pt is None:
                continue
            pt_geom = arcpy.PointGeometry(pt, out_sr)
            icur.insertRow([pt_geom] + list(row[1:]))
            pt_count += 1

    return pt_count


def _format_kml_ring(pts):
    """Format an iterable of ArcPy Point objects into a closed KML coordinates string."""
    coords = [(p.X, p.Y) for p in pts if p is not None]
    if len(coords) < 3:
        return ""
    if coords[0] != coords[-1]:
        coords.append(coords[0])
    return " ".join(f"{x:.7f},{y:.7f},0" for x, y in coords)


def _build_kml_description(attrs):
    """Build a clean HTML table for Google Earth / KML placemark popups."""
    rows_html = []
    for k, v in attrs.items():
        if v is None or v == "":
            continue
        rows_html.append(
            f"<tr><td><b>{html.escape(str(k))}</b></td><td>{html.escape(str(v))}</td></tr>"
        )
    return "<table border='1' cellpadding='3' cellspacing='0'>" + "".join(rows_html) + "</table>"


def _add_kml_extended_data(placemark_el, attrs):
    """Attach structured KML ExtendedData elements for GIS interoperability."""
    ext_el = ET.SubElement(placemark_el, "ExtendedData")
    for k, v in attrs.items():
        if v is None:
            continue
        data_el = ET.SubElement(ext_el, "Data", name=str(k))
        val_el = ET.SubElement(data_el, "value")
        val_el.text = str(v)


def _export_buildings_kml(polygon_fc, points_fc, out_kml, work_gdb, doc_name):
    """
    Export building footprint polygons and centroid points to a self-contained
    KML 2.2 (.kml) file in WGS84 (EPSG:4326) with styling, popups, and ExtendedData.
    """
    wgs84 = arcpy.SpatialReference(4326)

    wgs84_polys = None
    if work_gdb and int(arcpy.management.GetCount(polygon_fc)[0]) > 0:
        wgs84_polys = os.path.join(work_gdb, "kml_polys_wgs84")
        arcpy.management.Project(polygon_fc, wgs84_polys, wgs84)

    wgs84_pts = None
    if (
        work_gdb
        and points_fc
        and arcpy.Exists(points_fc)
        and int(arcpy.management.GetCount(points_fc)[0]) > 0
    ):
        wgs84_pts = os.path.join(work_gdb, "kml_pts_wgs84")
        arcpy.management.Project(points_fc, wgs84_pts, wgs84)

    kml_el = ET.Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    doc_el = ET.SubElement(kml_el, "Document")
    ET.SubElement(doc_el, "name").text = doc_name

    # Polygon style: semi-transparent amber fill with crisp border
    poly_style = ET.SubElement(doc_el, "Style", id="buildingFootprintStyle")
    line_s = ET.SubElement(poly_style, "LineStyle")
    ET.SubElement(line_s, "color").text = "ff0055ff"
    ET.SubElement(line_s, "width").text = "1.5"
    fill_s = ET.SubElement(poly_style, "PolyStyle")
    ET.SubElement(fill_s, "color").text = "8000aaff"

    # Point style: clean circle pushpin
    pt_style = ET.SubElement(doc_el, "Style", id="buildingPointStyle")
    icon_s = ET.SubElement(pt_style, "IconStyle")
    ET.SubElement(icon_s, "color").text = "ff0055ff"
    ET.SubElement(icon_s, "scale").text = "0.7"
    icon_el = ET.SubElement(icon_s, "Icon")
    ET.SubElement(icon_el, "href").text = (
        "http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png"
    )
    lbl_s = ET.SubElement(pt_style, "LabelStyle")
    ET.SubElement(lbl_s, "scale").text = "0.75"

    attr_candidates = [
        "BLDG_ID",
        "Area_SqM",
        "Perim_M",
        "Shape_Type",
        "Veg_Frac",
        "Bldg_Ht",
        "Mean_Ht",
        "Ground_Z",
        "Roof_MinZ",
        "Roof_MaxZ",
        "Roof_MeanZ",
        "Source_Las",
    ]

    # Folder 1: Building Footprint Polygons
    poly_folder = ET.SubElement(doc_el, "Folder")
    ET.SubElement(poly_folder, "name").text = "Building Footprints"

    if wgs84_polys:
        avail = {f.name.upper(): f.name for f in arcpy.ListFields(wgs84_polys)}
        fields = [avail[f.upper()] for f in attr_candidates if f.upper() in avail]
        with arcpy.da.SearchCursor(wgs84_polys, ["SHAPE@"] + fields) as scur:
            for row in scur:
                geom = row[0]
                if geom is None or geom.partCount == 0:
                    continue
                attrs = dict(zip(fields, row[1:]))
                bid = attrs.get("BLDG_ID", "")

                pm = ET.SubElement(poly_folder, "Placemark")
                ET.SubElement(pm, "name").text = f"Building {bid}" if bid != "" else "Building"
                ET.SubElement(pm, "styleUrl").text = "#buildingFootprintStyle"
                ET.SubElement(pm, "description").text = _build_kml_description(attrs)
                _add_kml_extended_data(pm, attrs)

                part_polys = []
                for part_idx in range(geom.partCount):
                    part = geom.getPart(part_idx)
                    rings = []
                    cur_ring = []
                    for pt in part:
                        if pt is None:
                            if cur_ring:
                                rings.append(cur_ring)
                                cur_ring = []
                        else:
                            cur_ring.append(pt)
                    if cur_ring:
                        rings.append(cur_ring)
                    if rings:
                        part_polys.append(rings)

                if not part_polys:
                    continue

                geom_parent = (
                    ET.SubElement(pm, "MultiGeometry") if len(part_polys) > 1 else pm
                )
                for rings in part_polys:
                    outer_str = _format_kml_ring(rings[0])
                    if not outer_str:
                        continue
                    poly_el = ET.SubElement(geom_parent, "Polygon")
                    ET.SubElement(poly_el, "tessellate").text = "1"
                    ET.SubElement(poly_el, "altitudeMode").text = "clampToGround"
                    outer_b = ET.SubElement(poly_el, "outerBoundaryIs")
                    outer_lr = ET.SubElement(outer_b, "LinearRing")
                    ET.SubElement(outer_lr, "coordinates").text = outer_str

                    for hole_pts in rings[1:]:
                        hole_str = _format_kml_ring(hole_pts)
                        if not hole_str:
                            continue
                        inner_b = ET.SubElement(poly_el, "innerBoundaryIs")
                        inner_lr = ET.SubElement(inner_b, "LinearRing")
                        ET.SubElement(inner_lr, "coordinates").text = hole_str

    # Folder 2: Building Points
    pt_folder = ET.SubElement(doc_el, "Folder")
    ET.SubElement(pt_folder, "name").text = "Building Points"

    if wgs84_pts:
        avail = {f.name.upper(): f.name for f in arcpy.ListFields(wgs84_pts)}
        fields = [avail[f.upper()] for f in attr_candidates if f.upper() in avail]
        with arcpy.da.SearchCursor(wgs84_pts, ["SHAPE@XY"] + fields) as scur:
            for row in scur:
                xy = row[0]
                if not xy or xy[0] is None or xy[1] is None:
                    continue
                attrs = dict(zip(fields, row[1:]))
                bid = attrs.get("BLDG_ID", "")

                pm = ET.SubElement(pt_folder, "Placemark")
                ET.SubElement(pm, "name").text = f"Building {bid}" if bid != "" else "Building"
                ET.SubElement(pm, "styleUrl").text = "#buildingPointStyle"
                ET.SubElement(pm, "description").text = _build_kml_description(attrs)
                _add_kml_extended_data(pm, attrs)

                pt_el = ET.SubElement(pm, "Point")
                ET.SubElement(pt_el, "altitudeMode").text = "clampToGround"
                ET.SubElement(pt_el, "coordinates").text = f"{xy[0]:.7f},{xy[1]:.7f},0"

    kml_parent = os.path.dirname(out_kml)
    if kml_parent:
        os.makedirs(kml_parent, exist_ok=True)

    tree = ET.ElementTree(kml_el)
    if hasattr(ET, "indent"):
        ET.indent(tree, space="  ")
    tree.write(out_kml, encoding="utf-8", xml_declaration=True)


# ---------------------------------------------------------------------------
# ArcGIS Pro Python Toolbox Definition
# ---------------------------------------------------------------------------
class Toolbox:
    def __init__(self):
        self.label = "LiDAR Building Footprints"
        self.alias = "LidarBuildingFootprints"
        self.description = (
            "Extract, clean, regularize, and attribute building footprint polygons "
            "from .laz, .las, or .zlas LiDAR point clouds."
        )
        self.tools = [ExtractBuildingFootprints]


class ExtractBuildingFootprints:
    def __init__(self):
        self.label = "Extract Building Footprints from LAZ/LAS"
        self.description = (
            "Generates a regularized building footprint polygon feature class from one or more "
            ".laz, .las, or .zlas files (or a folder of tiles). Automatically detects existing "
            "ASPRS Class 6 (Building) points; if none exist, converts .laz to temporary local .las "
            "and runs 3D Analyst building classification."
        )
        self.canRunInBackground = True

    def getParameterInfo(self):
        p_in_lidar = arcpy.Parameter(
            displayName="Input LAZ / LAS Files or Folders (Optional if Auto-Downloading from LidarBC)",
            name="in_lidar",
            datatype=["DEFile", "DEFolder"],
            parameterType="Optional",
            direction="Input",
            multiValue=True,
        )

        p_out_fc = arcpy.Parameter(
            displayName="Output Building Footprints",
            name="out_footprints",
            datatype="DEFeatureClass",
            parameterType="Required",
            direction="Output",
        )

        p_aoi = arcpy.Parameter(
            displayName="Area of Interest — Draw on Map (Pencil Icon) or Select Polygon Layer",
            name="aoi_boundary",
            datatype="GPFeatureRecordSetLayer",
            parameterType="Optional",
            direction="Input",
        )
        p_aoi.filter.list = ["Polygon"]
        tpl_lyrx = _ensure_aoi_polygon_template()
        if tpl_lyrx:
            p_aoi.value = tpl_lyrx

        p_aoi_selected = arcpy.Parameter(
            displayName="Use Only Selected Features from AOI Layer",
            name="aoi_selected_only",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
        )
        p_aoi_selected.value = False

        p_aoi_file = arcpy.Parameter(
            displayName="Area of Interest — Upload File (Optional: .kml, .kmz, .geojson, .shp)",
            name="aoi_file",
            datatype="DEFile",
            parameterType="Optional",
            direction="Input",
        )
        p_aoi_file.filter.list = ["kml", "kmz", "geojson", "json", "shp"]

        p_auto_fetch = arcpy.Parameter(
            displayName="Auto-Download Overlapping LAZ Tiles from BC LidarBC Open Data",
            name="auto_fetch_lidarbc",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
        )
        p_auto_fetch.value = True

        p_lidarbc_year = arcpy.Parameter(
            displayName="LidarBC Acquisition Year (Optional — Blank Uses Newest Available)",
            name="lidarbc_year",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
            category="BC LidarBC Auto-Download",
        )

        p_max_tiles = arcpy.Parameter(
            displayName="Max Auto-Download Tiles (Safety Limit; 0 = Unlimited)",
            name="max_download_tiles",
            datatype="GPLong",
            parameterType="Optional",
            direction="Input",
            category="BC LidarBC Auto-Download",
        )
        p_max_tiles.value = 64

        p_class_mode = arcpy.Parameter(
            displayName="Building Classification Mode",
            name="classification_mode",
            datatype="GPString",
            parameterType="Required",
            direction="Input",
        )
        p_class_mode.filter.type = "ValueList"
        p_class_mode.filter.list = [
            "AUTO",
            "USE_EXISTING_CLASS6",
            "FORCE_RECLASSIFY",
        ]
        p_class_mode.value = "AUTO"

        p_cell_size = arcpy.Parameter(
            displayName="Raster Cell Size (Map Units)",
            name="cell_size",
            datatype="GPDouble",
            parameterType="Required",
            direction="Input",
        )
        p_cell_size.value = 0.5

        p_min_area = arcpy.Parameter(
            displayName="Minimum Building Area",
            name="min_building_area",
            datatype="GPArealUnit",
            parameterType="Required",
            direction="Input",
        )
        p_min_area.value = "10 SquareMeters"

        p_min_height = arcpy.Parameter(
            displayName="Minimum Rooftop Height Above Ground",
            name="min_rooftop_height",
            datatype="GPLinearUnit",
            parameterType="Required",
            direction="Input",
        )
        p_min_height.value = "2.0 Meters"

        p_regularize = arcpy.Parameter(
            displayName="Regularize Building Footprints (3D Analyst)",
            name="regularize_footprints",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
        )
        p_regularize.value = True

        p_reg_method = arcpy.Parameter(
            displayName="Regularization Method",
            name="regularize_method",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
        )
        p_reg_method.filter.type = "ValueList"
        p_reg_method.filter.list = [
            "RIGHT_ANGLES",
            "RIGHT_ANGLES_AND_DIAGONALS",
            "ANY_ANGLES",
            "CIRCLE",
        ]
        p_reg_method.value = "RIGHT_ANGLES"

        p_reg_tol = arcpy.Parameter(
            displayName="Regularization Tolerance (Map Units)",
            name="regularize_tolerance",
            datatype="GPDouble",
            parameterType="Optional",
            direction="Input",
        )
        p_reg_tol.value = 1.0

        p_detect_circles = arcpy.Parameter(
            displayName="Detect & Regularize Circular Structures (Silos / Tanks)",
            name="detect_circles",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
        )
        p_detect_circles.value = True

        # --- Vegetation & Contextual Filtering ---
        p_veg_mode = arcpy.Parameter(
            displayName="Spectral Vegetation Filter",
            name="veg_filter_mode",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_veg_mode.filter.type = "ValueList"
        p_veg_mode.filter.list = ["AUTO_OPEN_IMAGERY", "LOCAL_IMAGERY", "NONE"]
        p_veg_mode.value = "AUTO_OPEN_IMAGERY"

        p_in_imagery = arcpy.Parameter(
            displayName="Local Orthophoto Imagery (3-Band RGB or 4-Band RGB+NIR)",
            name="in_imagery",
            datatype=["DERasterDataset", "GPRasterLayer"],
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )

        p_max_veg_frac = arcpy.Parameter(
            displayName="Maximum Vegetation Fraction Inside Footprint (0.0 - 1.0)",
            name="max_veg_fraction",
            datatype="GPDouble",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_max_veg_frac.value = 0.60

        p_bridge_filter = arcpy.Parameter(
            displayName="Filter Bridges & Overpasses (BC MoTI / DRA / Rail WFS + Abutment Check)",
            name="enable_bridge_filter",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_bridge_filter.value = True

        p_context_filter = arcpy.Parameter(
            displayName="Filter Isolated Small Polygons Deep in Timber",
            name="enable_context_filter",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_context_filter.value = True

        p_in_roads = arcpy.Parameter(
            displayName="Roads / Access Network Layer (Optional)",
            name="in_roads",
            datatype="GPFeatureLayer",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_in_roads.filter.list = ["Polyline"]

        p_ctx_area = arcpy.Parameter(
            displayName="Small Structure Area Threshold for Isolation Filter",
            name="context_small_area",
            datatype="GPArealUnit",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_ctx_area.value = "25 SquareMeters"

        p_ctx_dist = arcpy.Parameter(
            displayName="Max Distance From Larger Building or Road",
            name="context_max_distance",
            datatype="GPLinearUnit",
            parameterType="Optional",
            direction="Input",
            category="Vegetation & Contextual Filtering",
        )
        p_ctx_dist.value = "150 Meters"

        # --- Advanced Options ---
        p_cls_method = arcpy.Parameter(
            displayName="Building Classification Method",
            name="classify_method",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_cls_method.filter.type = "ValueList"
        p_cls_method.filter.list = ["AGGRESSIVE", "STANDARD"]
        p_cls_method.value = "AGGRESSIVE"

        p_reclass_veg = arcpy.Parameter(
            displayName="Include Vegetation / Overlap Points (Class 3, 4, 5, 12) as Building Candidates",
            name="reclass_veg_overlap",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_reclass_veg.value = True

        p_fill_holes = arcpy.Parameter(
            displayName="Fill Interior Roof Holes Smaller Than",
            name="fill_holes_area",
            datatype="GPArealUnit",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_fill_holes.value = "10 SquareMeters"

        p_heights = arcpy.Parameter(
            displayName="Compute Building Height & Roof Elevation Attributes",
            name="compute_heights",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_heights.value = True

        p_sr = arcpy.Parameter(
            displayName="Override Spatial Reference (Optional)",
            name="spatial_reference",
            datatype="GPSpatialReference",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )

        p_recursive = arcpy.Parameter(
            displayName="Include Subfolders When Input Is a Folder",
            name="include_subfolders",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_recursive.value = False

        p_scratch = arcpy.Parameter(
            displayName="Local Scratch Folder (Optional — Defaults to Local TEMP)",
            name="scratch_folder",
            datatype="DEFolder",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )

        p_keep = arcpy.Parameter(
            displayName="Keep Intermediate LAS Dataset & Rasters",
            name="keep_intermediates",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Advanced Options",
        )
        p_keep.value = False

        p_out_points = arcpy.Parameter(
            displayName="Output Building Points",
            name="out_points",
            datatype="DEFeatureClass",
            parameterType="Derived",
            direction="Output",
        )

        p_out_kml = arcpy.Parameter(
            displayName="Output KML File",
            name="out_kml",
            datatype="DEFile",
            parameterType="Derived",
            direction="Output",
        )

        return [
            p_in_lidar,
            p_out_fc,
            p_aoi,
            p_aoi_selected,
            p_aoi_file,
            p_auto_fetch,
            p_lidarbc_year,
            p_max_tiles,
            p_class_mode,
            p_cell_size,
            p_min_area,
            p_min_height,
            p_regularize,
            p_reg_method,
            p_reg_tol,
            p_detect_circles,
            p_veg_mode,
            p_in_imagery,
            p_max_veg_frac,
            p_bridge_filter,
            p_context_filter,
            p_in_roads,
            p_ctx_area,
            p_ctx_dist,
            p_cls_method,
            p_reclass_veg,
            p_fill_holes,
            p_heights,
            p_sr,
            p_recursive,
            p_scratch,
            p_keep,
            p_out_points,
            p_out_kml,
        ]

    def isLicensed(self):
        """Allow the tool to open and validate extensions with helpful messages at run time."""
        return True

    def updateParameters(self, parameters):
        # If the user selects local LiDAR files and hasn't manually toggled auto-download,
        # turn auto-download off automatically so local files are used directly.
        if parameters[IDX_IN_LIDAR].altered and not parameters[IDX_AUTO_FETCH_LIDARBC].altered:
            parameters[IDX_AUTO_FETCH_LIDARBC].value = not bool(parameters[IDX_IN_LIDAR].valueAsText)

        aoi_txt = parameters[IDX_AOI_BOUNDARY].valueAsText
        parameters[IDX_AOI_SELECTED_ONLY].enabled = bool(aoi_txt)

        fetch_enabled = bool(parameters[IDX_AUTO_FETCH_LIDARBC].value)
        parameters[IDX_LIDARBC_YEAR].enabled = fetch_enabled
        parameters[IDX_MAX_DOWNLOAD_TILES].enabled = fetch_enabled

        reg_enabled = bool(parameters[IDX_REGULARIZE].value)
        parameters[IDX_REG_METHOD].enabled = reg_enabled
        parameters[IDX_REG_TOLERANCE].enabled = reg_enabled
        parameters[IDX_DETECT_CIRCLES].enabled = reg_enabled

        veg_mode = parameters[IDX_VEG_FILTER_MODE].valueAsText or "AUTO_OPEN_IMAGERY"
        parameters[IDX_IN_IMAGERY].enabled = veg_mode == "LOCAL_IMAGERY"
        parameters[IDX_MAX_VEG_FRAC].enabled = veg_mode != "NONE"

        bridge_enabled = bool(parameters[IDX_BRIDGE_FILTER].value)
        ctx_enabled = bool(parameters[IDX_CONTEXT_FILTER].value)
        parameters[IDX_IN_ROADS].enabled = ctx_enabled or bridge_enabled
        parameters[IDX_CONTEXT_SMALL_AREA].enabled = ctx_enabled
        parameters[IDX_CONTEXT_MAX_DIST].enabled = ctx_enabled

        mode = parameters[IDX_CLASS_MODE].valueAsText or "AUTO"
        can_classify = mode != "USE_EXISTING_CLASS6"
        parameters[IDX_CLASSIFY_METHOD].enabled = can_classify
        parameters[IDX_RECLASS_VEG].enabled = can_classify
        return

    def updateMessages(self, parameters):
        has_local_input = bool(parameters[IDX_IN_LIDAR].valueAsText)
        auto_fetch = bool(parameters[IDX_AUTO_FETCH_LIDARBC].value)
        aoi_txt = parameters[IDX_AOI_BOUNDARY].valueAsText
        has_aoi = bool(aoi_txt) or bool(parameters[IDX_AOI_FILE].valueAsText)

        if not has_local_input and not auto_fetch:
            parameters[IDX_IN_LIDAR].setErrorMessage(
                "Provide local .laz/.las file(s)/folder OR check 'Auto-Download Overlapping LAZ Tiles "
                "from BC LidarBC Open Data' with a drawn or uploaded Area of Interest polygon."
            )

        if auto_fetch and not has_aoi:
            parameters[IDX_AOI_BOUNDARY].setErrorMessage(
                "Draw an Area of Interest on the map, select a polygon layer, or upload an AOI file "
                "when auto-downloading tiles from BC LidarBC."
            )

        if parameters[IDX_AOI_FILE].altered and parameters[IDX_AOI_FILE].valueAsText:
            aoi_fp = parameters[IDX_AOI_FILE].valueAsText
            if not os.path.isfile(aoi_fp):
                parameters[IDX_AOI_FILE].setErrorMessage(f"Uploaded AOI file does not exist: {aoi_fp}")

        if aoi_txt and bool(parameters[IDX_AOI_SELECTED_ONLY].value):
            try:
                desc = arcpy.Describe(parameters[IDX_AOI_BOUNDARY].value)
                dtype = getattr(desc, "dataType", "")
                cat_path = getattr(desc, "catalogPath", "") or ""
                fid_set = (getattr(desc, "FIDSet", "") or "").strip()
                is_sketch = (
                    dtype in ("FeatureSet", "RecordSet")
                    or cat_path.lower().startswith("in_memory")
                    or cat_path.lower().startswith("memory")
                    or "aoi_polygon_template" in cat_path.lower()
                )
                if dtype == "FeatureLayer" and not is_sketch and not fid_set:
                    parameters[IDX_AOI_SELECTED_ONLY].setWarningMessage(
                        "No features are currently selected in the AOI layer. Select one or more "
                        "polygons on the map before running, or uncheck this option."
                    )
            except Exception:
                pass

        if auto_fetch:
            yr = (parameters[IDX_LIDARBC_YEAR].valueAsText or "").strip()
            if yr and not re.match(r"^\d{4}$", yr):
                parameters[IDX_LIDARBC_YEAR].setErrorMessage(
                    "LidarBC Acquisition Year must be a 4-digit year (e.g. 2023) or left blank."
                )
            mt = parameters[IDX_MAX_DOWNLOAD_TILES].value
            if mt is not None and mt < 0:
                parameters[IDX_MAX_DOWNLOAD_TILES].setErrorMessage(
                    "Max Auto-Download Tiles must be 0 (unlimited) or a positive integer."
                )

        if parameters[IDX_IN_LIDAR].altered and parameters[IDX_IN_LIDAR].valueAsText:
            paths = _parse_multivalue_paths(parameters[IDX_IN_LIDAR])
            bad_files = []
            for p in paths:
                if os.path.isfile(p):
                    if os.path.splitext(p)[1].lower() not in VALID_LIDAR_EXTENSIONS:
                        bad_files.append(os.path.basename(p))
                elif not os.path.isdir(p):
                    parameters[IDX_IN_LIDAR].setErrorMessage(f"Input path does not exist: {p}")
                    break
            if bad_files:
                parameters[IDX_IN_LIDAR].setErrorMessage(
                    f"Unsupported file type(s): {', '.join(bad_files)}. "
                    f"Expected .laz, .las, or .zlas files or folders."
                )

        cell_size = parameters[IDX_CELL_SIZE].value
        if cell_size is not None and cell_size <= 0:
            parameters[IDX_CELL_SIZE].setErrorMessage("Raster Cell Size must be greater than 0.")

        if parameters[IDX_REGULARIZE].value:
            reg_tol = parameters[IDX_REG_TOLERANCE].value
            if reg_tol is not None and reg_tol <= 0:
                parameters[IDX_REG_TOLERANCE].setErrorMessage(
                    "Regularization Tolerance must be greater than 0."
                )
            elif reg_tol is not None and cell_size is not None and reg_tol < cell_size:
                parameters[IDX_REG_TOLERANCE].setWarningMessage(
                    f"Regularization Tolerance ({reg_tol}) is smaller than Raster Cell Size ({cell_size}). "
                    "Esri recommends setting tolerance >= cell size for clean footprints."
                )

        veg_mode = parameters[IDX_VEG_FILTER_MODE].valueAsText or "AUTO_OPEN_IMAGERY"
        if veg_mode == "LOCAL_IMAGERY" and not parameters[IDX_IN_IMAGERY].valueAsText:
            parameters[IDX_IN_IMAGERY].setErrorMessage(
                "Please select a local 3-band (RGB) or 4-band (RGB+NIR) orthophoto raster when using LOCAL_IMAGERY."
            )
        if veg_mode != "NONE":
            mvf = parameters[IDX_MAX_VEG_FRAC].value
            if mvf is not None and (mvf <= 0.0 or mvf > 1.0):
                parameters[IDX_MAX_VEG_FRAC].setErrorMessage(
                    "Maximum Vegetation Fraction must be between 0.01 and 1.0."
                )
        return

    def execute(self, parameters, messages):
        t_start = time.time()

        # ------------------------------------------------------------------
        # 1. Read & validate parameters
        # ------------------------------------------------------------------
        input_paths = _parse_multivalue_paths(parameters[IDX_IN_LIDAR])
        out_footprints = parameters[IDX_OUT_FOOTPRINTS].valueAsText
        aoi_txt = parameters[IDX_AOI_BOUNDARY].valueAsText
        aoi_param_val = parameters[IDX_AOI_BOUNDARY].value if aoi_txt else None
        aoi_selected_only = bool(parameters[IDX_AOI_SELECTED_ONLY].value)
        aoi_file_path = parameters[IDX_AOI_FILE].valueAsText or None
        auto_fetch_lidarbc = bool(parameters[IDX_AUTO_FETCH_LIDARBC].value)
        lidarbc_year = (parameters[IDX_LIDARBC_YEAR].valueAsText or "").strip() or None
        max_download_tiles = (
            int(parameters[IDX_MAX_DOWNLOAD_TILES].value)
            if parameters[IDX_MAX_DOWNLOAD_TILES].value is not None
            else 64
        )
        class_mode = parameters[IDX_CLASS_MODE].valueAsText or "AUTO"
        cell_size = float(parameters[IDX_CELL_SIZE].value)
        min_area_str = parameters[IDX_MIN_AREA].valueAsText or "10 SquareMeters"
        min_height_str = parameters[IDX_MIN_HEIGHT].valueAsText or "2.0 Meters"
        do_regularize = bool(parameters[IDX_REGULARIZE].value)
        reg_method = parameters[IDX_REG_METHOD].valueAsText or "RIGHT_ANGLES"
        reg_tolerance = float(parameters[IDX_REG_TOLERANCE].value or 1.0)
        detect_circles = bool(parameters[IDX_DETECT_CIRCLES].value)
        veg_filter_mode = parameters[IDX_VEG_FILTER_MODE].valueAsText or "AUTO_OPEN_IMAGERY"
        local_imagery = parameters[IDX_IN_IMAGERY].valueAsText or None
        max_veg_frac = float(parameters[IDX_MAX_VEG_FRAC].value or 0.60)
        enable_bridge_filter = bool(parameters[IDX_BRIDGE_FILTER].value)
        enable_context_filter = bool(parameters[IDX_CONTEXT_FILTER].value)
        in_roads = parameters[IDX_IN_ROADS].valueAsText or None
        ctx_small_area_str = parameters[IDX_CONTEXT_SMALL_AREA].valueAsText or "25 SquareMeters"
        ctx_max_dist_str = parameters[IDX_CONTEXT_MAX_DIST].valueAsText or "150 Meters"
        classify_method = parameters[IDX_CLASSIFY_METHOD].valueAsText or "AGGRESSIVE"
        reclass_veg_overlap = bool(parameters[IDX_RECLASS_VEG].value)
        fill_holes_str = parameters[IDX_FILL_HOLES].valueAsText or "0 SquareMeters"
        compute_heights = bool(parameters[IDX_COMPUTE_HEIGHTS].value)
        recursive = bool(parameters[IDX_RECURSIVE].value)
        user_scratch = parameters[IDX_SCRATCH_FOLDER].valueAsText
        keep_intermediates = bool(parameters[IDX_KEEP_INTERMEDIATES].value)

        # Guard against ArcGIS Pro returning an empty SpatialReference object when left blank
        override_sr = None
        if parameters[IDX_SPATIAL_REF].valueAsText:
            cand_sr = parameters[IDX_SPATIAL_REF].value
            if cand_sr and getattr(cand_sr, "name", "") not in ("", "Unknown"):
                override_sr = cand_sr

        lidar_files = _discover_lidar_files(input_paths, recursive=recursive) if input_paths else []
        if not lidar_files and not auto_fetch_lidarbc:
            raise arcpy.ExecuteError(
                "No .laz, .las, or .zlas files were found in the specified input(s). "
                "Provide local LiDAR files or enable BC LidarBC Auto-Download with an AOI polygon."
            )
        if auto_fetch_lidarbc and not (aoi_param_val or aoi_file_path):
            raise arcpy.ExecuteError(
                "Draw an Area of Interest on the map, select a polygon layer, or upload an AOI file "
                "when BC LidarBC Auto-Download is enabled."
            )

        # ------------------------------------------------------------------
        # 2. Check out 3D Analyst & Spatial Analyst extensions
        # ------------------------------------------------------------------
        checked_out_3d = False
        checked_out_sa = False

        if arcpy.CheckExtension("3D") == "Available":
            arcpy.CheckOutExtension("3D")
            checked_out_3d = True
        elif arcpy.CheckExtension("3D") != "CheckedOut":
            raise arcpy.ExecuteError(
                "The 3D Analyst extension is required but is not available."
            )

        if arcpy.CheckExtension("Spatial") == "Available":
            arcpy.CheckOutExtension("Spatial")
            checked_out_sa = True
        elif arcpy.CheckExtension("Spatial") != "CheckedOut":
            raise arcpy.ExecuteError(
                "The Spatial Analyst extension is required but is not available."
            )

        prev_overwrite = arcpy.env.overwriteOutput
        prev_add_outputs = arcpy.env.addOutputsToMap
        prev_snap = arcpy.env.snapRaster
        prev_cellsize = arcpy.env.cellSize
        prev_extent = arcpy.env.extent
        prev_workspace = arcpy.env.workspace
        prev_scratch_ws = arcpy.env.scratchWorkspace
        prev_mask = arcpy.env.mask

        work_root = None
        temp_layers = []

        try:
            arcpy.env.overwriteOutput = True
            arcpy.env.addOutputsToMap = False
            arcpy.env.snapRaster = None
            arcpy.env.cellSize = None
            arcpy.env.mask = None

            base_temp = (
                user_scratch
                if (user_scratch and os.path.isdir(user_scratch))
                else tempfile.gettempdir()
            )
            work_root = tempfile.mkdtemp(prefix="laz_bldg_", dir=base_temp)
            work_gdb = str(arcpy.management.CreateFileGDB(work_root, "work.gdb")[0])
            # Route all Spatial Analyst temp rasters to our local scratch folder (not project Catalog.gdb)
            arcpy.env.workspace = work_gdb
            arcpy.env.scratchWorkspace = work_root
            messages.addMessage(f"Working directory: {work_root}")

            arcpy.SetProgressor(
                "step", "Preparing LiDAR point clouds and inspecting classifications...", 0, 7, 1
            )

            # Materialize AOI from freehand map sketch, selected polygon layer, and/or uploaded file
            aoi_boundary = _resolve_aoi_feature_class(
                aoi_param_val=aoi_param_val,
                aoi_param_text=aoi_txt,
                aoi_file_path=aoi_file_path,
                use_selected_only=aoi_selected_only,
                work_root=work_root,
                work_gdb=work_gdb,
                messages=messages,
            )
            if auto_fetch_lidarbc and not aoi_boundary:
                raise arcpy.ExecuteError(
                    "The Area of Interest contains 0 valid polygons. Sketch a polygon on the map, "
                    "select a polygon layer, or upload a .kml/.kmz/.geojson/.shp file."
                )

            # Build unified tile queue: local files + discovered LidarBC tiles (not yet downloaded)
            tile_jobs = [
                ("LOCAL", fp, os.path.getsize(fp), None) for fp in lidar_files
            ]
            if auto_fetch_lidarbc:
                remote_tiles = _discover_lidarbc_tiles(
                    aoi_boundary=aoi_boundary,
                    preferred_year=lidarbc_year,
                    max_tiles=max_download_tiles,
                    messages=messages,
                )
                for key, sz, yr in remote_tiles:
                    tile_jobs.append(("LIDARBC", key, sz, yr))

            if not tile_jobs:
                raise arcpy.ExecuteError("No LiDAR tiles available to process.")

            total_tiles = len(tile_jobs)
            total_queue_bytes = sum(sz for _, _, sz, _ in tile_jobs)
            first_tile_name = (
                os.path.basename(tile_jobs[0][1])
                if tile_jobs[0][0] == "LOCAL"
                else tile_jobs[0][1].rsplit("/", 1)[-1]
            )
            source_label = (
                first_tile_name
                if total_tiles == 1
                else f"{total_tiles} tiles ({first_tile_name}, ...)"
            )[:120]

            messages.addMessage(
                f"Processing {total_tiles} LiDAR tile(s) ({_format_bytes(total_queue_bytes)} total) "
                "one by one — temporary .laz/.las files are discarded after each tile."
            )

            # --------------------------------------------------------------
            # 3. Tile-by-tile streaming loop (constant scratch disk footprint)
            # --------------------------------------------------------------
            tile_rasters_dir = os.path.join(work_root, "tile_rasters")
            os.makedirs(tile_rasters_dir, exist_ok=True)

            tile_raw_fcs = []
            bldg_dsm_tiles = []
            ground_dtm_tiles = []

            sr = None
            meters_per_unit = 1.0
            area_method = "PLANAR"
            aoi_projected = None
            aoi_buffered = None
            aoi_buf_extent = None
            any_class2 = False
            tiles_completed_times = []

            for t_idx, (job_kind, job_ref, job_bytes, job_yr) in enumerate(tile_jobs, start=1):
                t_tile_start = time.time()
                tile_name = (
                    os.path.basename(job_ref)
                    if job_kind == "LOCAL"
                    else job_ref.rsplit("/", 1)[-1]
                )
                messages.addMessage(
                    f"--- Tile {t_idx}/{total_tiles}: {tile_name} ({_format_bytes(job_bytes)}) ---"
                )
                arcpy.SetProgressorLabel(f"Tile {t_idx}/{total_tiles}: {tile_name}")

                tile_dir = os.path.join(work_root, f"tile_{t_idx:04d}")
                os.makedirs(tile_dir, exist_ok=True)
                tile_layers = []

                try:
                    # 3a. Acquire tile (.laz / .las / .zlas)
                    if job_kind == "LIDARBC":
                        dl_dir = os.path.join(tile_dir, "dl")
                        tile_input_path = _download_single_lidarbc_tile(
                            key=job_ref,
                            size_bytes=job_bytes,
                            dest_dir=dl_dir,
                            tile_idx=t_idx,
                            total_tiles=total_tiles,
                            messages=messages,
                        )
                    else:
                        tile_input_path = job_ref

                    # 3b. Decompress .laz -> temporary local .las
                    tile_is_laz = tile_input_path.lower().endswith(".laz")
                    tile_in_scratch_uncompressed = False
                    las_for_lasd = tile_input_path

                    if tile_is_laz:
                        try:
                            free_b = shutil.disk_usage(tile_dir).free
                            est_b = os.path.getsize(tile_input_path) * 6
                            if free_b < est_b:
                                messages.addWarningMessage(
                                    f"  Low scratch disk space: {_format_bytes(free_b)} free, "
                                    f"tile decompression may need ~{_format_bytes(est_b)}."
                                )
                        except OSError:
                            pass

                        uncomp_dir = os.path.join(tile_dir, "uncompressed_las")
                        os.makedirs(uncomp_dir, exist_ok=True)
                        conv_opts = "" if aoi_boundary else "REARRANGE_POINTS"
                        t_conv = time.time()
                        arcpy.SetProgressorLabel(
                            f"Tile {t_idx}/{total_tiles}: Decompressing .laz..."
                        )
                        arcpy.conversion.ConvertLas(
                            in_las=tile_input_path,
                            target_folder=uncomp_dir,
                            compression="NO_COMPRESSION",
                            las_options=conv_opts,
                            define_coordinate_system="FILES_MISSING_PROJECTION" if override_sr else "NO_FILES",
                            in_coordinate_system=override_sr if override_sr else "",
                        )
                        las_matches = [
                            os.path.join(uncomp_dir, fn)
                            for fn in sorted(os.listdir(uncomp_dir))
                            if fn.lower().endswith(".las")
                        ]
                        if not las_matches:
                            messages.addWarningMessage(f"  ConvertLas produced no .las for {tile_name}; skipping.")
                            continue
                        las_for_lasd = las_matches[0]
                        tile_in_scratch_uncompressed = True
                        messages.addMessage(f"  Decompressed .laz in {time.time() - t_conv:.1f}s.")

                        # Immediately discard downloaded .laz to minimize peak scratch usage
                        if job_kind == "LIDARBC" and not keep_intermediates:
                            try:
                                os.remove(tile_input_path)
                            except OSError:
                                pass

                    # 3c. Create LAS Dataset & establish primary spatial reference
                    src_lasd = os.path.join(tile_dir, "tile_src.lasd")
                    arcpy.env.extent = None
                    arcpy.management.CreateLasDataset(
                        input=[las_for_lasd],
                        out_las_dataset=src_lasd,
                        folder_recursion="NO_RECURSION",
                        spatial_reference=override_sr if override_sr else "",
                        compute_stats="COMPUTE_STATS",
                        relative_paths="ABSOLUTE_PATHS",
                    )

                    tile_sr = arcpy.Describe(src_lasd).spatialReference
                    if not tile_sr or tile_sr.name == "Unknown":
                        raise arcpy.ExecuteError(
                            f"LiDAR tile {tile_name} has an Unknown spatial reference. "
                            "Please specify 'Override Spatial Reference' under Advanced Options."
                        )

                    if sr is None:
                        sr = tile_sr
                        if sr.type == "Geographic":
                            messages.addWarningMessage(
                                f"Input CRS '{sr.name}' is geographic (degrees). A projected CRS is recommended."
                            )
                        meters_per_unit = float(getattr(sr, "metersPerUnit", 1.0) or 1.0)
                        area_method = "GEODESIC" if sr.type == "Geographic" else "PLANAR"
                        messages.addMessage(
                            f"Primary Spatial Reference: {sr.name} (linear unit: {sr.linearUnitName or 'Unknown'})"
                        )
                        if aoi_boundary:
                            aoi_projected = os.path.join(work_gdb, "aoi_boundary")
                            arcpy.management.Project(aoi_boundary, aoi_projected, sr)
                            aoi_buffered = os.path.join(work_gdb, "aoi_buffered")
                            arcpy.analysis.Buffer(
                                in_features=aoi_projected,
                                out_feature_class=aoi_buffered,
                                buffer_distance_or_field="25 Meters",
                                dissolve_option="ALL",
                            )
                            aoi_buf_extent = arcpy.Describe(aoi_buffered).extent

                    # Prepare AOI in this tile's CRS (handles AOIs crossing a UTM zone boundary)
                    tile_aoi_proj = aoi_projected
                    tile_aoi_buf = aoi_buffered
                    tile_aoi_buf_ext = aoi_buf_extent
                    if aoi_boundary and tile_sr.name != sr.name:
                        tile_aoi_proj = os.path.join(tile_dir, "tile_aoi.shp")
                        arcpy.management.Project(aoi_boundary, tile_aoi_proj, tile_sr)
                        tile_aoi_buf = os.path.join(tile_dir, "tile_aoi_buf.shp")
                        arcpy.analysis.Buffer(
                            in_features=tile_aoi_proj,
                            out_feature_class=tile_aoi_buf,
                            buffer_distance_or_field="25 Meters",
                            dissolve_option="ALL",
                        )
                        tile_aoi_buf_ext = arcpy.Describe(tile_aoi_buf).extent

                    # 3d. Clip tile to +25 m buffered AOI via ExtractLas
                    work_lasd = src_lasd
                    if tile_aoi_buf is not None:
                        arcpy.env.extent = tile_aoi_buf_ext
                        aoi_las_dir = os.path.join(tile_dir, "aoi_las")
                        os.makedirs(aoi_las_dir, exist_ok=True)
                        aoi_lasd = os.path.join(tile_dir, "tile_aoi.lasd")
                        t_clip = time.time()
                        arcpy.SetProgressorLabel(
                            f"Tile {t_idx}/{total_tiles}: Extracting points within AOI..."
                        )
                        arcpy.ddd.ExtractLas(
                            in_las_dataset=src_lasd,
                            target_folder=aoi_las_dir,
                            extent=tile_aoi_buf_ext,
                            boundary=tile_aoi_buf,
                            process_entire_files="PROCESS_EXTENT",
                            rearrange_points="REARRANGE_POINTS",
                            compute_stats="COMPUTE_STATS",
                            out_las_dataset=aoi_lasd,
                            compression="NO_COMPRESSION",
                        )
                        clipped_las = [
                            fn for fn in os.listdir(aoi_las_dir) if fn.lower().endswith(".las")
                        ]
                        if not clipped_las:
                            messages.addMessage("  No points fell inside the AOI for this tile — skipping.")
                            continue
                        work_lasd = aoi_lasd
                        tile_in_scratch_uncompressed = True
                        messages.addMessage(f"  Extracted AOI subset in {time.time() - t_clip:.1f}s.")

                        # Immediately discard full uncompressed tile .las now that AOI subset is extracted
                        if tile_is_laz and not keep_intermediates:
                            try:
                                shutil.rmtree(os.path.join(tile_dir, "uncompressed_las"), ignore_errors=True)
                            except OSError:
                                pass

                    # 3e. Inspect ASPRS stats for this tile
                    stats_csv = os.path.join(tile_dir, "stats_init.csv")
                    arcpy.management.LasDatasetStatistics(
                        in_las_dataset=work_lasd,
                        calculation_type="OVERWRITE_EXISTING_STATS",
                        out_file=stats_csv,
                        summary_level="DATASET",
                        delimiter="COMMA",
                        decimal_separator="DECIMAL_POINT",
                    )
                    class_counts = _parse_las_stats_csv(stats_csv)
                    total_pts = sum(class_counts.values())
                    if class_counts:
                        summary = ", ".join(
                            f"C{c}={class_counts[c]:,}" for c in sorted(class_counts)
                        )
                        messages.addMessage(f"  ASPRS classes ({total_pts:,} pts): {summary}")

                    has_class6 = class_counts.get(6, 0) >= MIN_CLASS_POINTS_THRESHOLD
                    has_class2 = class_counts.get(2, 0) >= MIN_CLASS_POINTS_THRESHOLD

                    # 3f. Classify buildings (and ground if missing) when needed
                    need_classify = False
                    if class_mode == "USE_EXISTING_CLASS6":
                        if not has_class6:
                            messages.addWarningMessage(
                                f"  Mode USE_EXISTING_CLASS6: tile {tile_name} has <50 Class 6 points — skipping."
                            )
                            continue
                    elif class_mode == "AUTO" and has_class6:
                        messages.addMessage(
                            f"  Using {class_counts[6]:,} existing Class 6 (Building) points."
                        )
                    else:
                        need_classify = True

                    if need_classify:
                        if not tile_in_scratch_uncompressed:
                            cls_dir = os.path.join(tile_dir, "classify_las")
                            os.makedirs(cls_dir, exist_ok=True)
                            cls_lasd = os.path.join(tile_dir, "tile_cls.lasd")
                            arcpy.conversion.ConvertLas(
                                in_las=work_lasd,
                                target_folder=cls_dir,
                                compression="NO_COMPRESSION",
                                las_options="REARRANGE_POINTS",
                                out_las_dataset=cls_lasd,
                                define_coordinate_system="FILES_MISSING_PROJECTION" if override_sr else "NO_FILES",
                                in_coordinate_system=override_sr if override_sr else "",
                            )
                            work_lasd = cls_lasd

                        if reclass_veg_overlap:
                            candidate_codes = [3, 4, 5, 12]
                            codes_to_reset = (
                                [c for c in candidate_codes if class_counts.get(c, 0) > 0]
                                if class_counts
                                else candidate_codes
                            )
                            if codes_to_reset:
                                arcpy.ddd.ChangeLasClassCodes(
                                    in_las_dataset=work_lasd,
                                    class_codes=[[c, 1] for c in codes_to_reset],
                                    compute_stats="COMPUTE_STATS",
                                )

                        if not has_class2:
                            arcpy.SetProgressorLabel(
                                f"Tile {t_idx}/{total_tiles}: Classifying ground (Class 2)..."
                            )
                            arcpy.ddd.ClassifyLasGround(
                                in_las_dataset=work_lasd,
                                method="STANDARD",
                                reuse_ground="RECLASSIFY_GROUND",
                                compute_stats="COMPUTE_STATS",
                            )
                            has_class2 = True

                        t_cls = time.time()
                        arcpy.SetProgressorLabel(
                            f"Tile {t_idx}/{total_tiles}: Classifying buildings (Class 6)..."
                        )
                        cls_kwargs = dict(
                            in_las_dataset=work_lasd,
                            min_height=min_height_str,
                            min_area=min_area_str,
                            compute_stats="COMPUTE_STATS",
                            reuse_building="RECLASSIFY_BUILDING",
                            photogrammetric_data="NOT_PHOTOGRAMMETRIC_DATA",
                            method=classify_method,
                        )
                        try:
                            arcpy.ddd.ClassifyLasBuilding(**cls_kwargs)
                        except TypeError:
                            cls_kwargs.pop("method", None)
                            arcpy.ddd.ClassifyLasBuilding(**cls_kwargs)
                        messages.addMessage(
                            f"  Building classification complete in {time.time() - t_cls:.1f}s."
                        )

                    if has_class2:
                        any_class2 = True

                    # 3g. Rasterize Class 6 -> clean mask -> lightweight raw polygons
                    bldg_las_lyr = f"bldg_c6_lyr_{t_idx}"
                    arcpy.management.MakeLasDatasetLayer(
                        in_las_dataset=work_lasd,
                        out_layer=bldg_las_lyr,
                        class_code=[6],
                    )
                    tile_layers.append(bldg_las_lyr)

                    # Restrict raster extent to this tile's actual extent (or tile x AOI intersection)
                    tile_ext = arcpy.Describe(work_lasd).extent
                    if tile_aoi_buf_ext is not None:
                        arcpy.env.extent = arcpy.Extent(
                            max(tile_ext.XMin, tile_aoi_buf_ext.XMin),
                            max(tile_ext.YMin, tile_aoi_buf_ext.YMin),
                            min(tile_ext.XMax, tile_aoi_buf_ext.XMax),
                            min(tile_ext.YMax, tile_aoi_buf_ext.YMax),
                        )
                    else:
                        arcpy.env.extent = tile_ext

                    arcpy.env.snapRaster = None
                    arcpy.env.cellSize = None
                    bldg_cls_ras = os.path.join(tile_dir, "bldg_class_stats.tif")
                    arcpy.management.LasPointStatsAsRaster(
                        in_las_dataset=bldg_las_lyr,
                        out_raster=bldg_cls_ras,
                        method="PREDOMINANT_CLASS",
                        sampling_type="CELLSIZE",
                        sampling_value=cell_size,
                    )

                    if _is_raster_all_nodata(bldg_cls_ras):
                        messages.addMessage("  0 building pixels in this tile.")
                        continue

                    arcpy.env.snapRaster = bldg_cls_ras
                    arcpy.env.cellSize = bldg_cls_ras
                    bldg_cls_obj = arcpy.Raster(bldg_cls_ras)
                    binary_01 = arcpy.sa.Con(arcpy.sa.IsNull(bldg_cls_obj), 0, 1)
                    binary_01_path = os.path.join(tile_dir, "bldg_bin01.tif")
                    binary_01.save(binary_01_path)
                    del binary_01, bldg_cls_obj

                    cleaned_01 = arcpy.sa.MajorityFilter(binary_01_path, "EIGHT", "HALF")
                    bldg_mask_ras = arcpy.sa.SetNull(cleaned_01, 1, "VALUE = 0")
                    bldg_mask_path = os.path.join(tile_dir, "bldg_mask.tif")
                    bldg_mask_ras.save(bldg_mask_path)
                    del bldg_mask_ras, cleaned_01

                    if _is_raster_all_nodata(bldg_mask_path):
                        messages.addMessage("  0 contiguous building pixels after noise filter.")
                        continue

                    tile_raw_fc = os.path.join(work_gdb, f"tile_raw_{t_idx:04d}")
                    arcpy.conversion.RasterToPolygon(
                        in_raster=bldg_mask_path,
                        out_polygon_features=tile_raw_fc,
                        simplify="NO_SIMPLIFY",
                        raster_field="Value",
                        create_multipart_features="SINGLE_OUTER_PART",
                    )

                    if tile_aoi_proj is not None:
                        tile_clip_fc = os.path.join(work_gdb, f"tile_clip_{t_idx:04d}")
                        arcpy.analysis.Clip(tile_raw_fc, tile_aoi_proj, tile_clip_fc)
                        tile_raw_fc = tile_clip_fc

                    if tile_sr.name != sr.name:
                        tile_reproj_fc = os.path.join(work_gdb, f"tile_reproj_{t_idx:04d}")
                        arcpy.management.Project(tile_raw_fc, tile_reproj_fc, sr)
                        tile_raw_fc = tile_reproj_fc

                    tile_poly_cnt = int(arcpy.management.GetCount(tile_raw_fc)[0])
                    if tile_poly_cnt == 0:
                        messages.addMessage("  0 raw polygons fell inside exact AOI for this tile.")
                        continue

                    tile_raw_fcs.append(tile_raw_fc)

                    # 3h. Save compact per-tile DSM & Ground DTM TIFFs (only a few MB each)
                    if compute_heights:
                        arcpy.env.snapRaster = bldg_cls_ras
                        tile_dsm = os.path.join(tile_rasters_dir, f"bldg_dsm_{t_idx:04d}.tif")
                        arcpy.conversion.LasDatasetToRaster(
                            in_las_dataset=bldg_las_lyr,
                            out_raster=tile_dsm,
                            value_field="ELEVATION",
                            interpolation_type="BINNING AVERAGE NONE",
                            data_type="FLOAT",
                            sampling_type="CELLSIZE",
                            sampling_value=cell_size,
                        )
                        if tile_sr.name != sr.name:
                            tile_dsm_p = os.path.join(tile_rasters_dir, f"bldg_dsm_p_{t_idx:04d}.tif")
                            arcpy.management.ProjectRaster(tile_dsm, tile_dsm_p, sr, "BILINEAR")
                            tile_dsm = tile_dsm_p
                        bldg_dsm_tiles.append(tile_dsm)

                        if has_class2:
                            gnd_las_lyr = f"gnd_c2_lyr_{t_idx}"
                            arcpy.management.MakeLasDatasetLayer(
                                in_las_dataset=work_lasd,
                                out_layer=gnd_las_lyr,
                                class_code=[2],
                            )
                            tile_layers.append(gnd_las_lyr)

                            dtm_cell = (
                                cell_size * 2.0
                                if tile_sr.type == "Geographic"
                                else max(cell_size * 2.0, 1.0 / (float(getattr(tile_sr, "metersPerUnit", 1.0) or 1.0)))
                            )
                            arcpy.env.snapRaster = None
                            tile_dtm = os.path.join(tile_rasters_dir, f"ground_dtm_{t_idx:04d}.tif")
                            arcpy.conversion.LasDatasetToRaster(
                                in_las_dataset=gnd_las_lyr,
                                out_raster=tile_dtm,
                                value_field="ELEVATION",
                                interpolation_type="BINNING AVERAGE LINEAR",
                                data_type="FLOAT",
                                sampling_type="CELLSIZE",
                                sampling_value=dtm_cell,
                            )
                            if tile_sr.name != sr.name:
                                tile_dtm_p = os.path.join(tile_rasters_dir, f"ground_dtm_p_{t_idx:04d}.tif")
                                arcpy.management.ProjectRaster(tile_dtm, tile_dtm_p, sr, "BILINEAR")
                                tile_dtm = tile_dtm_p
                            ground_dtm_tiles.append(tile_dtm)

                    dt_tile = time.time() - t_tile_start
                    tiles_completed_times.append(dt_tile)
                    avg_t = sum(tiles_completed_times) / len(tiles_completed_times)
                    eta_min = (avg_t * (total_tiles - t_idx)) / 60.0
                    eta_msg = f" | Est. remaining: {eta_min:.1f} min" if t_idx < total_tiles else ""
                    messages.addMessage(
                        f"  Tile {t_idx}/{total_tiles} extracted {tile_poly_cnt:,} raw polygon(s) in {dt_tile:.1f}s.{eta_msg}"
                    )

                finally:
                    for tlyr in tile_layers:
                        try:
                            if arcpy.Exists(tlyr):
                                arcpy.management.Delete(tlyr)
                        except Exception:
                            pass
                    arcpy.env.snapRaster = None
                    if not keep_intermediates:
                        shutil.rmtree(tile_dir, ignore_errors=True)

            # --------------------------------------------------------------
            # 4. Seam-free Merge & Dissolve across tiles, Area Filter & Hole Fill
            # --------------------------------------------------------------
            arcpy.SetProgressorPosition(3)
            arcpy.env.extent = aoi_buf_extent if aoi_buf_extent is not None else None

            if sr is None:
                raise arcpy.ExecuteError(
                    "No valid LiDAR tiles overlapped your Area of Interest."
                )

            min_area_sqm = _parse_area_to_sqm(min_area_str, meters_per_unit)
            fill_holes_sqm = _parse_area_to_sqm(fill_holes_str, meters_per_unit)

            if not tile_raw_fcs:
                messages.addWarningMessage(
                    "No Class 6 (Building) footprints were found across the processed tile(s). "
                    "Creating empty output feature classes."
                )
                self._create_empty_output(out_footprints, sr, compute_heights, parameters, work_gdb)
                return

            arcpy.SetProgressorLabel("Merging tiles seamlessly and filtering polygons...")
            messages.addMessage(
                f"Step 4/7: Merging {len(tile_raw_fcs)} tile footprint layer(s) and filtering noise..."
            )

            if len(tile_raw_fcs) == 1:
                raw_poly_fc = tile_raw_fcs[0]
            else:
                merged_raw = os.path.join(work_gdb, "merged_raw_footprints")
                raw_poly_fc = os.path.join(work_gdb, "dissolved_raw_footprints")
                arcpy.management.Merge(tile_raw_fcs, merged_raw)
                # Dissolve fuses any buildings split across adjacent tile borders into single polygons
                arcpy.management.Dissolve(
                    in_features=merged_raw,
                    out_feature_class=raw_poly_fc,
                    multi_part="SINGLE_PART",
                )

            raw_count = int(arcpy.management.GetCount(raw_poly_fc)[0])
            kept_count = 0
            holes_filled_polys = 0

            with arcpy.da.UpdateCursor(raw_poly_fc, ["SHAPE@"]) as cur:
                for (geom,) in cur:
                    if geom is None or geom.area <= 0:
                        cur.deleteRow()
                        continue
                    area_sqm = geom.getArea(area_method, "SQUAREMETERS")
                    if area_sqm < min_area_sqm:
                        cur.deleteRow()
                        continue
                    if fill_holes_sqm > 0:
                        cleaned_geom = _remove_small_holes_from_polygon(
                            geom, fill_holes_sqm, sr, area_method=area_method
                        )
                        if cleaned_geom is not geom:
                            cur.updateRow((cleaned_geom,))
                            holes_filled_polys += 1
                    kept_count += 1

            messages.addMessage(
                f"  Raw polygons: {raw_count:,} -> Kept after >= {min_area_sqm:.1f} sq m filter: {kept_count:,}"
                + (
                    f" (filled small roof holes in {holes_filled_polys:,} polygon(s))"
                    if holes_filled_polys
                    else ""
                )
            )

            if kept_count == 0:
                messages.addWarningMessage(
                    f"No building footprints met the minimum area threshold ({min_area_str}). "
                    "Creating an empty output feature class."
                )
                self._create_empty_output(out_footprints, sr, compute_heights, parameters, work_gdb)
                return

            # --------------------------------------------------------------
            # 7. Regularize Building Footprints (3D Analyst)
            #    Automatically splits circular structures (silos/tanks) when enabled
            # --------------------------------------------------------------
            arcpy.SetProgressorPosition(4)
            reg_fc = os.path.join(work_gdb, "regularized_footprints")

            # Tag each candidate polygon as CIRCLE or POLYGON prior to regularization
            existing_raw_fields = {f.name.upper() for f in arcpy.ListFields(raw_poly_fc)}
            if "SHAPE_TYPE" not in existing_raw_fields:
                arcpy.management.AddField(raw_poly_fc, "Shape_Type", "TEXT", field_length=12)

            circle_count = 0
            poly_count = 0
            with arcpy.da.UpdateCursor(raw_poly_fc, ["Shape_Type", "SHAPE@"]) as cur:
                for row in cur:
                    if do_regularize and detect_circles and reg_method != "CIRCLE" and _is_circular_building(row[1]):
                        row[0] = "CIRCLE"
                        circle_count += 1
                    else:
                        row[0] = "CIRCLE" if (do_regularize and reg_method == "CIRCLE") else "POLYGON"
                        poly_count += 1
                    cur.updateRow(row)

            if do_regularize:
                densification = min(cell_size, reg_tolerance)
                t_reg = time.time()
                arcpy.SetProgressorLabel("Regularizing building footprints...")

                if detect_circles and circle_count > 0 and poly_count > 0 and reg_method != "CIRCLE":
                    messages.addMessage(
                        f"Step 5/7: Regularizing {poly_count:,} rectangular/polygonal footprint(s) ({reg_method}) "
                        f"and {circle_count:,} circular structure(s) (CIRCLE) "
                        f"(tolerance={reg_tolerance}, densification={densification})..."
                    )
                    rect_in = os.path.join(work_gdb, "cand_rect")
                    circ_in = os.path.join(work_gdb, "cand_circ")
                    rect_out = os.path.join(work_gdb, "reg_rect")
                    circ_out = os.path.join(work_gdb, "reg_circ")

                    arcpy.analysis.Select(raw_poly_fc, rect_in, "Shape_Type = 'POLYGON'")
                    arcpy.analysis.Select(raw_poly_fc, circ_in, "Shape_Type = 'CIRCLE'")

                    arcpy.ddd.RegularizeBuildingFootprint(
                        in_features=rect_in,
                        out_feature_class=rect_out,
                        method=reg_method,
                        tolerance=reg_tolerance,
                        densification=densification,
                        precision=0.25,
                        diagonal_penalty=1.5,
                    )
                    arcpy.ddd.RegularizeBuildingFootprint(
                        in_features=circ_in,
                        out_feature_class=circ_out,
                        method="CIRCLE",
                        tolerance=reg_tolerance,
                        densification=densification,
                    )
                    arcpy.management.Merge([rect_out, circ_out], reg_fc)
                else:
                    eff_method = "CIRCLE" if (detect_circles and circle_count > 0 and poly_count == 0) else reg_method
                    messages.addMessage(
                        f"Step 5/7: Regularizing {kept_count:,} footprints "
                        f"(method={eff_method}, tolerance={reg_tolerance}, densification={densification})..."
                    )
                    reg_kwargs = dict(
                        in_features=raw_poly_fc,
                        out_feature_class=reg_fc,
                        method=eff_method,
                        tolerance=reg_tolerance,
                        densification=densification,
                    )
                    if eff_method != "CIRCLE":
                        reg_kwargs["precision"] = 0.25
                        reg_kwargs["diagonal_penalty"] = 1.5
                    arcpy.ddd.RegularizeBuildingFootprint(**reg_kwargs)

                arcpy.management.RepairGeometry(reg_fc, delete_null="DELETE_NULL")

                reg_field_names = {f.name.upper() for f in arcpy.ListFields(reg_fc)}
                if "STATUS" in reg_field_names:
                    ok_cnt = 0
                    fallback_cnt = 0
                    with arcpy.da.SearchCursor(reg_fc, ["STATUS"]) as scur:
                        for (st,) in scur:
                            if st == 0:
                                ok_cnt += 1
                            else:
                                fallback_cnt += 1
                    messages.addMessage(
                        f"  Regularization complete in {time.time() - t_reg:.1f}s "
                        f"({ok_cnt:,} regularized, {fallback_cnt:,} retained original shape)."
                    )
                else:
                    messages.addMessage(f"  Regularization complete in {time.time() - t_reg:.1f}s.")
            else:
                messages.addMessage("Step 5/7: Regularization disabled — keeping raster-derived polygons.")
                arcpy.management.CopyFeatures(raw_poly_fc, reg_fc)

            # --------------------------------------------------------------
            # 8. Attribute Geometry, Spectral Vegetation Filter, Contextual Filter, & Heights
            # --------------------------------------------------------------
            arcpy.SetProgressorPosition(5)
            _ensure_output_schema(reg_fc, include_heights=compute_heights)

            with arcpy.da.UpdateCursor(
                reg_fc, ["BLDG_ID", "Area_SqM", "Perim_M", "Source_Las", "SHAPE@"]
            ) as cur:
                bldg_id = 0
                for row in cur:
                    geom = row[4]
                    if geom is None or geom.area <= 0:
                        cur.deleteRow()
                        continue
                    bldg_id += 1
                    row[0] = bldg_id
                    row[1] = round(geom.getArea(area_method, "SQUAREMETERS"), 2)
                    row[2] = round(geom.getLength(area_method, "METERS"), 2)
                    row[3] = source_label
                    cur.updateRow(row)

            # --- Upgrade 1: Spectral Vegetation Filter (Auto Open Imagery or Local Ortho) ---
            if veg_filter_mode != "NONE" and int(arcpy.management.GetCount(reg_fc)[0]) > 0:
                messages.addMessage(
                    f"Step 6a: Applying spectral vegetation filter (mode={veg_filter_mode}, max_veg={max_veg_frac:.2f})..."
                )
                arcpy.SetProgressorLabel("Applying spectral vegetation filter...")
                imagery_for_veg = None
                fc_extent = arcpy.Describe(reg_fc).extent

                if veg_filter_mode == "LOCAL_IMAGERY":
                    if local_imagery and arcpy.Exists(local_imagery):
                        imagery_for_veg = local_imagery
                    else:
                        messages.addWarningMessage(
                            f"  Local imagery not found ({local_imagery}); skipping spectral vegetation filter."
                        )
                elif veg_filter_mode == "AUTO_OPEN_IMAGERY":
                    target_res_m = cell_size * meters_per_unit if sr.type != "Geographic" else 0.5
                    imagery_for_veg, _ = _download_open_imagery(
                        extent=fc_extent,
                        sr=sr,
                        work_root=work_root,
                        target_res_m=target_res_m,
                        messages=messages,
                    )
                    if not imagery_for_veg:
                        messages.addWarningMessage(
                            "  Auto-download of open imagery unavailable (offline/firewall); "
                            "continuing without spectral vegetation filter."
                        )

                if imagery_for_veg:
                    veg_mask_tif = _compute_vegetation_mask(
                        imagery_path=imagery_for_veg,
                        work_root=work_root,
                        sr=sr,
                        extent=fc_extent,
                        messages=messages,
                    )
                    if veg_mask_tif:
                        arcpy.env.snapRaster = veg_mask_tif
                        arcpy.env.cellSize = veg_mask_tif
                        veg_tbl = os.path.join(work_gdb, "veg_zonal_stats")
                        arcpy.sa.ZonalStatisticsAsTable(
                            in_zone_data=reg_fc,
                            zone_field="BLDG_ID",
                            in_value_raster=veg_mask_tif,
                            out_table=veg_tbl,
                            ignore_nodata="DATA",
                            statistics_type="MEAN",
                        )
                        veg_map = {}
                        with arcpy.da.SearchCursor(veg_tbl, ["BLDG_ID", "MEAN"]) as scur:
                            for bid, vmean in scur:
                                if vmean is not None and not math.isnan(vmean):
                                    veg_map[bid] = round(float(vmean), 2)

                        veg_removed = 0
                        with arcpy.da.UpdateCursor(reg_fc, ["BLDG_ID", "Veg_Frac"]) as ucur:
                            for row in ucur:
                                vfrac = veg_map.get(row[0])
                                if vfrac is not None:
                                    row[1] = vfrac
                                    if vfrac > max_veg_frac:
                                        ucur.deleteRow()
                                        veg_removed += 1
                                        continue
                                ucur.updateRow(row)

                        messages.addMessage(
                            f"  Spectral vegetation filter removed {veg_removed:,} tree false-positive polygon(s) "
                            f"(Veg_Frac > {max_veg_frac:.2f})."
                        )

            # --- Upgrade 2: Bridge & Overpass Network Filter (BC MoTI / DRA / Rail WFS + User Roads) ---
            auto_dra_roads = None
            if enable_bridge_filter and int(arcpy.management.GetCount(reg_fc)[0]) > 0:
                messages.addMessage(
                    "Step 6b: Filtering bridges & overpasses (BC MoTI / DRA / Rail WFS + road traversal)..."
                )
                arcpy.SetProgressorLabel("Filtering bridges and overpasses...")
                _, auto_dra_roads = _filter_bridge_polygons_network(
                    fc_path=reg_fc,
                    sr=sr,
                    meters_per_unit=meters_per_unit,
                    user_roads_fc=in_roads,
                    work_gdb=work_gdb,
                    messages=messages,
                )

            # --- Upgrade 3: Contextual Rural Isolation Filter ---
            if enable_context_filter and int(arcpy.management.GetCount(reg_fc)[0]) > 0:
                ctx_small_sqm = _parse_area_to_sqm(ctx_small_area_str, meters_per_unit)
                ctx_max_dist_m = _parse_linear_to_meters(ctx_max_dist_str, meters_per_unit)
                if ctx_small_sqm > 0 and ctx_max_dist_m > 0:
                    eff_roads = in_roads or auto_dra_roads
                    messages.addMessage(
                        f"Step 6c: Applying rural contextual isolation filter "
                        f"(< {ctx_small_sqm:.1f} sq m and > {ctx_max_dist_m:.0f} m from larger building/road)..."
                    )
                    arcpy.SetProgressorLabel("Filtering isolated deep-timber polygons...")
                    iso_removed = _filter_isolated_small_buildings(
                        fc_path=reg_fc,
                        small_area_sqm=ctx_small_sqm,
                        max_dist_m=ctx_max_dist_m,
                        roads_fc=eff_roads,
                        sr=sr,
                        meters_per_unit=meters_per_unit,
                        work_gdb=work_gdb,
                        messages=messages,
                    )
                    messages.addMessage(
                        f"  Contextual isolation filter removed {iso_removed:,} isolated small polygon(s)."
                    )

            # Re-number BLDG_ID sequentially (1..N) after spectral, bridge & contextual filtering
            with arcpy.da.UpdateCursor(reg_fc, ["BLDG_ID"]) as cur:
                bldg_id = 0
                for row in cur:
                    bldg_id += 1
                    row[0] = bldg_id
                    cur.updateRow(row)

            final_count = int(arcpy.management.GetCount(reg_fc)[0])
            if final_count == 0:
                messages.addWarningMessage(
                    "All candidate footprints were removed by vegetation/bridge/contextual filters. "
                    "Creating empty outputs. Try adjusting filter settings."
                )
                self._create_empty_output(out_footprints, sr, compute_heights, parameters, work_gdb)
                return

            ground_dtm = None
            if compute_heights and bldg_dsm_tiles and final_count > 0:
                messages.addMessage(
                    "Step 6d: Computing roof elevations and building heights above bare-earth ground..."
                )
                arcpy.SetProgressorLabel("Computing building heights and roof elevations...")

                roof_stats = {}
                ground_stats = {}

                if len(bldg_dsm_tiles) == 1:
                    bldg_dsm = bldg_dsm_tiles[0]
                else:
                    arcpy.env.extent = None
                    arcpy.env.snapRaster = None
                    arcpy.env.cellSize = None
                    bldg_dsm = os.path.join(work_root, "bldg_dsm_mosaic.tif")
                    arcpy.management.MosaicToNewRaster(
                        input_rasters=bldg_dsm_tiles,
                        output_location=work_root,
                        raster_dataset_name_with_extension="bldg_dsm_mosaic.tif",
                        coordinate_system_for_the_raster=sr,
                        pixel_type="32_BIT_FLOAT",
                        cellsize=cell_size,
                        number_of_bands=1,
                        mosaic_method="MAXIMUM",
                    )

                arcpy.env.snapRaster = bldg_dsm
                arcpy.env.cellSize = cell_size

                roof_tbl = os.path.join(work_gdb, "roof_zonal_stats")
                arcpy.sa.ZonalStatisticsAsTable(
                    in_zone_data=reg_fc,
                    zone_field="BLDG_ID",
                    in_value_raster=bldg_dsm,
                    out_table=roof_tbl,
                    ignore_nodata="DATA",
                    statistics_type="MIN_MAX_MEAN",
                )
                with arcpy.da.SearchCursor(roof_tbl, ["BLDG_ID", "MIN", "MAX", "MEAN"]) as scur:
                    for bid, zmin, zmax, zmean in scur:
                        roof_stats[bid] = (zmin, zmax, zmean)

                if any_class2 and ground_dtm_tiles:
                    dtm_cell = (
                        cell_size * 2.0
                        if sr.type == "Geographic"
                        else max(cell_size * 2.0, 1.0 / meters_per_unit)
                    )
                    if len(ground_dtm_tiles) == 1:
                        ground_dtm = ground_dtm_tiles[0]
                    else:
                        arcpy.env.extent = None
                        arcpy.env.snapRaster = None
                        arcpy.env.cellSize = None
                        ground_dtm = os.path.join(work_root, "ground_dtm_mosaic.tif")
                        arcpy.management.MosaicToNewRaster(
                            input_rasters=ground_dtm_tiles,
                            output_location=work_root,
                            raster_dataset_name_with_extension="ground_dtm_mosaic.tif",
                            coordinate_system_for_the_raster=sr,
                            pixel_type="32_BIT_FLOAT",
                            cellsize=dtm_cell,
                            number_of_bands=1,
                            mosaic_method="MEAN",
                        )

                    arcpy.env.snapRaster = ground_dtm
                    arcpy.env.cellSize = dtm_cell
                    gnd_tbl = os.path.join(work_gdb, "ground_zonal_stats")
                    arcpy.sa.ZonalStatisticsAsTable(
                        in_zone_data=reg_fc,
                        zone_field="BLDG_ID",
                        in_value_raster=ground_dtm,
                        out_table=gnd_tbl,
                        ignore_nodata="DATA",
                        statistics_type="MEAN",
                    )
                    with arcpy.da.SearchCursor(gnd_tbl, ["BLDG_ID", "MEAN"]) as scur:
                        for bid, gmean in scur:
                            ground_stats[bid] = gmean
                else:
                    messages.addWarningMessage(
                        "No Class 2 (Ground) points available — Roof elevation fields populated, "
                        "but Ground_Z / Bldg_Ht / Mean_Ht will be null."
                    )

                ht_fields = [
                    "BLDG_ID",
                    "Ground_Z",
                    "Roof_MinZ",
                    "Roof_MaxZ",
                    "Roof_MeanZ",
                    "Bldg_Ht",
                    "Mean_Ht",
                ]
                with arcpy.da.UpdateCursor(reg_fc, ht_fields) as ucur:
                    for row in ucur:
                        bid = row[0]
                        g_z = ground_stats.get(bid)
                        r_vals = roof_stats.get(bid)
                        if g_z is not None and not math.isnan(g_z):
                            row[1] = round(g_z, 2)
                        if r_vals is not None:
                            r_min, r_max, r_mean = r_vals
                            if r_min is not None and not math.isnan(r_min):
                                row[2] = round(r_min, 2)
                            if r_max is not None and not math.isnan(r_max):
                                row[3] = round(r_max, 2)
                            if r_mean is not None and not math.isnan(r_mean):
                                row[4] = round(r_mean, 2)
                            if g_z is not None and not math.isnan(g_z):
                                if r_max is not None and not math.isnan(r_max):
                                    row[5] = round(max(0.0, r_max - g_z), 2)
                                if r_mean is not None and not math.isnan(r_mean):
                                    row[6] = round(max(0.0, r_mean - g_z), 2)
                        ucur.updateRow(row)

                # Offline pure-LiDAR abutment-ramp check for unmapped private bridges
                if enable_bridge_filter and ground_dtm:
                    abut_removed = _filter_bridge_polygons_abutment(
                        fc_path=reg_fc,
                        ground_dtm_path=ground_dtm,
                        sr=sr,
                        meters_per_unit=meters_per_unit,
                        work_gdb=work_gdb,
                        messages=messages,
                    )
                    if abut_removed > 0:
                        with arcpy.da.UpdateCursor(reg_fc, ["BLDG_ID"]) as cur:
                            bldg_id = 0
                            for row in cur:
                                bldg_id += 1
                                row[0] = bldg_id
                                cur.updateRow(row)
                        final_count = int(arcpy.management.GetCount(reg_fc)[0])
                        if final_count == 0:
                            messages.addWarningMessage(
                                "All remaining footprints were removed by bridge abutment filter. Creating empty outputs."
                            )
                            self._create_empty_output(out_footprints, sr, compute_heights, parameters, work_gdb)
                            return
            else:
                messages.addMessage("Step 6/7: Skipping height/elevation attribution.")

            # --------------------------------------------------------------
            # 9. Export final polygon feature class, _points feature class, and .kml
            # --------------------------------------------------------------
            arcpy.SetProgressorPosition(6)
            arcpy.SetProgressorLabel("Writing output footprints, points, and KML...")

            out_points, out_kml = _resolve_derived_paths(out_footprints)
            messages.addMessage(
                f"Step 7/7: Writing {final_count:,} building footprints to {out_footprints}..."
            )

            keep_fields = {
                "BLDG_ID",
                "Area_SqM",
                "Perim_M",
                "Shape_Type",
                "Veg_Frac",
                "Ground_Z",
                "Roof_MinZ",
                "Roof_MaxZ",
                "Roof_MeanZ",
                "Bldg_Ht",
                "Mean_Ht",
                "Source_Las",
            }
            _delete_temp_fields(reg_fc, keep_fields)

            arcpy.management.CopyFeatures(reg_fc, out_footprints)

            messages.addMessage(f"  Creating building points feature class: {out_points}")
            pt_count = _create_building_points(
                polygon_fc=out_footprints,
                out_points=out_points,
                sr=sr,
                include_heights=compute_heights,
            )

            messages.addMessage(f"  Exporting KML file: {out_kml}")
            doc_name = os.path.splitext(os.path.basename(out_footprints))[0]
            _export_buildings_kml(
                polygon_fc=out_footprints,
                points_fc=out_points,
                out_kml=out_kml,
                work_gdb=work_gdb,
                doc_name=doc_name,
            )

            parameters[IDX_OUT_POINTS].value = out_points
            parameters[IDX_OUT_KML].value = out_kml

            elapsed = time.time() - t_start
            messages.addMessage(
                f"Done! Extracted {final_count:,} building footprint polygon(s) and {pt_count:,} point(s) "
                f"in {elapsed:.1f}s."
            )
            messages.addMessage(f"  Polygons: {out_footprints}")
            messages.addMessage(f"  Points:   {out_points}")
            messages.addMessage(f"  KML:      {out_kml}")
            if keep_intermediates:
                messages.addMessage(f"Intermediate files kept at: {work_root}")

        finally:
            arcpy.ResetProgressor()

            for lyr in temp_layers:
                try:
                    if arcpy.Exists(lyr):
                        arcpy.management.Delete(lyr)
                except Exception:
                    pass

            arcpy.env.overwriteOutput = prev_overwrite
            arcpy.env.addOutputsToMap = prev_add_outputs
            arcpy.env.snapRaster = prev_snap
            arcpy.env.cellSize = prev_cellsize
            arcpy.env.extent = prev_extent
            arcpy.env.workspace = prev_workspace
            arcpy.env.scratchWorkspace = prev_scratch_ws
            arcpy.env.mask = prev_mask

            if work_root and not keep_intermediates:
                try:
                    shutil.rmtree(work_root, ignore_errors=True)
                except Exception:
                    pass

            if checked_out_3d:
                arcpy.CheckInExtension("3D")
            if checked_out_sa:
                arcpy.CheckInExtension("Spatial")

        return

    def postExecute(self, parameters):
        return

    def _create_empty_output(self, out_footprints, sr, compute_heights, parameters=None, work_gdb=None):
        """Create empty polygon, _points, and .kml outputs with the expected schema when zero buildings are found."""
        out_dir, out_name = os.path.split(out_footprints)
        if arcpy.Exists(out_footprints):
            arcpy.management.Delete(out_footprints)
        arcpy.management.CreateFeatureclass(
            out_path=out_dir,
            out_name=out_name,
            geometry_type="POLYGON",
            spatial_reference=sr,
        )
        _ensure_output_schema(out_footprints, include_heights=compute_heights)

        out_points, out_kml = _resolve_derived_paths(out_footprints)
        _create_building_points(
            polygon_fc=out_footprints,
            out_points=out_points,
            sr=sr,
            include_heights=compute_heights,
        )
        doc_name = os.path.splitext(os.path.basename(out_footprints))[0]
        _export_buildings_kml(
            polygon_fc=out_footprints,
            points_fc=out_points,
            out_kml=out_kml,
            work_gdb=work_gdb,
            doc_name=doc_name,
        )
        if parameters is not None:
            parameters[IDX_OUT_POINTS].value = out_points
            parameters[IDX_OUT_KML].value = out_kml
