"""OpenAI authentication helpers.

Supports the normal OpenAI API key path and the ChatGPT/Codex OAuth path.
The OAuth implementation is intentionally dependency-free so it works in
small REPL/Replit installs.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import os
import queue
import secrets
import socket
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openai import OpenAI


AUTH_BASE = "https://auth.openai.com/oauth"
AUTHORIZE_URL = f"{AUTH_BASE}/authorize"
TOKEN_URL = f"{AUTH_BASE}/token"
CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
REDIRECT_URI = "http://localhost:1455/auth/callback"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
SCOPES = "openid profile email offline_access"
ORIGINATOR = "codex_cli"
TOKEN_SKEW_SECONDS = 60


class AuthError(RuntimeError):
    pass


@dataclass
class OAuthTokens:
    access: str
    refresh: str
    expires: int
    accountId: str | None = None

    @classmethod
    def from_file(cls, path: Path) -> "OAuthTokens":
        raw = json.loads(path.read_text())
        return cls(
            access=raw["access"],
            refresh=raw["refresh"],
            expires=int(raw["expires"]),
            accountId=raw.get("accountId"),
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "access": self.access,
                "refresh": self.refresh,
                "expires": self.expires,
                "accountId": self.accountId,
            },
            indent=2,
        )


def default_token_path() -> Path:
    configured = os.environ.get("PDCA_OPENAI_OAUTH_FILE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".pdca_agent" / "openai_codex_oauth.json"


def has_chatgpt_tokens(token_path: Path | None = None) -> bool:
    return (token_path or default_token_path()).exists()


def make_openai_client(auth: str = "auto", token_path: Path | None = None) -> Any:
    """Return an OpenAI-compatible client.

    auth:
      - auto: OPENAI_API_KEY first, then stored ChatGPT OAuth tokens
      - api-key: require OPENAI_API_KEY
      - chatgpt: require stored ChatGPT OAuth tokens
    """
    token_path = token_path or default_token_path()
    if auth not in {"auto", "api-key", "chatgpt"}:
        raise AuthError(f"unknown auth mode: {auth}")

    if auth in {"auto", "api-key"} and os.environ.get("OPENAI_API_KEY"):
        return OpenAI()

    if auth in {"auto", "chatgpt"} and token_path.exists():
        return CodexChatGPTClient(token_path)

    if auth == "api-key":
        raise AuthError("OPENAI_API_KEY not set")
    if auth == "chatgpt":
        raise AuthError(f"ChatGPT OAuth token file not found: {token_path}")
    raise AuthError(
        "No OpenAI credentials found. Set OPENAI_API_KEY or run "
        "`pdca-repl --login-chatgpt`."
    )


class CodexChatGPTClient:
    """OpenAI-chat-compatible facade over the ChatGPT/Codex Responses route."""

    def __init__(self, token_path: Path) -> None:
        self.token_path = token_path
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._chat_completion_create)
        )

    def _chat_completion_create(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        **kwargs: Any,
    ) -> Any:
        tokens = ensure_valid_tokens(self.token_path)
        instructions, input_items = _chat_messages_to_responses_input(messages)
        payload: dict[str, Any] = {
            "model": _codex_model_name(model),
            "instructions": instructions or "You are a helpful assistant.",
            "input": input_items,
            "tools": _chat_tools_to_responses_tools(tools or []),
            "tool_choice": _chat_tool_choice_to_responses(tool_choice),
            "store": False,
            "stream": True,
        }
        for key in ("temperature", "top_p", "max_output_tokens"):
            if key in kwargs and kwargs[key] is not None:
                payload[key] = kwargs[key]
        raw = _post_codex_responses(tokens, payload)
        message = _codex_response_to_chat_message(raw)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _codex_model_name(model: str) -> str:
    """Use a Codex-compatible default when callers keep the API-key default."""
    if model in {"gpt-4o-mini", "gpt-4o"}:
        return os.environ.get("PDCA_CODEX_MODEL", "gpt-5.4")
    return model


def _chat_messages_to_responses_input(
    messages: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    instructions: list[str] = []
    input_items: list[dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content") or ""
        if role == "system":
            instructions.append(str(content))
            continue
        if role == "tool":
            input_items.append({
                "type": "function_call_output",
                "call_id": msg.get("tool_call_id") or "",
                "output": str(content),
            })
            continue
        if role == "assistant":
            if content:
                input_items.append(_response_message("assistant", str(content)))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                call_id = tc.get("id") or f"call_{uuid.uuid4().hex}"
                input_items.append({
                    "type": "function_call",
                    "id": f"fc_{uuid.uuid4().hex}",
                    "call_id": call_id,
                    "name": fn.get("name") or "",
                    "arguments": fn.get("arguments") or "{}",
                })
            continue
        if role in {"user", "developer"}:
            input_items.append(_response_message("user", str(content)))

    return "\n\n".join(instructions), input_items


def _response_message(role: str, text: str) -> dict[str, Any]:
    content_type = "output_text" if role == "assistant" else "input_text"
    return {
        "type": "message",
        "role": role,
        "content": [{"type": content_type, "text": text}],
    }


def _chat_tools_to_responses_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("type") != "function":
            continue
        fn = tool.get("function") or {}
        converted.append({
            "type": "function",
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {"type": "object"}),
        })
    return converted


def _chat_tool_choice_to_responses(tool_choice: Any) -> Any:
    if isinstance(tool_choice, dict):
        fn = (tool_choice.get("function") or {}).get("name")
        if fn:
            return {"type": "function", "name": fn}
    return tool_choice


def _post_codex_responses(tokens: OAuthTokens, payload: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {tokens.access}",
        "Content-Type": "application/json",
        "OpenAI-Beta": "responses=experimental",
        "originator": ORIGINATOR,
    }
    if tokens.accountId:
        headers["chatgpt-account-id"] = tokens.accountId
    req = urllib.request.Request(
        CODEX_RESPONSES_URL,
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = _read_sse_body(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise AuthError(f"Codex backend request failed: HTTP {e.code} {body}") from e
    except urllib.error.URLError as e:
        raise AuthError(f"Codex backend request failed: {e}") from e

    return _parse_sse_response(body)


def _read_sse_body(resp: Any) -> str:
    chunks: list[bytes] = []
    while True:
        try:
            line = resp.readline()
        except http.client.IncompleteRead as e:
            if e.partial:
                chunks.append(e.partial)
            break
        if not line:
            break
        chunks.append(line)
    return b"".join(chunks).decode(errors="replace")


def _parse_sse_response(body: str) -> dict[str, Any]:
    completed: dict[str, Any] | None = None
    output: list[dict[str, Any]] = []
    text_parts: dict[str, list[str]] = {}

    for raw in body.splitlines():
        if not raw.startswith("data:"):
            continue
        data = raw[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        etype = event.get("type") or event.get("event")
        if etype == "response.completed":
            response = event.get("response") or event
            if isinstance(response.get("output"), list) and response["output"]:
                completed = response
            continue
        if etype == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict):
                output.append(item)
            continue
        if etype == "response.output_text.delta":
            idx = str(event.get("output_index", 0))
            text_parts.setdefault(idx, []).append(event.get("delta") or "")

    if completed and isinstance(completed.get("output"), list):
        return completed
    if output:
        return {"output": output}
    text = "".join(part for parts in text_parts.values() for part in parts)
    return {"output": [_response_message("assistant", text)]}


def _codex_response_to_chat_message(response: dict[str, Any]) -> Any:
    content_parts: list[str] = []
    tool_calls: list[Any] = []
    for item in response.get("output") or []:
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and "text" in part:
                    content_parts.append(str(part["text"]))
        elif item.get("type") == "function_call":
            call_id = item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex}"
            tool_calls.append(SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(
                    name=item.get("name") or "",
                    arguments=item.get("arguments") or "{}",
                ),
            ))
    return SimpleNamespace(
        content="\n".join(part for part in content_parts if part) or None,
        tool_calls=tool_calls or None,
    )


def login_chatgpt(token_path: Path | None = None, manual: bool = False) -> OAuthTokens:
    token_path = token_path or default_token_path()
    verifier = _urlsafe_token(64)
    challenge = _pkce_challenge(verifier)
    state = _urlsafe_token(32)

    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "originator": ORIGINATOR,
    }
    url = f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    print("Open this URL to sign in with ChatGPT:")
    print(url)

    callback_queue: queue.Queue[dict[str, str]] = queue.Queue(maxsize=1)
    servers = [] if manual else _start_callback_server(callback_queue)
    if servers:
        try:
            webbrowser.open(url)
        except Exception:
            pass
        pasted = input(
            "If the browser says it cannot connect to localhost, copy the "
            "full URL from the address bar and paste it here. Otherwise press "
            "Enter to wait for the localhost callback: "
        ).strip()
    else:
        pasted = input(
            "After sign-in, the browser may fail to open localhost. Copy the "
            "full URL from the address bar and paste it here, or paste only "
            "the authorization code: "
        ).strip()

    if pasted:
        callback = _parse_callback_input(pasted)
    elif servers:
        try:
            callback = callback_queue.get(timeout=300)
        except queue.Empty as e:
            raise AuthError("timed out waiting for OAuth callback") from e
    else:
        raise AuthError("authorization code is required")

    if callback.get("error"):
        raise AuthError(callback["error"])
    if callback.get("state") and callback["state"] != state:
        raise AuthError("OAuth state mismatch")
    code = callback.get("code")
    if not code:
        raise AuthError("OAuth callback did not include a code")

    tokens = _exchange_code(code, verifier)
    _write_tokens(token_path, tokens)
    return tokens


def ensure_valid_tokens(token_path: Path | None = None) -> OAuthTokens:
    token_path = token_path or default_token_path()
    tokens = OAuthTokens.from_file(token_path)
    if tokens.expires > int(time.time()) + TOKEN_SKEW_SECONDS:
        return tokens
    refreshed = _refresh_tokens(tokens.refresh)
    _write_tokens(token_path, refreshed)
    return refreshed


def describe_auth(auth: str = "auto", token_path: Path | None = None) -> str:
    token_path = token_path or default_token_path()
    if auth in {"auto", "api-key"} and os.environ.get("OPENAI_API_KEY"):
        if auth == "auto" and token_path.exists():
            return f"api-key (OPENAI_API_KEY; OAuth token also exists at {token_path})"
        return "api-key"
    if auth in {"auto", "chatgpt"} and token_path.exists():
        try:
            tokens = ensure_valid_tokens(token_path)
            account = f" account={tokens.accountId}" if tokens.accountId else ""
            return (
                f"chatgpt-oauth codex-backend{account} "
                f"token_file={token_path}"
            )
        except Exception as e:
            return f"chatgpt-oauth invalid ({e}) token_file={token_path}"
    return "none"


def _start_callback_server(callback_queue: queue.Queue[dict[str, str]]) -> list[http.server.HTTPServer]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/auth/callback":
                self.send_response(404)
                self.end_headers()
                return
            data = {
                k: v[-1]
                for k, v in urllib.parse.parse_qs(parsed.query).items()
            }
            try:
                callback_queue.put_nowait(data)
            except queue.Full:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Authentication successful. Return to your terminal.")

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    class IPv6HTTPServer(http.server.HTTPServer):
        address_family = socket.AF_INET6

    servers: list[http.server.HTTPServer] = []
    for server_cls, address in (
        (http.server.HTTPServer, ("127.0.0.1", 1455)),
        (IPv6HTTPServer, ("::1", 1455)),
    ):
        try:
            servers.append(server_cls(address, Handler))
        except OSError:
            pass

    def run(server: http.server.HTTPServer) -> None:
        server.timeout = 300
        while callback_queue.empty():
            server.handle_request()

    for server in servers:
        threading.Thread(target=run, args=(server,), daemon=True).start()
    return servers


def _exchange_code(code: str, verifier: str) -> OAuthTokens:
    payload = {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    return _token_request(payload)


def _refresh_tokens(refresh_token: str) -> OAuthTokens:
    payload = {
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": refresh_token,
    }
    return _token_request(payload)


def _token_request(payload: dict[str, str]) -> OAuthTokens:
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise AuthError(f"OAuth token exchange failed: HTTP {e.code} {body}") from e
    except urllib.error.URLError as e:
        raise AuthError(f"OAuth token exchange failed: {e}") from e

    access = raw.get("access_token")
    refresh = raw.get("refresh_token") or payload.get("refresh_token")
    if not access or not refresh:
        raise AuthError(f"OAuth token response missing tokens: {raw}")
    expires_in = int(raw.get("expires_in") or 3600)
    return OAuthTokens(
        access=access,
        refresh=refresh,
        expires=int(time.time()) + expires_in,
        accountId=_extract_account_id(access),
    )


def _write_tokens(path: Path, tokens: OAuthTokens) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tokens.to_json() + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _parse_callback_input(value: str) -> dict[str, str]:
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        return {
            k: v[-1]
            for k, v in urllib.parse.parse_qs(parsed.query).items()
        }
    return {"code": value}


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return _b64url(digest)


def _urlsafe_token(nbytes: int) -> str:
    return _b64url(secrets.token_bytes(nbytes))


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _extract_account_id(access_token: str) -> str | None:
    parts = access_token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except Exception:
        return None
    for key in ("https://api.openai.com/auth", "oai", "openai"):
        obj = claims.get(key)
        if isinstance(obj, dict):
            account = obj.get("account_id") or obj.get("accountId")
            if account:
                return str(account)
    for key in ("account_id", "accountId", "sub"):
        if claims.get(key):
            return str(claims[key])
    return None
