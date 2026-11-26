# BC LiDAR Building Footprints — Mobile App Deployment Guide

This folder contains a complete, touch-friendly **Mobile Progressive Web App (PWA)** + **Open-Source LiDAR Processing Backend** powered by `extract_buildings_opensource.py` (zero ArcGIS Pro / Esri license required).

## Features on Mobile (iPhone / iPad / Android)
- **1-Finger Freehand & Tap-Corners AOI Drawing** directly over Esri Satellite, **GeoBC Public Orthophoto WMS**, or OpenStreetMap (no edit sessions!).
- **GPS "Locate Me"** button to jump straight to your current field position.
- **Tile-by-Tile Live Progress** streaming directly from BC LidarBC Open Data (`nrs.objectstore.gov.bc.ca/gdwuts`).
- **Automatic Bridge Filtering** (DataBC MoTI + DRA + Railway WFS + offline DTM check), **Circular Silo/Tank Detection**, and **Rural Timber Noise Filtering**.
- **Interactive Tap-to-Inspect Results** coloured by building height, plus **1-tap downloads** for **`.kml`** (Google Earth / Avenza), **`.gpkg`** (QField / QGIS / ArcGIS), and **`.geojson`**.

---

## Option A: Deploy Free on Modal (Fastest — ~5 Minutes, $30/mo Free Credits)

Modal serves **both** the mobile web app and a 4-vCPU / 8-GB-RAM serverless Python worker from a **single public HTTPS URL** and scales to zero when idle ($0 when not in use).

1. Create a free account at **https://modal.com**.
2. On any machine with Python 3.9+, open a terminal in `mobile_app\backend\`:
   ```powershell
   pip install modal
   modal setup
   modal deploy modal_app.py
   ```
3. Modal will print a live HTTPS URL like:
   ```
   https://<your-username>--bc-lidar-buildings-web.modal.run
   ```
4. Open that URL on your **iPhone (Safari)** or **Android (Chrome)** and tap **Share → Add to Home Screen** (iOS) or **Menu → Install App** (Android).

---

## Option B: Deploy Free on Google Cloud Run (Docker)

Runs the containerized FastAPI + PWA app inside Google Cloud Run's recurring free tier (`180,000 vCPU-s` + `360,000 GiB-s` per month in US Tier-1 regions like `us-central1`).

From the `Lidar_building_footprints` root folder:
```powershell
gcloud run deploy bc-lidar-buildings `
  --source . `
  --region us-central1 `
  --memory 4Gi `
  --cpu 2 `
  --timeout 1800 `
  --concurrency 4 `
  --allow-unauthenticated
```
*(Note: copy `mobile_app/backend/Dockerfile` to `Dockerfile` at the root when using `--source .`, or build & push with `docker build -f mobile_app/backend/Dockerfile`.)*

---

## Option C: Deploy Free on Oracle Cloud Always Free (Canadian Hosting — Toronto/Montreal)

Oracle Cloud's Always Free Ampere ARM VM gives **2 vCPU, 12 GB RAM, 200 GB storage, and 10 TB/mo egress** permanently free in Canada:

1. Provision an Ubuntu 22.04/24.04 `VM.Standard.A1.Flex` (2 OCPU, 12 GB RAM) in **ca-toronto-1** or **ca-montreal-1** and install Docker + Caddy (for automatic HTTPS).
2. Copy the `Lidar_building_footprints` folder to the VM and run:
   ```bash
   docker build -f mobile_app/backend/Dockerfile -t bc-lidar-buildings .
   docker run -d --restart unless-stopped --name bc-lidar -p 127.0.0.1:8080:8080 bc-lidar-buildings
   ```
3. Point Caddy (or Cloudflare Tunnel for free HTTPS without even buying a domain) at `localhost:8080`.

---

## Option D: Local Testing (On Your PC / Wi-Fi to Phone)

```powershell
cd Lidar_building_footprints
pip install -r mobile_app\backend\requirements_backend.txt
uvicorn api:app --app-dir mobile_app\backend --host 0.0.0.0 --port 8080
```
Open `http://localhost:8080` in your browser (or `http://<your-PC-IP>:8080` from your phone on the same Wi-Fi).

---

## Optional: Hosting Frontend Separately on GitHub Pages / Cloudflare Pages

If you host `mobile_app/frontend/` separately on **GitHub Pages** or **Cloudflare Pages**, open the app on your phone, tap the **⚙ Settings** icon in the top-right corner, paste your Modal / Cloud Run / Oracle backend URL into **Processing Server URL**, and tap **Test Server Connection**.
