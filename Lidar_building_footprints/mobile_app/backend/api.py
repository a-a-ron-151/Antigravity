# -*- coding: utf-8 -*-
"""
FastAPI Backend for BC LiDAR Building Footprints Mobile App
===========================================================
Wraps `extract_buildings_opensource.py` in an asynchronous job runner with
live tile-by-tile progress streaming, CORS enabled, and automatic static
serving of the mobile PWA frontend at `/`.

Works out-of-the-box on:
  - Google Cloud Run (Docker)
  - Oracle Cloud Always Free ARM/x86 VM (Docker or bare Python)
  - Local workstation testing:
      uvicorn api:app --host 0.0.0.0 --port 8080
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import geopandas as gpd
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field


APP_ROOT = Path(__file__).resolve().parent
ENGINE_SCRIPT = Path(
    os.environ.get(
        "LIDAR_ENGINE_SCRIPT",
        str(APP_ROOT.parent.parent / "extract_buildings_opensource.py"),
    )
)
FRONTEND_DIR = Path(
    os.environ.get("FRONTEND_DIR", str(APP_ROOT.parent / "frontend"))
)
JOBS_BASE_DIR = Path(
    os.environ.get("JOBS_DIR", str(Path(tempfile.gettempdir()) / "bc_lidar_mobile_jobs"))
)
JOBS_BASE_DIR.mkdir(parents=True, exist_ok=True)

MAX_TILES_HARD_CAP = int(os.environ.get("MAX_TILES_LIMIT", "24"))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", "7200"))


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


JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


def _cleanup_expired_jobs():
    now = time.time()
    expired = []
    with JOBS_LOCK:
        for jid, info in list(JOBS.items()):
            if info.get("status") in ("completed", "failed") and (
                now - info.get("updated_at", now) > JOB_TTL_SECONDS
            ):
                expired.append((jid, info.get("work_dir")))
                JOBS.pop(jid, None)
    for _, wdir in expired:
        if wdir and os.path.isdir(wdir):
            shutil.rmtree(wdir, ignore_errors=True)


def _update_job(job_id: str, **kwargs):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)
            JOBS[job_id]["updated_at"] = time.time()


def _parse_progress_from_log(line: str, cur_pct: int):
    """Map extract_buildings_opensource.py log lines to clean mobile progress %."""
    m_tile = re.search(r"--- Tile (\d+)/(\d+):", line)
    if m_tile:
        idx, total = int(m_tile.group(1)), max(1, int(m_tile.group(2)))
        pct = 10 + int(((idx - 1) / total) * 70)
        return pct, f"Processing LidarBC tile {idx}/{total}..."

    m_dl = re.search(r"Downloading \((\d+)/(\d+)\):", line)
    if m_dl:
        idx, total = int(m_dl.group(1)), max(1, int(m_dl.group(2)))
        pct = 12 + int(((idx - 1) / total) * 70)
        return pct, f"Downloading tile {idx}/{total}..."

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


def _run_extraction_worker(job_id: str, req: JobRequest, work_dir: Path):
    try:
        _update_job(job_id, status="running", progress=8, stage="Starting LidarBC discovery...")

        aoi_path = work_dir / "aoi.geojson"
        aoi_path.write_text(json.dumps(req.aoi_geojson), encoding="utf-8")

        out_gpkg = work_dir / "buildings.gpkg"
        eff_max_tiles = min(req.max_download_tiles, MAX_TILES_HARD_CAP)

        cmd = [
            sys.executable,
            str(ENGINE_SCRIPT),
            "--fetch-lidarbc",
            "--aoi",
            str(aoi_path),
            "-o",
            str(out_gpkg),
            "--min-area",
            str(req.min_area),
            "--min-height",
            str(req.min_height),
            "--cell-size",
            str(req.cell_size),
            "--max-download-tiles",
            str(eff_max_tiles),
        ]
        if req.lidarbc_year and re.match(r"^\d{4}$", req.lidarbc_year.strip()):
            cmd.extend(["--lidarbc-year", req.lidarbc_year.strip()])
        if not req.regularize:
            cmd.append("--no-regularize")
        if not req.detect_circles:
            cmd.append("--no-detect-circles")
        if not req.bridge_filter:
            cmd.append("--no-bridge-filter")
        if not req.context_filter:
            cmd.append("--no-context-filter")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        cur_pct = 8
        tail_lines = []
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            tail_lines.append(line)
            if len(tail_lines) > 30:
                tail_lines.pop(0)
            new_pct, new_stage = _parse_progress_from_log(line, cur_pct)
            cur_pct = new_pct
            upd = {"progress": cur_pct, "last_log": line}
            if new_stage:
                upd["stage"] = new_stage
            _update_job(job_id, **upd)

        rc = proc.wait()
        if rc != 0:
            err_msg = next(
                (l for l in reversed(tail_lines) if "[ERROR]" in l),
                tail_lines[-1] if tail_lines else f"Exit code {rc}",
            )
            _update_job(job_id, status="failed", error=err_msg, last_log=err_msg)
            return

        # Export lightweight WGS84 GeoJSON for instant mobile map rendering
        out_geojson = work_dir / "buildings.geojson"
        gdf = gpd.read_file(out_gpkg, layer="buildings")
        if gdf.empty:
            out_geojson.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
        else:
            if gdf.crs is not None and gdf.crs.to_epsg() != 4326:
                gdf = gdf.to_crs(epsg=4326)
            gdf.to_file(out_geojson, driver="GeoJSON")

        _update_job(
            job_id,
            status="completed",
            progress=100,
            stage=f"Complete ({len(gdf)} buildings)",
            building_count=int(len(gdf)),
        )
    except Exception as exc:
        _update_job(job_id, status="failed", error=str(exc), last_log=str(exc))


app = FastAPI(title="BC LiDAR Building Footprints API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "engine": "extract_buildings_opensource.py",
        "engine_found": ENGINE_SCRIPT.is_file(),
        "max_tiles_limit": MAX_TILES_HARD_CAP,
    }


@app.post("/api/jobs")
def create_job(req: JobRequest):
    _cleanup_expired_jobs()
    if not ENGINE_SCRIPT.is_file():
        raise HTTPException(status_code=500, detail=f"Engine script not found: {ENGINE_SCRIPT}")

    job_id = uuid.uuid4().hex[:12]
    work_dir = JOBS_BASE_DIR / job_id
    work_dir.mkdir(parents=True, exist_ok=True)

    now = time.time()
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 5,
            "stage": "Queued...",
            "last_log": "Job queued on worker...",
            "error": None,
            "building_count": None,
            "work_dir": str(work_dir),
            "created_at": now,
            "updated_at": now,
        }

    t = threading.Thread(
        target=_run_extraction_worker, args=(job_id, req, work_dir), daemon=True
    )
    t.start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")
    return {k: v for k, v in job.items() if k != "work_dir"}


@app.get("/api/jobs/{job_id}/download/{fmt}")
def download_result(job_id: str, fmt: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")
    if job["status"] != "completed":
        raise HTTPException(status_code=409, detail="Job is not completed yet.")

    work_dir = Path(job["work_dir"])
    mapping = {
        "kml": (work_dir / "buildings.kml", "application/vnd.google-earth.kml+xml", f"bc_buildings_{job_id}.kml"),
        "gpkg": (work_dir / "buildings.gpkg", "application/geopackage+sqlite3", f"bc_buildings_{job_id}.gpkg"),
        "geojson": (work_dir / "buildings.geojson", "application/geo+json", f"bc_buildings_{job_id}.geojson"),
    }
    entry = mapping.get(fmt.lower())
    if not entry:
        raise HTTPException(status_code=400, detail="Unsupported format. Use kml, gpkg, or geojson.")

    fpath, mime, dl_name = entry
    if not fpath.is_file():
        raise HTTPException(status_code=404, detail=f"Output file missing: {fpath.name}")
    return FileResponse(path=str(fpath), media_type=mime, filename=dl_name)


# Serve the mobile PWA frontend directly from `/` when present
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
