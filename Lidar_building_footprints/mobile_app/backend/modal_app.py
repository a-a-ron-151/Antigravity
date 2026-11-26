# -*- coding: utf-8 -*-
"""
Modal Serverless Deployment for BC LiDAR Building Footprints Mobile App
=======================================================================
Deploys BOTH the Mobile Web App (PWA) and a 4-vCPU / 8-GB-RAM serverless
LiDAR worker to a single public HTTPS URL on Modal's Starter free tier
($30/month free compute credits, scales to zero when idle).

Deploy in 2 commands (from the `mobile_app/backend` directory):
    pip install modal
    modal setup
    modal deploy modal_app.py
"""

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import modal

APP_NAME = "bc-lidar-buildings"
THIS_DIR = Path(__file__).resolve().parent
ENGINE_LOCAL = THIS_DIR.parent.parent / "extract_buildings_opensource.py"
FRONTEND_LOCAL = THIS_DIR.parent / "frontend"

web_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("fastapi>=0.111", "pydantic>=2.7")
    .add_local_dir(str(FRONTEND_LOCAL), remote_path="/app/frontend")
)

worker_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("gdal-bin", "libgdal-dev", "libgeos-dev", "libproj-dev")
    .pip_install(
        "laspy[lazrs]>=2.5",
        "numpy>=1.24",
        "scipy>=1.11",
        "rasterio>=1.3",
        "shapely>=2.0",
        "geopandas>=0.14",
        "pyproj>=3.6",
    )
    .add_local_file(str(ENGINE_LOCAL), remote_path="/app/extract_buildings_opensource.py")
)

app = modal.App(APP_NAME)
job_store = modal.Dict.from_name("bc-lidar-job-state", create_if_missing=True)
results_vol = modal.Volume.from_name("bc-lidar-job-results", create_if_missing=True)

RESULTS_MOUNT = Path("/vol/results")
MAX_TILES_HARD_CAP = 24


def _parse_progress(line: str, cur_pct: int):
    m_tile = re.search(r"--- Tile (\d+)/(\d+):", line)
    if m_tile:
        idx, total = int(m_tile.group(1)), max(1, int(m_tile.group(2)))
        return 10 + int(((idx - 1) / total) * 65), f"Processing LidarBC tile {idx}/{total}..."
    m_dl = re.search(r"Downloading \((\d+)/(\d+)\):", line)
    if m_dl:
        idx, total = int(m_dl.group(1)), max(1, int(m_dl.group(2)))
        return 12 + int(((idx - 1) / total) * 65), f"Downloading tile {idx}/{total}..."
    if "Dissolving" in line:
        return max(cur_pct, 78), "Dissolving footprints across tile borders..."
    if "Footprints after area" in line:
        return max(cur_pct, 84), "Squaring roof footprints..."
    if "Spectral vegetation filter" in line:
        return max(cur_pct, 89), "Filtering tree canopy via GeoBC imagery..."
    if "DataBC WFS loaded" in line or "Bridge filter removed" in line:
        return max(cur_pct, 93), "Filtering bridges & overpasses..."
    if "Contextual isolation filter" in line:
        return max(cur_pct, 96), "Applying rural isolation filter..."
    if "Done! Extracted" in line:
        return 99, "Finalizing downloads..."
    return cur_pct, None


