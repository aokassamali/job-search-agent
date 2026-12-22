"""Local browser interface for one owner's SQLite review queue."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
from threading import Thread

from jobagent.pipeline.review_desk import respond


DEFAULT_PORT = 8791
_ASSETS = {"/": ("index.html", "text/html"), "/desk.css": ("desk.css", "text/css"),
           "/desk.js": ("desk.js", "text/javascript")}


@dataclass(frozen=True)
class Access:
    port: int
    token: str = field(repr=False)

    def address(self):
        # The URL fragment never travels in the HTTP request or a referrer.
        return f"http://127.0.0.1:{self.port}/#{self.token}"


def _file(db):
    return db.with_suffix(".review-web.json")


def _port(number):
    if type(number) is not int or not 1024 <= number <= 65535:
        raise ValueError("Choose a review port from 1024 through 65535.")
    return number


def access(db):
    data = json.loads(_file(db).read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("token"), str)
            or not re.fullmatch("[a-zA-Z0-9_-]{43}", data["token"])):
        raise ValueError("Invalid local review settings.")
    return Access(_port(data.get("port")), data["token"])


def configure(db, interface, port=None):
    path = _file(db)
    if interface == "discord":
        path.unlink(missing_ok=True)
        print("Discord practice selected. Restart jobagent.service to apply.")
        return
    current = access(db) if path.exists() else None
    if not current or port is not None and current.port != port:
        current = Access(_port(port if port is not None else DEFAULT_PORT), secrets.token_urlsafe(32))
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
            json.dump({"port": current.port, "token": current.token}, f)
        os.replace(f.name, path)
    print("Web practice selected. Restart jobagent.service if you changed the interface or port.")
    print("Open this private link in your browser. Keep it out of chat and screenshots.")
    print(current.address())


class _Handler(BaseHTTPRequestHandler):
    server_version = "JobAgent"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        # Never put job content, identifiers or access links in the service log.
        pass

    def _send(self, status, body, kind="application/json"):
        if kind == "application/json":
            body = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
                         "script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:")
        self.end_headers()
        self.wfile.write(body)

    def _local(self):
        return self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]

    def do_GET(self):
        if not self._local() or self.path not in _ASSETS:
            return self._send(404, {})
        name, kind = _ASSETS[self.path]
        self._send(200, self.server.assets[name], kind)

    def do_POST(self):
        expected = "Bearer " + self.server.token
        if (not self._local() or self.path != "/api"
                or self.headers.get_all("Origin") != ["http://" + self.headers["Host"]]
                or self.headers.get_content_type() != "application/json"
                or not secrets.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode())):
            return self._send(403, {"error": "Open the private review link from WSL."})
        length = self.headers.get("Content-Length", "")
        if (not re.fullmatch(r"[0-9]{1,5}", length) or not 1 <= int(length) <= 16384
                or self.headers.get_all("Content-Length") != [length] or "Transfer-Encoding" in self.headers):
            return self._send(400, {"error": "Invalid request length."})
        try:
            request = json.loads(self.rfile.read(int(length)))
            result = self.server.respond(self.server.db, self.server.config, request)
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            return self._send(400, {"error": "Invalid request."})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            return self._send(503, {"error": "Local data is unavailable. Retry or refresh to confirm the last save."})
        except Exception as exc:
            logging.getLogger(__name__).warning("Review request failed (%s).", type(exc).__name__)
            return self._send(500, {"error": "Review unavailable. Refresh to check the saved state."})
        self._send(200, result)


class DeskServer(ThreadingHTTPServer):
    def __init__(self, db, config, grant, *, outreach=False):
        self.db, self.config, self.token = db, config, grant.token
        self.respond = respond
        if outreach:
            from jobagent.outreach_board import respond as board
            self.respond = board
        root = files("jobagent").joinpath("outreach_desk" if outreach else "desk")
        self.assets = {name: root.joinpath(name).read_bytes() for name, _ in _ASSETS.values()}
        super().__init__(("127.0.0.1", grant.port), _Handler)

    def handle_error(self, request, client_address):
        logging.getLogger(__name__).warning("Local review connection interrupted.")


@contextmanager
def service_desk(db, config, *, once):
    """Optional UI failures must never interrupt daily search and delivery."""
    selected = _file(db).exists()
    server = None
    if selected and not once:
        try:
            server = DeskServer(db, config, access(db))
            thread = Thread(target=server.serve_forever, name="review-desk", daemon=True)
            thread.start()
        except (ValueError, OSError, RuntimeError) as error:
            if server:
                server.server_close()
                server = None
            logging.getLogger(__name__).warning(
                "Local review server unavailable (%s). Check the port and review settings.", type(error).__name__)
    try:
        yield selected
    finally:
        if server:
            server.shutdown()
            server.server_close()
            thread.join()


def foreground(db, config, port, *, outreach=False):
    temporary = Access(_port(port if port is not None else DEFAULT_PORT), secrets.token_urlsafe(32))
    with DeskServer(db, config, temporary, outreach=outreach) as server:
        print("Temporary private " + ("outreach" if outreach else "review") + " link. Press Ctrl+C to stop.", flush=True)
        print(temporary.address(), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
