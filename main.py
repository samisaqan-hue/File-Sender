"""image-drop - local AirDrop-style file transfer over your Wi-Fi.

Run:  .venv\\Scripts\\python main.py
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, Callable, Iterator, Literal
from urllib.parse import quote, urlsplit

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import net
import sounds
from config import Settings, load_settings
from db import ACTIVE_STATUSES, Store

PUBLIC_DIR = Path(__file__).resolve().parent / "public"
CHUNK = 1024 * 1024

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_BIDI_CHARS = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_WHITESPACE = re.compile(r"\s+")
_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")
_INLINE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "video/mp4",
    "video/webm",
    "video/ogg",
    "video/quicktime",
    "video/x-m4v",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "audio/aac",
    "audio/flac",
}

HTML_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
    "connect-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def page_version() -> str:
    """Changes whenever the web page does, so open tabs know to reload."""
    digest = hashlib.sha256()
    for name in ("index.html", "app.js", "styles.css"):
        digest.update((PUBLIC_DIR / name).read_bytes())
    return digest.hexdigest()[:12]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sanitize_name(raw: str | None, max_len: int = 40, fallback: str = "Device") -> str:
    text = _BIDI_CHARS.sub("", _CONTROL_CHARS.sub("", raw or "")).strip()
    text = _WHITESPACE.sub(" ", text)
    return text[:max_len] or fallback


def sanitize_filename(raw: str | None) -> str:
    base = (raw or "file").replace("\\", "/").split("/")[-1]
    base = _BIDI_CHARS.sub("", _CONTROL_CHARS.sub("", base)).strip().strip(".") or "file"
    return base[:180] or "file"


def safe_suffix(name: str) -> str:
    suffix = Path(name).suffix
    if len(suffix) > 11 or not _SUFFIX_RE.match(suffix):
        return ""
    return suffix.lower()


def normalize_mime(content_type: str | None, filename: str) -> str:
    raw = (content_type or "").split(";")[0].strip().lower()
    if not raw or not _MIME_RE.match(raw):
        guessed, _ = mimetypes.guess_type(filename)
        raw = guessed or "application/octet-stream"
    return raw[:160]


def can_inline(mime: str) -> bool:
    mime = mime.lower()
    return mime in _INLINE_TYPES or mime.startswith(("video/", "audio/"))


def content_disposition(name: str, inline: bool) -> str:
    kind = "inline" if inline else "attachment"
    fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "file"
    encoded = quote(name, safe="")
    return f'{kind}; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'


_ZIP_UNSAFE = re.compile(r'[<>:"|?*]')
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


def zip_entry_names(names: list[str]) -> list[str]:
    """Unique file names that can be extracted on Windows, macOS and phones."""
    taken: set[str] = set()
    result = []
    for name in names:
        name = _ZIP_UNSAFE.sub("_", name).rstrip(". ") or "file"
        if _WINDOWS_RESERVED.match(name):
            name = "_" + name
        stem, suffix = Path(name).stem, Path(name).suffix
        candidate, n = name, 2
        while candidate.lower() in taken:
            candidate = f"{stem} ({n}){suffix}"
            n += 1
        taken.add(candidate.lower())
        result.append(candidate)
    return result


class _ZipSink:
    """Write-only target that hands finished bytes to the response stream."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data = b"".join(self._parts)
        self._parts.clear()
        return data


def client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def is_online(device: dict[str, Any], now: float, window: float) -> bool:
    return now - float(device.get("last_seen") or 0) <= window


def public_device(device: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": device["id"],
        "name": device["name"],
        "is_host": bool(device.get("is_host")),
    }


class JoinBody(BaseModel):
    pin: str = ""
    name: str = ""


class HostJoinBody(BaseModel):
    token: str = ""


class RenameBody(BaseModel):
    name: str = ""


class ChimeBody(BaseModel):
    kind: Literal["join", "file"]


class BulkBody(BaseModel):
    action: Literal["accept", "decline", "saved"]
    ids: list[str] = Field(min_length=1, max_length=1000)


# ---------------------------------------------------------------------------
# Staging cleanup
# ---------------------------------------------------------------------------


