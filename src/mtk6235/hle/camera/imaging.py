from __future__ import annotations

import io

from PIL import Image, ImageDraw

_RGB565_MASKS = (0xF800, 0x07E0, 0x001F, 0)

_COLOR_BARS = (
    (220, 220, 220),
    (220, 220, 32),
    (32, 220, 220),
    (32, 200, 32),
    (220, 32, 220),
    (220, 32, 32),
    (32, 64, 220),
    (24, 24, 24),
)


def generate_synthetic_image(width: int, height: int, seq: int) -> Image.Image:
    """Render an animated SMPTE-style test pattern for fallback camera frames."""
    w = max(16, int(width))
    h = max(16, int(height))
    img = Image.new("RGB", (w, h), (16, 20, 28))
    draw = ImageDraw.Draw(img)
    bar_w = max(1, w // len(_COLOR_BARS))
    for idx, color in enumerate(_COLOR_BARS):
        x0 = idx * bar_w
        x1 = w if idx == len(_COLOR_BARS) - 1 else (idx + 1) * bar_w
        draw.rectangle([x0, 0, x1, int(h * 0.68)], fill=color)
    draw.rectangle([0, int(h * 0.68), w, h], fill=(28, 36, 48))
    span_x = max(1, w - 160)
    span_y = max(1, h - 240)
    cx = min(w - 40, max(40, 80 + ((seq * 29) % span_x))) if w > 80 else w // 2
    cy = min(h - 40, max(40, 120 + ((seq * 17) % span_y))) if h > 80 else h // 2
    rad = min(38, max(3, min(w, h) // 6))
    cross = min(50, max(4, min(w, h) // 4))
    pad = min(24, max(2, min(w, h) // 8))
    draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(255, 255, 255), fill=(40, 140, 255), width=max(1, min(4, rad // 8)))
    if w - pad > pad and h - pad > pad:
        draw.rectangle([pad, pad, w - pad, h - pad], outline=(255, 220, 60), width=max(1, min(3, pad // 4)))
    draw.line([(cx - cross, cy), (cx + cross, cy)], fill=(255, 255, 255), width=2)
    draw.line([(cx, cy - cross), (cx, cy + cross)], fill=(255, 255, 255), width=2)
    return img


def _crop_and_resize(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    target_w = max(16, int(target_w))
    target_h = max(16, int(target_h))
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h
    if src_ratio > target_ratio * 1.01:
        new_w = max(1, int(round(src_h * target_ratio)))
        left = (src_w - new_w) // 2
        img = img.crop((left, 0, left + new_w, src_h))
    elif src_ratio < target_ratio * 0.99:
        new_h = max(1, int(round(src_w / target_ratio)))
        top = (src_h - new_h) // 2
        img = img.crop((0, top, src_w, top + new_h))
    if img.size != (target_w, target_h):
        img = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return img


def image_to_rgb565(img: Image.Image) -> bytes:
    """Convert an RGB PIL Image into tightly packed little-endian RGB565 bytes."""
    import pygame

    rgb = img.convert("RGB")
    w, h = rgb.size
    src = pygame.image.frombuffer(rgb.tobytes(), (w, h), "RGB")
    dst = pygame.Surface((w, h), 0, 16, _RGB565_MASKS)
    dst.blit(src, (0, 0))
    pitch = dst.get_pitch()
    row_bytes = w * 2
    with memoryview(dst.get_buffer()) as mv:
        if pitch == row_bytes:
            return bytes(mv[: row_bytes * h])
        out = bytearray(row_bytes * h)
        for y in range(h):
            src_off = y * pitch
            dst_off = y * row_bytes
            out[dst_off : dst_off + row_bytes] = mv[src_off : src_off + row_bytes]
        return bytes(out)


def rgb565_to_image(raw: bytes, width: int, height: int) -> Image.Image:
    """Decode little-endian RGB565 guest bytes into a PIL RGB Image."""
    import pygame

    w, h = max(1, width), max(1, height)
    expected = w * h * 2
    buf = raw[:expected].ljust(expected, b"\x00")
    surf16 = pygame.Surface((w, h), 0, 16, _RGB565_MASKS)
    pitch = surf16.get_pitch()
    row_bytes = w * 2
    with memoryview(surf16.get_buffer()) as mv:
        if pitch == row_bytes:
            mv[:expected] = buf
        else:
            for y in range(h):
                mv[y * pitch : y * pitch + row_bytes] = buf[y * row_bytes : (y + 1) * row_bytes]
    rgb_surf = pygame.Surface((w, h), 0, 24, (0x0000FF, 0x00FF00, 0xFF0000, 0))
    rgb_surf.blit(surf16, (0, 0))
    rpitch = rgb_surf.get_pitch()
    rrow = w * 3
    with memoryview(rgb_surf.get_buffer()) as mv:
        if rpitch == rrow:
            rgb_bytes = bytes(mv[: rrow * h])
        else:
            out = bytearray(rrow * h)
            for y in range(h):
                out[y * rrow : (y + 1) * rrow] = mv[y * rpitch : y * rpitch + rrow]
            rgb_bytes = bytes(out)
    return Image.frombytes("RGB", (w, h), rgb_bytes)


def _save_baseline_jpeg(img: Image.Image, quality: int, *, optimize: bool) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, subsampling="4:2:0", progressive=False, optimize=optimize)
    return buf.getvalue()


def encode_jpeg(
    img: Image.Image,
    quality: int = 85,
    max_size: int = 0x177000,
    *,
    min_quality: int = 10,
) -> bytes:
    """Encode baseline non-progressive 4:2:0 JPEG within max_size without corrupting/truncating bytes."""
    min_q = max(1, min(95, int(min_quality)))
    q = max(min_q, min(95, int(quality)))
    cur_img = img.convert("RGB")

    # Step 1: reduce JPEG quality down to min_q while keeping full resolution.
    while True:
        data = _save_baseline_jpeg(cur_img, q, optimize=(q <= 35))
        if max_size <= 0 or len(data) <= max_size:
            return data
        if q <= min_q:
            break
        q = max(min_q, q - 12)

    # Step 2: if lowest quality still exceeds max_size, progressively downscale instead of truncating.
    while cur_img.width > 16 or cur_img.height > 16:
        new_w = max(16, int(cur_img.width * 0.75))
        new_h = max(16, int(cur_img.height * 0.75))
        if (new_w, new_h) == cur_img.size:
            break
        cur_img = cur_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
        data = _save_baseline_jpeg(cur_img, min_q, optimize=True)
        if len(data) <= max_size:
            return data

    raise ValueError(
        f"Cannot encode valid baseline JPEG within {max_size} bytes "
        f"(smallest {cur_img.width}x{cur_img.height} @ q={min_q} is {len(data)} bytes)"
    )
