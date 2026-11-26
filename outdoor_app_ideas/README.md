# BC 3D LiDAR Outdoor Recreation App — Architecture & Data Inventory

Project folder for planning and prototyping a mobile-friendly **3D Terrain, Backcountry Hiking, and Canoe/Kayak River-Drop Planner** powered by free Province of British Columbia 1 m LiDAR DEMs and Open Data.

---

## Included BC LidarBC Availability Data (Live Crawl — 2026-11-26)

Generated from `https://nrs.objectstore.gov.bc.ca/gdwuts/` (**409,339 objects / 77.52 TB** across 65 1:250k blocks and 240 acquisition-year folders):

- **`LidarBC_20k_MapSheets.csv`** — **3,175** 1:20,000 BCGS map sheets with data (`has_dem`, `has_dsm`, `has_chm`, `has_pointcloud`, `years`, `latest_year`, file counts, GB sizes).
  - *Key insight:* Each 1:20,000 sheet (~165 km²) has a **single pre-built 1 m bare-earth `dem/` GeoTIFF** (~200–500 MB vs. ~75 GB of raw `.laz` point clouds — **~165× smaller** and >100× faster to process!).
- **`LidarBC_5k_MapSheets.csv`** — **40,273** 1:5,000 BCGS map sheets with point-cloud sub-tile coverage (`subtiles_2500_present` 1–4, `years`, `parent_20k_has_dem`, etc.).

---

## Core App Concept

### 1. Interactive 3D Terrain Viewer (Mobile PWA — MapLibre GL JS)
- Draw an AOI anywhere in BC (50–500+ km² watershed, park, or river corridor).
- Server fetches pre-built **1 m GeoBC `dem/` GeoTIFFs** (falling back to 30 m Copernicus DEM outside LidarBC coverage) and serves **Terrain-RGB tiles** for smooth 60 fps WebGL 3D terrain on iPhone/Android (pinch, rotate, tilt, vertical exaggeration `1×–2.5×`).
- Drapable overlays:
  - **Esri World Imagery** & **GeoBC Public Orthophoto WMS**
  - **1 m Bare-Earth Hillshade** (sees through dense coastal timber to expose cliffs, benches, and old logging grades)
  - **Slope-Angle Shading** (30°–45° avalanche terrain, >50° cliffs)
  - **1 m Canopy Height (`chm/`)** (spots alpine meadows, clearcuts, and open ridges vs. dense timber)

### 2. Canoe / Kayak River-Drop & Rapid Planner
- Tap **Put-In** and **Take-Out** → auto-snap downstream along BC's free **Freshwater Atlas (`WHSE_BASEMAPPING.FWA_STREAM_NETWORKS_SP`)** via DataBC WFS.
- Sample 1 m LiDAR DEM every 10–25 m downstream with **monotonic downstream smoothing** (`z[i] = min(z[i], z[i-1])`) to remove bridge decks and overhanging canyon/canopy spikes while preserving true water-surface elevation drops.
- Outputs:
  - Interactive **elevation drop chart** synced to the 3D map
  - **Colour-coded river segments by gradient (`m/km` & `ft/mi`)**: flatwater (`< 3 m/km`), Class II–III (`5–15 m/km`), steep Class IV–V gorges (`> 20 m/km`), and **sharp ledges / waterfalls** (`> 2 m` sudden drop)
  - **Portage scouting** using bare-earth hillshade + slope angle under the forest canopy

### 3. Backcountry Hiking & Route Planner
- Tap-to-draw hike route with live elevation profile: distance, cumulative elevation gain/loss, steepest grade %, estimated hiking time (Tobler's hiking function).
- **1-tap GPX / KML export** (import straight into Gaia GPS, Garmin, OnX, or Avenza).
- Free DataBC WFS context overlays: **BC Recreation Trails & Sites**, **BC Parks**, and **DRA Forest Service Roads** (trailhead access).

---

## Verified Free BC Open Data Endpoints (Zero API Keys)

| Dataset | Endpoint / Layer |
| :--- | :--- |
| **LidarBC 1 m DEM / DSM / CHM** | `https://nrs.objectstore.gov.bc.ca/gdwuts/<1m>/<250k>/<year>/dem/` (and `chm/`, `dsm/`) |
| **GeoBC Public Orthophoto WMS** | `https://openmaps.gov.bc.ca/ecwp/ecw_wms.dll` (WMS 1.1.1, `LAYERS=IMAGES`) |
| **BC Freshwater Atlas Rivers** | `https://openmaps.gov.bc.ca/geo/pub/ows` — `pub:WHSE_BASEMAPPING.FWA_STREAM_NETWORKS_SP` |
| **BC Digital Road Atlas (FSRs)** | `https://openmaps.gov.bc.ca/geo/pub/ows` — `pub:WHSE_BASEMAPPING.DRA_DGTL_ROAD_ATLAS_MPAR_SP` |
| **BC MoTI Bridges** | `https://openmaps.gov.bc.ca/geo/pub/ows` — `pub:WHSE_IMAGERY_AND_BASE_MAPS.MOT_ROAD_STRUCTURE_SP` |

---

## Hosting Stack (Free Tier)
- **Backend:** Modal (`amac151` account, $30/month free credits, scales to zero) — `rasterio` windowed HTTP `/vsicurl/` reads + NumPy hillshade/slope/Terrain-RGB + FastAPI.
- **Frontend:** Static Mobile PWA (MapLibre GL JS) served directly from Modal or Cloudflare Pages / GitHub Pages.
