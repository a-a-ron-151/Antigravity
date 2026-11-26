(() => {
  "use strict";

  // Register PWA service worker when hosted over HTTPS / localhost
  if ("serviceWorker" in navigator && (location.protocol === "https:" || location.hostname === "localhost")) {
    navigator.serviceWorker.register("./sw.js").catch(() => {});
  }

  // -------------------------------------------------------------------------
  // Map & Basemaps (centered on Vancouver Island / BC)
  // -------------------------------------------------------------------------
  const map = L.map("map", {
    center: [48.625, -123.64],
    zoom: 13,
    zoomControl: false,
    preferCanvas: true,
  });

  L.control.zoom({ position: "topleft" }).addTo(map);

  const basemaps = [
    {
      name: "Satellite",
      layer: L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        { maxZoom: 19, attribution: "Esri World Imagery" }
      ),
    },
    {
      name: "GeoBC Ortho",
      layer: L.tileLayer.wms("https://openmaps.gov.bc.ca/ecwp/ecw_wms.dll", {
        layers: "IMAGES",
        format: "image/jpeg",
        transparent: false,
        version: "1.1.1",
        maxZoom: 19,
        attribution: "GeoBC Public Orthophoto WMS",
      }),
    },
    {
      name: "Streets",
      layer: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap contributors",
      }),
    },
  ];

  let activeBasemapIdx = 0;
  basemaps[0].layer.addTo(map);

  // Layer groups
  const aoiLayerGroup = L.layerGroup().addTo(map);
  const resultLayerGroup = L.layerGroup().addTo(map);
  const gpsLayerGroup = L.layerGroup().addTo(map);

  // State
  let aoiGeoJSON = null;
  let drawMode = null; // null | "freehand" | "polygon"
  let isPointerDown = false;
  let freehandPts = [];
  let freehandLatLngs = [];
  let polyLatLngs = [];
  let previewLayer = null;
  let activeJobId = null;
  let pollTimer = null;

  // DOM refs
  const mapEl = document.getElementById("map");
  const drawBanner = document.getElementById("drawBanner");
  const drawBannerText = document.getElementById("drawBannerText");
  const btnFinishPoly = document.getElementById("btnFinishPoly");
  const btnCancelDraw = document.getElementById("btnCancelDraw");
  const btnDrawFreehand = document.getElementById("btnDrawFreehand");
  const btnTapPoly = document.getElementById("btnTapPoly");
  const btnExtract = document.getElementById("btnExtract");
  const btnClear = document.getElementById("btnClear");
  const btnBasemap = document.getElementById("btnBasemap");
  const btnLocate = document.getElementById("btnLocate");
  const btnSettings = document.getElementById("btnSettings");
  const btnCloseSettings = document.getElementById("btnCloseSettings");
  const btnTestServer = document.getElementById("btnTestServer");
  const serverStatusText = document.getElementById("serverStatusText");
  const settingsModal = document.getElementById("settingsModal");
  const aoiStatus = document.getElementById("aoiStatus");
  const basemapLabel = document.getElementById("basemapLabel");

  const progressPanel = document.getElementById("progressPanel");
  const progressStage = document.getElementById("progressStage");
  const progressPct = document.getElementById("progressPct");
  const progressFill = document.getElementById("progressFill");
  const progressLog = document.getElementById("progressLog");

  const resultsPanel = document.getElementById("resultsPanel");
  const kpiCount = document.getElementById("kpiCount");
  const kpiAvgHt = document.getElementById("kpiAvgHt");
  const kpiArea = document.getElementById("kpiArea");
  const dlKml = document.getElementById("dlKml");
  const dlGpkg = document.getElementById("dlGpkg");
  const dlGeojson = document.getElementById("dlGeojson");

  const inpApiUrl = document.getElementById("inpApiUrl");
  const inpMinArea = document.getElementById("inpMinArea");
  const inpMinHeight = document.getElementById("inpMinHeight");
  const inpCellSize = document.getElementById("inpCellSize");
  const inpMaxTiles = document.getElementById("inpMaxTiles");
  const inpYear = document.getElementById("inpYear");
  const chkRegularize = document.getElementById("chkRegularize");
  const chkCircles = document.getElementById("chkCircles");
  const chkBridges = document.getElementById("chkBridges");
  const chkContext = document.getElementById("chkContext");

  // Restore saved API URL
  inpApiUrl.value = localStorage.getItem("bc_lidar_api_url") || "";
  inpApiUrl.addEventListener("change", () => {
    localStorage.setItem("bc_lidar_api_url", inpApiUrl.value.trim().replace(/\/+$/, ""));
  });

  function getApiBase() {
    const custom = (inpApiUrl.value || "").trim().replace(/\/+$/, "");
    return custom || "";
  }

  // -------------------------------------------------------------------------
  // Geometry helpers (approximate area & tile estimate)
  // -------------------------------------------------------------------------
  function approxPolygonAreaSqKm(latLngs) {
    if (!latLngs || latLngs.length < 3) return 0;
    const meanLat = latLngs.reduce((s, p) => s + p.lat, 0) / latLngs.length;
    const mPerDegLat = 111132.0;
    const mPerDegLon = 111320.0 * Math.cos((meanLat * Math.PI) / 180.0);
    let area = 0;
    for (let i = 0; i < latLngs.length; i++) {
      const p1 = latLngs[i];
      const p2 = latLngs[(i + 1) % latLngs.length];
      area += p1.lng * mPerDegLon * (p2.lat * mPerDegLat) - p2.lng * mPerDegLon * (p1.lat * mPerDegLat);
    }
    return Math.abs(area) * 0.5 / 1e6;
  }

  function finalizeAoiPolygon(latLngs) {
    if (!latLngs || latLngs.length < 3) {
      aoiStatus.innerHTML = "Sketch was too small — tap <strong>Draw AOI</strong> to try again";
      return;
    }
    const ring = latLngs.map((ll) => [Number(ll.lng.toFixed(6)), Number(ll.lat.toFixed(6))]);
    ring.push(ring[0]);

    aoiGeoJSON = {
      type: "FeatureCollection",
      features: [
        {
          type: "Feature",
          properties: { name: "Mobile AOI" },
          geometry: { type: "Polygon", coordinates: [ring] },
        },
      ],
    };

    aoiLayerGroup.clearLayers();
    L.polygon(latLngs, {
      color: "#FCBA19",
      weight: 3,
      fillColor: "#003366",
      fillOpacity: 0.14,
      dashArray: "6,4",
    }).addTo(aoiLayerGroup);

    const areaKm2 = approxPolygonAreaSqKm(latLngs);
    const areaHa = areaKm2 * 100.0;
    const areaText = areaKm2 >= 1.0 ? `${areaKm2.toFixed(2)} km²` : `${areaHa.toFixed(1)} ha`;
    aoiStatus.innerHTML = `AOI ready (<strong>${areaText}</strong>) — tap <strong>Extract</strong>`;
    btnExtract.disabled = false;
  }

  // -------------------------------------------------------------------------
  // Freehand & Tap-Corners Polygon Drawing (Zero Edit Session!)
  // -------------------------------------------------------------------------
  function stopDrawing(keepPreview = false) {
    drawMode = null;
    isPointerDown = false;
    mapEl.classList.remove("drawing-active");
    drawBanner.classList.add("hidden");
    btnFinishPoly.classList.add("hidden");
    btnTapPoly.classList.remove("active");
    map.dragging.enable();
    map.touchZoom.enable();
    map.doubleClickZoom.enable();
    map.scrollWheelZoom.enable();
    if (!keepPreview && previewLayer) {
      aoiLayerGroup.removeLayer(previewLayer);
      previewLayer = null;
    }
  }

  function startFreehand() {
    stopDrawing();
    drawMode = "freehand";
    freehandPts = [];
    freehandLatLngs = [];
    mapEl.classList.add("drawing-active");
    drawBannerText.textContent = "Drag 1 finger (or mouse) to trace AOI";
    drawBanner.classList.remove("hidden");
    btnFinishPoly.classList.add("hidden");
    map.dragging.disable();
    map.touchZoom.disable();
    map.doubleClickZoom.disable();
  }

  function startTapPolygon() {
    stopDrawing();
    drawMode = "polygon";
    polyLatLngs = [];
    btnTapPoly.classList.add("active");
    mapEl.classList.add("drawing-active");
    drawBannerText.textContent = "Tap corners on map, then tap Finish";
    drawBanner.classList.remove("hidden");
    btnFinishPoly.classList.remove("hidden");
  }

  function pointFromEvent(ev) {
    const rect = mapEl.getBoundingClientRect();
    const clientX = ev.touches && ev.touches.length ? ev.touches[0].clientX : ev.clientX;
    const clientY = ev.touches && ev.touches.length ? ev.touches[0].clientY : ev.clientY;
    return L.point(clientX - rect.left, clientY - rect.top);
  }

  function onDrawStart(ev) {
    if (drawMode !== "freehand") return;
    if (ev.touches && ev.touches.length > 1) return;
    ev.preventDefault();
    isPointerDown = true;
    aoiLayerGroup.clearLayers();
    freehandPts = [];
    freehandLatLngs = [];

    const pt = pointFromEvent(ev);
    const ll = map.containerPointToLatLng(pt);
    freehandPts.push(pt);
    freehandLatLngs.push(ll);

    previewLayer = L.polyline(freehandLatLngs, {
      color: "#FCBA19",
      weight: 4,
      opacity: 0.95,
    }).addTo(aoiLayerGroup);
  }

  function onDrawMove(ev) {
    if (drawMode !== "freehand" || !isPointerDown) return;
    ev.preventDefault();
    const pt = pointFromEvent(ev);
    const last = freehandPts[freehandPts.length - 1];
    if (last && pt.distanceTo(last) < 6) return;

    const ll = map.containerPointToLatLng(pt);
    freehandPts.push(pt);
    freehandLatLngs.push(ll);
    if (previewLayer) previewLayer.setLatLngs(freehandLatLngs);
  }

  function onDrawEnd(ev) {
    if (drawMode !== "freehand" || !isPointerDown) return;
    ev.preventDefault();
    const pts = freehandLatLngs.slice();
    stopDrawing();
    finalizeAoiPolygon(pts);
  }

  mapEl.addEventListener("mousedown", onDrawStart);
  window.addEventListener("mousemove", onDrawMove);
  window.addEventListener("mouseup", onDrawEnd);
  mapEl.addEventListener("touchstart", onDrawStart, { passive: false });
  mapEl.addEventListener("touchmove", onDrawMove, { passive: false });
  mapEl.addEventListener("touchend", onDrawEnd, { passive: false });

  map.on("click", (e) => {
    if (drawMode !== "polygon") return;
    polyLatLngs.push(e.latlng);
    if (previewLayer) aoiLayerGroup.removeLayer(previewLayer);
    previewLayer = L.polygon(polyLatLngs, {
      color: "#FCBA19",
      weight: 3,
      fillColor: "#003366",
      fillOpacity: 0.16,
    }).addTo(aoiLayerGroup);
    drawBannerText.textContent = `${polyLatLngs.length} corner(s) placed — tap Finish`;
  });

  btnDrawFreehand.addEventListener("click", startFreehand);
  btnTapPoly.addEventListener("click", () => {
    if (drawMode === "polygon") stopDrawing();
    else startTapPolygon();
  });
  btnFinishPoly.addEventListener("click", () => {
    const pts = polyLatLngs.slice();
    stopDrawing();
    finalizeAoiPolygon(pts);
  });
  btnCancelDraw.addEventListener("click", () => stopDrawing());

  btnClear.addEventListener("click", () => {
    stopDrawing();
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    aoiGeoJSON = null;
    activeJobId = null;
    aoiLayerGroup.clearLayers();
    resultLayerGroup.clearLayers();
    btnExtract.disabled = true;
    progressPanel.classList.add("hidden");
    resultsPanel.classList.add("hidden");
    aoiStatus.innerHTML = "Tap <strong>Draw AOI</strong> to sketch an area in BC";
  });

  // -------------------------------------------------------------------------
  // Basemap Switcher & GPS Locate
  // -------------------------------------------------------------------------
  btnBasemap.addEventListener("click", () => {
    map.removeLayer(basemaps[activeBasemapIdx].layer);
    activeBasemapIdx = (activeBasemapIdx + 1) % basemaps.length;
    basemaps[activeBasemapIdx].layer.addTo(map);
    basemapLabel.textContent = basemaps[activeBasemapIdx].name;
  });

  btnLocate.addEventListener("click", () => {
    if (!navigator.geolocation) {
      alert("Geolocation is not supported by this browser.");
      return;
    }
    btnLocate.disabled = true;
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        btnLocate.disabled = false;
        const { latitude, longitude, accuracy } = pos.coords;
        gpsLayerGroup.clearLayers();
        L.circle([latitude, longitude], {
          radius: Math.min(accuracy || 30, 250),
          color: "#1A5A96",
          fillColor: "#1A5A96",
          fillOpacity: 0.15,
          weight: 1.5,
        }).addTo(gpsLayerGroup);
        L.circleMarker([latitude, longitude], {
          radius: 7,
          color: "#FFFFFF",
          weight: 2.5,
          fillColor: "#1A5A96",
          fillOpacity: 1,
        }).addTo(gpsLayerGroup);
        map.setView([latitude, longitude], Math.max(map.getZoom(), 15));
      },
      (err) => {
        btnLocate.disabled = false;
        alert(`Could not get GPS location: ${err.message}`);
      },
      { enableHighAccuracy: true, timeout: 10000 }
    );
  });

  // -------------------------------------------------------------------------
  // Settings Modal & Server Health Test
  // -------------------------------------------------------------------------
  btnSettings.addEventListener("click", () => settingsModal.classList.remove("hidden"));
  btnCloseSettings.addEventListener("click", () => {
    localStorage.setItem("bc_lidar_api_url", inpApiUrl.value.trim().replace(/\/+$/, ""));
    settingsModal.classList.add("hidden");
  });
  settingsModal.addEventListener("click", (e) => {
    if (e.target === settingsModal) settingsModal.classList.add("hidden");
  });

  btnTestServer.addEventListener("click", async () => {
    serverStatusText.textContent = "Checking...";
    serverStatusText.style.color = "#5F6368";
    try {
      const resp = await fetch(`${getApiBase()}/api/health`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      serverStatusText.textContent = `Connected (${data.engine || "OK"})`;
      serverStatusText.style.color = "#2E8540";
    } catch (err) {
      serverStatusText.textContent = `Offline (${err.message})`;
      serverStatusText.style.color = "#D8292F";
    }
  });

  // -------------------------------------------------------------------------
  // Job Submission, Polling & Interactive Result Rendering
  // -------------------------------------------------------------------------
  function heightColor(ht) {
    if (ht == null || isNaN(ht)) return "#1A5A96";
    if (ht < 4.5) return "#FCBA19"; // sheds / small outbuildings
    if (ht < 8.5) return "#E67E22"; // single/two-storey homes
    return "#D8292F"; // tall commercial / barns / multi-storey
  }

  function renderBuildings(geojson) {
    resultLayerGroup.clearLayers();
    const features = (geojson && geojson.features) || [];

    let htSum = 0;
    let htCount = 0;
    let areaSum = 0;

    const layer = L.geoJSON(geojson, {
      style: (feat) => {
        const p = feat.properties || {};
        const col = heightColor(p.Bldg_Ht);
        return {
          color: "#003366",
          weight: 1.5,
          fillColor: col,
          fillOpacity: 0.55,
        };
      },
      onEachFeature: (feat, lyr) => {
        const p = feat.properties || {};
        if (typeof p.Area_SqM === "number") areaSum += p.Area_SqM;
        if (typeof p.Bldg_Ht === "number") {
          htSum += p.Bldg_Ht;
          htCount += 1;
        }
        const rows = [
          ["Area", p.Area_SqM != null ? `${p.Area_SqM} m²` : "—"],
          ["Perimeter", p.Perim_M != null ? `${p.Perim_M} m` : "—"],
          ["Shape", p.Shape_Type || "POLYGON"],
          ["Peak Height", p.Bldg_Ht != null ? `${p.Bldg_Ht} m` : "—"],
          ["Mean Height", p.Mean_Ht != null ? `${p.Mean_Ht} m` : "—"],
          ["Ground Z", p.Ground_Z != null ? `${p.Ground_Z} m` : "—"],
          ["Roof Max Z", p.Roof_MaxZ != null ? `${p.Roof_MaxZ} m` : "—"],
        ];
        const htmlRows = rows.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join("");
        lyr.bindPopup(
          `<div class="bldg-popup"><h4>Building #${p.BLDG_ID || ""}</h4><table>${htmlRows}</table></div>`
        );
      },
    }).addTo(resultLayerGroup);

    kpiCount.textContent = features.length.toLocaleString();
    kpiAvgHt.textContent = htCount > 0 ? `${(htSum / htCount).toFixed(1)} m` : "—";
    kpiArea.textContent =
      areaSum >= 10000 ? `${(areaSum / 10000).toFixed(2)} ha` : `${Math.round(areaSum).toLocaleString()} m²`;

    const base = getApiBase();
    dlKml.href = `${base}/api/jobs/${activeJobId}/download/kml`;
    dlGpkg.href = `${base}/api/jobs/${activeJobId}/download/gpkg`;
    dlGeojson.href = `${base}/api/jobs/${activeJobId}/download/geojson`;
    resultsPanel.classList.remove("hidden");

    if (features.length > 0 && layer.getBounds().isValid()) {
      map.fitBounds(layer.getBounds().pad(0.15));
    }
  }

  async function pollJob(jobId) {
    try {
      const resp = await fetch(`${getApiBase()}/api/jobs/${jobId}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const job = await resp.json();

      const pct = Math.max(5, Math.min(100, Number(job.progress || 0)));
      progressStage.textContent = job.stage || job.status;
      progressPct.textContent = `${pct}%`;
      progressFill.style.width = `${pct}%`;
      if (job.last_log) progressLog.textContent = job.last_log;

      if (job.status === "completed") {
        clearInterval(pollTimer);
        pollTimer = null;
        btnExtract.disabled = false;
        btnDrawFreehand.disabled = false;

        const gResp = await fetch(`${getApiBase()}/api/jobs/${jobId}/download/geojson`);
        if (!gResp.ok) throw new Error("Failed to fetch resulting GeoJSON.");
        const gj = await gResp.json();
        renderBuildings(gj);
        progressPanel.classList.add("hidden");
        aoiStatus.innerHTML = `Extracted <strong>${(gj.features || []).length}</strong> building(s) — tap any roof for details`;
      } else if (job.status === "failed") {
        clearInterval(pollTimer);
        pollTimer = null;
        btnExtract.disabled = false;
        btnDrawFreehand.disabled = false;
        progressStage.textContent = "Extraction failed";
        progressFill.style.width = "100%";
        progressFill.style.background = "#D8292F";
        progressLog.textContent = job.error || "Unknown server error.";
      }
    } catch (err) {
      progressLog.textContent = `Polling warning: ${err.message}`;
    }
  }

  btnExtract.addEventListener("click", async () => {
    if (!aoiGeoJSON) return;

    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }

    resultsPanel.classList.add("hidden");
    progressPanel.classList.remove("hidden");
    progressFill.style.background = "";
    progressFill.style.width = "8%";
    progressPct.textContent = "8%";
    progressStage.textContent = "Submitting AOI to server...";
    progressLog.textContent = "Discovering overlapping BC LidarBC tiles...";

    btnExtract.disabled = true;
    btnDrawFreehand.disabled = true;

    const payload = {
      aoi_geojson: aoiGeoJSON,
      min_area: Number(inpMinArea.value || 10),
      min_height: Number(inpMinHeight.value || 2.0),
      cell_size: Number(inpCellSize.value || 0.5),
      max_download_tiles: Number(inpMaxTiles.value || 12),
      lidarbc_year: (inpYear.value || "").trim() || null,
      regularize: chkRegularize.checked,
      detect_circles: chkCircles.checked,
      bridge_filter: chkBridges.checked,
      context_filter: chkContext.checked,
    };

    try {
      const resp = await fetch(`${getApiBase()}/api/jobs`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        const errText = await resp.text();
        throw new Error(`HTTP ${resp.status}: ${errText}`);
      }
      const data = await resp.json();
      activeJobId = data.job_id;
      progressStage.textContent = "Queued on worker...";
      pollTimer = setInterval(() => pollJob(activeJobId), 2000);
      pollJob(activeJobId);
    } catch (err) {
      btnExtract.disabled = false;
      btnDrawFreehand.disabled = false;
      progressStage.textContent = "Could not reach server";
      progressFill.style.background = "#D8292F";
      progressLog.textContent = `${err.message} — open Settings (⚙) to configure Processing Server URL.`;
    }
  });
})();
