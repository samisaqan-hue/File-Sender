"""End-to-end API tests for image-drop.

Tests drive the real FastAPI app through Starlette's TestClient, simulating
several devices by replaying each device's session cookie explicitly.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import main
import net
from config import Settings, load_settings

PIN = "123456"
COOKIE = "imagedrop_device"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_app(tmp_path: Path, **overrides) -> main.FastAPI:
    settings = Settings(
        storage_dir=tmp_path / "storage",
        db_path=tmp_path / "image-drop.db",
        pin_override=PIN,
        banner=False,
        cleanup_interval=3600.0,
        online_window=120.0,
        preflight_bind=False,
        https_port=0,
        cert_dir=tmp_path / "certs",
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return main.create_app(settings)


class Device:
    def __init__(self, client: TestClient, token: str, me: dict, app: main.FastAPI):
        self.client = client
        self.token = token
        self.me = me
        self.app = app

    @property
    def id(self) -> str:
        return self.me["id"]

    def req(self, method: str, path: str, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Cookie"] = f"{COOKIE}={self.token}"
        return self.client.request(method, path, headers=headers, **kwargs)

    def state(self) -> dict:
        response = self.req("GET", "/api/state")
        assert response.status_code == 200, response.text
        return response.json()

    def send(self, files, recipients, message: str = ""):
        data = {
            "recipients": json.dumps([r.id for r in recipients]),
            "message": message,
        }
        return self.req("POST", "/api/send", files=files, data=data)

    def accept(self, transfer_id: str):
        return self.req("POST", f"/api/transfers/{transfer_id}/accept")

    def decline(self, transfer_id: str):
        return self.req("POST", f"/api/transfers/{transfer_id}/decline")

    def cancel(self, transfer_id: str):
        return self.req("POST", f"/api/transfers/{transfer_id}/cancel")

    def download(
        self,
        transfer_id: str,
        *,
        range_header: str | None = None,
        inline: bool = False,
        method: str = "GET",
    ):
        query = "?inline=1" if inline else ""
        headers = {"Range": range_header} if range_header else {}
        return self.req(
            method, f"/api/transfers/{transfer_id}/download{query}", headers=headers
        )


def join(client: TestClient, app: main.FastAPI, name: str) -> Device:
    response = client.post("/api/join", json={"pin": PIN, "name": name})
    assert response.status_code == 200, response.text
    token = response.cookies.get(COOKIE)
    assert token
    client.cookies.clear()
    return Device(client, token, response.json()["me"], app)


def join_host(client: TestClient, app: main.FastAPI) -> Device:
    response = client.post(
        "/api/join-host", json={"token": app.state.host_token}
    )
    assert response.status_code == 200, response.text
    token = response.cookies.get(COOKIE)
    client.cookies.clear()
    return Device(client, token, response.json()["me"], app)


def uploaded(name: str, payload: bytes, mime: str = "application/octet-stream"):
    return [("files", (name, payload, mime))]


def send_single(sender: Device, recipients, payload=b"hello world", name="note.txt",
                mime="text/plain", message=""):
    response = sender.send(uploaded(name, payload, mime), recipients, message=message)
    assert response.status_code == 200, response.text
    return response.json(), payload


def staged_files(app: main.FastAPI) -> list[Path]:
    storage: Path = app.state.settings.storage_dir
    return [p for p in storage.iterdir() if p.is_file()]


@pytest.fixture()
def app(tmp_path: Path) -> main.FastAPI:
    return make_app(tmp_path)


@pytest.fixture()
def client(app: main.FastAPI):
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# Joining / sessions
# ---------------------------------------------------------------------------


def test_state_requires_session(client: TestClient):
    assert client.get("/api/state").status_code == 401


def test_join_rejects_wrong_pin(client: TestClient):
    response = client.post("/api/join", json={"pin": "000000", "name": "Mallory"})
    assert response.status_code == 401


def test_join_rate_limit_then_success(client: TestClient, app: main.FastAPI, tmp_path: Path):
    for _ in range(5):
        assert client.post("/api/join", json={"pin": "000000"}).status_code == 401
    blocked = client.post("/api/join", json={"pin": PIN})
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    # A different app instance (fresh limiter) accepts the correct PIN.
    other = make_app(tmp_path / "other")
    with TestClient(other) as other_client:
        assert (
            other_client.post("/api/join", json={"pin": PIN}).status_code == 200
        )


def test_join_with_correct_pin_clears_failures(client: TestClient):
    for _ in range(4):
        assert client.post("/api/join", json={"pin": "111111"}).status_code == 401
    assert client.post("/api/join", json={"pin": PIN, "name": "Phone"}).status_code == 200


def test_rename(client: TestClient, app: main.FastAPI):
    device = join(client, app, "Phone")
    response = device.req("POST", "/api/device/rename", json={"name": "Sam's phone"})
    assert response.status_code == 200
    assert device.state()["me"]["name"] == "Sam's phone"
    assert device.req("POST", "/api/device/rename", json={"name": "   "}).status_code == 400


def test_restart_invalidates_sessions_and_expires_pending(tmp_path: Path):
    first = make_app(tmp_path)
    with TestClient(first) as client:
        sender = join(client, first, "Alice")
        receiver = join(client, first, "Bob")
        _, _ = send_single(sender, [receiver])
        transfer_id = receiver.state()["incoming"][0]["id"]

    second = make_app(tmp_path)
    with TestClient(second) as client:
        stale = client.get(
            "/api/state", headers={"Cookie": f"{COOKIE}={sender.token}"}
        )
        assert stale.status_code == 401
        transfer = second.state.store.get_transfer(transfer_id)
        assert transfer is not None
        assert transfer["status"] == "expired"
        assert staged_files(second) == []


# ---------------------------------------------------------------------------
# Core transfer flow
# ---------------------------------------------------------------------------


def test_send_accept_download_and_cleanup(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")

    body, payload = send_single(sender, [receiver], message="holiday pics")

    incoming = receiver.state()["incoming"]
    assert len(incoming) == 1
    item = incoming[0]
    assert item["peer"]["name"] == "Alice"
    assert item["message"] == "holiday pics"
    assert item["status"] == "pending"
    assert len(sender.state()["outgoing"]) == 1

    assert receiver.download(item["id"]).status_code == 409  # accept first

    assert receiver.accept(item["id"]).status_code == 200
    assert receiver.accept(item["id"]).status_code == 409  # already accepted

    download = receiver.download(item["id"])
    assert download.status_code == 200
    assert download.content == payload
    assert "attachment" in download.headers["content-disposition"]
    assert download.headers["accept-ranges"] == "bytes"

    assert app.state.store.get_transfer(item["id"])["status"] == "downloaded"
    assert receiver.state()["incoming"] == []
    assert staged_files(app) == []


def test_decline_removes_file(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver])

    transfer_id = receiver.state()["incoming"][0]["id"]
    assert receiver.decline(transfer_id).status_code == 200
    assert receiver.decline(transfer_id).status_code == 409
    assert receiver.download(transfer_id).status_code == 410
    assert staged_files(app) == []

    sender_state = sender.state()
    assert sender_state["outgoing"] == []
    declined = [h for h in sender_state["history"] if h["id"] == transfer_id]
    assert declined and declined[0]["status"] == "declined"


def test_sender_can_cancel(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver])

    transfer_id = receiver.state()["incoming"][0]["id"]
    assert receiver.cancel(transfer_id).status_code == 403
    assert sender.cancel(transfer_id).status_code == 200
    assert sender.cancel(transfer_id).status_code == 409
    assert receiver.download(transfer_id).status_code == 410
    assert staged_files(app) == []


def test_multi_recipient_keeps_file_until_all_done(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    bob = join(client, app, "Bob")
    carol = join(client, app, "Carol")

    body, payload = send_single(sender, [bob, carol])
    assert body["transfers"] == 2
    assert len(bob.state()["incoming"]) == 1
    assert len(carol.state()["incoming"]) == 1

    bob_id = bob.state()["incoming"][0]["id"]
    carol_id = carol.state()["incoming"][0]["id"]
    assert carol_id != bob_id

    bob.accept(bob_id)
    assert bob.download(bob_id).content == payload
    # Carol has not accepted yet: the shared file must remain.
    assert len(staged_files(app)) == 1

    carol.accept(carol_id)
    assert carol.download(carol_id).content == payload
    assert staged_files(app) == []


def test_message_length_and_recipient_validation(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")

    assert sender.send(uploaded("a.txt", b"x"), []).status_code == 400
    assert sender.send(uploaded("a.txt", b"x"), [sender]).status_code == 400
    assert sender.send(uploaded("a.txt", b"x"), [Device(client, "bogus", {"id": "nope"}, app)]).status_code == 404

    response = sender.send(uploaded("a.txt", b"x"), [receiver], message="m" * 5000)
    assert response.status_code == 200  # message is truncated, not rejected
    assert len(receiver.state()["incoming"][0]["message"]) <= 280


def test_offline_recipient_rejected(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    app.state.store.touch_device(receiver.id, time.time() - 10_000)
    assert sender.send(uploaded("a.txt", b"x"), [receiver]).status_code == 409


# ---------------------------------------------------------------------------
# Download ranges / inline previews
# ---------------------------------------------------------------------------


def test_range_requests(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    payload = bytes(range(256)) * 4  # 1024 bytes
    send_single(sender, [receiver], payload=payload, name="blob.bin")
    transfer_id = receiver.state()["incoming"][0]["id"]
    receiver.accept(transfer_id)

    partial = receiver.download(transfer_id, range_header="bytes=0-9")
    assert partial.status_code == 206
    assert partial.content == payload[:10]
    assert partial.headers["content-range"] == f"bytes 0-9/{len(payload)}"
    assert partial.headers["content-length"] == "10"
    # Partial range must not mark the transfer as downloaded.
    assert app.state.store.get_transfer(transfer_id)["status"] == "accepted"

    suffix = receiver.download(transfer_id, range_header="bytes=-5")
    assert suffix.status_code == 206
    assert suffix.content == payload[-5:]

    unsatisfiable = receiver.download(transfer_id, range_header="bytes=99999-")
    assert unsatisfiable.status_code == 416
    assert unsatisfiable.headers["content-range"] == f"bytes */{len(payload)}"

    full = receiver.download(transfer_id, range_header=f"bytes=0-{len(payload)-1}")
    assert full.status_code == 206
    assert full.content == payload
    assert app.state.store.get_transfer(transfer_id)["status"] == "downloaded"


def test_head_request_does_not_deliver(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver], payload=b"head-test")
    transfer_id = receiver.state()["incoming"][0]["id"]
    receiver.accept(transfer_id)

    response = receiver.download(transfer_id, method="HEAD")
    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(b"head-test"))
    assert response.content == b""
    assert app.state.store.get_transfer(transfer_id)["status"] == "accepted"


def test_pending_inline_preview_allowed(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    payload = b"\xff\xd8\xff\xe0fake-jpeg"
    send_single(sender, [receiver], payload=payload, name="pic.jpg", mime="image/jpeg")
    transfer_id = receiver.state()["incoming"][0]["id"]

    assert receiver.download(transfer_id).status_code == 409
    preview = receiver.download(transfer_id, inline=True)
    assert preview.status_code == 200
    assert preview.content == payload
    assert "inline" in preview.headers["content-disposition"]
    assert app.state.store.get_transfer(transfer_id)["status"] == "pending"

    assert receiver.accept(transfer_id).status_code == 200
    attachment = receiver.download(transfer_id)
    assert "attachment" in attachment.headers["content-disposition"]


def test_html_is_never_served_inline(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    payload = b"<script>alert(1)</script>"
    send_single(sender, [receiver], payload=payload, name="x.html", mime="text/html")
    transfer_id = receiver.state()["incoming"][0]["id"]

    # Without acceptance, even ?inline=1 must not expose a non-media file.
    assert receiver.download(transfer_id, inline=True).status_code == 409

    receiver.accept(transfer_id)
    preview = receiver.download(transfer_id, inline=True)
    assert preview.status_code == 200
    assert "attachment" in preview.headers["content-disposition"]
    assert preview.headers["content-security-policy"] == "sandbox"


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


def test_other_devices_cannot_download(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    intruder = join(client, app, "Eve")
    send_single(sender, [receiver])
    transfer_id = receiver.state()["incoming"][0]["id"]

    assert intruder.download(transfer_id).status_code == 403
    assert sender.download(transfer_id).status_code == 403
    assert intruder.accept(transfer_id).status_code == 403
    assert intruder.decline(transfer_id).status_code == 403


def test_unknown_transfer_is_404(client: TestClient, app: main.FastAPI):
    device = join(client, app, "Phone")
    assert device.download("deadbeef").status_code == 404


def test_host_only_endpoints(client: TestClient, app: main.FastAPI):
    host = join_host(client, app)
    guest = join(client, app, "Guest")

    room = host.req("GET", "/api/room")
    assert room.status_code == 200
    assert room.json()["pin"] == PIN
    assert host.req("GET", "/api/qr").status_code == 200
    assert host.req("POST", "/api/admin/cleanup").status_code == 200

    assert guest.req("GET", "/api/room").status_code == 403
    assert guest.req("GET", "/api/qr").status_code == 403
    assert guest.req("POST", "/api/admin/cleanup").status_code == 403

    assert client.post("/api/join-host", json={"token": "nope"}).status_code == 401


def test_host_device_reused_on_rejoin(client: TestClient, app: main.FastAPI):
    first = join_host(client, app)
    second = join_host(client, app)
    assert first.id == second.id


def test_csrf_origin_guard(client: TestClient):
    response = client.post(
        "/api/join",
        json={"pin": PIN},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Expiry, limits, and reconciliation
# ---------------------------------------------------------------------------


def test_transfer_expiry(tmp_path: Path):
    app = make_app(tmp_path, transfer_timeout=0.15)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        send_single(sender, [receiver])
        transfer_id = receiver.state()["incoming"][0]["id"]

        time.sleep(0.3)
        result = main.cleanup_once(app)
        assert result["expired"] >= 1
        assert app.state.store.get_transfer(transfer_id)["status"] == "expired"
        assert receiver.accept(transfer_id).status_code == 409
        assert receiver.download(transfer_id).status_code == 410
        assert staged_files(app) == []


def test_active_download_guard_blocks_cleanup(tmp_path: Path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        send_single(sender, [receiver])
        transfer_id = receiver.state()["incoming"][0]["id"]
        receiver.accept(transfer_id)

        transfer = app.state.store.get_transfer(transfer_id)
        app.state.active_downloads.add(transfer["file_id"])
        app.state.store.expire_overdue(time.time() + 10_000, app.state.active_downloads)
        assert app.state.store.get_transfer(transfer_id)["status"] == "accepted"
        # Even once the transfer is over, cleanup must not touch a file that is
        # still being streamed.
        app.state.store.set_transfer_status(transfer_id, "canceled", time.time())
        main.cleanup_once(app)
        assert len(staged_files(app)) == 1
        app.state.active_downloads.discard(transfer["file_id"])
        main.cleanup_once(app)
        assert staged_files(app) == []


def test_missing_file_is_reconciled(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver])
    transfer_id = receiver.state()["incoming"][0]["id"]

    for path in staged_files(app):
        path.unlink()

    main.cleanup_once(app)
    transfer = app.state.store.get_transfer(transfer_id)
    assert transfer["status"] == "failed"
    assert "missing" in transfer["error"]
    assert receiver.download(transfer_id).status_code == 410
    failed = [h for h in receiver.state()["history"] if h["id"] == transfer_id]
    assert failed and failed[0]["status"] == "failed"


def test_file_size_limit(tmp_path: Path):
    app = make_app(tmp_path, max_file_size=10)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        response = sender.send(uploaded("big.bin", b"x" * 20), [receiver])
        assert response.status_code == 413
        assert app.state.store.counts()["files"] == 0
        assert staged_files(app) == []


@pytest.mark.parametrize("skip_early_check", [False, True])
def test_disk_reserve_returns_507(tmp_path: Path, monkeypatch, skip_early_check):
    if skip_early_check:  # reach the route's own check
        monkeypatch.setattr(main, "upload_fits", lambda *_: True)
    app = make_app(tmp_path, reserve_bytes=10**15)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        response = sender.send(uploaded("a.txt", b"x"), [receiver])
        assert response.status_code == 507
        assert staged_files(app) == []


def test_traversal_filename_is_sanitized(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    payload = b"safe"
    send_single(sender, [receiver], payload=payload, name="../../evil.txt")
    (staged,) = staged_files(app)
    assert re.fullmatch(r"[0-9a-f]{32}\.txt", staged.name)

    transfer_id = receiver.state()["incoming"][0]["id"]
    receiver.accept(transfer_id)
    download = receiver.download(transfer_id)
    assert download.status_code == 200
    disposition = download.headers["content-disposition"]
    assert "evil.txt" in disposition
    assert ".." not in disposition


def test_declined_files_are_removed_but_history_kept(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver])
    transfer_id = receiver.state()["incoming"][0]["id"]
    receiver.decline(transfer_id)
    assert app.state.store.get_transfer(transfer_id)["status"] == "declined"
    # The staged copy is gone immediately, but the DB history row remains.
    assert staged_files(app) == []
    assert app.state.store.counts()["files"] == 1
    assert app.state.store.get_file(
        app.state.store.get_transfer(transfer_id)["file_id"]
    )["deleted_at"] is not None

# ---------------------------------------------------------------------------
# Regression tests from the review round
# ---------------------------------------------------------------------------


def test_non_ascii_pin_is_rejected_not_500(client: TestClient):
    fullwidth = "".join(chr(0xFF11 + i) for i in range(6))
    response = client.post("/api/join", json={"pin": fullwidth})
    assert response.status_code == 401


def test_download_after_expiry_is_rejected(tmp_path: Path):
    app = make_app(tmp_path, transfer_timeout=0.2)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        send_single(sender, [receiver])
        transfer_id = receiver.state()["incoming"][0]["id"]
        assert receiver.accept(transfer_id).status_code == 200

        time.sleep(0.4)
        assert receiver.download(transfer_id).status_code == 410
        assert app.state.store.get_transfer(transfer_id)["status"] == "expired"

        send_single(
            sender,
            [receiver],
            payload=b"\xff\xd8fake",
            name="late.jpg",
            mime="image/jpeg",
        )
        late_id = receiver.state()["incoming"][0]["id"]
        time.sleep(0.4)
        assert receiver.download(late_id, inline=True).status_code == 410


def test_orphan_staged_files_are_swept(tmp_path: Path):
    app = make_app(tmp_path, sweep_grace=0.0)
    with TestClient(app) as client:
        join(client, app, "Alice")
        orphan = app.state.settings.storage_dir / "orphan-crash.bin"
        orphan.write_bytes(b"left behind")
        result = main.cleanup_once(app)
        assert result["deleted"] >= 1
        assert not orphan.exists()


def test_recent_orphan_files_survive_grace(tmp_path: Path):
    app = make_app(tmp_path, sweep_grace=3600.0)
    with TestClient(app) as client:
        join(client, app, "Alice")
        fresh = app.state.settings.storage_dir / "inflight.part"
        fresh.write_bytes(b"still uploading")
        main.cleanup_once(app)
        assert fresh.exists()


def test_join_reuses_existing_device(client: TestClient):
    first = client.post("/api/join", json={"pin": PIN, "name": "Phone"})
    assert first.status_code == 200
    second = client.post("/api/join", json={"pin": PIN, "name": "Phone renamed"})
    assert second.status_code == 200
    assert second.json()["me"]["id"] == first.json()["me"]["id"]
    assert second.json()["me"]["name"] == "Phone renamed"
    client.cookies.clear()


def test_host_link_is_single_use(client: TestClient, app: main.FastAPI):
    token = app.state.host_token
    assert client.post("/api/join-host", json={"token": token}).status_code == 200
    client.cookies.clear()
    assert client.post("/api/join-host", json={"token": token}).status_code == 401


def test_api_responses_are_no_store(client: TestClient, app: main.FastAPI):
    device = join(client, app, "Phone")
    response = device.req("GET", "/api/state")
    assert response.headers["cache-control"] == "no-store"


def test_zero_byte_file(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver], payload=b"", name="empty.txt")
    transfer_id = receiver.state()["incoming"][0]["id"]
    receiver.accept(transfer_id)

    response = receiver.download(transfer_id)
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == "0"
    assert app.state.store.get_transfer(transfer_id)["status"] == "downloaded"


def test_sender_sees_accept_and_terminal_status(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver])
    transfer_id = receiver.state()["incoming"][0]["id"]

    assert sender.state()["outgoing"][0]["status"] == "pending"
    receiver.accept(transfer_id)
    assert sender.state()["outgoing"][0]["status"] == "accepted"

    receiver.download(transfer_id)
    assert sender.state()["outgoing"] == []
    downloaded = [h for h in sender.state()["history"] if h["id"] == transfer_id]
    assert downloaded and downloaded[0]["status"] == "downloaded"


def test_partial_decline_keeps_file_for_other_recipient(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    bob = join(client, app, "Bob")
    carol = join(client, app, "Carol")
    send_single(sender, [bob, carol])

    bob_id = bob.state()["incoming"][0]["id"]
    carol_id = carol.state()["incoming"][0]["id"]
    assert bob.decline(bob_id).status_code == 200
    assert len(staged_files(app)) == 1

    carol.accept(carol_id)
    carol.download(carol_id)
    assert staged_files(app) == []
    statuses = {h["status"] for h in sender.state()["history"]}
    assert {"declined", "downloaded"} <= statuses


def test_port_preflight_detects_busy_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    try:
        with pytest.raises(RuntimeError):
            main.ensure_port_free("127.0.0.1", port)
    finally:
        sock.close()
    main.ensure_port_free("127.0.0.1", port)


def test_random_pin_format_and_rotation(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(main.secrets, "randbelow", lambda n: 424242)
    first = make_app(tmp_path / "one", pin_override=None)
    with TestClient(first) as client:
        assert first.state.pin == "424242"
        assert (
            client.post("/api/join", json={"pin": "424242"}).status_code == 200
        )

    monkeypatch.setattr(main.secrets, "randbelow", lambda n: 515151)
    second = make_app(tmp_path / "one", pin_override=None)
    with TestClient(second) as client:
        assert second.state.pin == "515151"
        assert client.post("/api/join", json={"pin": "424242"}).status_code == 401
        assert client.post("/api/join", json={"pin": "515151"}).status_code == 200


# ---------------------------------------------------------------------------
# Regression tests from the takeover review
# ---------------------------------------------------------------------------


def test_recipient_going_idle_during_upload_does_not_void_it(tmp_path: Path, monkeypatch):
    app = make_app(tmp_path, online_window=15.0)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        real_loads = main.json.loads

        # By the time the body has arrived, Bob was last seen 10s before the
        # upload started and the clock has moved on another 60s.
        app.state.store.touch_device(receiver.id, time.time() - 10)
        offset = {"s": 0.0}
        clock = time.time

        def slow_loads(raw):
            offset["s"] = 60.0
            return real_loads(raw)

        monkeypatch.setattr(main.json, "loads", slow_loads)
        monkeypatch.setattr(main.time, "time", lambda: clock() + offset["s"])
        response = sender.send(uploaded("a.txt", b"x"), [receiver])
        assert response.status_code == 200, response.text


def test_offline_recipient_is_still_rejected(tmp_path: Path):
    app = make_app(tmp_path, online_window=15.0)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        app.state.store.touch_device(receiver.id, time.time() - 20)
        assert sender.send(uploaded("a.txt", b"x"), [receiver]).status_code == 409


def test_disconnect_before_first_byte_releases_file():
    active = main.ActiveDownloads()
    active.add("f")
    response = main.TrackedStream(
        iter([b"data"]), on_close=lambda: active.discard("f")
    )

    async def gone(*_):
        raise OSError("client went away")

    async def run():
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        with pytest.raises(Exception):
            await response(scope, gone, gone)

    asyncio.run(run())
    assert "f" not in active


def test_restart_does_not_leave_ghost_devices(tmp_path: Path):
    first = make_app(tmp_path)
    with TestClient(first) as client:
        join(client, first, "Phone")
    second = make_app(tmp_path)
    with TestClient(second) as client:
        phone = join(client, second, "Phone")
        assert [d["id"] for d in phone.state()["devices"]] == [phone.id]


def test_static_files_are_revalidated(client: TestClient):
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"


def test_upload_needs_room_for_both_copies(tmp_path: Path, monkeypatch):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(main.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: usage(0, 0, 1000))
    settings = Settings(storage_dir=tmp_path, reserve_bytes=100)
    assert main.upload_fits(450, settings)
    assert not main.upload_fits(451, settings)


def test_sweep_keeps_files_with_a_pending_transfer(tmp_path: Path):
    app = make_app(tmp_path, sweep_grace=0.0)
    with TestClient(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        send_single(sender, [receiver])
        (staged,) = staged_files(app)
        os.utime(staged, (1, 1))
        main.cleanup_once(app)
        assert staged.exists()
        assert len(receiver.state()["incoming"]) == 1


def test_svg_is_never_served_inline(client: TestClient, app: main.FastAPI):
    sender = join(client, app, "Alice")
    receiver = join(client, app, "Bob")
    send_single(sender, [receiver], payload=b"<svg/>", name="x.svg", mime="image/svg+xml")
    transfer_id = receiver.state()["incoming"][0]["id"]
    assert receiver.download(transfer_id, inline=True).status_code == 409
    receiver.accept(transfer_id)
    response = receiver.download(transfer_id, inline=True)
    assert response.headers["content-disposition"].startswith("attachment")


@pytest.mark.parametrize("pin", ["abcdef", "1234567", "123"])
def test_unusable_custom_pin_is_refused(monkeypatch, pin):
    monkeypatch.setenv("IMAGEDROP_PIN", pin)
    with pytest.raises(ValueError):
        load_settings()


def test_readme_defaults_match_config(monkeypatch):
    for key in list(os.environ):
        if key.startswith("IMAGEDROP_"):
            monkeypatch.delenv(key)
    readme = (Path(main.__file__).parent / "README.md").read_text(encoding="utf-8")
    documented = dict(re.findall(r"\| `IMAGEDROP_(\w+)` \| `(\d+)` \|", readme))
    assert "SWEEP_GRACE" in documented
    settings = load_settings()
    for key, value in documented.items():
        assert float(getattr(settings, key.lower())) == float(value), key


@contextmanager
def live_server(app: main.FastAPI):
    """A real server: TestClient never disconnects mid-response."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: server.started)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def wait_for(condition):
    deadline = time.time() + 10
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    assert condition()


