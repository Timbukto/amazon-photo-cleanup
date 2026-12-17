"""Core indexer + classifier for the Amazon Photos cleanup app.

Design (locked in planning):
- Amazon iOS Auto-Save is full-library on/off only, so cleanup happens
  downstream on the cloud copy. The app never changes phone backup settings.
- Assets get multiple tags (source type, content, quality, clusters) and a
  policy band: protected / likely_junk / uncertain / keep.
- Protected categories (durable finance records, IDs, tickets, medical,
  legal) override junk signals. Ephemeral finance snapshots decay with age
  (protected <=30d, uncertain 31-180d, likely-junk >180d or superseded).
- Nothing is ever deleted by this module. It only assigns bands and, after
  human confirmation, exports purge manifests.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

SCREEN_RESOLUTIONS = {
    (1170, 2532), (1284, 2778), (1290, 2796), (1179, 2556), (1125, 2436),
    (1242, 2208), (1242, 2688), (750, 1334), (1080, 2340), (1440, 3088),
    (720, 1280), (1080, 1920), (1080, 2400), (1170, 2532),
}

FINANCE_INSTITUTIONS = [
    "fidelity", "schwab", "vanguard", "robinhood", "etrade", "merrill",
    "chase", "bank of america", "wells fargo", "citi", "citibank",
    "american express", "amex", "capital one", "discover", "ally",
    "us bank", "u.s. bank", "pnc", "truist", "td bank", "navy federal",
    "paypal", "venmo", "cash app", "coinbase", "sofi", "betterment",
    "wealthfront", "irs",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT,
    path TEXT,
    filename TEXT NOT NULL,
    format TEXT,
    width INTEGER,
    height INTEGER,
    file_size INTEGER,
    capture_time TEXT,
    camera_make TEXT,
    camera_model TEXT,
    has_gps INTEGER DEFAULT 0,
    sha256 TEXT,
    md5 TEXT,
    owner_id TEXT,
    asset_type TEXT,
    clip_label TEXT,
    clip_score REAL,
    clip_details TEXT,
    phash TEXT,
    blur_score REAL,
    ocr_text TEXT DEFAULT '',
    ocr_method TEXT DEFAULT '',
    source_type TEXT DEFAULT 'unknown',
    tags TEXT DEFAULT '[]',
    reasons TEXT DEFAULT '[]',
    band TEXT DEFAULT 'uncertain',
    cluster_id TEXT DEFAULT '',
    cluster_kind TEXT DEFAULT '',
    cluster_rank INTEGER DEFAULT 0,
    is_canonical INTEGER DEFAULT 0,
    finance_group TEXT DEFAULT '',
    is_newest_finance INTEGER DEFAULT 0,
    decision TEXT DEFAULT 'pending',
    cloud_status TEXT DEFAULT '',
    cloud_updated_at TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_assets_band ON assets(band);
CREATE INDEX IF NOT EXISTS idx_assets_path ON assets(path);
CREATE INDEX IF NOT EXISTS idx_assets_external ON assets(external_id);
CREATE INDEX IF NOT EXISTS idx_assets_phash ON assets(phash);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # lightweight migrations for DBs created before these columns existed
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    for col, typ in (("md5", "TEXT"), ("owner_id", "TEXT"), ("asset_type", "TEXT"),
                     ("cloud_status", "TEXT DEFAULT ''"), ("cloud_updated_at", "TEXT DEFAULT ''"),
                     ("clip_label", "TEXT"), ("clip_score", "REAL"), ("clip_details", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} {typ}")
    conn.commit()
    return conn


def _now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# Feature extraction
# --------------------------------------------------------------------------

_DATE_PATTERNS = [
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})[:.](\d{2})[:.](\d{2})"), "ymdhms"),
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})"), "ymdhms"),
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})"), "ymd"),
    (re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?!\d)"), "ymdhms"),
    (re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)"), "ymd"),
]


def parse_capture_time(filename: str, exif_dt: str | None, mtime: float | None) -> datetime | None:
    if exif_dt:
        try:
            return datetime.fromisoformat(str(exif_dt).strip().replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            pass
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(exif_dt.strip(), fmt)
            except ValueError:
                pass
    for pat, kind in _DATE_PATTERNS:
        m = pat.search(filename or "")
        if m:
            g = [int(x) for x in m.groups()]
            try:
                if kind == "ymd":
                    return datetime(g[0], g[1], g[2])
                return datetime(*g)
            except ValueError:
                continue
    if mtime:
        return datetime.fromtimestamp(mtime)
    return None


def _laplacian_variance(gray) -> float:
    import numpy as np

    a = np.asarray(gray, dtype=np.float64)
    if a.shape[0] < 3 or a.shape[1] < 3:
        return 0.0
    lap = (
        a[1:-1, 1:-1] * -4
        + a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:]
    )
    return float(lap.var())


def average_hash(img, size: int = 8) -> str:
    import numpy as np

    small = img.convert("L").resize((size, size))
    px = np.asarray(small, dtype=np.float64)
    bits = px > px.mean()
    value = 0
    for i, b in enumerate(bits.flatten()):
        if b:
            value |= 1 << (size * size - 1 - i)
    return f"{value:016x}"


def hamming_hex(a: str, b: str) -> int:
    if not a or not b or len(a) != len(b):
        return 999
    return (int(a, 16) ^ int(b, 16)).bit_count()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


_HEIF_REGISTERED = False


def _register_heif():
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    _HEIF_REGISTERED = True
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except Exception:
        pass


def _find_tesseract() -> str | None:
    found = shutil.which("tesseract")
    if found:
        return found
    for cand in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tesseract-OCR" / "tesseract.exe",
    ):
        if cand.exists():
            return str(cand)
    return None


def ocr_for_image(path: Path, mode: str) -> tuple[str, str]:
    """OCR text: sidecar .txt first, then optional tesseract binary."""
    sidecar = path.with_suffix(".txt")
    if sidecar.exists() and sidecar.resolve() != path.resolve():
        try:
            return sidecar.read_text(encoding="utf-8", errors="ignore")[:4000], "sidecar"
        except OSError:
            pass
    tess = _find_tesseract() if mode in ("auto", "tesseract") else None
    if tess:
        # File output instead of stdout pipe: on Windows a timed-out
        # capture_output communicate() can deadlock in the reader threads.
        outbase = str(path) + ".ocr"
        txt_path = Path(outbase + ".txt")
        try:
            out = subprocess.run(
                [tess, str(path), outbase, "--psm", "11"],
                capture_output=True, timeout=30,
            )
            if out.returncode == 0 and txt_path.exists():
                # Tesseract emits UTF-8; decode explicitly (locale cp1252
                # crashes on bytes like 0x9d from curly quotes).
                decoded = txt_path.read_text(encoding="utf-8", errors="ignore")
                if decoded.strip():
                    return decoded[:4000], "tesseract"
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            try:
                txt_path.unlink(missing_ok=True)
            except OSError:
                pass
    return "", "" if mode == "off" else "none"


def extract_features(path: Path, ocr_mode: str = "auto") -> dict:
    _register_heif()
    from PIL import Image

    path = Path(path)
    feats: dict = {
        "path": str(path),
        "filename": path.name,
        "format": None, "width": None, "height": None,
        "file_size": path.stat().st_size if path.exists() else None,
        "capture_time": None, "camera_make": None, "camera_model": None,
        "has_gps": 0, "sha256": None, "md5": None, "owner_id": "", "asset_type": "",
        "phash": None, "blur_score": None,
        "ocr_text": "", "ocr_method": "",
    }
    try:
        feats["sha256"] = sha256_file(path)
    except OSError:
        pass
    try:
        with Image.open(path) as img:
            feats["format"] = (img.format or "").upper()
            feats["width"], feats["height"] = img.size
            exif = {}
            try:
                exif = img.getexif() or {}
            except Exception:
                exif = {}
            # EXIF tags: 271 Make, 272 Model, 306 DateTime, 36867 DateTimeOriginal, 34853 GPSInfo
            feats["camera_make"] = exif.get(271)
            feats["camera_model"] = exif.get(272)
            feats["has_gps"] = 1 if 34853 in exif else 0
            exif_dt = exif.get(36867) or exif.get(306)
            feats["capture_time"] = parse_capture_time(
                path.name, exif_dt, path.stat().st_mtime if path.exists() else None
            )
            feats["phash"] = average_hash(img)
            thumb = img.convert("L").copy()
            thumb.thumbnail((512, 512))
            feats["blur_score"] = round(_laplacian_variance(thumb), 3)
    except Exception:
        try:
            feats["capture_time"] = parse_capture_time(
                path.name, None, path.stat().st_mtime if path.exists() else None
            )
        except OSError:
            pass
    ocr_text, ocr_method = ocr_for_image(path, ocr_mode)
    feats["ocr_text"] = ocr_text
    feats["ocr_method"] = ocr_method
    return feats


def detect_source_type(feats: dict) -> str:
    name = (feats.get("filename") or "").lower()
    fmt = (feats.get("format") or "").upper()
    dims = (feats.get("width"), feats.get("height"))
    has_camera = bool(feats.get("camera_make") or feats.get("camera_model") or feats.get("has_gps"))
    if "screenshot" in name or "screen shot" in name or name.startswith("img_") and "screenshot" in name:
        return "screenshot"
    if dims in SCREEN_RESOLUTIONS and not has_camera:
        return "screenshot"
    if fmt == "PNG" and dims in SCREEN_RESOLUTIONS and not has_camera:
        return "screenshot"
    if has_camera:
        return "camera"
    return "downloaded_or_unknown"


# --------------------------------------------------------------------------
# Classification policy
# --------------------------------------------------------------------------

def _contains(text: str, *phrases: str) -> list[str]:
    return [p for p in phrases if p in text]


def _finance_group_key(text: str) -> str:
    inst = next((i for i in FINANCE_INSTITUTIONS if i in text), "")
    m = re.search(r"(?:ending(?: in)?|••{1,3}|x{2,4}|account)\D{0,3}(\d{4})", text)
    last4 = m.group(1) if m else ""
    return "|".join(x for x in (inst, last4) if x) or "unknown"


def base_classify(a: dict, now: datetime, median_blur: float | None) -> dict:
    """First-pass tags/band for one asset. Cluster rules adjust later."""
    tags: list[str] = []
    reasons: list[str] = []
    text = ((a.get("ocr_text") or "") + " " + (a.get("filename") or "")).lower()
    fname = (a.get("filename") or "").lower()
    source_type = a.get("source_type") or "unknown"
    capture = None
    if a.get("capture_time"):
        try:
            capture = datetime.fromisoformat(str(a["capture_time"]))
        except ValueError:
            capture = None
    age_days = max(0, (now - capture).days) if capture else None

    def add(tag, *rs):
        if tag not in tags:
            tags.append(tag)
        for r in rs:
            if r not in reasons:
                reasons.append(r)

    # --- finance subtype -------------------------------------------------
    fin_durable = []
    if "statement" in text and _contains(text, "beginning balance", "ending balance",
                                          "transactions", "statement period", "previous balance"):
        fin_durable.append("statement")
    if "receipt" in text or ("invoice" in text) or ("total" in text and "tax" in text):
        fin_durable.append("receipt/invoice")
    if _contains(text, "tax return", "w-2", "1099", "irs refund"):
        fin_durable.append("tax")
    if "payment confirmation" in text or "confirmation number" in text and "paid" in text:
        fin_durable.append("payment-confirmation")
    fin_ephemeral = _contains(
        text, "current balance", "available balance", "account balance",
        "portfolio value", "total value", "net worth", "watchlist",
        "holdings value", "cash & holdings",
    )
    fin_news = _contains(
        text, "stock market", "market today", "shares fell", "shares rose",
        "dow jones", "s&p 500", "nasdaq", "market news", "breaking:",
    )
    fin_personal = _contains(text, "my portfolio", "your portfolio", "account balance",
                              "available balance", "ending in", "holdings")
    fin_any = bool(fin_durable or fin_ephemeral or fin_news or fin_personal
                   or any(i in text for i in FINANCE_INSTITUTIONS)
                   or _contains(text, "balance", "portfolio", "401(k)", "brokerage"))

    finance_subtype = ""
    if fin_durable:
        finance_subtype = "durable"
    elif fin_ephemeral:
        finance_subtype = "ephemeral"
    elif fin_news and not fin_personal:
        finance_subtype = "news"
    elif fin_any:
        finance_subtype = "ambiguous"

    if finance_subtype == "durable":
        add("finance_durable", f"finance record ({', '.join(fin_durable)})")
    elif finance_subtype == "ephemeral":
        add("finance_ephemeral", "point-in-time balance/portfolio snapshot")
    elif finance_subtype == "news":
        add("finance_news", "market news, no personal record")
    elif finance_subtype == "ambiguous":
        add("finance_ambiguous", "finance-looking, subtype unclear")

    # --- other protected categories --------------------------------------
    protected_hits = []
    if _contains(text, "boarding pass", "flight confirmation", "itinerary"):
        protected_hits.append("ticket/travel")
    if _contains(text, "passport", "driver's license", "driver license", "social security"):
        protected_hits.append("id document")
    if _contains(text, "prescription", "lab result", "medical record", "appointment confirmation"):
        protected_hits.append("medical")
    if _contains(text, "agreement", "contract", "signed", "notary"):
        protected_hits.append("legal")
    if "qr" in fname or "qr code" in text:
        protected_hits.append("qr code")
    # Receipts already captured as finance_durable; standalone receipt w/o
    # finance words still protected.
    if "receipt" in text and "finance_durable" not in tags:
        protected_hits.append("receipt")
    for h in protected_hits:
        add("protected", f"protected: {h}")

    keepworthy = _contains(text, "recipe", "ingredients", "directions", "how to")
    if keepworthy and "protected" not in tags and finance_subtype != "durable":
        add("screenshot_keepworthy_hint", "possibly useful screenshot (recipe/directions)")

    # --- content junk signals --------------------------------------------
    junk_hits = []
    chat = _contains(text, "discord", "imessage", "whatsapp", "telegram", "messenger", "signal app")
    if chat:
        junk_hits.append("chat screenshot")
    game = _contains(text, "gameplay", "xbox", "playstation", "ps5", "ps4", "nintendo",
                      "steam", "twitch", "fortnite", "minecraft", "roblox", "valorant",
                      "call of duty", "victory royale", "hud")
    if game:
        junk_hits.append("gaming")
    meme = _contains(text, "meme")
    if meme:
        junk_hits.append("meme")
    news = _contains(text, "headline", "breaking news", "read more", "subscribe",
                      "cnn", "bbc", "huffpost", "buzzfeed")
    if news and finance_subtype != "news":
        junk_hits.append("news article")

    ocr_len = len((a.get("ocr_text") or "").strip())

    clip_label = a.get("clip_label") or ""
    clip_score = float(a.get("clip_score") or 0)
    if clip_label:
        add(f"clip_{clip_label}", f"CLIP top match {clip_label} {clip_score:.2f}")

    # --- band decision (pre-cluster) --------------------------------------
    if finance_subtype == "durable" or "protected" in tags:
        band = "protected"
    elif finance_subtype == "ambiguous":
        band = "protected"
        add("protected", "ambiguous finance -> protected review")
    elif finance_subtype == "ephemeral":
        if age_days is not None and age_days > 180:
            band = "likely_junk"
            add("finance_ephemeral_stale", f"ephemeral snapshot aged {age_days}d (>180d)")
        elif age_days is not None and age_days > 30:
            band = "uncertain"
            add("finance_ephemeral_aging", f"ephemeral snapshot aged {age_days}d (31-180d)")
        else:
            band = "protected"
            add("finance_ephemeral_fresh", "ephemeral snapshot <=30d old")
    elif finance_subtype == "news":
        band = "likely_junk"
    elif clip_label == "finance_record" and clip_score >= 0.5:
        band = "protected"
        add("protected", f"CLIP finance record ({clip_score:.2f})")
    elif clip_label == "finance_snapshot" and clip_score >= 0.5:
        if age_days is not None and age_days > 180:
            band = "likely_junk"
            add("clip_finance_stale", f"CLIP ephemeral snapshot aged {age_days}d (>180d)")
        elif age_days is not None and age_days > 30:
            band = "uncertain"
            add("clip_finance_aging", f"CLIP ephemeral snapshot aged {age_days}d (31-180d)")
        else:
            band = "protected"
            add("clip_finance_fresh", "CLIP ephemeral snapshot <=30d old")
    elif clip_label in ("chat_screenshot", "meme", "gaming", "news_article") and clip_score >= 0.55 \
            and source_type in ("screenshot", "downloaded_or_unknown"):
        band = "likely_junk"
        add("content_junk", f"CLIP {clip_label} ({clip_score:.2f})")
    elif junk_hits and source_type in ("screenshot", "downloaded_or_unknown"):
        band = "likely_junk"
        add("content_junk", ", ".join(junk_hits))
    elif source_type == "screenshot" and ocr_len >= 150 and "screenshot_keepworthy_hint" not in tags:
        band = "likely_junk"
        add("text_heavy_screenshot", f"text-heavy screenshot (OCR {ocr_len} chars), no protected signals")
    elif source_type == "screenshot":
        band = "uncertain"
        add("screenshot_unclassified", "screenshot with no confident content/protected signals")
    elif source_type == "camera":
        band = "keep"
        blur = a.get("blur_score")
        if blur is not None and median_blur is not None:
            thresh = max(5.0, min(20.0, 0.2 * median_blur))
            if blur < thresh:
                band = "uncertain"
                add("blurry_soft_focus", f"soft focus (blur {blur:.1f} < {thresh:.1f}); review only, unique photo")
    elif source_type == "downloaded_or_unknown":
        fmt_u = (a.get("format") or "").upper()
        if fmt_u in ("MP4", "QT", "MOV") or str(a.get("asset_type") or "").upper() == "VIDEO":
            band = "keep"
            add("video_out_of_scope", "video asset; photo cleanup preview pass skips videos")
        elif fmt_u in ("CR2", "NEF", "CRW", "ARW", "SRF", "DNG", "ORF", "RW2", "RAF", "MRW", "ERF", "KDC"):
            # RAW extensions are camera-original signals even when Amazon's
            # catalogue lacks parsed make/model for the format.
            band = "keep"
            add("raw_camera_original", "RAW camera file (extension signal), no junk content signals")
        elif clip_label in ("photo_people", "photo_scene") and clip_score >= 0.6:
            band = "keep"
            add("clip_photo", f"CLIP photograph ({clip_label} {clip_score:.2f})")
        elif (a.get("width") or 0) and (a.get("width") or 0) >= 2000 and fmt_u in ("JPEG", "JPG", "HEIC", "HEIF"):
            band = "keep"
            add("likely_camera_original", "high-resolution image, no junk signals")
        else:
            band = "uncertain"
            add("downloaded_unknown", "no camera EXIF, no confident classification")
    else:
        band = "uncertain"

    if finance_subtype == "news" and "content_junk" not in tags:
        add("content_junk", "market news")
    for h in junk_hits:
        if "content_junk" not in tags and band == "likely_junk":
            add("content_junk", ", ".join(junk_hits))
            break

    return {"tags": tags, "reasons": reasons, "band": band,
            "finance_subtype": finance_subtype, "age_days": age_days}


class _UnionFind:
    def __init__(self, ids):
        self.p = {i: i for i in ids}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def classify_all(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    rows = [dict(r) for r in conn.execute("SELECT * FROM assets")]
    for r in rows:
        r["tags"] = json.loads(r.get("tags") or "[]")
        r["reasons"] = json.loads(r.get("reasons") or "[]")

    camera_blurs = sorted(r["blur_score"] for r in rows
                           if r.get("source_type") == "camera" and r.get("blur_score") is not None)
    median_blur = camera_blurs[len(camera_blurs) // 2] if camera_blurs else None

    by_id = {}
    for r in rows:
        res = base_classify(r, now, median_blur)
        r.update(res)
        r["cluster_id"] = ""
        r["cluster_kind"] = ""
        r["cluster_rank"] = 0
        r["is_canonical"] = 0
        r["finance_group"] = ""
        r["is_newest_finance"] = 0
        by_id[r["id"]] = r

    # --- duplicate / burst clusters ---------------------------------------
    ids = [r["id"] for r in rows]
    uf = _UnionFind(ids)
    # exact-hash groups
    by_sha: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        if r.get("sha256"):
            by_sha[r["sha256"]].append(r["id"])
    for members in by_sha.values():
        for other in members[1:]:
            uf.union(members[0], other)
    # exact-hash groups from catalogue MD5s (no image download needed)
    by_md5: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        if r.get("md5"):
            by_md5[r["md5"]].append(r["id"])
    for members in by_md5.values():
        for other in members[1:]:
            uf.union(members[0], other)
    # near-duplicate candidates via phash banding (4x16-bit bands)
    bands: dict[tuple, list[int]] = defaultdict(list)
    for r in rows:
        if r.get("phash"):
            v = int(r["phash"], 16)
            for b in range(4):
                bands[(b, (v >> (16 * b)) & 0xFFFF)].append(r["id"])
    seen_pairs = set()
    for members in bands.values():
        if len(members) > 400:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                pair = (min(members[i], members[j]), max(members[i], members[j]))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                if hamming_hex(by_id[pair[0]]["phash"], by_id[pair[1]]["phash"]) <= 6:
                    uf.union(pair[0], pair[1])
    # burst neighbours: close in time, same-ish image
    timed = sorted((r for r in rows if r.get("phash") and r.get("capture_time")),
                   key=lambda r: r["capture_time"])
    for i in range(len(timed) - 1):
        a, b = timed[i], timed[i + 1]
        try:
            dt = abs((datetime.fromisoformat(b["capture_time"])
                      - datetime.fromisoformat(a["capture_time"])).total_seconds())
        except ValueError:
            continue
        if dt <= 2 and hamming_hex(a["phash"], b["phash"]) <= 14:
            uf.union(a["id"], b["id"])

    clusters: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        clusters[uf.find(r["id"])].append(r)
    clusters = {root: m for root, m in clusters.items() if len(m) > 1}

    def canonical_key(r):
        durable = 1 if "finance_durable" in r["tags"] or "protected" in r["tags"] else 0
        camera = 1 if r.get("source_type") == "camera" else 0
        area = (r.get("width") or 0) * (r.get("height") or 0)
        blur = r.get("blur_score") or 0
        return (durable, camera, area, blur)

    for root, members in clusters.items():
        if len(members) < 2:
            continue
        members_sorted = sorted(members, key=canonical_key, reverse=True)
        canonical = members_sorted[0]
        cid = f"cluster_{canonical['id']}"
        # burst or duplicate?
        times = sorted(r["capture_time"] for r in members if r.get("capture_time"))
        is_burst = False
        for i in range(len(times) - 1):
            try:
                if abs((datetime.fromisoformat(times[i + 1])
                        - datetime.fromisoformat(times[i])).total_seconds()) <= 2:
                    is_burst = True
                    break
            except ValueError:
                pass
        kind = "burst" if is_burst else "duplicate"
        for rank, r in enumerate(members_sorted, start=1):
            r["cluster_id"] = cid
            r["cluster_kind"] = kind
            r["cluster_rank"] = rank
            r["is_canonical"] = 1 if r["id"] == canonical["id"] else 0
        for r in members_sorted[1:]:
            if "finance_ephemeral" in r["tags"]:
                continue  # finance pass decides
            if r["band"] == "protected":
                r["band"] = "uncertain"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["duplicate_protected_copy"]))
                r["reasons"] = list(dict.fromkeys(r["reasons"] + ["duplicate copy of a protected item; review before purging either"]))
                continue
            ham = hamming_hex(r["phash"], canonical["phash"]) if r.get("phash") and canonical.get("phash") else 999
            exact = bool(
                (r.get("sha256") and canonical.get("sha256") and r["sha256"] == canonical["sha256"])
                or (r.get("md5") and canonical.get("md5") and r["md5"] == canonical["md5"])
            )
            if exact:
                r["band"] = "likely_junk"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["duplicate_exact"]))
                r["reasons"] = list(dict.fromkeys(r["reasons"] + [f"exact duplicate of #{canonical['id']}"]))
            elif kind == "burst":
                if ham > 10:
                    r["band"] = "uncertain"
                    r["tags"] = list(dict.fromkeys(r["tags"] + ["burst_expression_variant"]))
                    r["reasons"] = list(dict.fromkeys(r["reasons"] + ["burst frame differs materially from best frame; possible expression change"]))
                else:
                    r["band"] = "likely_junk"
                    r["tags"] = list(dict.fromkeys(r["tags"] + ["burst_superseded"]))
                    r["reasons"] = list(dict.fromkeys(r["reasons"] + [f"burst frame superseded by #{canonical['id']} (best sharpness/exposure)"]))
            elif ham <= 3:
                r["band"] = "likely_junk"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["duplicate_near"]))
                r["reasons"] = list(dict.fromkeys(r["reasons"] + [f"near-duplicate of #{canonical['id']} (hamming {ham})"]))
            elif (r.get("blur_score") or 0) <= 0.6 * (canonical.get("blur_score") or 0):
                r["band"] = "likely_junk"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["duplicate_blurry"]))
                r["reasons"] = list(dict.fromkeys(r["reasons"] + ["much blurrier than the kept duplicate"]))
            else:
                r["band"] = "uncertain"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["duplicate_variant"]))
                r["reasons"] = list(dict.fromkeys(r["reasons"] + [f"possible variant of #{canonical['id']} (hamming {ham}); review"]))

    # --- finance ephemeral groups: supersession + newest kept --------------
    fin_groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if "finance_ephemeral" in r["tags"]:
            key = _finance_group_key(((r.get("ocr_text") or "") + " " + (r.get("filename") or "")).lower())
            r["finance_group"] = key
            fin_groups[key].append(r)
    for key, members in fin_groups.items():
        newest = max(members, key=lambda r: (r.get("capture_time") or "", canonical_key(r)))
        for r in members:
            if r["id"] == newest["id"]:
                r["is_newest_finance"] = 1
            else:
                r["is_newest_finance"] = 0
                r["band"] = "likely_junk"
                r["tags"] = list(dict.fromkeys(r["tags"] + ["finance_ephemeral_superseded"]))
                r["reasons"] = list(dict.fromkeys(
                    r["reasons"] + [f"superseded by newer {key} snapshot #{newest['id']}"]))
        # newest/singleton already banded by age in base pass; if a duplicate
        # pass downgraded the newest finance item, restore age-based band.
        if newest["band"] == "uncertain" and "duplicate_variant" in newest["tags"]:
            res = base_classify(newest, now, median_blur)
            newest["band"] = res["band"]

    # --- persist ------------------------------------------------------------
    with conn:
        for r in rows:
            conn.execute(
                """UPDATE assets SET source_type=?, tags=?, reasons=?, band=?,
                   cluster_id=?, cluster_kind=?, cluster_rank=?, is_canonical=?,
                   finance_group=?, is_newest_finance=? WHERE id=?""",
                (r.get("source_type", "unknown"), json.dumps(r["tags"]), json.dumps(r["reasons"]),
                 r["band"], r.get("cluster_id", ""), r.get("cluster_kind", ""),
                 r.get("cluster_rank", 0), r.get("is_canonical", 0),
                 r.get("finance_group", ""), r.get("is_newest_finance", 0), r["id"]),
            )
    return {"assets": len(rows), "median_blur": median_blur,
            "clusters": sum(1 for m in clusters.values() if len(m) > 1)}


# --------------------------------------------------------------------------
# Import / scan
# --------------------------------------------------------------------------

def _upsert(conn, source, feats, external_id=None):
    now = _now_iso()
    capture = feats.get("capture_time")
    capture_iso = capture.replace(microsecond=0).isoformat() if isinstance(capture, datetime) else capture
    vals = {
        "source": source, "external_id": external_id, "path": feats.get("path"),
        "filename": feats.get("filename"), "format": feats.get("format"),
        "width": feats.get("width"), "height": feats.get("height"),
        "file_size": feats.get("file_size"), "capture_time": capture_iso,
        "camera_make": feats.get("camera_make"), "camera_model": feats.get("camera_model"),
        "has_gps": feats.get("has_gps") or 0, "sha256": feats.get("sha256"),
        "md5": feats.get("md5"), "owner_id": feats.get("owner_id") or "",
        "asset_type": feats.get("asset_type") or "",
        "phash": feats.get("phash"), "blur_score": feats.get("blur_score"),
        "ocr_text": feats.get("ocr_text") or "", "ocr_method": feats.get("ocr_method") or "",
        "source_type": detect_source_type(feats),
        "created_at": now, "updated_at": now,
    }
    cols = list(vals.keys())
    if external_id:
        row = conn.execute("SELECT id FROM assets WHERE source=? AND external_id=?",
                           (source, str(external_id))).fetchone()
    elif vals["path"]:
        row = conn.execute("SELECT id FROM assets WHERE path=?", (vals["path"],)).fetchone()
    else:
        row = None
    with conn:
        if row:
            conn.execute(
                f"UPDATE assets SET {', '.join(c+'=?' for c in cols)}, updated_at=? WHERE id=?",
                [vals[c] for c in cols] + [now, row["id"]],
            )
            return row["id"]
        conn.execute(
            f"INSERT INTO assets ({', '.join(cols)}) VALUES ({', '.join('?'*len(cols))})",
            [vals[c] for c in cols],
        )
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".tiff", ".tif", ".bmp", ".avif"}


def scan_folder(conn, root: str | Path, ocr_mode: str = "auto") -> dict:
    root = Path(root)
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    n = 0
    for p in files:
        feats = extract_features(p, ocr_mode)
        _upsert(conn, "folder", feats)
        n += 1
    result = classify_all(conn)
    result["scanned"] = n
    return result


def _pick(row: dict, keys: list[str]):
    low = {(k or "").strip().lower().replace(" ", "_"): v for k, v in row.items()}
    for k in keys:
        if low.get(k) not in (None, ""):
            return low[k]
    return None


def import_catalogue(conn, catalogue_path: str | Path, preview_dir: str | Path | None = None) -> dict:
    # bulk-load speed: this is a generated local index, rebuilt by re-import
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA journal_mode=MEMORY")
    except Exception:
        pass
    catalogue_path = Path(catalogue_path)
    if catalogue_path.suffix.lower() == ".json":
        data = json.loads(catalogue_path.read_text(encoding="utf-8"))
        rows = data.get("assets", data) if isinstance(data, dict) else data
    else:
        with open(catalogue_path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    preview_dir = Path(preview_dir) if preview_dir else None
    n = 0
    for row in rows:
        external_id = _pick(row, ["amazon_id", "asset_id", "id", "node_id"])
        filename = _pick(row, ["filename", "name", "file_name", "title"]) or "unknown"
        local = _pick(row, ["local_path", "path", "preview_path", "file_path"])
        p = Path(local) if local else None
        if (p is None or not p.exists()) and preview_dir:
            cand = preview_dir / filename
            if cand.exists():
                p = cand
        if p and p.exists():
            feats = extract_features(p, "auto")
            if _pick(row, ["ocr_text", "text"]):
                feats["ocr_text"] = str(_pick(row, ["ocr_text", "text"]))
                feats["ocr_method"] = "catalogue"
            feats["md5"] = _pick(row, ["md5"]) or feats.get("md5")
            feats["owner_id"] = _pick(row, ["ownerid", "owner_id"]) or ""
            feats["asset_type"] = _pick(row, ["assettype", "asset_type"]) or ""
        else:
            capture = parse_capture_time(str(filename), str(_pick(row, ["contentdate", "datetimedigitized", "datetimedoriginal", "createddate", "capture_time", "created_at", "date", "taken_at"]) or "") or None, None)
            feats = {
                "path": None, "filename": str(filename),
                "format": (_pick(row, ["extension", "contenttype", "format", "type", "mime_type"]) or None),
                "width": _int_or_none(_pick(row, ["width", "w"])), "height": _int_or_none(_pick(row, ["height", "h"])),
                "file_size": _int_or_none(_pick(row, ["file_size", "size"])),
                "capture_time": capture, "camera_make": _pick(row, ["camera_make", "make"]),
                "camera_model": _pick(row, ["camera_model", "model"]),
                "has_gps": 1 if _pick(row, ["has_gps", "gps"]) in (1, "1", "true", True) else 0,
                "sha256": None, "md5": _pick(row, ["md5"]), "owner_id": _pick(row, ["ownerid", "owner_id"]) or "",
                "asset_type": _pick(row, ["assettype", "asset_type"]) or "",
                "phash": None, "blur_score": None,
                "ocr_text": str(_pick(row, ["ocr_text", "text"]) or ""),
                "ocr_method": "catalogue" if _pick(row, ["ocr_text", "text"]) else "",
            }
            feats["source_type"] = detect_source_type({**feats, "format": (str(feats["format"]).upper() if feats["format"] else None)})
            _upsert(conn, "catalogue", feats, external_id=external_id)
            n += 1
            continue
        feats["source_type"] = detect_source_type(feats)
        _upsert(conn, "catalogue", feats, external_id=external_id)
        n += 1
    result = classify_all(conn)
    result["imported"] = n
    return result


def _int_or_none(v):
    try:
        return int(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Stats / export
# --------------------------------------------------------------------------

def preview_path_for(external_id: str | None) -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "previews" / f"{external_id}.jpg"


def ocr_preview_pass(conn, limit: int = 0) -> dict:
    """OCR + phash + blur from cached previews; reclassifies afterwards.

    Only touches catalogue assets (external_id set) whose preview file
    exists and whose OCR has not run yet. Original catalogue dimensions
    and camera metadata are preserved; the preview supplies phash/blur/OCR
    and becomes the served thumbnail path.
    """
    from PIL import Image

    _register_heif()
    rows = conn.execute(
        "SELECT id, external_id, path FROM assets WHERE external_id IS NOT NULL "
        "AND (ocr_method IS NULL OR ocr_method IN ('', 'none')) ORDER BY capture_time DESC"
    ).fetchall()
    todo = []
    for r in rows:
        p = preview_path_for(r["external_id"])
        if p.exists() and p.stat().st_size > 500:
            todo.append((r["id"], p))
    if limit:
        todo = todo[:limit]
    def _work(item):
        aid, p = item
        try:
            with Image.open(p) as img:
                phash = average_hash(img)
                thumb = img.convert("L").copy()
                thumb.thumbnail((512, 512))
                blur = round(_laplacian_variance(thumb), 3)
        except Exception:
            return None
        ocr_text, ocr_method = ocr_for_image(p, "auto")
        return (aid, p, phash, blur, ocr_text, ocr_method)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    done = 0
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        futures = [ex.submit(_work, item) for item in todo]
        for fut in as_completed(futures):
            res = fut.result()
            if res is None:
                continue
            aid, p, phash, blur, ocr_text, ocr_method = res
            with conn:
                conn.execute(
                    "UPDATE assets SET path=?, phash=?, blur_score=?, ocr_text=?, ocr_method=?, "
                    "updated_at=? WHERE id=?",
                    (str(p), phash, blur, ocr_text, ocr_method, _now_iso(), aid))
            done += 1
            if done % 200 == 0:
                print(f"ocr progress {done}/{len(todo)}", flush=True)
    result = classify_all(conn)
    result["ocr_done"] = done
    return result


def get_stats(conn) -> dict:
    stats: dict = {"total": 0, "by_band": {}, "by_decision": {}, "by_tag": {}, "by_cloud_status": {}}
    for band, c in conn.execute("SELECT band, COUNT(*) FROM assets GROUP BY band"):
        stats["by_band"][band] = c
    for dec, c in conn.execute("SELECT decision, COUNT(*) FROM assets GROUP BY decision"):
        stats["by_decision"][dec] = c
    # cloud_status is '' until the API tool verifies the item on Amazon;
    # then it records AVAILABLE/TRASH from bulk/nodes/fetch.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    if "cloud_status" in cols:
        for st, c in conn.execute(
                "SELECT COALESCE(NULLIF(cloud_status,''),'unknown'), COUNT(*) "
                "FROM assets GROUP BY cloud_status"):
            stats["by_cloud_status"][st] = c
    else:
        stats["by_cloud_status"] = {"unknown": 0}
    total = conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    stats["total"] = total
    tag_counts: dict[str, int] = defaultdict(int)
    for (tags_json,) in conn.execute("SELECT tags FROM assets"):
        for t in json.loads(tags_json or "[]"):
            tag_counts[t] += 1
    stats["by_tag"] = dict(sorted(tag_counts.items(), key=lambda kv: -kv[1]))
    stats["clusters"] = conn.execute(
        "SELECT COUNT(DISTINCT cluster_id) FROM assets WHERE cluster_id != ''").fetchone()[0]
    return stats


def export_manifests(conn, outdir: str | Path) -> dict:
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    # Already-trashed cloud items (cloud_status='TRASH', recorded by
    # amazon_trash_api.py) are done - never re-export them as candidates.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    not_trashed = "AND COALESCE(cloud_status,'') != 'TRASH'" if "cloud_status" in cols else ""
    rows = conn.execute(
        f"SELECT * FROM assets WHERE decision='junk' {not_trashed} "
        "ORDER BY capture_time, filename").fetchall()
    fields = ["id", "amazon_id", "filename", "capture_time", "band", "tags", "reasons", "path"]
    def write_csv(name, data):
        with open(outdir / name, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(fields)
            for r in data:
                w.writerow([r["id"], r["external_id"] or "", r["filename"], r["capture_time"] or "",
                            r["band"], ";".join(json.loads(r["tags"] or "[]")),
                            "; ".join(json.loads(r["reasons"] or "[]")), r["path"] or ""])
    write_csv("amazon_trash_manifest.csv", rows)
    # phone instructions grouped by date (same rows, sorted for manual batches)
    write_csv("phone_cleanup_instructions.csv", rows)
    summary = {"exported_at": _now_iso(), "purge_candidates": len(rows), "stats": get_stats(conn)}
    (outdir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
