/* Print Audit 3D Engineering Workbench (100% offline, Three.js r160) */
(function () {
  "use strict";

  const THREE = window.THREE;
  const stlLoader = new THREE.STLLoader();

  const SEV_SHORT = {
    critical: "CRIT",
    high: "HIGH",
    medium: "MED",
    low: "LOW",
  };

  const state = {
    standalone: false,
    report: null,
    geometries: {}, // meshId -> BufferGeometry
    compareMode: "sidebyside", // "sidebyside" | "ghost"
    focusTarget: "all", // "all" | "plate:<id>" | "part:<part_id>"
    focusBeforeSplit: null,
    findingsDataset: "before", // "before" | "after"
    findingSevFilter: "all", // "all" | "high" | "medium"
    filterFocusedPlate: true,
    overlays: {
      overhang: true,
      pins: true,
      bed: true,
      necks: false, // Default OFF so meshes & overhangs stay unobstructed on load
    },
    splitPreview: {
      enabled: false,
      proposalIndex: 0,
      positionMm: 15.0,
      explodeMm: 18.0,
    },
    selectedRecIds: new Set(),
    selectedFindingDataset: null,
    selectedFindingId: null,
    selectedGroupSiblingIds: new Set(),
    duplicateCycleMap: new Map(), // groupKey -> current index
    primaryView: null,
    secondaryView: null,
    syncingControls: false,
    flyAnim: null,
    toastTimer: null,
  };

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function prettifyUnits(str) {
    return String(str || "")
      .replace(/\bmm\^2\b/g, "mm²")
      .replace(/\bmm\^3\b/g, "mm³")
      .replace(/\bmm\^4\b/g, "mm⁴")
      .replace(/\s*->\s*/g, " → ")
      .replace(/>=/g, "≥")
      .replace(/<=/g, "≤")
      .replace(/(\d+(?:\.\d+)?)\s*deg\b/g, "$1°");
  }

  function formatInlineCode(str) {
    return escapeHtml(prettifyUnits(str)).replace(
      /`([^`]+)`/g,
      '<code class="inline-code">$1</code>'
    );
  }

  function stripPartSuffix(title, partName) {
    let clean = String(title || "");
    if (partName) {
      const suffix = ` (${partName})`;
      if (clean.endsWith(suffix)) {
        clean = clean.slice(0, -suffix.length);
      }
    }
    return prettifyUnits(clean);
  }

  function base64ToArrayBuffer(b64) {
    const bin = window.atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes.buffer;
  }

  async function loadAuditData() {
    const boot = window.__PRINT_AUDIT_BOOTSTRAP__;
    if (boot && boot.report) {
      state.standalone = true;
      state.report = boot.report;
      const b64Map = boot.meshes_base64 || {};
      for (const [meshId, b64] of Object.entries(b64Map)) {
        const geom = stlLoader.parse(base64ToArrayBuffer(b64));
        state.geometries[meshId] = prepareNonIndexedGeometry(geom);
      }
      return;
    }

    const res = await fetch("/api/report");
    if (!res.ok) {
      throw new Error("Failed to load /api/report");
    }
    state.report = await res.json();
    const entries = Object.keys(state.report.meshes || {});
    await Promise.all(
      entries.map(async (meshId) => {
        const mRes = await fetch(`/api/mesh/${encodeURIComponent(meshId)}`);
        if (!mRes.ok) return;
        const buf = await mRes.arrayBuffer();
        const geom = stlLoader.parse(buf);
        state.geometries[meshId] = prepareNonIndexedGeometry(geom);
      })
    );
  }

  function prepareNonIndexedGeometry(geom) {
    const g = geom.index ? geom.toNonIndexed() : geom;
    g.computeVertexNormals();
    g.computeBoundingBox();
    return g;
  }

  function getDefaultDatasetRole() {
    return state.report && state.report.mode === "compare" && state.report.after
      ? "after"
      : "before";
  }

  function getDatasetByRole(role) {
    if (!state.report) return null;
    if (role === "before") return state.report.baseline;
    if (role === "after" && state.report.after) return state.report.after;
    return state.report.after || state.report.baseline;
  }

  function getPartKey(pr) {
    return pr.part_id || pr.mesh_id || pr.name;
  }

  function buildPartDisplayLabels(parts) {
    const counts = new Map();
    for (const p of parts || []) {
      counts.set(p.name, (counts.get(p.name) || 0) + 1);
    }
    const seen = new Map();
    const labels = new Map();
    for (const p of parts || []) {
      const key = getPartKey(p);
      const total = counts.get(p.name) || 1;
      if (total > 1) {
        const idx = (seen.get(p.name) || 0) + 1;
        seen.set(p.name, idx);
        labels.set(key, `${p.name} (#${idx}, P${p.plate_id || 1})`);
      } else {
        labels.set(key, p.name);
      }
    }
    return labels;
  }

  function isPartInFocus(pr) {
    const ft = state.focusTarget || "all";
    if (ft === "all") return true;
    if (ft.startsWith("plate:")) {
      const pid = Number(ft.slice(6));
      return Number(pr.plate_id) === pid;
    }
    if (ft.startsWith("part:")) {
      const wanted = ft.slice(5);
      return pr.part_id ? pr.part_id === wanted : pr.name === wanted;
    }
    return true;
  }

  function isFindingInFocus(f) {
    const ft = state.focusTarget || "all";
    if (ft === "all") return true;
    if (ft.startsWith("plate:")) {
      const pid = Number(ft.slice(6));
      return Number(f.plate_id) === pid;
    }
    if (ft.startsWith("part:")) {
      const wanted = ft.slice(5);
      if (f.part_id) {
        const extraIds =
          f.metrics && Array.isArray(f.metrics.part_ids) ? f.metrics.part_ids : [];
        return f.part_id === wanted || extraIds.includes(wanted);
      }
      if (f.part_id === null) {
        return false;
      }
      return f.part_name === wanted;
    }
    return true;
  }

  function currentFocusLabel() {
    const sel = document.getElementById("focus-select");
    if (sel && sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]) {
      return sel.options[sel.selectedIndex].textContent;
    }
    return "All Plates";
  }

  function setupFocusControls() {
    const active = getDatasetByRole(state.findingsDataset || getDefaultDatasetRole());
    const parts = (active && active.parts) || [];
    const partLabels = buildPartDisplayLabels(parts);
    const sel = document.getElementById("focus-select");
    sel.innerHTML = "";

    const plateCounts = new Map();
    for (const p of parts) {
      const pid = Number(p.plate_id || 1);
      plateCounts.set(pid, (plateCounts.get(pid) || 0) + 1);
    }
    const sortedPlates = Array.from(plateCounts.keys()).sort((a, b) => a - b);

    if (sortedPlates.length > 1) {
      for (const pid of sortedPlates) {
        const opt = document.createElement("option");
        opt.value = `plate:${pid}`;
        const cnt = plateCounts.get(pid);
        opt.textContent = `Plate ${pid} (${cnt} part${cnt === 1 ? "" : "s"})`;
        sel.appendChild(opt);
      }
      const allOpt = document.createElement("option");
      allOpt.value = "all";
      allOpt.textContent = `All Plates (${parts.length} parts)`;
      sel.appendChild(allOpt);
      state.focusTarget = `plate:${sortedPlates[0]}`;
      state.filterFocusedPlate = true;
    } else {
      const allOpt = document.createElement("option");
      allOpt.value = "all";
      allOpt.textContent = `All Parts (${parts.length})`;
      sel.appendChild(allOpt);
      state.focusTarget = "all";
      state.filterFocusedPlate = false;
    }

    if (parts.length > 1) {
      const grp = document.createElement("optgroup");
      grp.label = "Individual Parts";
      for (const p of parts) {
        const key = getPartKey(p);
        const opt = document.createElement("option");
        opt.value = `part:${key}`;
        opt.textContent = partLabels.get(key) || p.name;
        grp.appendChild(opt);
      }
      sel.appendChild(grp);
    }

    const focusPlateCb = document.getElementById("filter-focused-plate");
    if (focusPlateCb) {
      focusPlateCb.checked = state.filterFocusedPlate;
    }

    sel.value = state.focusTarget;
    if (!sel.dataset.boundChange) {
      sel.dataset.boundChange = "1";
      sel.addEventListener("change", (ev) => {
        state.focusTarget = ev.target.value || "all";
        const fpCb = document.getElementById("filter-focused-plate");
        if (state.focusTarget !== "all" && fpCb) {
          state.filterFocusedPlate = true;
          fpCb.checked = true;
        }
        renderFindingsList();
        rebuildViewports();
        frameCameraToBounds(state.primaryView);
        if (state.secondaryView) {
          syncTwinViewport(state.primaryView, state.secondaryView);
        }
      });
    }
  }

  function renderViewportLegend() {
    const leg = document.getElementById("viewport-legend");
    if (!leg) return;
    const items = [];
    if (state.overlays.overhang) {
      items.push(
        `<span class="legend-item"><i class="swatch" style="background:#ff9233"></i>Overhang &gt;60°</span>`,
        `<span class="legend-item"><i class="swatch" style="background:#ff4747"></i>&gt;75°</span>`
      );
    }
    if (state.overlays.bed) {
      items.push(
        `<span class="legend-item"><i class="swatch" style="background:#22d3ee"></i>Bed Z=0</span>`
      );
    }
    const selDataset = getDatasetByRole(state.selectedFindingDataset || getDefaultDatasetRole());
    const selectedIsNeck =
      selDataset &&
      state.selectedFindingId &&
      (selDataset.findings || []).some(
        (f) => f.id === state.selectedFindingId && f.category === "structural_neck"
      );
    if (state.overlays.necks || selectedIsNeck) {
      items.push(
        `<span class="legend-item"><i class="swatch" style="background:#ff47b6"></i>Neck</span>`
      );
    }
    leg.innerHTML = items.join("");
    leg.classList.toggle("hidden", items.length === 0);
  }

  function applyDiagnosticVertexColors(geom, baseHex, zMinRef, showOverhang, showBed) {
    const pos = geom.attributes.position;
    const count = pos.count;
    let colAttr = geom.attributes.color;
    if (!colAttr || colAttr.count !== count) {
      colAttr = new THREE.BufferAttribute(new Float32Array(count * 3), 3);
      geom.setAttribute("color", colAttr);
    }

    // Lift very dark filament colors (e.g. #1E2126 charcoal) above luminance floor 0.26 so silhouettes pop
    const baseColor = new THREE.Color(baseHex || "#58a6ff");
    const hsl = { h: 0, s: 0, l: 0 };
    baseColor.getHSL(hsl);
    if (hsl.l < 0.26) {
      baseColor.setHSL(hsl.h, Math.min(hsl.s, 0.32), 0.27);
    }

    const colOrange = new THREE.Color("#ff9233");
    const colRed = new THREE.Color("#ff4747");
    const colBed = new THREE.Color("#22d3ee");

    const vA = new THREE.Vector3();
    const vB = new THREE.Vector3();
    const vC = new THREE.Vector3();
    const e1 = new THREE.Vector3();
    const e2 = new THREE.Vector3();
    const nrm = new THREE.Vector3();

    for (let i = 0; i < count; i += 3) {
      vA.fromBufferAttribute(pos, i);
      vB.fromBufferAttribute(pos, i + 1);
      vC.fromBufferAttribute(pos, i + 2);
      e1.subVectors(vB, vA);
      e2.subVectors(vC, vA);
      nrm.crossVectors(e1, e2).normalize();

      const fz = (vA.z + vB.z + vC.z) / 3.0;
      let chosen = baseColor;

      if (showBed && nrm.z < -0.92 && fz <= zMinRef + 0.18) {
        chosen = colBed;
      } else if (showOverhang && nrm.z < -0.01 && fz > zMinRef + 0.25) {
        const negNz = -nrm.z;
        if (negNz >= 0.9659) {
          chosen = colRed;
        } else if (negNz >= 0.866) {
          chosen = colOrange;
        }
      }

      for (let k = 0; k < 3; k++) {
        colAttr.setXYZ(i + k, chosen.r, chosen.g, chosen.b);
      }
    }
    colAttr.needsUpdate = true;
  }

  function createViewport(canvas) {
    const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: false });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setClearColor(0x0b1017, 1);
    renderer.localClippingEnabled = true;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(42, 1, 0.5, 5000);
    camera.up.set(0, 0, 1);
    camera.position.set(160, -190, 145);

    // Camera-attached headlight guarantees underside & charcoal geometry stay brightly lit from every angle
    const headLight = new THREE.DirectionalLight(0xffffff, 0.65);
    headLight.position.set(0, 0, 1);
    camera.add(headLight);
    scene.add(camera);

    const controls = new THREE.OrbitControls(camera, canvas);
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.target.set(0, 0, 15);

    const hemi = new THREE.HemisphereLight(0xe2e8f0, 0x475569, 1.05);
    hemi.position.set(0, 0, 300);
    scene.add(hemi);

    const dirTop = new THREE.DirectionalLight(0xffffff, 0.82);
    dirTop.position.set(180, -220, 260);
    scene.add(dirTop);

    const dirRim = new THREE.DirectionalLight(0x93c5fd, 0.42);
    dirRim.position.set(-200, 180, 120);
    scene.add(dirRim);

    // Dedicated under-bed fill light from -Z so Bed Z=0 cyan & underside overhangs stay vivid
    const dirUnder = new THREE.DirectionalLight(0xe0f2fe, 0.72);
    dirUnder.position.set(0, -40, -260);
    scene.add(dirUnder);

    const plateGridsGroup = new THREE.Group();
    scene.add(plateGridsGroup);

    const axes = new THREE.AxesHelper(30);
    axes.position.set(-128, -128, 0.2);
    scene.add(axes);

    const modelGroup = new THREE.Group();
    const overlayGroup = new THREE.Group();
    scene.add(modelGroup);
    scene.add(overlayGroup);

    const clickableMarkers = [];

    const view = {
      canvas,
      renderer,
      scene,
      camera,
      controls,
      plateGridsGroup,
      axes,
      modelGroup,
      overlayGroup,
      clickableMarkers,
      boundsBox: new THREE.Box3(),
    };

    canvas.addEventListener("pointerdown", (ev) => {
      onCanvasPickMarker(ev, view);
    });
    canvas.addEventListener("pointermove", (ev) => {
      onCanvasHoverMarker(ev, view);
    });
    canvas.addEventListener("pointerleave", () => {
      const tip = document.getElementById("pin-tooltip");
      if (tip) tip.classList.add("hidden");
      canvas.style.cursor = "";
    });

    return view;
  }

  function clearGroup(grp) {
    const sharedGeoms = new Set(Object.values(state.geometries));
    while (grp.children.length > 0) {
      const ch = grp.children[grp.children.length - 1];
      grp.remove(ch);
      ch.traverse((obj) => {
        if (obj.geometry && !sharedGeoms.has(obj.geometry)) {
          obj.geometry.dispose();
        }
        if (obj.material) {
          if (Array.isArray(obj.material)) {
            for (const m of obj.material) {
              if (m && typeof m.dispose === "function") m.dispose();
            }
          } else if (typeof obj.material.dispose === "function") {
            obj.material.dispose();
          }
        }
      });
    }
  }

  function buildPerPlateGrids(view, visibleParts, overallBox) {
    clearGroup(view.plateGridsGroup);
    const byPlate = new Map();
    for (const pr of visibleParts) {
      const geom = state.geometries[pr.mesh_id];
      if (!geom) continue;
      const pid = Number(pr.plate_id || 1);
      if (!byPlate.has(pid)) byPlate.set(pid, new THREE.Box3());
      const pBox = byPlate.get(pid);
      if (geom.boundingBox) pBox.union(geom.boundingBox);
    }

    if (byPlate.size === 0) {
      const g = new THREE.GridHelper(256, 16, 0x334155, 0x1e293b);
      g.rotation.x = Math.PI / 2;
      view.plateGridsGroup.add(g);
      return;
    }

    let firstMin = null;
    for (const [, pBox] of byPlate.entries()) {
      const pc = new THREE.Vector3();
      pBox.getCenter(pc);
      const gz = Math.min(0, pBox.min.z);
      const grid = new THREE.GridHelper(256, 16, 0x334155, 0x1e293b);
      grid.rotation.x = Math.PI / 2;
      grid.position.set(pc.x, pc.y, gz);
      view.plateGridsGroup.add(grid);

      const tmpPlatePlane = new THREE.PlaneGeometry(256, 256);
      const borderGeom = new THREE.EdgesGeometry(tmpPlatePlane);
      tmpPlatePlane.dispose();
      const border = new THREE.LineSegments(
        borderGeom,
        new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.32 })
      );
      border.position.set(pc.x, pc.y, gz + 0.04);
      view.plateGridsGroup.add(border);

      if (!firstMin) {
        firstMin = new THREE.Vector3(pc.x - 128, pc.y - 128, gz);
      }
    }

    if (firstMin) {
      view.axes.position.set(firstMin.x, firstMin.y, firstMin.z + 0.15);
    } else {
      view.axes.position.set(overallBox.min.x - 10, overallBox.min.y - 10, Math.min(0, overallBox.min.z));
    }
  }

  function populateViewportScene(view, targetData, roleFilter, ghostBeforeData, datasetRole) {
    clearGroup(view.modelGroup);
    clearGroup(view.overlayGroup);
    view.clickableMarkers.length = 0;

    const sceneRole = datasetRole || (roleFilter === "after_" ? "after" : "before");
    const overallBox = new THREE.Box3();
    const allParts = (targetData && targetData.parts) || [];
    const partsById = new Map();
    const partsByName = new Map();
    for (const pr of allParts) {
      partsById.set(getPartKey(pr), pr);
      partsByName.set(pr.name, pr);
    }

    let visibleParts = allParts.filter((pr) => isPartInFocus(pr));
    if (!visibleParts.length) {
      visibleParts = allParts;
    }

    const splitActive =
      state.report.mode === "single" &&
      state.splitPreview.enabled &&
      (targetData.split_proposals || []).length > 0;

    let activeSplitProp = null;
    let splitVec = null;
    let splitPartBox = null;
    if (splitActive) {
      activeSplitProp =
        targetData.split_proposals[state.splitPreview.proposalIndex] ||
        targetData.split_proposals[0];
      const n = activeSplitProp.normal || [0, 0, 1];
      splitVec = new THREE.Vector3(n[0], n[1], n[2]).normalize();
    }

    for (const pr of visibleParts) {
      const geom = state.geometries[pr.mesh_id];
      if (!geom) continue;
      if (roleFilter && !pr.mesh_id.startsWith(roleFilter)) continue;

      const zMinRef = pr.stability ? pr.stability.z_min_offset_mm : 0.0;
      applyDiagnosticVertexColors(
        geom,
        pr.color,
        zMinRef,
        state.overlays.overhang,
        state.overlays.bed
      );

      // Strictly scope clipping & explosion to the single targeted part/instance ID!
      const isTargetSplitPart =
        splitActive &&
        activeSplitProp &&
        (activeSplitProp.part_id
          ? pr.part_id === activeSplitProp.part_id
          : pr.name === activeSplitProp.part_name);

      if (isTargetSplitPart && splitVec) {
        const posMm = state.splitPreview.positionMm;
        const liftMm = state.splitPreview.explodeMm;
        // Lower half stays anchored on Z=0; upper half lifts by +liftMm along splitVec
        const clipUpperLifted = new THREE.Plane(splitVec.clone(), -(posMm + liftMm));
        const clipLowerAnchored = new THREE.Plane(splitVec.clone().negate(), posMm);

        const matUpper = new THREE.MeshStandardMaterial({
          vertexColors: true,
          roughness: 0.48,
          metalness: 0.08,
          side: THREE.DoubleSide,
          clippingPlanes: [clipUpperLifted],
        });
        const matLower = new THREE.MeshStandardMaterial({
          vertexColors: true,
          roughness: 0.48,
          metalness: 0.08,
          side: THREE.DoubleSide,
          clippingPlanes: [clipLowerAnchored],
        });
        const mUp = new THREE.Mesh(geom, matUpper);
        const mLo = new THREE.Mesh(geom, matLower);
        mUp.position.copy(splitVec).multiplyScalar(liftMm);
        mLo.position.set(0, 0, 0);

        view.modelGroup.add(mUp);
        view.modelGroup.add(mLo);
        overallBox.expandByObject(mUp);
        overallBox.expandByObject(mLo);

        splitPartBox = new THREE.Box3();
        splitPartBox.expandByObject(mLo);
        splitPartBox.expandByObject(mUp);
      } else if (splitActive) {
        // Non-target sibling parts remain unclipped in place, subtly ghosted so they never distract
        const ghostSiblingMat = new THREE.MeshStandardMaterial({
          vertexColors: true,
          roughness: 0.55,
          metalness: 0.05,
          transparent: true,
          opacity: 0.16,
          depthWrite: false,
          side: THREE.DoubleSide,
        });
        const sibMesh = new THREE.Mesh(geom, ghostSiblingMat);
        view.modelGroup.add(sibMesh);
        overallBox.expandByObject(sibMesh);
      } else {
        const mat = new THREE.MeshStandardMaterial({
          vertexColors: true,
          roughness: 0.48,
          metalness: 0.08,
          side: THREE.DoubleSide,
        });
        const mesh = new THREE.Mesh(geom, mat);
        view.modelGroup.add(mesh);
        overallBox.expandByObject(mesh);
      }
    }

    if (ghostBeforeData) {
      for (const bpr of ghostBeforeData.parts || []) {
        if (!isPartInFocus(bpr)) continue;
        const bGeom = state.geometries[bpr.mesh_id];
        if (!bGeom) continue;
        const ghostMat = new THREE.MeshBasicMaterial({
          color: 0xff6b6b,
          wireframe: true,
          transparent: true,
          opacity: 0.26,
        });
        view.modelGroup.add(new THREE.Mesh(bGeom, ghostMat));
      }
    }

    if (overallBox.isEmpty()) {
      overallBox.setFromCenterAndSize(new THREE.Vector3(0, 0, 15), new THREE.Vector3(60, 60, 30));
    }
    view.boundsBox.copy(overallBox);

    buildPerPlateGrids(view, visibleParts, overallBox);

    const center = new THREE.Vector3();
    const size = new THREE.Vector3();
    overallBox.getCenter(center);
    overallBox.getSize(size);

    // Split plane visual helper scoped to the target split part's local bounds
    if (splitActive && splitVec) {
      const refBox = splitPartBox || overallBox;
      const pCenter = new THREE.Vector3();
      const pSize = new THREE.Vector3();
      refBox.getCenter(pCenter);
      refBox.getSize(pSize);
      const span = Math.max(pSize.x, pSize.y, 35) * 1.12;
      const planeGeom = new THREE.PlaneGeometry(span, span);
      const planeMat = new THREE.MeshBasicMaterial({
        color: 0x22d3ee,
        transparent: true,
        opacity: 0.15,
        side: THREE.DoubleSide,
        depthWrite: false,
      });
      const planeMesh = new THREE.Mesh(planeGeom, planeMat);
      const borderLines = new THREE.LineSegments(
        new THREE.EdgesGeometry(planeGeom),
        new THREE.LineBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.75 })
      );
      planeMesh.add(borderLines);
      const q = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), splitVec);
      planeMesh.quaternion.copy(q);
      planeMesh.position.copy(pCenter);
      if (Math.abs(splitVec.z) > 0.9) planeMesh.position.z = state.splitPreview.positionMm;
      else if (Math.abs(splitVec.y) > 0.9) planeMesh.position.y = state.splitPreview.positionMm;
      else planeMesh.position.x = state.splitPreview.positionMm;
      view.overlayGroup.add(planeMesh);
    }

    // Diagnostic 3D pins (dual-pass X-ray + dataset-scoped selection!)
    const pinRadius = Math.max(1.0, Math.min(2.6, Math.max(size.x, size.y, size.z) * 0.018));
    const findingsSources = [{ role: sceneRole, data: targetData }];
    if (ghostBeforeData && state.findingsDataset === "before") {
      findingsSources.push({ role: "before", data: ghostBeforeData });
    }

    for (const src of findingsSources) {
      if (ghostBeforeData && src.role !== state.findingsDataset) continue;
      const srcPartsById = new Map();
      const srcPartsByName = new Map();
      for (const p of src.data.parts || []) {
        srcPartsById.set(getPartKey(p), p);
        srcPartsByName.set(p.name, p);
      }

      for (const f of src.data.findings || []) {
        if (!isFindingInFocus(f)) continue;

        const isSelected =
          state.selectedFindingDataset === src.role &&
          (f.id === state.selectedFindingId || state.selectedGroupSiblingIds.has(f.id));

        // Hide unselected pins cleanly during exploded Split Preview so pins never float in the gap
        if (splitActive && !isSelected) continue;

        const [fx, fy, fz] = f.location_mm || [0, 0, 0];
        const isNeck = f.category === "structural_neck";
        const isIslandOrCant =
          f.category === "floating_island" ||
          f.category === "cantilever" ||
          f.category === "overhang";

        // Always render the selected finding even when its global overlay checkbox is unchecked!
        if (!isSelected) {
          if (isNeck && !state.overlays.necks) continue;
          if (isIslandOrCant && !state.overlays.pins) continue;
          if (!isNeck && !isIslandOrCant && !state.overlays.pins) continue;
        }

        const colorHex = isSelected
          ? 0x22d3ee
          : f.category === "floating_island" || f.severity === "critical"
          ? 0xff4d4f
          : isNeck
          ? 0xff47b6
          : f.severity === "high"
          ? 0xf0883e
          : 0x38bdf8;

        const markerUserData = {
          findingId: f.id,
          datasetRole: src.role,
          title: stripPartSuffix(f.title, f.part_name),
          sevLabel: SEV_SHORT[f.severity] || "INFO",
          location: [fx, fy, fz],
        };

        // Pass 1: Solid depth-tested sphere
        const coreSphere = new THREE.Mesh(
          new THREE.SphereGeometry(isSelected ? pinRadius * 1.35 : pinRadius, 16, 16),
          new THREE.MeshBasicMaterial({ color: colorHex })
        );
        coreSphere.position.set(fx, fy, fz);
        coreSphere.renderOrder = 2;
        coreSphere.userData = markerUserData;
        view.overlayGroup.add(coreSphere);
        view.clickableMarkers.push(coreSphere);

        // Pass 2: X-ray depthTest:false halo so interior pins remain visible & clickable
        const xrayHalo = new THREE.Mesh(
          new THREE.SphereGeometry(isSelected ? pinRadius * 1.75 : pinRadius * 1.25, 16, 16),
          new THREE.MeshBasicMaterial({
            color: colorHex,
            transparent: true,
            opacity: isSelected ? 0.48 : 0.34,
            depthTest: false,
            depthWrite: false,
          })
        );
        xrayHalo.position.set(fx, fy, fz);
        xrayHalo.renderOrder = 10;
        xrayHalo.userData = markerUserData;
        view.overlayGroup.add(xrayHalo);
        view.clickableMarkers.push(xrayHalo);

        // Selected marker bright white/cyan X-ray ring
        if (isSelected) {
          const selRing = new THREE.Mesh(
            new THREE.RingGeometry(pinRadius * 2.0, pinRadius * 2.75, 28),
            new THREE.MeshBasicMaterial({
              color: 0xffffff,
              side: THREE.DoubleSide,
              transparent: true,
              opacity: 0.92,
              depthTest: false,
              depthWrite: false,
            })
          );
          selRing.position.set(fx, fy, fz);
          selRing.renderOrder = 12;
          view.overlayGroup.add(selRing);
        }

        const stemH = Math.max(0.5, fz - Math.min(0, overallBox.min.z));
        const stem = new THREE.Mesh(
          new THREE.CylinderGeometry(pinRadius * 0.12, pinRadius * 0.12, stemH, 8),
          new THREE.MeshBasicMaterial({
            color: colorHex,
            transparent: true,
            opacity: isSelected ? 0.85 : 0.45,
          })
        );
        stem.rotation.x = Math.PI / 2;
        stem.position.set(fx, fy, fz - stemH * 0.5);
        view.overlayGroup.add(stem);

        if (isNeck && (state.overlays.necks || isSelected)) {
          const partRef =
            (f.part_id && srcPartsById.get(f.part_id)) ||
            srcPartsByName.get(f.part_name) ||
            partsById.get(f.part_id) ||
            partsByName.get(f.part_name);
          const ext =
            (partRef && partRef.topology && partRef.topology.extents_mm) || [24, 24, 24];
          const ax = (f.metrics && f.metrics.axis) || "Z";
          const rawU =
            (f.metrics && f.metrics.span_u_mm) || (ax === "X" ? ext[1] : ext[0]) * 0.55;
          const rawV =
            (f.metrics && f.metrics.span_v_mm) || (ax === "Z" ? ext[1] : ext[2]) * 0.55;
          const wSpan = Math.min(42, Math.max(8, rawU * 1.15));
          const hSpan = Math.min(42, Math.max(8, rawV * 1.15));

          const neckGeom = new THREE.PlaneGeometry(wSpan, hSpan);
          const neckGroup = new THREE.Group();
          const fillMesh = new THREE.Mesh(
            neckGeom,
            new THREE.MeshBasicMaterial({
              color: 0xff47b6,
              transparent: true,
              opacity: isSelected ? 0.14 : 0.08,
              side: THREE.DoubleSide,
              depthWrite: false,
            })
          );
          const outline = new THREE.LineSegments(
            new THREE.EdgesGeometry(neckGeom),
            new THREE.LineBasicMaterial({
              color: isSelected ? 0xffffff : 0xff47b6,
              transparent: true,
              opacity: 0.92,
              depthTest: !isSelected,
            })
          );
          outline.renderOrder = 11;
          neckGroup.add(fillMesh);
          neckGroup.add(outline);
          if (ax === "X") neckGroup.rotation.y = Math.PI / 2;
          else if (ax === "Y") neckGroup.rotation.x = Math.PI / 2;
          neckGroup.position.set(fx, fy, fz);
          view.overlayGroup.add(neckGroup);
        }
      }
    }

    renderViewportLegend();
  }

  function frameCameraToBounds(view) {
    applyCameraPreset("iso", view, true);
  }

  function applyCameraPreset(preset, explicitView, instant) {
    const view = explicitView || state.primaryView;
    if (!view) return;
    const box = view.boundsBox;
    const center = new THREE.Vector3();
    const size = new THREE.Vector3();
    box.getCenter(center);
    box.getSize(size);
    const maxDim = Math.max(size.x, size.y, size.z, 25);
    const dist = maxDim * 1.45;

    const endPos = center.clone();
    if (preset === "front") {
      endPos.set(center.x, center.y - dist * 1.38, center.z + dist * 0.06);
    } else if (preset === "right") {
      endPos.set(center.x + dist * 1.38, center.y, center.z + dist * 0.06);
    } else if (preset === "top") {
      endPos.set(center.x, center.y - dist * 0.03, center.z + dist * 1.45);
    } else if (preset === "bottom") {
      endPos.set(center.x, center.y - dist * 0.1, center.z - dist * 1.38);
    } else {
      endPos.set(center.x + dist * 0.72, center.y - dist * 0.9, center.z + dist * 0.65);
    }

    view.camera.near = Math.max(0.1, maxDim * 0.005);
    view.camera.far = Math.max(2000, maxDim * 20);
    view.camera.updateProjectionMatrix();

    if (instant) {
      view.controls.target.copy(center);
      view.camera.position.copy(endPos);
      view.controls.update();
      return;
    }

    state.flyAnim = {
      startTime: performance.now(),
      durationMs: 420,
      startTarget: view.controls.target.clone(),
      endTarget: center,
      startPos: view.camera.position.clone(),
      endPos,
      view,
    };
  }

  function syncTwinViewport(source, dest) {
    if (!dest || state.syncingControls) return;
    state.syncingControls = true;
    dest.camera.position.copy(source.camera.position);
    dest.camera.quaternion.copy(source.camera.quaternion);
    dest.controls.target.copy(source.controls.target);
    dest.controls.update();
    state.syncingControls = false;
  }

  function flyCameraTo(x, y, z, datasetRole) {
    let view = state.primaryView;
    if (
      state.report.mode === "compare" &&
      state.compareMode === "sidebyside" &&
      state.secondaryView
    ) {
      view = datasetRole === "before" ? state.primaryView : state.secondaryView;
    }
    if (!view) return;

    const boxSize = new THREE.Vector3();
    view.boundsBox.getSize(boxSize);
    const zoomDist = Math.max(26, Math.max(boxSize.x, boxSize.y, boxSize.z) * 0.6);

    const startTarget = view.controls.target.clone();
    const endTarget = new THREE.Vector3(x, y, z);
    const dir = view.camera.position.clone().sub(startTarget).normalize();
    if (dir.lengthSq() < 0.01) dir.set(0.6, -0.7, 0.5).normalize();
    const startPos = view.camera.position.clone();
    const endPos = endTarget.clone().addScaledVector(dir, zoomDist);

    state.flyAnim = {
      startTime: performance.now(),
      durationMs: 450,
      startTarget,
      endTarget,
      startPos,
      endPos,
      view,
    };
  }

  function onCanvasHoverMarker(ev, view) {
    const tip = document.getElementById("pin-tooltip");
    if (!tip || !view.clickableMarkers.length) return;
    const rect = view.canvas.getBoundingClientRect();
    const ndc = new THREE.Vector2(
      ((ev.clientX - rect.left) / rect.width) * 2 - 1,
      -((ev.clientY - rect.top) / rect.height) * 2 + 1
    );
    const raycaster = new THREE.Raycaster();
    raycaster.setFromCamera(ndc, view.camera);
    const hits = raycaster.intersectObjects(view.clickableMarkers, false);
    if (hits.length > 0) {
      const ud = hits[0].object.userData;
      view.canvas.style.cursor = "pointer";
      const wrapRect = document.getElementById("canvases-wrap").getBoundingClientRect();
      const leftPx = Math.min(wrapRect.width - 250, Math.max(8, ev.clientX - wrapRect.left + 12));
      const topPx = Math.max(8, ev.clientY - wrapRect.top - 10);
      tip.style.left = `${leftPx}px`;
      tip.style.top = `${topPx}px`;
      const rolePrefix =
        state.report && state.report.mode === "compare"
          ? `${ud.datasetRole === "before" ? "Before" : "After"} • `
          : "";
      tip.innerHTML = `<strong>[${escapeHtml(rolePrefix + ud.findingId)} • ${escapeHtml(ud.sevLabel)}]</strong>${escapeHtml(ud.title)}<br><span>Click pin to inspect</span>`;
      tip.classList.remove("hidden");
    } else {
      view.canvas.style.cursor = "";
      tip.classList.add("hidden");
    }
  }

  function onCanvasPickMarker(ev, view) {
    if (!view.clickableMarkers.length) return;
    const rect = view.canvas.getBoundingClientRect();
    const ndc = new THREE.Vector2(
      ((ev.clientX - rect.left) / rect.width) * 2 - 1,
      -((ev.clientY - rect.top) / rect.height) * 2 + 1
    );
    const raycaster = new THREE.Raycaster();
    raycaster.setFromCamera(ndc, view.camera);
    const hits = raycaster.intersectObjects(view.clickableMarkers, false);
    if (hits.length > 0) {
      const ud = hits[0].object.userData || {};
      if (ud.findingId) selectFindingById(ud.findingId, true, null, ud.datasetRole);
    }
  }

  function resizeViewports() {
    for (const v of [state.primaryView, state.secondaryView]) {
      if (!v || v.canvas.parentElement.classList.contains("hidden")) continue;
      const w = v.canvas.parentElement.clientWidth || 400;
      const h = v.canvas.parentElement.clientHeight || 360;
      v.renderer.setSize(w, h, false);
      v.camera.aspect = w / h;
      v.camera.updateProjectionMatrix();
    }
  }

  function renderHeaderAndCompareRibbon() {
    const rep = state.report;
    const p = rep.parameters;
    const active = rep.after || rep.baseline;
    document.getElementById("report-title").textContent =
      rep.mode === "compare"
        ? `Print Audit: ${rep.baseline.label} → ${rep.after.label}`
        : `Print Audit: ${rep.baseline.label}`;

    const pills = document.getElementById("meta-pills");
    pills.innerHTML = "";
    const addPill = (txt, cls) => {
      const el = document.createElement("span");
      el.className = "pill" + (cls ? " " + cls : "");
      el.textContent = txt;
      pills.appendChild(el);
    };
    addPill(`${p.material_display} (${p.nozzle_mm}mm)`);
    addPill(`Type: ${p.object_type}`);
    addPill(`${active.summary.filament_g}g / ${active.summary.print_time_min}m`);
    addPill(
      active.strict_gate.passed ? "Support-Free: PASS" : "Support-Free: FAIL",
      active.strict_gate.passed ? "pass" : "fail"
    );

    const baseNote = document.getElementById("support-baseline-note");
    if (baseNote) {
      const probedG = Number(active.summary.extra_support_g || 0);
      baseNote.textContent =
        probedG > 0
          ? `Baseline: 0g supports enabled (${probedG.toFixed(2)}g probed if Tree Supports ON)`
          : "Baseline: 0g supports enabled";
    }

    const ribbon = document.getElementById("compare-ribbon");
    if (rep.mode === "compare" && rep.comparison) {
      ribbon.classList.remove("hidden");
      document.getElementById("compare-view-controls").style.display = "inline-flex";
      document.getElementById("split-preview-bar").classList.add("hidden");
      const md = rep.comparison.metrics_diff;
      const items = [
        ["Floating Islands", md.floating_islands],
        ["Cantilevers", md.cantilever_jumps],
        ["Overhang mm²", md.overhang_area_threshold_mm2],
        ["Bambu Warnings", md.bambu_warnings_count],
        ["Extra Support g", md.extra_support_g],
        ["Filament g", md.filament_g],
        ["Rigidity EI", md.min_critical_ei_nmm2],
      ];
      ribbon.innerHTML = items
        .map(([label, row]) => {
          const sign = row.delta > 0 ? "+" : "";
          return `<div class="diff-stat"><strong>${escapeHtml(label)}:</strong> ${row.before} &rarr; ${row.after} (${sign}${row.delta})</div>`;
        })
        .join("");
    } else {
      ribbon.classList.add("hidden");
      setupSplitPreviewControls(rep.baseline);
    }
  }

  function updateSplitSpecHtml(prop) {
    const specBox = document.getElementById("split-joinery-spec");
    if (!specBox || !prop) return;
    const recPos = Number(prop.position_mm);
    const curPos = Number(state.splitPreview.positionMm);
    const customNote =
      Math.abs(curPos - recPos) > 0.25
        ? `<span class="custom-cut-note">Custom cut at ${escapeHtml(prop.axis)} = ${curPos.toFixed(1)} mm — metrics below reflect recommended ${escapeHtml(prop.axis)} = ${recPos.toFixed(1)} mm</span>`
        : "";
    specBox.innerHTML =
      customNote +
      `<strong>${escapeHtml(prettifyUnits(prop.joinery_type))}:</strong> ${formatInlineCode(prop.joinery_spec)} ` +
      `<em>(Cut area ~${escapeHtml(prop.cut_area_mm2)} mm², eliminates ~${escapeHtml(prop.eliminated_overhang_pct)}% overhang)</em>`;
  }

  function setupSplitPreviewControls(targetData) {
    const proposals = targetData.split_proposals || [];
    const bar = document.getElementById("split-preview-bar");
    if (!proposals.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    const toggleCb = document.getElementById("toggle-split-preview");
    const sel = document.getElementById("split-proposal-select");
    const posSlider = document.getElementById("split-pos-slider");
    const posVal = document.getElementById("split-pos-val");
    const resetCutBtn = document.getElementById("btn-reset-cut");
    const expSlider = document.getElementById("split-explode-slider");
    const expVal = document.getElementById("split-explode-val");
    const specBox = document.getElementById("split-joinery-spec");

    sel.innerHTML = proposals
      .map((p, idx) => `<option value="${idx}">${escapeHtml(prettifyUnits(p.label))}</option>`)
      .join("");

    const syncProposalBounds = (idx) => {
      const prop = proposals[idx] || proposals[0];
      state.splitPreview.proposalIndex = idx;
      state.splitPreview.positionMm = Number(prop.position_mm);
      const axisIdx = prop.axis === "X" ? 0 : prop.axis === "Y" ? 1 : 2;
      let lo = 0;
      let hi = 50;
      const matchedPart = (targetData.parts || []).find((pt) =>
        prop.part_id ? pt.part_id === prop.part_id : pt.name === prop.part_name
      );
      const boundParts = matchedPart ? [matchedPart] : targetData.parts || [];
      if (boundParts.length) {
        lo = Math.min(...boundParts.map((pt) => pt.topology.bbox_min_mm[axisIdx]));
        hi = Math.max(...boundParts.map((pt) => pt.topology.bbox_max_mm[axisIdx]));
      }
      posSlider.min = (lo + 0.6).toFixed(1);
      posSlider.max = (hi - 0.6).toFixed(1);
      posSlider.value = prop.position_mm;
      posVal.textContent = Number(prop.position_mm).toFixed(1);
      expVal.textContent = expSlider.value;
      updateSplitSpecHtml(prop);
    };

    const focusTargetSplitPart = (prop) => {
      const focusSel = document.getElementById("focus-select");
      const targetKey = prop && (prop.part_id || prop.part_name);
      if (!targetKey || !focusSel) return;
      const partOptVal = `part:${targetKey}`;
      if (Array.from(focusSel.options).some((o) => o.value === partOptVal)) {
        state.focusTarget = partOptVal;
        focusSel.value = partOptVal;
      }
    };

    syncProposalBounds(0);

    toggleCb.addEventListener("change", (ev) => {
      const on = ev.target.checked;
      state.splitPreview.enabled = on;
      posSlider.disabled = !on;
      expSlider.disabled = !on;
      resetCutBtn.disabled = !on;
      specBox.classList.toggle("hidden", !on);

      const prop = proposals[state.splitPreview.proposalIndex] || proposals[0];
      const focusSel = document.getElementById("focus-select");
      if (on) {
        state.focusBeforeSplit = state.focusTarget;
        focusTargetSplitPart(prop);
      } else if (state.focusBeforeSplit && focusSel) {
        state.focusTarget = state.focusBeforeSplit;
        focusSel.value = state.focusTarget;
        state.focusBeforeSplit = null;
      }
      renderFindingsList();
      rebuildViewports();
      frameCameraToBounds(state.primaryView);
    });

    sel.addEventListener("change", (ev) => {
      const idx = Number(ev.target.value) || 0;
      syncProposalBounds(idx);
      if (state.splitPreview.enabled) {
        focusTargetSplitPart(proposals[idx] || proposals[0]);
        renderFindingsList();
        rebuildViewports();
        frameCameraToBounds(state.primaryView);
      }
    });

    posSlider.addEventListener("input", (ev) => {
      state.splitPreview.positionMm = Number(ev.target.value);
      posVal.textContent = state.splitPreview.positionMm.toFixed(1);
      updateSplitSpecHtml(proposals[state.splitPreview.proposalIndex] || proposals[0]);
      if (state.splitPreview.enabled) rebuildViewports();
    });

    resetCutBtn.addEventListener("click", () => {
      const prop = proposals[state.splitPreview.proposalIndex] || proposals[0];
      if (!prop) return;
      state.splitPreview.positionMm = Number(prop.position_mm);
      posSlider.value = prop.position_mm;
      posVal.textContent = Number(prop.position_mm).toFixed(1);
      updateSplitSpecHtml(prop);
      if (state.splitPreview.enabled) rebuildViewports();
    });

    expSlider.addEventListener("input", (ev) => {
      state.splitPreview.explodeMm = Number(ev.target.value);
      expVal.textContent = String(state.splitPreview.explodeMm);
      if (state.splitPreview.enabled) rebuildViewports();
    });
  }

  function syncDatasetFilterPills() {
    const grp = document.getElementById("findings-dataset-filters");
    if (!grp) return;
    const isCompare = Boolean(state.report && state.report.mode === "compare" && state.report.after);
    grp.classList.toggle("hidden", !isCompare);
    for (const btn of grp.querySelectorAll("[data-ds]")) {
      btn.classList.toggle("active", btn.dataset.ds === state.findingsDataset);
    }
  }

  function highlightRecRowsForActiveFinding() {
    const recsRole = getDefaultDatasetRole();
    const active = getDatasetByRole(recsRole);
    const recsById = new Map(((active && active.recommendations) || []).map((r) => [r.id, r]));
    const sameDataset = state.selectedFindingDataset === recsRole;
    for (const tr of document.querySelectorAll("#recs-tbody tr")) {
      const cb = tr.querySelector("input[type='checkbox']");
      const rec = cb && recsById.get(cb.dataset.recId);
      const targets = (rec && rec.target_findings) || [];
      const matches = Boolean(
        sameDataset &&
          state.selectedFindingId &&
          (targets.includes(state.selectedFindingId) ||
            Array.from(state.selectedGroupSiblingIds).some((sid) => targets.includes(sid)))
      );
      tr.classList.toggle("row-targets-active-finding", matches);
    }
  }

  function selectFindingById(findingId, scrollIntoView, siblingIds, datasetRole) {
    const role = datasetRole || state.findingsDataset || getDefaultDatasetRole();
    const dataset = getDatasetByRole(role);
    if (!dataset) return;
    const found = (dataset.findings || []).find((f) => f.id === findingId);
    if (!found || !found.location_mm) return;

    state.selectedFindingDataset = role;
    state.selectedFindingId = findingId;
    state.selectedGroupSiblingIds = new Set(siblingIds || [findingId]);

    if (state.findingsDataset !== role) {
      state.findingsDataset = role;
      syncDatasetFilterPills();
    }

    let switchedPlate = false;
    if (!isFindingInFocus(found)) {
      const focusSel = document.getElementById("focus-select");
      const plateVal = `plate:${found.plate_id}`;
      const hasPlateOpt =
        focusSel && Array.from(focusSel.options).some((o) => o.value === plateVal);
      state.focusTarget = hasPlateOpt ? plateVal : "all";
      if (focusSel) focusSel.value = state.focusTarget;
      switchedPlate = true;
    }

    // Ensure the finding isn't hidden by severity filter when jumped to from a Fix chip or 3D pin
    if (!matchesSeverityFilter(found)) {
      state.findingSevFilter = "all";
      for (const p of document.querySelectorAll("#findings-sev-filters .sev-pill")) {
        p.classList.toggle("active", p.dataset.sev === "all");
      }
    }

    renderFindingsList();
    highlightRecRowsForActiveFinding();
    rebuildViewports();

    if (switchedPlate) {
      frameCameraToBounds(state.primaryView);
      if (state.secondaryView) {
        syncTwinViewport(state.primaryView, state.secondaryView);
      }
    }

    if (scrollIntoView) {
      const cardEl = document.querySelector(
        `.finding-card[data-dataset-role="${role}"][data-group-ids*="${findingId}"]`
      );
      if (cardEl) cardEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    flyCameraTo(found.location_mm[0], found.location_mm[1], found.location_mm[2], role);
  }

  function matchesSeverityFilter(f) {
    if (state.findingSevFilter === "high") {
      return f.severity === "critical" || f.severity === "high";
    }
    if (state.findingSevFilter === "medium") {
      return f.severity === "medium" || f.severity === "low";
    }
    return true;
  }

  function groupNearDuplicateFindings(findings, datasetRole) {
    const groups = [];
    const byKey = new Map();
    for (const f of findings) {
      const zBucket = f.location_mm ? (Math.round(f.location_mm[2] * 4) / 4).toFixed(2) : "0";
      const baseTitle = stripPartSuffix(f.title, f.part_name);
      const partKey = f.part_id || f.part_name;
      const key = `${datasetRole}|${f.plate_id}|${partKey}|${f.category}|${baseTitle}|${zBucket}`;
      if (byKey.has(key)) {
        byKey.get(key).siblings.push(f);
      } else {
        const g = { key, baseTitle, siblings: [f] };
        byKey.set(key, g);
        groups.push(g);
      }
    }
    return groups;
  }

  function renderFindingsList() {
    const role = state.findingsDataset || getDefaultDatasetRole();
    const dataset = getDatasetByRole(role);
    const allFindings = (dataset && dataset.findings) || [];
    const partLabels = buildPartDisplayLabels((dataset && dataset.parts) || []);
    const filtered = allFindings.filter(
      (f) => (!state.filterFocusedPlate || isFindingInFocus(f)) && matchesSeverityFilter(f)
    );
    const grouped = groupNearDuplicateFindings(filtered, role);

    const isFiltered = filtered.length !== allFindings.length;
    document.getElementById("findings-count").textContent = isFiltered
      ? `${filtered.length} / ${allFindings.length}`
      : String(allFindings.length);

    const list = document.getElementById("findings-list");
    const hadKeyboardFocus = Boolean(document.activeElement && list.contains(document.activeElement));
    list.innerHTML = "";

    if (!grouped.length) {
      list.innerHTML = `<div class="finding-card"><div class="finding-top">No findings match the current filter</div><div class="finding-detail">Uncheck "Focused Plate" or select "All" severities to inspect all ${allFindings.length} item(s).</div></div>`;
      return;
    }

    for (const grp of grouped) {
      const sibs = grp.siblings;
      const curIdx = (state.duplicateCycleMap.get(grp.key) || 0) % sibs.length;
      const f = sibs[curIdx];
      const allIds = sibs.map((s) => s.id);
      const isSelected =
        state.selectedFindingDataset === role && allIds.includes(state.selectedFindingId);

      const card = document.createElement("div");
      card.className = `finding-card sev-${f.severity}` + (isSelected ? " selected" : "");
      card.setAttribute("role", "button");
      card.setAttribute("tabindex", "0");
      card.setAttribute("aria-pressed", isSelected ? "true" : "false");
      card.dataset.datasetRole = role;
      card.dataset.findingId = f.id;
      card.dataset.groupIds = allIds.join(",");

      const [x, y, z] = f.location_mm || [0, 0, 0];
      const sevLabel = SEV_SHORT[f.severity] || "INFO";
      const partDisplay = (f.part_id && partLabels.get(f.part_id)) || f.part_name;
      const dupHtml =
        sibs.length > 1
          ? `<span class="dup-badge" title="Grouped symmetric/duplicate findings (${allIds.join(", ")}) — click or press Enter/Space repeatedly to cycle coordinates">&times;${sibs.length}</span>`
          : "";
      const idLabel = sibs.length > 1 ? `${f.id} (${curIdx + 1}/${sibs.length})` : f.id;

      card.innerHTML = `
        <div class="finding-meta-row">
          <div class="finding-badges">
            <span class="sev-badge sev-badge-${escapeHtml(f.severity)}">${escapeHtml(sevLabel)}</span>
            <span class="part-pill" title="${escapeHtml(partDisplay)}">${escapeHtml(partDisplay)}</span>
            ${dupHtml}
          </div>
          <span class="finding-coord">P${escapeHtml(f.plate_id)} (${x.toFixed(1)}, ${y.toFixed(1)}, ${z.toFixed(1)})</span>
        </div>
        <div class="finding-top">[${escapeHtml(idLabel)}] ${escapeHtml(grp.baseTitle)}</div>
        <div class="finding-detail">${formatInlineCode(f.detail)}</div>
      `;

      const activateCard = () => {
        let nextIdx = curIdx;
        if (isSelected && sibs.length > 1) {
          nextIdx = (curIdx + 1) % sibs.length;
          state.duplicateCycleMap.set(grp.key, nextIdx);
        }
        const chosen = sibs[nextIdx];
        selectFindingById(chosen.id, false, allIds, role);
      };

      card.addEventListener("click", activateCard);
      card.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          activateCard();
        }
      });

      list.appendChild(card);
    }

    if (hadKeyboardFocus && state.selectedFindingId) {
      const selCard = list.querySelector(".finding-card.selected");
      if (selCard) selCard.focus({ preventScroll: true });
    }
  }

  function formatPctCell(val, invertGood) {
    const num = Number(val) || 0;
    if (Math.abs(num) < 0.05) return `<span class="neutral">0%</span>`;
    const sign = num > 0 ? "+" : "";
    const isGood = invertGood ? num < 0 : num > 0;
    const cls = isGood ? "pos-good" : "neg-bad";
    return `<span class="${cls}">${sign}${num.toFixed(1)}%</span>`;
  }

  function formatSupportCell(d) {
    const g = Number(d.support_waste_g) || 0;
    if (d.support_is_new) {
      return `<span class="neg-bad">New</span><span class="rec-sub">+${g.toFixed(2)}g</span>`;
    }
    const gSign = g >= 0 ? "+" : "";
    return `${formatPctCell(d.support_waste_pct, true)}<span class="rec-sub">${gSign}${g.toFixed(1)}g</span>`;
  }

  function combineWithDiminishingReturns(pcts, maxPositiveCap) {
    const pos = pcts.filter((v) => v > 0).sort((a, b) => b - a);
    const neg = pcts.filter((v) => v < 0);
    const weights = [1.0, 0.55, 0.3, 0.15];
    let netPos = 0.0;
    for (let i = 0; i < pos.length; i++) {
      const w = i < weights.length ? weights[i] : 0.1;
      netPos += pos[i] * w;
    }
    const cappedPos = Math.min(maxPositiveCap, netPos);
    let mult = 1.0 + cappedPos / 100.0;
    for (const n of neg) {
      mult *= 1.0 + n / 100.0;
    }
    return Number(((mult - 1.0) * 100.0).toFixed(1));
  }

  function detectSelectionConflicts(selectedRecs) {
    const ids = new Set(selectedRecs.map((r) => r.id));
    const hasSupportAdd = ids.has("rec_slicer_tree_supports");
    const hasSupportElim = selectedRecs.some(
      (r) =>
        r.id === "rec_cad_chamfer_teardrop" ||
        r.id === "rec_cad_chamfer_vault" ||
        r.category === "split" ||
        r.id.startsWith("rec_split_")
    );
    const conflicts = [];
    if (hasSupportAdd && hasSupportElim) {
      conflicts.push(
        "Conflict: Tree Supports are selected alongside a support-eliminating CAD/Split fix."
      );
    }

    const active = state.report && (state.report.after || state.report.baseline);
    const firstSplit = active && active.split_proposals && active.split_proposals[0];
    const hasZSplit =
      selectedRecs.some((r) => r.category === "split" || r.id.startsWith("rec_split_")) &&
      (!firstSplit || firstSplit.axis === "Z");
    if (ids.has("rec_orient_90_side") && hasZSplit) {
      conflicts.push(
        "Conflict: 90° side rotation changes the build axis used by the horizontal Z-beltline split."
      );
    }
    return conflicts;
  }

  function computeCombinedDeltas(selectedRecs) {
    const active = state.report && (state.report.after || state.report.baseline);
    const allRecs = (active && active.recommendations) || [];
    const maxProbedSupportG = Math.max(
      Number((active && active.summary && active.summary.extra_support_g) || 0),
      ...allRecs
        .filter((r) => r.deltas && r.deltas.support_is_new)
        .map((r) => Number(r.deltas.support_waste_g || 0)),
      0
    );

    const rigPcts = [];
    const zPcts = [];
    const snapPcts = [];
    let supPct = 0.0;
    let supG = 0.0;
    let hasNewSupport = false;
    let hasSupportElim = false;
    let filPct = 0.0;
    let filG = 0.0;
    let timePct = 0.0;
    let timeMin = 0.0;
    let surfaceScore = 0;

    for (const r of selectedRecs) {
      const d = r.deltas;
      rigPcts.push(Number(d.bending_rigidity_pct || 0));
      zPcts.push(Number(d.z_layer_strength_pct || 0));
      snapPcts.push(Number(d.flex_snap_safety_pct || 0));
      if (d.support_is_new) {
        hasNewSupport = true;
      } else {
        supPct += d.support_waste_pct || 0;
        if ((d.support_waste_pct || 0) < -5) hasSupportElim = true;
      }
      supG += d.support_waste_g || 0;
      filPct += d.total_filament_pct || 0;
      filG += d.total_filament_g || 0;
      timePct += d.print_time_pct || 0;
      timeMin += d.print_time_min || 0;
      if (d.surface_quality === "Better") surfaceScore += 1;
      else if (d.surface_quality === "Worse") surfaceScore -= 1;
    }

    // Never remove more support grams than exist in the probed support baseline
    const clampedSupG = maxProbedSupportG > 0 ? Math.max(-maxProbedSupportG, supG) : Math.max(0, supG);
    const stackedStructural = rigPcts.filter((v) => v > 0).length >= 2 || zPcts.filter((v) => v > 0).length >= 2;

    return {
      bending_rigidity_pct: combineWithDiminishingReturns(rigPcts, 250.0),
      z_layer_strength_pct: combineWithDiminishingReturns(zPcts, 250.0),
      flex_snap_safety_pct: combineWithDiminishingReturns(snapPcts, 200.0),
      support_waste_pct: Number(Math.max(-100.0, supPct).toFixed(1)),
      support_waste_g: Number(clampedSupG.toFixed(2)),
      support_is_new_only: hasNewSupport && !hasSupportElim && clampedSupG > 0,
      diminishing_applied: stackedStructural,
      total_filament_pct: Number(filPct.toFixed(1)),
      total_filament_g: Number(filG.toFixed(2)),
      print_time_pct: Number(timePct.toFixed(1)),
      print_time_min: Number(timeMin.toFixed(1)),
      surface_quality: surfaceScore > 0 ? "Better" : surfaceScore < 0 ? "Worse" : "Same",
    };
  }

  function buildActionPrompt(selectedRecs, combined) {
    const active = state.report.after || state.report.baseline;
    const lines = [
      `Apply the following ${selectedRecs.length} approved 3D printability & statics fixes to \`${active.label}\`:`,
      "",
    ];
    for (const r of selectedRecs) {
      lines.push(`- **[${r.category.toUpperCase()}] ${prettifyUnits(r.title)}**: ${r.agent_prompt}`);
    }
    lines.push("");
    const supSummary = combined.support_is_new_only
      ? `Support +${combined.support_waste_g}g (New)`
      : `Support Waste ${combined.support_waste_pct >= 0 ? "+" : ""}${combined.support_waste_pct}% (${combined.support_waste_g >= 0 ? "+" : ""}${combined.support_waste_g}g)`;
    lines.push(
      `Expected combined impact: Bending Rigidity ${combined.bending_rigidity_pct >= 0 ? "+" : ""}${combined.bending_rigidity_pct}%, ` +
        `Z-Layer Strength ${combined.z_layer_strength_pct >= 0 ? "+" : ""}${combined.z_layer_strength_pct}%, ` +
        `${supSummary}, Surface: ${combined.surface_quality}.`
    );
    lines.push(
      "After applying the edits, re-run `audit_print.py <before> --compare <after> --probe-supports` to verify the improvements."
    );
    return lines.join("\n");
  }

  function updateWhatIfSummary() {
    const active = state.report.after || state.report.baseline;
    const recs = active.recommendations || [];
    const chosen = recs.filter((r) => state.selectedRecIds.has(r.id));
    const comb = computeCombinedDeltas(chosen);
    const conflicts = detectSelectionConflicts(chosen);

    const btnCopy = document.getElementById("btn-copy-prompt");
    const btnSave = document.getElementById("btn-save-plan");
    if (btnCopy) btnCopy.disabled = chosen.length === 0;
    if (btnSave) btnSave.disabled = chosen.length === 0;

    const box = document.getElementById("combined-summary");
    const supHtml = comb.support_is_new_only
      ? `<span class="neg-bad">New (+${comb.support_waste_g}g)</span>`
      : `${formatPctCell(comb.support_waste_pct, true)} (${comb.support_waste_g >= 0 ? "+" : ""}${comb.support_waste_g}g)`;
    const dimHint = comb.diminishing_applied
      ? ` <span class="neutral" title="Overlapping structural fixes use diminishing-returns weighting (capped at +250%)">(overlap-adjusted)</span>`
      : "";
    const conflictHtml = conflicts.length
      ? `<div class="conflict-inline-banner">${escapeHtml(conflicts.join(" "))}</div>`
      : "";

    box.innerHTML =
      `<div class="combined-metrics-row">` +
      `<span><strong>Selected (${chosen.length}):</strong></span>` +
      `<span>Rigid: ${formatPctCell(comb.bending_rigidity_pct, false)}</span>` +
      `<span>| Z-Str: ${formatPctCell(comb.z_layer_strength_pct, false)}</span>` +
      `<span>| Snap: ${formatPctCell(comb.flex_snap_safety_pct, false)}</span>` +
      `<span>| Supp: ${supHtml}</span>` +
      `<span>| Fil: ${formatPctCell(comb.total_filament_pct, true)}</span>` +
      `<span>| Time: ${formatPctCell(comb.print_time_pct, true)}</span>` +
      `<span>| Surf: <strong>${escapeHtml(comb.surface_quality)}</strong>${dimHint}</span>` +
      `</div>` +
      conflictHtml;

    const drawer = document.getElementById("handoff-drawer");
    if (drawer && !drawer.classList.contains("hidden")) {
      document.getElementById("handoff-textarea").value =
        chosen.length > 0 ? buildActionPrompt(chosen, comb) : "";
    }
  }

  function renderRecommendationsTable() {
    const active = state.report.after || state.report.baseline;
    const recs = active.recommendations || [];
    const tbody = document.getElementById("recs-tbody");
    tbody.innerHTML = "";

    if (state.selectedRecIds.size === 0 && recs.length > 0) {
      state.selectedRecIds.add(recs[0].id);
    }

    for (const r of recs) {
      const d = r.deltas;
      const tr = document.createElement("tr");
      const checked = state.selectedRecIds.has(r.id);
      if (checked) tr.classList.add("row-selected");

      const targets = r.target_findings || [];
      let targetChipsHtml = "";
      if (targets.length > 0) {
        const shown = targets.slice(0, 3);
        const extra = targets.length - shown.length;
        targetChipsHtml =
          `<div class="rec-chips-row"><span class="fix-ref-label">Fixes:</span>` +
          shown
            .map(
              (fid) =>
                `<button type="button" class="fix-chip" data-jump-finding="${escapeHtml(fid)}">${escapeHtml(fid)}</button>`
            )
            .join("") +
          (extra > 0
            ? `<span class="fix-ref-label" title="${escapeHtml(targets.slice(3).join(", "))}">(+${extra})</span>`
            : "") +
          `</div>`;
      }

      const infoHtml = r.assumptions
        ? `<span class="info-icon" title="${escapeHtml(prettifyUnits(r.assumptions))}">&#9432;</span>`
        : "";

      const cleanTitle = prettifyUnits(r.title);
      tr.innerHTML = `
        <td><input type="checkbox" data-rec-id="${escapeHtml(r.id)}" aria-label="${escapeHtml(`Select fix: ${cleanTitle}`)}" ${checked ? "checked" : ""}></td>
        <td>
          <span class="rec-cat">${escapeHtml(r.category)}</span>
          <strong>${escapeHtml(cleanTitle)}</strong>${infoHtml}
          <span class="rec-sub">${formatInlineCode(r.action_summary)}</span>
          ${targetChipsHtml}
        </td>
        <td>${formatPctCell(d.bending_rigidity_pct, false)}</td>
        <td>${formatPctCell(d.z_layer_strength_pct, false)}</td>
        <td>${formatPctCell(d.flex_snap_safety_pct, false)}</td>
        <td>${formatSupportCell(d)}</td>
        <td>${formatPctCell(d.total_filament_pct, true)}<span class="rec-sub">${d.total_filament_g >= 0 ? "+" : ""}${Number(d.total_filament_g).toFixed(1)}g</span></td>
        <td>${formatPctCell(d.print_time_pct, true)}<span class="rec-sub">${d.print_time_min >= 0 ? "+" : ""}${Number(d.print_time_min).toFixed(1)}m</span></td>
        <td>${escapeHtml(d.surface_quality)}</td>
      `;

      const cb = tr.querySelector("input[type='checkbox']");
      const applyChecked = (nextChecked) => {
        cb.checked = nextChecked;
        if (nextChecked) state.selectedRecIds.add(r.id);
        else state.selectedRecIds.delete(r.id);
        tr.classList.toggle("row-selected", nextChecked);
        updateWhatIfSummary();
      };

      cb.addEventListener("change", (ev) => {
        applyChecked(ev.target.checked);
      });

      tr.addEventListener("click", (ev) => {
        if (
          ev.target.closest("input") ||
          ev.target.closest("button") ||
          ev.target.closest(".info-icon")
        ) {
          return;
        }
        applyChecked(!cb.checked);
      });

      for (const chipBtn of tr.querySelectorAll(".fix-chip")) {
        chipBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          const fid = chipBtn.dataset.jumpFinding;
          if (fid) selectFindingById(fid, true, null, getDefaultDatasetRole());
        });
      }

      tbody.appendChild(tr);
    }

    highlightRecRowsForActiveFinding();
    updateWhatIfSummary();
  }

  function showHandoffDrawer(titleTxt, promptTxt) {
    const drawer = document.getElementById("handoff-drawer");
    if (!drawer) return;
    document.getElementById("handoff-title").textContent = titleTxt;
    document.getElementById("handoff-textarea").value = promptTxt;
    drawer.classList.remove("hidden");
  }

  function showToast(msg) {
    const el = document.getElementById("save-toast");
    if (state.toastTimer) {
      clearTimeout(state.toastTimer);
    }
    el.textContent = msg;
    el.classList.remove("hidden");
    state.toastTimer = setTimeout(() => {
      el.classList.add("hidden");
      state.toastTimer = null;
    }, 4200);
  }

  async function handleSavePlan() {
    const active = state.report.after || state.report.baseline;
    const recs = (active.recommendations || []).filter((r) => state.selectedRecIds.has(r.id));
    if (!recs.length) return;
    const combined = computeCombinedDeltas(recs);
    const prompt = buildActionPrompt(recs, combined);
    const payload = {
      selected_ids: recs.map((r) => r.id),
      selected_recommendations: recs,
      combined_deltas: combined,
      action_prompt: prompt,
    };

    if (!state.standalone) {
      try {
        const res = await fetch("/api/export-plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (res.ok) {
          const out = await res.json();
          showToast(`Saved ${out.selected_count} fix(es) to ${out.saved_file} — paste prompt into your agent.`);
          showHandoffDrawer(`Saved ${out.saved_file} — paste into your coding agent to apply`, prompt);
          return;
        }
      } catch (_err) {
        // Fall through to client download
      }
    }

    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "selected_fixes.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast("Downloaded selected_fixes.json.");
    showHandoffDrawer("Downloaded selected_fixes.json — paste into your agent to apply", prompt);
  }

  async function handleCopyPrompt() {
    const active = state.report.after || state.report.baseline;
    const recs = (active.recommendations || []).filter((r) => state.selectedRecIds.has(r.id));
    if (!recs.length) return;
    const combined = computeCombinedDeltas(recs);
    const prompt = buildActionPrompt(recs, combined);
    showHandoffDrawer("Copied Action Prompt — paste into your coding agent", prompt);
    try {
      await navigator.clipboard.writeText(prompt);
      showToast("Copied cross-harness Action Prompt to clipboard!");
    } catch (_err) {
      showToast("Prompt ready in box — select & copy.");
    }
  }

  function rebuildViewports() {
    const rep = state.report;
    const secPane = document.getElementById("pane-secondary");
    const badgePri = document.getElementById("badge-primary");
    const focusTxt = currentFocusLabel();

    if (rep.mode === "compare" && rep.after) {
      if (state.compareMode === "sidebyside") {
        secPane.classList.remove("hidden");
        badgePri.textContent = `Before: ${rep.baseline.label} — ${focusTxt}`;
        document.getElementById("badge-secondary").textContent = `After: ${rep.after.label} — ${focusTxt}`;
        populateViewportScene(state.primaryView, rep.baseline, "before_", null, "before");
        populateViewportScene(state.secondaryView, rep.after, "after_", null, "after");
      } else {
        secPane.classList.add("hidden");
        badgePri.textContent = `Ghost Overlay (Red Wireframe = Before, Solid = After) — ${focusTxt}`;
        populateViewportScene(state.primaryView, rep.after, "after_", rep.baseline, "after");
      }
    } else {
      secPane.classList.add("hidden");
      badgePri.textContent = `${rep.baseline.label} — ${focusTxt} (Z-Up mm)`;
      populateViewportScene(state.primaryView, rep.baseline, "before_", null, "before");
    }
    resizeViewports();
  }

  function animateLoop(now) {
    requestAnimationFrame(animateLoop);

    if (state.flyAnim) {
      const fa = state.flyAnim;
      const t = Math.min(1, (now - fa.startTime) / fa.durationMs);
      const ease = 1 - Math.pow(1 - t, 3);
      fa.view.controls.target.lerpVectors(fa.startTarget, fa.endTarget, ease);
      fa.view.camera.position.lerpVectors(fa.startPos, fa.endPos, ease);
      fa.view.controls.update();
      if (state.secondaryView && fa.view === state.secondaryView) {
        syncTwinViewport(state.secondaryView, state.primaryView);
      } else if (state.secondaryView && fa.view === state.primaryView) {
        syncTwinViewport(state.primaryView, state.secondaryView);
      }
      if (t >= 1) state.flyAnim = null;
    }

    if (state.primaryView) {
      state.primaryView.controls.update();
      state.primaryView.renderer.render(state.primaryView.scene, state.primaryView.camera);
    }
    if (
      state.secondaryView &&
      !document.getElementById("pane-secondary").classList.contains("hidden")
    ) {
      state.secondaryView.controls.update();
      state.secondaryView.renderer.render(
        state.secondaryView.scene,
        state.secondaryView.camera
      );
    }
  }

  async function init() {
    await loadAuditData();
    state.findingsDataset = getDefaultDatasetRole();
    state.primaryView = createViewport(document.getElementById("canvas-primary"));
    if (state.report.mode === "compare") {
      state.secondaryView = createViewport(document.getElementById("canvas-secondary"));
      state.primaryView.controls.addEventListener("change", () =>
        syncTwinViewport(state.primaryView, state.secondaryView)
      );
      state.secondaryView.controls.addEventListener("change", () =>
        syncTwinViewport(state.secondaryView, state.primaryView)
      );
    }

    syncDatasetFilterPills();
    setupFocusControls();
    renderHeaderAndCompareRibbon();
    renderFindingsList();
    renderRecommendationsTable();
    rebuildViewports();

    frameCameraToBounds(state.primaryView);
    if (state.secondaryView) {
      syncTwinViewport(state.primaryView, state.secondaryView);
    }

    window.addEventListener("resize", resizeViewports);

    for (const [id, key] of [
      ["toggle-overhang", "overhang"],
      ["toggle-pins", "pins"],
      ["toggle-bed", "bed"],
      ["toggle-necks", "necks"],
    ]) {
      document.getElementById(id).addEventListener("change", (ev) => {
        state.overlays[key] = ev.target.checked;
        rebuildViewports();
      });
    }

    for (const camBtn of document.querySelectorAll("[data-cam]")) {
      camBtn.addEventListener("click", () => {
        applyCameraPreset(camBtn.dataset.cam || "iso", state.primaryView, false);
      });
    }

    document.getElementById("btn-reset-cam").addEventListener("click", () => {
      frameCameraToBounds(state.primaryView);
      if (state.secondaryView) syncTwinViewport(state.primaryView, state.secondaryView);
    });

    document.getElementById("filter-focused-plate").addEventListener("change", (ev) => {
      state.filterFocusedPlate = ev.target.checked;
      renderFindingsList();
    });

    for (const pill of document.querySelectorAll("#findings-dataset-filters [data-ds]")) {
      pill.addEventListener("click", () => {
        state.findingsDataset = pill.dataset.ds || getDefaultDatasetRole();
        syncDatasetFilterPills();
        setupFocusControls();
        renderFindingsList();
        highlightRecRowsForActiveFinding();
        rebuildViewports();
      });
    }

    for (const pill of document.querySelectorAll("#findings-sev-filters .sev-pill")) {
      pill.addEventListener("click", () => {
        for (const p of document.querySelectorAll("#findings-sev-filters .sev-pill")) {
          p.classList.remove("active");
        }
        pill.classList.add("active");
        state.findingSevFilter = pill.dataset.sev || "all";
        renderFindingsList();
      });
    }

    document.getElementById("btn-mode-sidebyside").addEventListener("click", (ev) => {
      state.compareMode = "sidebyside";
      ev.target.classList.add("active");
      document.getElementById("btn-mode-ghost").classList.remove("active");
      rebuildViewports();
    });

    document.getElementById("btn-mode-ghost").addEventListener("click", (ev) => {
      state.compareMode = "ghost";
      ev.target.classList.add("active");
      document.getElementById("btn-mode-sidebyside").classList.remove("active");
      rebuildViewports();
    });

    document.getElementById("btn-copy-prompt").addEventListener("click", handleCopyPrompt);
    document.getElementById("btn-save-plan").addEventListener("click", handleSavePlan);
    document.getElementById("btn-close-handoff").addEventListener("click", () => {
      document.getElementById("handoff-drawer").classList.add("hidden");
    });

    requestAnimationFrame(animateLoop);
  }

  init().catch((err) => {
    console.error("Print Audit viewer init error:", err);
    document.getElementById("report-title").textContent = "Error loading Print Audit report";
  });
})();
