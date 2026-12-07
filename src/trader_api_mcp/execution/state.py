"""Durable state for exact execution intents.

The journal is deliberately separate from transport and operation rules.  It
owns persistence and the in-memory state used by the execution lifecycle while
callers retain the same mapping-shaped compatibility surface.
"""

from __future__ import annotations

import errno
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from ..models import ExecutionResult, OrderIntent
from ..reconciliation import annotate_result

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


@dataclass
class PendingIntent:
    """A prepared approval target plus its durable correlation state."""

    intent: OrderIntent
    client_order_id: int | None
    position_refs_before_submission: tuple[str, ...] | None = None
    approval_signature: str | None = None


def _position_refs(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(reference, str) and reference.strip() for reference in value
    ):
        raise ValueError("Invalid pre-submission position references in journal.")
    return tuple(reference.strip() for reference in value)


class ExecutionJournal:
    """Persist prepared intents and execution results atomically.

    This module does not decide whether an operation is safe or how a result is
    reconciled.  It provides one deep state interface for those callers and
    keeps credentials out of the on-disk representation.
    """

    VERSION = 1

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self._lease: BinaryIO | None = None
        self.intents: dict[str, PendingIntent] = {}
        self.results: dict[str, ExecutionResult] = {}

    def acquire(self) -> None:
        if self._lease is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the sidecar inode stable across atomic journal replacements and process exits.
        lease = self.path.with_name(self.path.name + ".lock").open("a+b")
        try:
            lease.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            lease.close()
            if error.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                raise RuntimeError(
                    "Execution journal is already in use by another MCP process. "
                    "Stop that process before opening the same journal."
                ) from None
            raise
        self._lease = lease

    def release(self) -> None:
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != self.VERSION:
                raise ValueError("unsupported journal version")
            intents = payload.get("intents", {})
            results = payload.get("results", {})
            if not isinstance(intents, dict) or not isinstance(results, dict):
                raise ValueError("invalid journal collections")
            if not all(isinstance(record, dict) for record in intents.values()) or not all(
                isinstance(record, dict) for record in results.values()
            ):
                raise ValueError("invalid journal record")
            loaded_intents = {
                intent_id: PendingIntent(
                    intent=OrderIntent.model_validate(record["intent"]),
                    client_order_id=(
                        int(record["client_order_id"])
                        if record.get("client_order_id") is not None
                        else None
                    ),
                    position_refs_before_submission=_position_refs(
                        record.get("position_refs_before_submission")
                    ),
                    approval_signature=record.get("approval_signature"),
                )
                for intent_id, record in intents.items()
            }
            loaded_results = {
                intent_id: ExecutionResult.model_validate(record)
                for intent_id, record in results.items()
            }
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Execution journal cannot be loaded safely: {self.path}") from error
        self.intents = loaded_intents
        self.results = loaded_results

    def save(self) -> None:
        payload = {
            "version": self.VERSION,
            "intents": {
                intent_id: {
                    "intent": pending.intent.model_dump(mode="json"),
                    "client_order_id": pending.client_order_id,
                    "position_refs_before_submission": pending.position_refs_before_submission,
                    "approval_signature": pending.approval_signature,
                }
                for intent_id, pending in self.intents.items()
            },
            "results": {
                intent_id: result.model_dump(mode="json")
                for intent_id, result in self.results.items()
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary_path.replace(self.path)

    def store_result(
        self, intent_id: str, result: ExecutionResult, *, checked: bool = True
    ) -> None:
        annotate_result(result, checked=checked)
        self.results[intent_id] = result
        self.save()
