"""CLI: scan / import-catalogue / classify / stats / export / serve."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import core, server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "data" / "cleanup.sqlite3"


def main(argv=None):
    p = argparse.ArgumentParser(prog="photo-cleanup", description="Amazon Photos cleanup (downstream of full-library Auto-Save)")
    p.add_argument("--db", default=str(DEFAULT_DB), help="SQLite database path")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="Index a local folder (Amazon web bulk-download export or preview cache)")
    s.add_argument("folder")
    s.add_argument("--ocr", choices=["auto", "off", "tesseract"], default="auto")

    ic = sub.add_parser("import-catalogue", help="Import CSV/JSON catalogue (e.g. from amazon_probe.py)")
    ic.add_argument("catalogue")
    ic.add_argument("--preview-dir", default=None, help="Folder with preview/original files named like the catalogue filenames")

    sub.add_parser("classify", help="Re-run classification policy on indexed assets")
    oc = sub.add_parser("ocr-previews", help="OCR/phash/blur cached previews (data/previews) then reclassify")
    oc.add_argument("--limit", type=int, default=0)
    cl = sub.add_parser("clip-previews", help="CLIP-classify cached previews (band filter, resumable) then reclassify")
    cl.add_argument("--limit", type=int, default=0)
    cl.add_argument("--band", default="uncertain")
    sub.add_parser("stats", help="Print band/tag counts")

    ex = sub.add_parser("export", help="Write purge manifests for decision=junk items")
    ex.add_argument("--outdir", default=str(PROJECT_ROOT / "exports"))

    sv = sub.add_parser("serve", help="Start localhost review UI")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="127.0.0.1")

    args = p.parse_args(argv)
    conn = core.connect(args.db)

    if args.cmd == "scan":
        print(f"Scanning {args.folder} (ocr={args.ocr}) ...")
        res = core.scan_folder(conn, args.folder, args.ocr)
        print(json.dumps(res, indent=2))
    elif args.cmd == "import-catalogue":
        print(f"Importing {args.catalogue} ...")
        res = core.import_catalogue(conn, args.catalogue, args.preview_dir)
        print(json.dumps(res, indent=2))
    elif args.cmd == "classify":
        print(json.dumps(core.classify_all(conn), indent=2))
    elif args.cmd == "ocr-previews":
        print(json.dumps(core.ocr_preview_pass(conn, args.limit), indent=2))
    elif args.cmd == "clip-previews":
        from . import clip_classify
        print(json.dumps(clip_classify.clip_preview_pass(conn, args.limit, args.band, core=core), indent=2))
    elif args.cmd == "stats":
        print(json.dumps(core.get_stats(conn), indent=2))
    elif args.cmd == "export":
        summary = core.export_manifests(conn, args.outdir)
        print(f"Wrote manifests to {args.outdir}: {summary['purge_candidates']} purge candidate(s)")
    elif args.cmd == "serve":
        conn.close()
        server.main(args.port, args.db, args.host)
        return
    conn.close()


if __name__ == "__main__":
    main()