class ActiveDownloads:
    """Ref-counted set of file ids with an active download stream.

    Ref-counting matters because several recipients can stream the same staged
    file; the guard must only disappear when the last stream ends.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def add(self, file_id: str) -> None:
        with self._lock:
            self._counts[file_id] = self._counts.get(file_id, 0) + 1

    def discard(self, file_id: str) -> None:
        with self._lock:
            count = self._counts.get(file_id, 0) - 1
            if count > 0:
                self._counts[file_id] = count
            else:
                self._counts.pop(file_id, None)

    def snapshot(self) -> set[str]:
        with self._lock:
            return set(self._counts)

    def __iter__(self):
        return iter(self.snapshot())

    def __contains__(self, file_id: object) -> bool:
        with self._lock:
            return file_id in self._counts


def safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def upload_fits(content_length: int, settings: Settings) -> bool:
    """Whether the disk can take an upload of this size.

    The server first spools the request body to the system temp folder and then
    copies it into staging, so both copies exist at once. When both folders are
    on the same drive the upload briefly needs twice its size.
    """
    try:
        temp_dir = tempfile.gettempdir()
        storage_free = shutil.disk_usage(settings.storage_dir).free
        temp_free = shutil.disk_usage(temp_dir).free
        same_drive = (
            Path(temp_dir).stat().st_dev == settings.storage_dir.stat().st_dev
        )
    except OSError:
        return True  # cannot tell; the write loop still enforces the reserve
    if same_drive:
        return content_length * 2 <= storage_free - settings.reserve_bytes
    return (
        content_length <= storage_free - settings.reserve_bytes
        and content_length <= temp_free - settings.reserve_bytes
    )


class TrackedStream(StreamingResponse):
    """Streaming response that always releases its active-download marker.

    A generator's ``finally`` never runs if the client disconnects before the
    first chunk, so the release has to live on the response itself.
    """

    def __init__(self, *args: Any, on_close: Callable[[], None], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()


def cleanup_storage(app: FastAPI, now: float, grace: float = 0.0) -> int:
    """Reconcile DB vs disk and delete staged files nobody needs anymore.

    ``grace`` protects freshly written files that are not referenced in the DB
    yet (in-progress uploads) from the periodic sweep.
    """
    store: Store = app.state.store
    settings: Settings = app.state.settings
    active = app.state.active_downloads.snapshot()

    for f in store.files_not_deleted():
        path = settings.storage_dir / f["stored_name"]
        if safe_is_file(path):
            continue
        store.fail_active_transfers_for_file(
            f["id"], now, "staged file is missing"
        )
        store.mark_file_deleted(f["id"], now)

    removed = 0
    for f in store.files_without_active_transfers():
        if f["id"] in active:
            continue
        path = settings.storage_dir / f["stored_name"]
        if safe_is_file(path):
            try:
                path.unlink()
            except OSError:
                continue
        store.mark_file_deleted(f["id"], now)
        removed += 1

    # Reverse direction: delete unreferenced files (crash leftovers, stale
    # partial uploads). The age check protects uploads currently in flight.
    try:
        referenced = store.stored_names()
        entries = list(settings.storage_dir.iterdir())
    except OSError:
        entries = []
        referenced = set()
    for path in entries:
        try:
            if not path.is_file() or path.name in referenced:
                continue
            if now - path.stat().st_mtime < grace:
                continue
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_once(app: FastAPI) -> dict[str, int]:
    now = time.time()
    active = app.state.active_downloads
    expired = app.state.store.expire_overdue(now, active)
    deleted = cleanup_storage(app, now, grace=app.state.settings.sweep_grace)
    return {"expired": expired, "deleted": deleted}


async def cleanup_loop(app: FastAPI) -> None:
    interval = app.state.settings.cleanup_interval
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(cleanup_once, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Maintenance must never kill the server.
            continue


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


def ensure_port_free(host: str, port: int) -> None:
    """Fail before any destructive startup work if the port is taken."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("" if host == "0.0.0.0" else host, port))
    except OSError as exc:
        raise RuntimeError(
            f"Port {port} is already in use. Stop the other copy of image-drop "
            f"(or set IMAGEDROP_PORT to a free port) and try again."
        ) from exc
    finally:
        probe.close()


