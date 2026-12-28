"""Read-only HTTP banner fingerprinting for unknown LAN hosts.

When discovery finds a host that is NOT in the registry, we try to guess its
device family with a strictly read-only banner grab: a plain ``GET /`` on the
open HTTP(S) port, at most ~8 KB read, bounded by a timeout. Nothing else is
ever sent (no control commands, no writes) and every error is swallowed — the
caller gets a low-confidence result instead of an exception.

Deliberately free of Home Assistant imports and third-party HTTP libraries
(stdlib ``asyncio`` + ``ssl`` only) so it can be unit-tested offline
(see ``tests/test_fingerprint.py``).
"""
from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass, field
from typing import Iterable

_LOGGER = logging.getLogger(__name__)

#: Ports on which we attempt an HTTP banner grab (only if open).
BANNER_PORTS: tuple[int, ...] = (80, 443)

#: Hard cap for the banner read (a few KB is plenty for a signature).
MAX_BANNER_BYTES = 8192

#: Default per-host timeout for connect + send + read.
DEFAULT_TIMEOUT = 2.0

GET_REQUEST = "GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"


@dataclass
class FingerprintResult:
    """Outcome of fingerprinting one host (never raises, always complete)."""

    family_hint: str | None = None
    confidence: str = "low"  # one of: "high", "medium", "low"
    evidence: list[str] = field(default_factory=list)

    def to_dict(self, ip: str, ports: Iterable[int] | None = None) -> dict:
        """JSON-serializable summary (used by the engine's pending list)."""
        return {
            "ip": ip,
            "ports": sorted(int(p) for p in (ports or ())),
            "family_hint": self.family_hint,
            "confidence": self.confidence,
            "evidence": list(self.evidence),
        }


# ---------------------------------------------------------------------------
# Signature table (data-driven: extend by appending BannerSignature rows)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BannerSignature:
    """One family signature: needle substrings matched case-insensitively."""

    family: str
    needles: tuple[str, ...]


#: Banner (header/body) signatures, checked in order. Lowercase needles.
BANNER_SIGNATURES: tuple[BannerSignature, ...] = (
    BannerSignature("shelly", ("shelly",)),
    BannerSignature("tuya", ("tuya",)),
    BannerSignature("meross", ("meross",)),
    BannerSignature(
        "camera", ("dahua", "tapo", "luwia", "avtech")
    ),
    BannerSignature(
        "energy", ("fronius", "solar_api", "keba")
    ),
    BannerSignature(
        "climate", ("luxtronik", "dyson", "miele")
    ),
    BannerSignature(
        "infra",
        (
            "synology",
            "dsm",
            "ubiquiti",
            "unifi",
            "avm",
            "fritz!",
            "american power",
            "apc",
            "tp-link",
        ),
    ),
)


def classify_ports(ports: Iterable[int]) -> tuple[str | None, str]:
    """Port-only family heuristic (no banner needed). Pure + unit-testable.

    Returns ``(family_hint, confidence)``; ``(None, "low")`` when the open
    ports carry no usable hint.
    """
    port_set = {int(p) for p in ports}
    if 6668 in port_set:  # Tuya-specific local port
        return ("tuya", "high")
    if 554 in port_set:  # RTSP -> IP camera
        return ("camera", "medium")
    if 1883 in port_set:  # MQTT -> often Meross (weak signal)
        return ("meross", "low")
    return (None, "low")


# ---------------------------------------------------------------------------
# Banner grabbing (raw asyncio streams, stdlib only)
# ---------------------------------------------------------------------------


def _insecure_ssl_context() -> ssl.SSLContext:
    """TLS client context that accepts self-signed certs (local devices)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def _grab_banner(ip: str, port: int, timeout: float) -> str:
    """Send one read-only ``GET /`` to *ip*:*port* and return the banner.

    Never raises: any connect/send/read error yields an empty string.
    """
    writer = None
    try:
        if port == 443:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    ip, port, ssl=_insecure_ssl_context(), server_hostname=ip
                ),
                timeout,
            )
        else:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout
            )
        writer.write(GET_REQUEST.format(host=ip).encode("ascii"))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(MAX_BANNER_BYTES), timeout)
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - banner grab must never raise
        _LOGGER.debug("Banner grab %s:%s failed: %s", ip, port, err)
        return ""
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001 - closing must not fail
                pass
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def fingerprint_host(
    ip: str,
    ports: Iterable[int],
    timeout: float = DEFAULT_TIMEOUT,
) -> FingerprintResult:
    """Fingerprint *ip* from its open *ports* via a read-only banner grab.

    Grabs HTTP banners on open ports 80/443, matches them (case-insensitive)
    against :data:`BANNER_SIGNATURES` and falls back to the port-only
    heuristic. NEVER raises — on any failure a low-confidence result is
    returned. Only ``GET /`` is ever sent (read-only, no control commands).
    """
    port_set = {int(p) for p in ports}
    web_ports = sorted(port_set.intersection(BANNER_PORTS))

    banners: list[str] = []
    for port in web_ports:
        banner = await _grab_banner(ip, port, timeout)
        if banner:
            banners.append(banner.lower())

    evidence: list[str] = []
    text = "\n".join(banners)
    port_label = "/".join(str(p) for p in web_ports) or "n/a"

    best_family: str | None = None
    best_confidence = "low"
    for signature in BANNER_SIGNATURES:
        hits = [needle for needle in signature.needles if needle in text]
        if not hits:
            continue
        evidence.append(f"banner on port {port_label} matches {hits[0]!r}")
        # banner matches are high confidence; first table entry wins
        if best_family is None:
            best_family, best_confidence = signature.family, "high"

    if best_family is None:
        family, confidence = classify_ports(port_set)
        if family is not None:
            best_family, best_confidence = family, confidence
            evidence.append(f"port-only hint: {confidence} -> {family}")

    if best_family is None:
        # no match: evidence lists the open ports
        evidence.extend(f"open port {port}" for port in sorted(port_set))

    return FingerprintResult(
        family_hint=best_family,
        confidence=best_confidence,
        evidence=evidence,
    )