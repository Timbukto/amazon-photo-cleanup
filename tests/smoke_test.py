"""Synthetic smoke test: scan -> classify -> export -> HTTP endpoints.

Run: python tests/smoke_test.py    (from project root)
Uses only generated sample data in a temp dir. No real photos touched.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core, server  # noqa: E402
from make_sample_data import main as generate_samples  # noqa: E402


_ACTIVE_CONN = None


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        if _ACTIVE_CONN is not None:
            try:
                _ACTIVE_CONN.close()  # let TemporaryDirectory clean up on Windows
            except Exception:
                pass
        raise AssertionError(msg)


def rows_by_path(conn, frag):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM assets WHERE path LIKE ?", (f"%{frag}%",))]


def main():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sample = td / "sample-data"
        generate_samples(sample)
        db = td / "test.sqlite3"
        conn = core.connect(db)
        globals()["_ACTIVE_CONN"] = conn
        res = core.scan_folder(conn, sample, ocr_mode="off")
        stats = core.get_stats(conn)
        print("scan:", res)
        print("stats:", json.dumps(stats["by_band"]))
        check(stats["total"] >= 12, "indexed sample assets")

        def one(frag):
            rs = rows_by_path(conn, frag)
            check(len(rs) == 1, f"exactly one asset matching {frag} (got {len(rs)})")
            return rs[0]

        discord = one("21.14.00.png")
        check(discord["band"] == "likely_junk", "discord screenshot -> likely_junk")

        gaming = one("22.01.00.png")
        check(gaming["band"] == "likely_junk", "gaming screenshot -> likely_junk")

        unknown = one("09.00.00.png")
        check(unknown["band"] == "uncertain", "unknown screenshot (no OCR) -> uncertain, not junk")

        exact_copy = one("discord_copy_exact.png")
        check(exact_copy["band"] == "likely_junk", "exact duplicate copy -> likely_junk")

        small_copy = one("discord_copy_small.png")
        check(small_copy["band"] == "likely_junk", "resized duplicate -> likely_junk")

        today = datetime.now()
        old_bal_date = (today - timedelta(days=400)).strftime("%Y-%m-%d")
        new_bal_date = (today - timedelta(days=10)).strftime("%Y-%m-%d")
        old_bal = [r for r in rows_by_path(conn, "finance") if (r["capture_time"] or "").startswith(old_bal_date)]
        new_bal = [r for r in rows_by_path(conn, "finance") if (r["capture_time"] or "").startswith(new_bal_date)]
        check(len(old_bal) == 1 and old_bal[0]["band"] == "likely_junk"
              and "finance_ephemeral_superseded" in json.loads(old_bal[0]["tags"]),
              "old superseded balance snapshot -> likely_junk (finance band)")
        check(len(new_bal) == 1 and new_bal[0]["band"] == "protected" and new_bal[0]["is_newest_finance"] == 1,
              "newest balance snapshot -> protected")

        receipt = [r for r in rows_by_path(conn, "finance") if "receipt" in (r["ocr_text"] or "").lower()]
        check(len(receipt) == 1 and receipt[0]["band"] == "protected", "old receipt -> protected at any age")

        news = [r for r in rows_by_path(conn, "finance") if "stock market news" in (r["ocr_text"] or "").lower()]
        check(len(news) == 1 and news[0]["band"] == "likely_junk", "market news -> likely_junk")

        burst = rows_by_path(conn, "burst")
        check(len(burst) == 4, "burst set indexed (4 frames)")
        canonical = [r for r in burst if r["is_canonical"] == 1]
        check(len(canonical) == 1, "burst cluster has exactly one canonical")
        check(canonical[0]["band"] != "likely_junk", "burst canonical is not junk")
        blurry_frames = [r for r in burst if r["id"] != canonical[0]["id"]]
        check(any(r["band"] == "likely_junk" for r in blurry_frames),
              "at least one superseded burst frame -> likely_junk")
        check(all(r["band"] != "likely_junk" or "burst_superseded" in json.loads(r["tags"]) or "duplicate" in str(r["tags"])
                  for r in blurry_frames),
              "burst junk frames carry burst/duplicate reasons")

        photos = rows_by_path(conn, "photos")
        check(len(photos) == 2, "unique photos indexed")
        blurry_unique = min(photos, key=lambda r: r["blur_score"] or 1e9)
        check(blurry_unique["band"] == "uncertain" and "blurry_soft_focus" in json.loads(blurry_unique["tags"]),
              "unique blurry photo -> uncertain (review only)")

        # Export gate: only decision=junk rows leave the building
        with conn:
            conn.execute("UPDATE assets SET decision='junk' WHERE id=?", (discord["id"],))
        summary = core.export_manifests(conn, td / "exports")
        check(summary["purge_candidates"] == 1, "export contains only confirmed junk (1)")
        check((td / "exports" / "amazon_trash_manifest.csv").exists(), "amazon manifest written")
        check((td / "exports" / "phone_cleanup_instructions.csv").exists(), "phone instructions written")

        # HTTP smoke
        server.configure(db)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=10) as r:
                st = json.loads(r.read().decode())
            check(st["total"] >= 12, "HTTP /api/stats responds")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/assets?band=likely_junk&limit=5", timeout=10) as r:
                arr = json.loads(r.read().decode())
            check(all(a["band"] == "likely_junk" for a in arr) and len(arr) >= 1,
                  "HTTP /api/assets?band=likely_junk filters")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/thumb?id={discord['id']}&size=200", timeout=10) as r:
                thumb = r.read()
            check(thumb[:2] == b"\xff\xd8", "HTTP /thumb returns JPEG")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/decision",
                data=json.dumps({"ids": [discord["id"]], "decision": "pending"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                check(json.loads(r.read().decode())["updated"] == 1, "HTTP decision reset works (reversible)")
        finally:
            httpd.shutdown()
            httpd.server_close()

        conn.close()
    print("\nALL SMOKE TESTS PASSED")


if __name__ == "__main__":
    main()
