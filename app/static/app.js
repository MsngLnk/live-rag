import { Editor, Extension } from "https://esm.sh/@tiptap/core@2.27.2?deps=@tiptap/pm@2.27.2";
import { Plugin, PluginKey } from "https://esm.sh/@tiptap/pm@2.27.2/state";
import { StarterKit } from "https://esm.sh/@tiptap/starter-kit@2.27.2?deps=@tiptap/core@2.27.2,@tiptap/pm@2.27.2";
import { Table } from "https://esm.sh/@tiptap/extension-table@2.27.2?deps=@tiptap/core@2.27.2,@tiptap/pm@2.27.2";
import { TableRow } from "https://esm.sh/@tiptap/extension-table-row@2.27.2?deps=@tiptap/core@2.27.2,@tiptap/pm@2.27.2";
import { TableHeader } from "https://esm.sh/@tiptap/extension-table-header@2.27.2?deps=@tiptap/core@2.27.2,@tiptap/pm@2.27.2";
import { TableCell } from "https://esm.sh/@tiptap/extension-table-cell@2.27.2?deps=@tiptap/core@2.27.2,@tiptap/pm@2.27.2";

const stateEl = document.getElementById("initial-state");
const initialState = stateEl ? JSON.parse(stateEl.textContent || "{}") : {};
const activeDocId = initialState.activeDocId || null;

// --- Utilities ---

function newChunkId() {
  return "blk_" + crypto.randomUUID().replace(/-/g, "").slice(0, 8);
}

function setActivity(text) {
  const el = document.getElementById("activity-text");
  if (el) el.textContent = text;
}

