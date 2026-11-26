# LiDAR Building Footprints — ArcGIS Pro Python Toolbox

An ArcGIS Pro Python Toolbox (`LidarBuildingFootprints.pyt`) that converts one or more `.laz` / `.las` / `.zlas` point cloud files (or a folder of tiles) into a clean, regularized **building footprint polygon feature class** with roof elevation and height-above-ground attributes.

## Requirements

- **ArcGIS Pro** (2.9+ / 3.x)
- **3D Analyst** extension
- **Spatial Analyst** extension

## How to Use in ArcGIS Pro

1. Open your project in **ArcGIS Pro**.
2. In the **Catalog** pane, right-click **Toolboxes** → **Add Toolbox**.
3. Browse to `LidarBuildingFootprints.pyt` and click **OK**.
4. Expand **LiDAR Building Footprints** and double-click **Extract Building Footprints from LAZ/LAS**.
5. Set:
   - **Input LAZ / LAS Files or Folders**: Select local `.laz`/`.las` file(s) or a folder — **OR leave blank** and check **BC LidarBC Auto-Download → Auto-Download Overlapping LAZ Tiles from BC LidarBC Open Data** to automatically fetch overlapping tiles from `nrs.objectstore.gov.bc.ca/gdwuts/` for your AOI!
   - **Output Building Footprints**: Choose a File Geodatabase feature class (e.g. `Project.gdb\BuildingFootprints`) or Shapefile (`.shp`).
   - **Area of Interest — Draw Freehand on Map or Select Polygon Layer**: Click the **pencil icon** in the Geoprocessing pane to sketch an AOI directly on the map (**Freehand**, **Polygon**, **Rectangle**, or **Circle**), or use the dropdown/browse button to select a map layer, `.gdb` feature class, `.shp`, or `.gpkg`.
   - **Use Only Selected Features from AOI Layer**: When checked, strictly processes only the currently selected polygon(s) on your AOI map layer (and prevents accidental full-layer runs if nothing is selected). When unchecked, uses all features in the AOI layer even if an accidental selection is active.
   - **Area of Interest — Upload File (Optional)**: Directly upload a **`.kml`, `.kmz`, `.geojson`, `.json`, or `.shp`** AOI polygon file. *(Both drawn and uploaded AOIs can be used together; self-intersecting freehand loops are repaired automatically.)*
6. Click **Run**. The tool outputs three deliverables automatically:
   - `<OutputName>` — Regularized building footprint **polygons** (added to the active map)
   - `<OutputName>_points` — Guaranteed-interior building centroid **points** in the same geodatabase with identical attributes (added to the active map)
   - `<OutputName>.kml` — Self-contained WGS84 **KML 2.2** file (polygons + points, styled with attribute popups & `ExtendedData`) saved in the folder containing the output `.gdb`

### Auto-Download BC LidarBC Tiles by AOI (No Manual `.laz` Download)

Supply any AOI polygon anywhere in British Columbia with LidarBC coverage and let the tool discover, download to scratch, extract buildings, and clean up automatically:

```bat
REM Headless ArcPy CLI (zero manual .laz files needed):
run_headless_arcpy.bat ^
  --fetch-lidarbc ^
  --aoi Lidar_building_footprints.gdb\TEST_AOI\TEST_AOI_Shawnigan ^
  -o Lidar_building_footprints.gdb\Shawnigan_Auto

REM Open-Source CLI (zero ArcGIS Pro + zero manual .laz files needed):
python extract_buildings_opensource.py ^
  --fetch-lidarbc ^
  --aoi Lidar_building_footprints.gdb\TEST_AOI\TEST_AOI_Shawnigan ^
  -o Lidar_building_footprints.gdb\Shawnigan_Auto_OS
```

### Running Headless via ArcPy CLI (No ArcGIS Pro GUI Required)

