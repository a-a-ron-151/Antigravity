# -*- coding: utf-8 -*-
"""
Open-Source Headless LiDAR Building Footprints CLI (No ArcGIS Pro Required)
===========================================================================
Streams .laz / .las files natively in chunks (no multi-GB decompression) and
extracts regularized building footprint polygons, guaranteed-interior building
points (<name>_points), and a self-contained WGS84 .kml file.

Supports:
  - Pre-classified ASPRS Class 6 (Building) point clouds (auto-detected)
  - Unclassified / ground-only point clouds (e.g. GeoBC LidarBC) via
    Height-Above-Ground (nDSM) + Single-Return Ratio + Planar Curvature
    roof detection
  - Optional AOI polygon clipping (.gdb layer, .gpkg, .shp, .geojson)
  - Outputs to File Geodatabase (.gdb via GDAL OpenFileGDB), GeoPackage (.gpkg),
    or Shapefile (.shp), plus <name>_points and <name>.kml

Examples:
  Single .laz with AOI from a File Geodatabase:
    python extract_buildings_opensource.py ^
      -i bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz ^
      -o Lidar_building_footprints.gdb\\Shawnigan_Buildings_OS ^
      --aoi Lidar_building_footprints.gdb\\TEST_AOI\\TEST_AOI_Shawnigan

  Single .laz to GeoPackage:
    python extract_buildings_opensource.py ^
      -i bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz ^
      -o out\\Shawnigan_Buildings.gpkg
"""

import argparse
import html
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import geopandas as gpd
import laspy
import numpy as np
from pyproj import CRS, Transformer
from rasterio.features import rasterize as raster_rasterize, shapes as raster_shapes
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from scipy import ndimage
from scipy.interpolate import LinearNDInterpolator
from shapely import affinity
from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon, box, shape
from shapely.ops import transform as shapely_transform, unary_union
from shapely.strtree import STRtree
from shapely.validation import make_valid


VALID_LIDAR_EXTENSIONS = (".laz", ".las")
MIN_CLASS_POINTS_THRESHOLD = 50
LIDARBC_BUCKET_URL = "https://nrs.objectstore.gov.bc.ca/gdwuts"
DATABC_WFS_URL = "https://openmaps.gov.bc.ca/geo/pub/ows"
DATABC_MOTI_BRIDGES_LAYER = "pub:WHSE_IMAGERY_AND_BASE_MAPS.MOT_ROAD_STRUCTURE_SP"
DATABC_DRA_ROADS_LAYER = "pub:WHSE_BASEMAPPING.DRA_DGTL_ROAD_ATLAS_MPAR_SP"
DATABC_RAIL_LAYER = "pub:WHSE_BASEMAPPING.GBA_RAILWAY_TRACKS_SP"
NTS_250K_LETTERS = [
    ["d", "c", "b", "a"],
    ["e", "f", "g", "h"],
    ["l", "k", "j", "i"],
    ["m", "n", "o", "p"],
]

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


# ---------------------------------------------------------------------------
# Path & vector I/O helpers
# ---------------------------------------------------------------------------
def _log(msg, level="INFO"):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}", flush=True)


def _discover_lidar_files(input_paths, recursive=False):
    discovered = []
    seen = set()

    def _add(fp):
        if os.path.splitext(fp)[1].lower() in VALID_LIDAR_EXTENSIONS and os.path.isfile(fp):
            norm = os.path.normcase(os.path.abspath(fp))
            if norm not in seen:
                seen.add(norm)
                discovered.append(os.path.abspath(fp))

    for p in input_paths:
        if os.path.isfile(p):
            _add(p)
        elif os.path.isdir(p):
            if recursive:
                for root, _, files in os.walk(p):
                    for fn in sorted(files):
                        _add(os.path.join(root, fn))
            else:
                for fn in sorted(os.listdir(p)):
                    _add(os.path.join(p, fn))
    return discovered


def _split_container_and_layer(path_str, explicit_layer=None):
    """
    Parse paths like:
      - 'C:\\data\\my.gdb\\FeatureDataset\\LayerName' -> ('C:\\data\\my.gdb', 'LayerName', 'OpenFileGDB')
      - 'C:\\data\\my.gdb\\LayerName'                -> ('C:\\data\\my.gdb', 'LayerName', 'OpenFileGDB')
      - 'C:\\data\\out.gpkg\\LayerName'              -> ('C:\\data\\out.gpkg', 'LayerName', 'GPKG')
      - 'C:\\data\\out.gpkg'                         -> ('C:\\data\\out.gpkg', 'out', 'GPKG')
      - 'C:\\data\\out.shp'                          -> ('C:\\data\\out.shp', 'out', 'ESRI Shapefile')
    """
    norm = os.path.abspath(path_str)
    parts = norm.split(os.sep)

    for idx, part in enumerate(parts):
        low = part.lower()
        if low.endswith(".gdb"):
            container = os.sep.join(parts[: idx + 1])
            remainder = parts[idx + 1 :]
            layer = explicit_layer or (remainder[-1] if remainder else "building_footprints")
            return container, layer, "OpenFileGDB"
        if low.endswith(".gpkg"):
            container = os.sep.join(parts[: idx + 1])
            remainder = parts[idx + 1 :]
            default_layer = os.path.splitext(part)[0]
            layer = explicit_layer or (remainder[-1] if remainder else default_layer)
            return container, layer, "GPKG"

    ext = os.path.splitext(norm)[1].lower()
    stem = os.path.splitext(os.path.basename(norm))[0]
    if ext == ".shp":
        return norm, explicit_layer or stem, "ESRI Shapefile"
    if ext in (".geojson", ".json"):
        return norm, explicit_layer or stem, "GeoJSON"

    # Default to GeoPackage if no recognized extension
    gpkg_path = norm if ext == ".gpkg" else f"{norm}.gpkg"
    return gpkg_path, explicit_layer or stem, "GPKG"


def _resolve_kml_path(container, layer_name, driver):
    """Place <layer_name>.kml in the directory containing the .gdb / .gpkg / .shp."""
    kml_dir = os.path.dirname(container)
    return os.path.join(kml_dir, f"{layer_name}.kml")


def _parse_kml_polygons(kml_or_kmz_path):
    """Parse all Polygon geometries directly from a .kml or .kmz file (WGS 84)."""
    if kml_or_kmz_path.lower().endswith(".kmz"):
        with zipfile.ZipFile(kml_or_kmz_path, "r") as zf:
            kml_names = [n for n in zf.namelist() if n.lower().endswith(".kml")]
            if not kml_names:
                raise ValueError(f"No .kml file found inside KMZ archive: {kml_or_kmz_path}")
            xml_bytes = zf.read(kml_names[0])
    else:
        with open(kml_or_kmz_path, "rb") as fh:
            xml_bytes = fh.read()

    root = ET.fromstring(xml_bytes)

    def _parse_coords(text):
        pts = []
        for token in (text or "").strip().split():
            parts = token.split(",")
            if len(parts) >= 2:
                pts.append((float(parts[0]), float(parts[1])))
        return pts

    polys = []
    for poly_el in root.iter():
        if not poly_el.tag.endswith("Polygon"):
            continue
        outer = None
        holes = []
        for child in poly_el:
            if child.tag.endswith("outerBoundaryIs"):
                for el in child.iter():
                    if el.tag.endswith("coordinates") and el.text:
                        outer = _parse_coords(el.text)
            elif child.tag.endswith("innerBoundaryIs"):
                for el in child.iter():
                    if el.tag.endswith("coordinates") and el.text:
                        pts = _parse_coords(el.text)
                        if len(pts) >= 3:
                            holes.append(pts)
        if outer and len(outer) >= 3:
            g = make_valid(Polygon(outer, holes))
            if not g.is_empty:
                polys.append(g)

    if not polys:
        raise ValueError(f"No valid Polygon geometries found in KML/KMZ: {kml_or_kmz_path}")
    return make_valid(unary_union(polys))


def _reproject_geom(geom, src_crs, dst_crs):
    if src_crs is None or dst_crs is None or src_crs == dst_crs:
        return geom
    tfm = Transformer.from_crs(src_crs, dst_crs, always_xy=True).transform
    return make_valid(shapely_transform(tfm, geom))


def _read_aoi_polygon(aoi_path, aoi_layer, bbox_str, target_crs):
    """Load an AOI polygon from --aoi (.gdb, .gpkg, .shp, .geojson, .kml, .kmz) and/or --bbox."""
    parts = []

    if aoi_path:
        ext = os.path.splitext(aoi_path)[1].lower()
        if ext in (".kml", ".kmz"):
            g_wgs = _parse_kml_polygons(aoi_path)
            parts.append(_reproject_geom(g_wgs, CRS.from_epsg(4326), target_crs))
        else:
            container, layer, driver = _split_container_and_layer(aoi_path, explicit_layer=aoi_layer)
            read_kwargs = {}
            if driver in ("OpenFileGDB", "GPKG"):
                read_kwargs["layer"] = layer
            gdf = gpd.read_file(container, **read_kwargs)
            if gdf.empty:
                raise ValueError(f"AOI layer contains no features: {aoi_path}")
            if gdf.crs is not None and target_crs is not None and gdf.crs != target_crs:
                gdf = gdf.to_crs(target_crs)
            parts.append(make_valid(unary_union(gdf.geometry)))

    if bbox_str:
        nums = [float(v.strip()) for v in bbox_str.split(",")]
        if len(nums) != 4:
            raise ValueError("--bbox must have 4 comma-separated WGS84 values: min_lon,min_lat,max_lon,max_lat")
        min_lon, min_lat, max_lon, max_lat = nums
        if min_lon >= max_lon or min_lat >= max_lat:
            raise ValueError("--bbox min values must be smaller than max values.")
        g_box = box(min_lon, min_lat, max_lon, max_lat)
        parts.append(_reproject_geom(g_box, CRS.from_epsg(4326), target_crs))

    if not parts:
        return None
    return make_valid(unary_union(parts))


def _extract_polygons(geom):
    """Flatten any Polygon, MultiPolygon, or GeometryCollection into a list of valid Polygons."""
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if hasattr(geom, "geoms"):
        out = []
        for sub in geom.geoms:
            out.extend(_extract_polygons(sub))
        return out
    return []


def _is_circular_building(geom):
    """Detect silos / water tanks using convex-hull compactness + solidity."""
    if geom is None or geom.is_empty or geom.area <= 0:
        return False
    hull = geom.convex_hull
    if hull.is_empty or hull.area <= 0 or hull.length <= 0:
        return False
    hull_compactness = (4.0 * math.pi * hull.area) / (hull.length ** 2)
    solidity = geom.area / hull.area
    return hull_compactness >= 0.90 and solidity >= 0.88


