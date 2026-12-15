import socket
from io import BytesIO
from pathlib import Path
from typing import Self

import pytest
from PIL import Image

from imagegen import images
from imagegen.images import MAX_REDIRECTS, apply_shape, fit_image, load_source_image

PUBLIC_HOST = "https://images.example.com"


class _FakeResponse:
    def __init__(self, status_code: int = 200, headers: dict | None = None, body: bytes = b""):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body

    @property
    def is_redirect(self) -> bool:
        return "Location" in self.headers and self.status_code in {301, 302, 303, 307, 308}

    def iter_content(self, chunk_size: int = 1):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        return None


def _png_bytes(size: tuple[int, int] = (4, 4)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, "red").save(buffer, format="PNG")
    return buffer.getvalue()


def _resolve_hosts(monkeypatch, addresses: dict[str, str]) -> None:
    def fake_getaddrinfo(host, port, **kwargs):
        address = addresses[host]
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(images.socket, "getaddrinfo", fake_getaddrinfo)


def _serve(monkeypatch, *responses: _FakeResponse) -> list[str]:
    requested: list[str] = []
    queue = list(responses)

    def fake_get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["stream"] is True
        requested.append(url)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(images.requests, "get", fake_get)
    return requested


def test_fit_image_contain_bottom_anchors_visible_alpha_to_edge() -> None:
    image = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    image.paste((20, 40, 80, 255), (25, 10, 75, 80))

    fitted = fit_image(image, width=100, height=100, mode="contain-bottom")

    alpha_bounds = fitted.getchannel("A").getbbox()
    assert alpha_bounds is not None
    assert alpha_bounds[3] == 100


def test_apply_shape_masks_slanted_diamond_photo() -> None:
    image = Image.new("RGBA", (585, 548), (20, 40, 80, 255))

    shaped = apply_shape(image, "parallelogram")

    assert shaped.getpixel((0, 0))[3] == 0
    assert shaped.getpixel((200, 0))[3] == 255
    assert shaped.getpixel((0, 547))[3] == 255
    assert shaped.getpixel((584, 547))[3] == 0


def test_apply_shape_masks_two_diamond_photo_panels() -> None:
    image = Image.new("RGBA", (665, 548), (20, 40, 80, 255))

    shaped = apply_shape(image, "parallelogram-pair")

    assert shaped.getpixel((200, 0))[3] == 255
    assert shaped.getpixel((405, 0))[3] == 0
    assert shaped.getpixel((500, 0))[3] == 255
    assert shaped.getpixel((260, 547))[3] == 0


def test_remote_image_is_downloaded_from_a_public_host(tmp_path: Path, monkeypatch) -> None:
    _resolve_hosts(monkeypatch, {"images.example.com": "8.8.8.8"})
    requested = _serve(monkeypatch, _FakeResponse(body=_png_bytes()))

    loaded = load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "cache")

    assert loaded is not None and loaded.size == (4, 4)
    assert requested == [f"{PUBLIC_HOST}/a.png"]


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.1.2.3", "192.168.0.8", "169.254.169.254", "100.64.0.1", "::1", "fd00::1"]
    + ["::ffff:127.0.0.1", "0.0.0.0"],
)
def test_remote_image_rejects_non_public_hosts(tmp_path: Path, monkeypatch, address: str) -> None:
    _resolve_hosts(monkeypatch, {"images.example.com": address})
    requested = _serve(monkeypatch, _FakeResponse(body=_png_bytes()))

    assert load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "cache") is None
    assert requested == []


def test_remote_image_rejects_unresolvable_hosts(tmp_path: Path, monkeypatch) -> None:
    def failing_getaddrinfo(*args, **kwargs):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(images.socket, "getaddrinfo", failing_getaddrinfo)
    requested = _serve(monkeypatch, _FakeResponse(body=_png_bytes()))

    assert load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "cache") is None
    assert requested == []


def test_remote_image_revalidates_every_redirect(tmp_path: Path, monkeypatch) -> None:
    _resolve_hosts(
        monkeypatch, {"images.example.com": "8.8.8.8", "metadata.internal": "169.254.169.254"}
    )
    redirect = _FakeResponse(302, {"Location": "http://metadata.internal/latest"})
    requested = _serve(monkeypatch, redirect, _FakeResponse(body=_png_bytes()))

    assert load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "cache") is None
    assert requested == [f"{PUBLIC_HOST}/a.png"]


def test_remote_image_follows_public_redirects_only_a_few_times(
    tmp_path: Path, monkeypatch
) -> None:
    _resolve_hosts(monkeypatch, {"images.example.com": "8.8.8.8"})
    requested = _serve(
        monkeypatch,
        _FakeResponse(302, {"Location": "/final.png"}),
        _FakeResponse(body=_png_bytes()),
    )
    assert load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "one") is not None
    assert requested == [f"{PUBLIC_HOST}/a.png", f"{PUBLIC_HOST}/final.png"]

    requested = _serve(monkeypatch, _FakeResponse(302, {"Location": "/again.png"}))
    assert load_source_image(f"{PUBLIC_HOST}/loop.png", tmp_path / "two") is None
    assert len(requested) == MAX_REDIRECTS + 1


def test_remote_image_does_not_follow_redirects_to_other_schemes(
    tmp_path: Path, monkeypatch
) -> None:
    _resolve_hosts(monkeypatch, {"images.example.com": "8.8.8.8"})
    requested = _serve(monkeypatch, _FakeResponse(302, {"Location": "file:///etc/passwd"}))

    assert load_source_image(f"{PUBLIC_HOST}/a.png", tmp_path / "cache") is None
    assert requested == [f"{PUBLIC_HOST}/a.png"]


def test_remote_image_download_is_size_limited(tmp_path: Path, monkeypatch) -> None:
    _resolve_hosts(monkeypatch, {"images.example.com": "8.8.8.8"})
    monkeypatch.setattr(images, "MAX_REMOTE_IMAGE_BYTES", 100)
    cache_dir = tmp_path / "cache"

    _serve(monkeypatch, _FakeResponse(headers={"Content-Length": "101"}, body=b"x" * 10))
    assert load_source_image(f"{PUBLIC_HOST}/declared.png", cache_dir) is None

    _serve(monkeypatch, _FakeResponse(body=b"x" * 200))
    assert load_source_image(f"{PUBLIC_HOST}/streamed.png", cache_dir) is None

    assert list(cache_dir.iterdir()) == []


def test_source_images_above_the_pixel_limit_are_skipped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(images, "MAX_SOURCE_IMAGE_PIXELS", 100)
    large = tmp_path / "large.png"
    small = tmp_path / "small.png"
    Image.new("RGB", (20, 20)).save(large)
    Image.new("RGB", (5, 5)).save(small)

    assert load_source_image(str(large), tmp_path / "cache") is None
    assert load_source_image(str(small), tmp_path / "cache") is not None


def test_decompression_bombs_are_skipped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    bomb = tmp_path / "bomb.png"
    Image.new("RGB", (20, 20)).save(bomb)

    assert load_source_image(str(bomb), tmp_path / "cache") is None