Use `run_headless_arcpy.bat` (auto-locates ArcGIS Pro's `propy.bat`) to run the exact same Esri `ClassifyLasBuilding` + `RegularizeBuildingFootprint` pipeline from PowerShell, Command Prompt, or Windows Task Scheduler with live console progress:

```bat
REM Single .laz with an AOI polygon:
run_headless_arcpy.bat ^
  -i bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz ^
  -o Lidar_building_footprints.gdb\Shawnigan_Buildings ^
  --aoi Lidar_building_footprints.gdb\TEST_AOI\TEST_AOI_Shawnigan ^
  --log-file run.log

REM Batch folder — separate polygon FC, _points FC, and .kml per .laz tile:
run_headless_arcpy.bat -i D:\LidarTiles -o D:\Out\Buildings.gdb --per-tile --recursive
```

### Running 100% Open-Source Headless CLI (No ArcGIS Pro / License Needed)

`extract_buildings_opensource.py` streams `.laz` files natively in 2M-point chunks (via `laspy[lazrs]`, **zero** multi-GB `.las` decompression), processes **one LidarBC tile at a time** with immediate temp cleanup (~1.5 GB peak disk, ~250 MB peak RAM), seamlessly dissolves buildings crossing tile borders with exact area-weighted elevations, detects circular silos/tanks, applies the contextual rural isolation filter, and outputs `<name>` polygons, `<name>_points`, and `<name>.kml` to `.gdb` (via GDAL OpenFileGDB), `.gpkg`, or `.shp`.

```powershell
pip install -r requirements_opensource.txt

# 1. Auto-download from LidarBC using a GeoJSON (e.g. drawn on geojson.io) or Google Earth .kml/.kmz:
python extract_buildings_opensource.py `
  --fetch-lidarbc `
  --aoi my_area.geojson `
  -o out\MyArea_Buildings.gpkg

# 2. Auto-download from LidarBC using a WGS84 bounding box (min_lon,min_lat,max_lon,max_lat):
python extract_buildings_opensource.py `
  --fetch-lidarbc `
  --bbox -123.66,48.61,-123.62,48.63 `
  -o out\Shawnigan_OS.gpkg

# 3. Local .laz file with an AOI from a File Geodatabase + optional roads layer for contextual filter:
python extract_buildings_opensource.py `
  -i bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz `
  -o Lidar_building_footprints.gdb\Shawnigan_Buildings_OS `
  --aoi Lidar_building_footprints.gdb\TEST_AOI\TEST_AOI_Shawnigan `
  --roads roads.shp
```

> **Useful open-source flags:**
> - `--max-download-tiles 64` (default `64`; pass `0` for unlimited tiles — safe for 30+ tile AOIs because only 1 tile is ever on disk at once).
> - `--keep-downloads` to retain downloaded `.laz` files instead of deleting each tile after processing.
> - `--no-bridge-filter` / `--no-bc-wfs` (bridge filter is on by default: excludes ASPRS Class 10/11/17, queries BC MoTI Bridges + DRA Roads + Railway WFS, checks road/rail through-traversal, and runs offline abutment-ramp + water/void flanking checks).
> - `--no-detect-circles` / `--no-context-filter` / `--context-small-area 25` / `--context-max-dist 150`.
> - **Tuning nDSM mode (unclassified tiles):** If dense forest canopy leaks into footprints, raise `--single-return-ratio` (e.g., `0.65`) or lower `--max-roughness` (e.g., `0.35`). If small sheds under trees are missed, lower `--single-return-ratio` (e.g., `0.45`).

### Running from the ArcGIS Pro Python Window

```python
import arcpy

arcpy.ImportToolbox(r"w:\General_User_Data\amcmilla\antigravity\Lidar_building_footprints\LidarBuildingFootprints.pyt")

arcpy.LidarBuildingFootprints.ExtractBuildingFootprints(
    in_lidar=r"w:\General_User_Data\amcmilla\antigravity\Lidar_building_footprints\bc_092b062_2_2_3_xyes_8_utm10_20231126_20240830.laz",
    out_footprints=r"C:\Temp\BC_Buildings.gdb\footprints_092b062",
    classification_mode="AUTO",
    cell_size=0.5,
    min_building_area="15 SquareMeters",
    min_rooftop_height="2.5 Meters",
    regularize_footprints=True,
    regularize_method="RIGHT_ANGLES",
    regularize_tolerance=1.0,
)
```

## How the Pipeline Works

1. **LAZ Decompression & LAS Dataset Audit**: Decompresses any `.laz` inputs via `ConvertLas` into temporary spatially-indexed `.las` files in a **local scratch folder** (since ArcGIS Pro's `CreateLasDataset` only accepts `.las`/`.zlas`; your original `.laz` files are never modified), builds a LAS Dataset, and inspects ASPRS class codes.
2. **Smart Auto-Classification (`AUTO` mode)**:
   - If **ASPRS Class 6 (Building)** is already present, skips reclassification completely.
   - If Class 6 is absent (or `FORCE_RECLASSIFY` is chosen), reuses the temporary local `.las` files (no second conversion), classifies Ground (Class 2) if missing, and runs **Classify LAS Building** (3D Analyst).
3. **Rasterization & Noise Cleanup**: Converts Class 6 points to a building DSM (`BINNING AVERAGE NONE`), then runs an 8-neighbor `MajorityFilter` to erase isolated 1-pixel noise specks and heal 1-pixel pinholes without merging adjacent houses.
4. **Polygon Extraction & Filtering**: Converts to polygons (`NO_SIMPLIFY`), filters out fragments smaller than **Minimum Building Area**, and fills small interior roof holes (skylights/vents).
5. **Shape-Aware Footprint Regularization**: Automatically isolates circular structures (silos/tanks via convex-hull compactness ≥ 0.90 & solidity ≥ 0.88) and regularizes them with `CIRCLE`, while squaring rectangular/polygonal roofs with `RIGHT_ANGLES` / `RIGHT_ANGLES_AND_DIAGONALS`.
6. **Spectral Vegetation, Bridge/Overpass, & Contextual Rural Filtering**:
   - **Spectral Vegetation Filter (`AUTO_OPEN_IMAGERY` default)**: Automatically downloads free sub-meter RGB orthophotos into the scratch workspace (tries **BC GeoBC Public Orthophoto WMS** first inside BC, falling back to **Esri World Imagery** globally; or accepts a local **4-band RGB+NIR** ortho for true **NDVI**), computes per-building `Veg_Frac`, and removes tree-canopy false positives without nibbling roof corners. Gracefully skips if offline.
   - **Bridge & Overpass Filter (default on)**: Excludes ASPRS Classes `10` (Rail), `11` (Road), and `17` (Bridge Deck); auto-queries public **DataBC WFS** (`MOT_ROAD_STRUCTURE_SP` bridges/overpasses, `DRA_DGTL_ROAD_ATLAS_MPAR_SP` roads/FSRs, `GBA_RAILWAY_TRACKS_SP` railways) to remove footprints matching official MoTI bridges or traversed through by a road/rail centerline; and runs an offline **DTM abutment-ramp check** (and water/void flanking check in the open-source CLI) to catch unmapped private bridges without dropping barns or mobile homes.
   - **Contextual Isolation Filter**: Removes small polygons (default `< 25 m²`) sitting deep in timber (`> 150 m` from any larger building or road — automatically reusing the fetched BC DRA road network when no local roads layer is provided), while preserving yard sheds and remote cabins near roads/FSRs.
7. **3D Height & Elevation Attribution**: Builds a triangulated bare-earth **Ground DTM** (Class 2) interpolated underneath roofs and computes zonal statistics for each building.

## Output Attribute Schema

All field names are ≤ 10 characters so they work identically in File Geodatabases and Shapefiles:

| Field | Type | Description |
| :--- | :--- | :--- |
| `BLDG_ID` | Long | Unique sequential building identifier (`1..N`) |
| `Area_SqM` | Double | Planar footprint area in square meters |
| `Perim_M` | Double | Planar footprint perimeter in meters |
| `Shape_Type` | Text | `POLYGON` or `CIRCLE` (detected silos/tanks) |
| `Veg_Frac` | Double | Spectral vegetation pixel fraction (`0.0–1.0`) inside footprint |
| `Ground_Z` | Double | Mean bare-earth elevation beneath the building (Z units) |
| `Roof_MinZ` | Double | Minimum roof elevation (Z units) |
| `Roof_MaxZ` | Double | Maximum roof / ridge elevation (Z units) |
| `Roof_MeanZ` | Double | Mean roof elevation (Z units) |
| `Bldg_Ht` | Double | Estimated maximum building height (`Roof_MaxZ - Ground_Z`) |
| `Mean_Ht` | Double | Estimated mean building height (`Roof_MeanZ - Ground_Z`) |
| `Source_Las` | Text | Source `.laz` filename (or batch summary) |

> **3D Tip:** In an ArcGIS Pro **Local Scene**, set the layer's **Extrusion Type** to *Base Height* and **Extrusion Field** to `Mean_Ht` (or `Bldg_Ht`) for instant 3D building massing.

## Tips for Large High-Density Tiles (e.g. BC LidarBC)

- **Fast local scratch**: A 1.2 GB `.laz` (~190M points) expands to ~5.7 GB as uncompressed `.las` if building classification is needed. The tool defaults to your local `%TEMP%` SSD rather than writing over a network drive (`W:\`); you can override this under **Advanced Options → Local Scratch Folder**.
- **Quick test runs**: To test settings in seconds on a large tile, draw a small polygon layer and pass it to **Advanced Options → Area of Interest Boundary Polygon**.
- **Tuning cell size & regularization**:
  - Dense urban LiDAR (≥ 8 pts/m²): `cell_size = 0.5`, `regularize_tolerance = 1.0`.
  - Sparser rural LiDAR (2–4 pts/m²): `cell_size = 1.0`, `regularize_tolerance = 1.5`.
  - Complex / angled roofs: switch **Regularization Method** to `RIGHT_ANGLES_AND_DIAGONALS` or `ANY_ANGLES`.
