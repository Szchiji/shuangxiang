"""All samples are generated locally; no Telegram account or network is used."""

import asyncio
import io
import random
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import httpx
import pytest
import qrcode
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from core import guard_image as guard


@pytest.fixture(autouse=True)
def offline_network(monkeypatch):
    """Fail immediately if a test accidentally attempts a real HTTP request."""
    async def forbidden(*args, **kwargs):
        raise AssertionError("network is forbidden in offline image tests")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", forbidden)


def encode(image, fmt="PNG", **kwargs):
    stream = io.BytesIO()
    image.save(stream, format=fmt, **kwargs)
    return stream.getvalue()


def qr_image():
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=8, border=4)
    qr.add_data("offline-fixture-12345")
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


def scene(seed=123):
    rng = random.Random(seed)
    image = Image.new("RGB", (640, 480), (180, 190, 210))
    draw = ImageDraw.Draw(image)
    for _ in range(80):
        x, y = rng.randrange(600), rng.randrange(440)
        draw.ellipse(
            (x, y, x + rng.randrange(15, 150), y + rng.randrange(15, 150)),
            fill=tuple(rng.randrange(256) for _ in range(3)),
        )
    return image.filter(ImageFilter.GaussianBlur(2))


def photo(width=640, height=480, size=None, file_id="fixture"):
    return SimpleNamespace(width=width, height=height, file_size=size, file_id=file_id)


def message(*photos):
    return SimpleNamespace(photo=photos)


def hamming(first, second):
    assert first.startswith("ph1:") and second.startswith("ph1:")
    return (int(first[4:], 16) ^ int(second[4:], 16)).bit_count()


class FakeResponse:
    def __init__(self, chunks, headers=None, status=200):
        self.chunks = chunks
        self.headers = headers or {}
        self.status = status
        self.reads = 0
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, chunk_size):
        assert chunk_size == 64 * 1024
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


def wire_download(monkeypatch, response, path="https://api.telegram.org/file/botTEST/photo.jpg"):
    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["auto_decompress"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, headers, allow_redirects):
            assert url == path and allow_redirects is False
            assert headers == {"Accept-Encoding": "identity"}
            return response

    monkeypatch.setattr(guard.aiohttp, "ClientSession", FakeClient)
    return SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path=path, file_size=None))
    )


@pytest.mark.parametrize("variant", ["plain", "jpeg", "rotated", "inverted", "small", "embedded"])
async def test_real_qr_variants(variant):
    image = qr_image()
    fmt, options = "PNG", {}
    if variant == "jpeg":
        fmt, options = "JPEG", {"quality": 60}
    elif variant == "rotated":
        image = image.rotate(17, Image.Resampling.BICUBIC, expand=True, fillcolor="white")
    elif variant == "inverted":
        image = ImageOps.invert(image)
    elif variant == "small":
        image = image.resize((180, 180), Image.Resampling.LANCZOS)
    elif variant == "embedded":
        background = scene().resize((900, 700))
        background.paste(image, (400, 300))
        image = background
    result = await guard._run_worker(encode(image, fmt, **options))
    assert result[0] is True
    assert "offline-fixture" not in repr(result)
    assert result[1] == "" or result[1].startswith("ph1:")


async def test_non_qr_and_similar_fingerprints():
    image = scene()
    original = await guard._run_worker(encode(image))
    assert original[0] is False and len(original[1]) == 20
    for variant in (
        encode(image, "JPEG", quality=70),
        encode(image.resize((960, 720), Image.Resampling.LANCZOS)),
        encode(image.transpose(Image.Transpose.ROTATE_90), "JPEG", exif=exif_orientation(6)),
    ):
        has_qr, fingerprint = await guard._run_worker(variant)
        assert has_qr is False
        assert hamming(original[1], fingerprint) <= 6
    other = (await guard._run_worker(encode(scene(987))))[1]
    assert hamming(original[1], other) > 12


def exif_orientation(value):
    exif = Image.Exif()
    exif[274] = value
    return exif


