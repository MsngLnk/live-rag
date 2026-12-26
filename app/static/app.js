(() => {
  const stateEl = document.getElementById("initial-state");
  const initialState = stateEl ? JSON.parse(stateEl.textContent || "{}") : {};
  const activeDocId = initialState.activeDocId || null;

  // --- Shared Top Bar & Empty State Controls ---
  const docSwitcher = document.getElementById("doc-switcher");
  const newDocModal = document.getElementById("new-doc-modal");
  const newDocForm = document.getElementById("new-doc-form");
  const newDocTitleInput = document.getElementById("new-doc-title");

  if (docSwitcher) {
    docSwitcher.addEventListener("change", () => {
      if (docSwitcher.value) {
        window.location.href = `/?doc_id=${encodeURIComponent(docSwitcher.value)}`;
      }
    });
  }

  function openNewDocModal() {
    if (!newDocModal) return;
    newDocTitleInput.value = "";
    newDocModal.showModal();
    newDocTitleInput.focus();
  }

  document.getElementById("btn-new-doc")?.addEventListener("click", openNewDocModal);
  document.getElementById("empty-new-doc")?.addEventListener("click", openNewDocModal);
  document.getElementById("cancel-new-doc")?.addEventListener("click", () => newDocModal.close());

  if (newDocForm) {
    newDocForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const title = newDocTitleInput.value.trim();
      if (!title) return;
      const slug =
        title
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "-")
          .replace(/^-|-$/g, "")
          .slice(0, 64) || `note-${Date.now().toString(36)}`;

      const res = await fetch("/docs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ doc_id: slug, title }),
      });
      if (res.ok) {
        const doc = await res.json();
        window.location.href = `/?doc_id=${encodeURIComponent(doc.doc_id)}`;
      }
    });
  }

  async function handleFileUpload(file) {
    if (!file) return;
    setActivity(`Importing "${file.name}"…`);
    const form = new FormData();
    form.append("file", file);

    try {
      const res = await fetch("/docs/upload", { method: "POST", body: form });
      const data = await res.json();
      if (!res.ok) {
        alert(data.detail || "Upload failed");
        setActivity(data.detail || "Upload failed");
        return;
      }
      window.location.href = `/?doc_id=${encodeURIComponent(data.doc_id)}`;
    } catch (err) {
      alert("Upload error: " + err.message);
    }
  }

  ["file-upload", "empty-file-upload"].forEach((id) => {
    const input = document.getElementById(id);
    if (input) {
      input.addEventListener("change", () => {
        if (input.files && input.files[0]) handleFileUpload(input.files[0]);
        input.value = "";
      });
    }
  });

  function setActivity(text) {
    const el = document.getElementById("activity-text");
    if (el) el.textContent = text;
  }

  if (!activeDocId) return;

  // --- Graph State (Preserves Node Coordinates Across Updates) ---
  const nodeMap = new Map(); // chunk_id -> node object
  const semanticEdges = new Map(); // "src->tgt" -> { source, target, score, flashUntil }
  let graphMode = "semantic"; // "semantic" | "structure"
  let selectedNodeId = null;
  let queryMatchIds = new Set();
  let queryHighlightUntil = 0;
  let lastInspectorRawJson = "";

  const snapshot = initialState.snapshot || { nodes: [], semantic_edges: [] };

  for (const n of snapshot.nodes || []) {
    nodeMap.set(n.chunk_id, {
      ...n,
      id: n.chunk_id,
      animState: n.state, // "dirty" | "embedding" | "synced" | "skipped"
      flashUntil: 0,
      lastDrift: 0,
    });
  }

  for (const e of snapshot.semantic_edges || []) {
    semanticEdges.set(`${e.source_id}->${e.target_id}`, {
      source: e.source_id,
      target: e.target_id,
      score: e.score,
      flashUntil: 0,
    });
  }

  // --- Initialize ForceGraph (Qdrant-style dark network canvas) ---
  const graphContainer = document.getElementById("graph-canvas");
  const graphStage = document.getElementById("graph-stage");

  const graph = ForceGraph()(graphContainer)
    .backgroundColor("#080b11")
    .nodeId("id")
    .nodeLabel((n) => `${n.block_type.toUpperCase()} • ${n.content_preview || "(empty)"}`)
    .linkDirectionalArrowLength(4.5)
    .linkDirectionalArrowRelPos(0.55)
    .linkCurvature(0.08)
    .d3AlphaDecay(0.03)
    .d3VelocityDecay(0.35)
    .linkColor((link) => {
      const now = Date.now();
      const sId = typeof link.source === "object" ? link.source.id : link.source;
      const tId = typeof link.target === "object" ? link.target.id : link.target;
      if (link.flashUntil && link.flashUntil > now) {
        return "rgba(56, 189, 248, 0.9)";
      }
      if (now < queryHighlightUntil && (queryMatchIds.has(sId) || queryMatchIds.has(tId))) {
        return "rgba(20, 184, 166, 0.85)";
      }
      if (selectedNodeId && (sId === selectedNodeId || tId === selectedNodeId)) {
        return "rgba(192, 132, 252, 0.85)";
      }
      return graphMode === "structure"
        ? "rgba(148, 163, 184, 0.35)"
        : "rgba(148, 163, 184, 0.42)";
    })
    .linkWidth((link) => {
      const now = Date.now();
      if (link.flashUntil && link.flashUntil > now) return 2.2;
      const sId = typeof link.source === "object" ? link.source.id : link.source;
      const tId = typeof link.target === "object" ? link.target.id : link.target;
      if (selectedNodeId && (sId === selectedNodeId || tId === selectedNodeId)) return 1.8;
      return Math.max(0.8, (link.score || 0.5) * 1.6);
    })
    .nodeCanvasObject((node, ctx, globalScale) => {
      const now = Date.now();
      const isHeading = node.block_type === "heading";
      const isTable = node.block_type === "table";
      const radius = isHeading ? 7.2 : isTable ? 6.0 : 5.4;

      // 1. Live lifecycle halo / ripple
      if (node.animState === "dirty") {
        const pulse = 1 + 0.35 * Math.sin(now / 170);
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius * (1.45 * pulse), 0, 2 * Math.PI);
        ctx.fillStyle = "rgba(245, 158, 11, 0.24)";
        ctx.fill();
      } else if (node.animState === "embedding") {
        const phase = (now % 900) / 900;
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + phase * 12, 0, 2 * Math.PI);
        ctx.strokeStyle = `rgba(168, 85, 247, ${0.95 - phase * 0.85})`;
        ctx.lineWidth = 2 / globalScale;
        ctx.stroke();
      } else if (node.flashUntil && node.flashUntil > now) {
        const remain = (node.flashUntil - now) / 1600;
        const boost = 1 + Math.min(1, node.lastDrift || 0.25);
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + (1 - remain) * 10 * boost, 0, 2 * Math.PI);
        ctx.strokeStyle =
          node.animState === "skipped"
            ? `rgba(148, 163, 184, ${remain * 0.65})`
            : `rgba(34, 211, 238, ${remain * 0.9})`;
        ctx.lineWidth = 2.2 / globalScale;
        ctx.stroke();
      }

      // 2. Search match ring
      if (now < queryHighlightUntil && queryMatchIds.has(node.id)) {
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + 4.2, 0, 2 * Math.PI);
        ctx.strokeStyle = "rgba(45, 212, 191, 0.95)";
        ctx.lineWidth = 2.4 / globalScale;
        ctx.stroke();
      }

      // 3. Qdrant-style purple selection ring
      if (node.id === selectedNodeId) {
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + 3.2, 0, 2 * Math.PI);
        ctx.fillStyle = "rgba(168, 85, 247, 0.35)";
        ctx.fill();
        ctx.strokeStyle = "#a855f7";
        ctx.lineWidth = 2.2 / globalScale;
        ctx.stroke();
      }

      // 4. Core node circle (Orange hubs for headings, Teal leaves for text, Blue for tables)
      ctx.beginPath();
      ctx.arc(node.x, node.y, radius, 0, 2 * Math.PI);
      ctx.fillStyle = isHeading ? "#f59e0b" : isTable ? "#60a5fa" : "#14b8a6";
      ctx.fill();
    })
    .onNodeClick((node) => {
      if (!node) return;
      selectNode(node.id, true);
    });

  function buildLinksForCurrentMode() {
    const links = [];
    if (graphMode === "semantic") {
      for (const e of semanticEdges.values()) {
        if (nodeMap.has(e.source) && nodeMap.has(e.target)) {
          links.push({
            source: e.source,
            target: e.target,
            score: e.score,
            flashUntil: e.flashUntil,
          });
        }
      }
      return links;
    }

    // Structure / Outline mode derived live from ordered nodes
    const ordered = Array.from(nodeMap.values()).sort((a, b) => a.position - b.position);
    let currentHeadingId = null;
    for (let i = 0; i < ordered.length; i++) {
      const n = ordered[i];
      if (n.block_type === "heading") {
        currentHeadingId = n.id;
      } else if (currentHeadingId) {
        links.push({ source: currentHeadingId, target: n.id, score: 0.7 });
      }
      if (i + 1 < ordered.length) {
        links.push({ source: n.id, target: ordered[i + 1].id, score: 0.4 });
      }
    }
    return links;
  }

  function refreshGraphData(reheat = true) {
    graph.graphData({
      nodes: Array.from(nodeMap.values()),
      links: buildLinksForCurrentMode(),
    });
    if (reheat) {
      graph.d3ReheatSimulation();
    }
  }

  // Keep canvas sized cleanly inside the right pane even when inspector opens/closes
  const resizeObserver = new ResizeObserver(() => {
    const rect = graphStage.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      graph.width(rect.width).height(rect.height);
    }
  });
  resizeObserver.observe(graphStage);

  refreshGraphData(true);
  setTimeout(() => graph.zoomToFit(350, 40), 400);

  // Periodic gentle repaint while animations are active
  setInterval(() => {
    const now = Date.now();
    let needsRepaint = now < queryHighlightUntil;
    if (!needsRepaint) {
      for (const n of nodeMap.values()) {
        if (n.animState === "dirty" || n.animState === "embedding" || (n.flashUntil && n.flashUntil > now)) {
          needsRepaint = true;
          break;
        }
      }
    }
    if (needsRepaint) {
      // Nudge canvas repaint without disturbing physics
      graph.nodeColor(graph.nodeColor());
    }
  }, 60);

  document.getElementById("btn-fit-graph")?.addEventListener("click", () => {
    graph.zoomToFit(350, 40);
  });

  const btnSemantic = document.getElementById("mode-semantic");
  const btnStructure = document.getElementById("mode-structure");

  btnSemantic?.addEventListener("click", () => {
    graphMode = "semantic";
    btnSemantic.classList.add("active");
    btnStructure.classList.remove("active");
    refreshGraphData(true);
  });

  btnStructure?.addEventListener("click", () => {
    graphMode = "structure";
    btnStructure.classList.add("active");
    btnSemantic.classList.remove("active");
    refreshGraphData(true);
  });

  // --- Qdrant-Style Node JSON Inspector ---
  const inspectorDrawer = document.getElementById("inspector-drawer");
  const inspectorTitle = document.getElementById("inspector-title");
  const inspectorJson = document.getElementById("inspector-json");

  function highlightJson(obj) {
    const raw = JSON.stringify(obj, null, 2);
    lastInspectorRawJson = raw;
    const escaped = raw.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    return escaped.replace(
      /("(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g,
      (match) => {
        let cls = "json-num";
        if (/^"/.test(match)) {
          cls = /:$/.test(match) ? "json-key" : "json-str";
        } else if (/true|false/.test(match)) {
          cls = "json-bool";
        } else if (/null/.test(match)) {
          cls = "json-null";
        }
        return `<span class="${cls}">${match}</span>`;
      }
    );
  }

  async function selectNode(chunkId, scrollToCell = false) {
    selectedNodeId = chunkId;
    document.querySelectorAll(".nb-cell.is-selected").forEach((el) => el.classList.remove("is-selected"));
    const cellEl = document.querySelector(`.nb-cell[data-chunk-id="${CSS.escape(chunkId)}"]`);
    if (cellEl) {
      cellEl.classList.add("is-selected");
      if (scrollToCell) cellEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    const node = nodeMap.get(chunkId);
    if (node && typeof node.x === "number" && typeof node.y === "number") {
      graph.centerAt(node.x, node.y, 350);
    }

    inspectorDrawer.classList.remove("hidden");
    inspectorTitle.textContent = `Cell ${chunkId}`;
    inspectorJson.textContent = "Loading…";

    try {
      const res = await fetch(`/graph/nodes/${encodeURIComponent(chunkId)}`);
      if (!res.ok) return;
      const detail = await res.json();
      inspectorJson.innerHTML = highlightJson(detail);
    } catch {
      inspectorJson.textContent = "Unable to load details.";
    }
  }

  document.getElementById("btn-close-inspector")?.addEventListener("click", () => {
    inspectorDrawer.classList.add("hidden");
    selectedNodeId = null;
    document.querySelectorAll(".nb-cell.is-selected").forEach((el) => el.classList.remove("is-selected"));
  });

  document.getElementById("btn-copy-json")?.addEventListener("click", async () => {
    if (!lastInspectorRawJson) return;
    await navigator.clipboard.writeText(lastInspectorRawJson);
    setActivity("Copied node JSON to clipboard.");
  });

  // --- Sync Summary Counter ---
  function updateSyncSummary() {
    const el = document.getElementById("sync-summary");
    if (!el) return;
    const total = nodeMap.size;
    let synced = 0;
    for (const n of nodeMap.values()) {
      if (n.state === "synced") synced += 1;
    }
    el.textContent = synced === total ? `${synced}/${total} saved` : `Updating ${synced}/${total}…`;
  }

  function updateCellStatusUI(chunkId, status, headingPath, serverVersion) {
    const cellEl = document.querySelector(`.nb-cell[data-chunk-id="${CSS.escape(chunkId)}"]`);
    if (!cellEl) return;

    if (typeof serverVersion === "number") {
      const current = Number(cellEl.dataset.version || 1);
      if (serverVersion > current) cellEl.dataset.version = String(serverVersion);
    }

    const dot = cellEl.querySelector(".cell-dot");
    const stateText = cellEl.querySelector(".cell-state-text");
    if (dot) {
      dot.classList.remove("dot-synced", "dot-dirty", "dot-embedding");
      dot.classList.add(`dot-${status}`);
    }
    if (stateText) {
      stateText.textContent =
        status === "synced" ? "Saved" : status === "embedding" ? "Updating…" : "Editing…";
    }
    if (typeof headingPath === "string") {
      const secEl = cellEl.querySelector(".cell-section");
      if (secEl) secEl.textContent = cellEl.dataset.blockType === "heading" ? "" : headingPath;
    }
  }

  // --- Real-Time SSE Subscription ---
  const sseIndicator = document.getElementById("sse-indicator");
  const evtSource = new EventSource(`/events?doc_id=${encodeURIComponent(activeDocId)}`);

  evtSource.onopen = () => {
    if (sseIndicator) {
      sseIndicator.textContent = "Live";
      sseIndicator.classList.remove("offline");
    }
  };

  evtSource.onerror = () => {
    if (sseIndicator) {
      sseIndicator.textContent = "Reconnecting";
      sseIndicator.classList.add("offline");
    }
  };

  function upsertNodeInMap(nodeData, animState) {
    if (!nodeData) return;
    const existing = nodeMap.get(nodeData.chunk_id);
    if (existing) {
      Object.assign(existing, nodeData, { id: nodeData.chunk_id, animState });
    } else {
      nodeMap.set(nodeData.chunk_id, {
        ...nodeData,
        id: nodeData.chunk_id,
        animState,
        flashUntil: 0,
        lastDrift: 0,
      });
    }
  }

  evtSource.addEventListener("chunk_dirty", (ev) => {
    const { data } = JSON.parse(ev.data);
    if (!data.node) return;
    const isNew = !nodeMap.has(data.node.chunk_id);
    upsertNodeInMap(data.node, "dirty");
    updateCellStatusUI(data.node.chunk_id, "dirty", data.node.heading_path, data.node.text_version);
    updateSyncSummary();
    if (isNew) refreshGraphData(true);
    setActivity(`Queued change for ${data.node.chunk_id}…`);
  });

  evtSource.addEventListener("chunk_embedding", (ev) => {
    const { data } = JSON.parse(ev.data);
    const node = nodeMap.get(data.chunk_id);
    if (node) node.animState = "embedding";
    updateCellStatusUI(data.chunk_id, "embedding");
    setActivity(`Updating ${data.chunk_id}…`);
  });

  evtSource.addEventListener("chunk_synced", (ev) => {
    const { data } = JSON.parse(ev.data);
    const now = Date.now();
    if (data.node) {
      upsertNodeInMap(data.node, "synced");
      const n = nodeMap.get(data.node.chunk_id);
      if (n) {
        n.flashUntil = now + 1600;
        n.lastDrift = data.vector_drift || 0;
      }
      updateCellStatusUI(data.node.chunk_id, "synced", data.node.heading_path, data.node.text_version);
    }

    for (const e of data.edges_removed || []) {
      semanticEdges.delete(`${e.source_id}->${e.target_id}`);
    }
    for (const e of data.edges_added || []) {
      semanticEdges.set(`${e.source_id}->${e.target_id}`, {
        source: e.source_id,
        target: e.target_id,
        score: e.score,
        flashUntil: now + 1800,
      });
    }

    const edgesChanged = (data.edges_added?.length || 0) + (data.edges_removed?.length || 0);
    refreshGraphData(edgesChanged > 0);
    updateSyncSummary();

    const tel = data.telemetry || {};
    const driftTxt =
      typeof data.vector_drift === "number" ? ` · shift ${data.vector_drift.toFixed(2)}` : "";
    setActivity(
      `Updated 1 of ${tel.total_chunks || nodeMap.size} cells in ${tel.embed_ms || 0}ms${driftTxt}`
    );

    if (selectedNodeId && data.node && selectedNodeId === data.node.chunk_id) {
      selectNode(selectedNodeId, false);
    }
  });

  evtSource.addEventListener("chunk_skipped", (ev) => {
    const { data } = JSON.parse(ev.data);
    const node = nodeMap.get(data.chunk_id);
    if (node) {
      if (data.node) Object.assign(node, data.node);
      node.animState = "skipped";
      node.flashUntil = Date.now() + 900;
    }
    updateCellStatusUI(data.chunk_id, "synced", data.node?.heading_path, data.node?.text_version);
    updateSyncSummary();
    if (data.reason === "hash") {
      setActivity(`No text change in ${data.chunk_id} — skipped update`);
    }
  });

  evtSource.addEventListener("chunk_deleted", (ev) => {
    const { data } = JSON.parse(ev.data);
    nodeMap.delete(data.chunk_id);
    for (const key of Array.from(semanticEdges.keys())) {
      if (key.startsWith(`${data.chunk_id}->`) || key.endsWith(`->${data.chunk_id}`)) {
        semanticEdges.delete(key);
      }
    }
    for (const e of data.edges_removed || []) {
      semanticEdges.delete(`${e.source_id}->${e.target_id}`);
    }
    const now = Date.now();
    for (const e of data.edges_added || []) {
      semanticEdges.set(`${e.source_id}->${e.target_id}`, {
        source: e.source_id,
        target: e.target_id,
        score: e.score,
        flashUntil: now + 1500,
      });
    }
    if (selectedNodeId === data.chunk_id) {
      inspectorDrawer.classList.add("hidden");
      selectedNodeId = null;
    }
    refreshGraphData(true);
    updateSyncSummary();
    setActivity(`Removed cell ${data.chunk_id}`);
  });

  evtSource.addEventListener("chunks_reordered", (ev) => {
    const { data } = JSON.parse(ev.data);
    for (const n of data.nodes || []) {
      upsertNodeInMap(n, n.state);
      updateCellStatusUI(n.chunk_id, n.state, n.heading_path, n.text_version);
    }
    if (graphMode === "structure") refreshGraphData(true);
  });

  evtSource.addEventListener("ingest_started", (ev) => {
    const { data } = JSON.parse(ev.data);
    setActivity(`Processing ${data.total_chunks} imported cells live…`);
  });

  evtSource.addEventListener("ingest_completed", (ev) => {
    const { data } = JSON.parse(ev.data);
    setActivity(`Finished importing ${data.synced}/${data.total_chunks} cells in ${data.elapsed_ms}ms`);
    setTimeout(() => graph.zoomToFit(350, 40), 250);
  });

  evtSource.addEventListener("rag_query", (ev) => {
    const { data } = JSON.parse(ev.data);
    queryMatchIds = new Set((data.matches || []).map((m) => m.chunk_id));
    queryHighlightUntil = Date.now() + 4500;
  });

  // --- LEFT PANE: Jupyter Notebook Cell Editing ---
  const cellList = document.getElementById("cell-list");
  const typingTimers = new Map();

  function autoSize(textarea) {
    textarea.style.height = "auto";
    textarea.style.height = Math.max(32, textarea.scrollHeight) + "px";
  }

  function renumberCells() {
    const cells = cellList.querySelectorAll(".nb-cell");
    cells.forEach((cell, idx) => {
      cell.dataset.position = String(idx);
      const idxEl = cell.querySelector(".cell-index");
      if (idxEl) idxEl.textContent = `[${idx + 1}]`;
    });
  }

  async function saveCell(cellEl, immediate = false) {
    const chunkId = cellEl.dataset.chunkId;
    const existingTimer = typingTimers.get(chunkId);
    if (existingTimer) {
      clearTimeout(existingTimer);
      typingTimers.delete(chunkId);
    }

    const nextVersion = Number(cellEl.dataset.version || 0) + 1;
    cellEl.dataset.version = String(nextVersion);

    const blockType = cellEl.querySelector(".cell-type-select").value;
    const content = cellEl.querySelector(".cell-input").value;
    const position = Number(cellEl.dataset.position || 0);

    updateCellStatusUI(chunkId, immediate ? "embedding" : "dirty");

    await fetch(`/docs/${encodeURIComponent(activeDocId)}/chunks`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chunk_id: chunkId,
        block_type: blockType,
        content,
        position,
        version: nextVersion,
        immediate,
      }),
    });
  }

  function scheduleCellSave(cellEl) {
    const chunkId = cellEl.dataset.chunkId;
    const prev = typingTimers.get(chunkId);
    if (prev) clearTimeout(prev);
    updateCellStatusUI(chunkId, "dirty");
    const timer = setTimeout(() => saveCell(cellEl, false), 300);
    typingTimers.set(chunkId, timer);
  }

  async function commitReorder() {
    renumberCells();
    const order = Array.from(cellList.querySelectorAll(".nb-cell")).map((el, idx) => ({
      chunk_id: el.dataset.chunkId,
      position: idx,
    }));
    await fetch(`/docs/${encodeURIComponent(activeDocId)}/reorder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ order }),
    });
  }

  function bindCell(cellEl) {
    const textarea = cellEl.querySelector(".cell-input");
    const typeSelect = cellEl.querySelector(".cell-type-select");

    autoSize(textarea);

    textarea.addEventListener("input", () => {
      autoSize(textarea);
      scheduleCellSave(cellEl);
    });

    textarea.addEventListener("focus", () => {
      const cid = cellEl.dataset.chunkId;
      if (nodeMap.has(cid)) {
        selectedNodeId = cid;
        document.querySelectorAll(".nb-cell.is-selected").forEach((el) => el.classList.remove("is-selected"));
        cellEl.classList.add("is-selected");
      }
    });

    // Classic Jupyter shortcut: Shift + Enter updates immediately
    textarea.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.shiftKey) {
        e.preventDefault();
        saveCell(cellEl, true);
      }
    });

    typeSelect.addEventListener("change", () => {
      const nextType = typeSelect.value;
      cellEl.dataset.blockType = nextType;
      cellEl.classList.remove("type-heading", "type-paragraph", "type-table");
      cellEl.classList.add(`type-${nextType}`);
      saveCell(cellEl, true);
    });

    cellEl.querySelector(".btn-run")?.addEventListener("click", () => saveCell(cellEl, true));

    cellEl.querySelector(".btn-up")?.addEventListener("click", () => {
      const prev = cellEl.previousElementSibling;
      if (prev) {
        cellList.insertBefore(cellEl, prev);
        commitReorder();
      }
    });

    cellEl.querySelector(".btn-down")?.addEventListener("click", () => {
      const next = cellEl.nextElementSibling;
      if (next) {
        cellList.insertBefore(next, cellEl);
        commitReorder();
      }
    });

    cellEl.querySelector(".btn-del")?.addEventListener("click", async () => {
      const chunkId = cellEl.dataset.chunkId;
      const t = typingTimers.get(chunkId);
      if (t) clearTimeout(t);
      cellEl.remove();
      renumberCells();
      await fetch(
        `/docs/${encodeURIComponent(activeDocId)}/chunks/${encodeURIComponent(chunkId)}`,
        { method: "DELETE" }
      );
    });
  }

  cellList.querySelectorAll(".nb-cell").forEach(bindCell);

  // Add new cell buttons
  document.querySelectorAll("[data-add-type]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const blockType = btn.dataset.addType;
      const chunkId = "blk_" + crypto.randomUUID().replace(/-/g, "").slice(0, 8);
      const position = cellList.querySelectorAll(".nb-cell").length;
      const placeholder =
        blockType === "heading"
          ? "Section heading..."
          : blockType === "table"
          ? "| Column A | Column B |\n| --- | --- |\n| Value 1 | Value 2 |"
          : "Write here...";

      const article = document.createElement("article");
      article.className = `nb-cell type-${blockType}`;
      article.dataset.chunkId = chunkId;
      article.dataset.position = String(position);
      article.dataset.version = "0";
      article.dataset.blockType = blockType;
      article.innerHTML = `
        <div class="cell-gutter">
          <span class="cell-index">[${position + 1}]</span>
          <span class="cell-dot dot-dirty" title="New cell"></span>
        </div>
        <div class="cell-body">
          <div class="cell-toolbar">
            <select class="cell-type-select" aria-label="Cell type">
              <option value="heading" ${blockType === "heading" ? "selected" : ""}>Heading</option>
              <option value="paragraph" ${blockType === "paragraph" ? "selected" : ""}>Text</option>
              <option value="table" ${blockType === "table" ? "selected" : ""}>Table</option>
            </select>
            <span class="cell-section"></span>
            <div class="cell-actions">
              <span class="cell-state-text">New</span>
              <button class="icon-btn btn-run" type="button" title="Update now (Shift+Enter)">&#9654;</button>
              <button class="icon-btn btn-up" type="button" title="Move up">&#8593;</button>
              <button class="icon-btn btn-down" type="button" title="Move down">&#8595;</button>
              <button class="icon-btn btn-del" type="button" title="Delete cell">&times;</button>
            </div>
          </div>
          <textarea class="cell-input" rows="1" placeholder="${placeholder}"></textarea>
        </div>
      `;

      cellList.appendChild(article);
      bindCell(article);
      const ta = article.querySelector(".cell-input");
      ta.focus();
      article.scrollIntoView({ behavior: "smooth", block: "end" });
    });
  });

  // Document Title inline update on Enter or Blur
  const titleInput = document.getElementById("doc-title-input");
  if (titleInput) {
    let lastTitle = titleInput.value.trim();
    async function saveTitle() {
      const next = titleInput.value.trim();
      if (!next || next === lastTitle) return;
      lastTitle = next;
      const res = await fetch(`/docs/${encodeURIComponent(activeDocId)}/title`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: next }),
      });
      if (res.ok) {
        document.title = `${next} — Live Notebook`;
        const opt = docSwitcher?.querySelector(`option[value="${CSS.escape(activeDocId)}"]`);
        if (opt) opt.textContent = `${next} (${nodeMap.size})`;
      }
    }
    titleInput.addEventListener("blur", saveTitle);
    titleInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        titleInput.blur();
      }
    });
  }

  // --- MIDDLE PANE: Search & Chunk Results ---
  const searchForm = document.getElementById("search-form");
  const searchInput = document.getElementById("search-input");
  const resultsList = document.getElementById("results-list");
  const searchMeta = document.getElementById("search-meta");

  const SOURCE_LABELS = {
    hybrid: "Exact + Meaning",
    vector: "Meaning",
    fts: "Keyword",
    dirty_fallback: "Live Edit",
  };

  function escapeHtml(str) {
    return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  async function runSearch() {
    const query = searchInput.value.trim();
    if (!query) return;

    const currentOnly = document.getElementById("search-current-only")?.checked ?? true;
    const topK = Number(document.getElementById("search-top-k")?.value || 5);

    searchMeta.textContent = "Searching…";
    const res = await fetch("/rag/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query,
        doc_id: currentOnly ? activeDocId : null,
        top_k: topK,
      }),
    });

    if (!res.ok) {
      searchMeta.textContent = "Search failed";
      return;
    }

    const data = await res.json();
    const totalMs = Math.round((data.flush_ms || 0) + (data.search_ms || 0));
    const extra =
      data.flushed_dirty_chunks > 0
        ? ` · included ${data.flushed_dirty_chunks} fresh edit${data.flushed_dirty_chunks > 1 ? "s" : ""}`
        : data.pending_dirty_chunks > 0
        ? ` · ${data.pending_dirty_chunks} still importing`
        : "";
    searchMeta.textContent = `${data.results.length} matches · ${totalMs}ms${extra}`;

    if (!data.results.length) {
      resultsList.innerHTML = `<div class="results-empty">No matching cells found for "${escapeHtml(query)}".</div>`;
      return;
    }

    resultsList.innerHTML = "";
    data.results.forEach((item, idx) => {
      const card = document.createElement("div");
      card.className = "result-card";
      card.innerHTML = `
        <div class="result-head">
          <span class="result-rank">#${idx + 1}</span>
          <span class="result-section">${escapeHtml(item.heading_path || item.doc_id)}</span>
          <span class="result-badge">${SOURCE_LABELS[item.source] || item.source}</span>
        </div>
        <p class="result-snippet">${escapeHtml(item.content)}</p>
      `;

      card.addEventListener("click", () => {
        if (item.doc_id !== activeDocId) {
          window.location.href = `/?doc_id=${encodeURIComponent(item.doc_id)}`;
          return;
        }
        // Highlight & jump to cell on the left + focus node & inspector on the right
        document.querySelectorAll(".nb-cell.is-highlighted").forEach((el) => el.classList.remove("is-highlighted"));
        const cell = document.querySelector(`.nb-cell[data-chunk-id="${CSS.escape(item.chunk_id)}"]`);
        if (cell) {
          cell.classList.add("is-highlighted");
          cell.scrollIntoView({ behavior: "smooth", block: "center" });
          setTimeout(() => cell.classList.remove("is-highlighted"), 2200);
        }
        selectNode(item.chunk_id, false);
      });

      resultsList.appendChild(card);
    });
  }

  searchForm?.addEventListener("submit", (e) => {
    e.preventDefault();
    runSearch();
  });

  searchInput?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      runSearch();
    }
  });
})();
