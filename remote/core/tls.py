"""Optional local HTTPS support with cached self-signed SAN certificates."""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import os
import socket
from pathlib import Path

logger = logging.getLogger(__name__)


def detect_local_lan_ips() -> list[str]:
    """Discover local non-loopback IPv4 addresses for SANs and startup URL display."""
    found: list[str] = []

    def _add(addr: str) -> None:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return
        if ip.version == 4 and not ip.is_loopback and not ip.is_link_local:
            s = str(ip)
            if s not in found:
                found.append(s)

    # 1. Primary default-route interface probe (no packets actually sent on UDP connect)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            _add(sock.getsockname()[0])
    except OSError:
        pass

    # 2. All local IPv4 addresses bound to hostname
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    return found


def _cert_is_valid_for_ips(cert_path: Path, required_ips: set[str]) -> bool:
    """Return True if an existing PEM certificate is valid (>24h left) and covers all IPs."""
    try:
        from cryptography import x509  # type: ignore[import-not-found]
    except ImportError:
        return False

    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        now = dt.datetime.now(dt.UTC)
        if cert.not_valid_after_utc <= now + dt.timedelta(hours=24):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        existing_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
        return required_ips.issubset(existing_ips)
    except (OSError, ValueError, x509.ExtensionNotFound):
        return False


def ensure_self_signed_cert(
    cert_dir: Path,
    *,
    extra_ips: list[str] | None = None,
    valid_days: int = 365,
) -> tuple[Path, Path]:
    """Return `(cert_path, key_path)` for a cached self-signed SAN certificate.

    Generates an RSA-2048 X.509 certificate covering `localhost`, `127.0.0.1`, `::1`,
    local hostname, and detected LAN IPv4 addresses. Reuses existing valid certs so
    mobile browsers do not see a changed fingerprint on every restart.
    """
    try:
        from cryptography import x509  # type: ignore[import-not-found]
        from cryptography.hazmat.primitives import (  # type: ignore[import-not-found]
            hashes,
            serialization,
        )
        from cryptography.hazmat.primitives.asymmetric import rsa  # type: ignore[import-not-found]
        from cryptography.x509.oid import (  # type: ignore[import-not-found]
            ExtendedKeyUsageOID,
            NameOID,
        )
    except ImportError as exc:
        raise RuntimeError(
            "`cryptography` is required for --https-self-signed. "
            "Install audio extras (`pip install -e '.[audio]'`) or supply "
            "`--ssl-certfile` and `--ssl-keyfile`."
        ) from exc

    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "selfsigned.crt"
    key_path = cert_dir / "selfsigned.key"

    lan_ips = detect_local_lan_ips()
    ip_strings: list[str] = ["127.0.0.1", "::1"]
    for ip in [*lan_ips, *(extra_ips or [])]:
        if ip and ip not in ip_strings:
            ip_strings.append(ip)

    required_v4 = {ip for ip in ip_strings if ":" not in ip}
    if cert_path.exists() and key_path.exists() and _cert_is_valid_for_ips(cert_path, required_v4):
        return cert_path, key_path

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    hostname = socket.gethostname().strip()
    dns_names: list[str] = ["localhost", "rt95-remote.local"]
    if hostname and hostname not in dns_names:
        dns_names.append(hostname)
        local_host = f"{hostname}.local"
        if local_host not in dns_names:
            dns_names.append(local_host)

    san_entries: list[x509.GeneralName] = [x509.DNSName(name) for name in dns_names]
    for ip_str in ip_strings:
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(ip_str)))
        except ValueError:
            continue

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "rt95-remote.local"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "RT95 Remote Local Dev"),
        ]
    )
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=valid_days))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=True,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )

    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )

    cert_tmp = cert_path.with_name(f"{cert_path.name}.tmp")
    key_tmp = key_path.with_name(f"{key_path.name}.tmp")
    try:
        cert_tmp.write_bytes(cert_pem)
        key_tmp.write_bytes(key_pem)
        os.replace(cert_tmp, cert_path)
        os.replace(key_tmp, key_path)
    except OSError:
        cert_tmp.unlink(missing_ok=True)
        key_tmp.unlink(missing_ok=True)
        raise

    logger.info(
        "Generated self-signed TLS certificate at %s (SAN IPs: %s)",
        cert_path,
        ", ".join(ip_strings),
    )
    return cert_path, key_path


def format_startup_urls(host: str, port: int, *, https: bool) -> list[str]:
    """Format user-friendly reachable URLs for terminal output on server startup."""
    scheme = "https" if https else "http"
    if host in ("0.0.0.0", "::", ""):
        urls = [f"{scheme}://localhost:{port}/"]
        for ip in detect_local_lan_ips():
            urls.append(f"{scheme}://{ip}:{port}/")
        return urls
    if host in ("127.0.0.1", "localhost"):
        return [f"{scheme}://localhost:{port}/"]
    return [f"{scheme}://{host}:{port}/"]
