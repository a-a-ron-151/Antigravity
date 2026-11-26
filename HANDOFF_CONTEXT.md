# Antigravity Workspace Handoff Context (PC → Mac)

**Updated:** 2026-11-26  
**GitHub Repository:** `https://github.com/a-a-ron-151/Antigravity.git` (`main` branch)  
**Original Workspace (Windows):** `w:\General_User_Data\amcmilla\antigravity`  

**How to use on Mac:** Clone the repo, open the folder in Antigravity on macOS, and start a new chat with:
> *"Read `@HANDOFF_CONTEXT.md` to get up to speed on all my projects."*

---

## Project 1: BC LiDAR Building Footprint Extraction Suite (`Lidar_building_footprints/`)

A complete, production-ready LiDAR (`.laz`/`.las`) → Building Footprint extraction suite tailored for British Columbia landscapes (BC LidarBC Open Data, GeoBC Orthophoto WMS, DataBC WFS).

### Components Built
1. **ArcGIS Pro Python Toolbox (`LidarBuildingFootprints.pyt`)** *(Windows + ArcGIS Pro 3D Analyst & Spatial Analyst)*
   - Tile-by-tile streaming download from BC LidarBC (`https://nrs.objectstore.gov.bc.ca/gdwuts/`) with immediate scratch cleanup (constant ~6–8 GB peak scratch; default `max_download_tiles = 64`, `0 = unlimited`).
   - Interactive AOI sketching (`GPFeatureRecordSetLayer` + `.lyrx` template), existing polygon layer + **Use Only Selected Features**, and `.kml`/`.kmz`/`.geojson`/`.shp` upload.
   - Auto-detects ASPRS Class 6 or resets `[3,4,5,12] -> 1` (preserving `2,7,9,10,11,17,18`) and runs `ClassifyLasGround` + `ClassifyLasBuilding` (`AGGRESSIVE`, `10 m²`, `2.0 m`), `LasPointStatsAsRaster` + 8-neighbor `MajorityFilter`, seam-free multi-tile dissolve, and shape-aware `CIRCLE` vs. `RIGHT_ANGLES` regularization.
   - Automatic **GeoBC Public Orthophoto WMS** (fallback: Esri World Imagery) spectral vegetation filter (`Veg_Frac`), **3-layer Bridge & Overpass filter** (ASPRS `10/11/17` + DataBC WFS MoTI Bridges / DRA Roads / Railway Tracks + offline DTM abutment-ramp check), and **Contextual Rural Isolation filter** (auto-reusing fetched BC DRA roads).
   - Outputs `<Name>` polygons, `<Name>_points` (guaranteed interior `labelPoint`, Feature Dataset CRS-safe), and `<Name>.kml` (WGS84 KML 2.2 in parent folder of `.gdb`).
   - Routes `arcpy.env.scratchWorkspace` to local temp folder (`work_root`) to prevent `Catalog.gdb` raster locks.
2. **Headless ArcPy CLI (`run_headless_arcpy.py` + `run_headless_arcpy.bat`)** *(Windows `propy.bat`)*
   - Synced with all `.pyt` parameters (`--fetch-lidarbc`, `--per-tile`, `--no-bridge-filter`, etc.).
3. **100% Open-Source Headless CLI (`extract_buildings_opensource.py` + `requirements_opensource.txt`)** *(Runs natively on macOS & Linux — zero Esri license!)*
   - Streams `.laz` natively in 2M-point chunks (`laspy[lazrs]`, zero `.las` decompression, ~1.5 GB peak disk, ~250–600 MB RAM).
   - Tile-by-tile LidarBC streaming + seam-free `unary_union` dissolve with area-weighted elevations.
   - Supports `--aoi` (`.gdb`, `.gpkg`, `.shp`, `.geojson`, `.kml`, `.kmz`) and `--bbox min_lon,min_lat,max_lon,max_lat`.
   - Upgraded high-recall/crisp-shape roof detection:
     - Tracks **last non-ground returns** (`return_number == number_of_returns`, ignoring overhanging tree branches) + **ground opacity** (`gnd_frac <= 0.15`).
     - Uses **true 2D directional planar curvature** (minimum second-derivative across 4 directions — `~0.00 m` on flat and 45° pitched roofs, gables, and eaves) + 1-cell roof-edge region growing.
     - **Architectural orthogonal regularizer**: 90°-folded length-weighted wall orientation histogram, crisp 4-corner rectangle snapping (`area/bbox >= 0.82`), and exact 90.0° H/V wall reconstruction with micro-jog collapse for L/T/U buildings + circular silo/tank detection.
     - **Automatic GeoBC WMS / Esri World Imagery spectral vegetation filter** (`GLI > 0.10`, `max_veg_fraction = 0.65`) with **solid-roof protection** (`area >= 20 m²`, `single_ratio >= 0.78`, `gnd_frac <= 0.06`) so new builds and green metal roofs aren't dropped.
     - **3-layer Bridge & Overpass filter** (ASPRS `10/11/17` + DataBC WFS MoTI/DRA/Rail + offline DTM abutment-ramp & water/void flanking) + **Contextual Rural Isolation filter**.
