# BC 1m LiDAR App — Regional Pack Grouping

Region and sub-region assignments for all **40,273** 1:5k and **3,175** 1:20k BCGS map sheets in BC LidarBC (`LidarBC_5k_MapSheets_regions.csv` and `LidarBC_20k_MapSheets_regions.csv`), designed for a **Backcountry Camping, Overlanding & Bikepacking** app.

## Added Columns

Both enriched CSVs append five columns:

- `region_id` — Commercial pack ID (`R1`–`R8`)
- `region_name` — User-facing BC recreation region name
- `sub_region` — Corridor / valley grouping for phased processing and offline download UX
- `launch_tier` — Processing and commercial rollout priority (`Tier 1 - MVP` through `Tier 4 - Remote / Low Demand`)
- `terrain_tier` — Feature availability badge:
  - `HD Terrain + Canopy` (has both 1m DEM and 1m DSM — supports campability, brush-in detection, and Starlink/solar sky-view)
  - `HD Terrain Only` (1m DEM only — bare-earth hillshade, slope, flat spots, wetness)
  - `Pointcloud Only` (no pre-built DEM)

## Coastal Border Splits

Three NTS 1:250k blocks straddle the Strait of Georgia / Johnstone Strait and are split along the water boundary rather than raw NTS edges:

- **`092f`**: Mainland / Sunshine Coast / Texada sheets (`059, 060, 068–070, 078–080, 087–090, 097–100`) → **R2 (South Coast)**; Vancouver Island side → **R1 (Vancouver Island)**.
- **`092k`**: Mainland fjords (`cols 6–9`: Desolation Sound, Toba & Bute Inlets) → **R2 (South Coast)**; Campbell River & Discovery Islands (`cols 0–5`) → **R1 (Vancouver Island)**.
- **`092g`**: Nanaimo / Gabriola / Galiano (`001–003, 011–012, 021–022`) → **R1 (Vancouver Island)**; Lower Mainland / Squamish / Sechelt → **R2 (South Coast)**.

---

## Region Summary

| ID | Region Pack | Launch Tier | 5k Sheets (DEM) | DSM % | 20k Sheets (DEM) | Raw 1m DEM Size |
| :-: | :--- | :--- | --: | --: | --: | --: |
| **R1** | Vancouver Island & Gulf Islands | Tier 1 - MVP | 2,840 (2,798) | 79% | 256 (240) | 63.5 GB |
| **R2** | South Coast, Sea-to-Sky & Fraser Canyon | Tier 2 - High Demand | 2,535 (2,491) | 82% | 270 (253) | 82.0 GB |
| **R3** | Thompson-Okanagan & Shuswap | Tier 2 - High Demand | 3,253 (3,252) | 83% | 283 (282) | 160.7 GB |
| **R4** | Kootenays & Columbia Valley | Tier 2 - High Demand | 3,831 (3,782) | 94% | 308 (298) | 112.3 GB |
| **R5** | Cariboo & Chilcotin | Tier 3 - Interior & Expedition | 5,584 (5,584) | 96% | 400 (400) | 163.2 GB |
| **R6** | Central Interior & Robson Valley | Tier 3 - Interior & Expedition | 8,006 (7,848) | 95% | 621 (605) | 249.8 GB |
| **R7** | Northwest, Skeena & Haida Gwaii | Tier 3 - Interior & Expedition | 1,962 (1,962) | 32% | 242 (242) | 61.2 GB |
| **R8** | Peace & Alaska Highway Corridor | Tier 3 / Tier 4 | 12,262 (12,233) | 100% | 795 (793) | 237.3 GB |
| | **Total** | | **40,273 (39,950)** | **90%** | **3,175 (3,113)** | **1,130.0 GB** |

---

## Sub-Region Breakdown

| Region | Sub-Region | Launch Tier | 5k Sheets | DEM Sheets | DSM % |
| :-: | :--- | :--- | --: | --: | --: |
| R1 | South Island & Gulf Islands | Tier 1 - MVP | 511 | 511 | 97% |
| R1 | Cowichan & South West Coast | Tier 1 - MVP | 460 | 453 | 85% |
| R1 | Mid-Island & West Coast | Tier 1 - MVP | 660 | 642 | 71% |
| R1 | Nootka & Kyuquot | Tier 1 - MVP | 135 | 135 | 0% |
| R1 | North Island & Discovery Islands | Tier 1 - MVP | 354 | 354 | 100% |
| R1 | North Island & Cape Scott | Tier 1 - MVP | 720 | 703 | 75% |
| R2 | Lower Mainland, Squamish & Sechelt | Tier 2 - High Demand | 940 | 939 | 87% |
| R2 | Sunshine Coast & Desolation Sound | Tier 2 - High Demand | 422 | 413 | 98% |
| R2 | Whistler, Pemberton & Hurley | Tier 2 - High Demand | 440 | 429 | 82% |
| R2 | Fraser Canyon, Harrison & Hope-Princeton | Tier 2 - High Demand | 733 | 710 | 65% |
| R3 | South Okanagan & Boundary (KVR) | Tier 2 - High Demand | 1,553 | 1,553 | 100% |
| R3 | North Okanagan & Shuswap | Tier 2 - High Demand | 1,158 | 1,158 | 71% |
| R3 | Thompson & Nicola Valley | Tier 2 - High Demand | 542 | 541 | 62% |
| R4 | West Kootenay (Nelson-Slocan-Arrow) | Tier 2 - High Demand | 1,867 | 1,864 | 88% |
| R4 | East Kootenay (Fernie-Koocanusa) | Tier 2 - High Demand | 1,165 | 1,165 | 100% |
| R4 | Columbia Valley & Golden | Tier 2 - High Demand | 799 | 753 | 100% |
| R5 | Cariboo & Interlakes | Tier 3 - Interior & Expedition | 3,307 | 3,307 | 97% |
| R5 | Chilcotin & Bella Coola | Tier 3 - Interior & Expedition | 2,277 | 2,277 | 94% |
| R6 | Prince George & Nechako | Tier 3 - Interior & Expedition | 3,806 | 3,806 | 98% |
| R6 | Robson Valley & Bowron | Tier 3 - Interior & Expedition | 775 | 764 | 62% |
| R6 | Pine Pass, Mackenzie & Omineca | Tier 3 - Interior & Expedition | 3,425 | 3,278 | 98% |
| R7 | Skeena, Kitimat & Hwy 37 | Tier 3 - Interior & Expedition | 992 | 992 | 59% |
| R7 | Bulkley Valley & Lakes District | Tier 3 - Interior & Expedition | 856 | 856 | 4% |
| R7 | Haida Gwaii | Tier 3 - Interior & Expedition | 114 | 114 | 0% |
| R8 | Peace, Tumbler Ridge & Alaska Hwy | Tier 3 - Interior & Expedition | 5,911 | 5,882 | 100% |
| R8 | Northeast Boreal Flats | Tier 4 - Remote / Low Demand | 6,351 | 6,351 | 100% |
