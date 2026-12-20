"""Offline photo inspection; never follow or return a QR payload.

``inspect_photo(bot, msg)`` returns (has_qr, fingerprint). An empty fingerprint
means *unknown*, including low-information images, not an allow decision. The
caller must decide whether to block unknowns. Only msg.photo is considered.

Fingerprints are ``ph1:<64-bit pHash hex>`` of EXIF-normalized luminance. Exact
matches group many resized/recompressed images; near matches require an upstream
Hamming-distance policy (typically <= 6 bits, not a guarantee of identity). They
are not content identifiers or suitable for authentication. Crops, borders,
rotation without EXIF, and substantial edits need not match.

At most two inspections per Python process; overload fails immediately. Each
inspection has an eight-second wall budget including Telegram I/O and child
startup. Native decoding runs in a killable subprocess with Linux CPU/address
space limits. No temporary files, QR text logging, or image persistence. The
standard public Telegram file endpoint is supported; custom/local Bot API file
servers deliberately fail closed to unknown rather than accessing arbitrary URLs.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

MAX_BYTES = 4 * 1024 * 1024
MAX_PIXELS = 6_000_000
MAX_EDGE = 4096
SCAN_EDGE = 2048
MAX_CONCURRENT = 2
TOTAL_TIMEOUT = 8.0
WORKER_TIMEOUT = 4.0
MEMORY_BYTES = 384 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
_UNKNOWN = (False, "")
_QR_TTL = 600
_QR_MAX = 1024
_POSITIVE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _select_photo(msg):
    candidates = []
    for photo in getattr(msg, "photo", ()) or ():
        width, height = photo.width, photo.height
        size = getattr(photo, "file_size", None)
        if (
            width > 0
            and height > 0
            and width * height <= MAX_PIXELS
            and max(width, height) <= MAX_EDGE
            and (size is None or 0 < size <= MAX_BYTES)
        ):
            candidates.append(photo)
    preferred = [p for p in candidates if max(p.width, p.height) <= SCAN_EDGE]
    if preferred:
        return max(preferred, key=lambda p: p.width * p.height)
    return min(candidates, key=lambda p: p.width * p.height, default=None)


async def _download(bot, photo) -> bytes:
    remote = await bot.get_file(
        photo.file_id, connect_timeout=2, read_timeout=3, write_timeout=2, pool_timeout=1
    )
    size = getattr(remote, "file_size", None)
    if size is not None and not 0 < size <= MAX_BYTES:
        raise ValueError("photo too large")
    url = str(remote.file_path or "")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.telegram.org"
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or not parsed.path.startswith("/file/bot")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("unsupported file endpoint")
    # Stream ourselves: PTB download_to_memory buffers the entire HTTP response
    # before writing to its sink, so a bounded BytesIO alone is insufficient.
    # aiohttp also avoids httpx's default INFO log of the token-bearing file URL.
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=4, connect=2, sock_read=3),
        auto_decompress=False,
        trust_env=False,
        read_bufsize=64 * 1024,
    ) as client:
        async with client.get(
            url, headers={"Accept-Encoding": "identity"}, allow_redirects=False
        ) as response:
            if response.status != 200:
                raise ValueError("file download failed")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("compressed HTTP body")
            length = response.headers.get("content-length")
            if length is not None and not 0 < int(length) <= MAX_BYTES:
                raise ValueError("photo too large")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ValueError("photo too large")
                data.extend(chunk)
            if not data:
                raise ValueError("empty photo")
            return bytes(data)


async def _run_worker(data: bytes) -> tuple[bool, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(WORKER_TIMEOUT):
            output, _ = await process.communicate(data)
        if process.returncode != 0 or len(output) > 128:
            return _UNKNOWN
        result = json.loads(output)
        if (
            not isinstance(result, list)
            or len(result) != 2
            or type(result[0]) is not bool
            or not isinstance(result[1], str)
        ):
            return _UNKNOWN
        fingerprint = result[1]
        if fingerprint and (
            len(fingerprint) != 20
            or not fingerprint.startswith("ph1:")
            or any(c not in "0123456789abcdef" for c in fingerprint[4:])
        ):
            return _UNKNOWN
        return result[0], fingerprint
    finally:
        # communicate() cancellation does not terminate a native decoder. Keep
        # the slot until the process has actually exited, including cancellation.
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()


async def inspect_photo(bot, msg) -> tuple[bool, str]:
    """Return QR presence and a visual fingerprint, or (False, '') on failure.

    Cancellation is propagated after child cleanup. A detected QR may also have
    an empty fingerprint if its image is too simple to fingerprint safely.
    """
    try:
        photo = _select_photo(msg)
        if photo is None:
            return _UNKNOWN
        bot_id = getattr(bot, 'id', None)
        unique_id = getattr(photo, 'file_unique_id', None)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return _UNKNOWN
    if unique_id is not None and not isinstance(unique_id, str):
        return _UNKNOWN
    # Only confirmed positives may short-circuit work. Never reuse a permission
    # decision, failed download, negative scan, image bytes or decoded payload.
    key = (bot_id, unique_id) if type(bot_id) is int and bot_id > 0 and unique_id else None
    if key:
        with _CACHE_LOCK:
            now = time.monotonic()
            while _POSITIVE and now - next(iter(_POSITIVE.values()))[0] >= _QR_TTL:
                _POSITIVE.popitem(last=False)
            if key in _POSITIVE:
                return _POSITIVE[key][1]
    if not _SLOTS.acquire(blocking=False):
        return _UNKNOWN
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            result = await _run_worker(await _download(bot, photo))
            if result[0] and key:
                with _CACHE_LOCK:
                    _POSITIVE[key] = (time.monotonic(), result)
                    _POSITIVE.move_to_end(key)
                    while len(_POSITIVE) > _QR_MAX:
                        _POSITIVE.popitem(last=False)
            return result
    except Exception:
        # Do not log exception strings: Telegram file URLs contain bot tokens.
        return _UNKNOWN
    finally:
        _SLOTS.release()


def _fingerprint(image) -> str:
    from PIL import Image, ImageStat

    small = image.resize((32, 32), Image.Resampling.LANCZOS)
    stat = ImageStat.Stat(small)
    # Solid colors, nearly blank cards, gradients and tiny icons must not collapse
    # into shared hashes that would accidentally block unrelated pictures.
    if stat.stddev[0] < 12 or small.entropy() < 3.0:
        return ""
    pixels = list(small.getdata())
    cosines = [
        [math.cos((2 * x + 1) * u * math.pi / 64) for x in range(32)] for u in range(8)
    ]
    rows = [
        [sum(pixels[y * 32 + x] * cosines[u][x] for x in range(32)) for u in range(8)]
        for y in range(32)
    ]
    coefficients = [
        sum(rows[y][u] * cosines[v][y] for y in range(32))
        for v in range(8)
        for u in range(8)
    ][1:]
    peak = max(abs(c) for c in coefficients)
    if peak == 0 or sum(abs(c) > peak * 0.04 for c in coefficients) < 10:
        return ""
    median = sorted(coefficients)[len(coefficients) // 2]
    bits = 0
    for coefficient in coefficients:
        bits = (bits << 1) | (coefficient > median)
    return f"ph1:{bits:016x}"


def _inspect_bytes(data: bytes) -> tuple[bool, str]:
    import warnings

    import zxingcpp
    from PIL import Image, ImageOps

    if not data or len(data) > MAX_BYTES:
        return _UNKNOWN
    # Check the actual header, not just untrusted Telegram metadata, before load.
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
            width, height = source.size
            if (
                min(width, height) < 16
                or width * height > MAX_PIXELS
                or max(width, height) > MAX_EDGE
                or getattr(source, "n_frames", 1) != 1
            ):
                return _UNKNOWN
            source.load()
            normalized = ImageOps.exif_transpose(source)
            if "A" in normalized.getbands() or "transparency" in normalized.info:
                rgba = normalized.convert("RGBA")
                background = Image.new("RGBA", rgba.size, "white")
                normalized = Image.alpha_composite(background, rgba)
            gray = normalized.convert("L")
            gray.thumbnail((SCAN_EDGE, SCAN_EDGE), Image.Resampling.LANCZOS)
            # Native objects may temporarily contain payloads; only their count
            # is observed. Objects and the private child are immediately discarded.
            has_qr = bool(
                zxingcpp.read_barcodes(
                    gray,
                    formats=zxingcpp.BarcodeFormat.QRCode,
                    try_rotate=True,
                    try_downscale=True,
                    try_invert=True,
                )
            )
            return has_qr, _fingerprint(gray)


def _worker_main() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
        resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        result = _inspect_bytes(sys.stdin.buffer.read(MAX_BYTES + 1))
    except Exception:
        result = _UNKNOWN
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        _worker_main()
