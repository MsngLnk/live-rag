from fastapi import Request

from app.config import Settings
from app.db import SQLiteRAGStore
from app.embedder import Embedder
from app.events import GraphEventBus
from app.worker import CoalescingEmbedWorker


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_store(request: Request) -> SQLiteRAGStore:
    return request.app.state.store


def get_embedder(request: Request) -> Embedder:
    return request.app.state.embedder


def get_event_bus(request: Request) -> GraphEventBus:
    return request.app.state.event_bus


def get_worker(request: Request) -> CoalescingEmbedWorker:
    return request.app.state.worker