function escapeHtml(str) {
  return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

// --- Shared Top Bar, Document Switcher, New Doc & Upload ---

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
        .slice(0, 64) || `doc-${Date.now().toString(36)}`;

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
  setActivity(`Uploading "${file.name}"...`);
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
    setActivity("Upload failed");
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

// Stop here if workspace is empty
if (activeDocId) {
  initWorkspace();
}

function initWorkspace() {
  // =========================================================================
  // 1. GRAPH STATE & FORCE-GRAPH INITIALIZATION (Preserved)
  // =========================================================================
  const nodeMap = new Map();
  const semanticEdges = new Map();
  let graphMode = "semantic";
  let selectedNodeId = null;
  let queryMatchIds = new Set();
  let queryHighlightUntil = 0;
  let lastInspectorRawJson = "";

  const snapshot = initialState.snapshot || { nodes: [], semantic_edges: [] };

  for (const n of snapshot.nodes || []) {
    nodeMap.set(n.chunk_id, {
      ...n,
      id: n.chunk_id,
      animState: n.state,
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

  const graphContainer = document.getElementById("graph-canvas");
  const graphStage = document.getElementById("graph-stage");

  const graph = window.ForceGraph()(graphContainer)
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
      if (link.flashUntil && link.flashUntil > now) return "rgba(56, 189, 248, 0.9)";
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

      if (now < queryHighlightUntil && queryMatchIds.has(node.id)) {
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + 4.2, 0, 2 * Math.PI);
        ctx.strokeStyle = "rgba(45, 212, 191, 0.95)";
        ctx.lineWidth = 2.4 / globalScale;
        ctx.stroke();
      }

      if (node.id === selectedNodeId) {
        ctx.beginPath();
        ctx.arc(node.x, node.y, radius + 3.2, 0, 2 * Math.PI);
        ctx.fillStyle = "rgba(168, 85, 247, 0.35)";
        ctx.fill();
        ctx.strokeStyle = "#a855f7";
        ctx.lineWidth = 2.2 / globalScale;
        ctx.stroke();
      }

      ctx.beginPath();
      ctx.arc(node.x, node.y, radius, 0, 2 * Math.PI);
      ctx.fillStyle = isHeading ? "#f59e0b" : isTable ? "#60a5fa" : "#14b8a6";
      ctx.fill();
    })
    .onNodeClick((node) => {
      if (node) selectNode(node.id, true);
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

    const ordered = Array.from(nodeMap.values()).sort((a, b) => a.position - b.position);
    for (let i = 0; i < ordered.length; i++) {
      const n = ordered[i];
      if (n.parent_id && nodeMap.has(n.parent_id)) {
        links.push({ source: n.parent_id, target: n.id, score: 0.72 });
      }
      if (i + 1 < ordered.length) {
        links.push({ source: n.id, target: ordered[i + 1].id, score: 0.38 });
      }
    }
    return links;
  }

  function refreshGraphData(reheat = true) {
    graph.graphData({
      nodes: Array.from(nodeMap.values()),
      links: buildLinksForCurrentMode(),
    });
    if (reheat) graph.d3ReheatSimulation();
  }

  const resizeObserver = new ResizeObserver(() => {
    const rect = graphStage.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      graph.width(rect.width).height(rect.height);
    }
  });
  resizeObserver.observe(graphStage);

  refreshGraphData(true);
  setTimeout(() => graph.zoomToFit(350, 40), 400);

  setInterval(() => {
    const now = Date.now();
    let needsRepaint = now < queryHighlightUntil;
    if (!needsRepaint) {
      for (const n of nodeMap.values()) {
        if (
          n.animState === "dirty" ||
          n.animState === "embedding" ||
          (n.flashUntil && n.flashUntil > now)
        ) {
          needsRepaint = true;
          break;
        }
      }
    }
    if (needsRepaint) graph.nodeColor(graph.nodeColor());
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

  // =========================================================================
  // 2. CANVAS BLOCK HAIRLINE FEEDBACK & NODE JSON INSPECTOR
  // =========================================================================
  const syncFadeTimers = new Map();
  const inspectorDrawer = document.getElementById("inspector-drawer");
  const inspectorTitle = document.getElementById("inspector-title");
  const inspectorJson = document.getElementById("inspector-json");

  function findBlockElement(chunkId) {
    return document.querySelector(
      `#editor-canvas .ProseMirror > [data-chunk-id="${CSS.escape(chunkId)}"]`
    );
  }

  function setBlockSyncState(chunkId, state) {
    const el = findBlockElement(chunkId);
    if (!el) return;

    const prevTimer = syncFadeTimers.get(chunkId);
    if (prevTimer) {
      clearTimeout(prevTimer);
      syncFadeTimers.delete(chunkId);
    }

    if (!state || state === "idle") {
      el.removeAttribute("data-sync-state");
      return;
    }

    el.setAttribute("data-sync-state", state);

    if (state === "synced") {
      const t = setTimeout(() => {
        if (el.getAttribute("data-sync-state") === "synced") {
          el.removeAttribute("data-sync-state");
        }
        syncFadeTimers.delete(chunkId);
      }, 1200);
      syncFadeTimers.set(chunkId, t);
    }
  }

  function setCanvasSelectedBlock(chunkId, scrollIntoView = false) {
    document
      .querySelectorAll('#editor-canvas .ProseMirror > [data-selected="true"]')
      .forEach((el) => el.removeAttribute("data-selected"));

    if (!chunkId) return;
    const el = findBlockElement(chunkId);
    if (el) {
      el.setAttribute("data-selected", "true");
      if (scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function highlightCanvasBlock(chunkId) {
    document
      .querySelectorAll('#editor-canvas .ProseMirror > [data-highlighted="true"]')
      .forEach((el) => el.removeAttribute("data-highlighted"));

    const el = findBlockElement(chunkId);
    if (!el) return;
    el.setAttribute("data-highlighted", "true");
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    setTimeout(() => el.removeAttribute("data-highlighted"), 2200);
  }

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

  async function selectNode(chunkId, scrollCanvas = false) {
    selectedNodeId = chunkId;
    setCanvasSelectedBlock(chunkId, scrollCanvas);

    const node = nodeMap.get(chunkId);
    if (node && typeof node.x === "number" && typeof node.y === "number") {
      graph.centerAt(node.x, node.y, 350);
    }

    inspectorDrawer.classList.remove("hidden");
    inspectorTitle.textContent = chunkId;
    inspectorJson.textContent = "Loading...";

    try {
      const res = await fetch(`/graph/nodes/${encodeURIComponent(chunkId)}`);
      if (!res.ok) return;
      const detail = await res.json();
      inspectorJson.innerHTML = highlightJson(detail);
    } catch {
      inspectorJson.textContent = "Unable to load node details.";
    }
  }

  document.getElementById("btn-close-inspector")?.addEventListener("click", () => {
    inspectorDrawer.classList.add("hidden");
    selectedNodeId = null;
    setCanvasSelectedBlock(null);
  });

  document.getElementById("btn-copy-json")?.addEventListener("click", async () => {
    if (!lastInspectorRawJson) return;
    await navigator.clipboard.writeText(lastInspectorRawJson);
    setActivity("Copied node JSON.");
  });

  function updateSyncSummary() {
    const el = document.getElementById("sync-summary");
    if (!el) return;
    const total = nodeMap.size;
    let synced = 0;
    for (const n of nodeMap.values()) {
      if (n.state === "synced") synced += 1;
    }
    el.textContent =
      synced === total ? `${synced}/${total} synced` : `Syncing ${synced}/${total}`;

    const opt = docSwitcher?.querySelector(`option[value="${CSS.escape(activeDocId)}"]`);
    const titleVal = document.getElementById("doc-title-input")?.value?.trim();
    if (opt && titleVal) opt.textContent = `${titleVal} (${total})`;
  }

  // =========================================================================
  // 3. MARKDOWN <-> PROSEMIRROR CONVERSION (Editable Uploads & Authored Docs)
  // =========================================================================
  function parseInlineMarkdown(text) {
    if (!text) return [];
    const nodes = [];
    const lines = text.split("\n");

    lines.forEach((line, lineIdx) => {
      if (lineIdx > 0) nodes.push({ type: "hardBreak" });
      if (!line) return;

      const tokenRe = /(\*\*\*[^*\n]+?\*\*\*|\*\*[^*\n]+?\*\*|\*[^*\n]+?\*)/g;
      let lastIndex = 0;
      let match;

      while ((match = tokenRe.exec(line)) !== null) {
        if (match.index > lastIndex) {
          nodes.push({ type: "text", text: line.slice(lastIndex, match.index) });
        }
        const tok = match[0];
        if (tok.startsWith("***") && tok.endsWith("***")) {
          nodes.push({
            type: "text",
            text: tok.slice(3, -3),
            marks: [{ type: "bold" }, { type: "italic" }],
          });
        } else if (tok.startsWith("**") && tok.endsWith("**")) {
          nodes.push({
            type: "text",
            text: tok.slice(2, -2),
            marks: [{ type: "bold" }],
          });
        } else if (tok.startsWith("*") && tok.endsWith("*")) {
          nodes.push({
            type: "text",
            text: tok.slice(1, -1),
            marks: [{ type: "italic" }],
          });
        }
        lastIndex = tokenRe.lastIndex;
      }

      if (lastIndex < line.length) {
        nodes.push({ type: "text", text: line.slice(lastIndex) });
      }
    });

    return nodes;
  }

  function parseMarkdownPipeTable(content, chunkId) {
    const rawLines = content
      .split("\n")
      .map((l) => l.trim())
      .filter(Boolean);
    if (rawLines.length < 2) return null;

    const splitRow = (line) => {
      const inner = line.replace(/^\|/, "").replace(/\|$/, "");
      return inner.split(/(?<!\\)\|/).map((c) => c.replace(/\\\|/g, "|").trim());
    };

    const rows = [];
    for (let i = 0; i < rawLines.length; i++) {
      const cells = splitRow(rawLines[i]);
      const isDivider = cells.every((c) => /^:?-{2,}:?$/.test(c));
      if (i === 1 && isDivider) continue;
      rows.push(cells);
    }

    if (rows.length < 1) return null;
    const colCount = Math.max(...rows.map((r) => r.length));
    if (colCount < 1) return null;

    const tableRows = rows.map((cells, rowIdx) => {
      const cellType = rowIdx === 0 ? "tableHeader" : "tableCell";
      const padded = [...cells, ...Array(Math.max(0, colCount - cells.length)).fill("")];
      return {
        type: "tableRow",
        content: padded.map((cellText) => ({
          type: cellType,
          content: [
            {
              type: "paragraph",
              content: parseInlineMarkdown(cellText),
            },
          ],
        })),
      };
    });

    return {
      type: "table",
      attrs: { chunkId },
      content: tableRows,
    };
  }

  function chunksToProseMirrorDoc(chunks) {
    if (!chunks || chunks.length === 0) {
      return {
        type: "doc",
        content: [{ type: "paragraph", attrs: { chunkId: newChunkId() } }],
      };
    }

    const contentNodes = chunks.map((c) => {
      const raw = c.content || "";

      if (c.block_type === "heading") {
        const m = raw.trim().match(/^(#{1,6})\s+(.*)$/);
        const level = m ? Math.min(3, m[1].length) : 2;
        const text = m ? m[2] : raw.trim();
        return {
          type: "heading",
          attrs: { level, chunkId: c.chunk_id },
          content: parseInlineMarkdown(text),
        };
      }

      if (c.block_type === "table") {
        const tbl = parseMarkdownPipeTable(raw, c.chunk_id);
        if (tbl) return tbl;
      }

      const lines = raw.split("\n").filter((l) => l.trim().length > 0);
      if (lines.length > 0 && lines.every((l) => /^[-*]\s+/.test(l.trim()))) {
        return {
          type: "bulletList",
          attrs: { chunkId: c.chunk_id },
          content: lines.map((l) => ({
            type: "listItem",
            content: [
              {
                type: "paragraph",
                content: parseInlineMarkdown(l.trim().replace(/^[-*]\s+/, "")),
              },
            ],
          })),
        };
      }

      if (lines.length > 0 && lines.every((l) => /^\d+\.\s+/.test(l.trim()))) {
        return {
          type: "orderedList",
          attrs: { chunkId: c.chunk_id },
          content: lines.map((l) => ({
            type: "listItem",
            content: [
              {
                type: "paragraph",
                content: parseInlineMarkdown(l.trim().replace(/^\d+\.\s+/, "")),
              },
            ],
          })),
        };
      }

      return {
        type: "paragraph",
        attrs: { chunkId: c.chunk_id },
        content: parseInlineMarkdown(raw),
      };
    });

    return { type: "doc", content: contentNodes };
  }

  function serializeInlineNode(parentNode) {
    let out = "";
    parentNode.forEach((child) => {
      if (child.type.name === "hardBreak") {
        out += "\n";
        return;
      }
      if (!child.isText) return;

      let text = child.text || "";
      const hasBold = child.marks.some((m) => m.type.name === "bold");
      const hasItalic = child.marks.some((m) => m.type.name === "italic");

      if (hasBold && hasItalic) text = `***${text}***`;
      else if (hasBold) text = `**${text}**`;
      else if (hasItalic) text = `*${text}*`;

      out += text;
    });
    return out;
  }

  function serializeTableNode(tableNode) {
    const grid = [];
    let hasAnyText = false;

    tableNode.forEach((rowNode) => {
      const rowCells = [];
      rowNode.forEach((cellNode) => {
        const parts = [];
        cellNode.forEach((inner) => {
          const t = serializeInlineNode(inner).trim();
          if (t) parts.push(t);
        });
        const cellText = parts.join(" ").replace(/\|/g, "\\|").replace(/\n+/g, " ");
        if (cellText) hasAnyText = true;
        rowCells.push(cellText);
      });
      if (rowCells.length > 0) grid.push(rowCells);
    });

    if (!hasAnyText || grid.length === 0) return "";
    const colCount = Math.max(...grid.map((r) => r.length));
    const padded = grid.map((r) => [...r, ...Array(Math.max(0, colCount - r.length)).fill("")]);
    const header = "| " + padded[0].join(" | ") + " |";
    const divider = "| " + Array(colCount).fill("---").join(" | ") + " |";
    const body = padded.slice(1).map((r) => "| " + r.join(" | ") + " |");
    return [header, divider, ...body].join("\n");
  }

  function serializeTopLevelNode(node) {
    const typeName = node.type.name;

    if (typeName === "heading") {
      const level = Math.min(3, Math.max(1, node.attrs.level || 2));
      const text = serializeInlineNode(node).trim();
      return {
        blockType: "heading",
        content: text ? `${"#".repeat(level)} ${text}` : "",
      };
    }

    if (typeName === "table") {
      return {
        blockType: "table",
        content: serializeTableNode(node),
      };
    }

    if (typeName === "bulletList" || typeName === "orderedList") {
      const lines = [];
      let idx = 1;
      node.forEach((listItem) => {
        const itemParts = [];
        listItem.forEach((inner) => {
          const t = serializeInlineNode(inner).trim();
          if (t) itemParts.push(t);
        });
        const merged = itemParts.join(" ");
        if (merged) {
          lines.push(typeName === "bulletList" ? `- ${merged}` : `${idx}. ${merged}`);
          idx += 1;
        }
      });
      return {
        blockType: "paragraph",
        content: lines.join("\n"),
      };
    }

    return {
      blockType: "paragraph",
      content: serializeInlineNode(node).trim(),
    };
  }

  // =========================================================================
  // 4. UNIQUE CHUNK ID PROSEMIRROR PLUGIN (Guarantees O(Δ) Identity)
  // =========================================================================
  const TOP_BLOCK_TYPES = ["heading", "paragraph", "bulletList", "orderedList", "table"];

  const ChunkIdExtension = Extension.create({
    name: "chunkId",

    addGlobalAttributes() {
      return [
        {
          types: TOP_BLOCK_TYPES,
          attributes: {
            chunkId: {
              default: null,
              parseHTML: (el) => el.getAttribute("data-chunk-id"),
              renderHTML: (attrs) => (attrs.chunkId ? { "data-chunk-id": attrs.chunkId } : {}),
            },
          },
        },
      ];
    },

    addProseMirrorPlugins() {
      const key = new PluginKey("uniqueChunkId");
      return [
        new Plugin({
          key,
          appendTransaction(transactions, _oldState, newState) {
            if (!transactions.some((tr) => tr.docChanged)) return null;

            const tr = newState.tr;
            const seen = new Set();
            let modified = false;

            newState.doc.forEach((node, pos) => {
              if (!TOP_BLOCK_TYPES.includes(node.type.name)) return;

              let cid = node.attrs.chunkId;

              // If user wrapped an existing paragraph into a list, hoist its chunkId
              if (!cid && (node.type.name === "bulletList" || node.type.name === "orderedList")) {
                node.descendants((child) => {
                  if (!cid && child.attrs?.chunkId) {
                    cid = child.attrs.chunkId;
                    return false;
                  }
                });
              }

              if (!cid || seen.has(cid)) {
                cid = newChunkId();
              }
              seen.add(cid);

              if (node.attrs.chunkId !== cid) {
                tr.setNodeMarkup(pos, undefined, { ...node.attrs, chunkId: cid });
                modified = true;
              }

              // Ensure nested nodes (inside lists or tables) never carry a top-level chunkId
              node.descendants((child, relPos) => {
                if (child.attrs && child.attrs.chunkId) {
                  tr.setNodeMarkup(pos + 1 + relPos, undefined, {
                    ...child.attrs,
                    chunkId: null,
                  });
                  modified = true;
                }
              });
            });

            if (!modified) return null;
            tr.setMeta("addToHistory", false);
            return tr;
          },
        }),
      ];
    },
  });

  // =========================================================================
  // 5. TIPTAP CANVAS + O(Δ) DELTA SYNC ENGINE
  // =========================================================================
  const syncedBlocks = new Map(); // chunkId -> { blockType, content, position }
  const chunkVersions = new Map(); // chunkId -> monotonic integer version
  const pendingPutTimers = new Map();
  let reorderTimer = null;

  for (const c of initialState.chunks || []) {
    syncedBlocks.set(c.chunk_id, {
      blockType: c.block_type,
      content: c.content,
      position: c.position,
    });
    chunkVersions.set(c.chunk_id, Number(c.text_version || 1));
  }

  function extractNonEmptyBlocks(doc) {
    const blocks = [];
    let position = 0;
    doc.forEach((node) => {
      const chunkId = node.attrs?.chunkId;
      if (!chunkId) return;
      const { blockType, content } = serializeTopLevelNode(node);
      if (!content) return;
      blocks.push({ chunkId, blockType, content, position });
      position += 1;
    });
    return blocks;
  }

  async function sendPutChunk(block, immediate = false) {
    const existingTimer = pendingPutTimers.get(block.chunkId);
    if (existingTimer) {
      clearTimeout(existingTimer);
      pendingPutTimers.delete(block.chunkId);
    }

    const nextVersion = (chunkVersions.get(block.chunkId) || 0) + 1;
    chunkVersions.set(block.chunkId, nextVersion);
    setBlockSyncState(block.chunkId, immediate ? "embedding" : "dirty");

    await fetch(`/docs/${encodeURIComponent(activeDocId)}/chunks`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chunk_id: block.chunkId,
        block_type: block.blockType,
        content: block.content,
        position: block.position,
        version: nextVersion,
        immediate,
      }),
    });
  }

  function schedulePutChunk(block) {
    const prev = pendingPutTimers.get(block.chunkId);
    if (prev) clearTimeout(prev);
    setBlockSyncState(block.chunkId, "dirty");

    const timer = setTimeout(() => {
      pendingPutTimers.delete(block.chunkId);
      sendPutChunk(block, false);
    }, 350);
    pendingPutTimers.set(block.chunkId, timer);
  }

  function scheduleReorder(editorInstance) {
    if (reorderTimer) clearTimeout(reorderTimer);
    reorderTimer = setTimeout(async () => {
      reorderTimer = null;
      const current = extractNonEmptyBlocks(editorInstance.state.doc);
      const order = current
        .filter((b) => syncedBlocks.has(b.chunkId))
        .map((b) => ({ chunk_id: b.chunkId, position: b.position }));
      if (order.length === 0) return;

      await fetch(`/docs/${encodeURIComponent(activeDocId)}/reorder`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ order }),
      });
    }, 550);
  }

  function diffAndSyncDocument(editorInstance) {
    const currList = extractNonEmptyBlocks(editorInstance.state.doc);
    const currMap = new Map(currList.map((b) => [b.chunkId, b]));

    const prevOrder = Array.from(syncedBlocks.entries())
      .sort((a, b) => a[1].position - b[1].position)
      .map(([id]) => id);

    // 1. Deleted or emptied blocks -> DELETE
    for (const oldId of prevOrder) {
      if (!currMap.has(oldId)) {
        const t = pendingPutTimers.get(oldId);
        if (t) {
          clearTimeout(t);
          pendingPutTimers.delete(oldId);
        }
        syncedBlocks.delete(oldId);
        fetch(`/docs/${encodeURIComponent(activeDocId)}/chunks/${encodeURIComponent(oldId)}`, {
          method: "DELETE",
        });
      }
    }

    // 2. Changed or new blocks -> debounced single-chunk PUT
    let positionShifted = false;
    for (const block of currList) {
      const prev = syncedBlocks.get(block.chunkId);
      const changed = !prev || prev.content !== block.content || prev.blockType !== block.blockType;

      if (prev && prev.position !== block.position) {
        positionShifted = true;
      }

      syncedBlocks.set(block.chunkId, {
        blockType: block.blockType,
        content: block.content,
        position: block.position,
      });

      if (changed) {
        schedulePutChunk(block);
      }
    }

    // 3. Position changes -> lightweight metadata-only reorder
    if (positionShifted) {
      scheduleReorder(editorInstance);
    }

    updateEmptyDocPlaceholder(editorInstance);
  }

  function updateEmptyDocPlaceholder(editorInstance) {
    const firstP = document.querySelector("#editor-canvas .ProseMirror > p:first-child");
    if (!firstP) return;
    const isCompletelyEmpty =
      editorInstance.state.doc.childCount === 1 && editorInstance.getText().trim().length === 0;
    firstP.classList.toggle("is-empty-doc", isCompletelyEmpty);
  }

  function getActiveTopBlockId(editorInstance) {
    const { $from } = editorInstance.state.selection;
    if ($from.depth >= 1) {
      return $from.node(1)?.attrs?.chunkId || null;
    }
    return null;
  }

  const editor = new Editor({
    element: document.getElementById("editor-canvas"),
    extensions: [
      StarterKit.configure({
        heading: { levels: [1, 2, 3] },
        codeBlock: false,
        blockquote: false,
        horizontalRule: false,
      }),
      Table.configure({ resizable: false }),
      TableRow,
      TableHeader,
      TableCell,
      ChunkIdExtension,
    ],
    content: chunksToProseMirrorDoc(initialState.chunks || []),
    onCreate({ editor: ed }) {
      updateEmptyDocPlaceholder(ed);
      // Mark any currently dirty chunks from an active upload ingest
      for (const n of nodeMap.values()) {
        if (n.state === "dirty") setBlockSyncState(n.chunk_id, "dirty");
      }
    },
    onUpdate({ editor: ed }) {
      diffAndSyncDocument(ed);
      updateToolbarState(ed);
    },
    onSelectionUpdate({ editor: ed }) {
      updateToolbarState(ed);
      const cid = getActiveTopBlockId(ed);
      if (cid && nodeMap.has(cid)) {
        selectedNodeId = cid;
        setCanvasSelectedBlock(cid, false);
      }
    },
  });

  // Ctrl+S / Cmd+S immediately flushes the currently focused block
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      const cid = getActiveTopBlockId(editor);
      if (!cid) return;
      const blocks = extractNonEmptyBlocks(editor.state.doc);
      const activeBlock = blocks.find((b) => b.chunkId === cid);
      if (activeBlock) sendPutChunk(activeBlock, true);
    }
  });

  // =========================================================================
  // 6. TOOLBAR & CONTEXTUAL TABLE CONTROLS
  // =========================================================================
  const toolbarEl = document.getElementById("editor-toolbar");
  const tableToolbarEl = document.getElementById("table-toolbar");

  function updateToolbarState(ed) {
    const setActive = (cmd, active) => {
      const btn = toolbarEl?.querySelector(`[data-cmd="${cmd}"]`);
      if (btn) btn.classList.toggle("is-active", Boolean(active));
    };

    setActive("h1", ed.isActive("heading", { level: 1 }));
    setActive("h2", ed.isActive("heading", { level: 2 }));
    setActive("h3", ed.isActive("heading", { level: 3 }));
    setActive("bold", ed.isActive("bold"));
    setActive("italic", ed.isActive("italic"));
    setActive("bulletList", ed.isActive("bulletList"));
    setActive("orderedList", ed.isActive("orderedList"));
    setActive("table", ed.isActive("table"));

    const undoBtn = toolbarEl?.querySelector('[data-cmd="undo"]');
    const redoBtn = toolbarEl?.querySelector('[data-cmd="redo"]');
    if (undoBtn) undoBtn.disabled = !ed.can().undo();
    if (redoBtn) redoBtn.disabled = !ed.can().redo();

    if (tableToolbarEl) {
      tableToolbarEl.classList.toggle("hidden", !ed.isActive("table"));
    }
  }

  toolbarEl?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cmd]");
    if (!btn) return;
    const cmd = btn.dataset.cmd;
    const chain = editor.chain().focus();

    switch (cmd) {
      case "h1":
        chain.toggleHeading({ level: 1 }).run();
        break;
      case "h2":
        chain.toggleHeading({ level: 2 }).run();
        break;
      case "h3":
        chain.toggleHeading({ level: 3 }).run();
        break;
      case "bold":
        chain.toggleBold().run();
        break;
      case "italic":
        chain.toggleItalic().run();
        break;
      case "bulletList":
        chain.toggleBulletList().run();
        break;
      case "orderedList":
        chain.toggleOrderedList().run();
        break;
      case "table":
        chain.insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run();
        break;
      case "undo":
        chain.undo().run();
        break;
      case "redo":
        chain.redo().run();
        break;
    }
    updateToolbarState(editor);
  });

  tableToolbarEl?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-table-cmd]");
    if (!btn) return;
    const cmd = btn.dataset.tableCmd;
    const chain = editor.chain().focus();

    if (typeof chain[cmd] === "function") {
      chain[cmd]().run();
      updateToolbarState(editor);
    }
  });

  updateToolbarState(editor);

  // Inline Document Title Update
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
        document.title = `${next} — Live RAG`;
        updateSyncSummary();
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

  // =========================================================================
  // 7. REAL-TIME SSE SUBSCRIPTION
  // =========================================================================
  const sseStatus = document.getElementById("sse-status");
  const evtSource = new EventSource(`/events?doc_id=${encodeURIComponent(activeDocId)}`);

  evtSource.onopen = () => {
    if (sseStatus) {
      sseStatus.textContent = "Connected";
      sseStatus.classList.remove("offline");
    }
  };

  evtSource.onerror = () => {
    if (sseStatus) {
      sseStatus.textContent = "Reconnecting";
      sseStatus.classList.add("offline");
    }
  };

  function upsertNodeInMap(nodeData, animState) {
    if (!nodeData) return;
    if (typeof nodeData.text_version === "number") {
      const curVer = chunkVersions.get(nodeData.chunk_id) || 0;
      if (nodeData.text_version > curVer) {
        chunkVersions.set(nodeData.chunk_id, nodeData.text_version);
      }
    }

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
    setBlockSyncState(data.node.chunk_id, "dirty");
    updateSyncSummary();
    if (isNew) refreshGraphData(true);
    setActivity(`Queued ${data.node.chunk_id}...`);
  });

  evtSource.addEventListener("chunk_embedding", (ev) => {
    const { data } = JSON.parse(ev.data);
    const node = nodeMap.get(data.chunk_id);
    if (node) node.animState = "embedding";
    setBlockSyncState(data.chunk_id, "embedding");
    setActivity(`Embedding ${data.chunk_id}...`);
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
      setBlockSyncState(data.node.chunk_id, "synced");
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
      typeof data.vector_drift === "number" ? ` · drift ${data.vector_drift.toFixed(2)}` : "";
    setActivity(
      `Synced 1/${tel.total_chunks || nodeMap.size} in ${tel.embed_ms || 0}ms${driftTxt}`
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
    setBlockSyncState(data.chunk_id, "idle");
    updateSyncSummary();
    if (data.reason === "hash") {
      setActivity(`Unchanged text in ${data.chunk_id} — embed skipped`);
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
    setActivity(`Deleted ${data.chunk_id}`);
  });

  evtSource.addEventListener("chunks_reordered", (ev) => {
    const { data } = JSON.parse(ev.data);
    for (const n of data.nodes || []) {
      upsertNodeInMap(n, n.state);
    }
    if (graphMode === "structure") refreshGraphData(true);
  });

  evtSource.addEventListener("ingest_started", (ev) => {
    const { data } = JSON.parse(ev.data);
    setActivity(`Indexing ${data.total_chunks} uploaded chunks...`);
  });

  evtSource.addEventListener("ingest_completed", (ev) => {
    const { data } = JSON.parse(ev.data);
    setActivity(`Indexed ${data.synced}/${data.total_chunks} chunks in ${data.elapsed_ms}ms`);
    setTimeout(() => graph.zoomToFit(350, 40), 250);
  });

  evtSource.addEventListener("rag_query", (ev) => {
    const { data } = JSON.parse(ev.data);
    queryMatchIds = new Set((data.matches || []).map((m) => m.chunk_id));
    queryHighlightUntil = Date.now() + 4500;
  });

  // =========================================================================
  // 8. MIDDLE PANE: SEARCH & CHUNK RESULTS (Preserved)
  // =========================================================================
  const searchForm = document.getElementById("search-form");
  const searchInput = document.getElementById("search-input");
  const resultsList = document.getElementById("results-list");
  const searchMeta = document.getElementById("search-meta");

  const SOURCE_LABELS = {
    hybrid: "Hybrid",
    vector: "Vector",
    fts: "Keyword",
    dirty_fallback: "Live Edit",
  };

  async function runSearch() {
    const query = searchInput.value.trim();
    if (!query) return;

    const currentOnly = document.getElementById("search-current-only")?.checked ?? true;
    const topK = Number(document.getElementById("search-top-k")?.value || 5);

    searchMeta.textContent = "Searching...";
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
        ? ` · flushed ${data.flushed_dirty_chunks}`
        : data.pending_dirty_chunks > 0
        ? ` · ${data.pending_dirty_chunks} pending`
        : "";
    searchMeta.textContent = `${data.results.length} results · ${totalMs}ms${extra}`;

    if (!data.results.length) {
      resultsList.innerHTML = `<div class="results-empty">No matches for "${escapeHtml(query)}".</div>`;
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
        highlightCanvasBlock(item.chunk_id);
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
}