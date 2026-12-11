"""Persistence repository for scan sessions, manifests, and optional local JPEG output."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from threading import Lock

from app.models.scan import ScanSession
from app.utils.pagination import offset_for


class ScanRepository:
    """Only persistence operations (session registry + filesystem output), no business logic."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._sessions: dict[str, ScanSession] = {}
        self._order: list[str] = []

    def create(self, session: ScanSession) -> ScanSession:
        Path(session.output_dir).mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._sessions[session.scan_id] = session
            self._order.append(session.scan_id)
        self.write_manifest(session)
        return self._snapshot(session)

    def save(self, session: ScanSession) -> ScanSession:
        with self._lock:
            self._sessions[session.scan_id] = session
        self.write_manifest(session)
        return self._snapshot(session)

    def get(self, scan_id: str) -> ScanSession | None:
        with self._lock:
            session = self._sessions.get(scan_id)
            return self._snapshot(session) if session is not None else None

    def get_latest(self) -> ScanSession | None:
        with self._lock:
            if not self._order:
                return None
            return self._snapshot(self._sessions[self._order[-1]])

    def list_page(self, page: int, size: int) -> tuple[list[ScanSession], int]:
        with self._lock:
            ordered_ids = list(reversed(self._order))
            total = len(ordered_ids)
            start = offset_for(page, size)
            page_ids = ordered_ids[start : start + size]
            items = [self._snapshot(self._sessions[sid]) for sid in page_ids]
            return items, total

    def save_image(self, output_dir: str, filename: str, image_bytes: bytes) -> str:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        file_path = directory / filename
        file_path.write_bytes(image_bytes)
        return str(file_path)

    def write_manifest(self, session: ScanSession) -> str:
        directory = Path(session.output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        manifest_path = directory / "manifest.json"
        with self._lock:
            payload = session.to_manifest_dict()
        manifest_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return str(manifest_path)

    def _snapshot(self, session: ScanSession) -> ScanSession:
        return copy.deepcopy(session)