@app.function(
    image=worker_image,
    cpu=4.0,
    memory=8192,
    timeout=1800,
    volumes={str(RESULTS_MOUNT): results_vol},
)
def run_lidar_job(job_id: str, payload: Dict[str, Any]):
    import geopandas as gpd

    def _put(**updates):
        cur = dict(job_store.get(job_id) or {"job_id": job_id})
        cur.update(updates)
        cur["updated_at"] = time.time()
        job_store[job_id] = cur

    try:
        _put(status="running", progress=8, stage="Starting LidarBC discovery...")
        work_dir = RESULTS_MOUNT / job_id
        work_dir.mkdir(parents=True, exist_ok=True)

        aoi_path = work_dir / "aoi.geojson"
        aoi_path.write_text(json.dumps(payload["aoi_geojson"]), encoding="utf-8")
        out_gpkg = work_dir / "buildings.gpkg"

        max_tiles = min(int(payload.get("max_download_tiles", 12)), MAX_TILES_HARD_CAP)
        cmd = [
            sys.executable,
            "/app/extract_buildings_opensource.py",
            "--fetch-lidarbc",
            "--aoi",
            str(aoi_path),
            "-o",
            str(out_gpkg),
            "--min-area",
            str(payload.get("min_area", 10.0)),
            "--min-height",
            str(payload.get("min_height", 2.0)),
            "--cell-size",
            str(payload.get("cell_size", 0.5)),
            "--max-download-tiles",
            str(max_tiles),
        ]
        yr = (payload.get("lidarbc_year") or "").strip()
        if yr and re.match(r"^\d{4}$", yr):
            cmd.extend(["--lidarbc-year", yr])
        if not payload.get("regularize", True):
            cmd.append("--no-regularize")
        if not payload.get("detect_circles", True):
            cmd.append("--no-detect-circles")
        if not payload.get("bridge_filter", True):
            cmd.append("--no-bridge-filter")
        if not payload.get("context_filter", True):
            cmd.append("--no-context-filter")

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        cur_pct = 8
        tail = []
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            tail.append(line)
            if len(tail) > 30:
                tail.pop(0)
            new_pct, new_stage = _parse_progress(line, cur_pct)
            cur_pct = new_pct
            upd = {"progress": cur_pct, "last_log": line}
            if new_stage:
                upd["stage"] = new_stage
            _put(**upd)

        rc = proc.wait()
        if rc != 0:
            err_msg = next(
                (l for l in reversed(tail) if "[ERROR]" in l),
                tail[-1] if tail else f"Exit code {rc}",
            )
            _put(status="failed", error=err_msg, last_log=err_msg)
            return

        out_geojson = work_dir / "buildings.geojson"
        gdf = gpd.read_file(out_gpkg, layer="buildings")
        if gdf.empty:
            out_geojson.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
        else:
            if gdf.crs is not None and gdf.crs.to_epsg() != 4326:
                gdf = gdf.to_crs(epsg=4326)
            gdf.to_file(out_geojson, driver="GeoJSON")

        results_vol.commit()
        _put(
            status="completed",
            progress=100,
            stage=f"Complete ({len(gdf)} buildings)",
            building_count=int(len(gdf)),
        )
    except Exception as exc:
        _put(status="failed", error=str(exc), last_log=str(exc))


@app.function(
    image=web_image,
    cpu=1.0,
    memory=512,
    volumes={str(RESULTS_MOUNT): results_vol},
)
@modal.asgi_app()
def web():
    from fastapi import FastAPI, HTTPException
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, Field

    class JobRequest(BaseModel):
        aoi_geojson: Dict[str, Any]
        min_area: float = Field(default=10.0, ge=4.0, le=500.0)
        min_height: float = Field(default=2.0, ge=1.0, le=20.0)
        cell_size: float = Field(default=0.5, ge=0.25, le=2.0)
        max_download_tiles: int = Field(default=12, ge=1, le=64)
        lidarbc_year: Optional[str] = None
        regularize: bool = True
        detect_circles: bool = True
        bridge_filter: bool = True
        context_filter: bool = True

    api = FastAPI(title="BC LiDAR Building Footprints (Modal)")
    api.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
    )

    @api.get("/api/health")
    def health():
        return {"status": "ok", "engine": "Modal Serverless (Open-Source)", "max_tiles_limit": MAX_TILES_HARD_CAP}

    @api.post("/api/jobs")
    def create_job(req: JobRequest):
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        job_store[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 5,
            "stage": "Spinning up Modal worker...",
            "last_log": "Job submitted to Modal serverless worker...",
            "error": None,
            "building_count": None,
            "created_at": now,
            "updated_at": now,
        }
        run_lidar_job.spawn(job_id, req.model_dump())
        return {"job_id": job_id, "status": "queued"}

    @api.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        info = job_store.get(job_id)
        if not info:
            raise HTTPException(status_code=404, detail="Job not found.")
        return info

    @api.get("/api/jobs/{job_id}/download/{fmt}")
    def download_result(job_id: str, fmt: str):
        info = job_store.get(job_id)
        if not info:
            raise HTTPException(status_code=404, detail="Job not found.")
        if info.get("status") != "completed":
            raise HTTPException(status_code=409, detail="Job not completed yet.")

        results_vol.reload()
        work_dir = RESULTS_MOUNT / job_id
        mapping = {
            "kml": (work_dir / "buildings.kml", "application/vnd.google-earth.kml+xml", f"bc_buildings_{job_id}.kml"),
            "gpkg": (work_dir / "buildings.gpkg", "application/geopackage+sqlite3", f"bc_buildings_{job_id}.gpkg"),
            "geojson": (work_dir / "buildings.geojson", "application/geo+json", f"bc_buildings_{job_id}.geojson"),
        }
        entry = mapping.get(fmt.lower())
        if not entry:
            raise HTTPException(status_code=400, detail="Use kml, gpkg, or geojson.")
        fpath, mime, dl_name = entry
        if not fpath.is_file():
            raise HTTPException(status_code=404, detail="Result file not found.")
        return FileResponse(path=str(fpath), media_type=mime, filename=dl_name)

    api.mount("/", StaticFiles(directory="/app/frontend", html=True), name="frontend")
    return api
