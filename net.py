"""Networking helpers: LAN address detection and QR code generation."""

from __future__ import annotations

import socket
import sys
from io import StringIO

import qrcode
import qrcode.image.svg


def lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 address.

    Uses the classic UDP-connect trick (no packets are actually sent) and
    falls back to enumerating local addresses for the hostname.
    """
    candidates: list[str] = []
    for target in ("8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((target, 80))
            candidates.append(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            candidates.append(addr)
    except OSError:
        pass

    for addr in candidates:
        if _is_private_ipv4(addr):
            return addr
    return candidates[0] if candidates else None


def _is_private_ipv4(addr: str) -> bool:
    parts = addr.split(".")
    if len(parts) != 4:
        return False
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return False
    if any(n < 0 or n > 255 for n in nums):
        return False
    if nums[0] == 10:
        return True
    if nums[0] == 172 and 16 <= nums[1] <= 31:
        return True
    if nums[0] == 192 and nums[1] == 168:
        return True
    if nums[0] == 169 and nums[1] == 254:
        return True
    return False


def room_url(ip: str | None, port: int) -> str:
    host = ip or "127.0.0.1"
    return f"http://{host}:{port}"


def qr_svg(data: str) -> bytes:
    """Render data as an SVG QR code."""
    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(data, image_factory=factory, box_size=12, border=2)
    return img.to_string()


def print_ascii_qr(data: str) -> None:
    """Print an ASCII QR to the console (best effort; never raises)."""
    try:
        qr = qrcode.QRCode(border=1)
        qr.add_data(data)
        qr.make(fit=True)
        qr.print_ascii(out=sys.stdout, invert=True)
        sys.stdout.flush()
    except Exception:
        pass


def qr_ascii_string(data: str) -> str:
    """ASCII QR as a string (used by tests)."""
    qr = qrcode.QRCode(border=1)
    qr.add_data(data)
    qr.make(fit=True)
    buf = StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()
