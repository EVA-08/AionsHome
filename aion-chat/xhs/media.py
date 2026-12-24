"""Image download, compression and cache for Xiaohongshu attachments.

Moved verbatim from ``xhs_lite`` in P4-T07 so roam (and the later share /
mention tickets) can fetch note images without importing the compatibility
module.
"""

import asyncio
import hashlib
import io
import random
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from config import UPLOADS_DIR

from .types import _XHS_IMAGE_UA, _extract_image_urls


XHS_IMAGES_DIR = UPLOADS_DIR / "xhs-images"
XHS_CARD_IMAGES_DIR = UPLOADS_DIR / "xhs-cards"


# ── Image download, compression & cache ──


def _write_atomic_image(target_dir: Path, dest: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=target_dir, suffix=".tmp", delete=False) as tmp:
        pending_file = Path(tmp.name)
        tmp.write(data)
    try:
        pending_file.replace(dest)
    finally:
        pending_file.unlink(missing_ok=True)


def _compress_image_bytes_to_jpeg(
    raw_bytes: bytes,
    *,
    max_side: int = 1280,
    max_bytes: int = 350 * 1024,
) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw_bytes)) as image:
        image = ImageOps.exif_transpose(image).convert("RGBA")
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=image.getchannel("A"))

    while True:
        output = io.BytesIO()
        background.save(output, "JPEG", quality=80, optimize=True)
        if output.tell() <= max_bytes:
            return output.getvalue()
        scale = 0.9 * (max_bytes / output.tell()) ** 0.5
        next_size = tuple(max(1, int(size * scale)) for size in background.size)
        if next_size == background.size:
            return output.getvalue()
        background = background.resize(next_size, Image.Resampling.LANCZOS)


def _prune_xhs_image_cache(
    directory: Path,
    *,
    max_files: int = 20,
    max_age_seconds: int | None = 24 * 3600,
) -> None:
    try:
        if not directory.exists():
            return
        cutoff = (time.time() - max_age_seconds) if max_age_seconds is not None else None
        kept: list[tuple[float, Path]] = []
        for pattern in ("*.jpg", "*.tmp"):
            for path in directory.glob(pattern):
                if not path.is_file():
                    continue
                mtime = path.stat().st_mtime
                if cutoff is not None and mtime < cutoff:
                    path.unlink(missing_ok=True)
                elif pattern == "*.jpg":
                    kept.append((mtime, path))
        if len(kept) > max_files:
            kept.sort(key=lambda item: item[0])
            for _, old in kept[: len(kept) - max_files]:
                old.unlink(missing_ok=True)
    except Exception:
        pass


async def _fetch_single_image_bytes(client: httpx.AsyncClient, url: str) -> bytes | None:
    headers = {
        "Referer": "https://www.xiaohongshu.com/",
        "Origin": "https://www.xiaohongshu.com",
        "User-Agent": _XHS_IMAGE_UA,
    }
    candidates = [url]
    if url.startswith("http://"):
        candidates.append("https://" + url[len("http://"):])

    for candidate in candidates:
        try:
            resp = await client.get(candidate, headers=headers)
            if resp.status_code != 200:
                continue
            ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ct and not (ct.startswith("image/") or ct == "application/octet-stream"):
                continue
            data = resp.content
            if not data or len(data) > 15 * 1024 * 1024:
                continue
            return data
        except Exception:
            continue
    return None


async def _download_xhs_images_as_attachments(
    image_urls: list[Any],
    *,
    max_images: int = 3,
    no_proxy: bool = True,
    permanent: bool = False,
) -> list[dict[str, str]]:
    if max_images <= 0:
        return []
    urls = _extract_image_urls(image_urls, limit=max_images)
    if not urls:
        return []

    target_dir = XHS_CARD_IMAGES_DIR if permanent else XHS_IMAGES_DIR
    url_prefix = "/uploads/xhs-cards" if permanent else "/uploads/xhs-images"
    max_cache_files = 300 if permanent else 20
    max_age = None if permanent else 24 * 3600

    target_dir.mkdir(parents=True, exist_ok=True)
    _prune_xhs_image_cache(target_dir, max_files=max_cache_files, max_age_seconds=max_age)
    attachments: list[dict[str, str]] = []
    pending: list[tuple[str, str, Path]] = []

    for url in urls:
        filename = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16] + ".jpg"
        dest = target_dir / filename
        if dest.is_file() and dest.stat().st_size > 0:
            dest.touch(exist_ok=True)
            attachments.append({"type": "image", "url": f"{url_prefix}/{filename}"})
        else:
            pending.append((url, filename, dest))

    if pending:
        async with httpx.AsyncClient(trust_env=not no_proxy, follow_redirects=True, timeout=15.0) as client:
            for idx, (url, filename, dest) in enumerate(pending):
                if idx > 0:
                    await asyncio.sleep(random.uniform(0.4, 1.2))
                raw_bytes = await _fetch_single_image_bytes(client, url)
                if not raw_bytes:
                    continue
                try:
                    jpeg_bytes = await asyncio.to_thread(_compress_image_bytes_to_jpeg, raw_bytes)
                    await asyncio.to_thread(_write_atomic_image, target_dir, dest, jpeg_bytes)
                    attachments.append({"type": "image", "url": f"{url_prefix}/{filename}"})
                except Exception:
                    continue

    _prune_xhs_image_cache(target_dir, max_files=max_cache_files, max_age_seconds=max_age)
    return attachments