@pytest.mark.parametrize("as_zip", [False, True])
def test_dropped_download_does_not_lock_staged_files(tmp_path: Path, as_zip):
    app = make_app(tmp_path)
    with live_server(app) as client:
        sender = join(client, app, "Alice")
        receiver = join(client, app, "Bob")
        big = [("files", (f"{n}.bin", b"x" * 40_000_000)) for n in range(1 + as_zip)]
        assert sender.send(big, [receiver]).status_code == 200
        incoming = receiver.state()["incoming"]
        for item in incoming:
            receiver.accept(item["id"])
        url = f"/api/transfers/{incoming[0]['id']}/download"
        if as_zip:
            url = f"/api/batches/{incoming[0]['batch_id']}/zip"
        with client.stream(
            "GET", url, headers={"Cookie": f"{COOKIE}={receiver.token}"}
        ) as response:
            next(response.iter_bytes())
        wait_for(lambda: not app.state.active_downloads.snapshot())
        assert {t["status"] for t in receiver.state()["incoming"]} == {"accepted"}
        assert receiver.req("GET", url).status_code == 200
        wait_for(lambda: staged_files(app) == [])


# ---------------------------------------------------------------------------
# Frontend
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_frontend_unit_tests():
    result = subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("frontend.test.js"))],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_element_id_used_by_app_js_exists():
    public = Path(main.PUBLIC_DIR)
    used = set(re.findall(r'\$\("([^"]+)"\)', (public / "app.js").read_text("utf-8")))
    defined = set(re.findall(r'\bid="([^"]+)"', (public / "index.html").read_text("utf-8")))
    assert used and used <= defined, used - defined