def _ombr_axes_shapely(poly):
    """
    Compute Oriented Minimum Bounding Rectangle axes for a Shapely Polygon.
    Returns (cx, cy, ux, uy, vx, vy, half_L, half_W) with half_L >= half_W > 0, or None.
    """
    try:
        mrr = poly.minimum_rotated_rectangle
        if not isinstance(mrr, Polygon) or mrr.is_empty:
            return None
        coords = list(mrr.exterior.coords)
        if len(coords) < 4:
            return None
        p0, p1, p2 = coords[0], coords[1], coords[2]
        e1x, e1y = p1[0] - p0[0], p1[1] - p0[1]
        e2x, e2y = p2[0] - p1[0], p2[1] - p1[1]
        l1 = math.hypot(e1x, e1y)
        l2 = math.hypot(e2x, e2y)
        if l1 <= 1e-6 or l2 <= 1e-6:
            return None
        c = mrr.centroid
        if l1 >= l2:
            return (c.x, c.y, e1x / l1, e1y / l1, e2x / l2, e2y / l2, 0.5 * l1, 0.5 * l2)
        return (c.x, c.y, e2x / l2, e2y / l2, -e1x / l1, -e1y / l1, 0.5 * l2, 0.5 * l1)
    except Exception:
        return None


def _is_offline_bridge_piece(poly, r_mean, dtm, water_or_void, minx, maxy, cell, nrows, ncols):
    """
    Pure-LiDAR offline bridge detector for elongated polygons (aspect >= 2.5,
    width <= 22 m, length >= 8 m) fully inside the tile grid:
      1. Abutment-ramp signature: BOTH short ends meet bare-earth DTM within 1.2 m
         while BOTH long sides drop >= 2.0 m below deck elevation.
      2. Over-water / void flanking signature: BOTH long sides are flanked by >= 35%
         Class 9 Water or LiDAR no-return void cells AND at least one short end
         is flush with ground (<= 1.2 m).
    """
    if r_mean is None or not math.isfinite(r_mean):
        return False
    ombr = _ombr_axes_shapely(poly)
    if not ombr:
        return False
    cx, cy, ux, uy, vx, vy, half_L, half_W = ombr
    length_m = 2.0 * half_L
    width_m = 2.0 * half_W
    if width_m <= 0.1 or length_m < 8.0 or width_m > 22.0 or (length_m / width_m) < 2.5:
        return False

    # Require 4.5 m margin inside the tile so tile edges don't fake abutment readings
    pad = 4.5
    gminx, gminy, gmaxx, gmaxy = poly.bounds
    maxx_grid = minx + ncols * cell
    miny_grid = maxy - nrows * cell
    if (
        gminx < minx + pad
        or gmaxx > maxx_grid - pad
        or gminy < miny_grid + pad
        or gmaxy > maxy - pad
    ):
        return False

    def _sample_dtm(px, py):
        c = int(math.floor((px - minx) / cell))
        r = int(math.floor((maxy - py) / cell))
        if 0 <= r < nrows and 0 <= c < ncols:
            v = float(dtm[r, c])
            return v if math.isfinite(v) else None
        return None

    def _sample_wv(px, py):
        c = int(math.floor((px - minx) / cell))
        r = int(math.floor((maxy - py) / cell))
        if 0 <= r < nrows and 0 <= c < ncols:
            return bool(water_or_void[r, c])
        return False

    end_a_vals = [
        v
        for extra in (2.5, 4.0)
        for v in [_sample_dtm(cx + (half_L + extra) * ux, cy + (half_L + extra) * uy)]
        if v is not None
    ]
    end_b_vals = [
        v
        for extra in (2.5, 4.0)
        for v in [_sample_dtm(cx - (half_L + extra) * ux, cy - (half_L + extra) * uy)]
        if v is not None
    ]
    side_l_vals = [
        v
        for along in (-0.25 * half_L, 0.0, 0.25 * half_L)
        for v in [
            _sample_dtm(
                cx + along * ux + (half_W + 2.5) * vx,
                cy + along * uy + (half_W + 2.5) * vy,
            )
        ]
        if v is not None
    ]
    side_r_vals = [
        v
        for along in (-0.25 * half_L, 0.0, 0.25 * half_L)
        for v in [
            _sample_dtm(
                cx + along * ux - (half_W + 2.5) * vx,
                cy + along * uy - (half_W + 2.5) * vy,
            )
        ]
        if v is not None
    ]

    if not (end_a_vals and end_b_vals and side_l_vals and side_r_vals):
        return False

    end_a_z = max(end_a_vals)
    end_b_z = max(end_b_vals)
    side_l_z = float(np.median(side_l_vals))
    side_r_z = float(np.median(side_r_vals))

    # Signature 1: Both short ends flush with road embankments + both long sides drop >= 2 m
    if (
        abs(r_mean - end_a_z) <= 1.2
        and abs(r_mean - end_b_z) <= 1.2
        and (r_mean - side_l_z) >= 2.0
        and (r_mean - side_r_z) >= 2.0
    ):
        return True

    # Signature 2: Both long flanks sit over Class 9 Water / LiDAR water-absorption voids
    one_end_flush = abs(r_mean - end_a_z) <= 1.2 or abs(r_mean - end_b_z) <= 1.2
    if one_end_flush:
        flank_l = [
            _sample_wv(
                cx + along * ux + (half_W + off) * vx,
                cy + along * uy + (half_W + off) * vy,
            )
            for along in (-0.5 * half_L, -0.25 * half_L, 0.0, 0.25 * half_L, 0.5 * half_L)
            for off in (1.5, 3.0, 4.5)
        ]
        flank_r = [
            _sample_wv(
                cx + along * ux - (half_W + off) * vx,
                cy + along * uy - (half_W + off) * vy,
            )
            for along in (-0.5 * half_L, -0.25 * half_L, 0.0, 0.25 * half_L, 0.5 * half_L)
            for off in (1.5, 3.0, 4.5)
        ]
        if (sum(flank_l) / len(flank_l)) >= 0.35 and (sum(flank_r) / len(flank_r)) >= 0.35:
            return True

    return False


