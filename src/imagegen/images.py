from __future__ import annotations

import hashlib
import ipaddress
import socket
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

MAX_REMOTE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_SOURCE_IMAGE_PIXELS = 50_000_000
MAX_REDIRECTS = 3
REMOTE_TIMEOUT_SECONDS = 15


class ImageFetchError(RuntimeError):
    pass


def _cache_path(url: str, cache_dir: Path) -> Path:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    suffix = Path(urlparse(url).path).suffix or ".img"
    return cache_dir / f"{digest}{suffix}"


def resolve_source_path(source: str) -> Path:
    if source.startswith("/"):
        absolute = Path(source)
        if absolute.exists():
            return absolute
        return Path(source[1:])
    return Path(source)


def _is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _is_public_host(host: str, port: int) -> bool:
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addresses = {record[4][0] for record in records}
    return bool(addresses) and all(_is_public_address(address) for address in addresses)


def _read_limited(response: requests.Response) -> bytes | None:
    declared = response.headers.get("Content-Length", "")
    if declared.isdigit() and int(declared) > MAX_REMOTE_IMAGE_BYTES:
        return None

    body = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        body.extend(chunk)
        if len(body) > MAX_REMOTE_IMAGE_BYTES:
            return None
    return bytes(body)


def _fetch_remote_image(url: str) -> bytes | None:
    """Download an image from a public host, validating every redirect hop."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parsed = urlparse(url)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        if not _is_public_host(parsed.hostname, port):
            return None

        try:
            with requests.get(
                url, timeout=REMOTE_TIMEOUT_SECONDS, stream=True, allow_redirects=False
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    url = urljoin(url, location)
                    continue
                if response.status_code != 200:
                    return None
                return _read_limited(response)
        except requests.RequestException:
            return None
    return None


def _open_rgba(path: Path) -> Image.Image | None:
    try:
        with Image.open(path) as image:
            if image.width * image.height > MAX_SOURCE_IMAGE_PIXELS:
                return None
            return image.convert("RGBA")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def load_source_image(source: str, cache_dir: Path) -> Image.Image | None:
    source = (source or "").strip()
    if not source:
        return None

    cache_dir.mkdir(parents=True, exist_ok=True)

    if source.startswith(("http://", "https://")):
        cache_file = _cache_path(source, cache_dir)
        if not cache_file.exists():
            content = _fetch_remote_image(source)
            if content is None:
                return None
            cache_file.write_bytes(content)
        return _open_rgba(cache_file)

    local_path = resolve_source_path(source)
    if not local_path.exists() or local_path.is_dir():
        return None
    return _open_rgba(local_path)


def fit_image(image: Image.Image, width: int, height: int, mode: str) -> Image.Image:
    if mode == "fill":
        return image.resize((width, height), resample=Image.Resampling.LANCZOS)

    if mode in {"contain", "contain-bottom"}:
        if mode == "contain-bottom" and image.mode == "RGBA":
            alpha_bounds = image.getchannel("A").getbbox()
            if alpha_bounds is not None:
                image = image.crop(alpha_bounds)

        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        fitted = ImageOps.contain(image, (width, height), method=Image.Resampling.LANCZOS)
        x = (width - fitted.width) // 2
        y = height - fitted.height if mode == "contain-bottom" else (height - fitted.height) // 2
        canvas.alpha_composite(fitted, (x, y))
        return canvas

    return ImageOps.fit(image, (width, height), method=Image.Resampling.LANCZOS)


def apply_shape(
    image: Image.Image,
    shape: str,
    corner_radius: int = 24,
    polygon_points: list[tuple[int, int]] | None = None,
) -> Image.Image:
    if shape == "rect":
        return image

    mask = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(mask)

    if shape == "polygon":
        if not polygon_points or len(polygon_points) < 3:
            raise ValueError("polygon images require at least three polygon_points")
        draw.polygon(polygon_points, fill=255)
    elif shape == "circle":
        draw.ellipse((0, 0, image.width, image.height), fill=255)
    elif shape in {"parallelogram", "parallelogram-pair"}:
        slant = round(image.height * 0.265)
        if shape == "parallelogram":
            draw.polygon(
                (
                    (slant, 0),
                    (image.width, 0),
                    (image.width - slant, image.height),
                    (0, image.height),
                ),
                fill=255,
            )
        else:
            gap = 12
            panel_width = (image.width - slant - gap) // 2
            draw.polygon(
                (
                    (slant, 0),
                    (slant + panel_width, 0),
                    (panel_width, image.height),
                    (0, image.height),
                ),
                fill=255,
            )
            second_left = panel_width + gap
            draw.polygon(
                (
                    (second_left + slant, 0),
                    (image.width, 0),
                    (image.width - slant, image.height),
                    (second_left, image.height),
                ),
                fill=255,
            )
    else:
        draw.rounded_rectangle((0, 0, image.width, image.height), radius=corner_radius, fill=255)

    shaped = image.copy()
    shaped.putalpha(mask)
    return shaped