# ---------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------


def send_batch(sender: Device, recipients, files: list[tuple[str, bytes]]) -> str:
    parts = [("files", (name, data, "application/octet-stream")) for name, data in files]
    response = sender.send(parts, recipients)
    assert response.status_code == 200, response.text
    return response.json()["batch_id"]


def by_name(device: Device) -> dict[str, dict]:
    return {t["file"]["name"]: t for t in device.state()["incoming"]}


def bulk(device: Device, action: str, ids: list[str]):
    return device.req("POST", "/api/transfers/bulk", json={"action": action, "ids": ids})


def get_zip(device: Device, batch_id: str, ids: list[str] | None = None):
    query = f"?ids={','.join(ids)}" if ids else ""
    return device.req("GET", f"/api/batches/{batch_id}/zip{query}")


def test_pick_some_files_and_download_them_as_zip(client: TestClient, app: main.FastAPI):
    alice, bob = join(client, app, "Alice"), join(client, app, "Bob")
    batch = send_batch(alice, [bob], [("a.bin", b"A" * 3_000_000), ("b.txt", b"bee"), ("c.txt", b"")])
    items = by_name(bob)
    chosen = [items["a.bin"]["id"], items["c.txt"]["id"]]
    assert bulk(bob, "accept", chosen).json() == {"done": 2, "skipped": 0}

    response = get_zip(bob, batch, chosen)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert archive.testzip() is None
    assert {n: archive.read(n) for n in archive.namelist()} == {
        "a.bin": b"A" * 3_000_000, "c.txt": b"",
    }
    # Delivered files are cleaned up; the one not picked is still waiting.
    assert list(by_name(bob)) == ["b.txt"]
    assert len(staged_files(app)) == 1
    assert app.state.active_downloads.snapshot() == set()