@pytest.mark.parametrize("kind", ["white", "black", "gray", "red", "gradient", "almost_blank"])
async def test_low_information_is_unknown(kind):
    image = Image.new("RGB", (320, 240), kind if kind in ("white", "black", "gray", "red") else "white")
    if kind == "gradient":
        image = Image.linear_gradient("L").resize((320, 240)).convert("RGB")
    elif kind == "almost_blank":
        ImageDraw.Draw(image).rectangle((150, 110, 155, 115), fill="black")
    assert await guard._run_worker(encode(image)) == (False, "")


async def test_transparency_does_not_reveal_invisible_qr():
    image = qr_image().convert("RGBA")
    image.putalpha(0)
    assert await guard._run_worker(encode(image)) == (False, "")


@pytest.mark.parametrize(
    "data",
    [b"", b"not an image", b"\xff\xd8\xffbroken", b"x" * (guard.MAX_BYTES + 1)],
    ids=["empty", "garbage", "truncated-jpeg", "oversize"],
)
async def test_bad_input_fails_closed(data):
    assert await guard._run_worker(data) == (False, "")


@pytest.mark.parametrize("size", [(3000, 2200), (4097, 32), (8, 8)])
async def test_actual_dimensions_are_checked(size):
    assert await guard._run_worker(encode(Image.new("L", size))) == (False, "")


async def test_animated_image_is_unknown():
    stream = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(
        stream, format="PNG", save_all=True, append_images=[Image.new("RGB", (64, 64), "black")]
    )
    assert await guard._run_worker(stream.getvalue()) == (False, "")


async def test_inspect_photo_full_offline_path(monkeypatch):
    data = encode(qr_image())
    bot = wire_download(monkeypatch, FakeResponse([data[:100], data[100:]]))
    msg = message(photo(160, 160, file_id="small"), photo(1280, 1280, file_id="chosen"))
    result = await guard.inspect_photo(bot, msg)
    assert result[0] is True
    assert bot.get_file.await_args.args == ("chosen",)


async def test_missing_photo_and_documents_do_not_download():
    bot = SimpleNamespace(get_file=AsyncMock())
    for msg in (SimpleNamespace(), message(), SimpleNamespace(document=object())):
        assert await guard.inspect_photo(bot, msg) == (False, "")
    bot.get_file.assert_not_called()


def test_selection_unsorted_and_bounded():
    good = photo(1280, 960)
    assert guard._select_photo(message(photo(320, 240), good, photo(2600, 2000))) is good
    assert guard._select_photo(message(photo(4000, 4000), photo(size=guard.MAX_BYTES + 1))) is None
    assert guard._select_photo(message(photo(3000, 1500), photo(2500, 1600))).width == 2500
    assert guard._select_photo(message(photo(size=0), photo(width=0))) is None


@pytest.mark.parametrize("path", [
    "http://api.telegram.org/file/botTEST/x",
    "https://evil.invalid/file/botTEST/x",
    "file:///tmp/photo.jpg",
    "https://api.telegram.org@evil.invalid/file/botTEST/x",
    "https://api.telegram.org/file/botTEST/x?redirect=1",
    "https://api.telegram.org:444/file/botTEST/x",
])
async def test_unsafe_file_endpoint_is_unknown(monkeypatch, path):
    bot = wire_download(monkeypatch, FakeResponse([b"ignored"]), path=path)
    assert await guard.inspect_photo(bot, message(photo())) == (False, "")


@pytest.mark.parametrize("headers,chunks,status", [
    ({"content-length": str(guard.MAX_BYTES + 1)}, [b"ignored"], 200),
    ({"content-length": "nonsense"}, [b"ignored"], 200),
    ({"content-encoding": "gzip"}, [b"ignored"], 200),
    ({}, [b"x" * guard.MAX_BYTES, b"overflow", b"never consumed"], 200),
    ({}, [], 200),
    ({}, [b"error"], 404),
    ({}, [b"redirect"], 302),
])
async def test_stream_limits(monkeypatch, headers, chunks, status):
    response = FakeResponse(chunks, headers, status)
    bot = wire_download(monkeypatch, response)
    assert await guard.inspect_photo(bot, message(photo())) == (False, "")
    if len(chunks) == 3:
        assert response.reads == 2


