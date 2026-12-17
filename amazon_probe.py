"""Phase-0 probe for amazon.com/photos (headed browser, YOU log in).

Amazon Photos has no supported public API, and the web catalogue's fields
(filename/date/type/dimensions/preview URLs) are undocumented. This probe
opens your real session, lets you sign in + navigate, then dumps DOM and
network diagnostics (URLs/types only, no cookies or auth headers) so the
harvester can be built against what the site actually exposes.

Usage:
    pip install playwright && playwright install chromium
    python amazon_probe.py [--seconds 90]

Output: data/amazon_probe_<timestamp>.json  (gitignored - may contain
photo filenames/dates from your library; do not share publicly)
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "data" / "amazon-profile"
PHOTOS_URL = "https://www.amazon.com/photos"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=90,
                        help="Seconds to scroll/collect after you press Enter")
    parser.add_argument("--url", default=PHOTOS_URL)
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("playwright not installed. Run: pip install playwright && playwright install chromium")

    PROFILE.mkdir(parents=True, exist_ok=True)
    network: list[dict] = []

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=False, viewport={"width": 1400, "height": 950})

        def on_response(resp):
            try:
                network.append({
                    "url": resp.url[:300],
                    "status": resp.status,
                    "type": resp.request.resource_type,
                    "ctype": (resp.headers or {}).get("content-type", "")[:80],
                })
            except Exception:
                pass

        ctx.on("response", on_response)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)

        print("A browser opened. Sign in to Amazon Photos yourself, navigate to the")
        print("photo library grid, and scroll a little so assets load.")
        input("READY? Press Enter to start collecting diagnostics...")

        dom_log: list[dict] = []
        deadline = time.time() + args.seconds
        seen_srcs: set[str] = set()
        while time.time() < deadline:
            try:
                items = page.evaluate("""() => {
                  const out = [];
                  const els = document.querySelectorAll('img, a, [data-testid], [class*="asset"], [class*="photo"]');
                  for (const el of els) {
                    const src = el.currentSrc || el.src || el.getAttribute('href') || '';
                    out.push({
                      tag: el.tagName, src: String(src).slice(0, 300),
                      alt: (el.getAttribute('alt') || '').slice(0, 200),
                      title: (el.getAttribute('title') || '').slice(0, 200),
                      aria: (el.getAttribute('aria-label') || '').slice(0, 200),
                      text: (el.innerText || '').trim().slice(0, 200),
                      dataset: {...el.dataset},
                    });
                  }
                  return out.slice(0, 1500);
                }""")
                fresh = [i for i in items if i.get("src") and i["src"] not in seen_srcs]
                for i in fresh:
                    seen_srcs.add(i["src"])
                dom_log.append({"t": datetime.now().isoformat(), "new_items": fresh[:300]})
                print(f"  collected {len(seen_srcs)} unique image/resource URLs so far")
                page.mouse.wheel(0, 2400)
                page.wait_for_timeout(1200)
            except Exception as e:
                print(f"  (collect step skipped: {e})")
                page.wait_for_timeout(1500)

        # Catalogue-shaped best effort from what we saw
        catalogue = []
        for entry in dom_log:
            for it in entry["new_items"]:
                name = it.get("alt") or it.get("title") or it.get("aria") or ""
                catalogue.append({
                    "amazon_id": (it.get("dataset") or {}).get("id") or (it.get("dataset") or {}).get("assetId") or "",
                    "filename": name,
                    "preview_url_seen": it.get("src", ""),
                    "caption_text_seen": it.get("text", ""),
                })

        out = {
            "probed_at": datetime.now().isoformat(),
            "final_url": page.url,
            "title": page.title(),
            "seconds_collected": args.seconds,
            "unique_resource_urls": len(seen_srcs),
            "dom_samples": dom_log,
            "network_sample": network[:800],
            "catalogue_guess": catalogue,
            "notes": [
                "Inspect: filename/date/type/dimensions presence, preview URL pattern + size, pagination model.",
                "Check whether bulk-select / Move to Trash controls exist in DOM and their labels/selectors.",
                "This file is gitignored - it contains your filenames. Review before sharing anything.",
            ],
        }
        out_path = ROOT / "data" / f"amazon_probe_{datetime.now():%Y%m%d_%H%M%S}.json"
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"\nWrote {out_path}")
        print(f"Unique resource URLs: {len(seen_srcs)}; network responses captured: {len(network)}")
        print("Next: inspect catalogue_guess/network_sample to design the harvester mapping.")
        ctx.close()


if __name__ == "__main__":
    main()
