"""Harvest the Amazon Photos catalogue (metadata only, no image downloads).

Opens a headed Chromium with a persistent profile (data/amazon-profile).
YOU sign in there yourself; the script polls until the photo grid appears,
then pages the same internal search API the web UI uses
(/drive/v1/search, limit=200, startToken pagination) from inside the
signed-in page, extracting slim records and writing verified JSON chunks
to data/catalogue_chunks/. No credentials are read, stored, or logged by
this script beyond the browser profile itself (gitignored).

Usage:  python harvest_amazon.py [--max-pages N] [--login-timeout 900]
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "data" / "amazon-profile"
OUTDIR = ROOT / "data" / "catalogue_chunks"
PHOTOS_URL = "https://www.amazon.com/photos"

FETCH_PAGE_JS = """async (token) => {
  const cookies = {};
  for (const p of document.cookie.split(";")) {
    const i = p.indexOf("=");
    if (i > 0) cookies[p.slice(0, i).trim()] = p.slice(i + 1).trim();
  }
  const H = {
    "x-amz-clouddrive-appid": "YW16bjEuYXBwbGljYXRpb24uMjllMmU2YjgxZDE3NDhjYWIxZjM4MDQwZGZmMjJkYmY",
    "x-amzn-sessionid": cookies["session-id"] || ""
  };
  let url = "https://www.amazon.com/drive/v1/search?asset=ALL&filters=type%3A%28PHOTOS+OR+VIDEOS%29&limit=200&lowResThumbnail=true&searchContext=customer&sort=%5B%27contentProperties.contentDate+DESC%27%5D&groupByForTime=month&resourceVersion=V2&ContentType=JSON";
  if (token) url += "&startToken=" + encodeURIComponent(token);
  const r = await fetch(url, {credentials: "include", headers: H});
  if (r.status !== 200) return {status: r.status, error: (await r.text()).slice(0, 200)};
  const j = await r.json();
  const slim = (d) => {
    const cp = d.contentProperties || {};
    const im = cp.image || {};
    let assetType = "";
    try { assetType = (d.childAssetTypeInfo && d.childAssetTypeInfo[0] && d.childAssetTypeInfo[0].assetType) || ""; } catch (e) {}
    return {
      id: d.id, name: d.name || "", kind: d.kind || "", subKinds: d.subKinds || [],
      createdBy: d.createdBy || "", createdDate: d.createdDate || "", modifiedDate: d.modifiedDate || "",
      status: d.status || "", contentDate: cp.contentDate || "", contentType: cp.contentType || "",
      extension: cp.extension || "", size: cp.size ? Number(cp.size) : null, md5: cp.md5 || "",
      w: im.width ? Number(im.width) : null, h: im.height ? Number(im.height) : null,
      make: im.make || "", model: im.model || "", orientation: im.orientation || "",
      dateTimeOriginal: im.dateTimeOriginal || "", assetType: assetType,
      ownerId: d.ownerId || "", labels: d.labels || [], keywords: d.keywords || []
    };
  };
  return {status: 200, total: j.count, nextToken: j.nextToken || null, assets: (j.data || []).map(slim)};
}"""


def write_chunk(buffer: list, idx: int, total_count: int, pages: int) -> Path:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "harvestedAt": datetime.now().isoformat(),
        "count": len(buffer),
        "totalCount": total_count,
        "pages": pages,
        "assets": buffer,
    }
    tmp = OUTDIR / f"catalogue_chunk_{idx:03d}.json.tmp"
    final = OUTDIR / f"catalogue_chunk_{idx:03d}.json"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(final)
    return final


def wait_for_login(page, timeout_s: int) -> bool:
    deadline = time.time() + timeout_s
    print("WAITING_FOR_LOGIN sign in to Amazon Photos in the opened Chromium window...", flush=True)
    while time.time() < deadline:
        try:
            wrappers = page.locator('[data-testid="image-thumbnail-wrapper"]').count()
            password = page.locator('input[type="password"]').count()
            if wrappers > 0 and password == 0:
                print(f"SIGNED_IN wrappers={wrappers} url={page.url}", flush=True)
                return True
        except Exception:
            pass
        time.sleep(5)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0, help="0 = all pages")
    ap.add_argument("--login-timeout", type=int, default=900)
    args = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("playwright not installed. Run: pip install playwright && playwright install chromium")

    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=False, viewport={"width": 1400, "height": 950})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(PHOTOS_URL, wait_until="domcontentloaded", timeout=90000)
        if not wait_for_login(page, args.login_timeout):
            print("LOGIN_TIMEOUT", flush=True)
            ctx.close()
            raise SystemExit(2)
        page.wait_for_timeout(3000)

        token = None
        buffer: list = []
        chunk_idx = 0
        total = 0
        pages = 0
        started = datetime.now().isoformat()
        while True:
            result = page.evaluate(FETCH_PAGE_JS, token)
            if result.get("status") != 200:
                print(f"STOP status={result.get('status')} error={result.get('error')} count={total} pages={pages}", flush=True)
                break
            assets = result.get("assets") or []
            buffer.extend(assets)
            total += len(assets)
            pages += 1
            token = result.get("nextToken")
            print(f"page {pages} total={total} buffered={len(buffer)}", flush=True)
            if len(buffer) >= 10000:
                path = write_chunk(buffer, chunk_idx, total, pages)
                print(f"WROTE {path} ({len(buffer)} assets)", flush=True)
                buffer = []
                chunk_idx += 1
            if not token:
                break
            if args.max_pages and pages >= args.max_pages:
                print("MAX_PAGES reached", flush=True)
                break
            time.sleep(0.25)
        if buffer:
            path = write_chunk(buffer, chunk_idx, total, pages)
            print(f"WROTE {path} ({len(buffer)} assets)", flush=True)
            chunk_idx += 1
        print(json.dumps({"done": True, "startedAt": started, "total": total,
                          "pages": pages, "chunks": chunk_idx, "complete": token is None}), flush=True)
        ctx.close()


if __name__ == "__main__":
    main()
