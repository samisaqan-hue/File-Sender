"""Tests for the Windows desktop app (everything except the icon itself)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import desktop
from config import Settings, load_settings


@pytest.fixture()
def port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def controller(tmp_path: Path, port: int):
    controller = desktop.ServerController(
        lambda: Settings(
            host="127.0.0.1",
            port=port,
            https_port=0,
            storage_dir=tmp_path / "storage",
            db_path=tmp_path / "image-drop.db",
        )
    )
    yield controller
    controller.stop()


def sign_in(host_page: str) -> int:
    base, token = host_page.split("/?host=")
    return httpx.post(f"{base}/api/join-host", json={"token": token}).status_code


def test_start_stop_and_start_again(controller, port):
    url = f"http://127.0.0.1:{port}"
    assert not controller.running and controller.pin == ""
    controller.start()
    controller.start()  # harmless when already running
    assert controller.running and len(controller.pin) == 6
    assert desktop.is_image_drop(url)

    controller.stop()
    assert not controller.running and controller.pin == ""
    assert not desktop.is_image_drop(url)

    controller.start()
    assert desktop.is_image_drop(url)


def test_host_page_can_be_opened_repeatedly(controller):
    controller.start()
    first = controller.host_page
    assert sign_in(first) == 200
    assert sign_in(first) == 401
    assert sign_in(controller.host_page) == 200


def test_busy_port_is_reported_and_recoverable(controller, port):
    with socket.socket() as other:
        other.bind(("127.0.0.1", port))
        other.listen()
        with pytest.raises(RuntimeError, match="already in use"):
            controller.start()
        assert not controller.running
    controller.start()
    assert controller.running


def test_local_url_matches_listen_address():
    assert desktop.local_url(Settings(port=1)) == "http://127.0.0.1:1"
    assert desktop.local_url(Settings(host="192.168.1.5", port=1)) == "http://192.168.1.5:1"


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@windows_only
def test_only_one_copy_runs():
    name = "image-drop-test-single"
    assert desktop.claim_single_instance(name)
    code = f"import desktop, sys; sys.exit(not desktop.claim_single_instance({name!r}))"
    other = subprocess.run([sys.executable, "-c", code], cwd=desktop.BASE_DIR)
    assert other.returncode == 1


@windows_only
def test_shortcut_points_at_the_app(tmp_path: Path):
    folder = tmp_path / "O\u2019Neil's $(folder)"
    folder.mkdir()
    (link,) = desktop.install_shortcut(folder)
    assert link.parent == folder and link.is_file()
    read = (
        "$l=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LINK);"
        "$l.TargetPath; $l.Arguments"
    )
    target, arguments = subprocess.run(
        ["powershell", "-NoProfile", "-Command", read],
        env={**os.environ, "LINK": str(link)}, capture_output=True, text=True,
    ).stdout.splitlines()
    assert target.lower().endswith("pythonw.exe")
    assert Path(arguments.strip('"')) == Path(desktop.__file__).resolve()


# ---------------------------------------------------------------------------
# What a person sees on launch
# ---------------------------------------------------------------------------


@pytest.fixture()
def seen(monkeypatch, port):
    """Record message boxes and opened pages instead of showing them."""
    record = {"errors": [], "pages": []}
    monkeypatch.setattr(desktop, "show_error", record["errors"].append)
    monkeypatch.setattr(desktop.webbrowser, "open", record["pages"].append)
    monkeypatch.setattr(desktop, "load_settings", lambda: Settings(host="127.0.0.1", port=port))
    return record


def test_missing_packages_are_explained(monkeypatch, seen):
    monkeypatch.setitem(sys.modules, "pystray", None)
    assert desktop.run_tray(open_browser=True) == 1
    assert "pip install -r requirements.txt" in seen["errors"][0]


@windows_only
def test_second_launch_opens_the_running_copy(monkeypatch, seen, controller, port):
    controller.start()
    monkeypatch.setattr(desktop, "claim_single_instance", lambda name: False)
    assert desktop.run_tray(open_browser=True) == 0
    assert seen == {"errors": [], "pages": [f"http://127.0.0.1:{port}"]}


@windows_only
def test_second_launch_while_stopped_points_at_the_icon(monkeypatch, seen):
    monkeypatch.setattr(desktop, "claim_single_instance", lambda name: False)
    monkeypatch.setattr(desktop.time, "sleep", lambda _: None)
    monkeypatch.setattr(desktop, "is_image_drop", lambda url: False)
    assert desktop.run_tray(open_browser=True) == 0
    assert "choose Start" in seen["errors"][0] and not seen["pages"]


@windows_only
def test_bad_pin_is_explained(monkeypatch, seen):
    monkeypatch.setattr(desktop, "load_settings", load_settings)
    monkeypatch.setenv("IMAGEDROP_PIN", "letters")
    assert desktop.run_tray(open_browser=True) == 1
    assert "4 to 6 digits" in seen["errors"][0]


@windows_only
def test_relaunch_uses_the_program_the_firewall_knows(monkeypatch):
    calls = []
    monkeypatch.setattr(desktop.subprocess, "Popen", lambda args, **kw: calls.append((args, kw)))
    assert desktop.run(["--no-browser"]) == 0
    (args, options), = calls
    assert Path(args[0]).name == "python.exe"
    assert args[2:] == ["--tray", "--no-browser"]
    assert options["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_stop_button_on_the_page_stops_the_server(controller, port):
    controller.start()
    base, token = controller.host_page.split("/?host=")
    with httpx.Client(base_url=base) as page:
        page.post("/api/join-host", json={"token": token})
        assert page.post("/api/admin/stop").json() == {"ok": True}
    deadline = time.time() + 10
    while controller.running and time.time() < deadline:
        time.sleep(0.05)
    assert not controller.running
    assert not desktop.is_image_drop(f"http://127.0.0.1:{port}")
