# Multi-arch Dockerfile (works on Google Cloud Run, Oracle Cloud ARM/x86 Always Free, and local Docker)
# Build from the `Lidar_building_footprints` root folder:
#   docker build -f mobile_app/backend/Dockerfile -t bc-lidar-buildings .
# Run locally:
#   docker run -p 8080:8080 bc-lidar-buildings

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    LIDAR_ENGINE_SCRIPT=/app/extract_buildings_opensource.py \
    FRONTEND_DIR=/app/frontend

RUN apt-get update && apt-get install -y --no-install-recommends \
    gdal-bin \
    libgdal-dev \
    libgeos-dev \
    libproj-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY mobile_app/backend/requirements_backend.txt /app/requirements_backend.txt
RUN pip install --no-cache-dir -r /app/requirements_backend.txt

COPY extract_buildings_opensource.py /app/extract_buildings_opensource.py
COPY mobile_app/backend/api.py /app/api.py
COPY mobile_app/frontend /app/frontend

EXPOSE 8080

CMD ["sh", "-c", "uvicorn api:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]
