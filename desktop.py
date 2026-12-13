"""Desktop app for image-drop: an icon near the clock, no terminal window.

Run:      .venv\\Scripts\\python desktop.py
Shortcut: .venv\\Scripts\\python desktop.py --install-shortcut
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

import uvicorn

import main
from config import BASE_DIR, Settings, load_settings

APP_NAME = "WiFi File Sender"
LOG_PATH = BASE_DIR / "image-drop.log"
ICON_PATH = BASE_DIR / "assets" / "icon.ico"


class ServerController:
    """Starts and stops the web server on a background thread."""

    def __init__(self, make_settings: Callable[[], Settings] = load_settings):
        self._make_settings = make_settings
        # Called when the host presses "Stop server" on the page.
        self.on_stop_request: Callable[[], None] = self.stop
        self._lock = threading.RLock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._app = None

    @property
    def running(self) -> bool:
        return bool(
            self._thread
            and self._thread.is_alive()
            and self._server
            and self._server.started
        )

    @property
    def pin(self) -> str:
        return self._app.state.pin if self.running else ""

    @property
    def host_page(self) -> str:
        """Link that signs this PC in. The token renews itself after each use."""
        return f"{local_url(self._app.state.settings)}/?host={self._app.state.host_token}"

    def start(self) -> None:
        """Start the server; raises RuntimeError or ValueError with the reason."""
        with self._lock:
            if self.running:
                return
            settings = self._make_settings()
            settings.banner = False  # no terminal to print it to
            main.ensure_port_free(settings.host, settings.port)
            self._app = main.create_app(settings)
            # Stopping waits for running requests, including the one asking.
            self._app.state.request_stop = lambda: threading.Thread(
                target=self.on_stop_request, daemon=True
            ).start()
            self._server = uvicorn.Server(
                uvicorn.Config(
                    self._app,
                    host=settings.host,
                    port=settings.port,
                    log_level="info",
                    access_log=False,
                    # Do not let an unfinished download block "Stop".
                    timeout_graceful_shutdown=3,
                )
            )
            self._thread = threading.Thread(target=self._server.run, daemon=True)
            self._thread.start()
            while self._thread.is_alive() and not self._server.started:
                time.sleep(0.05)
            if not self.running:
                raise RuntimeError(f"The server could not start. See {LOG_PATH}")

    def stop(self) -> None:
        with self._lock:
            if self._server and self._thread:
                self._server.should_exit = True
                self._thread.join(timeout=15)


def local_url(settings: Settings) -> str:
    """Address of the server as seen from this PC."""
    host = "127.0.0.1" if settings.host in ("", "0.0.0.0") else settings.host
    return f"http://{host}:{settings.port}"


def is_image_drop(url: str) -> bool:
    # This PC's own server must never be looked up through a system proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2) as response:
            return b"<title>image-drop</title>" in response.read(4096)
    except (OSError, ValueError):
        return False


def show_error(text: str) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x10)
    else:
        print(text, file=sys.stderr)


_mutex = None


def claim_single_instance(name: str) -> bool:
    """False when another copy of the desktop app already holds ``name``."""
    global _mutex
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _mutex = kernel32.CreateMutexW(None, False, f"Local\\{name}")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def draw_icon(active: bool = True, size: int = 64):
    """The web app's logo: blue while running, grey while stopped."""
    from PIL import Image, ImageDraw

    scale = size / 32
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, size - 1, size - 1), 8 * scale, fill="#4f8cff" if active else "#7a8596"
    )
    width = max(1, round(2.6 * scale))
    for points in (
        [(16, 7), (16, 19)], [(11, 14), (16, 19), (21, 14)], [(9, 24), (23, 24)]
    ):
        draw.line([(x * scale, y * scale) for x, y in points], "white", width, "curve")
    return image