4. **BC Government Styled Documentation (`Lidar_building_footprints/docs/`)**
   - `BCGov_Lidar_Building_Footprints_Overview.html` & `.pdf` (5-page executive & user overview)
   - `BCGov_Lidar_Building_Footprints_Technical_Guide.html` & `.pdf` (9-page technical reference)
5. **Mobile Progressive Web App + Cloud Backend (`Lidar_building_footprints/mobile_app/`)**
   - **Live deployed URL on Modal:** `https://amac151--bc-lidar-buildings-web.modal.run/` (Modal account: **`amac151`**, Starter free tier = $30/month free credits, scales to zero).
   - **Frontend (`mobile_app/frontend/`):** Touch-friendly 1-finger Freehand & Tap-Corners AOI drawing over Esri Satellite / GeoBC Ortho WMS / OSM, GPS Locate Me, live job progress, colour-by-height roof popups, 1-tap `.kml` / `.gpkg` / `.geojson` downloads, PWA manifest & service worker.
   - **Backend (`mobile_app/backend/`):**
     - `modal_app.py`: Split lightweight `web_image` (fast ~1–2s wake-up) + 4-vCPU / 8-GB-RAM `worker_image`, `modal.Dict` (`bc-lidar-job-state`), `modal.Volume` (`bc-lidar-job-results`).
     - `api.py` + `Dockerfile`: Ready for Google Cloud Run, Oracle Cloud Always Free (Toronto/Montreal), or local testing.
6. **Live Province-Wide LidarBC Map Sheet Inventory (`LidarBC_20k_MapSheets.csv` & `LidarBC_5k_MapSheets.csv`)**
   - Crawled all **409,339 objects (77.52 TB)** across **65** 1:250k blocks and **240** year folders on `gdwuts` (0 unmatched files, including legacy 2015/2016 compact filenames):
     - **3,175** 1:20,000 map sheets (3,113 with pre-built 1 m DEMs; 1,130 GB total raw 1 m DEMs)
     - **40,273** 1:5,000 map sheets (39,950 with DEM coverage; 90% with DSM coverage)

---

## Project 2: BC 1m LiDAR Outdoor Recreation App (`outdoor_app_ideas/`)

Planning & regional-pack design for a mobile **Backcountry Camping, Overlanding, Bikepacking, Hiking & Canoe/Kayak River-Drop** app built on GeoBC's pre-built 1 m `dem/`, `dsm/`, and `chm/` GeoTIFFs (~165× smaller and >100× faster than raw `.laz` point clouds!).

