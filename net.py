"""Networking helpers: LAN address detection and QR code generation."""

from __future__ import annotations

import datetime
import ipaddress
import socket
import sys
from io import StringIO
from pathlib import Path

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


def ensure_certificate(folder: Path, hosts: list[str]) -> tuple[Path, Path]:
    """Self-signed certificate covering ``hosts``; returns (cert, key) paths.

    Reused between runs so a phone that accepted it once is not asked again,
    and replaced when the PC's address changes or it is about to expire.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    names: list[x509.GeneralName] = []
    for host in dict.fromkeys([*hosts, "127.0.0.1", "localhost"]):
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            names.append(x509.DNSName(host))

    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)
    try:
        current = x509.load_pem_x509_certificate(cert_path.read_bytes())
        covered = current.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        key = serialization.load_pem_private_key(key_path.read_bytes(), None)
        if (
            all(name in covered for name in names)
            and current.not_valid_after_utc > now + 7 * day
            and key.public_key() == current.public_key()
        ):
            return cert_path, key_path
    except (OSError, ValueError, x509.ExtensionNotFound):
        pass  # missing or damaged: make a new one

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "WiFi File Sender")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - day)
        .not_valid_after(now + 390 * day)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    folder.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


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
