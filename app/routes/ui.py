import json
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.db import SQLiteRAGStore
from app.dependencies import get_event_bus, get_store
from app.events import GraphEventBus
from app.exceptions import DocumentNotFoundError

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(include_in_schema=False)


def _safe_json_for_script(payload: dict) -> str:
    """Prevents accidental </script> termination when embedding JSON in HTML."""
    return json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")


@router.get("/", response_class=HTMLResponse)
def notebook_page(
    request: Request,
    doc_id: str | None = Query(default=None),
    store: SQLiteRAGStore = Depends(get_store),
    event_bus: GraphEventBus = Depends(get_event_bus),
) -> HTMLResponse:
    documents = store.list_documents()
    active_doc = None

    if doc_id:
        active_doc = next((d for d in documents if d["doc_id"] == doc_id), None)
    if active_doc is None and documents:
        active_doc = documents[0]

    chunks: list[dict] = []
    snapshot = {
        "event_seq": event_bus.current_seq,
        "nodes": [],
        "semantic_edges": [],
        "structural_edges": [],
    }

    if active_doc is not None:
        active_id = active_doc["doc_id"]
        try:
            chunks = store.list_chunks(active_id)
            seq = event_bus.current_seq
            nodes, semantic_edges, structural_edges = store.get_graph_snapshot(doc_id=active_id)
            snapshot = {
                "event_seq": seq,
                "nodes": [n.model_dump() for n in nodes],
                "semantic_edges": [e.model_dump() for e in semantic_edges],
                "structural_edges": [e.model_dump() for e in structural_edges],
            }
        except DocumentNotFoundError:
            active_doc = None

    initial_state = {
        "activeDocId": active_doc["doc_id"] if active_doc else None,
        "chunks": chunks,
        "snapshot": snapshot,
    }

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "documents": documents,
            "active_doc": active_doc,
            "chunks": chunks,
            "initial_state_json": _safe_json_for_script(initial_state),
        },
    )
    