async def test_remote_metadata_limit(monkeypatch):
    bot = wire_download(monkeypatch, FakeResponse([b"unused"]))
    bot.get_file.return_value.file_size = guard.MAX_BYTES + 1
    assert await guard.inspect_photo(bot, message(photo())) == (False, "")


async def test_download_error_is_unknown():
    bot = SimpleNamespace(get_file=AsyncMock(side_effect=RuntimeError("unavailable")))
    assert await guard.inspect_photo(bot, message(photo())) == (False, "")


async def test_total_timeout_and_slot_reuse(monkeypatch):
    started = asyncio.Event()

    async def slow(*args):
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(guard, "TOTAL_TIMEOUT", 0.02)
    monkeypatch.setattr(guard, "_download", slow)
    assert await guard.inspect_photo(None, message(photo())) == (False, "")
    assert started.is_set()
    assert guard._SLOTS.acquire(blocking=False)
    guard._SLOTS.release()


async def test_concurrency_has_no_unbounded_queue(monkeypatch):
    active = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(*args):
        nonlocal active
        active += 1
        if active == guard.MAX_CONCURRENT:
            started.set()
        await release.wait()
        return b"sample"

    monkeypatch.setattr(guard, "_download", download)
    monkeypatch.setattr(guard, "_run_worker", AsyncMock(return_value=(False, "")))
    tasks = [asyncio.create_task(guard.inspect_photo(None, message(photo()))) for _ in range(2)]
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert await guard.inspect_photo(None, message(photo())) == (False, "")
        assert active == 2
    finally:
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.parametrize("cancel", [False, True])
async def test_native_worker_terminated_on_timeout_or_cancellation(monkeypatch, cancel):
    real_spawn = asyncio.create_subprocess_exec
    ready = asyncio.Event()
    processes = []

    async def spawn(*args, **kwargs):
        # A real sleeping process proves kill/wait works for a stuck native call.
        proc = await real_spawn(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        processes.append(proc)
        ready.set()
        return proc

    monkeypatch.setattr(guard.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(guard, "WORKER_TIMEOUT", 0.1)
    task = asyncio.create_task(guard._run_worker(b"photo"))
    await ready.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(TimeoutError):
            await task
    assert processes[0].returncode is not None


async def test_inspection_cancellation_propagates_and_releases_slot(monkeypatch):
    entered = asyncio.Event()

    async def download(*args):
        entered.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(guard, "_download", download)
    task = asyncio.create_task(guard.inspect_photo(None, message(photo())))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(guard.MAX_CONCURRENT):
        assert guard._SLOTS.acquire(blocking=False)
    for _ in range(guard.MAX_CONCURRENT):
        guard._SLOTS.release()


async def test_worker_does_not_block_event_loop():
    beats = 0

    async def heartbeat():
        nonlocal beats
        for _ in range(10):
            await asyncio.sleep(0.005)
            beats += 1

    await asyncio.gather(guard._run_worker(encode(scene())), heartbeat())
    assert beats == 10


def test_worker_sets_resource_limits_before_reading_input(monkeypatch):
    import json
    import resource

    limits = []

    def set_limit(kind, values):
        limits.append((kind, values))

    class Input:
        def read(self, limit):
            assert limit == guard.MAX_BYTES + 1
            assert limits == [
                (resource.RLIMIT_AS, (guard.MEMORY_BYTES, guard.MEMORY_BYTES)),
                (resource.RLIMIT_CPU, (3, 3)),
                (resource.RLIMIT_CORE, (0, 0)),
            ]
            return b"sample"

    output = io.StringIO()
    monkeypatch.setattr(resource, "setrlimit", set_limit)
    monkeypatch.setattr(guard.sys, "stdin", SimpleNamespace(buffer=Input()))
    monkeypatch.setattr(guard.sys, "stdout", output)
    monkeypatch.setattr(guard, "_inspect_bytes", lambda data: (False, ""))
    guard._worker_main()
    assert json.loads(output.getvalue()) == [False, ""]
