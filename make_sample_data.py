"""Generate synthetic sample photos for testing (no real photos, no secrets).

Creates sample-data/ with: a burst set, a unique blurry photo, camera
photos, Discord/gaming/news screenshots, exact duplicates, and finance
screenshots (old/new balance, receipt, market news) with OCR sidecars.
"""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "sample-data"


def pattern(w=640, h=480, seed=1):
    rng = np.random.default_rng(seed)
    blocks = rng.integers(30, 230, size=(h // 16, w // 16), dtype=np.uint8)
    arr = np.kron(blocks, np.ones((16, 16), dtype=np.uint8))[:h, :w]
    rgb = np.stack([arr, np.roll(arr, 3, axis=1), np.roll(arr, 5, axis=0)], axis=2)
    return Image.fromarray(rgb, "RGB")


def blurred(img: Image.Image, factor=18) -> Image.Image:
    w, h = img.size
    return img.resize((max(2, w // factor), max(2, h // factor)), Image.BILINEAR).resize((w, h), Image.BILINEAR)


def save_camera(img: Image.Image, path: Path, when: datetime, model="iPhone 15"):
    exif = img.getexif()
    exif[271] = "Apple"
    exif[272] = model
    exif[36867] = when.strftime("%Y:%m:%d %H:%M:%S")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "JPEG", quality=90, exif=exif.tobytes())


def screenshot(path: Path, w: int, h: int, bg, label: str, ocr: str, when: datetime):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Distinct layout per label (seeded), so different screenshots are NOT
    # near-duplicates of each other. Same-label copies made by file copy /
    # resize in main() remain duplicates, as intended.
    import zlib

    rng = np.random.default_rng(zlib.crc32(label.encode()) & 0xFFFFFFFF)
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    for _ in range(int(rng.integers(4, 9))):
        x0 = int(rng.integers(10, max(20, w // 3)))
        y0 = int(rng.integers(10, max(20, h - 160)))
        x1 = int(rng.integers(max(x0 + 80, w // 2), w - 10))
        y1 = y0 + int(rng.integers(50, 220))
        col = tuple(int(c) for c in rng.integers(120, 255, size=3))
        if rng.random() < 0.5:
            d.rounded_rectangle([x0, y0, x1, y1], radius=14, fill=col)
        else:
            d.ellipse([x0, y0, x1, y1], fill=col)
    d.rectangle([0, 0, w, int(rng.integers(40, 120))], fill=(30, 30, 36))
    d.text((20, h - 50), label[:60], fill=(255, 255, 255))
    img.save(path, "PNG")
    if ocr:
        path.with_suffix(".txt").write_text(ocr, encoding="utf-8")
    ts = when.timestamp()
    os.utime(path, (ts, ts))
    return path


def camera_name(when: datetime):
    return f"IMG_{when:%Y%m%d_%H%M%S}.jpg"


def main(out: Path = OUT):
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    today = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)

    # Burst set: 4 frames 1s apart; frame2 sharpest, frame4 = expression variant
    base = pattern(seed=42)
    variant = base.copy()
    varr = np.asarray(variant).copy()
    region = varr[0:280, 400:640]
    varr[0:280, 400:640] = 255 - region
    variant = Image.fromarray(varr)
    save_camera(blurred(base), out / "burst" / camera_name(today), today)
    save_camera(base, out / "burst" / camera_name(today + timedelta(seconds=1)), today + timedelta(seconds=1))
    save_camera(blurred(base, 8), out / "burst" / camera_name(today + timedelta(seconds=2)), today + timedelta(seconds=2))
    save_camera(variant, out / "burst" / camera_name(today + timedelta(seconds=3)), today + timedelta(seconds=3))

    # Unique blurry + sharp family photos
    save_camera(blurred(pattern(seed=7)), out / "photos" / camera_name(today - timedelta(days=20)), today - timedelta(days=20))
    save_camera(pattern(seed=9), out / "photos" / camera_name(today - timedelta(days=15)), today - timedelta(days=15))

    # Screenshots
    discord = screenshot(
        out / "screenshots" / f"Screenshot {today:%Y-%m-%d} at 21.14.00.png", 1170, 2532, (40, 43, 56),
        "discord chat", "Discord conversation lol meme funny screenshot chat message", today)
    screenshot(
        out / "screenshots" / f"Screenshot {today:%Y-%m-%d} at 22.01.00.png", 390, 844, (18, 18, 20),
        "fortnite gameplay", "Fortnite gameplay victory royale xbox hud", today)
    screenshot(out / "screenshots" / f"Screenshot {(today-timedelta(days=2)):%Y-%m-%d} at 09.00.00.png",
               390, 844, (20, 20, 20), "unknown app", "", today - timedelta(days=2))

    # Exact duplicate + resized duplicate of the discord screenshot
    shutil.copy(discord, out / "screenshots" / "discord_copy_exact.png")
    with Image.open(discord) as im:
        im.resize((im.width // 2, im.height // 2)).save(out / "screenshots" / "discord_copy_small.png")

    # Finance: old balance (superseded), new balance, old receipt, market news
    old_bal = today - timedelta(days=400)
    screenshot(out / "finance" / f"Screenshot {old_bal:%Y-%m-%d} at 08.00.00.png", 390, 844, (240, 245, 240),
               "fidelity balance", "Fidelity Current balance $12,345.67 account ending 1234 portfolio value", old_bal)
    new_bal = today - timedelta(days=10)
    screenshot(out / "finance" / f"Screenshot {new_bal:%Y-%m-%d} at 08.00.00.png", 390, 844, (240, 245, 240),
               "fidelity balance", "Fidelity Current balance $13,001.20 account ending 1234 portfolio value", new_bal)
    receipt_d = today - timedelta(days=800)
    screenshot(out / "finance" / f"Screenshot {receipt_d:%Y-%m-%d} at 12.00.00.png", 390, 844, (252, 252, 248),
               "store receipt", "Corner Store Receipt items subtotal total $42.10 tax $3.18 paid visa thank you for your purchase", receipt_d)
    news_d = today - timedelta(days=5)
    screenshot(out / "finance" / f"Screenshot {news_d:%Y-%m-%d} at 07.00.00.png", 390, 844, (235, 238, 245),
               "market news", "Stock market news Dow Jones falls shares fell headline breaking news", news_d)

    print(f"Wrote synthetic sample data to {out}")
    return out


if __name__ == "__main__":
    main()
