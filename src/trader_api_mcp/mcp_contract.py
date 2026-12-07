"""MCP-facing policy metadata shared by tool registration modules.

Keeping annotations and server instructions in one module makes the AI-facing
interface reviewable without mixing it with backend construction or tool bodies.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations

SERVER_INSTRUCTIONS = (
    "Before any write, show the prepared account_binding environment and fingerprint, "
    "operation, contract or reference, amount, all requested changes, price source, "
    "and expiry. For position protection, also show prior_position and the full new pair. "
    "Prefer submit_order, edit_pending_order, cancel_pending_order, close_position and "
    "set_position_protection. Preview first, show prior state and requested changes, "
    "then use the returned client_order_id (intent_id for cancellation) with the same "
    "tool to open the human form when the user asks to proceed. Use the same identifier "
    "for status. Legacy execute tools require their confirmation token and a human form. "
    "The account fingerprint identifies local configuration, not a verified backend account ID. "
    "Account type is unverified; never claim demo or live from local configuration. "
    "A changed configuration or request invalidates approval. Retain unresolved journals; "
    "never submit a replacement for UNKNOWN execution. Every execute tool requests "
    "a separate human-operated MCP form; approved=true alone never authorizes a write. "
    "Do not auto-answer elicitation. Unsupported hosts can use read-only tools only."
)


class ToolPolicies:
    """Build consistent annotations for the three MCP tool classes."""

    @property
    def read_only(self) -> ToolAnnotations:
        return ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )

    @property
    def preparation(self) -> ToolAnnotations:
        return ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        )

    @property
    def mutation(self) -> ToolAnnotations:
        return ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        )
