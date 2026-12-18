/* AirSDRmon — Three.js WebGL ATC Radar FX Engine */
(() => {
  "use strict";

  const THEMES = {
    cyan:  { rgb: [0.22, 0.74, 0.97], hex: 0x38bdf8, accent: 0xfde047 },
    green: { rgb: [0.13, 0.90, 0.45], hex: 0x22e574, accent: 0xbef264 },
    amber: { rgb: [0.96, 0.62, 0.04], hex: 0xf59e0b, accent: 0xfef08a },
  };

  const MAX_PINGS = 40;
  const MAX_VECTORS = 120;
  const DEG2RAD = Math.PI / 180;
  const TWO_PI = Math.PI * 2;
  const EARTH_KM_PER_DEG_LAT = 111.32;

  const SWEEP_VERT = `
    varying vec2 vUv;
    void main() {
      vUv = uv;
      gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
    }
  `;

  const SWEEP_FRAG = `
    precision mediump float;
    varying vec2 vUv;
    uniform vec3 uColor;
    uniform float uAngle;
    uniform float uPulse;
    uniform float uSweepOn;

    const float PI = 3.14159265359;
    const float TWO_PI = 6.28318530718;

    void main() {
      // Map UV (0..1) -> centered (-1..1), with North (+Y) at bearing 0
      vec2 p = vUv * 2.0 - 1.0;
      float r = length(p);
      if (r > 1.0) discard;

      float alpha = 0.0;
      vec3 col = uColor;

      // Subtle compass perimeter ticks (every 30 deg, stronger on cardinals)
      float ang = atan(p.x, p.y); // clockwise from North (+Y)
      if (ang < 0.0) ang += TWO_PI;

      float tickStep = PI / 6.0; // 30 deg
      float tickDist = abs(mod(ang + tickStep * 0.5, tickStep) - tickStep * 0.5);
      float isCard = step(abs(mod(ang + PI * 0.25, PI * 0.5) - PI * 0.25), 0.015);
      float tickStart = mix(0.955, 0.925, isCard);
      if (r > tickStart && r < 0.996 && tickDist < mix(0.0045, 0.0085, isCard)) {
        alpha += mix(0.28, 0.52, isCard);
      }

      // Faint perimeter ring + cardinal crosshairs
      float rim = smoothstep(0.010, 0.0, abs(r - 0.994));
      alpha += rim * 0.34;
      float crossH = smoothstep(0.0035, 0.0, abs(p.y)) * (1.0 - smoothstep(0.98, 1.0, r));
      float crossV = smoothstep(0.0035, 0.0, abs(p.x)) * (1.0 - smoothstep(0.98, 1.0, r));
      alpha += (crossH + crossV) * 0.075;

      // Outward expanding radar pulse wave from antenna
      float pulseW = 0.045;
      float pulseRing = smoothstep(pulseW, 0.0, abs(r - uPulse));
      float pulseFade = (1.0 - uPulse) * (1.0 - uPulse * 0.35);
      alpha += pulseRing * pulseFade * 0.28;

      // Rotating radar sweep beam with phosphor decay trail
      if (uSweepOn > 0.5) {
        float diff = mod(uAngle - ang + TWO_PI, TWO_PI);
        float trailLen = 1.08; // ~62 degrees trailing arc
        if (diff < trailLen) {
          float fade = pow(1.0 - diff / trailLen, 2.35);
          // Smooth radial presence
          float radial = smoothstep(0.01, 0.06, r) * (1.0 - smoothstep(0.985, 1.0, r));
          alpha += fade * radial * 0.30;
        }
        // Sharp leading edge beam
        float edge = smoothstep(0.022, 0.0, diff) * (1.0 - smoothstep(0.985, 1.0, r));
        alpha += edge * 0.62;
        col = mix(col, vec3(0.92, 0.98, 1.0), edge * 0.55);
      }

      if (alpha < 0.004) discard;
      gl_FragColor = vec4(col, clamp(alpha, 0.0, 0.85));
    }
  `;

  class AirSDRRadarFX {
    constructor(map, canvas) {
      this.map = map;
      this.canvas = canvas;
      this.available = false;
      this.homeLat = -23.5505;
      this.homeLon = -46.6333;
      this.aircraft = [];
      this.selectedIcao = null;
      this.sweepAngle = 0; // radians clockwise from North
      this.prevSweepAngle = 0;
      this.pulsePhase = 0;
      this.reticleAngle = 0;
      this.width = 1;
      this.height = 1;

      this.cfg = {
        effects_enabled: true,
        sweep_enabled: true,
        sweep_rpm: 6.0,
        ping_enabled: true,
        vector_enabled: true,
        smooth_motion: true,
        theme: "cyan",
      };

      this._lastHitByIcao = new Map();
      this._pings = [];

      if (typeof window.THREE === "undefined" || !canvas) {
        return;
      }

      try {
        this.renderer = new THREE.WebGLRenderer({
          canvas,
          alpha: true,
          antialias: true,
          powerPreference: "high-performance",
        });
        this.renderer.setClearColor(0x000000, 0);
        this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));

        this.scene = new THREE.Scene();
        this.camera = new THREE.OrthographicCamera(0, 1, 1, 0, -10, 10);
        this.camera.position.z = 5;

        this._buildSweepMesh();
        this._buildPingPool();
        this._buildVectorLines();
        this._buildReticle();

        this.available = true;
        this.resize();
      } catch (err) {
        console.warn("AirSDRRadarFX WebGL unavailable:", err);
        this.available = false;
      }
    }

    _theme() {
      return THEMES[this.cfg.theme] || THEMES.cyan;
    }

    _buildSweepMesh() {
      const geo = new THREE.PlaneGeometry(2, 2);
      const t = this._theme();
      this.sweepMat = new THREE.ShaderMaterial({
        vertexShader: SWEEP_VERT,
        fragmentShader: SWEEP_FRAG,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        uniforms: {
          uColor: { value: new THREE.Color(t.rgb[0], t.rgb[1], t.rgb[2]) },
          uAngle: { value: 0 },
          uPulse: { value: 0 },
          uSweepOn: { value: 1 },
        },
      });
      this.sweepMesh = new THREE.Mesh(geo, this.sweepMat);
      this.sweepMesh.position.z = 0;
      this.scene.add(this.sweepMesh);
    }

    _buildPingPool() {
      const ringGeo = new THREE.RingGeometry(0.84, 1.0, 40);
      this._pingGeo = ringGeo;
      for (let i = 0; i < MAX_PINGS; i++) {
        const mat = new THREE.MeshBasicMaterial({
          color: this._theme().hex,
          transparent: true,
          opacity: 0,
          depthWrite: false,
          blending: THREE.AdditiveBlending,
        });
        const mesh = new THREE.Mesh(ringGeo, mat);
        mesh.visible = false;
        mesh.position.z = 1;
        this.scene.add(mesh);
        this._pings.push({ mesh, mat, active: false, age: 0, dur: 1.35, lat: 0, lon: 0, maxR: 34, isAccent: false });
      }
    }

    _buildVectorLines() {
      this._vectorPositions = new Float32Array(MAX_VECTORS * 2 * 3);
      const geo = new THREE.BufferGeometry();
      geo.setAttribute("position", new THREE.BufferAttribute(this._vectorPositions, 3));
      geo.setDrawRange(0, 0);
      this.vectorMat = new THREE.LineBasicMaterial({
        color: this._theme().hex,
        transparent: true,
        opacity: 0.72,
        blending: THREE.AdditiveBlending,
      });
      this.vectorLines = new THREE.LineSegments(geo, this.vectorMat);
      this.vectorLines.position.z = 1.5;
      this.scene.add(this.vectorLines);
    }

    _buildReticle() {
      this.reticleGroup = new THREE.Group();
      this.reticleGroup.position.z = 2.0;
      this.reticleGroup.visible = false;

      const t = this._theme();
      const ringGeo = new THREE.RingGeometry(21, 22.8, 48);
      this.reticleRingMat = new THREE.MeshBasicMaterial({
        color: t.accent,
        transparent: true,
        opacity: 0.65,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      });
      this.reticleRing = new THREE.Mesh(ringGeo, this.reticleRingMat);
      this.reticleGroup.add(this.reticleRing);

      // 4 ATC corner lock brackets
      const verts = [];
      const s = 26;
      const b = 9;
      const corners = [
        [-s, s, 1, -1],
        [s, s, -1, -1],
        [s, -s, -1, 1],
        [-s, -s, 1, 1],
      ];
      for (const [cx, cy, dx, dy] of corners) {
        verts.push(cx, cy, 0, cx + dx * b, cy, 0);
        verts.push(cx, cy, 0, cx, cy + dy * b, 0);
      }
      const brGeo = new THREE.BufferGeometry();
      brGeo.setAttribute("position", new THREE.Float32BufferAttribute(verts, 3));
      this.reticleBracketMat = new THREE.LineBasicMaterial({
        color: t.accent,
        transparent: true,
        opacity: 0.92,
        blending: THREE.AdditiveBlending,
      });
      this.reticleBrackets = new THREE.LineSegments(brGeo, this.reticleBracketMat);
      this.reticleGroup.add(this.reticleBrackets);

      this.scene.add(this.reticleGroup);
    }

    setConfig(cfg) {
      if (!cfg) return;
      this.cfg = { ...this.cfg, ...cfg };
      if (!this.available) return;
      const t = this._theme();
      this.sweepMat.uniforms.uColor.value.setRGB(t.rgb[0], t.rgb[1], t.rgb[2]);
      this.vectorMat.color.setHex(t.hex);
      this.reticleRingMat.color.setHex(t.accent);
      this.reticleBracketMat.color.setHex(t.accent);
      this.canvas.style.display = this.cfg.effects_enabled ? "block" : "none";
      if (!this.cfg.effects_enabled) {
        this.renderer.clear();
      }
    }

    setHome(lat, lon) {
      this.homeLat = Number(lat);
      this.homeLon = Number(lon);
    }

    setAircraft(visualList, selectedIcao) {
      this.aircraft = Array.isArray(visualList) ? visualList : [];
      this.selectedIcao = selectedIcao || null;
      if (this._lastHitByIcao.size > 200) {
        const alive = new Set(this.aircraft.map((a) => a.icao));
        for (const k of this._lastHitByIcao.keys()) {
          if (!alive.has(k)) this._lastHitByIcao.delete(k);
        }
      }
    }

    triggerPing(lat, lon, isAccent = false, customHex = null) {
      if (!this.available || !this.cfg.effects_enabled || !this.cfg.ping_enabled) return;
      const slot = this._pings.find((p) => !p.active) || this._pings[0];
      slot.active = true;
      slot.age = 0;
      slot.dur = isAccent ? 1.55 : 1.25;
      slot.lat = lat;
      slot.lon = lon;
      slot.maxR = customHex ? 54 : (isAccent ? 46 : 34);
      slot.isAccent = Boolean(isAccent || customHex);
      slot.mat.color.setHex(customHex != null ? customHex : (isAccent ? this._theme().accent : this._theme().hex));
      slot.mesh.visible = true;
    }

    resize() {
      if (!this.available) return;
      const rect = this.canvas.getBoundingClientRect();
      const w = Math.max(1, Math.round(rect.width));
      const h = Math.max(1, Math.round(rect.height));
      if (w === this.width && h === this.height) return;
      this.width = w;
      this.height = h;
      this.renderer.setSize(w, h, false);
      this.camera.left = 0;
      this.camera.right = w;
      this.camera.top = h;
      this.camera.bottom = 0;
      this.camera.updateProjectionMatrix();
    }

    _toCanvasXY(lat, lon) {
      const pt = this.map.latLngToContainerPoint([lat, lon]);
      return [pt.x, this.height - pt.y];
    }

    _bearingRad(lat, lon) {
      const dLat = lat - this.homeLat;
      const dLon = (lon - this.homeLon) * Math.cos(this.homeLat * DEG2RAD);
      let ang = Math.atan2(dLon, dLat);
      if (ang < 0) ang += TWO_PI;
      return ang;
    }

    _crossedAngle(prev, curr, target) {
      if (curr >= prev) {
        return target > prev && target <= curr;
      }
      return target > prev || target <= curr;
    }

    _projectAhead(lat, lon, headingDeg, distKm) {
      const hdg = headingDeg * DEG2RAD;
      const dLat = (Math.cos(hdg) * distKm) / EARTH_KM_PER_DEG_LAT;
      const lonScale = Math.max(0.15, Math.cos(lat * DEG2RAD));
      const dLon = (Math.sin(hdg) * distKm) / (EARTH_KM_PER_DEG_LAT * lonScale);
      return [lat + dLat, lon + dLon];
    }

    render(dtSec) {
      if (!this.available || !this.cfg.effects_enabled) return;
      const dt = Math.max(0, Math.min(0.1, dtSec || 0.016));

      // Keep canvas synced with map container dimensions
      const rect = this.canvas.getBoundingClientRect();
      if (Math.abs(rect.width - this.width) > 1 || Math.abs(rect.height - this.height) > 1) {
        this.resize();
      }

      // Advance sweep beam clockwise
      const rpm = Math.max(1, Math.min(25, Number(this.cfg.sweep_rpm) || 6));
      this.prevSweepAngle = this.sweepAngle;
      if (this.cfg.sweep_enabled) {
        this.sweepAngle = (this.sweepAngle + (rpm * TWO_PI / 60) * dt) % TWO_PI;
      }
      this.pulsePhase = (this.pulsePhase + dt / 5.5) % 1.0;
      this.reticleAngle = (this.reticleAngle + dt * 0.65) % TWO_PI;

      // Position GLSL radar sweep to match the 200 km geographic ring
      const [hx, hy] = this._toCanvasXY(this.homeLat, this.homeLon);
      const [ex, ey] = this._toCanvasXY(this.homeLat + 200 / EARTH_KM_PER_DEG_LAT, this.homeLon);
      const radiusPx = Math.max(24, Math.hypot(ex - hx, ey - hy));

      this.sweepMesh.position.set(hx, hy, 0);
      this.sweepMesh.scale.set(radiusPx, radiusPx, 1);
      this.sweepMat.uniforms.uAngle.value = this.sweepAngle;
      this.sweepMat.uniforms.uPulse.value = this.pulsePhase;
      this.sweepMat.uniforms.uSweepOn.value = this.cfg.sweep_enabled ? 1.0 : 0.0;

      // Sweep-hit phosphor pings & 1-minute velocity leader vectors
      const nowMs = performance.now();
      let vecIdx = 0;
      let selPos = null;

      for (let i = 0; i < this.aircraft.length; i++) {
        const ac = this.aircraft[i];
        if (ac.lat == null || ac.lon == null) continue;

        if (ac.icao === this.selectedIcao) {
          selPos = this._toCanvasXY(ac.lat, ac.lon);
        }

        // Emergency Squawk pulsing red ring
        if (ac.isEmergency && this.cfg.ping_enabled) {
          const emKey = `${ac.icao}_em`;
          const lastEm = this._lastHitByIcao.get(emKey) || 0;
          if (nowMs - lastEm > 950) {
            this._lastHitByIcao.set(emKey, nowMs);
            this.triggerPing(ac.lat, ac.lon, true, 0xef4444);
          }
        }

        // Trigger phosphor echo ping when rotating sweep beam crosses aircraft bearing
        if (this.cfg.sweep_enabled && this.cfg.ping_enabled && ac.ageSec < 45) {
          const brg = this._bearingRad(ac.lat, ac.lon);
          if (this._crossedAngle(this.prevSweepAngle, this.sweepAngle, brg)) {
            const lastHit = this._lastHitByIcao.get(ac.icao) || 0;
            if (nowMs - lastHit > 1200) {
              this._lastHitByIcao.set(ac.icao, nowMs);
              this.triggerPing(ac.lat, ac.lon, ac.icao === this.selectedIcao);
            }
          }
        }

        // 1-minute velocity leader vector
        if (
          this.cfg.vector_enabled &&
          vecIdx < MAX_VECTORS &&
          ac.speedKts > 20 &&
          Number.isFinite(ac.heading) &&
          ac.ageSec < 60
        ) {
          const kmAhead = (ac.speedKts * 1.852) / 60.0; // 1-minute projection
          const [pLat, pLon] = this._projectAhead(ac.lat, ac.lon, ac.heading, kmAhead);
          const [x1, y1] = this._toCanvasXY(ac.lat, ac.lon);
          const [x2, y2] = this._toCanvasXY(pLat, pLon);
          const base = vecIdx * 6;
          this._vectorPositions[base] = x1;
          this._vectorPositions[base + 1] = y1;
          this._vectorPositions[base + 2] = 0;
          this._vectorPositions[base + 3] = x2;
          this._vectorPositions[base + 4] = y2;
          this._vectorPositions[base + 5] = 0;
          vecIdx += 1;
        }
      }

      const posAttr = this.vectorLines.geometry.getAttribute("position");
      posAttr.needsUpdate = true;
      this.vectorLines.geometry.setDrawRange(0, vecIdx * 2);

      // Update expanding echo rings
      for (let i = 0; i < MAX_PINGS; i++) {
        const p = this._pings[i];
        if (!p.active) continue;
        p.age += dt;
        const k = p.age / p.dur;
        if (k >= 1.0) {
          p.active = false;
          p.mesh.visible = false;
          continue;
        }
        const [px, py] = this._toCanvasXY(p.lat, p.lon);
        const ease = 1.0 - Math.pow(1.0 - k, 2.2);
        const r = 6 + (p.maxR - 6) * ease;
        p.mesh.position.set(px, py, 1);
        p.mesh.scale.set(r, r, 1);
        p.mat.opacity = (1.0 - k) * (p.isAccent ? 0.9 : 0.7);
      }

      // Update target-lock reticle around selected aircraft
      if (selPos) {
        this.reticleGroup.visible = true;
        this.reticleGroup.position.set(selPos[0], selPos[1], 2.0);
        const breathe = 1.0 + Math.sin(nowMs * 0.006) * 0.07;
        this.reticleBrackets.rotation.z = this.reticleAngle;
        this.reticleBrackets.scale.set(breathe, breathe, 1);
        this.reticleRingMat.opacity = 0.45 + Math.sin(nowMs * 0.006) * 0.2;
      } else {
        this.reticleGroup.visible = false;
      }

      this.renderer.render(this.scene, this.camera);
    }
  }

  window.AirSDRRadarFX = AirSDRRadarFX;
})();