def _fetch_databc_wfs_shapely(
    layer_name, min_lon, min_lat, max_lon, max_lat, target_crs, exclude_road_classes=None, max_features=12000
):
    """
    Query a public DataBC WFS 2.0.0 polyline layer on openmaps.gov.bc.ca
    and return a list of Shapely geometries projected into `target_crs`.
    Fails gracefully with [] if offline.
    """
    page_size = 2000
    start_idx = 0
    excl = {c.lower() for c in (exclude_road_classes or ())}
    raw_geoms = []

    while len(raw_geoms) < max_features:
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
            req = urllib.request.Request(url, headers={"User-Agent": "LidarBuildingFootprints-OS/1.0"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            if start_idx == 0:
                _log(f"  DataBC WFS query failed for {layer_name} ({exc}); continuing offline.", "WARN")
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
            gdict = feat.get("geometry")
            if not gdict:
                continue
            try:
                g = shape(gdict)
                if not g.is_empty:
                    raw_geoms.append(g)
            except Exception:
                continue

        if len(feats) < page_size:
            break
        start_idx += len(feats)

    if not raw_geoms:
        return []

    tfm = Transformer.from_crs(CRS.from_epsg(4326), target_crs, always_xy=True).transform
    return [shapely_transform(tfm, g) for g in raw_geoms]


def _filter_bridges_opensource(kept_items, primary_crs, user_road_geoms, use_bc_wfs=True):
    """
    Remove bridge & overpass false positives using:
      1. Official BC MoTI Road Structures (MOT_ROAD_STRUCTURE_SP) via DataBC WFS.
      2. Road / Rail centerline through-traversal (BC DRA + BC Rail + user --roads).
      3. Offline pure-LiDAR abutment-ramp & water/void flanking signature.
    Returns (filtered_items, auto_dra_geoms).
    """
    if not kept_items:
        return kept_items, []

    all_bounds = [it["geom"].bounds for it in kept_items]
    minx = min(b[0] for b in all_bounds)
    miny = min(b[1] for b in all_bounds)
    maxx = max(b[2] for b in all_bounds)
    maxy = max(b[3] for b in all_bounds)

    bbox_wgs = _reproject_geom(box(minx, miny, maxx, maxy), primary_crs, CRS.from_epsg(4326))
    pad_deg = 0.0025
    w_minx, w_miny, w_maxx, w_maxy = bbox_wgs.bounds
    w_minx -= pad_deg
    w_miny -= pad_deg
    w_maxx += pad_deg
    w_maxy += pad_deg
    in_bc = not (w_maxx < -140.0 or w_minx > -113.0 or w_maxy < 48.0 or w_miny > 60.5)

    moti_geoms = []
    dra_geoms = []
    rail_geoms = []

    if use_bc_wfs and in_bc:
        moti_geoms = _fetch_databc_wfs_shapely(
            DATABC_MOTI_BRIDGES_LAYER, w_minx, w_miny, w_maxx, w_maxy, primary_crs
        )
        dra_geoms = _fetch_databc_wfs_shapely(
            DATABC_DRA_ROADS_LAYER,
            w_minx,
            w_miny,
            w_maxx,
            w_maxy,
            primary_crs,
            exclude_road_classes=("driveway",),
        )
        rail_geoms = _fetch_databc_wfs_shapely(
            DATABC_RAIL_LAYER, w_minx, w_miny, w_maxx, w_maxy, primary_crs
        )
        _log(
            f"DataBC WFS loaded {len(moti_geoms):,} MoTI bridge(s), "
            f"{len(dra_geoms):,} DRA road(s), {len(rail_geoms):,} rail track(s)."
        )

    moti_tree = STRtree(moti_geoms) if moti_geoms else None
    trav_geoms = dra_geoms + rail_geoms + (user_road_geoms or [])
    trav_tree = STRtree(trav_geoms) if trav_geoms else None

    filtered = []
    moti_hits = 0
    trav_hits = 0
    offline_hits = 0

    for it in kept_items:
        poly = it["geom"]

        # Pass A: Direct MoTI bridge/overpass proximity (within 4 m)
        if moti_tree is not None:
            near_m = moti_tree.query(poly.buffer(4.0), predicate="intersects")
            if len(near_m) > 0:
                moti_hits += 1
                continue

        # Pass B: Road / Rail centerline through-traversal
        is_trav_bridge = False
        if trav_tree is not None:
            hit_idxs = trav_tree.query(poly, predicate="intersects")
            if len(hit_idxs) > 0:
                combined = unary_union([trav_geoms[int(idx)] for idx in hit_idxs])
                clipped = poly.intersection(combined)
                inside_len = float(clipped.length) if (clipped is not None and not clipped.is_empty) else 0.0
                if inside_len >= 2.5:
                    b_int = poly.exterior.intersection(combined)
                    if b_int.is_empty:
                        crossings = 0
                    elif b_int.geom_type == "Point":
                        crossings = 1
                    elif hasattr(b_int, "geoms"):
                        crossings = len(list(b_int.geoms))
                    else:
                        crossings = 2
                    ombr = _ombr_axes_shapely(poly)
                    short_side = (2.0 * ombr[7]) if ombr else math.sqrt(poly.area)
                    if crossings >= 2 or inside_len >= 0.55 * short_side:
                        is_trav_bridge = True
        if is_trav_bridge:
            trav_hits += 1
            continue

        # Pass C: Offline pure-LiDAR abutment-ramp / water-flanking signature
        if it.get("offline_bridge"):
            offline_hits += 1
            continue

        filtered.append(it)

    total_removed = moti_hits + trav_hits + offline_hits
    _log(
        f"Bridge filter removed {total_removed:,} bridge/overpass polygon(s) "
        f"({moti_hits:,} MoTI, {trav_hits:,} road/rail traversal, {offline_hits:,} offline abutment/water)."
    )
    return filtered, dra_geoms


# ---------------------------------------------------------------------------
# DTM interpolation & morphological cleanup
# ---------------------------------------------------------------------------
def _interpolate_dtm(dtm_raw, max_triangulation_pts=250_000):
    """
    Fill voids in a sparse bare-earth ground grid (e.g. under buildings) using
    Delaunay linear triangulation, with nearest-neighbor fill for convex-hull margins.
    """
    valid_mask = np.isfinite(dtm_raw)
    if not np.any(valid_mask):
        return dtm_raw

    if np.all(valid_mask):
        return dtm_raw

    rows, cols = np.where(valid_mask)
    vals = dtm_raw[rows, cols]

    # Subsample uniformly if the grid is huge so Delaunay triangulation stays fast
    if len(rows) > max_triangulation_pts:
        step = max(1, len(rows) // max_triangulation_pts)
        # Always retain ground cells directly bordering voids for crisp building foundations
        void_border = valid_mask & ndimage.binary_dilation(~valid_mask, iterations=2)
        b_rows, b_cols = np.where(void_border)
        s_rows, s_cols = rows[::step], cols[::step]
        use_rows = np.concatenate([b_rows, s_rows])
        use_cols = np.concatenate([b_cols, s_cols])
        use_vals = dtm_raw[use_rows, use_cols]
    else:
        use_rows, use_cols, use_vals = rows, cols, vals

    miss_rows, miss_cols = np.where(~valid_mask)
    interp = LinearNDInterpolator(
        np.column_stack((use_rows.astype(np.float64), use_cols.astype(np.float64))),
        use_vals.astype(np.float64),
    )
    filled = dtm_raw.copy()
    filled_vals = interp(miss_rows.astype(np.float64), miss_cols.astype(np.float64))
    filled[miss_rows, miss_cols] = filled_vals.astype(np.float32)

    # Fill any remaining NaNs outside the Delaunay convex hull via nearest valid cell
    still_nan = ~np.isfinite(filled)
    if np.any(still_nan):
        _, nearest_idx = ndimage.distance_transform_edt(still_nan, return_indices=True)
        filled[still_nan] = filled[nearest_idx[0][still_nan], nearest_idx[1][still_nan]]

    return filled


def _majority_filter_8(binary_mask):
    """8-neighbor half-majority filter matching ArcGIS MajorityFilter(EIGHT, HALF)."""
    kernel = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.int32)
    nbr_sum = ndimage.convolve(binary_mask.astype(np.int32), kernel, mode="constant", cval=0)
    # 1 stays 1 if >= 4 neighbors are 1; 0 becomes 1 if >= 5 neighbors are 1
    out = np.where(binary_mask, nbr_sum >= 4, nbr_sum >= 5)
    return out


# ---------------------------------------------------------------------------
# Polygon cleanup & orthogonal regularization
# ---------------------------------------------------------------------------
def _fill_small_holes(geom, min_hole_area_sqm):
    if min_hole_area_sqm <= 0 or geom.is_empty:
        return geom

    def _clean_poly(poly):
        kept_holes = [
            ring for ring in poly.interiors if Polygon(ring).area >= min_hole_area_sqm
        ]
        return Polygon(poly.exterior, kept_holes)

    if isinstance(geom, Polygon):
        return _clean_poly(geom)
    if isinstance(geom, MultiPolygon):
        return MultiPolygon([_clean_poly(p) for p in geom.geoms])
    return geom


def _dominant_angle_deg(poly):
    """
    Estimate dominant architectural wall orientation in degrees [0, 90) using an
    edge-length-weighted orientation histogram folded modulo 90 degrees.
    Works accurately on rectangular, L-shaped, T-shaped, and U-shaped roofs.
    """
    try:
        simp = poly.simplify(0.45, preserve_topology=True)
        if not isinstance(simp, Polygon) or simp.is_empty:
            simp = poly
        coords = list(simp.exterior.coords)
        if len(coords) >= 4:
            bins = np.zeros(180, dtype=np.float64)  # 0.5-deg resolution over [0, 90)
            seg_angles = []
            seg_weights = []
            for i in range(len(coords) - 1):
                dx = coords[i + 1][0] - coords[i][0]
                dy = coords[i + 1][1] - coords[i][1]
                slen = math.hypot(dx, dy)
                if slen < 0.5:
                    continue
                ang = math.degrees(math.atan2(dy, dx)) % 90.0
                b = int(round(ang * 2.0)) % 180
                bins[b] += slen
                seg_angles.append(ang)
                seg_weights.append(slen)

            if seg_weights and bins.sum() > 0:
                # Circular smooth over 5 bins (+/- 1 deg) to merge slight raster noise
                padded = np.concatenate([bins[-2:], bins, bins[:2]])
                smooth = np.convolve(padded, np.array([1.0, 2.0, 3.0, 2.0, 1.0]), mode="valid")
                peak_deg = float(np.argmax(smooth)) * 0.5

                # Circular weighted mean (4x angle for 90-deg symmetry) around peak
                sin_sum = 0.0
                cos_sum = 0.0
                for ang, w in zip(seg_angles, seg_weights):
                    diff = ((ang - peak_deg + 45.0) % 90.0) - 45.0
                    if abs(diff) <= 12.0:
                        rad4 = math.radians(ang * 4.0)
                        sin_sum += w * math.sin(rad4)
                        cos_sum += w * math.cos(rad4)
                if math.hypot(sin_sum, cos_sum) > 1e-6:
                    return (math.degrees(math.atan2(sin_sum, cos_sum)) / 4.0) % 90.0
    except Exception:
        pass

    mrr = poly.minimum_rotated_rectangle
    if not isinstance(mrr, Polygon):
        return 0.0
    coords = list(mrr.exterior.coords)
    if len(coords) < 4:
        return 0.0
    best_len = -1.0
    best_angle = 0.0
    for i in range(4):
        dx = coords[i + 1][0] - coords[i][0]
        dy = coords[i + 1][1] - coords[i][1]
        seg_len = math.hypot(dx, dy)
        if seg_len > best_len:
            best_len = seg_len
            best_angle = math.degrees(math.atan2(dy, dx)) % 90.0
    return best_angle


def _reconstruct_orthogonal_ring(coords, min_jog=1.2):
    """
    Reconstruct a strictly orthogonal (exact 90-degree corners) closed ring from
    a simplified axis-aligned polygon ring by decomposing edges into H/V walls,
    merging consecutive collinear runs, collapsing micro-jogs shorter than
    `min_jog`, and computing exact (x_v, y_h) intersections.
    """
    if len(coords) < 4:
        return None
    pts = list(coords[:-1])
    if len(pts) < 3:
        return None

    # 1. Classify each edge as strictly Horizontal ('H') or Vertical ('V')
    raw_edges = []
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) < 1e-6 and abs(dy) < 1e-6:
            continue
        if abs(dx) >= abs(dy):
            raw_edges.append(["H", 0.5 * (y1 + y2), abs(dx)])
        else:
            raw_edges.append(["V", 0.5 * (x1 + x2), abs(dy)])

    if len(raw_edges) < 4:
        return None

    def _merge_same_orient(edges):
        if not edges:
            return []
        merged = [list(edges[0])]
        for orient, pos, length in edges[1:]:
            if orient == merged[-1][0]:
                tot = merged[-1][2] + length
                if tot > 0:
                    merged[-1][1] = (merged[-1][1] * merged[-1][2] + pos * length) / tot
                    merged[-1][2] = tot
            else:
                merged.append([orient, pos, length])
        if len(merged) > 1 and merged[0][0] == merged[-1][0]:
            tot = merged[0][2] + merged[-1][2]
            if tot > 0:
                merged[0][1] = (merged[0][1] * merged[0][2] + merged[-1][1] * merged[-1][2]) / tot
                merged[0][2] = tot
            merged.pop()
        return merged

    walls = _merge_same_orient(raw_edges)

    # 2. Iteratively collapse tiny stair-step jogs (< min_jog) until crisp walls remain
    for _ in range(32):
        if len(walls) <= 4:
            break
        # Recompute actual wall lengths from adjacent perpendicular wall positions
        m = len(walls)
        for idx in range(m):
            prev_pos = walls[(idx - 1) % m][1]
            next_pos = walls[(idx + 1) % m][1]
            walls[idx][2] = abs(next_pos - prev_pos)

        shortest_idx = min(range(m), key=lambda k: walls[k][2])
        if walls[shortest_idx][2] >= min_jog:
            break

        # Remove the tiny jog and merge its two flanking parallel walls
        walls.pop(shortest_idx)
        walls = _merge_same_orient(walls)

    if len(walls) < 4 or len(walls) % 2 != 0:
        return None

    # 3. Reconstruct exact 90-degree corners from alternating H/V walls
    corners = []
    m = len(walls)
    for i in range(m):
        w1 = walls[i]
        w2 = walls[(i + 1) % m]
        if w1[0] == w2[0]:
            return None
        if w1[0] == "H":
            corners.append((w2[1], w1[1]))
        else:
            corners.append((w1[1], w2[1]))

    if len(corners) < 4:
        return None
    corners.append(corners[0])
    return corners


def _regularize_footprint(geom, tolerance=1.0):
    """
    Esri-grade architectural regularization:
      1. Finds the dominant roof wall angle via length-weighted 90-deg histogram.
      2. Snaps rectangular structures (area/bbox >= 0.82) to crisp 4-corner
         area-matched rectangles.
      3. Reconstructs complex L/T/U/multi-wing buildings with exact 90-degree
         orthogonal walls after mitred morphological cleanup and micro-jog collapse.
    """
    if geom.is_empty or tolerance <= 0:
        return geom

    def _reg_poly(poly):
        orig_area = poly.area
        if orig_area <= 0:
            return poly

        angle = _dominant_angle_deg(poly)
        origin = poly.centroid
        rot = affinity.rotate(poly, -angle, origin=origin, use_radians=False)

        # Clean 1-pixel raster spurs/notches using mitre-cornered morphological opening
        open_d = min(0.45, max(0.25, tolerance * 0.4))
        cleaned = rot.buffer(-open_d, join_style=2).buffer(open_d, join_style=2)
        if isinstance(cleaned, MultiPolygon):
            cleaned = max(cleaned.geoms, key=lambda g: g.area)
        if not isinstance(cleaned, Polygon) or cleaned.is_empty or cleaned.area < orig_area * 0.55:
            cleaned = rot

        # Fast path: rectangular houses / garages / barns / sheds -> exact 4-corner rectangle
        bminx, bminy, bmaxx, bmaxy = cleaned.bounds
        bw = bmaxx - bminx
        bh = bmaxy - bminy
        bbox_area = bw * bh
        if bbox_area > 0 and (cleaned.area / bbox_area) >= 0.82:
            # Uniformly inset slightly when 0.82..0.90 so area closely matches actual roof
            ratio = cleaned.area / bbox_area
            if ratio < 0.92:
                scale = math.sqrt(ratio)
                dx = 0.5 * bw * (1.0 - scale)
                dy = 0.5 * bh * (1.0 - scale)
                rect = box(bminx + dx, bminy + dy, bmaxx - dx, bmaxy - dy)
            else:
                rect = box(bminx, bminy, bmaxx, bmaxy)
            return affinity.rotate(rect, angle, origin=origin, use_radians=False)

        # Complex L / T / U / multi-wing buildings -> exact 90-deg H/V wall reconstruction
        simp = cleaned.simplify(max(0.4, tolerance * 0.55), preserve_topology=True)
        if not isinstance(simp, Polygon) or simp.is_empty:
            simp = cleaned

        min_jog = max(1.2, tolerance * 1.25)
        ext_ring = _reconstruct_orthogonal_ring(list(simp.exterior.coords), min_jog=min_jog)
        if ext_ring:
            hole_rings = []
            for r in simp.interiors:
                hr = _reconstruct_orthogonal_ring(list(r.coords), min_jog=min_jog)
                if hr and len(hr) >= 4:
                    hole_rings.append(hr)
            try:
                orth = make_valid(Polygon(ext_ring, hole_rings))
                if isinstance(orth, MultiPolygon):
                    orth = max(orth.geoms, key=lambda g: g.area)
                if (
                    isinstance(orth, Polygon)
                    and not orth.is_empty
                    and abs(orth.area - orig_area) / orig_area <= 0.28
                ):
                    return affinity.rotate(orth, angle, origin=origin, use_radians=False)
            except Exception:
                pass

        # Fallback: mitre-cleaned simplified polygon (never raw stair-stepped pixels)
        fb = cleaned.simplify(max(0.6, tolerance * 0.75), preserve_topology=True)
        if not isinstance(fb, Polygon) or fb.is_empty:
            fb = poly.simplify(tolerance * 0.75, preserve_topology=True)
            return fb
        return affinity.rotate(fb, angle, origin=origin, use_radians=False)

    if isinstance(geom, Polygon):
        return _reg_poly(geom)
    if isinstance(geom, MultiPolygon):
        parts = [_reg_poly(p) for p in geom.geoms if p.area > 0]
        return MultiPolygon(parts) if len(parts) > 1 else (parts[0] if parts else geom)
    return geom


def _filter_vegetation_open_imagery(kept_items, primary_crs, max_veg_frac=0.60):
    """
    Download free sub-meter RGB orthophotos in memory (GeoBC Public Orthophoto WMS
    inside BC, falling back to Esri World Imagery REST globally), compute the
    Green Leaf Index GLI = (2G - R - B) / (2G + R + B) > 0.08, populate `veg_frac`
    on each building, and drop tree-canopy false positives exceeding `max_veg_frac`.
    Fails gracefully if offline.
    """
    if not kept_items or max_veg_frac <= 0 or max_veg_frac >= 1.0:
        return kept_items

    crs_3857 = CRS.from_epsg(3857)
    crs_wgs = CRS.from_epsg(4326)
    tfm_to_3857 = Transformer.from_crs(primary_crs, crs_3857, always_xy=True).transform
    tfm_to_wgs = Transformer.from_crs(primary_crs, crs_wgs, always_xy=True).transform

    geoms_3857 = [shapely_transform(tfm_to_3857, it["geom"]) for it in kept_items]
    all_b = [g.bounds for g in geoms_3857]
    minx = min(b[0] for b in all_b) - 10.0
    miny = min(b[1] for b in all_b) - 10.0
    maxx = max(b[2] for b in all_b) + 10.0
    maxy = max(b[3] for b in all_b) + 10.0

    wgs_b = shapely_transform(tfm_to_wgs, box(
        min(it["geom"].bounds[0] for it in kept_items),
        min(it["geom"].bounds[1] for it in kept_items),
        max(it["geom"].bounds[2] for it in kept_items),
        max(it["geom"].bounds[3] for it in kept_items),
    )).bounds
    in_bc = not (wgs_b[2] < -140.0 or wgs_b[0] > -113.0 or wgs_b[3] < 48.0 or wgs_b[1] > 60.5)

    span_x = max(maxx - minx, 1.0)
    span_y = max(maxy - miny, 1.0)
    # Target ~0.6 m pixels capped at 3072 px per axis so download stays fast (~2-4s)
    res = max(0.6, span_x / 3072.0, span_y / 3072.0)
    total_w = max(64, int(math.ceil(span_x / res)))
    total_h = max(64, int(math.ceil(span_y / res)))
    nx = max(1, math.ceil(total_w / 1024))
    ny = max(1, math.ceil(total_h / 1024))
    tile_w = int(math.ceil(total_w / nx))
    tile_h = int(math.ceil(total_h / ny))
    full_w = tile_w * nx
    full_h = tile_h * ny
    px_x = span_x / full_w
    px_y = span_y / full_h

    sources = ["GEOBC", "ESRI"] if in_bc else ["ESRI"]
    veg_grid = None
    used_label = None

    for src in sources:
        try:
            grid = np.zeros((full_h, full_w), dtype=np.uint8)
            for iy in range(ny):
                for ix in range(nx):
                    tx0 = minx + ix * tile_w * px_x
                    tx1 = minx + (ix + 1) * tile_w * px_x
                    ty1 = maxy - iy * tile_h * px_y
                    ty0 = maxy - (iy + 1) * tile_h * px_y
                    if src == "GEOBC":
                        params = {
                            "SERVICE": "WMS",
                            "VERSION": "1.1.1",
                            "REQUEST": "GetMap",
                            "LAYERS": "IMAGES",
                            "STYLES": "",
                            "SRS": "EPSG:3857",
                            "BBOX": f"{tx0:.2f},{ty0:.2f},{tx1:.2f},{ty1:.2f}",
                            "WIDTH": str(tile_w),
                            "HEIGHT": str(tile_h),
                            "FORMAT": "image/jpeg",
                        }
                        url = f"https://openmaps.gov.bc.ca/ecwp/ecw_wms.dll?{urllib.parse.urlencode(params)}"
                    else:
                        params = {
                            "bbox": f"{tx0:.2f},{ty0:.2f},{tx1:.2f},{ty1:.2f}",
                            "bboxSR": "3857",
                            "imageSR": "3857",
                            "size": f"{tile_w},{tile_h}",
                            "format": "jpg",
                            "f": "image",
                        }
                        url = (
                            "https://services.arcgisonline.com/ArcGIS/rest/services/"
                            f"World_Imagery/MapServer/export?{urllib.parse.urlencode(params)}"
                        )

                    req = urllib.request.Request(url, headers={"User-Agent": "LidarBuildingFootprints-OS/1.0"})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        raw_bytes = resp.read()
                        if "image" not in ctype or len(raw_bytes) < 512:
                            raise ValueError(f"Non-image response ({ctype})")

                    with MemoryFile(raw_bytes) as mf:
                        with mf.open() as ds:
                            if ds.count < 3:
                                raise ValueError("Imagery has <3 bands")
                            r = ds.read(1).astype(np.float32)
                            g = ds.read(2).astype(np.float32)
                            b = ds.read(3).astype(np.float32)
                            denom = (2.0 * g) + r + b
                            gli = np.where(denom > 0, ((2.0 * g) - r - b) / np.maximum(denom, 1.0), 0.0)
                            tile_veg = (gli > 0.10).astype(np.uint8)
                            r0 = iy * tile_h
                            c0 = ix * tile_w
                            h_use = min(tile_veg.shape[0], full_h - r0)
                            w_use = min(tile_veg.shape[1], full_w - c0)
                            grid[r0 : r0 + h_use, c0 : c0 + w_use] = tile_veg[:h_use, :w_use]

            veg_grid = grid
            used_label = "GeoBC Public Orthophoto WMS" if src == "GEOBC" else "Esri World Imagery"
            break
        except Exception as exc:
            _log(f"  Open imagery fetch from {src} unavailable ({exc}); trying fallback...", "WARN")

    if veg_grid is None:
        _log("Spectral vegetation filter skipped (open imagery unavailable).", "WARN")
        return kept_items

    transform_3857 = from_origin(minx, maxy, px_x, px_y)
    shapes_with_id = [(g, idx) for idx, g in enumerate(geoms_3857, start=1)]
    id_grid = raster_rasterize(
        shapes_with_id,
        out_shape=(full_h, full_w),
        transform=transform_3857,
        fill=0,
        all_touched=True,
        dtype=np.int32,
    )

    n_items = len(kept_items)
    pix_counts = np.bincount(id_grid.ravel(), minlength=n_items + 1)
    veg_counts = np.bincount(id_grid.ravel(), weights=veg_grid.ravel(), minlength=n_items + 1)

    filtered = []
    veg_removed = 0
    protected_cnt = 0
    for idx, it in enumerate(kept_items, start=1):
        cnt = int(pix_counts[idx])
        if cnt > 0:
            vfrac = round(float(veg_counts[idx]) / cnt, 2)
            it["veg_frac"] = vfrac
            # Protect high-confidence solid LiDAR roofs (e.g. brand-new houses built after
            # the orthophoto date, or green metal / mossy roofs) from spectral false removal
            s_rat = it.get("single_ratio")
            g_frac = it.get("gnd_frac")
            solid_roof = (
                it.get("area", 0.0) >= 20.0
                and s_rat is not None
                and g_frac is not None
                and s_rat >= 0.78
                and g_frac <= 0.06
            )
            if vfrac > max_veg_frac:
                if solid_roof:
                    protected_cnt += 1
                else:
                    veg_removed += 1
                    continue
        else:
            it["veg_frac"] = None
        filtered.append(it)

    _log(
        f"Spectral vegetation filter ({used_label}, GLI > 0.10) removed {veg_removed:,} "
        f"tree false-positive polygon(s) (Veg_Frac > {max_veg_frac:.2f})"
        + (f", protected {protected_cnt:,} solid-roof building(s)." if protected_cnt else ".")
    )
    return filtered


# ---------------------------------------------------------------------------
# KML 2.2 export
# ---------------------------------------------------------------------------
def _format_kml_ring(coords):
    pts = list(coords)
    if len(pts) < 3:
        return ""
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    return " ".join(f"{c[0]:.7f},{c[1]:.7f},0" for c in pts)


def _build_kml_description(attrs):
    rows_html = []
    for k, v in attrs.items():
        if v is None or (isinstance(v, float) and math.isnan(v)) or v == "":
            continue
        rows_html.append(
            f"<tr><td><b>{html.escape(str(k))}</b></td><td>{html.escape(str(v))}</td></tr>"
        )
    return "<table border='1' cellpadding='3' cellspacing='0'>" + "".join(rows_html) + "</table>"


def _add_kml_extended_data(placemark_el, attrs):
    ext_el = ET.SubElement(placemark_el, "ExtendedData")
    for k, v in attrs.items():
        if v is None or (isinstance(v, float) and math.isnan(v)):
            continue
        data_el = ET.SubElement(ext_el, "Data", name=str(k))
        ET.SubElement(data_el, "value").text = str(v)


def _export_kml(poly_gdf, pt_gdf, out_kml, doc_name):
    wgs84 = CRS.from_epsg(4326)
    poly_wgs = poly_gdf.to_crs(wgs84) if not poly_gdf.empty else poly_gdf
    pt_wgs = pt_gdf.to_crs(wgs84) if not pt_gdf.empty else pt_gdf

    kml_el = ET.Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    doc_el = ET.SubElement(kml_el, "Document")
    ET.SubElement(doc_el, "name").text = doc_name

    poly_style = ET.SubElement(doc_el, "Style", id="buildingFootprintStyle")
    line_s = ET.SubElement(poly_style, "LineStyle")
    ET.SubElement(line_s, "color").text = "ff0055ff"
    ET.SubElement(line_s, "width").text = "1.5"
    fill_s = ET.SubElement(poly_style, "PolyStyle")
    ET.SubElement(fill_s, "color").text = "8000aaff"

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

    attr_cols = [c for c in poly_wgs.columns if c != "geometry"]

    # Folder 1: Building Footprint Polygons
    poly_folder = ET.SubElement(doc_el, "Folder")
    ET.SubElement(poly_folder, "name").text = "Building Footprints"

    for _, row in poly_wgs.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        attrs = {c: row[c] for c in attr_cols}
        bid = attrs.get("BLDG_ID", "")
        pm = ET.SubElement(poly_folder, "Placemark")
        ET.SubElement(pm, "name").text = f"Building {bid}" if bid != "" else "Building"
        ET.SubElement(pm, "styleUrl").text = "#buildingFootprintStyle"
        ET.SubElement(pm, "description").text = _build_kml_description(attrs)
        _add_kml_extended_data(pm, attrs)

        polys = list(geom.geoms) if isinstance(geom, MultiPolygon) else [geom]
        geom_parent = ET.SubElement(pm, "MultiGeometry") if len(polys) > 1 else pm
        for p in polys:
            if not isinstance(p, Polygon) or p.is_empty:
                continue
            outer_str = _format_kml_ring(p.exterior.coords)
            if not outer_str:
                continue
            poly_el = ET.SubElement(geom_parent, "Polygon")
            ET.SubElement(poly_el, "tessellate").text = "1"
            ET.SubElement(poly_el, "altitudeMode").text = "clampToGround"
            outer_lr = ET.SubElement(ET.SubElement(poly_el, "outerBoundaryIs"), "LinearRing")
            ET.SubElement(outer_lr, "coordinates").text = outer_str
            for hole in p.interiors:
                hole_str = _format_kml_ring(hole.coords)
                if hole_str:
                    inner_lr = ET.SubElement(
                        ET.SubElement(poly_el, "innerBoundaryIs"), "LinearRing"
                    )
                    ET.SubElement(inner_lr, "coordinates").text = hole_str

    # Folder 2: Building Points
    pt_folder = ET.SubElement(doc_el, "Folder")
    ET.SubElement(pt_folder, "name").text = "Building Points"

    for _, row in pt_wgs.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        attrs = {c: row[c] for c in attr_cols}
        bid = attrs.get("BLDG_ID", "")
        pm = ET.SubElement(pt_folder, "Placemark")
        ET.SubElement(pm, "name").text = f"Building {bid}" if bid != "" else "Building"
        ET.SubElement(pm, "styleUrl").text = "#buildingPointStyle"
        ET.SubElement(pm, "description").text = _build_kml_description(attrs)
        _add_kml_extended_data(pm, attrs)

        pt_el = ET.SubElement(pm, "Point")
        ET.SubElement(pt_el, "altitudeMode").text = "clampToGround"
        ET.SubElement(pt_el, "coordinates").text = f"{geom.x:.7f},{geom.y:.7f},0"

    kml_parent = os.path.dirname(out_kml)
    if kml_parent:
        os.makedirs(kml_parent, exist_ok=True)
    tree = ET.ElementTree(kml_el)
    if hasattr(ET, "indent"):
        ET.indent(tree, space="  ")
    tree.write(out_kml, encoding="utf-8", xml_declaration=True)


def _bcgs_tile_for_lonlat(lon, lat):
    col = int(math.floor((-lon - 48.0) / 8.0))
    row = int(math.floor((lat - 40.0) / 4.0))
    nts_1m = f"{col * 10 + row:03d}"

    blk_lon_max = -(48.0 + 8.0 * col)
    blk_lon_min = blk_lon_max - 8.0
    blk_lat_min = 40.0 + 4.0 * row

    r250 = max(0, min(3, int(math.floor(lat - blk_lat_min))))
    c250 = max(0, min(3, int(math.floor((lon - blk_lon_min) / 2.0))))
    nts_250k = f"{nts_1m}{NTS_250K_LETTERS[r250][c250]}"

    s250_lon_min = blk_lon_min + 2.0 * c250
    s250_lat_min = blk_lat_min + 1.0 * r250

    c20 = max(0, min(9, int(math.floor((lon - s250_lon_min) / 0.2))))
    r20 = max(0, min(9, int(math.floor((lat - s250_lat_min) / 0.1))))
    nts_20k = f"{nts_250k}{r20 * 10 + c20 + 1:03d}"

    s20_lon_min = s250_lon_min + 0.2 * c20
    s20_lat_min = s250_lat_min + 0.1 * r20

    col8 = max(0, min(7, int(math.floor((lon - s20_lon_min) / 0.025))))
    row8 = max(0, min(7, int(math.floor((lat - s20_lat_min) / 0.0125))))
    q_digits = [str(1 + ((col8 >> bit) & 1) + 2 * ((row8 >> bit) & 1)) for bit in (2, 1, 0)]
    tile_id = f"bc_{nts_20k}_{'_'.join(q_digits)}"
    t_lon0 = s20_lon_min + col8 * 0.025
    t_lat0 = s20_lat_min + row8 * 0.0125
    return nts_1m, nts_250k, nts_20k, tile_id, (t_lon0, t_lat0, t_lon0 + 0.025, t_lat0 + 0.0125)


def _s3_list_gdwuts(prefix, delimiter=None, timeout=30):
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
        req = urllib.request.Request(url, headers={"User-Agent": "LidarBuildingFootprints-OS/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            root = ET.fromstring(resp.read())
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
                objects.append((k_el.text, int(s_el.text) if (s_el is not None and s_el.text) else 0))
        trunc = root.find(f"{ns}IsTruncated")
        if trunc is not None and (trunc.text or "").lower() == "true":
            tok = root.find(f"{ns}NextContinuationToken")
            token = tok.text if tok is not None else None
            if not token:
                break
        else:
            break
    return common_prefixes, objects


def _discover_lidarbc_tiles(aoi_wgs, preferred_year, max_tiles):
    """Discover intersecting LidarBC .laz tiles WITHOUT downloading yet."""
    pad_deg = 0.0005
    min_lon, min_lat, max_lon, max_lat = aoi_wgs.bounds
    min_lon -= pad_deg
    min_lat -= pad_deg
    max_lon += pad_deg
    max_lat += pad_deg

    needed_by_250k = {}
    visited = set()
    step_lon, step_lat = 0.025, 0.0125
    cur_lon = math.floor(min_lon / step_lon) * step_lon + 0.5 * step_lon
    while cur_lon <= max_lon + step_lon * 0.5:
        cur_lat = math.floor(min_lat / step_lat) * step_lat + 0.5 * step_lat
        while cur_lat <= max_lat + step_lat * 0.5:
            nts_1m, nts_250k, nts_20k, tid, (t0x, t0y, t1x, t1y) = _bcgs_tile_for_lonlat(cur_lon, cur_lat)
            if tid not in visited:
                visited.add(tid)
                if box(t0x - pad_deg, t0y - pad_deg, t1x + pad_deg, t1y + pad_deg).intersects(aoi_wgs):
                    needed_by_250k.setdefault((nts_1m, nts_250k), {}).setdefault(nts_20k, set()).add(tid)
            cur_lat += step_lat
        cur_lon += step_lon

    total_needed = sum(len(tids) for sheets in needed_by_250k.values() for tids in sheets.values())
    _log(f"Searching LidarBC Open Data (nrs.objectstore.gov.bc.ca/gdwuts) for {total_needed} intersecting tile(s)...")

    matched = {}
    pref_yr = str(preferred_year).strip() if preferred_year else ""
    for (nts_1m, nts_250k), sheets_map in sorted(needed_by_250k.items()):
        yr_prefixes, _ = _s3_list_gdwuts(f"{nts_1m}/{nts_250k}/", delimiter="/")
        years = sorted(
            [
                yp.strip("/").split("/")[2]
                for yp in yr_prefixes
                if len(yp.strip("/").split("/")) >= 3 and re.match(r"^\d{4}$", yp.strip("/").split("/")[2])
            ],
            reverse=True,
        )
        if pref_yr:
            years = [y for y in years if y == pref_yr]
        for yr in years:
            for nts_20k, tids in sorted(sheets_map.items()):
                remaining = [tid for tid in tids if tid not in matched]
                if not remaining:
                    continue
                _, objs = _s3_list_gdwuts(f"{nts_1m}/{nts_250k}/{yr}/pointcloud/bc_{nts_20k}_")
                for key, sz in objs:
                    if not key.lower().endswith(".laz") or sz < 1024:
                        continue
                    fname = key.rsplit("/", 1)[-1].lower()
                    for tid in remaining:
                        if tid not in matched and fname.startswith(f"{tid}_"):
                            matched[tid] = (key, sz, yr)
                            break

    if not matched:
        raise FileNotFoundError("No LidarBC .laz tiles found on nrs.objectstore.gov.bc.ca/gdwuts for your AOI.")

    matched_list = sorted(matched.values(), key=lambda x: x[0])
    total_gb = sum(sz for _, sz, _ in matched_list) / (1024 ** 3)
    if max_tiles > 0 and len(matched_list) > max_tiles:
        raise ValueError(
            f"AOI intersects {len(matched_list)} LidarBC tiles ({total_gb:.2f} GB), "
            f"exceeding --max-download-tiles={max_tiles} (use 0 for unlimited)."
        )

    _log(
        f"Found {len(matched_list)} LidarBC tile(s) ({total_gb:.2f} GB) — "
        "streaming one tile at a time with immediate cleanup:"
    )
    for key, sz, yr in matched_list:
        _log(f"  [{yr}] {key.rsplit('/', 1)[-1]} ({sz / (1024*1024):.1f} MB)")
    return matched_list


def _download_single_lidarbc_tile(key, sz, dest_dir, idx, total):
    """Download a single LidarBC .laz file into `dest_dir` with retries."""
    os.makedirs(dest_dir, exist_ok=True)
    fname = key.rsplit("/", 1)[-1]
    dst = os.path.join(dest_dir, fname)
    url = f"{LIDARBC_BUCKET_URL}/{urllib.parse.quote(key, safe='/')}"
    _log(f"  Downloading ({idx}/{total}): {fname} ({sz / (1024*1024):.1f} MB)...")
    t0 = time.time()
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LidarBuildingFootprints-OS/1.0"})
            with urllib.request.urlopen(req, timeout=180) as resp, open(dst, "wb") as out_fh:
                shutil.copyfileobj(resp, out_fh, length=4 * 1024 * 1024)
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                _log(f"  Download interrupted ({exc}); retry {attempt + 2}/3...", "WARN")
    if last_err is not None:
        raise RuntimeError(f"Failed to download {fname}: {last_err}")
    dt = max(time.time() - t0, 0.1)
    _log(f"    Downloaded in {dt:.1f}s ({(os.path.getsize(dst) / (1024*1024)) / dt:.1f} MB/s).")
    return dst


def _process_single_tile_file(laz_path, aoi_wgs, primary_crs, args):
    """
    Stream a single .laz/.las file in chunks, build a tile-sized DTM & roof mask
    (low RAM), and return (tile_crs, list_of_raw_piece_dicts).
    Each piece dict holds {'geom', 'area', 'g_z', 'r_min', 'r_max', 'r_mean'} so
    buildings straddling tile seams can be dissolved with exact area-weighted stats.
    """
    with laspy.open(laz_path) as fh:
        hdr = fh.header
        minx, miny = float(hdr.mins[0]), float(hdr.mins[1])
        maxx, maxy = float(hdr.maxs[0]), float(hdr.maxs[1])
        tile_crs = CRS.from_epsg(args.epsg) if args.epsg else None
        if tile_crs is None:
            try:
                parsed = hdr.parse_crs()
                if parsed is not None:
                    tile_crs = CRS.from_user_input(parsed)
            except Exception:
                pass
        if tile_crs is None:
            tile_crs = primary_crs
        if tile_crs is None:
            raise ValueError(
                f"Could not detect CRS from {os.path.basename(laz_path)}. Supply --epsg (e.g. --epsg 3157)."
            )

    aoi_tile = _reproject_geom(aoi_wgs, CRS.from_epsg(4326), tile_crs) if aoi_wgs is not None else None
    if aoi_tile is not None:
        b_minx, b_miny, b_maxx, b_maxy = aoi_tile.buffer(25.0).bounds
        minx = max(minx, b_minx)
        miny = max(miny, b_miny)
        maxx = min(maxx, b_maxx)
        maxy = min(maxy, b_maxy)
        if minx >= maxx or miny >= maxy:
            return tile_crs, []

    cell = float(args.cell_size)
    ncols = int(math.ceil((maxx - minx) / cell))
    nrows = int(math.ceil((maxy - miny) / cell))
    if ncols <= 0 or nrows <= 0:
        return tile_crs, []
    transform = from_origin(minx, maxy, cell, cell)

    gnd_sum = np.zeros((nrows, ncols), dtype=np.float64)
    gnd_cnt = np.zeros((nrows, ncols), dtype=np.int32)
    all_zmin = np.full((nrows, ncols), np.inf, dtype=np.float32)
    water_mask = np.zeros((nrows, ncols), dtype=bool)

    cls6_cnt = np.zeros((nrows, ncols), dtype=np.int32)
    cls6_zmin = np.full((nrows, ncols), np.inf, dtype=np.float32)
    cls6_zmax = np.full((nrows, ncols), -np.inf, dtype=np.float32)
    cls6_zsum = np.zeros((nrows, ncols), dtype=np.float64)

    cand_cnt = np.zeros((nrows, ncols), dtype=np.int32)
    cand_single_cnt = np.zeros((nrows, ncols), dtype=np.int32)
    cand_zmin = np.full((nrows, ncols), np.inf, dtype=np.float32)
    cand_zmax = np.full((nrows, ncols), -np.inf, dtype=np.float32)
    cand_zsum = np.zeros((nrows, ncols), dtype=np.float64)

    # Last non-ground return statistics (ignores overhanging tree branches above solid roofs)
    last_cnt = np.zeros((nrows, ncols), dtype=np.int32)
    last_zmin = np.full((nrows, ncols), np.inf, dtype=np.float32)
    last_zmax = np.full((nrows, ncols), -np.inf, dtype=np.float32)
    last_zsum = np.zeros((nrows, ncols), dtype=np.float64)

    class_totals = np.zeros(256, dtype=np.int64)
    kept_pts = 0

    with laspy.open(laz_path) as fh:
        for chunk in fh.chunk_iterator(args.chunk_size):
            x = chunk.x
            y = chunk.y
            in_box = (x >= minx) & (x < maxx) & (y >= miny) & (y < maxy)
            if not np.any(in_box):
                continue

            x = np.asarray(x[in_box], dtype=np.float64)
            y = np.asarray(y[in_box], dtype=np.float64)
            z = np.asarray(chunk.z[in_box], dtype=np.float32)
            cls = np.asarray(chunk.classification[in_box], dtype=np.uint8)
            nret = np.asarray(chunk.number_of_returns[in_box], dtype=np.uint8)
            rnum = np.asarray(chunk.return_number[in_box], dtype=np.uint8)

            kept_pts += len(z)
            class_totals += np.bincount(cls, minlength=256)

            col = np.clip(((x - minx) / cell).astype(np.int32), 0, ncols - 1)
            row = np.clip(((maxy - y) / cell).astype(np.int32), 0, nrows - 1)

            non_noise = (cls != 7) & (cls != 18)
            if np.any(non_noise):
                np.minimum.at(all_zmin, (row[non_noise], col[non_noise]), z[non_noise])

            is_gnd = cls == 2
            if np.any(is_gnd):
                np.add.at(gnd_sum, (row[is_gnd], col[is_gnd]), z[is_gnd])
                np.add.at(gnd_cnt, (row[is_gnd], col[is_gnd]), 1)

            is_water = cls == 9
            if np.any(is_water):
                water_mask[row[is_water], col[is_water]] = True

            is_c6 = cls == 6
            if np.any(is_c6):
                r6, c6, z6 = row[is_c6], col[is_c6], z[is_c6]
                np.add.at(cls6_cnt, (r6, c6), 1)
                np.minimum.at(cls6_zmin, (r6, c6), z6)
                np.maximum.at(cls6_zmax, (r6, c6), z6)
                np.add.at(cls6_zsum, (r6, c6), z6)

            # Exclude Ground (2), Noise (7, 18), Water (9), Rail (10), Road Surface (11), Bridge Deck (17)
            is_cand = (
                (cls != 2)
                & (cls != 7)
                & (cls != 9)
                & (cls != 10)
                & (cls != 11)
                & (cls != 17)
                & (cls != 18)
            )
            if np.any(is_cand):
                rc, cc, zc = row[is_cand], col[is_cand], z[is_cand]
                np.add.at(cand_cnt, (rc, cc), 1)
                np.minimum.at(cand_zmin, (rc, cc), zc)
                np.maximum.at(cand_zmax, (rc, cc), zc)
                np.add.at(cand_zsum, (rc, cc), zc)
                is_single = nret[is_cand] == 1
                if np.any(is_single):
                    np.add.at(cand_single_cnt, (rc[is_single], cc[is_single]), 1)
                is_last = rnum[is_cand] == nret[is_cand]
                if np.any(is_last):
                    rl, cl, zl = rc[is_last], cc[is_last], zc[is_last]
                    np.add.at(last_cnt, (rl, cl), 1)
                    np.minimum.at(last_zmin, (rl, cl), zl)
                    np.maximum.at(last_zmax, (rl, cl), zl)
                    np.add.at(last_zsum, (rl, cl), zl)

    if kept_pts == 0:
        return tile_crs, []

    cls_summary = ", ".join(
        f"C{int(c)}={int(class_totals[c]):,}" for c in np.where(class_totals > 0)[0]
    )
    _log(f"  Streamed {kept_pts:,} pts ({ncols}x{nrows} grid) | {cls_summary}")

    # Bare-earth DTM
    has_gnd = int(class_totals[2]) >= MIN_CLASS_POINTS_THRESHOLD
    if has_gnd:
        dtm_raw = np.where(gnd_cnt > 0, gnd_sum / np.maximum(gnd_cnt, 1), np.nan).astype(np.float32)
        dtm = _interpolate_dtm(dtm_raw)
    else:
        valid_min = np.where(np.isfinite(all_zmin), all_zmin, np.nan)
        filled_min = _interpolate_dtm(valid_min)
        win_cells = max(5, int(round(15.0 / cell)))
        dtm = ndimage.grey_opening(filled_min, size=(win_cells, win_cells)).astype(np.float32)

    has_c6 = int(class_totals[6]) >= MIN_CLASS_POINTS_THRESHOLD
    use_class6 = (args.mode == "class6") or (args.mode == "auto" and has_c6)
    if args.mode == "class6" and not has_c6:
        _log("  Mode 'class6': <50 Class 6 points in tile — skipping.", "WARN")
        return tile_crs, []

    if use_class6:
        raw_mask = cls6_cnt > 0
        roof_zmin_grid = np.where(raw_mask, cls6_zmin, np.nan)
        roof_zmax_grid = np.where(raw_mask, cls6_zmax, np.nan)
        roof_zmean_grid = np.where(raw_mask, cls6_zsum / np.maximum(cls6_cnt, 1), np.nan)
        single_ratio = np.where(raw_mask, 1.0, 0.0).astype(np.float32)
        gnd_frac = np.zeros((nrows, ncols), dtype=np.float32)
    else:
        valid_cand = cand_cnt > 0
        valid_last = last_cnt > 0
        # Prefer last non-ground returns so overhanging tree branches above a roof are ignored
        last_zmean = np.where(
            valid_last,
            last_zsum / np.maximum(last_cnt, 1),
            np.where(valid_cand, cand_zsum / np.maximum(cand_cnt, 1), np.nan),
        ).astype(np.float32)
        hag = last_zmean - dtm
        single_ratio = np.where(valid_cand, cand_single_cnt / np.maximum(cand_cnt, 1), 0.0).astype(np.float32)
        last_ratio = np.where(valid_cand, last_cnt / np.maximum(cand_cnt, 1), 0.0).astype(np.float32)
        tot_cell_cnt = cand_cnt + gnd_cnt
        gnd_frac = np.where(tot_cell_cnt > 0, gnd_cnt / np.maximum(tot_cell_cnt, 1), 0.0).astype(np.float32)
        last_z_range = np.where(
            valid_last,
            last_zmax - last_zmin,
            np.where(valid_cand, cand_zmax - cand_zmin, np.inf),
        )

        # True 2D directional planar curvature (min second-derivative over W-E, N-S, NW-SE, NE-SW).
        # On ANY flat or steep 45-deg pitched roof slope, gable ridge, or eave, curvature is ~0.0 m!
        elev_mask = valid_cand & (hag >= args.min_height)
        z_roof = np.where(elev_mask, last_zmean, np.nan).astype(np.float32)
        zp = np.pad(z_roof, 1, mode="constant", constant_values=np.nan)
        zc = zp[1:-1, 1:-1]
        curv = np.full_like(zc, np.inf)
        for za, zb in (
            (zp[1:-1, :-2], zp[1:-1, 2:]),
            (zp[:-2, 1:-1], zp[2:, 1:-1]),
            (zp[:-2, :-2], zp[2:, 2:]),
            (zp[:-2, 2:], zp[2:, :-2]),
        ):
            both = np.isfinite(za) & np.isfinite(zb) & np.isfinite(zc)
            diff = np.where(both, np.abs(zc - 0.5 * (za + zb)), np.inf)
            curv = np.minimum(curv, diff)

        # Core solid-roof cells: opaque to ground (low gnd_frac) + mostly last/single returns + planar
        opaque_roof = (gnd_frac <= 0.15) & (
            (single_ratio >= args.single_return_ratio)
            | ((last_ratio >= 0.70) & (gnd_frac <= 0.08))
        )
        core_mask = (
            elev_mask
            & opaque_roof
            & (last_z_range <= args.max_cell_z_range)
            & (curv <= args.max_roughness)
        )
        # 1-cell edge recovery: grow core roof seeds out to crisp eaves/corners/dormers
        edge_eligible = elev_mask & (gnd_frac <= 0.25) & (last_ratio >= 0.50) & (last_z_range <= args.max_cell_z_range * 1.35)
        raw_mask = core_mask | (ndimage.binary_dilation(core_mask, structure=np.ones((3, 3), dtype=bool)) & edge_eligible)
        raw_mask = ndimage.binary_closing(raw_mask, structure=np.ones((3, 3), dtype=bool))

        roof_zmin_grid = np.where(valid_last, last_zmin, np.where(valid_cand, cand_zmin, np.nan))
        roof_zmax_grid = np.where(valid_last, last_zmax, np.where(valid_cand, cand_zmax, np.nan))
        roof_zmean_grid = last_zmean

    cleaned_mask = _majority_filter_8(raw_mask)
    if not np.any(cleaned_mask):
        return tile_crs, []

    water_or_void = water_mask | (~np.isfinite(all_zmin))

    pieces = []
    for geom_dict, val in raster_shapes(
        cleaned_mask.astype(np.uint8), mask=cleaned_mask, transform=transform
    ):
        if val != 1:
            continue
        g = make_valid(shape(geom_dict))
        if g.is_empty:
            continue
        if aoi_tile is not None:
            g = g.intersection(aoi_tile)
            if g.is_empty:
                continue
        sub_geoms = _extract_polygons(g)
        for poly in sub_geoms:
            if poly.is_empty or poly.area <= 0:
                continue
            gminx, gminy, gmaxx, gmaxy = poly.bounds
            c0 = max(0, int(math.floor((gminx - minx) / cell)))
            c1 = min(ncols, int(math.ceil((gmaxx - minx) / cell)))
            r0 = max(0, int(math.floor((maxy - gmaxy) / cell)))
            r1 = min(nrows, int(math.ceil((maxy - gminy) / cell)))

            g_z = r_min = r_max = r_mean = s_rat = g_fr = None
            if r1 > r0 and c1 > c0:
                sub_dtm = dtm[r0:r1, c0:c1]
                sub_rmin = roof_zmin_grid[r0:r1, c0:c1]
                sub_rmax = roof_zmax_grid[r0:r1, c0:c1]
                sub_rmean = roof_zmean_grid[r0:r1, c0:c1]
                sub_srat = single_ratio[r0:r1, c0:c1]
                sub_gfr = gnd_frac[r0:r1, c0:c1]
                sub_mask = cleaned_mask[r0:r1, c0:c1]

                if np.any(np.isfinite(sub_dtm)):
                    g_z = float(np.nanmean(sub_dtm))
                roof_sel = sub_mask & np.isfinite(sub_rmean)
                if np.any(roof_sel):
                    r_min = float(np.nanmin(sub_rmin[roof_sel]))
                    r_max = float(np.nanmax(sub_rmax[roof_sel]))
                    r_mean = float(np.nanmean(sub_rmean[roof_sel]))
                    s_rat = float(np.nanmean(sub_srat[roof_sel]))
                    g_fr = float(np.nanmean(sub_gfr[roof_sel]))

            offline_bridge = _is_offline_bridge_piece(
                poly=poly,
                r_mean=r_mean,
                dtm=dtm,
                water_or_void=water_or_void,
                minx=minx,
                maxy=maxy,
                cell=cell,
                nrows=nrows,
                ncols=ncols,
            )

            pieces.append(
                {
                    "geom": poly,
                    "area": float(poly.area),
                    "g_z": g_z,
                    "r_min": r_min,
                    "r_max": r_max,
                    "r_mean": r_mean,
                    "single_ratio": s_rat,
                    "gnd_frac": g_fr,
                    "offline_bridge": offline_bridge,
                }
            )

    return tile_crs, pieces


# ---------------------------------------------------------------------------
# Core streaming extraction pipeline (one tile at a time, constant disk & RAM)
# ---------------------------------------------------------------------------
def extract_buildings(args):
    t_start = time.time()

    aoi_wgs = None
    if args.aoi or args.bbox:
        aoi_wgs = _read_aoi_polygon(args.aoi, args.aoi_layer, args.bbox, CRS.from_epsg(4326))

    local_files = _discover_lidar_files(args.input, recursive=args.recursive) if args.input else []
    tile_jobs = [("LOCAL", fp, os.path.getsize(fp), None) for fp in local_files]

    if args.fetch_lidarbc:
        if aoi_wgs is None:
            raise ValueError("--aoi or --bbox is required when using --fetch-lidarbc.")
        remote_tiles = _discover_lidarbc_tiles(
            aoi_wgs=aoi_wgs,
            preferred_year=args.lidarbc_year,
            max_tiles=args.max_download_tiles,
        )
        for key, sz, yr in remote_tiles:
            tile_jobs.append(("LIDARBC", key, sz, yr))

    if not tile_jobs:
        raise FileNotFoundError(
            "No .laz or .las files found. Supply -i/--input or use --fetch-lidarbc with --aoi/--bbox."
        )

    total_tiles = len(tile_jobs)
    first_name = (
        os.path.basename(tile_jobs[0][1])
        if tile_jobs[0][0] == "LOCAL"
        else tile_jobs[0][1].rsplit("/", 1)[-1]
    )
    source_label = (
        first_name if total_tiles == 1 else f"{total_tiles} tiles ({first_name}, ...)"
    )[:120]

    primary_crs = CRS.from_epsg(args.epsg) if args.epsg else None
    all_pieces = []
    tile_times = []

    keep_dir = tempfile.mkdtemp(prefix="lidarbc_kept_") if args.keep_downloads else None

    for idx, (kind, ref, sz, yr) in enumerate(tile_jobs, start=1):
        t_tile = time.time()
        tname = os.path.basename(ref) if kind == "LOCAL" else ref.rsplit("/", 1)[-1]
        _log(f"--- Tile {idx}/{total_tiles}: {tname} ({sz / (1024*1024):.1f} MB) ---")

        tile_tmp = None
        try:
            if kind == "LIDARBC":
                dl_dir = keep_dir if keep_dir else tempfile.mkdtemp(prefix="lidarbc_tile_")
                if not keep_dir:
                    tile_tmp = dl_dir
                laz_path = _download_single_lidarbc_tile(ref, sz, dl_dir, idx, total_tiles)
            else:
                laz_path = ref

            tile_crs, pieces = _process_single_tile_file(laz_path, aoi_wgs, primary_crs, args)
            if primary_crs is None and tile_crs is not None:
                primary_crs = tile_crs
                _log(f"Primary CRS: {primary_crs.name}")

            if pieces:
                if tile_crs is not None and primary_crs is not None and tile_crs != primary_crs:
                    for pc in pieces:
                        pc["geom"] = _reproject_geom(pc["geom"], tile_crs, primary_crs)
                        pc["area"] = float(pc["geom"].area)
                all_pieces.extend(pieces)

            dt = time.time() - t_tile
            tile_times.append(dt)
            eta_min = (sum(tile_times) / len(tile_times)) * (total_tiles - idx) / 60.0
            eta_str = f" | Est. remaining: {eta_min:.1f} min" if idx < total_tiles else ""
            _log(f"  Tile {idx}/{total_tiles} yielded {len(pieces):,} raw piece(s) in {dt:.1f}s.{eta_str}")
        finally:
            if tile_tmp:
                shutil.rmtree(tile_tmp, ignore_errors=True)

    if keep_dir:
        _log(f"Downloaded LidarBC tiles kept at: {keep_dir}")

    if primary_crs is None:
        primary_crs = CRS.from_epsg(3157)

    # Seam-free dissolve of touching raw pieces across tile borders + area-weighted elevation merge
    merged_items = []
    if all_pieces:
        if total_tiles == 1:
            merged_items = all_pieces
        else:
            _log(f"Dissolving {len(all_pieces):,} raw polygon pieces seamlessly across tile borders...")
            union_geom = unary_union([pc["geom"] for pc in all_pieces])
            dissolved = _extract_polygons(union_geom)
            piece_tree = STRtree([pc["geom"] for pc in all_pieces])
            for poly in dissolved:
                if poly.is_empty or poly.area <= 0:
                    continue
                hit_idxs = piece_tree.query(poly, predicate="intersects")
                g_wsum = g_w = r_wsum = r_w = 0.0
                sr_wsum = sr_w = gf_wsum = gf_w = 0.0
                b_wsum = total_w = 0.0
                r_mins = []
                r_maxs = []
                for pi in hit_idxs:
                    pc = all_pieces[int(pi)]
                    w = pc["area"]
                    total_w += w
                    if pc.get("offline_bridge"):
                        b_wsum += w
                    if pc["g_z"] is not None:
                        g_wsum += pc["g_z"] * w
                        g_w += w
                    if pc["r_mean"] is not None:
                        r_wsum += pc["r_mean"] * w
                        r_w += w
                    if pc.get("single_ratio") is not None:
                        sr_wsum += pc["single_ratio"] * w
                        sr_w += w
                    if pc.get("gnd_frac") is not None:
                        gf_wsum += pc["gnd_frac"] * w
                        gf_w += w
                    if pc["r_min"] is not None:
                        r_mins.append(pc["r_min"])
                    if pc["r_max"] is not None:
                        r_maxs.append(pc["r_max"])
                merged_items.append(
                    {
                        "geom": poly,
                        "area": float(poly.area),
                        "g_z": (g_wsum / g_w) if g_w > 0 else None,
                        "r_min": min(r_mins) if r_mins else None,
                        "r_max": max(r_maxs) if r_maxs else None,
                        "r_mean": (r_wsum / r_w) if r_w > 0 else None,
                        "single_ratio": (sr_wsum / sr_w) if sr_w > 0 else None,
                        "gnd_frac": (gf_wsum / gf_w) if gf_w > 0 else None,
                        "offline_bridge": (total_w > 0 and (b_wsum / total_w) > 0.5),
                    }
                )

    # Area filter, hole filling, circular detection & regularization
    kept_items = []
    circle_cnt = 0
    for item in merged_items:
        g = item["geom"]
        if g.area < args.min_area:
            continue
        g = _fill_small_holes(g, args.fill_holes)
        shape_type = "POLYGON"
        if not args.no_regularize:
            if not args.no_detect_circles and _is_circular_building(g):
                radius = math.sqrt(g.area / math.pi)
                g = Point(g.centroid.x, g.centroid.y).buffer(radius, quad_segs=16)
                shape_type = "CIRCLE"
                circle_cnt += 1
            else:
                g = _regularize_footprint(g, tolerance=args.reg_tolerance)
        if not g.is_empty and g.area >= args.min_area:
            item["geom"] = g
            item["area"] = float(g.area)
            item["shape_type"] = shape_type
            kept_items.append(item)

    _log(
        f"Footprints after area/hole/regularization: {len(kept_items):,}"
        + (f" ({circle_cnt} circular structure(s))" if circle_cnt else "")
    )

    # Spectral vegetation filter (auto GeoBC Orthophoto WMS / Esri World Imagery GLI)
    if not args.no_veg_filter and kept_items:
        kept_items = _filter_vegetation_open_imagery(
            kept_items=kept_items,
            primary_crs=primary_crs,
            max_veg_frac=args.max_veg_fraction,
        )

    # Load user-supplied roads once (shared by bridge filter & contextual isolation filter)
    user_road_geoms = []
    if args.roads:
        r_container, r_layer, r_drv = _split_container_and_layer(args.roads)
        r_kw = {"layer": r_layer} if r_drv in ("OpenFileGDB", "GPKG") else {}
        r_gdf = gpd.read_file(r_container, **r_kw)
        if not r_gdf.empty:
            if r_gdf.crs is not None and r_gdf.crs != primary_crs:
                r_gdf = r_gdf.to_crs(primary_crs)
            user_road_geoms = [g for g in r_gdf.geometry if g is not None and not g.is_empty]

    # Bridge & overpass filter (BC MoTI / DRA / Rail WFS + road traversal + offline abutment/water check)
    auto_dra_geoms = []
    if not args.no_bridge_filter and kept_items:
        kept_items, auto_dra_geoms = _filter_bridges_opensource(
            kept_items=kept_items,
            primary_crs=primary_crs,
            user_road_geoms=user_road_geoms,
            use_bc_wfs=not args.no_bc_wfs,
        )

    # Contextual rural isolation filter (drop tiny polygons deep in timber)
    if not args.no_context_filter and kept_items:
        primary_geoms = [it["geom"] for it in kept_items if it["area"] >= args.context_small_area]
        road_geoms = user_road_geoms if user_road_geoms else auto_dra_geoms

        context_geoms = primary_geoms + road_geoms
        if context_geoms:
            ctx_tree = STRtree(context_geoms)
            filtered = []
            iso_removed = 0
            for it in kept_items:
                if it["area"] >= args.context_small_area:
                    filtered.append(it)
                    continue
                near = ctx_tree.query(it["geom"].buffer(args.context_max_dist), predicate="intersects")
                if len(near) > 0:
                    filtered.append(it)
                else:
                    iso_removed += 1
            kept_items = filtered
            _log(f"Contextual isolation filter removed {iso_removed:,} isolated small polygon(s).")

    # Build final GeoDataFrames
    records = []
    pt_records = []
    for bldg_id, it in enumerate(kept_items, start=1):
        geom = it["geom"]
        g_z = round(it["g_z"], 2) if it["g_z"] is not None else None
        r_min = round(it["r_min"], 2) if it["r_min"] is not None else None
        r_max = round(it["r_max"], 2) if it["r_max"] is not None else None
        r_mean = round(it["r_mean"], 2) if it["r_mean"] is not None else None
        b_ht = round(max(0.0, r_max - g_z), 2) if (r_max is not None and g_z is not None) else None
        m_ht = round(max(0.0, r_mean - g_z), 2) if (r_mean is not None and g_z is not None) else None

        attrs = {
            "BLDG_ID": bldg_id,
            "Area_SqM": round(float(geom.area), 2),
            "Perim_M": round(float(geom.length), 2),
            "Shape_Type": it.get("shape_type", "POLYGON"),
            "Veg_Frac": it.get("veg_frac"),
            "Ground_Z": g_z,
            "Roof_MinZ": r_min,
            "Roof_MaxZ": r_max,
            "Roof_MeanZ": r_mean,
            "Bldg_Ht": b_ht,
            "Mean_Ht": m_ht,
            "Source_Las": source_label,
        }
        records.append({**attrs, "geometry": geom})
        pt_records.append({**attrs, "geometry": geom.representative_point()})

    schema_cols = [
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
        "geometry",
    ]
    poly_gdf = (
        gpd.GeoDataFrame(records, crs=primary_crs)
        if records
        else gpd.GeoDataFrame(columns=schema_cols, geometry="geometry", crs=primary_crs)
    )
    pt_gdf = (
        gpd.GeoDataFrame(pt_records, crs=primary_crs)
        if pt_records
        else gpd.GeoDataFrame(columns=schema_cols, geometry="geometry", crs=primary_crs)
    )

    container, layer_name, driver = _split_container_and_layer(args.output)
    out_dir = os.path.dirname(container)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    points_layer = f"{layer_name}_points"
    out_kml = _resolve_kml_path(container, layer_name, driver)

    if driver in ("OpenFileGDB", "GPKG"):
        poly_gdf.to_file(container, layer=layer_name, driver=driver)
        pt_gdf.to_file(container, layer=points_layer, driver=driver)
        poly_desc = os.path.join(container, layer_name)
        pt_desc = os.path.join(container, points_layer)
    else:
        stem, ext = os.path.splitext(container)
        pt_path = f"{stem}_points{ext}"
        poly_gdf.to_file(container, driver=driver)
        pt_gdf.to_file(pt_path, driver=driver)
        poly_desc = container
        pt_desc = pt_path

    _export_kml(poly_gdf, pt_gdf, out_kml, doc_name=layer_name)

    elapsed = time.time() - t_start
    _log(f"Done! Extracted {len(poly_gdf):,} building footprint(s) in {elapsed:.1f}s.")
    _log(f"  Polygons: {poly_desc}")
    _log(f"  Points:   {pt_desc}")
    _log(f"  KML:      {out_kml}")


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Open-source headless LiDAR (.laz/.las) building footprint extractor (no ArcGIS Pro required).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-i",
        "--input",
        nargs="+",
        default=None,
        help="Input .laz/.las file(s) or folder(s) (optional if using --fetch-lidarbc with --aoi).",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        help=(
            "Output polygon path (.gdb\\layer, .gpkg, .gpkg\\layer, or .shp). "
            "Also writes <name>_points and <name>.kml."
        ),
    )
    parser.add_argument(
        "--aoi",
        default=None,
        help="Optional AOI polygon (.gdb\\layer, .gpkg, .shp, .geojson, .kml, .kmz).",
    )
    parser.add_argument("--aoi-layer", default=None, help="Optional explicit layer name inside an AOI .gdb/.gpkg.")
    parser.add_argument(
        "--bbox",
        default=None,
        help="Optional WGS84 bounding box AOI: min_lon,min_lat,max_lon,max_lat (e.g. -123.66,48.61,-123.62,48.63).",
    )
    parser.add_argument(
        "--fetch-lidarbc",
        action="store_true",
        help="Auto-download overlapping .laz tiles from BC LidarBC Open Data (nrs.objectstore.gov.bc.ca/gdwuts) one tile at a time.",
    )
    parser.add_argument(
        "--lidarbc-year",
        default=None,
        help="Optional 4-digit LidarBC year (default: newest available per tile).",
    )
    parser.add_argument(
        "--max-download-tiles",
        type=int,
        default=64,
        help="Safety cap on maximum LidarBC tiles to auto-download (0 = unlimited).",
    )
    parser.add_argument(
        "--keep-downloads",
        action="store_true",
        help="Keep downloaded LidarBC .laz files in temp folder instead of deleting after each tile.",
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "class6", "ndsm"],
        default="auto",
        help="Use existing ASPRS Class 6 if present ('auto'), require Class 6 ('class6'), or force nDSM roof detection ('ndsm').",
    )
    parser.add_argument("--cell-size", type=float, default=0.5, help="Raster grid cell size in CRS units (meters).")
    parser.add_argument("--min-area", type=float, default=10.0, help="Minimum building area (sq meters).")
    parser.add_argument("--min-height", type=float, default=2.0, help="Minimum roof height above ground (meters).")
    parser.add_argument("--fill-holes", type=float, default=10.0, help="Fill interior roof holes smaller than this area (sq meters).")
    parser.add_argument("--no-regularize", action="store_true", help="Disable orthogonal footprint regularization.")
    parser.add_argument("--reg-tolerance", type=float, default=1.0, help="Regularization tolerance (meters).")
    parser.add_argument("--no-detect-circles", action="store_true", help="Disable circular structure detection (silos/tanks).")
    parser.add_argument(
        "--no-veg-filter",
        action="store_true",
        help="Disable automatic GeoBC WMS / Esri World Imagery spectral vegetation filter.",
    )
    parser.add_argument(
        "--max-veg-fraction",
        type=float,
        default=0.65,
        help="Drop ambiguous candidate polygons whose spectral vegetation fraction (GLI > 0.10) exceeds this value (0-1).",
    )
    parser.add_argument(
        "--no-bridge-filter",
        action="store_true",
        help="Disable bridge/overpass filtering (BC MoTI / DRA / Rail WFS + road traversal + offline abutment/water check).",
    )
    parser.add_argument(
        "--no-bc-wfs",
        action="store_true",
        help="Skip online DataBC WFS queries for bridges/roads/rail (keeps Class 10/11/17 exclusion, local --roads, and offline abutment/water check).",
    )
    parser.add_argument("--no-context-filter", action="store_true", help="Disable contextual isolation filter for tiny polygons in timber.")
    parser.add_argument("--roads", default=None, help="Optional roads/access polyline layer (.gdb\\layer, .gpkg, .shp, .geojson).")
    parser.add_argument("--context-small-area", type=float, default=25.0, help="Small polygon area threshold (sq m) for isolation filter.")
    parser.add_argument("--context-max-dist", type=float, default=150.0, help="Max distance (m) from larger building/road for small structures.")
    parser.add_argument(
        "--single-return-ratio",
        type=float,
        default=0.38,
        help="(nDSM mode) Minimum fraction of single returns in a roof cell (0-1). Raise to reject more trees.",
    )
    parser.add_argument(
        "--max-cell-z-range",
        type=float,
        default=2.0,
        help="(nDSM mode) Maximum vertical spread (z_max - z_min) of last returns within a roof cell (meters).",
    )
    parser.add_argument(
        "--max-roughness",
        type=float,
        default=0.55,
        help="(nDSM mode) Maximum 3x3 directional planar curvature residual on roof cells (meters).",
    )
    parser.add_argument("--epsg", type=int, default=None, help="Override CRS EPSG code if missing from LAS header.")
    parser.add_argument("--recursive", action="store_true", help="Scan subfolders when input is a folder.")
    parser.add_argument("--chunk-size", type=int, default=2_000_000, help="Points streamed per chunk.")
    return parser


def main():
    args = build_arg_parser().parse_args()
    try:
        extract_buildings(args)
        return 0
    except Exception as exc:
        _log(f"Error: {exc}", "ERROR")
        return 1


if __name__ == "__main__":
    sys.exit(main())
