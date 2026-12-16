"""Next Play public-client OAuth. Only the user's WSL installation handles consent and tokens."""

import base64
import json
import os
import secrets
import tempfile
import time
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from jobagent.db import stage_lock
from jobagent.sources.common import USER_AGENT, BoardFetchError

ORIGIN = "https://nextplay.so"
RESOURCE = ORIGIN + "/mcp"
SCOPE = "nextplay:read"
LOGIN = "Connect an eligible employee profile with jobagent nextplay login."
RESTRICTED = "Next Play has restricted connector access. Check eligibility before reconnecting."


def credentials(db: Path) -> Path:
    return db.with_name("nextplay.oauth.json")


def client():
    # Only the fixed Next Play HTTPS endpoints use this client. Honor the system HTTPS proxy.
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=False)


def _json(response):
    try:
        result = response.json() if response.is_success else None
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise BoardFetchError(f"Next Play authorization failed (HTTP {response.status_code}). {LOGIN}")
    return result


def discover(http):
    # Check the documented issuer and endpoints before sending registration or token requests.
    info = _json(http.get(ORIGIN + "/.well-known/oauth-protected-resource/mcp"))
    meta = _json(http.get(ORIGIN + "/.well-known/oauth-authorization-server"))
    if (
        info.get("resource") != RESOURCE
        or ORIGIN not in info.get("authorization_servers", [])
        or meta.get("issuer") != ORIGIN
        or SCOPE not in meta.get("scopes_supported", [])
        or "S256" not in meta.get("code_challenge_methods_supported", [])
        or meta.get("registration_endpoint") != ORIGIN + "/oauth/register"
        or meta.get("authorization_endpoint") != ORIGIN + "/oauth/authorize"
        or meta.get("token_endpoint") != ORIGIN + "/oauth/token"
    ):
        raise BoardFetchError("Unexpected Next Play authorization metadata. Connection stopped.")


def _save(path, state):
    # Same directory for atomic replacement, including when refresh tokens rotate.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        try:
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def _load(db):
    path = credentials(db)
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise BoardFetchError("Next Play credentials must be a private file (chmod 600).")
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("blocked") in ("employee_required", "connector_not_enabled"):
            raise BoardFetchError(LOGIN if state["blocked"] == "employee_required" else RESTRICTED)
        if (
            isinstance(state, dict)
            and state.get("scope") == SCOPE
            and isinstance(state.get("expires_at"), (float, int))
            and all(isinstance(state.get(k), str) and state[k] for k in ("client_id", "access_token"))
        ):
            return state
    except (OSError, ValueError):
        pass
    raise BoardFetchError(LOGIN)


def suspend(db, token, reason):
    """Stop scheduled retries on explicit access restrictions until the owner reconnects."""
    with stage_lock(db, "nextplay_auth"):
        state = _load(db)
        if state["access_token"] == token:
            _save(credentials(db), {**state, "blocked": reason})
    raise BoardFetchError(LOGIN if reason == "employee_required" else RESTRICTED)


def _exchange(db, http, client_id, grant):
    response = http.post(ORIGIN + "/oauth/token", data={**grant, "client_id": client_id, "resource": RESOURCE})
    data = _json(response)
    token = data.get("access_token")
    refresh = data.get("refresh_token", grant.get("refresh_token"))
    if str(data.get("scope", SCOPE)).split() != [SCOPE]:
        raise BoardFetchError("Next Play returned extra or missing access. Approve read access only.")
    if (
        not isinstance(token, str)
        or not token
        or not token.isascii()
        or not token.isprintable()
        or str(data.get("token_type", "")).lower() != "bearer"
        or (refresh is not None and not isinstance(refresh, str))
    ):
        raise BoardFetchError("Invalid Next Play token response.")
    ttl = data.get("expires_in")
    if ttl is not None and (type(ttl) is not int or ttl <= 0):
        raise BoardFetchError("Invalid Next Play token lifetime.")
    state = {
        "client_id": client_id,
        "access_token": token,
        "refresh_token": refresh,
        "scope": SCOPE,
        "expires_at": time.time() + ttl if ttl else 0,
    }
    _save(credentials(db), state)
    return token