def test_zip_without_ids_takes_every_accepted_file(client: TestClient, app: main.FastAPI):
    alice, bob = join(client, app, "Alice"), join(client, app, "Bob")
    batch = send_batch(alice, [bob], [("a.txt", b"1"), ("b.txt", b"2"), ("c.txt", b"3")])
    items = by_name(bob)
    assert get_zip(bob, batch).status_code == 410  # nothing accepted yet
    bulk(bob, "accept", [items["a.txt"]["id"], items["b.txt"]["id"]])
    archive = zipfile.ZipFile(io.BytesIO(get_zip(bob, batch).content))
    assert sorted(archive.namelist()) == ["a.txt", "b.txt"]


def test_zip_and_bulk_are_limited_to_the_recipient(client: TestClient, app: main.FastAPI):
    alice, bob, eve = (join(client, app, n) for n in ("Alice", "Bob", "Eve"))
    batch = send_batch(alice, [bob], [("a.txt", b"1"), ("b.txt", b"2")])
    ids = [t["id"] for t in bob.state()["incoming"]]
    for outsider in (alice, eve):
        assert bulk(outsider, "accept", ids).status_code == 403
        assert bulk(outsider, "decline", ids).status_code == 403
    assert get_zip(bob, batch, ids).status_code == 410  # still needs accepting
    bulk(bob, "accept", ids)
    for outsider in (alice, eve):
        assert get_zip(outsider, batch, ids).status_code == 410
        assert get_zip(outsider, batch).status_code == 410
    assert client.get(f"/api/batches/{batch}/zip").status_code == 401
    assert len(bob.state()["incoming"]) == 2


