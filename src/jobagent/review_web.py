"""Owner-only loopback site for job tracking and blind Practice."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
from functools import partial
import hmac
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
from socketserver import TCPServer
import tempfile
from threading import Event, Thread

from jobagent import tracking, today as today_page
from jobagent.db import initialize_db, stage_lock
from jobagent.pipeline import review_desk
from jobagent.pipeline.filters import load_filter_policy


DEFAULT_PORT = 8791
DEMO_PORT = 8793
RETRY_SECONDS = 60
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Access:
    port: int
    token: str = field(repr=False)
    interface: str = "discord"

    def address(self):
        # The URL fragment never travels in the HTTP request or a referrer.
        return f"http://127.0.0.1:{self.port}/#{self.token}"


def _file(db):
    return db.with_suffix(".review-web.json")


def _port(number):
    if type(number) is not int or not 1024 <= number <= 65535:
        raise ValueError("Choose a site port from 1024 through 65535.")
    return number


def _parse(data):
    if (not isinstance(data, dict) or not isinstance(data.get("token"), str)
            or not re.fullmatch("[a-zA-Z0-9_-]{43}", data["token"])
            or data.get("interface", "web") not in ("web", "discord")):
        raise ValueError("Invalid local site settings.")
    # Only owners who selected web practice had an access file before the shared site.
    return Access(_port(data.get("port")), data["token"], data.get("interface", "web"))


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except RecursionError:
        raise ValueError("Invalid local site settings.") from None


def access(db):
    return _parse(_read(_file(db)))


def ensure_access(db, interface=None, port=None):
    """Serialize first use by the service and terminal. Never rotate a saved key."""
    path = _file(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    with stage_lock(db, "site"):
        try:
            data = _read(path)
        except FileNotFoundError:
            data = {}
            current = Access(DEFAULT_PORT, secrets.token_urlsafe(32))
        else:
            current = _parse(data)
        saved = dict(port=current.port if port is None else port, token=current.token,
                     interface=current.interface if interface is None else interface)
        grant = _parse(saved)
        if data != saved or path.stat().st_mode & 0o777 != 0o600:
            with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
                temporary = Path(f.name)
                try:
                    os.fchmod(f.fileno(), 0o600)
                    json.dump(saved, f)
                    f.flush()
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
        return grant


def configure(db, interface, port=None):
    grant = ensure_access(db, interface, port)
    print(f"{interface.capitalize()} practice selected. Restart jobagent.service if you changed the interface or port.")
    if interface == "web":
        print("Open this private link in your browser. Keep it out of chat and screenshots.")
        print(grant.address())


_ART_LAYERS = ("smoke", "fire", "occ", "skin", "hair", "light", "flame", "bloom", "blush", "line")
_MAX_ART_BYTES = 4 * 1024 * 1024


def _webp(data):
    """Check the RIFF container and a still WebP image frame before serving a mask."""
    if (data[:4] != b"RIFF" or data[8:12] != b"WEBP"
            or int.from_bytes(data[4:8], "little") != len(data) - 8):
        return False
    offset = 12
    frame = canvas = None
    while offset + 8 <= len(data):
        kind = data[offset:offset+4]
        size = int.from_bytes(data[offset+4:offset+8], "little")
        start = offset + 8
        end = start + size
        if end > len(data) or (offset == 12 and kind not in (b"VP8 ", b"VP8L", b"VP8X")):
            return False
        if kind == b"VP8X":
            if (offset != 12 or size != 10 or data[start] & 0xc3
                    or any(data[start+1:start+4])):
                return False
            canvas = (1 + int.from_bytes(data[start+4:start+7], "little"),
                      1 + int.from_bytes(data[start+7:end], "little"))
        elif kind == b"VP8L":
            if frame or size < 8 or data[start] != 0x2f or data[start+4] & 0xe0:
                return False
            bits = int.from_bytes(data[start+1:start+5], "little")
            frame = (1 + (bits & 0x3fff), 1 + ((bits >> 14) & 0x3fff))
        elif kind == b"VP8 ":
            # A visible key frame with a header partition inside the chunk.
            tag = int.from_bytes(data[start:start+3], "little")
            if (frame or tag & 0x19 != 0x10 or not 0 < tag >> 5 < size - 10
                    or data[start+3:start+6] != b"\x9d\x01\x2a"):
                return False
            frame = (int.from_bytes(data[start+6:start+8], "little") & 0x3fff,
                     int.from_bytes(data[start+8:start+10], "little") & 0x3fff)
        elif not canvas or kind not in (b"ALPH", b"ICCP", b"EXIF", b"XMP "):
            return False
        offset = end + size % 2
    return (offset == len(data) and frame is not None and min(frame) > 0
            and (canvas is None or frame == canvas))


def _artwork(folder):
    """Load one complete set at startup. Never resolve a browser-supplied filename."""
    images = {}
    try:
        for name in _ART_LAYERS:
            path = folder / (name + ".webp")
            if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_ART_BYTES:
                return {}
            with path.open("rb") as source:
                data = source.read(_MAX_ART_BYTES + 1)
            if len(data) > _MAX_ART_BYTES or not _webp(data):
                return {}
            images["/art/" + path.name] = data, "image/webp"
    except OSError:
        return {}
    return images


def _assets(demo, art_dir=None):
    # Load only fixed files, once. No request path ever goes to the filesystem.
    root = files("jobagent").joinpath("site")
    shell = root.joinpath("site.html").read_text(encoding="utf-8")
    assets = _artwork(art_dir) if art_dir is not None else {}
    if assets:
        layers = [f'<div class="art a-{name}"></div>' for name in _ART_LAYERS]
        scene = ('<div class="scene" aria-hidden="true">' + "".join(layers[:2])
                 + '<div class="lion">' + "".join(layers[2:]) + '</div></div>')
        assets["/art.css"] = root.joinpath("art.css").read_bytes(), "text/css"
        shell = shell.replace("{{art_style}}", '<link rel="stylesheet" href="/art.css">')
    else:
        scene = ""
        shell = shell.replace("{{art_style}}", "")
    shell = shell.replace("{{scene}}", scene)
    for subset in ("latin", "latin-ext"):
        name = f"alegreya-{subset}-wght-normal.woff2"
        assets["/fonts/" + name] = root.joinpath("fonts", name).read_bytes(), "font/woff2"
    pages = [("/", "today", "Today"), ("/practice", "practice", "Practice")]
    pages.extend(("/" + title.lower(), "tracking", title) for title in ("Applied", "People", "Archive", "Outcomes"))
    for route, page, title in pages:
        body = root.joinpath(page + ".html").read_text(encoding="utf-8")
        names = ("today", "tracking") if page == "tracking" else (page,)
        if page != "practice":
            body += root.joinpath("editor.html").read_text(encoding="utf-8")
        assets_html = "".join(f'<link rel="stylesheet" href="/{name}.css">' for name in names)
        assets_html += "".join(f'<script defer src="/{name}.js"></script>' for name in ("site", *names))
        html = (shell.replace("{{page}}", "tracker" if page == "tracking" else page).replace("{{title}}", title)
                .replace("{{demo}}", "" if demo else "hidden").replace("{{content}}", body)
                .replace("{{resources}}", assets_html))
        assets[route] = html.encode(), "text/html"
    for name in ("site", "today", "tracking", "practice"):
        for ext, kind in ((".css", "text/css"), (".js", "text/javascript")):
            assets["/" + name + ext] = root.joinpath(name + ext).read_bytes(), kind
    return assets


def _proof(token, challenge):
    # A busy port may belong to another program. Never send the bearer key to probe it.
    return hmac.digest(token.encode(), ("jobagent-site/" + challenge).encode(), "sha256").hex()


class _Handler(BaseHTTPRequestHandler):
    server_version = "JobAgent"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        # Never put job content, identifiers or access links in the service log.
        pass

    def send_error(self, code, *args, **kwargs):
        self._send(code, {})

    def _send(self, status, body, kind="application/json", *, proof=None):
        if kind == "application/json":
            body = json.dumps(body).encode("utf-8")
        self.send_response(status)
        if status == 302:
            # A Location without a fragment inherits the private first-visit fragment.
            self.send_header("Location", "/applied")
        self.send_header("Content-Type", kind if kind in ("image/webp", "font/woff2") else kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
                         "script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src 'self' data:")
        if proof:
            self.send_header("JobAgent-Proof", proof)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _local(self, *, require_origin=False):
        host = f"127.0.0.1:{self.server.server_port}"
        origins = self.headers.get_all("Origin")
        return (self.headers.get_all("Host") == [host]
                and (origins == ["http://" + host] or (not require_origin and origins is None)))

    def do_HEAD(self):
        challenge = self.headers.get("JobAgent-Challenge", "")
        if not self._local() or self.path != "/" or not re.fullmatch("[0-9a-f]{32}", challenge):
            return self._send(404, {})
        self._send(200, {}, proof=_proof(self.server.token, challenge))

    def do_GET(self):
        if self.path == "/board" and self._local():
            return self._send(302, {})
        path = self.path
        if re.fullmatch(r"/(?:applied|archive)\?job=[1-9][0-9]{0,18}", path):
            path = path.partition("?")[0]
        if not self._local() or path not in self.server.assets:
            return self._send(404, {})
        self._send(200, *self.server.assets[path])

    def do_POST(self):
        if self.path not in self.server.actions:
            return self._send(404, {})
        expected = "Bearer " + self.server.token
        if (not self._local(require_origin=True)
                or len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"
                or len(self.headers.get_all("Authorization", [])) != 1
                or not secrets.compare_digest(self.headers["Authorization"].encode(), expected.encode())):
            return self._send(403, {"error": "Open the private site link from WSL."})
        length = self.headers.get("Content-Length", "")
        if (not re.fullmatch(r"[0-9]{1,5}", length) or not 1 <= int(length) <= 16384
                or self.headers.get_all("Content-Length") != [length] or "Transfer-Encoding" in self.headers):
            return self._send(400, {"error": "Invalid request length."})
        try:
            request = json.loads(self.rfile.read(int(length)))
            respond, settings = self.server.actions[self.path]
            result = respond(self.server.db, settings, request)
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            return self._send(400, {"error": "Invalid request."})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            return self._send(503, {"error": "Local data is unavailable. Retry or refresh to confirm the last save."})
        except Exception as exc:
            _LOG.warning("Site request failed (%s).", type(exc).__name__)
            return self._send(500, {"error": "Request unavailable. Refresh to check the saved state."})
        self._send(200, result)


class SiteServer(ThreadingHTTPServer):
    # Finish active saves before a terminal session removes its temporary database.
    daemon_threads = False

    def __init__(self, db, config, grant, *, demo=False, art_dir=None):
        self.db, self.token = db, grant.token
        if demo:
            from jobagent.demo import today, tracker, practice
        else:
            today, tracker, practice = today_page.respond, tracking.respond, review_desk.respond
        super().__init__(("127.0.0.1", grant.port), _Handler)
        try:
            policy = load_filter_policy(config)
            resume = Path(db).with_name("master_resume.yaml")
            today = partial(today, resume_path=resume)
            tracker = partial(tracker, resume_path=resume)
            self.actions = {"/api/today": (today, policy), "/api/tracker": (tracker, policy),
                            "/api/practice": (practice, config)}
            self.assets = _assets(demo, Path(art_dir) if art_dir is not None else Path(db).parent / "site-art")
        except BaseException:
            self.server_close()
            raise

    def server_bind(self):
        # HTTPServer would also do a reverse DNS lookup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):
        _LOG.warning("Local site connection interrupted.")


def _host(db, config, stop):
    warned = False
    while True:
        grant = None
        try:
            grant = ensure_access(db)
            with SiteServer(db, config, grant) as server:
                server.timeout = 0.25
                while not stop.is_set():
                    server.handle_request()
                return
        except Exception as error:
            if not warned:
                if grant and isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
                    _LOG.warning("Local site unavailable. Port %d is busy. Retrying every minute.", grant.port)
                else:
                    _LOG.warning("Local site unavailable (%s). Check site settings. Retrying every minute.",
                                 type(error).__name__)
                warned = True
        if stop.wait(RETRY_SECONDS):
            return


@contextmanager
def service_site(db, config, *, once):
    """Read practice preferences independently of starting or retrying the listener."""
    try:
        web_practice = access(db).interface == "web"
    except FileNotFoundError:
        web_practice = False
    except (OSError, ValueError):
        # Preserve the old suppression of Discord practice for an unreadable file.
        web_practice = True
    if once:
        yield web_practice
        return
    stop = Event()
    try:
        thread = Thread(target=_host, args=(db, config, stop), name="jobagent-site", daemon=True)
        thread.start()
    except (OSError, RuntimeError):
        _LOG.warning("Local site unavailable. Could not start the listener thread.")
        thread = None
    try:
        yield web_practice
    finally:
        stop.set()
        if thread:
            thread.join()


def _running(grant):
    challenge = secrets.token_hex(16)
    http = HTTPConnection("127.0.0.1", grant.port, timeout=1)
    try:
        http.request("HEAD", "/", headers={"JobAgent-Challenge": challenge})
        reply = http.getresponse()
        return reply.status == 200 and secrets.compare_digest(
            reply.getheader("JobAgent-Proof", "").encode(), _proof(grant.token, challenge).encode())
    except (OSError, HTTPException):
        return False
    finally:
        http.close()


def foreground(db, config, grant, *, demo=False):
    try:
        server = SiteServer(db, config, grant, demo=demo)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        if not demo and _running(grant):
            print(grant.address())
            return
        raise ValueError(f"Port {grant.port} is in use by another program.") from None
    with server:
        if not demo:
            initialize_db(db)
        print("Demo" if demo else "Private site", "· Press Ctrl+C to stop.")
        print(grant.address(), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
