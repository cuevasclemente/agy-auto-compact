"""Stdlib Connect/HTTP JSON client for Antigravity ConversationService & agentapi runner."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class RpcError(RuntimeError):
    """Raised when ConversationService RPC or agentapi invocation fails."""


class ConversationServiceClient:
    """Client for local Antigravity `product.v1.ConversationService` RPCs."""

    def __init__(
        self,
        ls_address: str | None,
        csrf_token: str | None,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.ls_address = (ls_address or "").strip()
        self.csrf_token = (csrf_token or "").strip()
        self.timeout_seconds = timeout_seconds

    def _ensure_configured(self) -> None:
        if not self.ls_address:
            raise RpcError(
                "ANTIGRAVITY_LS_ADDRESS is not set. Run inside an Antigravity sidecar "
                "or export ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN."
            )
        if not self.csrf_token:
            raise RpcError(
                "ANTIGRAVITY_CSRF_TOKEN is not set. Run inside an Antigravity sidecar "
                "or export ANTIGRAVITY_CSRF_TOKEN."
            )

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._ensure_configured()
        base = self.ls_address
        if not base.startswith(("http://", "https://")):
            base = f"http://{base}"
        url = f"{base.rstrip('/')}/product.v1.ConversationService/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except OSError:
                pass
            raise RpcError(f"{method} HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise RpcError(f"{method} connection failed: {exc}") from exc

        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as exc:
            raise RpcError(f"{method} returned invalid JSON: {raw[:200]}") from exc
        if not isinstance(parsed, dict):
            raise RpcError(f"{method} returned non-object JSON")
        return parsed

    def list_conversations(
        self,
        *,
        page_size: int = 100,
        include_archived: bool = False,
        parent_conversation_id: str = "",
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List top-level conversations, paginating up to max_pages."""
        conversations: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(max_pages):
            payload: dict[str, Any] = {
                "pageSize": page_size,
                "includeArchived": include_archived,
                "parentConversationId": parent_conversation_id,
            }
            if page_token:
                payload["pageToken"] = page_token
            data = self._post("ListConversations", payload)
            batch = data.get("conversations") or []
            if isinstance(batch, list):
                conversations.extend(c for c in batch if isinstance(c, dict))
            next_token = data.get("nextPageToken")
            if not next_token or not isinstance(next_token, str):
                break
            page_token = next_token
        return conversations

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Fetch a single conversation's metadata, annotations, and state."""
        data = self._post("GetConversation", {"conversationId": conversation_id})
        if isinstance(data.get("conversation"), dict):
            return data["conversation"]
        return data


class CascadeCompactTrigger:
    """Triggers real `/compact` CHECKPOINT via `LanguageServerService/SendUserCascadeMessage`.

    Sends a structured `SlashCommandScopeItem` (`name="compact"`, `type="SLASH_COMMAND_TYPE_SYSTEM"`)
    without specifying `cascadeConfig` / model so the conversation preserves its active model
    and hits the warm KV prompt cache.
    """

    def __init__(
        self,
        ls_address: str | None,
        csrf_token: str | None,
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.ls_address = (ls_address or "").strip()
        self.csrf_token = (csrf_token or "").strip()
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def build_payload(conversation_id: str, prompt: str) -> dict[str, Any]:
        """Build the SendUserCascadeMessage JSON payload for on-demand /compact."""
        instructions = prompt.strip()
        if instructions.lower().startswith("/compact"):
            instructions = instructions[len("/compact") :].strip()

        items: list[dict[str, Any]] = [
            {
                "item": {
                    "slashCommand": {
                        "info": {
                            "name": "compact",
                            "type": "SLASH_COMMAND_TYPE_SYSTEM",
                        }
                    }
                }
            }
        ]
        if instructions:
            items.append({"text": f" {instructions}"})

        return {
            "cascadeId": conversation_id,
            "items": items,
        }

    def send_compact(self, conversation_id: str, prompt: str) -> str:
        """Send structured /compact slash command to conversation_id without overriding model."""
        if not self.ls_address:
            raise RpcError("ANTIGRAVITY_LS_ADDRESS is not set.")
        if not self.csrf_token:
            raise RpcError("ANTIGRAVITY_CSRF_TOKEN is not set.")

        base = self.ls_address
        if not base.startswith(("http://", "https://")):
            base = f"http://{base}"
        url = (
            f"{base.rstrip('/')}/exa.language_server_pb.LanguageServerService"
            "/SendUserCascadeMessage"
        )
        body = json.dumps(self.build_payload(conversation_id, prompt)).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
                "x-codeium-csrf-token": self.csrf_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                return resp.read().decode("utf-8", errors="replace").strip()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except OSError:
                pass
            raise RpcError(f"SendUserCascadeMessage HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise RpcError(f"SendUserCascadeMessage connection failed: {exc}") from exc


class AgentApiTrigger:
    """Legacy trigger via `agentapi send-message --as-user` (note: does not expand /compact)."""

    def __init__(self, agentapi_bin: Path, *, timeout_seconds: float = 30.0) -> None:
        self.agentapi_bin = agentapi_bin
        self.timeout_seconds = timeout_seconds

    def send_compact(self, conversation_id: str, prompt: str) -> str:
        """Send the /compact prompt as the user, preserving the conversation's model."""
        if not self.agentapi_bin.is_file():
            raise RpcError(f"agentapi binary not found at {self.agentapi_bin}")
        cmd = [
            str(self.agentapi_bin),
            "send-message",
            "--as-user",
            conversation_id,
            prompt,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
                env=dict(os.environ),
            )
        except subprocess.TimeoutExpired as exc:
            raise RpcError(f"agentapi send-message timed out after {self.timeout_seconds}s") from exc
        except OSError as exc:
            raise RpcError(f"Failed to execute agentapi: {exc}") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RpcError(
                f"agentapi send-message failed (rc={proc.returncode}): {detail}"
            )
        return (proc.stdout or "").strip()