def test_zip_leaves_other_recipients_alone(client: TestClient, app: main.FastAPI):
    alice, bob, carol = (join(client, app, n) for n in ("Alice", "Bob", "Carol"))
    batch = send_batch(alice, [bob, carol], [("a.txt", b"1"), ("b.txt", b"2")])
    bulk(bob, "accept", [t["id"] for t in bob.state()["incoming"]])
    assert get_zip(bob, batch).status_code == 200
    assert len(staged_files(app)) == 2
    assert {t["status"] for t in carol.state()["incoming"]} == {"pending"}


def test_bulk_skips_files_already_handled(client: TestClient, app: main.FastAPI):
    alice, bob = join(client, app, "Alice"), join(client, app, "Bob")
    send_batch(alice, [bob], [("a.txt", b"1"), ("b.txt", b"2")])
    items = by_name(bob)
    ids = [items["a.txt"]["id"], items["b.txt"]["id"]]
    alice.cancel(ids[0])
    assert bulk(bob, "accept", ids).json() == {"done": 1, "skipped": 1}
    assert bulk(bob, "decline", ids).json() == {"done": 0, "skipped": 2}
    assert bulk(bob, "accept", []).status_code == 422
    assert bulk(bob, "delete", ids).status_code == 422
    assert bulk(bob, "accept", ["nope"]).status_code == 404


