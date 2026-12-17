"""Fetch Amazon thumbnail previews for catalogue assets that need them.

Opens a headed Edge (Playwright persistent profile in data/amazon-profile;
YOU sign in there once — the everyday Edge profile cannot be automated).
After sign-in it tries direct CDN fetches using the session cookies from
the Playwright context; if the CDN refuses those, it falls back to
fetching inside the page and returning bytes to Python.

Only assets matching the requested band (default: uncertain) are fetched,
at viewBox=512,512 (~10-120KB each), into data/previews/<amazonId>.jpg.
Resumable: existing non-empty files are skipped. Nothing is deleted.
"""
from __future__ import annotations

import argparse
import base64
import sqlite3
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "data" / "amazon-profile"
PREVIEWS = ROOT / "data" / "previews"
DB = ROOT / "data" / "cleanup.sqlite3"
PHOTOS_URL = "https://www.amazon.com/photos"


def load_targets(band: str, limit: int) -> list[dict]:
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    sql = ("SELECT external_id, owner_id FROM assets WHERE band=? AND external_id IS NOT NULL "
           "AND owner_id IS NOT NULL AND owner_id!='' ORDER BY capture_time DESC")
    rows = [dict(r) for r in conn.execute(sql, (band,))]
    conn.close()
    if limit:
        rows = rows[:limit]
    return rows


def thumb_url(asset: dict, size: int = 512) -> str:
    return (f"https://thumbnails-photos.amazon.com/v1/thumbnail/{asset['external_id']}"
            f"?viewBox={size},{size}&ownerId={asset['owner_id']}")


def dest_for(asset_id: str) -> Path:
    return PREVIEWS / f"{asset_id}.jpg"


def direct_fetch(asset: dict, cookie_header: str) -> tuple[str, int]:
    req = urllib.request.Request(
        thumb_url(asset),
        headers={"User-Agent": "Mozilla/5.0", "Cookie": cookie_header})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
    if len(data) < 500:
        raise ValueError(f"tiny response {len(data)}")
    dest = dest_for(asset["external_id"])
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return asset["external_id"], len(data)


def wait_for_login(page, timeout_s: int) -> bool:
    deadline = time.time() + timeout_s
    print("WAITING_FOR_LOGIN sign in to Amazon Photos in the opened Edge window...", flush=True)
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


FETCH_JS = """async (items) => {
  const out = [];
  for (const it of items) {
    try {
      const r = await fetch(it.url, {credentials: "include"});
      if (!r.ok) { out.push({id: it.id, error: r.status}); continue; }
      const buf = await r.arrayBuffer();
      let bin = "";
      const bytes = new Uint8Array(buf);
      const CH = 32768;
      for (let i = 0; i < bytes.length; i += CH) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
      }
      out.push({id: it.id, b64: btoa(bin)});
    } catch (e) {
      out.push({id: it.id, error: String(e).slice(0, 100)});
    }
  }
  return out;
}"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--band", default="uncertain")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--login-timeout", type=int, default=900)
    args = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("playwright not installed. Run: pip install playwright")

    targets = load_targets(args.band, args.limit)
    todo = [a for a in targets if not (dest_for(a["external_id"]).exists() and dest_for(a["external_id"]).stat().st_size > 500)]
    print(f"targets={len(targets)} todo={len(todo)} band={args.band}", flush=True)
    if not todo:
        print("NOTHING_TO_DO", flush=True)
        return

    PREVIEWS.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=False,
            viewport={"width": 1400, "height": 950})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(PHOTOS_URL, wait_until="domcontentloaded", timeout=90000)
        if not wait_for_login(page, args.login_timeout):
            print("LOGIN_TIMEOUT", flush=True)
            ctx.close()
            raise SystemExit(2)

        # Direct-fetch test with context cookies (values never printed).
        cookies = ctx.cookies()
        cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        test_asset = todo[0]
        direct_ok = False
        try:
            _id, size = direct_fetch(test_asset, cookie_header)
            print(f"DIRECT_OK first={_id} bytes={size}", flush=True)
            direct_ok = True
            done = {test_asset["external_id"]}
        except Exception as e:
            print(f"DIRECT_FAILED {type(e).__name__}: {str(e)[:120]} — falling back to in-page fetch", flush=True)
            done = set()

        if direct_ok:
            rest = [a for a in todo if a["external_id"] not in done]
            ok = 0
            with ThreadPoolExecutor(max_workers=args.workers) as ex:
                futures = {ex.submit(direct_fetch, a, cookie_header): a["external_id"] for a in rest}
                for fut in as_completed(futures):
                    aid = futures[fut]
                    try:
                        fut.result()
                        ok += 1
                    except Exception as e:
                        print(f"FAIL {aid}: {str(e)[:100]}", flush=True)
                    if (ok + len(done)) % 200 < args.workers:
                        print(f"progress {len(done)+ok}/{len(todo)}", flush=True)
            print(f"DONE direct ok={ok + len(done)}/{len(todo)}", flush=True)
        else:
            # In-page fetch fallback, batched.
            ok = 0
            BATCH = 20
            for i in range(0, len(todo), BATCH):
                batch = todo[i:i + BATCH]
                items = [{"id": a["external_id"], "url": thumb_url(a)} for a in batch]
                try:
                    results = page.evaluate(FETCH_JS, items)
                except Exception as e:
                    print(f"BATCH_FAIL at {i}: {str(e)[:160]}", flush=True)
                    time.sleep(5)
                    continue
                for res in results:
                    if res.get("b64"):
                        data = base64.b64decode(res["b64"])
                        if len(data) > 500:
                            dest = dest_for(res["id"])
                            tmp = dest.with_suffix(".tmp")
                            tmp.write_bytes(data)
                            tmp.replace(dest)
                            ok += 1
                        else:
                            print(f"FAIL {res['id']}: tiny {len(data)}", flush=True)
                    else:
                        print(f"FAIL {res.get('id')}: {res.get('error')}", flush=True)
                print(f"progress {ok}/{len(todo)}", flush=True)
                time.sleep(0.3)
            print(f"DONE in-page ok={ok}/{len(todo)}", flush=True)
        ctx.close()


if __name__ == "__main__":
    main()