def access_token(db, http, *, expired=None):
    with stage_lock(db, "nextplay_auth"):
        state = _load(db)
        if expired != state["access_token"] and (
            not state["expires_at"] or state["expires_at"] > time.time() + 60
        ):
            return state["access_token"]
        if not state.get("refresh_token"):
            raise BoardFetchError(LOGIN)
        return _exchange(
            db, http, state["client_id"], {"grant_type": "refresh_token", "refresh_token": state["refresh_token"]}
        )


class _Callback(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass  # Never log the temporary code or state.

    def do_GET(self):
        try:
            path = urlsplit(self.path)
        except ValueError:
            self.send_error(400, "Malformed callback")
            return
        params = parse_qs(path.query)
        valid = (
            self.headers.get("Host") == self.server.host
            and path.path == "/callback"
            and params.get("state") == [self.server.expected]
        )
        if not valid:
            self.send_error(400, "Unexpected callback")
            return
        codes = params.get("code", [])
        self.server.code = codes[0] if len(codes) == 1 and "error" not in params else ""
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Return to the Job Agent terminal to check the connection. You can close this tab.")


def login(db, http):
    discover(http)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
    with HTTPServer(("127.0.0.1", 0), _Callback) as server:
        server.host = f"127.0.0.1:{server.server_port}"
        server.expected = secrets.token_urlsafe(32)
        server.code = None
        redirect = f"http://{server.host}/callback"
        registration = _json(
            http.post(
                ORIGIN + "/oauth/register",
                json={
                    "client_name": "Job Agent (local read-only search)",
                    "redirect_uris": [redirect],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                    "scope": SCOPE,
                },
            )
        )
        client_id = registration.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise BoardFetchError("Next Play did not register a local OAuth client.")
        query = urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "scope": SCOPE,
                "resource": RESOURCE,
                "redirect_uri": redirect,
                "state": server.expected,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        print("Open this URL on this computer. Leave only read access selected. Keep this terminal open.")
        print(ORIGIN + "/oauth/authorize?" + query, flush=True)
        deadline = time.monotonic() + 300
        server.timeout = 1
        while server.code is None and time.monotonic() < deadline:
            server.handle_request()
        if not server.code:
            raise BoardFetchError("Next Play sign-in was denied or timed out. No new credentials saved.")
    db.parent.mkdir(parents=True, exist_ok=True)
    with stage_lock(db, "nextplay_auth"):
        _exchange(
            db,
            http,
            client_id,
            {
                "grant_type": "authorization_code",
                "code": server.code,
                "redirect_uri": redirect,
                "code_verifier": verifier,
            },
        )
    print("Next Play authorized for read-only discovery. Run jobagent fetch --source nextplay to test search.")


def manage(db, action):
    try:
        if action == "login":
            with client() as http:
                login(db, http)
        elif action == "logout":
            if db.parent.is_dir():
                with stage_lock(db, "nextplay_auth"):
                    credentials(db).unlink(missing_ok=True)
            print("Local access removed. Revoke the grant at https://nextplay.so/settings/connections")
        else:
            state = _load(db)
            if state["expires_at"] and state["expires_at"] <= time.time() and not state.get("refresh_token"):
                raise BoardFetchError(LOGIN)
            refresh = "automatic refresh available" if state.get("refresh_token") else "sign in again at expiry"
            print(f"Next Play · local read-only grant · {refresh}. Use fetch --source nextplay for a live check.")
    except BoardFetchError as exc:
        print(exc)
        return 1
    except (httpx.HTTPError, OSError, ValueError):
        print("Next Play authorization failed. Check the network and local file permissions.")
        return 1
    return 0