def test_expired_batch_cannot_be_accepted_or_zipped(client: TestClient, app: main.FastAPI, monkeypatch):
    alice, bob = join(client, app, "Alice"), join(client, app, "Bob")
    batch = send_batch(alice, [bob], [("a.txt", b"1"), ("b.txt", b"2")])
    ids = [t["id"] for t in bob.state()["incoming"]]
    bulk(bob, "accept", ids[:1])
    clock = time.time
    monkeypatch.setattr(main.time, "time", lambda: clock() + 601)
    assert bulk(bob, "accept", ids[1:]).json() == {"done": 0, "skipped": 1}
    assert get_zip(bob, batch, ids[:1]).status_code == 410


def test_zip_names_are_unique_and_extractable():
    assert main.zip_entry_names(
        ["IMG.jpg", "img.JPG", "IMG.jpg", "a:b?.txt", "con.txt", "IMG (2).jpg"]
    ) == ["IMG.jpg", "img (2).JPG", "IMG (3).jpg", "a_b_.txt", "_con.txt", "IMG (2) (2).jpg"]


def test_unanswered_files_are_deleted_after_ten_minutes(tmp_path: Path, monkeypatch):
    """With the default timeout, and by the background cleanup alone."""
    app = make_app(
        tmp_path, cleanup_interval=0.05, transfer_timeout=Settings().transfer_timeout
    )
    clock, offset = time.time, {"s": 0.0}
    monkeypatch.setattr(main.time, "time", lambda: clock() + offset["s"])
    with TestClient(app) as client:
        alice, bob = join(client, app, "Alice"), join(client, app, "Bob")
        send_batch(alice, [bob], [("a.txt", b"1"), ("b.txt", b"2"), ("c.txt", b"3")])
        items = by_name(bob)
        bulk(bob, "accept", [items["a.txt"]["id"]])
        bob.download(items["a.txt"]["id"])

        offset["s"] = 9 * 60 + 50
        time.sleep(0.3)
        assert len(staged_files(app)) == 2
        assert set(by_name(bob)) == {"b.txt", "c.txt"}

        offset["s"] = 10 * 60 + 1
        deadline = clock() + 10
        while staged_files(app) and clock() < deadline:
            time.sleep(0.02)
        assert staged_files(app) == []
        assert bob.state()["incoming"] == []
        history = {h["file"]["name"]: h["status"] for h in bob.state()["history"]}
        assert history == {"a.txt": "downloaded", "b.txt": "expired", "c.txt": "expired"}


