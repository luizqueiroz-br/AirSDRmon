(() => {
  "use strict";

  const state = {
    mode: "adsb",
    homeLat: -23.5505,
    homeLon: -46.6333,
    adsbGain: 49.6,
    tcpPort: 30002,
    selectedIcao: null,
    aircraft: [],
    frequencies: [],
    recordings: [],
    pickingLocation: false,
    audioActive: false,
    audioMuted: false,
    audioVolume: 0.8,
    audioCtx: null,
    gainNode: null,
    audioWs: null,
    audioNextTime: 0,
    telemetryWs: null,
    spectrum: new Array(256).fill(-90),
    squelchDb: -35,
    currentFreqMhz: 118.4,
    scannerEnabled: false,
    logs: [],
    logIds: new Set(),
    logFilter: "all",
    logPaused: false,
    radar: {
      effects_enabled: true,
      sweep_enabled: true,
      sweep_rpm: 6.0,
      ping_enabled: true,
      vector_enabled: true,
      smooth_motion: true,
      theme: "cyan",
      polar_enabled: false,
    },
    weather: {
      enabled: true,
      refresh_minutes: 10,
      clouds_enabled: false,
      clouds_opacity: 0.45,
      rain_radar_enabled: true,
      rain_radar_opacity: 0.55,
      inmet_alerts_enabled: true,
      inmet_regional_only: false,
      inmet_radius_km: 250,
      inmet_include_future: true,
      airports_enabled: true,
    },
    alerts: {
      emergency_enabled: true,
      proximity_enabled: true,
      proximity_km: 15.0,
      proximity_max_alt_ft: 5000,
      military_enabled: true,
      sound_enabled: true,
    },
    history: {
      log_enabled: true,
      show_routes_on_map: true,
      max_flights_display: 100,
    },
    historyFlights: [],
    selectedHistoryIcao: null,
    lastHistoryCount: -1,
    seenAlertIds: new Set(),
    airports: [],
    weatherBundle: null,
    lastWeatherUpdatedAt: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  function showToast(msg, isError = false, ms = 3600) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden", "toast-error");
    if (isError) el.classList.add("toast-error");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add("hidden"), ms);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
    if (!res.ok) {
      throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  // -------------------- Leaflet Radar Map --------------------
  if (typeof L === "undefined") {
    showToast("Biblioteca de mapa (Leaflet) não foi carregada.", true, 8000);
    throw new Error("Leaflet not loaded");
  }

  // Built-in offline aeronautical radar grid layer (zero internet required)
  const OfflineGridLayer = L.GridLayer.extend({
    createTile(coords) {
      const tile = document.createElement("canvas");
      const size = this.getTileSize();
      tile.width = size.x;
      tile.height = size.y;
      const ctx = tile.getContext("2d");
      ctx.fillStyle = "#091018";
      ctx.fillRect(0, 0, size.x, size.y);

      ctx.strokeStyle = "rgba(56, 189, 248, 0.09)";
      ctx.lineWidth = 1;
      for (let i = 0; i <= 4; i++) {
        const pos = Math.round((size.x / 4) * i) + 0.5;
        ctx.beginPath();
        ctx.moveTo(pos, 0);
        ctx.lineTo(pos, size.y);
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(0, pos);
        ctx.lineTo(size.x, pos);
        ctx.stroke();
      }
      ctx.strokeStyle = "rgba(56, 189, 248, 0.22)";
      ctx.strokeRect(0.5, 0.5, size.x - 1, size.y - 1);
      return tile;
    },
  });

  const tileLayers = {
    dark: L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      className: "osm-dark-tiles",
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }),
    streets: L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }),
    sat: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
      attribution: "Tiles &copy; Esri",
      maxZoom: 18,
    }),
    grid: new OfflineGridLayer({ maxZoom: 19 }),
  };

  const map = L.map("map", {
    center: [state.homeLat, state.homeLon],
    zoom: 9,
    zoomControl: true,
    layers: [tileLayers.dark],
  });

  let activeTileKey = "dark";
  let tileLoadedByKey = { dark: false, streets: false, sat: false, grid: true };
  let tileErrorCount = { dark: 0, streets: 0, sat: 0 };

  function setFallbackPill(text) {
    const pill = $("mapFallbackPill");
    if (!pill) return;
    if (text) {
      pill.textContent = text;
      pill.classList.remove("hidden");
    } else {
      pill.classList.add("hidden");
    }
  }

  function switchBaseLayer(key, reason = "") {
    if (!tileLayers[key]) return;
    if (activeTileKey !== key) {
      map.removeLayer(tileLayers[activeTileKey]);
      tileLayers[key].addTo(map);
      activeTileKey = key;
    }
    document.querySelectorAll(".map-layer-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.layer === key);
    });
    setFallbackPill(reason);
  }

  tileLayers.dark.on("tileload", () => {
    tileLoadedByKey.dark = true;
    tileErrorCount.dark = 0;
    if (activeTileKey === "dark") setFallbackPill("");
  });
  tileLayers.dark.on("tileerror", () => {
    if (activeTileKey !== "dark" || tileLoadedByKey.dark) return;
    tileErrorCount.dark += 1;
    if (tileErrorCount.dark >= 4) {
      switchBaseLayer("grid", "Sem internet: grade radar offline");
      showToast("Servidores de mapa indisponíveis — exibindo grade radar offline.", true, 5000);
    }
  });

  tileLayers.streets.on("tileload", () => {
    tileLoadedByKey.streets = true;
    tileErrorCount.streets = 0;
    if (activeTileKey === "streets") setFallbackPill("");
  });
  tileLayers.streets.on("tileerror", () => {
    if (activeTileKey !== "streets" || tileLoadedByKey.streets) return;
    tileErrorCount.streets += 1;
    if (tileErrorCount.streets >= 4) {
      switchBaseLayer("grid", "Sem internet: grade radar offline");
      showToast("Servidores de mapa indisponíveis — exibindo grade radar offline.", true, 5000);
    }
  });

  tileLayers.sat.on("tileload", () => {
    tileLoadedByKey.sat = true;
    tileErrorCount.sat = 0;
    if (activeTileKey === "sat") setFallbackPill("");
  });

  document.querySelectorAll(".map-layer-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.layer;
      if (!tileLayers[key]) return;
      switchBaseLayer(key, "");
    });
  });

  const mapPaneEl = document.querySelector(".map-pane");
  if (typeof ResizeObserver !== "undefined" && mapPaneEl) {
    const ro = new ResizeObserver(() => map.invalidateSize());
    ro.observe(mapPaneEl);
  }
  window.addEventListener("resize", () => map.invalidateSize());

  let homeMarker = null;
  let rangeRings = [];
  const acMarkers = new Map();
  const acTrails = new Map();
  const visualPlanes = new Map(); // icao -> smooth interpolated visual state

  // Three.js WebGL Radar FX Overlay
  const radarFx = typeof window.AirSDRRadarFX === "function"
    ? new window.AirSDRRadarFX(map, $("radarFxCanvas"))
    : null;
  if (radarFx) {
    radarFx.setConfig(state.radar);
    radarFx.setHome(state.homeLat, state.homeLon);
  }

  function applyRadarConfig(cfg) {
    if (!cfg) return;
    state.radar = { ...state.radar, ...cfg };
    if (radarFx) radarFx.setConfig(state.radar);
    const fxBtn = $("btnToggleRadarFx");
    if (fxBtn) fxBtn.classList.toggle("active", Boolean(state.radar.effects_enabled));
  }

  const btnFxQuick = $("btnToggleRadarFx");
  if (btnFxQuick) {
    btnFxQuick.addEventListener("click", async () => {
      const next = !state.radar.effects_enabled;
      applyRadarConfig({ effects_enabled: next });
      try {
        await api("/api/config", {
          method: "POST",
          body: JSON.stringify({ radar: { effects_enabled: next } }),
        });
      } catch {}
    });
  }

  function drawHomeAndRings() {
    if (homeMarker) map.removeLayer(homeMarker);
    rangeRings.forEach((r) => map.removeLayer(r));
    rangeRings = [];
    if (radarFx) radarFx.setHome(state.homeLat, state.homeLon);

    const homeIcon = L.divIcon({
      className: "",
      html: `<div class="home-dot" title="Antena receptora"></div>`,
      iconSize: [12, 12],
      iconAnchor: [6, 6],
    });
    homeMarker = L.marker([state.homeLat, state.homeLon], { icon: homeIcon, zIndexOffset: 500 }).addTo(map);

    [25, 50, 100, 200].forEach((km) => {
      const circle = L.circle([state.homeLat, state.homeLon], {
        radius: km * 1000,
        color: "#38bdf8",
        weight: 1,
        opacity: 0.25,
        dashArray: km === 100 ? "4 4" : "2 6",
        fill: false,
        interactive: false,
      }).addTo(map);
      rangeRings.push(circle);
    });
  }

  function altColor(alt) {
    if (alt == null) return "#94a3b8";
    if (alt < 5000) return "#f59e0b";
    if (alt < 15000) return "#10b981";
    if (alt < 30000) return "#38bdf8";
    return "#a78bfa";
  }

  function buildPlaneIcon(ac, isSelected, isStale) {
    const hdg = Number.isFinite(ac.heading_deg) ? ac.heading_deg : 0;
    const color = isSelected ? "#fde047" : altColor(ac.alt_ft);
    const label = ac.callsign || ac.icao;
    const fl = ac.alt_ft != null ? `FL${Math.round(ac.alt_ft / 100).toString().padStart(3, "0")}` : "---";
    return L.divIcon({
      className: "",
      iconSize: [24, 24],
      iconAnchor: [12, 12],
      html: `
        <div class="ac-marker-wrap ${isStale ? "stale" : ""}">
          <svg viewBox="0 0 24 24" width="22" height="22" style="transform: rotate(${hdg}deg); filter: drop-shadow(0 0 3px rgba(0,0,0,0.85));">
            <path fill="${color}" stroke="#061018" stroke-width="0.9"
              d="M12 2L14 8.5L21 13L21 15L14 13L13.5 18.5L16.5 20.5L16.5 22L12 20.8L7.5 22L7.5 20.5L10.5 18.5L10 13L3 15L3 13L10 8.5Z"/>
          </svg>
          <div class="ac-tag">${label}<br>${fl}</div>
        </div>
      `,
    });
  }

  function shortestAngleDelta(fromDeg, toDeg) {
    let d = ((toDeg - fromDeg + 540) % 360) - 180;
    if (d < -180) d += 360;
    return d;
  }

  function updateMarkerDom(markerObj, ac, headingDeg, isSelected, isStale) {
    const el = markerObj.getElement();
    if (!el) return;
    const wrap = el.querySelector(".ac-marker-wrap");
    if (wrap) wrap.classList.toggle("stale", isStale);
    const svg = el.querySelector("svg");
    if (svg) svg.style.transform = `rotate(${headingDeg}deg)`;
    const path = el.querySelector("path");
    if (path) path.setAttribute("fill", isSelected ? "#fde047" : altColor(ac.alt_ft));
    const tag = el.querySelector(".ac-tag");
    if (tag) {
      const label = ac.callsign || ac.icao;
      const fl = ac.alt_ft != null ? `FL${Math.round(ac.alt_ft / 100).toString().padStart(3, "0")}` : "---";
      const txt = `${label}\n${fl}`;
      if (tag.dataset.txt !== txt) {
        tag.dataset.txt = txt;
        tag.innerHTML = `${label}<br>${fl}`;
      }
    }
  }

  function updateAircraftOnMap(list) {
    const seen = new Set();
    const isStandby = state.mode === "audio";
    const nowMs = performance.now();

    for (const ac of list) {
      if (ac.lat == null || ac.lon == null) continue;
      seen.add(ac.icao);
      const isSelected = ac.icao === state.selectedIcao;
      const isStale = isStandby || ac.age_sec > 30;
      const targetHdg = Number.isFinite(ac.heading_deg) ? ac.heading_deg : 0;

      if (!visualPlanes.has(ac.icao)) {
        visualPlanes.set(ac.icao, {
          icao: ac.icao,
          lat: ac.lat,
          lon: ac.lon,
          targetLat: ac.lat,
          targetLon: ac.lon,
          heading: targetHdg,
          targetHeading: targetHdg,
          speedKts: ac.speed_kts || 0,
          altFt: ac.alt_ft,
          lastFixMs: nowMs,
          ageSec: ac.age_sec || 0,
          ac,
          isStale,
        });
        // Acquisition ping when a new real aircraft enters the radar
        if (radarFx && !isStale) radarFx.triggerPing(ac.lat, ac.lon, true);
      } else {
        const vp = visualPlanes.get(ac.icao);
        const moved = Math.abs(vp.targetLat - ac.lat) > 0.00001 || Math.abs(vp.targetLon - ac.lon) > 0.00001;
        vp.targetLat = ac.lat;
        vp.targetLon = ac.lon;
        vp.targetHeading = targetHdg;
        vp.speedKts = ac.speed_kts || 0;
        vp.altFt = ac.alt_ft;
        vp.ageSec = ac.age_sec || 0;
        vp.ac = ac;
        vp.isStale = isStale;
        if (moved) vp.lastFixMs = nowMs;
      }

      if (acMarkers.has(ac.icao)) {
        const m = acMarkers.get(ac.icao);
        const vp = visualPlanes.get(ac.icao);
        updateMarkerDom(m, ac, vp.heading, isSelected, isStale);
      } else {
        const icon = buildPlaneIcon(ac, isSelected, isStale);
        const m = L.marker([ac.lat, ac.lon], { icon }).addTo(map);
        m.on("click", () => {
          selectAircraft(ac.icao, false);
          if (radarFx) radarFx.triggerPing(ac.lat, ac.lon, true);
        });
        acMarkers.set(ac.icao, m);
      }

      if (Array.isArray(ac.trail) && ac.trail.length > 1) {
        const pts = ac.trail.map((p) => [p[0], p[1]]);
        const color = isSelected ? "#fde047" : altColor(ac.alt_ft);
        if (acTrails.has(ac.icao)) {
          const line = acTrails.get(ac.icao);
          line.setLatLngs(pts);
          line.setStyle({ color, opacity: isSelected ? 0.9 : 0.35, weight: isSelected ? 2.5 : 1.5 });
        } else {
          const line = L.polyline(pts, {
            color,
            weight: isSelected ? 2.5 : 1.5,
            opacity: isSelected ? 0.9 : 0.35,
            interactive: false,
          }).addTo(map);
          acTrails.set(ac.icao, line);
        }
      }
    }

    for (const [icao, m] of acMarkers.entries()) {
      if (!seen.has(icao)) {
        map.removeLayer(m);
        acMarkers.delete(icao);
        visualPlanes.delete(icao);
      }
    }
    for (const [icao, line] of acTrails.entries()) {
      if (!seen.has(icao)) {
        map.removeLayer(line);
        acTrails.delete(icao);
      }
    }
  }

  // 60 FPS smooth dead-reckoning + Three.js radar render loop
  let lastFrameMs = performance.now();
  function animationTick(nowMs) {
    const dt = Math.min(0.1, Math.max(0.001, (nowMs - lastFrameMs) / 1000));
    lastFrameMs = nowMs;

    const smooth = Boolean(state.radar.smooth_motion);
    const fxList = [];

    for (const [icao, vp] of visualPlanes.entries()) {
      let goalLat = vp.targetLat;
      let goalLon = vp.targetLon;

      if (smooth && !vp.isStale && vp.speedKts > 20 && vp.ageSec < 12) {
        // Gentle dead-reckoning up to 5s forward from last real ADS-B fix
        const sinceFixSec = Math.min(5.0, (nowMs - vp.lastFixMs) / 1000);
        const distKm = (vp.speedKts * 1.852 / 3600) * sinceFixSec;
        const hdgRad = (vp.targetHeading * Math.PI) / 180;
        const dLat = (Math.cos(hdgRad) * distKm) / 111.32;
        const lonScale = Math.max(0.15, Math.cos((vp.targetLat * Math.PI) / 180));
        const dLon = (Math.sin(hdgRad) * distKm) / (111.32 * lonScale);
        goalLat = vp.targetLat + dLat;
        goalLon = vp.targetLon + dLon;
      }

      if (smooth) {
        const kPos = Math.min(1, dt * 4.5);
        const kHdg = Math.min(1, dt * 5.0);
        vp.lat += (goalLat - vp.lat) * kPos;
        vp.lon += (goalLon - vp.lon) * kPos;
        vp.heading = (vp.heading + shortestAngleDelta(vp.heading, vp.targetHeading) * kHdg + 360) % 360;
      } else {
        vp.lat = vp.targetLat;
        vp.lon = vp.targetLon;
        vp.heading = vp.targetHeading;
      }

      const m = acMarkers.get(icao);
      if (m) {
        m.setLatLng([vp.lat, vp.lon]);
        const el = m.getElement();
        if (el) {
          const svg = el.querySelector("svg");
          if (svg) svg.style.transform = `rotate(${vp.heading.toFixed(1)}deg)`;
        }
      }

      fxList.push({
        icao,
        lat: vp.lat,
        lon: vp.lon,
        heading: vp.heading,
        speedKts: vp.speedKts,
        ageSec: vp.ageSec,
        isEmergency: ["7700", "7600", "7500"].includes(String(vp.ac?.squawk || "")),
      });
    }

    if (radarFx) {
      radarFx.setAircraft(fxList, state.selectedIcao);
      radarFx.render(dt);
    }

    requestAnimationFrame(animationTick);
  }
  requestAnimationFrame(animationTick);

  map.on("move zoom resize", () => {
    if (radarFx) radarFx.render(0);
  });

  function selectAircraft(icao, pan = false) {
    state.selectedIcao = icao;
    const ac = state.aircraft.find((a) => a.icao === icao);
    if (!ac) {
      $("aircraftCard").classList.add("hidden");
      return;
    }
    renderAircraftCard(ac);
    updateAircraftOnMap(state.aircraft);
    renderAircraftTable(state.aircraft);
    if (pan && ac.lat != null && ac.lon != null) {
      map.panTo([ac.lat, ac.lon], { animate: true });
    }
  }

  function renderAircraftCard(ac) {
    $("aircraftCard").classList.remove("hidden");
    $("cardCallsign").textContent = ac.callsign || ac.icao;
    $("cardIcao").textContent = `ICAO ${ac.icao}${ac.country ? " • " + ac.country : ""}`;
    const milBadge = $("cardMilBadge");
    if (milBadge) milBadge.classList.toggle("hidden", !ac.is_military);
    const airEl = $("cardAirline");
    if (airEl) airEl.textContent = ac.airline || "";
    $("cardAlt").textContent = ac.alt_ft != null ? `${ac.alt_ft.toLocaleString("pt-BR")} ft` : "---";
    $("cardSpeed").textContent = ac.speed_kts != null ? `${ac.speed_kts} kt` : "---";
    $("cardHeading").textContent = ac.heading_deg != null ? `${Math.round(ac.heading_deg)}°` : "---";
    const vr = ac.vrate_fpm;
    $("cardVrate").textContent = vr != null ? `${vr > 0 ? "+" : ""}${vr} fpm` : "---";
    $("cardDist").textContent = ac.distance_km != null ? `${ac.distance_km.toFixed(1)} km` : "---";
    $("cardBearing").textContent = ac.bearing_deg != null ? `${Math.round(ac.bearing_deg)}°` : "---";
    $("cardSquawk").textContent = ac.squawk || "---";
    $("cardSignal").textContent = ac.signal_db != null ? `${ac.signal_db} dB` : "---";
    $("cardCoords").textContent = ac.lat != null ? `${ac.lat.toFixed(4)}, ${ac.lon.toFixed(4)}` : "--";
    $("cardAge").textContent = `${ac.age_sec ?? 0}s atrás`;
  }

  function renderAircraftTable(list) {
    $("tabAircraftCount").textContent = list.length;
    const tbody = $("acTableBody");
    const isStandby = state.mode === "audio";
    tbody.innerHTML = list
      .slice(0, 60)
      .map((ac) => {
        const cls = [
          ac.icao === state.selectedIcao ? "selected" : "",
          isStandby || ac.age_sec > 30 ? "stale" : "",
        ].join(" ");
        return `
          <tr class="${cls}" data-icao="${ac.icao}">
            <td class="mono"><strong>${ac.callsign || ac.icao}</strong><br><span style="color:var(--muted);font-size:10px">${ac.icao}</span></td>
            <td class="mono">${ac.alt_ft != null ? ac.alt_ft.toLocaleString("pt-BR") : "---"}</td>
            <td class="mono">${ac.speed_kts != null ? ac.speed_kts : "---"}</td>
            <td class="mono">${ac.distance_km != null ? ac.distance_km.toFixed(0) + " km" : "---"}</td>
            <td class="mono">${ac.age_sec ?? 0}s</td>
          </tr>
        `;
      })
      .join("");
    tbody.querySelectorAll("tr").forEach((tr) => {
      tr.addEventListener("click", () => selectAircraft(tr.dataset.icao, true));
    });
  }

  $("btnCloseCard").addEventListener("click", () => {
    state.selectedIcao = null;
    $("aircraftCard").classList.add("hidden");
    updateAircraftOnMap(state.aircraft);
    renderAircraftTable(state.aircraft);
  });

  // Map click picker for home location
  map.on("click", async (e) => {
    if (!state.pickingLocation) return;
    state.pickingLocation = false;
    $("pickLocationBanner").classList.add("hidden");
    const lat = Number(e.latlng.lat.toFixed(5));
    const lon = Number(e.latlng.lng.toFixed(5));
    try {
      await api("/api/config", { method: "POST", body: JSON.stringify({ home_lat: lat, home_lon: lon }) });
      state.homeLat = lat;
      state.homeLon = lon;
      drawHomeAndRings();
      showToast(`Antena definida em ${lat.toFixed(4)}, ${lon.toFixed(4)}`);
    } catch (err) {
      showToast(`Erro ao salvar localização: ${err.message}`, true);
    }
  });

  $("btnCancelPick").addEventListener("click", () => {
    state.pickingLocation = false;
    $("pickLocationBanner").classList.add("hidden");
  });

  // -------------------- Spectrum Canvas --------------------
  const specCanvas = $("spectrumCanvas");
  const specCtx = specCanvas.getContext("2d");

  function drawSpectrum(bins, squelchDb) {
    const w = specCanvas.width;
    const h = specCanvas.height;
    specCtx.fillStyle = "#080e16";
    specCtx.fillRect(0, 0, w, h);

    // Subtle grid lines
    specCtx.strokeStyle = "rgba(56, 189, 248, 0.12)";
    specCtx.lineWidth = 1;
    for (let db = -80; db <= -20; db += 20) {
      const y = h - ((db + 100) / 100) * h;
      specCtx.beginPath();
      specCtx.moveTo(0, y);
      specCtx.lineTo(w, y);
      specCtx.stroke();
    }

    // Center tuned frequency line
    specCtx.strokeStyle = "rgba(245, 158, 11, 0.5)";
    specCtx.beginPath();
    specCtx.moveTo(w / 2, 0);
    specCtx.lineTo(w / 2, h);
    specCtx.stroke();

    // Squelch threshold line
    const sqY = h - ((Math.max(-100, Math.min(0, squelchDb)) + 100) / 100) * h;
    specCtx.strokeStyle = "rgba(253, 224, 71, 0.55)";
    specCtx.setLineDash([4, 4]);
    specCtx.beginPath();
    specCtx.moveTo(0, sqY);
    specCtx.lineTo(w, sqY);
    specCtx.stroke();
    specCtx.setLineDash([]);

    if (!Array.isArray(bins) || bins.length < 2) return;

    specCtx.beginPath();
    const step = w / (bins.length - 1);
    for (let i = 0; i < bins.length; i++) {
      const v = Math.max(-100, Math.min(0, bins[i]));
      const x = i * step;
      const y = h - ((v + 100) / 100) * h;
      if (i === 0) specCtx.moveTo(x, y);
      else specCtx.lineTo(x, y);
    }
    specCtx.strokeStyle = "#38bdf8";
    specCtx.lineWidth = 1.5;
    specCtx.stroke();

    specCtx.lineTo(w, h);
    specCtx.lineTo(0, h);
    specCtx.closePath();
    const grad = specCtx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, "rgba(56, 189, 248, 0.34)");
    grad.addColorStop(1, "rgba(56, 189, 248, 0.02)");
    specCtx.fillStyle = grad;
    specCtx.fill();
  }

  // -------------------- Mode Switching --------------------
  function updateHwErrorBanner(status) {
    const banner = $("hwErrorBanner");
    const textEl = $("hwErrorText");
    if (!banner || !textEl) return;
    const msg =
      (status && status.transition_error) ||
      (status && status.adsb && status.adsb.error) ||
      (status && status.audio && status.audio.error) ||
      "";
    if (msg) {
      textEl.textContent = msg;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  function updateModeUI(mode) {
    state.mode = mode;
    document.querySelectorAll(".mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === mode);
    });
    $("standbyBanner").classList.toggle("hidden", mode !== "audio");
  }

  async function switchMode(newMode) {
    try {
      const status = await api("/api/mode", {
        method: "POST",
        body: JSON.stringify({ mode: newMode }),
      });
      applyHardwareStatus(status.hardware);
      updateModeUI(status.mode);
      updateHwErrorBanner(status);
      if (status.transition_error) {
        showToast(status.transition_error, true, 5000);
      } else {
        const names = {
          adsb: "ADS-B 1090 MHz",
          audio: "Rádio VHF AM",
          dual: "Dual SDR",
          adsb_tcp: "ADS-B TCP (dump1090)",
        };
        showToast(`Modo ativo: ${names[status.mode] || status.mode}`);
      }
    } catch (err) {
      showToast(`Erro ao trocar modo: ${err.message}`, true);
    }
  }

  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchMode(btn.dataset.mode));
  });
  $("btnBackToAdsb").addEventListener("click", () => switchMode("adsb"));

  // -------------------- VHF Audio WebSocket Player --------------------
  function startAudioPlayback() {
    if (state.audioActive) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      showToast("Navegador não suporta Web Audio API.", true);
      return;
    }
    state.audioCtx = new AudioCtx();
    state.gainNode = state.audioCtx.createGain();
    state.gainNode.gain.value = state.audioMuted ? 0 : state.audioVolume;
    state.gainNode.connect(state.audioCtx.destination);
    state.audioNextTime = state.audioCtx.currentTime + 0.08;

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/audio`);
    ws.binaryType = "arraybuffer";
    ws.onmessage = (ev) => {
      if (!state.audioCtx || !(ev.data instanceof ArrayBuffer)) return;
      const int16 = new Int16Array(ev.data);
      if (!int16.length) return;
      const f32 = new Float32Array(int16.length);
      for (let i = 0; i < int16.length; i++) f32[i] = int16[i] / 32768.0;

      const buf = state.audioCtx.createBuffer(1, f32.length, 16000);
      buf.getChannelData(0).set(f32);
      const src = state.audioCtx.createBufferSource();
      src.buffer = buf;
      src.connect(state.gainNode);

      const now = state.audioCtx.currentTime;
      if (state.audioNextTime < now || state.audioNextTime - now > 0.6) {
        state.audioNextTime = now + 0.06;
      }
      src.start(state.audioNextTime);
      state.audioNextTime += buf.duration;
    };
    ws.onclose = () => {
      if (state.audioActive) stopAudioPlayback();
    };
    state.audioWs = ws;
    state.audioActive = true;
    $("btnAudioToggle").textContent = "Desativar Áudio";
    $("btnAudioToggle").classList.add("active-audio");
  }

  function stopAudioPlayback() {
    state.audioActive = false;
    if (state.audioWs) {
      try { state.audioWs.close(); } catch {}
      state.audioWs = null;
    }
    if (state.audioCtx) {
      try { state.audioCtx.close(); } catch {}
      state.audioCtx = null;
    }
    $("btnAudioToggle").textContent = "Ativar Áudio";
    $("btnAudioToggle").classList.remove("active-audio");
  }

  $("btnAudioToggle").addEventListener("click", () => {
    if (state.audioActive) stopAudioPlayback();
    else startAudioPlayback();
  });

  $("btnMute").addEventListener("click", () => {
    state.audioMuted = !state.audioMuted;
    $("btnMute").classList.toggle("active-mute", state.audioMuted);
    if (state.gainNode) state.gainNode.gain.value = state.audioMuted ? 0 : state.audioVolume;
  });

  $("rngVolume").addEventListener("input", (e) => {
    const val = Number(e.target.value);
    state.audioVolume = val / 100;
    $("valVolume").textContent = `${val}%`;
    if (state.gainNode && !state.audioMuted) state.gainNode.gain.value = state.audioVolume;
  });

  async function tune(payload) {
    try {
      await api("/api/audio/tune", { method: "POST", body: JSON.stringify(payload) });
    } catch (err) {
      showToast(`Erro na sintonia: ${err.message}`, true);
    }
  }

  document.querySelectorAll(".step-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = Math.max(118.0, Math.min(137.0, state.currentFreqMhz + Number(btn.dataset.step)));
      const rounded = Math.round(next * 1000) / 1000;
      $("freqInput").value = rounded.toFixed(3);
      tune({ freq_mhz: rounded, scanner_enabled: false });
    });
  });

  $("btnTuneGo").addEventListener("click", () => {
    const val = Number($("freqInput").value);
    if (!Number.isFinite(val) || val < 118 || val > 137) {
      showToast("Frequência VHF deve estar entre 118.000 e 137.000 MHz.", true);
      return;
    }
    tune({ freq_mhz: val, scanner_enabled: false });
  });

  $("rngSquelch").addEventListener("input", (e) => {
    const v = Number(e.target.value);
    state.squelchDb = v;
    $("valSquelch").textContent = `${v} dB`;
    updateSquelchMarker(v);
  });
  $("rngSquelch").addEventListener("change", (e) => tune({ squelch_db: Number(e.target.value) }));

  $("rngVhfGain").addEventListener("input", (e) => {
    $("valVhfGain").textContent = `${Number(e.target.value).toFixed(1)} dB`;
  });
  $("rngVhfGain").addEventListener("change", (e) => tune({ gain: Number(e.target.value) }));

  $("chkAutoRecord").addEventListener("change", (e) => tune({ auto_record: e.target.checked }));

  $("btnScanner").addEventListener("click", () => {
    tune({ scanner_enabled: !state.scannerEnabled });
  });

  $("selPreset").addEventListener("change", async (e) => {
    const region = e.target.value;
    if (!region) return;
    try {
      const data = await api(`/api/presets/${region}`, { method: "POST" });
      state.frequencies = data.config.frequencies || [];
      renderFrequencyList();
      showToast(`Preset ${region} carregado!`);
    } catch (err) {
      showToast(`Erro ao carregar preset: ${err.message}`, true);
    }
    e.target.value = "";
  });

  function updateSquelchMarker(sqDb) {
    const pct = Math.max(0, Math.min(100, ((sqDb + 80) / 80) * 100));
    $("smeterSquelch").style.left = `${pct}%`;
  }

  // -------------------- Frequency List --------------------
  function renderFrequencyList() {
    const el = $("freqList");
    el.innerHTML = state.frequencies
      .map((f) => {
        const isActive = Math.abs(Number(f.freq_mhz) - state.currentFreqMhz) < 0.002;
        return `
          <div class="freq-item ${isActive ? "active" : ""}" data-id="${f.id}" data-mhz="${f.freq_mhz}">
            <input type="checkbox" class="fi-chk" ${f.enabled ? "checked" : ""} title="Incluir no scanner" />
            <span class="fi-mhz">${Number(f.freq_mhz).toFixed(3)}</span>
            <span class="fi-lbl" title="${f.label}">${f.label}</span>
            <button type="button" class="fi-del" title="Remover">&times;</button>
          </div>
        `;
      })
      .join("");

    el.querySelectorAll(".freq-item").forEach((row) => {
      const id = row.dataset.id;
      const mhz = Number(row.dataset.mhz);
      const lbl = row.querySelector(".fi-lbl").textContent;

      row.addEventListener("click", (e) => {
        if (e.target.classList.contains("fi-chk") || e.target.classList.contains("fi-del")) return;
        $("freqInput").value = mhz.toFixed(3);
        tune({ freq_mhz: mhz, label: lbl, scanner_enabled: false });
      });

      row.querySelector(".fi-chk").addEventListener("change", async (e) => {
        try {
          await api(`/api/frequencies/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ enabled: e.target.checked }),
          });
          const f = state.frequencies.find((x) => x.id === id);
          if (f) f.enabled = e.target.checked;
        } catch (err) {
          showToast(`Erro: ${err.message}`, true);
        }
      });

      row.querySelector(".fi-del").addEventListener("click", async () => {
        try {
          await api(`/api/frequencies/${id}`, { method: "DELETE" });
          state.frequencies = state.frequencies.filter((x) => x.id !== id);
          renderFrequencyList();
        } catch (err) {
          showToast(`Erro: ${err.message}`, true);
        }
      });
    });
  }

  $("addFreqForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const freq_mhz = Number($("newFreqMhz").value);
    const label = $("newFreqLabel").value.trim();
    if (!Number.isFinite(freq_mhz) || freq_mhz < 118 || freq_mhz > 137) {
      showToast("Frequência inválida (118–137 MHz).", true);
      return;
    }
    try {
      const entry = await api("/api/frequencies", {
        method: "POST",
        body: JSON.stringify({ freq_mhz, label, enabled: true }),
      });
      state.frequencies.push(entry);
      renderFrequencyList();
      $("newFreqMhz").value = "";
      $("newFreqLabel").value = "";
    } catch (err) {
      showToast(`Erro ao adicionar: ${err.message}`, true);
    }
  });

  // -------------------- Recordings --------------------
  async function loadRecordings() {
    try {
      const data = await api("/api/recordings");
      state.recordings = data.recordings || [];
      renderRecordings();
    } catch {}
  }

  function renderRecordings() {
    $("tabRecCount").textContent = state.recordings.length;
    const el = $("recList");
    if (!state.recordings.length) {
      el.innerHTML = `<div class="muted" style="text-align:center;padding:18px;">Nenhuma transmissão gravada ainda.</div>`;
      return;
    }
    el.innerHTML = state.recordings
      .map((r) => {
        const dt = new Date(r.timestamp);
        const ts = Number.isNaN(dt.getTime()) ? r.timestamp : dt.toLocaleString("pt-BR");
        return `
          <div class="rec-item">
            <div class="rec-head">
              <div>
                <strong class="mono" style="color:var(--cyan)">${Number(r.freq_mhz).toFixed(3)} MHz</strong>
                <span>${r.label || ""}</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px;">
                <span class="mono muted">${r.duration_sec}s</span>
                <button class="fi-del rec-del" data-file="${r.filename}" title="Excluir">&times;</button>
              </div>
            </div>
            <div class="muted" style="font-size:10px;margin-bottom:4px;">${ts}</div>
            <audio controls preload="none" src="/api/recordings/${encodeURIComponent(r.filename)}"></audio>
          </div>
        `;
      })
      .join("");

    el.querySelectorAll(".rec-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/recordings/${encodeURIComponent(btn.dataset.file)}`, { method: "DELETE" });
          state.recordings = state.recordings.filter((x) => x.filename !== btn.dataset.file);
          renderRecordings();
        } catch (err) {
          showToast(`Erro ao excluir: ${err.message}`, true);
        }
      });
    });
  }

  // -------------------- Airports + METAR & Polar Coverage & Smart Alerts --------------------
  let airportsLayerGroup = null;
  let polarPolygon = null;

  function renderPolarCoverage(polarPts) {
    if (polarPolygon) {
      map.removeLayer(polarPolygon);
      polarPolygon = null;
    }
    const btn = $("btnRadarPolar");
    if (btn) btn.classList.toggle("active", Boolean(state.radar.polar_enabled));
    if (!state.radar.polar_enabled || !Array.isArray(polarPts) || polarPts.length < 3) return;
    const latlngs = polarPts.map((p) => [p[0], p[1]]);
    polarPolygon = L.polygon(latlngs, {
      color: "#10b981",
      weight: 1.5,
      opacity: 0.75,
      fillColor: "#10b981",
      fillOpacity: 0.12,
      interactive: false,
    }).addTo(map);
  }

  function buildAirportPopupHtml(ap) {
    const m = ap.metar;
    const freqs = (ap.freqs || [])
      .map(
        (f) =>
          `<button type="button" class="ap-freq-btn" data-mhz="${f.freq_mhz}" data-label="${escapeHtml(f.label)}">` +
          `${escapeHtml(f.label)}: ${Number(f.freq_mhz).toFixed(3)}</button>`
      )
      .join("");
    let metarHtml = `<div class="muted" style="margin-top:4px;">Sem METAR carregado.</div>`;
    if (m && m.raw) {
      metarHtml =
        `<div style="margin-top:5px;"><strong>METAR</strong> ` +
        (m.flt_cat ? `<span class="sev-badge" style="background:${m.flt_cat === "VFR" ? "#10b981" : m.flt_cat === "IFR" ? "#f59e0b" : m.flt_cat === "LIFR" ? "#ef4444" : "#38bdf8"}">${escapeHtml(m.flt_cat)}</span>` : "") +
        `</div><div class="mono" style="font-size:10px;color:#cbd5e1;margin-top:2px;">${escapeHtml(m.raw)}</div>`;
    }
    return `
      <div class="inmet-popup">
        <h4 style="color:var(--cyan)">${escapeHtml(ap.icao)} / ${escapeHtml(ap.iata)} — ${escapeHtml(ap.name)}</h4>
        <div class="muted">Elev: ${ap.elev_ft} ft &bull; ${ap.distance_km != null ? ap.distance_km.toFixed(0) + " km" : ""}</div>
        ${metarHtml}
        ${freqs ? `<div style="margin-top:6px;">${freqs}</div>` : ""}
      </div>
    `;
  }

  function renderAirportsLayer() {
    if (airportsLayerGroup) {
      map.removeLayer(airportsLayerGroup);
      airportsLayerGroup = null;
    }
    const btn = $("btnWxAirports");
    if (btn) btn.classList.toggle("active", Boolean(state.weather.airports_enabled));
    if (!state.weather.airports_enabled || !state.airports.length) return;

    const grp = L.featureGroup();
    for (const ap of state.airports) {
      const cat = ap.metar?.flt_cat || "";
      const icon = L.divIcon({
        className: "",
        iconSize: [44, 18],
        iconAnchor: [22, 9],
        html: `<div class="ap-dot cat-${escapeHtml(cat)}">${escapeHtml(ap.iata)}</div>`,
      });
      const mk = L.marker([ap.lat, ap.lon], { icon, zIndexOffset: 200 });
      mk.bindPopup(buildAirportPopupHtml(ap));
      mk.on("popupopen", (ev) => {
        const el = ev.popup.getElement();
        if (!el) return;
        el.querySelectorAll(".ap-freq-btn").forEach((b) => {
          b.addEventListener("click", () => {
            const mhz = Number(b.dataset.mhz);
            const label = b.dataset.label;
            $("freqInput").value = mhz.toFixed(3);
            tune({ freq_mhz: mhz, label, scanner_enabled: false });
            showToast(`VHF sintonizado: ${label} (${mhz.toFixed(3)} MHz)`);
          });
        });
      });
      mk.addTo(grp);
    }
    grp.addTo(map);
    airportsLayerGroup = grp;
  }

  async function fetchAirports() {
    try {
      const data = await api("/api/airports");
      state.airports = data.airports || [];
      renderAirportsLayer();
    } catch {}
  }

  if ($("btnWxAirports")) {
    $("btnWxAirports").addEventListener("click", async () => {
      const next = !state.weather.airports_enabled;
      state.weather.airports_enabled = next;
      renderAirportsLayer();
      try {
        await api("/api/config", { method: "POST", body: JSON.stringify({ weather: { airports_enabled: next } }) });
      } catch {}
    });
  }

  if ($("btnRadarPolar")) {
    $("btnRadarPolar").addEventListener("click", async () => {
      const next = !state.radar.polar_enabled;
      state.radar.polar_enabled = next;
      renderPolarCoverage(state.lastPolarPts || []);
      try {
        await api("/api/config", { method: "POST", body: JSON.stringify({ radar: { polar_enabled: next } }) });
      } catch {}
    });
  }

  if ($("btnResetPolar")) {
    $("btnResetPolar").addEventListener("click", async () => {
      try {
        await api("/api/adsb/reset-polar", { method: "POST" });
        state.lastPolarPts = [];
        renderPolarCoverage([]);
        showToast("Diagrama polar de cobertura resetado.");
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  function playAlertChime(isCritical) {
    if (!state.alerts.sound_enabled) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      const now = ctx.currentTime;
      const freqs = isCritical ? [880, 1175, 880] : [660, 880];
      freqs.forEach((f, idx) => {
        const osc = ctx.createOscillator();
        const g = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = f;
        g.gain.setValueAtTime(0.08, now + idx * 0.14);
        g.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.14 + 0.13);
        osc.connect(g);
        g.connect(ctx.destination);
        osc.start(now + idx * 0.14);
        osc.stop(now + idx * 0.14 + 0.14);
      });
      setTimeout(() => ctx.close(), 700);
    } catch {}
  }

  function renderActiveAlerts(alerts) {
    const bar = $("activeAlertsBar");
    if (!bar) return;
    if (!Array.isArray(alerts) || !alerts.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");
    let hasNewCritical = false;
    let hasNewWarn = false;
    for (const a of alerts) {
      if (!state.seenAlertIds.has(a.id)) {
        state.seenAlertIds.add(a.id);
        if (a.severity === "critical") hasNewCritical = true;
        else if (a.severity === "warn") hasNewWarn = true;
      }
    }
    if (hasNewCritical) playAlertChime(true);
    else if (hasNewWarn) playAlertChime(false);

    bar.innerHTML = alerts
      .slice(0, 4)
      .map(
        (a) =>
          `<div class="alert-pill ${escapeHtml(a.severity)}" data-icao="${escapeHtml(a.icao)}">` +
          `<strong>${escapeHtml(a.title)}</strong> <span>${escapeHtml(a.detail)}</span></div>`
      )
      .join("");
    bar.querySelectorAll(".alert-pill").forEach((el) => {
      el.addEventListener("click", () => selectAircraft(el.dataset.icao, true));
    });
  }

  // -------------------- Weather Overlays (GOES-East, RainViewer, INMET) --------------------
  let cloudsLayer = null;
  let rainLayer = null;
  let rainAnimTimer = null;
  let rainAnimIdx = 0;
  let inmetLayerGroup = null;
  const inmetPolygonById = new Map();

  function syncWeatherButtons() {
    const wx = state.weather;
    const bc = $("btnWxClouds");
    const br = $("btnWxRain");
    const bi = $("btnWxInmet");
    const bp = $("btnWxRainPlay");
    if (bc) bc.classList.toggle("active", Boolean(wx.clouds_enabled));
    if (br) br.classList.toggle("active", Boolean(wx.rain_radar_enabled));
    if (bi) bi.classList.toggle("active", Boolean(wx.inmet_alerts_enabled));
    if (bp) {
      const hasFrames = state.weatherBundle?.radar?.frames?.length > 1;
      bp.classList.toggle("hidden", !(wx.rain_radar_enabled && hasFrames));
    }
  }

  function stopRainAnim() {
    if (rainAnimTimer) {
      clearInterval(rainAnimTimer);
      rainAnimTimer = null;
    }
    const bp = $("btnWxRainPlay");
    if (bp) bp.innerHTML = "&#9654;";
  }

  function applyCloudsLayer() {
    if (cloudsLayer) {
      map.removeLayer(cloudsLayer);
      cloudsLayer = null;
    }
    const wms = state.weatherBundle?.clouds_wms;
    if (!state.weather.enabled || !state.weather.clouds_enabled || !wms?.url) return;
    cloudsLayer = L.tileLayer.wms(wms.url, {
      layers: wms.layer,
      format: "image/png",
      transparent: true,
      version: "1.1.1",
      maxNativeZoom: 7,
      maxZoom: 19,
      opacity: Math.max(0.1, Math.min(1, Number(state.weather.clouds_opacity) || 0.45)),
      className: "clouds-screen-tiles",
      zIndex: 240,
      attribution: "NASA GIBS / GOES-East",
    }).addTo(map);
  }

  function setRainTileUrl(tileUrl) {
    if (rainLayer) {
      map.removeLayer(rainLayer);
      rainLayer = null;
    }
    if (!tileUrl || !state.weather.enabled || !state.weather.rain_radar_enabled) return;
    rainLayer = L.tileLayer(tileUrl, {
      opacity: Math.max(0.1, Math.min(1, Number(state.weather.rain_radar_opacity) || 0.55)),
      maxNativeZoom: 7,
      maxZoom: 19,
      zIndex: 255,
      attribution: "RainViewer Radar",
    }).addTo(map);
  }

  function applyRainLayer() {
    if (!state.weather.enabled || !state.weather.rain_radar_enabled) {
      stopRainAnim();
      setRainTileUrl(null);
      return;
    }
    const latest = state.weatherBundle?.radar?.latest_tile_url;
    setRainTileUrl(latest);
  }

  function buildInmetPopupHtml(a) {
    const distTxt = a.affects_home
      ? "<strong>Atinge a área da antena!</strong>"
      : (a.distance_km != null ? `Distância da antena: <strong>${a.distance_km.toFixed(0)} km</strong>` : "");
    const riscos = (a.riscos || []).slice(0, 3).map((x) => `<li>${escapeHtml(x)}</li>`).join("");
    const instr = (a.instrucoes || []).slice(0, 3).map((x) => `<li>${escapeHtml(x)}</li>`).join("");
    return `
      <div class="inmet-popup">
        <h4 style="color:${escapeHtml(a.color)}">${escapeHtml(a.descricao)}</h4>
        <div><span class="sev-badge" style="background:${escapeHtml(a.color)}">${escapeHtml(a.severidade)}</span>
             <span class="muted"> (${a.scope === "futuro" ? "Futuro" : "Ativo"})</span></div>
        <div class="muted" style="margin-top:4px;">${escapeHtml(a.inicio)} → ${escapeHtml(a.fim)}</div>
        ${distTxt ? `<div style="margin-top:3px;">${distTxt}</div>` : ""}
        ${a.estados ? `<div class="muted">${escapeHtml(a.estados)}</div>` : ""}
        ${riscos ? `<div style="margin-top:5px;"><strong>Riscos:</strong><ul>${riscos}</ul></div>` : ""}
        ${instr ? `<div><strong>Instruções:</strong><ul>${instr}</ul></div>` : ""}
      </div>
    `;
  }

  function applyInmetLayer() {
    if (inmetLayerGroup) {
      map.removeLayer(inmetLayerGroup);
      inmetLayerGroup = null;
    }
    inmetPolygonById.clear();

    const inmet = state.weatherBundle?.inmet;
    const alerts = inmet?.alerts || [];
    const regionalCount = inmet?.regional_alerts || 0;
    const badge = $("mapInmetBadge");
    if (badge) badge.textContent = regionalCount || alerts.length;
    const tabCnt = $("tabInmetCount");
    if (tabCnt) tabCnt.textContent = alerts.length;

    const kpiBox = $("kpiWeatherBox");
    if (kpiBox) kpiBox.classList.toggle("has-alert", regionalCount > 0);

    if (!state.weather.enabled || !state.weather.inmet_alerts_enabled || !alerts.length) return;

    const group = L.featureGroup();
    for (const a of alerts) {
      if (!a.geometry) continue;
      const layer = L.geoJSON(
        { type: "Feature", properties: {}, geometry: a.geometry },
        {
          style: {
            color: a.color || "#facc15",
            weight: a.affects_home ? 2.5 : 1.7,
            opacity: a.scope === "futuro" ? 0.65 : 0.9,
            dashArray: a.scope === "futuro" ? "5 5" : null,
            fillColor: a.color || "#facc15",
            fillOpacity: a.affects_home ? 0.24 : 0.14,
          },
        }
      );
      layer.bindPopup(buildInmetPopupHtml(a));
      layer.addTo(group);
      inmetPolygonById.set(a.id, layer);
    }
    group.addTo(map);
    inmetLayerGroup = group;
  }

  function renderLocalWeatherUI(local) {
    const kpi = $("kpiWeather");
    const box = $("wxLocalStats");
    if (!local) {
      if (kpi) kpi.textContent = "--°C";
      if (box) box.textContent = "Sem dados locais carregados ainda.";
      return;
    }
    if (kpi) kpi.textContent = `${Math.round(local.temp_c)}°C`;
    if (box) {
      box.innerHTML =
        `<strong>${local.temp_c.toFixed(1)}°C</strong> &bull; ${escapeHtml(local.condition_pt)}<br>` +
        `Nuvens: ${local.cloud_cover_pct}% &bull; Vento: ${local.wind_kt} kt (${local.wind_dir_deg}°)<br>` +
        `QNH: ${local.qnh_hpa} hPa &bull; Chuva: ${local.precip_mm} mm`;
    }
  }

  function renderInmetListUI() {
    const el = $("inmetList");
    if (!el) return;
    const alerts = state.weatherBundle?.inmet?.alerts || [];
    if (!alerts.length) {
      el.innerHTML = `<div class="muted" style="text-align:center;padding:14px;">Nenhum aviso INMET ativo no momento.</div>`;
      return;
    }
    el.innerHTML = alerts
      .map((a) => {
        const distTxt = a.affects_home
          ? "Na área da antena"
          : (a.distance_km != null ? `${a.distance_km.toFixed(0)} km` : "—");
        return `
          <div class="inmet-item" data-id="${escapeHtml(a.id)}" style="border-left-color:${escapeHtml(a.color)}">
            <div class="inmet-item-head">
              <span class="sev-badge" style="background:${escapeHtml(a.color)}">${escapeHtml(a.severidade)}</span>
              <span class="mono muted">${distTxt}</span>
            </div>
            <div class="inmet-desc">${escapeHtml(a.descricao)}</div>
            <div class="inmet-meta">${escapeHtml(a.estados || "")} ${a.scope === "futuro" ? "• Futuro" : "• Ativo"}</div>
          </div>
        `;
      })
      .join("");
    el.querySelectorAll(".inmet-item").forEach((row) => {
      row.addEventListener("click", () => {
        const layer = inmetPolygonById.get(row.dataset.id);
        if (!layer) return;
        try {
          map.fitBounds(layer.getBounds(), { padding: [36, 36], maxZoom: 9 });
          layer.openPopup();
        } catch {}
      });
    });
  }

  function applyWeatherBundle(bundle) {
    if (!bundle) return;
    state.weatherBundle = bundle;
    state.lastWeatherUpdatedAt = bundle.updated_at || null;
    syncWeatherButtons();
    renderLocalWeatherUI(bundle.local);
    renderInmetListUI();
    applyCloudsLayer();
    applyRainLayer();
    applyInmetLayer();
  }

  async function fetchWeather() {
    try {
      const bundle = await api("/api/weather");
      applyWeatherBundle(bundle);
    } catch {}
  }

  async function refreshWeatherNow() {
    try {
      const bundle = await api("/api/weather/refresh", { method: "POST" });
      applyWeatherBundle(bundle);
      showToast(`Clima & INMET atualizados (${bundle.inmet?.total_alerts || 0} aviso(s)).`);
    } catch (err) {
      showToast(`Erro ao atualizar clima: ${err.message}`, true);
    }
  }

  async function toggleWeatherPref(key) {
    const next = !state.weather[key];
    state.weather[key] = next;
    syncWeatherButtons();
    if (key === "clouds_enabled") applyCloudsLayer();
    if (key === "rain_radar_enabled") applyRainLayer();
    if (key === "inmet_alerts_enabled") applyInmetLayer();
    try {
      await api("/api/config", { method: "POST", body: JSON.stringify({ weather: { [key]: next } }) });
    } catch {}
  }

  if ($("btnWxClouds")) $("btnWxClouds").addEventListener("click", () => toggleWeatherPref("clouds_enabled"));
  if ($("btnWxRain")) $("btnWxRain").addEventListener("click", () => toggleWeatherPref("rain_radar_enabled"));
  if ($("btnWxInmet")) $("btnWxInmet").addEventListener("click", () => toggleWeatherPref("inmet_alerts_enabled"));
  if ($("btnWxRefreshSide")) $("btnWxRefreshSide").addEventListener("click", refreshWeatherNow);
  if ($("btnWxRefreshNow")) $("btnWxRefreshNow").addEventListener("click", refreshWeatherNow);
  if ($("kpiWeatherBox")) {
    $("kpiWeatherBox").addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === "inmet"));
      $("tabAircraft").classList.remove("active");
      $("tabRecordings").classList.remove("active");
      $("tabInmet").classList.add("active");
    });
  }
  if ($("btnWxRainPlay")) {
    $("btnWxRainPlay").addEventListener("click", () => {
      if (rainAnimTimer) {
        stopRainAnim();
        applyRainLayer();
        return;
      }
      const frames = (state.weatherBundle?.radar?.frames || []).slice(-6);
      if (frames.length < 2) return;
      rainAnimIdx = 0;
      $("btnWxRainPlay").innerHTML = "&#10074;&#10074;";
      rainAnimTimer = setInterval(() => {
        setRainTileUrl(frames[rainAnimIdx].tile_url);
        rainAnimIdx = (rainAnimIdx + 1) % frames.length;
      }, 650);
    });
  }

  // -------------------- Persistent Aircraft & Route History --------------------
  let historyRoutesGroup = null;
  const historyRouteByIcao = new Map();

  function syncHistoryControls() {
    const h = state.history;
    const btn = $("btnHistoryRoutes");
    if (btn) btn.classList.toggle("active", Boolean(h.show_routes_on_map));
    if ($("chkHistLogQuick")) $("chkHistLogQuick").checked = h.log_enabled !== false;
    if ($("chkHistShowQuick")) $("chkHistShowQuick").checked = Boolean(h.show_routes_on_map);
  }

  function buildHistoryPopupHtml(fl) {
    return `
      <div class="inmet-popup">
        <h4 style="color:#ddd6fe">${escapeHtml(fl.callsign || fl.icao)} <span class="mono muted">(${escapeHtml(fl.icao)})</span></h4>
        ${fl.airline || fl.country ? `<div style="color:var(--amber)">${escapeHtml([fl.airline, fl.country].filter(Boolean).join(" • "))}</div>` : ""}
        <div class="muted" style="margin-top:4px;">1ª: ${escapeHtml(fl.first_seen || "—")}<br>Últ: ${escapeHtml(fl.last_seen || "—")}</div>
        <div class="mono" style="margin-top:4px;font-size:10px;">
          Alt Máx: ${fl.max_alt_ft != null ? fl.max_alt_ft.toLocaleString("pt-BR") + " ft" : "—"} &bull;
          Vel Máx: ${fl.max_speed_kts != null ? fl.max_speed_kts + " kt" : "—"}<br>
          Dist: ${fl.min_dist_km != null ? fl.min_dist_km.toFixed(1) : "—"}–${fl.max_dist_km != null ? fl.max_dist_km.toFixed(1) : "—"} km &bull;
          Pts: ${fl.points_count}
          ${fl.squawk ? `<br>Squawk: ${escapeHtml(fl.squawk)}` : ""}
        </div>
      </div>
    `;
  }

  function renderHistoryRoutes() {
    if (historyRoutesGroup) {
      map.removeLayer(historyRoutesGroup);
      historyRoutesGroup = null;
    }
    historyRouteByIcao.clear();
    syncHistoryControls();

    const showAll = Boolean(state.history.show_routes_on_map);
    const selIcao = state.selectedHistoryIcao;
    if (!showAll && !selIcao) return;

    const grp = L.featureGroup();
    for (const fl of state.historyFlights) {
      const isSel = fl.icao === selIcao;
      if (!showAll && !isSel) continue;
      if (!Array.isArray(fl.route) || fl.route.length < 2) continue;

      const pts = fl.route.map((p) => [p[0], p[1]]);
      const color = isSel ? "#fde047" : (fl.is_military ? "#c084fc" : "#a78bfa");
      const line = L.polyline(pts, {
        color,
        weight: isSel ? 3.2 : 1.7,
        opacity: isSel ? 0.95 : 0.42,
        dashArray: isSel ? null : "4 3",
      });
      line.bindPopup(buildHistoryPopupHtml(fl));
      line.on("click", () => {
        state.selectedHistoryIcao = fl.icao;
        renderHistoryList();
      });
      line.addTo(grp);
      historyRouteByIcao.set(fl.icao, line);
    }
    grp.addTo(map);
    historyRoutesGroup = grp;
  }

  function renderHistoryList() {
    const el = $("histList");
    const cntEl = $("tabHistCount");
    if (cntEl) cntEl.textContent = state.historyFlights.length;
    if (!el) return;

    const q = ($("inpHistSearch")?.value || "").trim().toLowerCase();
    const list = q
      ? state.historyFlights.filter((f) =>
          `${f.callsign} ${f.icao} ${f.airline} ${f.country}`.toLowerCase().includes(q)
        )
      : state.historyFlights;

    if (!list.length) {
      el.innerHTML = `<div class="muted" style="text-align:center;padding:14px;">Nenhuma aeronave registrada no histórico ainda.</div>`;
      return;
    }

    el.innerHTML = list
      .map((fl) => {
        const isSel = fl.icao === state.selectedHistoryIcao;
        const altTxt = fl.max_alt_ft != null ? `${fl.max_alt_ft.toLocaleString("pt-BR")} ft` : "—";
        const distTxt = fl.min_dist_km != null ? `${fl.min_dist_km.toFixed(0)} km` : "—";
        return `
          <div class="hist-item ${isSel ? "selected" : ""}" data-icao="${escapeHtml(fl.icao)}">
            <div class="hist-item-head">
              <div>
                <strong class="mono" style="color:${fl.is_military ? "#ddd6fe" : "var(--cyan)"}">${escapeHtml(fl.callsign || fl.icao)}</strong>
                <span class="mono muted" style="font-size:10px">${escapeHtml(fl.icao)}</span>
                ${fl.is_military ? `<span class="mil-badge">MIL</span>` : ""}
              </div>
              <button type="button" class="fi-del hist-del" data-icao="${escapeHtml(fl.icao)}" title="Remover">&times;</button>
            </div>
            <div class="hist-meta">${escapeHtml([fl.airline, fl.country].filter(Boolean).join(" • ") || "—")}</div>
            <div class="hist-meta mono">Alt Máx: ${altTxt} &bull; Mín: ${distTxt} &bull; ${fl.points_count} pts</div>
            <div class="hist-meta mono">${escapeHtml(fl.last_seen || "")}</div>
          </div>
        `;
      })
      .join("");

    el.querySelectorAll(".hist-item").forEach((row) => {
      const icao = row.dataset.icao;
      row.addEventListener("click", (ev) => {
        if (ev.target.classList.contains("hist-del")) return;
        state.selectedHistoryIcao = state.selectedHistoryIcao === icao ? null : icao;
        renderHistoryList();
        renderHistoryRoutes();
        const line = historyRouteByIcao.get(state.selectedHistoryIcao);
        if (line) {
          try {
            map.fitBounds(line.getBounds(), { padding: [40, 40], maxZoom: 11 });
            line.openPopup();
          } catch {}
        }
      });
    });

    el.querySelectorAll(".hist-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const icao = btn.dataset.icao;
        try {
          await api(`/api/history/${encodeURIComponent(icao)}`, { method: "DELETE" });
          state.historyFlights = state.historyFlights.filter((x) => x.icao !== icao);
          if (state.selectedHistoryIcao === icao) state.selectedHistoryIcao = null;
          renderHistoryList();
          renderHistoryRoutes();
        } catch (err) {
          showToast(err.message, true);
        }
      });
    });
  }

  async function fetchHistory() {
    try {
      const data = await api("/api/history");
      state.historyFlights = data.flights || [];
      state.lastHistoryCount = data.total_flights ?? state.historyFlights.length;
      renderHistoryList();
      renderHistoryRoutes();
    } catch {}
  }

  async function updateHistoryPref(patch) {
    state.history = { ...state.history, ...patch };
    syncHistoryControls();
    renderHistoryRoutes();
    try {
      await api("/api/config", { method: "POST", body: JSON.stringify({ history: patch }) });
    } catch (err) {
      showToast(err.message, true);
    }
  }

  if ($("btnHistoryRoutes")) {
    $("btnHistoryRoutes").addEventListener("click", () => {
      const next = !state.history.show_routes_on_map;
      updateHistoryPref({ show_routes_on_map: next });
      showToast(next ? "Rotas históricas ativadas no mapa." : "Rotas históricas ocultadas.");
    });
  }
  if ($("chkHistLogQuick")) {
    $("chkHistLogQuick").addEventListener("change", (e) => {
      updateHistoryPref({ log_enabled: e.target.checked });
      showToast(e.target.checked ? "Gravação de rotas ativada." : "Gravação de rotas pausada.");
    });
  }
  if ($("chkHistShowQuick")) {
    $("chkHistShowQuick").addEventListener("change", (e) => {
      updateHistoryPref({ show_routes_on_map: e.target.checked });
    });
  }
  if ($("inpHistSearch")) {
    $("inpHistSearch").addEventListener("input", () => renderHistoryList());
  }
  if ($("btnHistClear")) {
    $("btnHistClear").addEventListener("click", async () => {
      try {
        await api("/api/history/clear", { method: "POST" });
        state.historyFlights = [];
        state.selectedHistoryIcao = null;
        state.lastHistoryCount = 0;
        renderHistoryList();
        renderHistoryRoutes();
        showToast("Histórico de aeronaves e rotas limpo.");
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  // -------------------- Tabs --------------------
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      $("tabAircraft").classList.toggle("active", tab === "aircraft");
      $("tabHistory").classList.toggle("active", tab === "history");
      $("tabInmet").classList.toggle("active", tab === "inmet");
      $("tabRecordings").classList.toggle("active", tab === "recordings");
      if (tab === "recordings") loadRecordings();
      if (tab === "history") fetchHistory();
    });
  });

  // -------------------- Modals --------------------
  function openModal(id) { $(id).classList.remove("hidden"); }
  function closeModal(id) { $(id).classList.add("hidden"); }
  document.querySelectorAll(".modal-close").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });
  document.querySelectorAll(".modal").forEach((m) => {
    m.addEventListener("click", (e) => {
      if (e.target === m) m.classList.add("hidden");
    });
  });

  function selectSettingsTab(tab) {
    document.querySelectorAll(".stab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.stab === tab);
    });
    document.querySelectorAll(".stab-content").forEach((p) => {
      p.classList.toggle("active", p.id === `stab-${tab}`);
    });
    if (tab === "wdgwars") refreshWdgStatus();
  }

  document.querySelectorAll(".stab-btn").forEach((btn) => {
    btn.addEventListener("click", () => selectSettingsTab(btn.dataset.stab));
  });

  async function refreshWdgStatus() {
    try {
      const ws = await api("/api/wdgwars/status");
      $("wdgSessCount").textContent = ws.session_aircraft_count ?? 0;
      $("wdgCountBadge").textContent = ws.session_aircraft_count ?? 0;
      $("wdgTotalSent").textContent = ws.total_uploaded ?? 0;
      const msgEl = $("wdgLastMsg");
      const when = ws.last_upload_at ? ` (${new Date(ws.last_upload_at).toLocaleTimeString("pt-BR")})` : "";
      msgEl.textContent = (ws.last_message || "Pronto.") + when;
      msgEl.style.color = ws.last_ok === true ? "var(--emerald)" : ws.last_ok === false ? "var(--amber)" : "var(--muted)";
    } catch {}
  }

  async function openSettings(tab = "adsb") {
    try {
      const cfg = await api("/api/config");
      state.homeLat = cfg.home_lat;
      state.homeLon = cfg.home_lon;
      state.adsbGain = cfg.adsb.gain;
      state.tcpPort = cfg.adsb.tcp_port;

      $("inpHomeLat").value = cfg.home_lat;
      $("inpHomeLon").value = cfg.home_lon;
      $("inpAdsbGain").value = cfg.adsb.gain;
      $("inpStaleTimeout").value = cfg.adsb.stale_timeout_sec;
      $("inpHoldAudio").value = cfg.adsb.hold_on_audio_sec;
      $("inpTcpHost").value = cfg.adsb.tcp_host || "127.0.0.1";
      $("inpTcpPort").value = cfg.adsb.tcp_port;

      $("inpCfgVhfGain").value = cfg.audio.gain;
      $("inpCfgSquelch").value = cfg.audio.squelch_db;
      $("selCfgStep").value = String(cfg.audio.step_khz || 25);
      $("inpDwellMs").value = cfg.audio.dwell_ms || 350;
      $("inpScanHoldSec").value = cfg.audio.scan_hold_sec ?? 2.0;
      $("chkCfgAutoRecord").checked = Boolean(cfg.audio.auto_record);

      const w = cfg.wdgwars || {};
      $("inpWdgKey").value = w.api_key || "";
      $("inpWdgUrl").value = w.api_url || "https://wdgwars.pl/endpoint/upload/";
      $("chkWdgAuto").checked = Boolean(w.auto_upload);
      $("inpWdgInterval").value = w.interval_minutes || 5;
      $("chkWdgSkip").checked = w.skip_unchanged !== false;

      const rd = cfg.radar || state.radar;
      $("chkRadarFx").checked = rd.effects_enabled !== false;
      $("chkRadarSweep").checked = rd.sweep_enabled !== false;
      $("chkRadarPing").checked = rd.ping_enabled !== false;
      $("chkRadarVector").checked = rd.vector_enabled !== false;
      $("chkRadarSmooth").checked = rd.smooth_motion !== false;
      $("inpRadarRpm").value = rd.sweep_rpm ?? 6.0;
      $("selRadarTheme").value = rd.theme || "cyan";

      const wx = cfg.weather || state.weather;
      $("chkWxEnabled").checked = wx.enabled !== false;
      $("inpWxRefresh").value = wx.refresh_minutes ?? 10;
      $("chkWxClouds").checked = Boolean(wx.clouds_enabled);
      $("inpWxCloudsOp").value = Math.round((wx.clouds_opacity ?? 0.45) * 100);
      $("chkWxRain").checked = wx.rain_radar_enabled !== false;
      $("inpWxRainOp").value = Math.round((wx.rain_radar_opacity ?? 0.55) * 100);
      $("chkWxInmet").checked = wx.inmet_alerts_enabled !== false;
      $("chkWxFuture").checked = wx.inmet_include_future !== false;
      $("chkWxRegionalOnly").checked = Boolean(wx.inmet_regional_only);
      $("inpWxRadiusKm").value = wx.inmet_radius_km ?? 250;
      $("chkWxAirports").checked = wx.airports_enabled !== false;
      $("chkRadarPolar").checked = Boolean(rd.polar_enabled);

      const hs = cfg.history || state.history;
      $("chkHistLog").checked = hs.log_enabled !== false;
      $("chkHistShow").checked = hs.show_routes_on_map !== false;
      $("inpHistMax").value = hs.max_flights_display ?? 100;

      const al = cfg.alerts || state.alerts;
      $("chkAlertEmerg").checked = al.emergency_enabled !== false;
      $("chkAlertProx").checked = al.proximity_enabled !== false;
      $("inpAlertProxKm").value = al.proximity_km ?? 15;
      $("inpAlertProxAlt").value = al.proximity_max_alt_ft ?? 5000;
      $("chkAlertMil").checked = al.military_enabled !== false;
      $("chkAlertSound").checked = al.sound_enabled !== false;
    } catch {}
    selectSettingsTab(tab);
    openModal("modalLocation");
  }

  $("btnLocation").addEventListener("click", () => openSettings("adsb"));
  $("btnWdgQuick").addEventListener("click", () => openSettings("wdgwars"));

  $("btnUseGps").addEventListener("click", () => {
    if (!navigator.geolocation) {
      showToast("Geolocalização não disponível neste navegador.", true);
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        $("inpHomeLat").value = pos.coords.latitude.toFixed(5);
        $("inpHomeLon").value = pos.coords.longitude.toFixed(5);
      },
      (err) => showToast(`GPS indisponível: ${err.message}`, true)
    );
  });

  $("btnPickMap").addEventListener("click", () => {
    closeModal("modalLocation");
    state.pickingLocation = true;
    $("pickLocationBanner").classList.remove("hidden");
  });

  $("btnConnectTcp").addEventListener("click", async () => {
    await saveAllSettings(false);
    closeModal("modalLocation");
    switchMode("adsb_tcp");
  });

  $("btnToggleWdgKey").addEventListener("click", () => {
    const inp = $("inpWdgKey");
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("btnToggleWdgKey").textContent = show ? "Ocultar" : "Mostrar";
  });

  $("btnTestWdgKey").addEventListener("click", async () => {
    const api_key = $("inpWdgKey").value.trim();
    const msgEl = $("wdgLastMsg");
    msgEl.textContent = "Testando chave no WDGWars...";
    msgEl.style.color = "var(--muted)";
    try {
      const res = await api("/api/wdgwars/test-key", {
        method: "POST",
        body: JSON.stringify({ api_key }),
      });
      msgEl.textContent = res.message;
      msgEl.style.color = res.ok ? "var(--emerald)" : "var(--red)";
      showToast(res.ok ? "API Key WDGWars válida!" : "Falha na API Key WDGWars.", !res.ok, 4500);
    } catch (err) {
      msgEl.textContent = err.message;
      msgEl.style.color = "var(--red)";
    }
  });

  async function saveAllSettings(closeAfter = true) {
    const home_lat = Number($("inpHomeLat").value);
    const home_lon = Number($("inpHomeLon").value);
    const adsb = {
      gain: Number($("inpAdsbGain").value),
      stale_timeout_sec: Number($("inpStaleTimeout").value),
      hold_on_audio_sec: Number($("inpHoldAudio").value),
      tcp_host: $("inpTcpHost").value.trim() || "127.0.0.1",
      tcp_port: Number($("inpTcpPort").value),
    };
    const audio = {
      gain: Number($("inpCfgVhfGain").value),
      squelch_db: Number($("inpCfgSquelch").value),
      step_khz: Number($("selCfgStep").value),
      dwell_ms: Number($("inpDwellMs").value),
      scan_hold_sec: Number($("inpScanHoldSec").value),
      auto_record: $("chkCfgAutoRecord").checked,
    };
    const wdgwars = {
      api_key: $("inpWdgKey").value.trim(),
      api_url: $("inpWdgUrl").value.trim() || "https://wdgwars.pl/endpoint/upload/",
      auto_upload: $("chkWdgAuto").checked,
      interval_minutes: Math.max(1, Number($("inpWdgInterval").value) || 5),
      skip_unchanged: $("chkWdgSkip").checked,
    };
    const radar = {
      effects_enabled: $("chkRadarFx").checked,
      sweep_enabled: $("chkRadarSweep").checked,
      ping_enabled: $("chkRadarPing").checked,
      vector_enabled: $("chkRadarVector").checked,
      smooth_motion: $("chkRadarSmooth").checked,
      sweep_rpm: Math.max(2, Math.min(20, Number($("inpRadarRpm").value) || 6.0)),
      theme: $("selRadarTheme").value || "cyan",
      polar_enabled: $("chkRadarPolar").checked,
    };
    const weather = {
      enabled: $("chkWxEnabled").checked,
      refresh_minutes: Math.max(5, Math.min(60, Number($("inpWxRefresh").value) || 10)),
      clouds_enabled: $("chkWxClouds").checked,
      clouds_opacity: Math.max(0.1, Math.min(1, (Number($("inpWxCloudsOp").value) || 45) / 100)),
      rain_radar_enabled: $("chkWxRain").checked,
      rain_radar_opacity: Math.max(0.1, Math.min(1, (Number($("inpWxRainOp").value) || 55) / 100)),
      inmet_alerts_enabled: $("chkWxInmet").checked,
      inmet_include_future: $("chkWxFuture").checked,
      inmet_regional_only: $("chkWxRegionalOnly").checked,
      inmet_radius_km: Math.max(50, Math.min(1000, Number($("inpWxRadiusKm").value) || 250)),
      airports_enabled: $("chkWxAirports").checked,
    };
    const alerts = {
      emergency_enabled: $("chkAlertEmerg").checked,
      proximity_enabled: $("chkAlertProx").checked,
      proximity_km: Math.max(1, Math.min(200, Number($("inpAlertProxKm").value) || 15)),
      proximity_max_alt_ft: Math.max(500, Math.min(45000, Number($("inpAlertProxAlt").value) || 5000)),
      military_enabled: $("chkAlertMil").checked,
      sound_enabled: $("chkAlertSound").checked,
    };
    const history = {
      log_enabled: $("chkHistLog").checked,
      show_routes_on_map: $("chkHistShow").checked,
      max_flights_display: Math.max(10, Math.min(500, Number($("inpHistMax").value) || 100)),
    };
    try {
      await api("/api/config", {
        method: "POST",
        body: JSON.stringify({ home_lat, home_lon, adsb, audio, wdgwars, radar, weather, alerts, history }),
      });
      applyRadarConfig(radar);
      state.weather = { ...state.weather, ...weather };
      state.alerts = { ...state.alerts, ...alerts };
      state.history = { ...state.history, ...history };
      syncHistoryControls();
      renderAirportsLayer();
      renderPolarCoverage(state.lastPolarPts || []);
      fetchHistory();
      await fetchWeather();
      state.homeLat = home_lat;
      state.homeLon = home_lon;
      state.adsbGain = adsb.gain;
      state.tcpPort = adsb.tcp_port;
      $("rngVhfGain").value = audio.gain;
      $("valVhfGain").textContent = `${audio.gain.toFixed(1)} dB`;
      $("rngSquelch").value = audio.squelch_db;
      $("valSquelch").textContent = `${audio.squelch_db} dB`;
      $("chkAutoRecord").checked = audio.auto_record;
      drawHomeAndRings();
      map.panTo([home_lat, home_lon]);
      if (closeAfter) closeModal("modalLocation");
      showToast("Configurações salvas!");
      return true;
    } catch (err) {
      showToast(`Erro ao salvar: ${err.message}`, true);
      return false;
    }
  }

  $("btnSaveLocation").addEventListener("click", () => saveAllSettings(true));

  async function triggerWdgUpload(dryRun) {
    const saved = await saveAllSettings(false);
    if (!saved) return;
    const msgEl = $("wdgLastMsg");
    msgEl.textContent = dryRun ? "Executando dry-run..." : "Enviando para WDGWars...";
    msgEl.style.color = "var(--muted)";
    try {
      const res = await api("/api/wdgwars/upload", {
        method: "POST",
        body: JSON.stringify({ dry_run: dryRun }),
      });
      msgEl.textContent = res.message;
      msgEl.style.color = res.ok ? "var(--emerald)" : "var(--amber)";
      showToast(res.message, !res.ok, 5000);
      refreshWdgStatus();
    } catch (err) {
      msgEl.textContent = err.message;
      msgEl.style.color = "var(--red)";
    }
  }

  $("btnWdgSend").addEventListener("click", () => triggerWdgUpload(false));
  $("btnWdgDryRun").addEventListener("click", () => triggerWdgUpload(true));

  $("btnWdgResetHolds").addEventListener("click", async () => {
    try {
      const res = await api("/api/wdgwars/reset-holds", { method: "POST" });
      showToast(res.message, !res.ok);
      refreshWdgStatus();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btnWdgClearSess").addEventListener("click", async () => {
    try {
      await api("/api/wdgwars/clear-session", { method: "POST" });
      showToast("Sessão de captura WDGWars limpa.");
      refreshWdgStatus();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  function applyHardwareStatus(hw) {
    if (!hw) return;
    $("btnModeDual").classList.toggle("hidden", !hw.can_dual_mode);
    $("diagDllStatus").textContent = hw.dll_loaded ? "Carregada (OK)" : "Erro / Ausente";
    $("diagDllStatus").style.color = hw.dll_loaded ? "var(--emerald)" : "var(--red)";
    $("diagDllPath").textContent = hw.dll_path || hw.dll_error || "";
    $("diagDevCount").textContent = `${hw.device_count || 0} dispositivo(s)`;
    if (hw.devices && hw.devices.length) {
      $("diagDevList").innerHTML = hw.devices
        .map((d) => `#${d.index}: ${d.name} (${d.manufacturer}, SN: ${d.serial})`)
        .join("<br>");
    } else {
      $("diagDevList").textContent = "Nenhum dongle conectado.";
    }
  }

  $("btnDiagnostics").addEventListener("click", async () => {
    openModal("modalDiagnostics");
    try {
      const status = await api("/api/status");
      applyHardwareStatus(status.hardware);
      updateHwErrorBanner(status);
    } catch {}
  });

  $("btnBannerDiagnostics").addEventListener("click", async () => {
    openModal("modalDiagnostics");
    try {
      const status = await api("/api/status");
      applyHardwareStatus(status.hardware);
      updateHwErrorBanner(status);
    } catch {}
  });

  $("btnRescanUsb").addEventListener("click", async () => {
    try {
      const hw = await api("/api/hardware/rescan", { method: "POST" });
      applyHardwareStatus(hw);
      showToast(`USB verificado: ${hw.device_count} dongle(s) encontrado(s).`);
    } catch (err) {
      showToast(`Erro ao re-escanear: ${err.message}`, true);
    }
  });

  $("btnTryTcp").addEventListener("click", () => {
    closeModal("modalDiagnostics");
    switchMode("adsb_tcp");
  });

  // -------------------- Live Message Console --------------------
  const CAT_LABELS = { adsb: "ADS-B", vhf: "VHF", wdg: "WDG", met: "MET", sys: "SYS" };

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  function formatLogLine(e) {
    const cat = e.category || "sys";
    const lvl = e.level || "info";
    const lbl = CAT_LABELS[cat] || cat.toUpperCase();
    return (
      `<div class="log-line lvl-${escapeHtml(lvl)}">` +
      `<span class="log-ts">${escapeHtml(e.ts || "")}</span>` +
      `<span class="log-cat cat-${escapeHtml(cat)}">${lbl}</span>` +
      `<span class="log-msg">${escapeHtml(e.message || "")}</span>` +
      `</div>`
    );
  }

  function renderAllLogs() {
    const body = $("logBody");
    if (!body) return;
    const filtered = state.logFilter === "all"
      ? state.logs
      : state.logs.filter((e) => e.category === state.logFilter);
    $("logCount").textContent = filtered.length;
    if (!filtered.length) {
      body.innerHTML = `<div class="log-empty">Aguardando mensagens reais...</div>`;
      return;
    }
    body.innerHTML = filtered.map(formatLogLine).join("");
    if (!state.logPaused) body.scrollTop = body.scrollHeight;
  }

  function appendLogs(entries) {
    if (!Array.isArray(entries) || !entries.length) return;
    const body = $("logBody");
    if (!body) return;
    let added = false;
    let hadEmpty = Boolean(body.querySelector(".log-empty"));
    for (const e of entries) {
      if (e == null || state.logIds.has(e.id)) continue;
      state.logIds.add(e.id);
      state.logs.push(e);
      if (state.logs.length > 300) {
        const old = state.logs.shift();
        if (old) state.logIds.delete(old.id);
      }
      if (state.logFilter === "all" || e.category === state.logFilter) {
        if (hadEmpty) {
          body.innerHTML = "";
          hadEmpty = false;
        }
        body.insertAdjacentHTML("beforeend", formatLogLine(e));
        added = true;
      }
    }
    while (body.children.length > 300) {
      body.removeChild(body.firstElementChild);
    }
    const filteredCount = state.logFilter === "all"
      ? state.logs.length
      : state.logs.filter((e) => e.category === state.logFilter).length;
    $("logCount").textContent = filteredCount;
    if (added && !state.logPaused) {
      body.scrollTop = body.scrollHeight;
    }
  }

  document.querySelectorAll(".log-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.logFilter = btn.dataset.filter;
      document.querySelectorAll(".log-filter-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderAllLogs();
    });
  });

  $("btnLogPause").addEventListener("click", () => {
    state.logPaused = !state.logPaused;
    $("btnLogPause").textContent = state.logPaused ? "Retomar" : "Pausar";
    $("btnLogPause").classList.toggle("paused", state.logPaused);
    if (!state.logPaused) {
      const body = $("logBody");
      if (body) body.scrollTop = body.scrollHeight;
    }
  });

  $("btnLogClear").addEventListener("click", async () => {
    state.logs = [];
    state.logIds.clear();
    renderAllLogs();
    try {
      await api("/api/logs/clear", { method: "POST" });
    } catch {}
  });

  $("btnLogToggle").addEventListener("click", () => {
    const el = $("logConsole");
    const collapsed = el.classList.toggle("collapsed");
    $("btnLogToggle").textContent = collapsed ? "Expandir" : "Recolher";
    setTimeout(() => map.invalidateSize(), 60);
  });

  // -------------------- Telemetry WebSocket --------------------
  function applyTelemetry(data) {
    if (data.type === "recording_saved") {
      if (data.recording) {
        state.recordings.unshift(data.recording);
        renderRecordings();
      }
      return;
    }

    if (data.mode) updateModeUI(data.mode);
    if (data.hardware) applyHardwareStatus(data.hardware);
    if (data.wdgwars) {
      const cnt = data.wdgwars.session_count ?? 0;
      const badge = $("wdgCountBadge");
      if (badge) badge.textContent = cnt;
      const sessEl = $("wdgSessCount");
      if (sessEl) sessEl.textContent = cnt;
    }
    if (data.weather) {
      if (data.weather.local) renderLocalWeatherUI(data.weather.local);
      if (data.weather.updated_at && data.weather.updated_at !== state.lastWeatherUpdatedAt) {
        fetchWeather();
      }
    }
    if (Array.isArray(data.logs) && data.logs.length) {
      appendLogs(data.logs);
    }
    updateHwErrorBanner(data);

    const acSnap = data.aircraft || {};
    const list = acSnap.aircraft || [];
    state.aircraft = list;

    $("kpiAircraft").textContent = list.length;
    $("kpiRate").textContent = (acSnap.messages_per_sec || 0).toFixed(1);
    $("kpiRange").textContent = `${Math.round(acSnap.max_range_km || 0)} km`;

    updateAircraftOnMap(list);
    renderAircraftTable(list);
    if (Array.isArray(acSnap.polar_range)) {
      state.lastPolarPts = acSnap.polar_range;
      renderPolarCoverage(acSnap.polar_range);
    }
    if (typeof data.history_count === "number" && data.history_count !== state.lastHistoryCount) {
      fetchHistory();
    }
    if (Array.isArray(data.alerts)) {
      renderActiveAlerts(data.alerts);
    }

    if (state.selectedIcao) {
      const sel = list.find((a) => a.icao === state.selectedIcao);
      if (sel) renderAircraftCard(sel);
    }

    const audio = data.audio;
    if (audio) {
      const prevFreq = state.currentFreqMhz;
      state.currentFreqMhz = Number(audio.freq_mhz || 118.4);
      state.scannerEnabled = Boolean(audio.scanner_enabled);
      state.squelchDb = Number(audio.squelch_db ?? -35);

      $("freqValue").textContent = state.currentFreqMhz.toFixed(3);
      $("kpiVhf").textContent = state.currentFreqMhz.toFixed(3);
      $("freqLabel").textContent = audio.label || "Sintonia Manual";

      if (Math.abs(prevFreq - state.currentFreqMhz) > 0.001) {
        renderFrequencyList();
      }

      const rxBadge = $("rxBadge");
      if (audio.squelch_open) {
        rxBadge.textContent = "RX ABERTO";
        rxBadge.classList.add("open");
      } else {
        rxBadge.textContent = state.scannerEnabled ? "SCAN" : "SQUELCH";
        rxBadge.classList.remove("open");
      }

      const btnScan = $("btnScanner");
      btnScan.textContent = state.scannerEnabled ? "Parar Scanner" : "Iniciar Scanner";
      btnScan.classList.toggle("running", state.scannerEnabled);

      const rssi = Number(audio.rssi_db ?? -80);
      $("valRssi").textContent = `${rssi.toFixed(1)} dBFS`;
      const pct = Math.max(0, Math.min(100, ((rssi + 80) / 80) * 100));
      $("smeterFill").style.width = `${pct}%`;
      updateSquelchMarker(state.squelchDb);

      const rmsPct = Math.max(0, Math.min(100, Number(audio.rms || 0) * 260));
      $("audioLevelFill").style.width = `${rmsPct}%`;

      if (Array.isArray(audio.spectrum_db)) {
        state.spectrum = audio.spectrum_db;
        drawSpectrum(state.spectrum, state.squelchDb);
      }
    }
  }

  function connectTelemetry() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/telemetry`);
    ws.onopen = () => {
      $("connBadge").textContent = "Online";
      $("connBadge").classList.remove("conn-off");
      $("connBadge").classList.add("conn-on");
    };
    ws.onmessage = (ev) => {
      try {
        applyTelemetry(JSON.parse(ev.data));
      } catch {}
    };
    ws.onclose = () => {
      $("connBadge").textContent = "Offline";
      $("connBadge").classList.remove("conn-on");
      $("connBadge").classList.add("conn-off");
      setTimeout(connectTelemetry, 1500);
    };
    state.telemetryWs = ws;
  }

  // -------------------- Boot --------------------
  async function init() {
    try {
      const [cfg, status] = await Promise.all([api("/api/config"), api("/api/status")]);
      state.homeLat = cfg.home_lat;
      state.homeLon = cfg.home_lon;
      state.adsbGain = cfg.adsb.gain;
      state.tcpPort = cfg.adsb.tcp_port;
      state.frequencies = cfg.frequencies || [];
      state.currentFreqMhz = cfg.audio.freq_mhz;
      state.squelchDb = cfg.audio.squelch_db;
      state.scannerEnabled = cfg.audio.scanner_enabled;

      $("freqInput").value = Number(cfg.audio.freq_mhz).toFixed(3);
      $("rngSquelch").value = cfg.audio.squelch_db;
      $("valSquelch").textContent = `${cfg.audio.squelch_db} dB`;
      $("rngVhfGain").value = cfg.audio.gain;
      $("valVhfGain").textContent = `${Number(cfg.audio.gain).toFixed(1)} dB`;
      $("chkAutoRecord").checked = Boolean(cfg.audio.auto_record);

      map.setView([state.homeLat, state.homeLon], 9);
      setTimeout(() => {
        map.invalidateSize();
        if (radarFx) radarFx.resize();
      }, 200);
      applyRadarConfig(cfg.radar || state.radar);
      if (cfg.weather) state.weather = { ...state.weather, ...cfg.weather };
      if (cfg.alerts) state.alerts = { ...state.alerts, ...cfg.alerts };
      if (cfg.history) state.history = { ...state.history, ...cfg.history };
      syncHistoryControls();
      syncWeatherButtons();
      drawHomeAndRings();
      renderFrequencyList();
      updateModeUI(status.mode);
      applyHardwareStatus(status.hardware);
      updateHwErrorBanner(status);
      updateSquelchMarker(state.squelchDb);
      drawSpectrum(state.spectrum, state.squelchDb);
    } catch (err) {
      showToast(`Erro ao inicializar: ${err.message}`, true);
    }
    loadRecordings();
    fetchWeather();
    fetchAirports();
    fetchHistory();
    setInterval(fetchWeather, 60000);
    setInterval(fetchAirports, 180000);
    setInterval(() => {
      if (state.aircraft.length > 0 && state.history.log_enabled) fetchHistory();
    }, 15000);
    connectTelemetry();
  }

  init();
})();
