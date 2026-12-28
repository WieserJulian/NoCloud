"""Read-only HTTP banner fingerprinting for unknown LAN hosts.

When discovery finds a host that is NOT in the registry, we try to guess its
device family with a strictly read-only banner grab: a plain ``GET /`` on the
open HTTP(S) port, at most ~8 KB read, bounded by a timeout AND by a hard
per-host wall-clock deadline (:data:`MAX_HOST_SECONDS`) that also covers
``drain``/close — a hung TCP stack can never stall the fingerprint batch.
Nothing else is ever sent (no control commands, no writes) and every error is
swallowed — the caller gets a low-confidence result instead of an exception.

Signature matching prefers HTTP *headers*: ambiguous needles (``dsm``,
``apc``, ``avm``) only count there, so HTML/JS body text cannot fake a
family match.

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

#: Hard wall-clock bound for ONE host (connect + send + read + drain + close
#: across all attempted ports). The per-attempt timeout bounds each single
#: ``await``, but ``drain``/close can still hang on a broken TCP stack — this
#: deadline bounds the whole grab. Callers passing a larger ``timeout`` get a
#: correspondingly larger deadline (see :func:`fingerprint_host`).
MAX_HOST_SECONDS = 5.0

#: Needles too short/ambiguous to trust outside HTTP headers — HTML/JS body
#: text can contain them by chance (e.g. minified JS mentioning "apc"). They
#: only match in the header block (see :func:`_split_banner`).
AMBIGUOUS_NEEDLES: frozenset = frozenset({"dsm", "apc", "avm"})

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


def _split_banner(text: str) -> tuple[str, str]:
    """Split a (lowercased) banner into ``(headers, body)``.

    The header block ends at the first blank line (``\\r\\n\\r\\n`` or
    ``\\n\\n``). Banners without a blank line (raw TCP services, not HTTP)
    are treated as headers entirely — there is no HTML/JS body to confuse.
    """
    for sep in ("\r\n\r\n", "\n\n"):
        idx = text.find(sep)
        if idx != -1:
            return text[:idx], text[idx + len(sep) :]
    return text, ""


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

    Grabs HTTP banners on open ports 80/443, matches them (case-insensitive,
    HEADERS FIRST — ambiguous needles like ``dsm``/``apc``/``avm`` only count
    in the header block) against :data:`BANNER_SIGNATURES` and falls back to
    the port-only heuristic.

    The whole grab for one host — connect, send, read, drain and close — is
    bounded by a single wall-clock deadline (:data:`MAX_HOST_SECONDS`, scaled
    up for larger caller timeouts) so one hung host can never stall the
    batch. NEVER raises — on any failure or deadline exceedance a
    low-confidence result is returned. Only ``GET /`` is ever sent
    (read-only, no control commands).
    """
    if timeout <= DEFAULT_TIMEOUT:
        deadline = MAX_HOST_SECONDS
    else:  # an explicit larger timeout is never truncated below 2 attempts
        deadline = 2.0 * timeout + 1.0
    try:
        return await asyncio.wait_for(_grab_and_classify(ip, ports, timeout), deadline)
    except asyncio.TimeoutError:
        _LOGGER.debug("Fingerprinting %s exceeded the %.1fs deadline", ip, deadline)
        return FingerprintResult(
            confidence="low",
            evidence=[f"host grab exceeded the {deadline:.1f}s deadline"],
        )
    except asyncio.CancelledError:
        raise


async def _grab_and_classify(
    ip: str, ports: Iterable[int], timeout: float
) -> FingerprintResult:
    """Banner grab + signature classification for one host (cancellable inner)."""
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

    def _scan(section: str, *, allow_ambiguous: bool) -> None:
        """Record signature hits in *section*; first table entry wins."""
        nonlocal best_family
        for signature in BANNER_SIGNATURES:
            hits = [
                needle
                for needle in signature.needles
                if needle in section
                and (allow_ambiguous or needle not in AMBIGUOUS_NEEDLES)
            ]
            if not hits:
                continue
            evidence.append(f"banner on port {port_label} matches {hits[0]!r}")
            if best_family is None:
                best_family = signature.family

    # headers first (they are device-generated, not user content); ambiguous
    # needles only count there, so HTML/JS body text cannot fake a match
    header_text, body_text = _split_banner(text)
    _scan(header_text, allow_ambiguous=True)
    if best_family is None:
        _scan(body_text, allow_ambiguous=False)

    if best_family is not None:
        # banner matches are high confidence
        best_confidence = "high"
    else:
        best_confidence = "low"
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