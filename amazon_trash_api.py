"""Move Amazon Photos items to Trash BY API, addressed by Amazon asset id.

Derived from the web app's own service code (clouddrive-flux-adapters
bundle, `WithTrash` in the owner's signed-in session):

    trash:   PATCH {driveServiceEndpoint}trash
             {recurse:"true", op:"add",    conflictResolution:"RENAME", value:[assetIds]}
    restore: PATCH {driveServiceEndpoint}trash
             {op:"remove", conflictResolution:"RENAME", value:[assetIds]}
    verify:  POST  /drive/v1/bulk/nodes/fetch {nodeIds:[...], asset:"ALL"}

`permanentlyDelete` (POST /drive/v1/bulk/nodes/purge) exists in that
bundle and is NEVER called here: Trash (90-day recoverable) only.

Safety rules:
- Default is DRY RUN: verifies each manifest item by API, changes nothing.
- --execute is required for any PATCH (trash or, with --restore, restore).
- Every item is re-verified BY AMAZON ID immediately before its PATCH:
  id, filename, and (with --db) size/md5/width/height vs the catalogue,
  plus expected status (AVAILABLE -> trash, TRASH -> restore).
- Any mismatch, or HTTP 401/429, stops the run. Nothing is guessed by
  filename: the manifest's amazon_id is the only address ever used.
- Rows with band=protected are refused before the browser even opens,
  EXCEPT a per-item reviewed override: --allow-protected-id <DB id>
  (repeatable) permits that exact id only if its tags prove EPHEMERAL
  (finance_ephemeral* / clip_finance_snapshot|fresh|aging|stale) with no
  durable/ambiguous markers. Durable/ambiguous protected items are
  refused even with the override - delete those manually in Amazon.
- With --db, each row must also exist in the DB with the same primary
  key `id`, filename, decision='junk', and band != 'protected'.
- Per-item results append to data/purge_logs/*.jsonl (no headers/cookies).
- With --db, every API-verified status (pre, and post when executed) is
  written back to assets.cloud_status/cloud_updated_at, matched by DB
  primary key + external_id - so the review UI shows trashed items as
  done instead of still "marked for trash".

Usage:
    python amazon_trash_api.py --manifest exports/amazon_trash_manifest.csv --db data/cleanup.sqlite3
    python amazon_trash_api.py --manifest <confirmed.csv> --db data/cleanup.sqlite3 --execute
    python amazon_trash_api.py --manifest <.csv> --restore            (dry-run restore check)
    python amazon_trash_api.py --manifest <.csv> --restore --execute  (actually restore)
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "data" / "amazon-profile"
LOG_DIR = ROOT / "data" / "purge_logs"
PHOTOS_URL = "https://www.amazon.com/photos"
TRASH_URL = "https://www.amazon.com/drive/v1/trash"
FETCH_URL = "https://www.amazon.com/drive/v1/bulk/nodes/fetch"

ITEM_JS = """async (cfg) => {
  const cookies = {};
  for (const p of document.cookie.split(";")) {
    const i = p.indexOf("=");
    if (i > 0) cookies[p.slice(0, i).trim()] = p.slice(i + 1).trim();
  }
  const H = {
    "x-amz-clouddrive-appid": "YW16bjEuYXBwbGljYXRpb24uMjllMmU2YjgxZDE3NDhjYWIxZjM4MDQwZGZmMjJkYmY",
    "x-amzn-sessionid": cookies["session-id"] || "",
    "Content-Type": "application/json"
  };
  const slim = (d) => d ? {id: d.id, name: d.name || "", kind: d.kind || "", status: d.status || "",
    size: d.contentProperties && d.contentProperties.size ? Number(d.contentProperties.size) : null,
    md5: (d.contentProperties || {}).md5 || "",
    w: (d.contentProperties || {}).image ?.width || null,
    h: (d.contentProperties || {}).image ?.height || null} : null;
  const bulkFetch = async () => {
    const body = {nodeIds: [cfg.target], asset: "ALL", resourceVersion: "V2", ContentType: "JSON"};
    const r = await fetch(cfg.fetch_url, {method: "POST", credentials: "include",
                                           headers: H, body: JSON.stringify(body)});
    const j = await r.json().catch(() => null);
    return {http: r.status, nodes: ((j && j.nodes) || []).map(slim),
            errorMap: j ? j.errorMap || null : null};
  };
  const expected_status = cfg.mode === "restore" ? "TRASH" : "AVAILABLE";
  const done_status = cfg.mode === "restore" ? "AVAILABLE" : "TRASH";
  const out = {pre: await bulkFetch()};
  const n = out.pre.nodes && out.pre.nodes[0];
  const fields_ok = !!n && n.id === cfg.target && n.name === cfg.expected_name &&
    (cfg.expected_size == null || n.size === cfg.expected_size) &&
    (!cfg.expected_md5 || n.md5 === cfg.expected_md5) &&
    (cfg.expected_w == null || n.w === cfg.expected_w) &&
    (cfg.expected_h == null || n.h === cfg.expected_h);
  const already_done = !!(out.pre.http === 200 && fields_ok && n.kind === "FILE" && n.status === done_status);
  out.pre_ok = !!(out.pre.http === 200 && fields_ok && n.kind === "FILE" && (n.status === expected_status || already_done));
  out.stop = (out.pre.http === 401 || out.pre.http === 429);
  if (!out.pre_ok) { out.action = cfg.execute ? "aborted_preverify" : "dry_run_mismatch"; return out; }
  if (already_done) { out.action = cfg.mode === "restore" ? "already_available" : "already_trashed"; return out; }
  if (!cfg.execute) { out.action = cfg.mode === "restore" ? "dry_run_verified_trash" : "dry_run_verified_available"; return out; }

  const body = cfg.mode === "restore"
    ? {op: "remove", conflictResolution: "RENAME", value: [cfg.target],
       resourceVersion: "V2", ContentType: "JSON"}
    : {recurse: "true", op: "add", conflictResolution: "RENAME", value: [cfg.target],
       resourceVersion: "V2", ContentType: "JSON"};
  const r = await fetch(cfg.trash_url, {method: "PATCH", credentials: "include",
                                        headers: H, body: JSON.stringify(body)});
  const text = await r.text().catch(() => "");
  let parsed = null; try { parsed = JSON.parse(text); } catch (e) {}
  out.patch = {method: "PATCH", path: "/drive/v1/trash", http: r.status,
               body_slim: parsed ? JSON.stringify(parsed).slice(0, 800) : text.slice(0, 800)};
  out.stop = (r.status === 401 || r.status === 429);
  out.post = await bulkFetch();
  const p = out.post.nodes && out.post.nodes[0];
  out.post_ok = !!(out.post.http === 200 && p && p.id === cfg.target && p.status === done_status);
  out.action = out.post_ok ? (cfg.mode === "restore" ? "restored" : "trashed") : "patch_unverified";
  return out;
}"""


EPHEMERAL_MARKERS = {
    "finance_ephemeral", "finance_ephemeral_fresh", "finance_ephemeral_aging",
    "finance_ephemeral_stale", "finance_ephemeral_superseded",
    "clip_finance_snapshot", "clip_finance_fresh", "clip_finance_aging",
    "clip_finance_stale",
}
DURABLE_MARKERS = {
    "finance_durable", "clip_finance_record", "finance_ambiguous", "protected",
}


def _tag_set(raw) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except Exception:
                items = []
        else:
            items = text.replace(";", ",").split(",")
    return {str(t).strip() for t in items if str(t).strip()}


def qualifies_ephemeral_override(tags: set[str]) -> bool:
    """Reviewed-override eligibility: ephemeral proof, zero durable signals."""
    return bool(tags & EPHEMERAL_MARKERS) and not (tags & DURABLE_MARKERS)


def ensure_cloud_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    for col in ("cloud_status", "cloud_updated_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} TEXT DEFAULT ''")
    conn.commit()


def record_cloud_status(conn, db_id_raw, amazon_id: str, status) -> bool:
    """Write an API-verified status back, matched by PK + external_id."""
    if conn is None or not status:
        return False
    try:
        db_id = int(str(db_id_raw).strip())
    except (TypeError, ValueError):
        return False
    row = conn.execute(
        "SELECT external_id FROM assets WHERE id=?", (db_id,)).fetchone()
    if row is None or (row[0] or "") != amazon_id:
        return False
    with conn:
        conn.execute(
            "UPDATE assets SET cloud_status=?, "
            "cloud_updated_at=datetime('now') WHERE id=? AND external_id=?",
            (str(status), db_id, amazon_id))
    return True


def load_manifest(path: Path, allow_protected_ids: set[int] | None = None) -> list[dict]:
    allow_protected_ids = allow_protected_ids or set()
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    problems = []
    seen_ids, seen_db_ids = set(), set()
    for i, r in enumerate(rows, 1):
        aid = (r.get("amazon_id") or "").strip()
        name = (r.get("filename") or "").strip()
        dbid = (r.get("id") or "").strip()
        if not aid:
            problems.append(f"row {i}: empty amazon_id")
        if not name:
            problems.append(f"row {i}: empty filename")
        if aid and aid in seen_ids:
            problems.append(f"row {i}: duplicate amazon_id {aid}")
        if dbid and dbid in seen_db_ids:
            problems.append(f"row {i}: duplicate DB id {dbid}")
        seen_ids.add(aid); seen_db_ids.add(dbid)
        # NOTE: duplicate filenames are allowed - this tool addresses items
        # by Amazon id only (verified per-row vs DB), never by filename.
        if (r.get("band") or "").strip().lower() == "protected":
            try:
                db_id = int(str(r.get("id", "")).strip())
            except ValueError:
                db_id = None
            if db_id is None or db_id not in allow_protected_ids:
                problems.append(
                    f"row {i} (id={r.get('id')}): band=protected - REFUSED "
                    "(no --allow-protected-id for this DB id)")
            elif not qualifies_ephemeral_override(_tag_set(r.get("tags"))):
                problems.append(
                    f"row {i} (id={r.get('id')}): band=protected with durable/ambiguous "
                    "or non-ephemeral tags - REFUSED even with override")
    if problems:
        raise ValueError("manifest validation failed:\n  " + "\n  ".join(problems))
    return rows


def load_db_expected(db_path: Path, rows: list[dict],
                     allow_protected_ids: set[int] | None = None) -> dict[str, dict]:
    allow_protected_ids = allow_protected_ids or set()
    """amazon_id -> expected fields from catalogue, with full cross-checks."""
    conn = sqlite3.connect(db_path); conn.row_factory = sqlite3.Row
    out = {}
    for r in rows:
        aid = r["amazon_id"].strip()
        row = conn.execute("SELECT * FROM assets WHERE external_id=?", (aid,)).fetchone()
        if row is None:
            raise ValueError(f"amazon_id {aid} not in DB - REFUSED")
        if str(row["id"]) != str(r.get("id", "")).strip():
            raise ValueError(
                f"amazon_id {aid}: manifest id={r.get('id')} != DB primary key id={row['id']} - REFUSED")
        if row["filename"] != r["filename"].strip():
            raise ValueError(f"amazon_id {aid}: manifest filename != DB filename - REFUSED")
        if row["is_canonical"] and row["band"] != "likely_junk":
            # A likely_junk canonical is the best copy of junk content
            # (e.g. duplicate gaming screenshots) - trashable with its
            # copies. Keep/uncertain/protected canonicals are keepers.
            raise ValueError(
                f"amazon_id {aid} (DB id {row['id']}): cluster canonical keeper "
                f"(band={row['band']}) - REFUSED")
        if row["decision"] != "junk":
            raise ValueError(f"amazon_id {aid} (DB id {row['id']}): decision != junk - REFUSED")
        protected_override = False
        if row["band"] == "protected":
            if row["id"] not in allow_protected_ids:
                raise ValueError(
                    f"amazon_id {aid} (DB id {row['id']}): DB band=protected - REFUSED "
                    "(no --allow-protected-id for this DB id)")
            if not qualifies_ephemeral_override(_tag_set(row["tags"])):
                raise ValueError(
                    f"amazon_id {aid} (DB id {row['id']}): DB protected without ephemeral "
                    "proof - REFUSED even with override")
            protected_override = True
        out[aid] = {"name": row["filename"], "size": row["file_size"], "md5": row["md5"] or "",
                    "w": row["width"], "h": row["height"],
                    "protected_override": protected_override}
    conn.close()
    return out


def main():
    ap = argparse.ArgumentParser(description="Amazon Photos trash/restore BY API (asset id), dry-run default")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--db", default=None, help="catalogue DB for cross-check (recommended)")
    ap.add_argument("--execute", action="store_true", help="actually PATCH (default: dry run)")
    ap.add_argument("--restore", action="store_true", help="restore mode (op:remove); combine with --execute to apply")
    ap.add_argument("--allow-protected-id", action="append", type=int, default=[], metavar="DB_ID",
                    help="reviewed per-item override for ONE protected DB id (ephemeral tags only; repeatable)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between items")
    args = ap.parse_args()

    if args.execute and not args.db:
        raise SystemExit("ABORT (no browser opened): --execute requires --db "
                         "(catalogue cross-check of id/filename/decision/canonical/tags)")
    allow_protected = set(args.allow_protected_id)
    try:
        rows = load_manifest(Path(args.manifest), allow_protected)
    except (OSError, ValueError) as e:
        raise SystemExit(f"ABORT (no browser opened): {e}")
    if args.limit:
        rows = rows[: args.limit]
    expected_by_id: dict[str, dict] = {}
    if args.db:
        try:
            expected_by_id = load_db_expected(Path(args.db), rows, allow_protected)
        except (OSError, sqlite3.Error, ValueError) as e:
            raise SystemExit(f"ABORT (no browser opened): {e}")
    if not rows:
        raise SystemExit("manifest has no items - nothing to do")

    mode = "restore" if args.restore else "trash"
    print(f"{len(rows)} manifest item(s). Mode: {mode.upper()} "
          f"{'EXECUTE' if args.execute else 'DRY RUN (verify only)'}")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("playwright not installed (session uses installed Edge, channel=msedge)")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOG_DIR / f"api_{mode}_{'execute' if args.execute else 'dryrun'}_{stamp}.jsonl"
    counts = {"trashed": 0, "restored": 0, "dry_run_verified_available": 0,
              "dry_run_verified_trash": 0, "already_trashed": 0,
              "already_available": 0, "mismatch": 0, "failed": 0}

    stop_reason = None
    db_conn = sqlite3.connect(args.db) if args.db else None
    if db_conn is not None:
        ensure_cloud_columns(db_conn)
    with sync_playwright() as pw, open(log_path, "w", encoding="utf-8") as log:
        ctx = pw.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=False,
            viewport={"width": 1400, "height": 950})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(PHOTOS_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3500)
        for i, r in enumerate(rows, 1):
            aid = r["amazon_id"].strip()
            exp = expected_by_id.get(aid, {})
            res = None
            if db_conn is not None:
                try:
                    _dbid = int(str(r.get("id", "")).strip())
                except ValueError:
                    _dbid = None
                _row = db_conn.execute(
                    "SELECT decision, band, is_canonical, external_id FROM assets WHERE id=?",
                    (_dbid,)).fetchone() if _dbid else None
                _ok = bool(_row and _row[3] == aid and _row[0] == "junk"
                           and (not _row[2] or _row[1] == "likely_junk")
                           and (_row[1] != "protected" or exp.get("protected_override")))
                if not _ok:
                    res = {"action": "aborted_db_recheck", "pre_ok": False, "stop": True,
                           "pre": {"http": 0, "nodes": []}}
            if res is None:
                res = page.evaluate(ITEM_JS, {
                "target": aid, "mode": mode, "execute": bool(args.execute),
                "trash_url": TRASH_URL, "fetch_url": FETCH_URL,
                "expected_name": r["filename"].strip(),
                "expected_size": exp.get("size"), "expected_md5": exp.get("md5", ""),
                "expected_w": exp.get("w"), "expected_h": exp.get("h")})
            observed_status, record_failed = None, False
            for src in (res.get("post"), res.get("pre")):
                nodes = (src or {}).get("nodes") or []
                if nodes and nodes[0].get("id") == aid and nodes[0].get("status"):
                    observed_status = nodes[0]["status"]
                    break
            cloud_recorded = None
            if db_conn is not None and observed_status:
                cloud_recorded = record_cloud_status(
                    db_conn, r.get("id", ""), aid, observed_status)
                record_failed = not cloud_recorded
            entry = {"i": i, "db_id": r.get("id", ""), "amazon_id": aid,
                     "cloud_status_recorded": cloud_recorded,
                     "filename": r["filename"].strip(), "mode": mode,
                     "protected_override": bool(exp.get("protected_override")),
                     "execute": bool(args.execute), "at": datetime.now().isoformat(),
                     "action": res.get("action"), "pre_ok": res.get("pre_ok"),
                     "pre": res.get("pre"), "patch": res.get("patch"),
                     "post": res.get("post"), "post_ok": res.get("post_ok")}
            log.write(json.dumps(entry) + "\n"); log.flush()
            action = res.get("action") or "failed"
            if action in counts:
                counts[action] += 1
            elif action in ("aborted_preverify", "dry_run_mismatch", "aborted_db_recheck"):
                counts["mismatch"] += 1
            else:
                counts["failed"] += 1
            print(f"[{i}/{len(rows)}] {r.get('id','?')} {aid} {r['filename'].strip()} -> {action}"
                  + (f" patch_http={res['patch']['http']}" if res.get("patch") else ""), flush=True)
            if res.get("stop") or not res.get("pre_ok") or action == "patch_unverified" or record_failed:
                stop_reason = (f"stopped at item {i} ({aid}): action={action} "
                               f"pre_http={(res.get('pre') or {}).get('http')}")
                break
            if i < len(rows):
                time.sleep(max(0.0, args.delay))
        ctx.close()
    if db_conn is not None:
        db_conn.close()
    print(f"Done. counts={counts} log={log_path}")
    if stop_reason:
        print(f"STOPPED: {stop_reason}")
        raise SystemExit(3)


if __name__ == "__main__":
    main()
