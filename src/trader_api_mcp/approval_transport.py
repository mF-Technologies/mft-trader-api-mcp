"""Cancel the actual outstanding form request when its trading intent expires."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import cast

import anyio
from anyio.abc import ObjectSendStream
from anyio.streams.memory import MemoryObjectSendStream
from mcp import types
from mcp.server.session import ServerSession
from mcp.shared.message import ServerMessageMetadata, SessionMessage

logger = logging.getLogger(__name__)
_review: ContextVar[FormReview | None] = ContextVar("approval_form_review", default=None)


class _FormRequestStream(ObjectSendStream[SessionMessage]):
    def __init__(self, stream: ObjectSendStream[SessionMessage]) -> None:
        self.stream = stream

    async def send(self, item: SessionMessage) -> None:
        await self.stream.send(item)
        review = _review.get()
        packet = item.message.root
        metadata = item.metadata
        if (review is not None and isinstance(packet, types.JSONRPCRequest)
                and packet.method == "elicitation/create"
                and isinstance(metadata, ServerMessageMetadata)
                and metadata.related_request_id == review.parent_request_id):
            review.request_id = packet.id

    async def aclose(self) -> None:
        await self.stream.aclose()


@dataclass
class FormReview:
    session: ServerSession
    parent_request_id: types.RequestId
    request_id: types.RequestId | None = None

    @contextmanager
    def capture(self) -> Iterator[None]:
        # SDK 1.x exposes no sent-request-ID callback. Observe its outbound stream
        # rather than guessing its counter; keep this private SDK boundary here.
        if not isinstance(self.session._write_stream, _FormRequestStream):
            self.session._write_stream = cast(
                MemoryObjectSendStream[SessionMessage],
                _FormRequestStream(self.session._write_stream),
            )
        token = _review.set(self)
        try:
            yield
        finally:
            _review.reset(token)

    async def cancel_expired(self) -> None:
        if self.request_id is None:
            return
        # A disconnected or blocked host must not postpone revocation/tool expiry.
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(1) as timeout:
                try:
                    await self.session.send_notification(
                        types.ServerNotification(types.CancelledNotification(
                            params=types.CancelledNotificationParams(
                                requestId=self.request_id,
                                reason="Trading intent expired; nothing submitted.",
                            ),
                        )),
                        related_request_id=self.parent_request_id,
                    )
                except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
                    logger.warning("Expired approval form cancellation could not reach the host.")
            if timeout.cancel_called:
                logger.warning("Expired approval form cancellation notification timed out.")