### Files Built in `outdoor_app_ideas/`
- `README.md` — Technical architecture: MapLibre GL JS 3D terrain (Terrain-RGB tiles from 1 m `dem/`), bare-earth hillshade, 30°–45° avalanche & >50° cliff slope shading, `chm/` canopy height, **Freshwater Atlas river-drop gradient profiles** (with downstream monotonic smoothing for rapids/ledges & portage scouting), hiking profiles + GPX/KML export, and Modal free-tier hosting.
- `REGIONS.md` — Commercial & rollout pack plan dividing all **40,273** 1:5k and **3,175** 1:20k sheets into **8 BC Regions (`R1`–`R8`)** and **25 Sub-Regions** with water-boundary splits across `092f`, `092k`, and `092g` (Strait of Georgia / Johnstone Strait):
  - **Tier 1 - MVP (`R1` — Vancouver Island & Gulf Islands):** 2,840 5k sheets (2,798 DEM, 79% DSM), 256 20k sheets (240 DEM), **63.5 GB raw 1 m DEM** across 6 sub-regions (South Island & Gulf Islands, Cowichan & South West Coast, Mid-Island & West Coast, Nootka & Kyuquot, North Island & Discovery Islands, North Island & Cape Scott).
  - **Tier 2 - High Demand (`R2` South Coast / Sea-to-Sky, `R3` Thompson-Okanagan & Shuswap, `R4` Kootenays & Columbia Valley).**
  - **Tier 3/4 - Interior & Expedition (`R5` Cariboo-Chilcotin, `R6` Central Interior & Robson Valley, `R7` Northwest / Skeena / Haida Gwaii, `R8` Peace & Alaska Hwy).**
  - Feature badges (`terrain_tier`): `HD Terrain + Canopy` (DEM + DSM: campability, brush-in detection, Starlink/solar sky-view), `HD Terrain Only` (bare-earth hillshade, slope, flat spots, wetness), `Pointcloud Only`.
- `LidarBC_20k_MapSheets.csv` & `LidarBC_5k_MapSheets.csv` — Raw availability CSVs.
- `LidarBC_20k_MapSheets_regions.csv` & `LidarBC_5k_MapSheets_regions.csv` — Enriched CSVs with `region_id`, `region_name`, `sub_region`, `launch_tier`, and `terrain_tier`.

### Verified Free BC Open Data Endpoints (Anonymous, Zero API Keys)
- **BC LidarBC S3 Bucket:** `https://nrs.objectstore.gov.bc.ca/gdwuts/` (`pointcloud/`, `dem/`, `dsm/`, `chm/`)
- **GeoBC Public Orthophoto WMS:** `https://openmaps.gov.bc.ca/ecwp/ecw_wms.dll` (WMS 1.1.1, layer `IMAGES`, 3-band RGB)
- **DataBC Public WFS 2.0.0:** `https://openmaps.gov.bc.ca/geo/pub/ows`
  - `pub:WHSE_IMAGERY_AND_BASE_MAPS.MOT_ROAD_STRUCTURE_SP` (MoTI Bridges & Overpasses)
  - `pub:WHSE_BASEMAPPING.DRA_DGTL_ROAD_ATLAS_MPAR_SP` (Digital Road Atlas / FSRs)
  - `pub:WHSE_BASEMAPPING.GBA_RAILWAY_TRACKS_SP` (BC Railway Tracks)
  - `pub:WHSE_BASEMAPPING.FWA_STREAM_NETWORKS_SP` (Freshwater Atlas rivers/streams)

---

## Project 3: Medication Schedule Tracker App (`med_app/`)

- **Status:** Early planning / folder created (`med_app/.gitkeep`).
- **Goal:** Help the user's partner manage a complex medication schedule:
  - Flexible recurring/complex dose timing & reminders
  - What to take each medication with (food, empty stomach, water, food conflicts)
  - Possible side effects & drug-to-drug interaction checking
- **Prior discussion:** Evaluated Medisafe, Apple Health Medications, and MyTherapy; ready to design/build a custom lightweight mobile PWA medication tracker tailored to her routine.

---

## Project 4: DIY Thuma Classic Queen Bed Build Guide (`Thuma_Queen_Bed_Build_Guide.pdf`)

- **Status:** Completed PDF guide saved at workspace root (`1.28 MB`).
- **Details:** Step-by-step woodworking build guide recreating the Thuma Classic Queen Bed with 3D CAD drawings, dimension labels, and detailed joinery (including Process A2 & saw blade guidance).

---

## Workspace Reference File (`FMPDataCatalog_MasterTracker 2025.xlsx`)

- Included at workspace root (`0.14 MB`).

---

## Quick Mac Setup Commands

```bash
# 1. Clone your repository on Mac
git clone https://github.com/a-a-ron-151/Antigravity.git
cd Antigravity/Lidar_building_footprints

# 2. Create a Python virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 3. Connect Mac to existing Modal account (amac151) & deploy updates
pip install modal
modal setup
cd mobile_app/backend
modal deploy modal_app.py

# 4. (Optional) Install open-source LiDAR CLI dependencies to run locally on Mac
cd ../..
pip install -r requirements_opensource.txt
```
