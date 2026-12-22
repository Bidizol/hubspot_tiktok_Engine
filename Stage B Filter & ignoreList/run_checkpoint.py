"""Atomic, scope-validated checkpoint persistence for the isolated test runner."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


CHECKPOINT_SCHEMA_VERSION = 1


class RunCheckpoint:
    def __init__(
        self,
        *,
        path: Path,
        video_id: str,
        keywords: tuple[str, ...],
    ) -> None:
        self.path = Path(path)
        self.video_id = str(video_id)
        self.keywords = tuple(keywords)

    def load(self) -> dict | None:
        if not self.path.exists():
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"Run checkpoint is unreadable: {self.path}") from error
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != CHECKPOINT_SCHEMA_VERSION
            or payload.get("video_id") != self.video_id
            or payload.get("keywords") != list(self.keywords)
        ):
            raise ValueError(
                "Run checkpoint is invalid or belongs to another video/keyword scope: "
                + str(self.path)
            )
        if payload.get("status") not in {"top_level", "replies", "finalizing"}:
            raise ValueError("Run checkpoint has an unsupported status")
        if not isinstance(payload.get("top_level_matches"), list):
            raise ValueError("Run checkpoint top_level_matches must be a list")
        if not isinstance(payload.get("reply_parent_jobs"), list):
            raise ValueError("Run checkpoint reply_parent_jobs must be a list")
        if not isinstance(payload.get("completed_reply_results"), list):
            raise ValueError("Run checkpoint completed_reply_results must be a list")
        return payload

    def save(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            raise ValueError("Checkpoint payload must be an object")
        document = {
            **payload,
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "video_id": self.video_id,
            "keywords": list(self.keywords),
        }
        encoded = (
            json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str)
            + "\n"
        ).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.path.name + ".",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.path)
            directory_fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                temporary_path.unlink()
            except OSError:
                pass
            raise

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