def test_someone_elses_download_does_not_keep_an_offer_open(client: TestClient, app: main.FastAPI):
    alice, bob, carol = (join(client, app, n) for n in ("Alice", "Bob", "Carol"))
    send_single(alice, [bob, carol])
    bobs, carols = (d.state()["incoming"][0]["id"] for d in (bob, carol))
    bob.accept(bobs)
    store, active = app.state.store, app.state.active_downloads
    active.add(store.get_transfer(bobs)["file_id"])  # Bob is mid-download
    store.expire_overdue(time.time() + 601, active)
    assert store.get_transfer(carols)["status"] == "expired"
    assert store.get_transfer(bobs)["status"] == "accepted"
    assert len(staged_files(app)) == 1


# ---------------------------------------------------------------------------
# Stop button
# ---------------------------------------------------------------------------


def test_only_the_host_can_stop_the_server(client: TestClient, app: main.FastAPI):
    calls = []
    host, phone = join_host(client, app), join(client, app, "Phone")
    assert host.state()["room"]["can_stop"] is False
    assert host.req("POST", "/api/admin/stop").status_code == 409
    app.state.request_stop = lambda: calls.append(1)
    assert host.state()["room"]["can_stop"] is True
    assert phone.req("POST", "/api/admin/stop").status_code == 403
    assert client.post("/api/admin/stop").status_code == 401
    foreign = host.req("POST", "/api/admin/stop", headers={"Origin": "http://evil.example"})
    assert foreign.status_code == 403
    assert calls == []
    assert host.req("POST", "/api/admin/stop").status_code == 200
    assert calls == [1]