def run_tray(open_browser: bool) -> int:
    try:
        import PIL  # noqa: F401 - needed by draw_icon
        import pystray
    except ImportError:
        show_error(
            "The desktop app needs two more packages. In the project folder, run:"
            "\n\n.venv\\Scripts\\python -m pip install -r requirements.txt"
        )
        return 1

    try:
        settings = load_settings()
    except ValueError as exc:
        show_error(str(exc))
        return 1
    url = local_url(settings)

    if not claim_single_instance(f"image-drop-{settings.port}"):
        # The first copy may still be starting.
        for _ in range(20):
            if is_image_drop(url):
                break
            time.sleep(0.25)
        show_running_copy(url, open_browser)
        return 0

    controller = ServerController()
    try:
        controller.start()
    except (RuntimeError, ValueError, OSError) as exc:
        if is_image_drop(url):  # e.g. started from a terminal
            show_running_copy(url, open_browser)
            return 0
        show_error(str(exc))
        return 1

    def refresh(icon) -> None:
        icon.icon = draw_icon(controller.running)
        icon.title = f"{APP_NAME} - " + (
            f"PIN {controller.pin}" if controller.running else "stopped"
        )
        icon.update_menu()

    def open_page(icon=None, item=None) -> None:
        if controller.running:
            webbrowser.open(controller.host_page)

    def in_background(work):
        # Menu callbacks run on the icon's own thread; keep it responsive.
        def run(icon, item):
            threading.Thread(target=work, args=(icon,), daemon=True).start()

        return run

    def start(icon) -> None:
        try:
            controller.start()
        except (RuntimeError, ValueError, OSError) as exc:
            show_error(str(exc))
        refresh(icon)
        # A restart signs everyone out, so sign this PC in again.
        open_page()

    def stop(icon) -> None:
        controller.stop()
        refresh(icon)

    def quit_app(icon) -> None:
        controller.stop()
        icon.stop()

    def ready(icon) -> None:
        # Quit completely, so opening the shortcut again simply starts it.
        controller.on_stop_request = lambda: quit_app(icon)
        icon.visible = True
        refresh(icon)
        if open_browser:
            open_page()

    item = pystray.MenuItem
    pystray.Icon(
        "image-drop",
        draw_icon(),
        APP_NAME,
        pystray.Menu(
            item(
                lambda _: f"Running - PIN {controller.pin}"
                if controller.running
                else "Stopped",
                None,
                enabled=False,
            ),
            item("Open", open_page, default=True, enabled=lambda _: controller.running),
            pystray.Menu.SEPARATOR,
            item("Start", in_background(start), visible=lambda _: not controller.running),
            item("Stop", in_background(stop), visible=lambda _: controller.running),
            item("Quit", in_background(quit_app)),
        ),
    ).run(setup=ready)
    return 0


def show_running_copy(url: str, open_browser: bool) -> None:
    if not is_image_drop(url):
        show_error(
            f"{APP_NAME} is already open. Right-click its icon near the clock "
            "(it may be behind the ^ arrow) and choose Start."
        )
    elif open_browser:
        webbrowser.open(url)


def relaunch_hidden(arguments: list[str]) -> None:
    """Continue in a process without a window, independent of this terminal.

    This uses python.exe rather than pythonw.exe on purpose: Windows Firewall
    rules are per program, and python.exe is the one people have allowed.
    """
    python = Path(sys.executable).with_name("python.exe")
    subprocess.Popen(
        [str(python), str(Path(__file__).resolve()), "--tray", *arguments],
        cwd=BASE_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


_SHORTCUT_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$shell = New-Object -ComObject WScript.Shell
if ($env:LINK_FOLDER) { $folders = @($env:LINK_FOLDER) }
else { $folders = @($shell.SpecialFolders('Desktop'), $shell.SpecialFolders('Programs')) }
foreach ($folder in $folders) {
    $link = $shell.CreateShortcut((Join-Path $folder $env:LINK_NAME))
    $link.TargetPath = $env:LINK_TARGET
    $link.Arguments = '"' + $env:LINK_SCRIPT + '"'
    $link.WorkingDirectory = $env:LINK_WORKDIR
    $link.IconLocation = $env:LINK_ICON
    $link.Save()
    $link.FullName
}
"""


def install_shortcut(folder: Path | None = None) -> list[Path]:
    """Create shortcuts on the desktop and in the Start menu (or in ``folder``).

    Paths travel as environment variables, so no character in them can be
    mistaken for PowerShell syntax.
    """
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", _SHORTCUT_SCRIPT],
        env={
            **os.environ,
            "LINK_FOLDER": str(folder or ""),
            "LINK_NAME": f"{APP_NAME}.lnk",
            "LINK_TARGET": str(Path(sys.executable).with_name("pythonw.exe")),
            "LINK_SCRIPT": str(Path(__file__).resolve()),
            "LINK_WORKDIR": str(BASE_DIR),
            "LINK_ICON": str(ICON_PATH),
        },
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "Could not create the shortcut")
    return [Path(line) for line in result.stdout.splitlines() if line.strip()]


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} desktop app")
    parser.add_argument("--install-shortcut", action="store_true",
                        help="add shortcuts to the desktop and Start menu")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the page on launch")
    parser.add_argument("--tray", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args(argv)

    if sys.platform != "win32":
        print("The desktop app is for Windows. Use main.py instead.")
        return 1
    if options.install_shortcut:
        for path in install_shortcut():
            print(f"Created {path}")
        return 0
    if not options.tray:
        relaunch_hidden(["--no-browser"] if options.no_browser else [])
        return 0

    sys.stdout = sys.stderr = open(  # noqa: SIM115 - open for the whole run
        LOG_PATH, "a", encoding="utf-8", buffering=1
    )
    try:
        return run_tray(open_browser=not options.no_browser)
    except Exception as exc:  # nobody would see a traceback otherwise
        import traceback

        traceback.print_exc()
        show_error(f"{APP_NAME} stopped unexpectedly: {exc}\n\nDetails: {LOG_PATH}")
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
