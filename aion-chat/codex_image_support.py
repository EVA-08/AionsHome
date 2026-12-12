"""Neutral image-reference helpers shared by Codex and Flow AI adapters.

Only pure/local work lives here (Pillow compression and temporary reference
copies), so both the business composition module and providers can import it
without importing ``config`` or starting a process.
"""
import io
from pathlib import Path

from PIL import Image, ImageOps

REFERENCE_BYTE_LIMIT = 500_000


def _compress_reference(path):
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert('RGBA')
    transparent = image.getchannel('A').getextrema()[0] < 255
    if transparent:
        fmt, suffix, options = 'WEBP', '.webp', {}
    else:
        image = image.convert('RGB')
        fmt, suffix, options = 'JPEG', '.jpg', {'subsampling': 0}
    while True:
        output = io.BytesIO()
        image.save(output, fmt, quality=94, **options)
        size = output.tell()
        if size < REFERENCE_BYTE_LIMIT:
            return suffix, output.getvalue()
        scale = 0.95 * (REFERENCE_BYTE_LIMIT / size) ** 0.5
        image = image.resize(
            tuple(max(1, int(n * scale)) for n in image.size),
            Image.Resampling.LANCZOS,
        )


async def _prepare_reference_paths(paths, directory):
    import asyncio

    prepared = []
    for index, original in enumerate(paths, 1):
        size = Path(original).stat().st_size
        if size < REFERENCE_BYTE_LIMIT:
            prepared.append(original)
            continue
        suffix, data = await asyncio.to_thread(_compress_reference, original)
        copy = Path(directory) / f'reference-{index}{suffix}'
        copy.write_bytes(data)
        prepared.append(str(copy))
        print(f'[image_gen] 参考图 {index}：{size} → {len(data)} 字节')
    return prepared