# ---------------------------------------------------------------------------
# Saving to iPhone Photos
# ---------------------------------------------------------------------------


def test_keep_holds_the_file_until_it_is_saved(client: TestClient, app: main.FastAPI):
    alice, bob, eve = (join(client, app, n) for n in ("Alice", "Bob", "Eve"))
    send_single(alice, [bob], payload=b"jpeg", name="a.jpg", mime="image/jpeg")
    transfer_id = bob.state()["incoming"][0]["id"]
    url = f"/api/transfers/{transfer_id}/download?keep=1"
    assert bob.req("GET", url).status_code == 409  # accepting still comes first
    assert bulk(bob, "saved", [transfer_id]).json() == {"done": 0, "skipped": 1}

    bob.accept(transfer_id)
    for _ in range(2):
        assert bob.req("GET", url).content == b"jpeg"
    assert bob.state()["incoming"][0]["status"] == "accepted"
    assert bulk(eve, "saved", [transfer_id]).status_code == 403
    assert bulk(bob, "saved", [transfer_id]).json() == {"done": 1, "skipped": 0}
    assert staged_files(app) == []
    assert alice.state()["history"][0]["status"] == "downloaded"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_https_shares_the_session_and_stops_with_the_server(tmp_path: Path):
    port = free_port()
    app = make_app(tmp_path, host="127.0.0.1", https_port=port)
    with live_server(app) as client:
        phone = join(client, app, "Phone")
        assert phone.state()["https_port"] == port
        trust = ssl.create_default_context(cafile=str(tmp_path / "certs" / "cert.pem"))
        with httpx.Client(base_url=f"https://127.0.0.1:{port}", verify=trust) as secure:
            response = secure.get(
                "/api/state", headers={"Cookie": f"{COOKIE}={phone.token}"}
            )
            assert response.json()["me"]["id"] == phone.id
    main.ensure_port_free("127.0.0.1", port)


def test_server_works_without_https(tmp_path: Path, capsys):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        app = make_app(tmp_path, host="127.0.0.1", https_port=other.getsockname()[1])
        with live_server(app) as client:
            assert join(client, app, "Phone").state()["https_port"] is None
    assert "Photos is off" in capsys.readouterr().err


def test_certificate_is_reused_until_the_address_changes(tmp_path: Path):
    cert, key = net.ensure_certificate(tmp_path, ["192.168.1.5"])
    first = cert.read_bytes()
    net.ensure_certificate(tmp_path, ["192.168.1.5"])
    assert cert.read_bytes() == first
    net.ensure_certificate(tmp_path, ["192.168.1.6"])
    second = cert.read_bytes()
    assert second != first
    key.write_text("damaged")
    net.ensure_certificate(tmp_path, ["192.168.1.6"])
    assert cert.read_bytes() != second


# ---------------------------------------------------------------------------
# Sounds from the PC, and reloading outdated tabs
# ---------------------------------------------------------------------------


def test_only_the_host_can_make_the_pc_chime(client: TestClient, app: main.FastAPI, monkeypatch):
    played = []
    monkeypatch.setattr(main.sounds, "available", True)
    monkeypatch.setattr(main.sounds, "play", played.append)
    host, phone = join_host(client, app), join(client, app, "Phone")
    chime = lambda device, kind: device.req("POST", "/api/admin/chime", json={"kind": kind})
    assert host.state()["room"]["can_chime"] is True
    assert chime(phone, "file").status_code == 403
    assert chime(host, "siren").status_code == 422
    assert played == []
    assert chime(host, "file").json() == {"ok": True}
    assert played == ["file"]


def test_pc_chimes_are_valid_distinct_sounds():
    import wave

    join_wav, file_wav = (main.sounds.chime_wav(k) for k in ("join", "file"))
    assert join_wav != file_wav
    for data in (join_wav, file_wav):
        with wave.open(io.BytesIO(data)) as sound:
            assert 0.5 < sound.getnframes() / sound.getframerate() < 2
            assert max(memoryview(sound.readframes(sound.getnframes())).cast("h")) > 5000


def test_page_and_state_agree_on_the_version(client: TestClient, app: main.FastAPI):
    version = join(client, app, "Phone").state()["version"]
    assert version and f'data-version="{version}"' in client.get("/").text