def startup_banner(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    ip = app.state.advertised_host or "127.0.0.1"
    url = f"http://{ip}:{settings.port}"
    host_url = f"http://127.0.0.1:{settings.port}/?host={app.state.host_token}"
    lines = [
        "",
        "=" * 58,
        "  image-drop is running",
        "",
        f"  Room PIN : {app.state.pin}",
        f"  URL      : {url}",
        f"  Host page: {host_url}",
        "",
        "  Phones/PCs on this Wi-Fi: open the URL above and enter the PIN.",
        "  The host page opens the QR code + PIN for everyone to scan.",
        f"  The host link above is one-time use (regenerated on restart).",
        "",
        "  First run only: allow Python through Windows Firewall on",
        "  PRIVATE networks when prompted.",
        "=" * 58,
    ]
    print("\n".join(lines))
    try:
        print("  Scan to join:")
        net.print_ascii_qr(url)
    except Exception:
        pass
    sys.stdout.flush()


class _SecondServer(uvicorn.Server):
    """Leaves Ctrl+C handling to the main server."""

    def capture_signals(self):
        return nullcontext()


async def start_https(app: FastAPI) -> tuple[uvicorn.Server, asyncio.Task] | None:
    """Serve the same app over HTTPS too. The app works without it."""
    settings: Settings = app.state.settings
    if not settings.https_port:
        return None
    try:
        ensure_port_free(settings.host, settings.https_port)
        hosts = [h for h in (app.state.lan_ip, app.state.advertised_host) if h]
        cert, key = net.ensure_certificate(settings.cert_dir, hosts)
        server = _SecondServer(
            uvicorn.Config(
                app,
                host=settings.host,
                port=settings.https_port,
                ssl_certfile=str(cert),
                ssl_keyfile=str(key),
                lifespan="off",  # the main server already ran it
                log_level="warning",
                access_log=False,
                timeout_graceful_shutdown=3,
            )
        )

        async def serve() -> None:
            # A failed bind calls sys.exit(), which must not end the main server.
            with suppress(SystemExit):
                await server.serve()

        task = asyncio.create_task(serve())
        while not server.started and not task.done():
            await asyncio.sleep(0.02)
        if not server.started:
            raise RuntimeError("could not listen")
    except Exception as exc:
        print(f"  [image-drop] Saving to iPhone Photos is off: {exc}", file=sys.stderr)
        return None
    app.state.https_port = settings.https_port
    return server, task


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    store: Store = app.state.store
    task: asyncio.Task | None = None
    https: tuple[uvicorn.Server, asyncio.Task] | None = None
    app.state.https_port = None

    try:
        if settings.preflight_bind:
            ensure_port_free(settings.host, settings.port)

        settings.storage_dir.mkdir(parents=True, exist_ok=True)
        app.state.active_downloads = ActiveDownloads()
        app.state.join_failures = defaultdict(deque)
        app.state.join_lock = threading.Lock()

        app.state.pin = settings.pin_override or f"{secrets.randbelow(1_000_000):06d}"
        app.state.host_token = secrets.token_urlsafe(24)
        app.state.lan_ip = net.lan_ip()
        app.state.advertised_host = settings.advertised_host or app.state.lan_ip

        now = time.time()
        store.clear_tokens()
        store.expire_all_active(now)
        cleanup_storage(app, now, grace=0.0)

        if settings.banner:
            startup_banner(app)

        task = asyncio.create_task(cleanup_loop(app))
        https = await start_https(app)
        yield
    finally:
        if https is not None:
            https[0].should_exit = True
            with suppress(Exception):
                await https[1]
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        store.close()


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)

    app = FastAPI(
        title="image-drop",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = Store(settings.db_path)
    # Set by whoever runs the server; lets the host page stop it.
    app.state.request_stop = None
    app.state.page_version = page_version()

    # -- middleware -------------------------------------------------------

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.received_at = time.time()
        origin = request.headers.get("origin")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin:
            host = request.headers.get("host", "")
            try:
                origin_netloc = urlsplit(origin).netloc
            except ValueError:
                origin_netloc = ""
            if origin_netloc and host and origin_netloc != host:
                return JSONResponse(
                    {"detail": "Cross-origin request blocked"}, status_code=403
                )

        # Authenticate uploads *before* FastAPI buffers the multipart body,
        # so an unauthenticated device cannot fill the temp disk.
        if request.url.path == "/api/send" and request.method == "POST":
            token = request.cookies.get(settings.cookie_name)
            device = (
                app.state.store.get_device_by_token_hash(hash_token(token))
                if token
                else None
            )
            if device is None:
                return JSONResponse(
                    {"detail": "Join the room first"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
            content_length = request.headers.get("content-length")
            if content_length and content_length.isdigit():
                if not upload_fits(int(content_length), settings):
                    return JSONResponse(
                        {"detail": "Not enough free disk space"},
                        status_code=507,
                        headers={"Cache-Control": "no-store"},
                    )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", HTML_CSP)
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/static/"):
            # Revalidate every load so an updated app.js is never stale.
            response.headers.setdefault("Cache-Control", "no-cache")
        elif request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # -- auth -------------------------------------------------------------

    def require_device(request: Request) -> dict[str, Any]:
        store: Store = request.app.state.store
        settings: Settings = request.app.state.settings
        token = request.cookies.get(settings.cookie_name)
        if not token:
            raise HTTPException(status_code=401, detail="Join the room first")
        device = store.get_device_by_token_hash(hash_token(token))
        if not device:
            raise HTTPException(status_code=401, detail="Session expired")
        now = time.time()
        if now - float(device["last_seen"] or 0) > 2:
            store.touch_device(device["id"], now)
        return device

    # -- pages ------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        page = (PUBLIC_DIR / "index.html").read_text(encoding="utf-8")
        return Response(
            page.replace("{{version}}", request.app.state.page_version),
            media_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    app.mount("/static", StaticFiles(directory=PUBLIC_DIR), name="static")

    # -- joining ----------------------------------------------------------

    @app.post("/api/join")
    def join(request: Request, body: JoinBody) -> JSONResponse:
        state = request.app.state
        settings: Settings = state.settings
        store: Store = state.store

        ip = client_ip(request)
        now = time.time()
        with state.join_lock:
            attempts: deque[float] = state.join_failures[ip]
            while attempts and now - attempts[0] > settings.join_window:
                attempts.popleft()
            if len(attempts) >= settings.join_attempts:
                retry_after = int(settings.join_window - (now - attempts[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail="Too many PIN attempts. Wait a bit and try again.",
                    headers={"Retry-After": str(max(1, retry_after))},
                )
            pin_ok = hmac.compare_digest(
                (body.pin or "").encode("utf-8"), state.pin.encode("utf-8")
            )
            if not pin_ok:
                attempts.append(now)
            else:
                attempts.clear()
        # Keep the failure map from growing without bound.
        with state.join_lock:
            if len(state.join_failures) > 512:
                for key in [
                    key
                    for key, queue in state.join_failures.items()
                    if not queue or now - queue[-1] > settings.join_window
                ]:
                    state.join_failures.pop(key, None)

        if not pin_ok:
            raise HTTPException(status_code=401, detail="Wrong PIN")

        name = sanitize_name(body.name, settings.max_name_length, "Device")
        token = secrets.token_urlsafe(32)

        # Reuse the existing identity when this browser already holds a valid
        # session, so retries do not leave ghost devices behind.
        prior_token = request.cookies.get(settings.cookie_name)
        prior = (
            store.get_device_by_token_hash(hash_token(prior_token))
            if prior_token
            else None
        )
        if prior and not prior.get("is_host"):
            store.update_device_session(
                prior["id"], name, hash_token(token), now
            )
            device = store.get_device(prior["id"])
        else:
            device = store.create_device(
                uuid.uuid4().hex, name, hash_token(token), False, now
            )
        response = JSONResponse({"me": public_device(device)})
        response.set_cookie(
            settings.cookie_name,
            token,
            max_age=settings.cookie_max_age,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/api/join-host")
    def join_host(request: Request, body: HostJoinBody) -> JSONResponse:
        state = request.app.state
        store: Store = state.store
        if not hmac.compare_digest(
            (body.token or "").encode("utf-8"), state.host_token.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="Host link expired")
        now = time.time()
        token = secrets.token_urlsafe(32)
        default_name = f"{socket.gethostname()} (this PC)"
        existing = store.get_host_device()
        if existing:
            store.update_host_token(
                existing["id"], existing["name"], hash_token(token), now
            )
            device = store.get_device(existing["id"])
        else:
            device = store.create_device(
                uuid.uuid4().hex, default_name, hash_token(token), True, now
            )
        # The console link is single-use.
        state.host_token = secrets.token_urlsafe(24)
        response = JSONResponse({"me": public_device(device)})
        response.set_cookie(
            state.settings.cookie_name,
            token,
            max_age=state.settings.cookie_max_age,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    # -- state ------------------------------------------------------------

    @app.get("/api/state")
    def state(request: Request, device: dict = Depends(require_device)) -> dict:
        app_state = request.app.state
        settings: Settings = app_state.settings
        store: Store = app_state.store
        now = time.time()
        store.touch_device(device["id"], now)

        devices = []
        for d in store.list_devices():
            devices.append(
                {
                    "id": d["id"],
                    "name": d["name"],
                    "is_host": bool(d["is_host"]),
                    "is_self": d["id"] == device["id"],
                    "online": is_online(d, now, settings.online_window),
                }
            )

        def transfer_item(t: dict[str, Any]) -> dict[str, Any]:
            direction = "in" if t["recipient_id"] == device["id"] else "out"
            peer_name = (
                t["sender_name"] if direction == "in" else t["recipient_name"]
            )
            return {
                "id": t["id"],
                "batch_id": t["batch_id"],
                "direction": direction,
                "status": t["status"],
                "message": t["message"] or "",
                "error": t["error"],
                "created_at": t["created_at"],
                "accepted_at": t["accepted_at"],
                "resolved_at": t["resolved_at"],
                "expires_at": t["expires_at"],
                "peer": {
                    "id": t["sender_id"] if direction == "in" else t["recipient_id"],
                    "name": peer_name,
                },
                "file": {
                    "name": t["original_name"],
                    "size": t["size"],
                    "mime": t["mime"],
                },
            }

        incoming: list[dict[str, Any]] = []
        outgoing: list[dict[str, Any]] = []
        for t in store.list_active_transfers_for_device(device["id"]):
            item = transfer_item(t)
            if item["direction"] == "in":
                incoming.append(item)
            else:
                outgoing.append(item)
        history = [
            transfer_item(t)
            for t in store.list_history_transfers_for_device(device["id"], 60)
        ]

        payload: dict[str, Any] = {
            "me": public_device(device),
            "devices": devices,
            "incoming": incoming,
            "outgoing": outgoing,
            "history": history,
            "server_now": now,
            "transfer_timeout": settings.transfer_timeout,
            "https_port": app_state.https_port,
            "version": app_state.page_version,
        }
        if device.get("is_host"):
            payload["room"] = {
                "pin": app_state.pin,
                "url": f"http://{app_state.advertised_host or '127.0.0.1'}:{settings.port}",
                "qr": "/api/qr",
                "can_stop": app_state.request_stop is not None,
                "can_chime": sounds.available,
            }
        return payload

    # -- rename -----------------------------------------------------------

    @app.post("/api/device/rename")
    def rename(
        request: Request,
        body: RenameBody,
        device: dict = Depends(require_device),
    ) -> dict:
        settings: Settings = request.app.state.settings
        name = sanitize_name(body.name, settings.max_name_length, "")
        if not name:
            raise HTTPException(status_code=400, detail="Name cannot be empty")
        request.app.state.store.rename_device(device["id"], name)
        return {"name": name}

    # -- sending ----------------------------------------------------------

    @app.post("/api/send")
    def send(
        request: Request,
        recipients: str = Form(...),
        message: str = Form(""),
        files: list[UploadFile] = File(...),
        device: dict = Depends(require_device),
    ) -> dict:
        state = request.app.state
        settings: Settings = state.settings
        store: Store = state.store

        try:
            recipient_ids = json.loads(recipients)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid recipients")
        if not isinstance(recipient_ids, list) or not recipient_ids:
            raise HTTPException(status_code=400, detail="Pick at least one device")
        recipient_ids = list(dict.fromkeys(str(r) for r in recipient_ids))
        if len(recipient_ids) > settings.max_recipients:
            raise HTTPException(status_code=400, detail="Too many recipients")

        known = {d["id"]: d for d in store.list_devices()}
        chosen: list[dict[str, Any]] = []
        for rid in recipient_ids:
            target = known.get(rid)
            if not target:
                raise HTTPException(status_code=404, detail="Unknown device")
            if target["id"] == device["id"]:
                raise HTTPException(
                    status_code=400, detail="You cannot send to yourself"
                )
            # Judge "online" as of when the upload began: a phone that locks
            # during a long upload must not void it at the very end.
            if not is_online(
                target, request.state.received_at, settings.online_window
            ):
                raise HTTPException(
                    status_code=409, detail=f"{target['name']} is offline"
                )
            chosen.append(target)

        if not files:
            raise HTTPException(status_code=400, detail="No files selected")

        message = sanitize_name(
            message, settings.max_message_length, ""
        )

        settings.storage_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(settings.storage_dir).free
        if free <= settings.reserve_bytes:
            raise HTTPException(
                status_code=507, detail="The staging drive is nearly full"
            )

        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit():
            if int(content_length) > free - settings.reserve_bytes:
                raise HTTPException(
                    status_code=507, detail="Not enough free disk space"
                )

        batch_id = uuid.uuid4().hex
        saved: list[dict[str, Any]] = []
        budget = free - settings.reserve_bytes
        total_written = 0

        try:
            for upload in files:
                original = sanitize_filename(upload.filename)
                file_id = uuid.uuid4().hex
                stored_name = file_id + safe_suffix(original)
                part = settings.storage_dir / (stored_name + ".part")
                dest = settings.storage_dir / stored_name
                written = 0
                try:
                    with open(part, "xb") as out:
                        while True:
                            chunk = upload.file.read(CHUNK)
                            if not chunk:
                                break
                            written += len(chunk)
                            if (
                                settings.max_file_size is not None
                                and written > settings.max_file_size
                            ):
                                raise HTTPException(
                                    status_code=413,
                                    detail=f"{original} is larger than the allowed limit",
                                )
                            if total_written + written > budget:
                                raise HTTPException(
                                    status_code=507,
                                    detail="Not enough free disk space",
                                )
                            out.write(chunk)
                except BaseException:
                    with suppress(OSError):
                        part.unlink()
                    raise
                finally:
                    with suppress(Exception):
                        upload.file.close()

                # Rename into place before the DB row exists, so a crash can
                # only ever leave an orphan that startup cleanup reclaims.
                try:
                    part.replace(dest)
                except OSError as exc:
                    with suppress(OSError):
                        part.unlink()
                    raise HTTPException(
                        status_code=500, detail="Could not store the upload"
                    ) from exc

                total_written += written
                saved.append(
                    {
                        "id": file_id,
                        "stored_name": stored_name,
                        "original_name": original,
                        "size": written,
                        "mime": normalize_mime(upload.content_type, original),
                        "created_at": time.time(),
                    }
                )

            if not saved:
                raise HTTPException(status_code=400, detail="No files received")

            created = time.time()
            file_rows = saved
            transfer_rows = []
            for target in chosen:
                for f in saved:
                    transfer_rows.append(
                        {
                            "id": uuid.uuid4().hex,
                            "batch_id": batch_id,
                            "file_id": f["id"],
                            "sender_id": device["id"],
                            "recipient_id": target["id"],
                            "status": "pending",
                            "message": message,
                            "created_at": created,
                            "expires_at": created + settings.transfer_timeout,
                        }
                    )
            store.create_files_and_transfers(file_rows, transfer_rows)
        except BaseException:
            for f in saved:
                with suppress(OSError):
                    (settings.storage_dir / f["stored_name"]).unlink()
            raise

        return {
            "batch_id": batch_id,
            "files": [
                {"id": f["id"], "name": f["original_name"], "size": f["size"]}
                for f in saved
            ],
            "recipients": [t["id"] for t in chosen],
            "transfers": len(transfer_rows),
        }

    # -- transfer actions --------------------------------------------------

    @app.post("/api/transfers/{transfer_id}/accept")
    def accept(
        transfer_id: str,
        request: Request,
        device: dict = Depends(require_device),
    ) -> dict:
        store: Store = request.app.state.store
        transfer = store.get_transfer(transfer_id)
        if not transfer:
            raise HTTPException(status_code=404, detail="Transfer not found")
        if transfer["recipient_id"] != device["id"]:
            raise HTTPException(status_code=403, detail="Not your transfer")
        now = time.time()
        if transfer["status"] != "pending":
            raise HTTPException(
                status_code=409, detail=f"Transfer is already {transfer['status']}"
            )
        if transfer["expires_at"] <= now:
            raise HTTPException(status_code=410, detail="Transfer expired")
        if not store.mark_accepted(transfer_id, now):
            raise HTTPException(status_code=409, detail="Transfer already handled")
        return {"ok": True}

    @app.post("/api/transfers/{transfer_id}/decline")
    def decline(
        transfer_id: str,
        request: Request,
        device: dict = Depends(require_device),
    ) -> dict:
        store: Store = request.app.state.store
        transfer = store.get_transfer(transfer_id)
        if not transfer:
            raise HTTPException(status_code=404, detail="Transfer not found")
        if transfer["recipient_id"] != device["id"]:
            raise HTTPException(status_code=403, detail="Not your transfer")
        now = time.time()
        if not store.set_transfer_status(
            transfer_id, "declined", now, expected=("pending",)
        ):
            raise HTTPException(
                status_code=409, detail="Only pending transfers can be declined"
            )
        with suppress(Exception):
            cleanup_once(request.app)
        return {"ok": True}

    @app.post("/api/transfers/{transfer_id}/cancel")
    def cancel(
        transfer_id: str,
        request: Request,
        device: dict = Depends(require_device),
    ) -> dict:
        store: Store = request.app.state.store
        transfer = store.get_transfer(transfer_id)
        if not transfer:
            raise HTTPException(status_code=404, detail="Transfer not found")
        if transfer["sender_id"] != device["id"]:
            raise HTTPException(status_code=403, detail="Not your transfer")
        now = time.time()
        if not store.set_transfer_status(
            transfer_id, "canceled", now, expected=ACTIVE_STATUSES
        ):
            raise HTTPException(
                status_code=409, detail="Transfer can no longer be canceled"
            )
        with suppress(Exception):
            cleanup_once(request.app)
        return {"ok": True}

    @app.post("/api/transfers/bulk")
    def bulk(
        request: Request,
        body: BulkBody,
        device: dict = Depends(require_device),
    ) -> dict:
        """Accept, decline or mark as saved several transfers at once.

        "saved" ends a ``?keep=1`` download once the device has really stored
        the file.

        Transfers that were already handled, canceled or expired are skipped,
        so one stale file never blocks the rest of a batch.
        """
        store: Store = request.app.state.store
        ids = list(dict.fromkeys(body.ids))
        transfers = [store.get_transfer(transfer_id) for transfer_id in ids]
        for transfer in transfers:
            if not transfer:
                raise HTTPException(status_code=404, detail="Transfer not found")
            if transfer["recipient_id"] != device["id"]:
                raise HTTPException(status_code=403, detail="Not your transfer")
        now = time.time()
        done = 0
        for transfer in transfers:
            if body.action == "decline":
                changed = store.set_transfer_status(
                    transfer["id"], "declined", now, expected=("pending",)
                )
            elif body.action == "saved":
                changed = store.mark_downloaded(transfer["id"], now)
            else:
                changed = transfer["expires_at"] > now and store.mark_accepted(
                    transfer["id"], now
                )
            done += bool(changed)
        if body.action != "accept":
            with suppress(Exception):
                cleanup_once(request.app)
        return {"done": done, "skipped": len(ids) - done}

    # -- download ----------------------------------------------------------

    def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
        if size <= 0:
            return None  # empty file: ignore Range headers entirely
        if not header or not header.strip().lower().startswith("bytes="):
            return None
        spec = header.split("=", 1)[1].strip()
        if "," in spec:
            return None  # multi-range: serve whole file
        if "-" not in spec:
            return None
        start_raw, end_raw = spec.split("-", 1)
        start_raw, end_raw = start_raw.strip(), end_raw.strip()
        try:
            if not start_raw:
                if not end_raw:
                    return None
                suffix = int(end_raw)
                if suffix <= 0:
                    raise HTTPException(
                        status_code=416,
                        detail="Range not satisfiable",
                        headers={"Content-Range": f"bytes */{size}"},
                    )
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(start_raw)
                end = int(end_raw) if end_raw else size - 1
        except ValueError:
            return None
        if start < 0 or end < start or start >= size:
            raise HTTPException(
                status_code=416,
                detail="Range not satisfiable",
                headers={"Content-Range": f"bytes */{size}"},
            )
        end = min(end, size - 1)
        return start, end

    @app.api_route(
        "/api/transfers/{transfer_id}/download", methods=["GET", "HEAD"]
    )
    def download(
        transfer_id: str,
        request: Request,
        inline: int = 0,
        keep: int = 0,
        device: dict = Depends(require_device),
    ):
        state = request.app.state
        settings: Settings = state.settings
        store: Store = state.store

        transfer = store.get_transfer(transfer_id)
        if not transfer:
            raise HTTPException(status_code=404, detail="Transfer not found")
        if transfer["recipient_id"] != device["id"]:
            raise HTTPException(status_code=403, detail="Not your transfer")
        if transfer["status"] not in ACTIVE_STATUSES:
            raise HTTPException(
                status_code=410, detail=f"Transfer is {transfer['status']}"
            )
        now = time.time()
        if (
            transfer["expires_at"] <= now
            and transfer["file_id"] not in state.active_downloads
        ):
            store.set_transfer_status(
                transfer_id, "expired", now, expected=ACTIVE_STATUSES
            )
            with suppress(Exception):
                cleanup_once(request.app)
            raise HTTPException(status_code=410, detail="Transfer expired")

        file_row = store.get_file(transfer["file_id"])
        if not file_row or file_row.get("deleted_at"):
            raise HTTPException(status_code=410, detail="File is no longer available")
        path = settings.storage_dir / file_row["stored_name"]
        if not safe_is_file(path):
            store.fail_active_transfers_for_file(
                file_row["id"], time.time(), "staged file is missing"
            )
            store.mark_file_deleted(file_row["id"], time.time())
            raise HTTPException(status_code=410, detail="File is no longer available")

        # Pending transfers are only readable through media previews; the
        # accept step still gates everything else.
        preview_ok = bool(inline) and can_inline(file_row["mime"])
        if transfer["status"] == "pending" and not preview_ok:
            raise HTTPException(
                status_code=409, detail="Accept the transfer before downloading"
            )

        size = int(file_row["size"])
        range_spec = parse_range(request.headers.get("range"), size)
        if range_spec:
            start, end = range_spec
            status_code = 206
            length = end - start + 1
        else:
            start, end = 0, max(size - 1, 0)
            status_code = 200
            length = size

        attachment = not preview_ok
        headers = {
            "Content-Type": file_row["mime"],
            "Content-Disposition": content_disposition(
                file_row["original_name"], inline=not attachment
            ),
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        if request.method == "HEAD":
            return Response(status_code=status_code, headers=headers)

        covered_full = size == 0 or (start == 0 and end == size - 1)
        should_mark = (
            attachment
            and not keep
            and transfer["status"] == "accepted"
            and covered_full
        )
        file_id = file_row["id"]
        # Opened here and closed in release(): an abandoned generator can stay
        # suspended indefinitely, and on Windows its open handle would block
        # deleting the staged file.
        try:
            handle = open(path, "rb")
        except OSError:
            raise HTTPException(
                status_code=410, detail="File is no longer available"
            )
        state.active_downloads.add(file_id)
        delivered = False

        def stream() -> Iterator[bytes]:
            nonlocal delivered
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
            if remaining == 0 and should_mark:
                store.mark_downloaded(transfer_id, time.time())
                delivered = True

        def release() -> None:
            handle.close()
            state.active_downloads.discard(file_id)
            if delivered:
                with suppress(Exception):
                    cleanup_once(request.app)

        return TrackedStream(
            stream(), status_code=status_code, headers=headers, on_close=release
        )

    @app.get("/api/batches/{batch_id}/zip")
    def download_zip(
        batch_id: str,
        request: Request,
        ids: str = "",
        device: dict = Depends(require_device),
    ):
        """Stream accepted files of one batch as a single zip.

        ``ids`` is a comma-separated list of transfers; leaving it out means
        every accepted file in the batch.
        """
        state = request.app.state
        settings: Settings = state.settings
        store: Store = state.store
        mine = {
            t["id"]: t
            for t in store.list_active_transfers_for_device(device["id"])
            if t["batch_id"] == batch_id
            and t["recipient_id"] == device["id"]
            and t["status"] == "accepted"
        }
        wanted = [i for i in dict.fromkeys(ids.split(",")) if i] or list(mine)
        now = time.time()
        if not wanted or any(
            i not in mine or mine[i]["expires_at"] <= now for i in wanted
        ):
            raise HTTPException(
                status_code=410, detail="Some of these files are no longer available"
            )
        chosen = [mine[i] for i in wanted]
        files = [store.get_file(t["file_id"]) for t in chosen]
        paths = [settings.storage_dir / f["stored_name"] for f in files]
        file_ids = [f["id"] for f in files]
        for file_id in file_ids:
            state.active_downloads.add(file_id)
        if not all(safe_is_file(path) for path in paths):
            for file_id in file_ids:
                state.active_downloads.discard(file_id)
            raise HTTPException(
                status_code=410, detail="Some of these files are no longer available"
            )

        names = zip_entry_names([f["original_name"] for f in files])
        stamp = time.localtime(now)
        current = None
        delivered = False

        def stream() -> Iterator[bytes]:
            nonlocal current, delivered
            sink = _ZipSink()
            # Photos and videos are already compressed, so just store them.
            with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as archive:
                for file_row, path, name in zip(files, paths, names):
                    info = zipfile.ZipInfo(name, stamp[:6])
                    info.file_size = int(file_row["size"])  # picks zip64 if needed
                    current = open(path, "rb")
                    with archive.open(info, "w") as entry:
                        while chunk := current.read(CHUNK):
                            entry.write(chunk)
                            yield sink.take()
                    current.close()
            yield sink.take()
            for transfer in chosen:
                store.mark_downloaded(transfer["id"], time.time())
            delivered = True

        def release() -> None:
            if current is not None:
                current.close()
            for file_id in file_ids:
                state.active_downloads.discard(file_id)
            if delivered:
                with suppress(Exception):
                    cleanup_once(request.app)

        filename = time.strftime("image-drop %Y-%m-%d %H%M.zip", stamp)
        return TrackedStream(
            stream(),
            media_type="application/zip",
            headers={
                "Content-Disposition": content_disposition(filename, inline=False),
                "Cache-Control": "no-store",
            },
            on_close=release,
        )

    # -- host APIs ---------------------------------------------------------

    def require_host(device: dict = Depends(require_device)) -> dict:
        if not device.get("is_host"):
            raise HTTPException(status_code=403, detail="Host only")
        return device

    @app.get("/api/room")
    def room(request: Request, device: dict = Depends(require_host)) -> dict:
        state = request.app.state
        settings: Settings = state.settings
        return {
            "pin": state.pin,
            "url": f"http://{state.advertised_host or '127.0.0.1'}:{settings.port}",
            "qr": "/api/qr",
        }

    @app.get("/api/qr")
    def qr(request: Request, device: dict = Depends(require_host)) -> Response:
        state = request.app.state
        settings: Settings = state.settings
        url = f"http://{state.advertised_host or '127.0.0.1'}:{settings.port}"
        svg = net.qr_svg(url)
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/admin/cleanup")
    def admin_cleanup(
        request: Request, device: dict = Depends(require_host)
    ) -> dict:
        return cleanup_once(request.app)

    @app.post("/api/admin/chime")
    def admin_chime(body: ChimeBody, device: dict = Depends(require_host)) -> dict:
        """Play an alert on the PC itself, for when its browser is not allowed to."""
        if not sounds.available:
            raise HTTPException(status_code=409, detail="Not supported on this PC")
        try:
            sounds.play(body.kind)
        except RuntimeError:  # no sound device
            return {"ok": False}
        return {"ok": True}

    @app.post("/api/admin/stop")
    def admin_stop(request: Request, device: dict = Depends(require_host)) -> dict:
        request_stop = request.app.state.request_stop
        if request_stop is None:
            raise HTTPException(
                status_code=409, detail="Stop the server where it was started"
            )
        request_stop()
        return {"ok": True}

    return app


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    try:
        settings = load_settings()
        ensure_port_free(settings.host, settings.port)
    except (RuntimeError, ValueError) as exc:
        print(f"\n  [image-drop] {exc}\n")
        raise SystemExit(1)
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_level="info",
            access_log=False,
            # Do not let an unfinished download block stopping.
            timeout_graceful_shutdown=3,
        )
    )

    def request_stop() -> None:
        server.should_exit = True

    app.state.request_stop = request_stop
    with suppress(KeyboardInterrupt):
        server.run()


class _LazyApp:
    """Lets `uvicorn main:app` work without building the app at import time."""

    def __init__(self) -> None:
        self._app: FastAPI | None = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            self._app = create_app()
        await self._app(scope, receive, send)


app = _LazyApp()


if __name__ == "__main__":
    main()
