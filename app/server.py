"""Localhost review UI (stdlib HTTP server, binds 127.0.0.1 only).

Design: "teal-on-paper" palette, Instrument Sans + DM Mono pairing,
pill buttons, soft radius, cursor-spotlight card moment, topglow ground.
"""
from __future__ import annotations

import ast
import csv
import io
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import core

DB_PATH: Path | None = None
PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TRASH_LOCK = threading.Lock()
EPHEMERAL_MARKERS = {
    "finance_ephemeral", "finance_ephemeral_fresh", "finance_ephemeral_aging",
    "finance_ephemeral_stale", "finance_ephemeral_superseded",
    "clip_finance_snapshot", "clip_finance_fresh", "clip_finance_aging",
    "clip_finance_stale",
}
DURABLE_MARKERS = {"finance_durable", "clip_finance_record", "finance_ambiguous", "protected"}


def configure(db_path):
    global DB_PATH
    DB_PATH = Path(db_path)


PAGE = Path(__file__).with_name("page.html").read_text(encoding="utf-8")


def _placeholder(name: str) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (320, 240), (35, 40, 48))
    d = ImageDraw.Draw(img)
    d.text((12, 12), "No preview fetched yet", fill=(220, 228, 238))
    d.text((12, 32), (name or "")[:44], fill=(150, 162, 178))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _thumb(asset_path: str | None, size: int, filename: str) -> bytes:
    if not asset_path or not Path(asset_path).exists():
        return _placeholder(filename)
    try:
        from PIL import Image

        with Image.open(asset_path) as img:
            img = img.convert("RGB")
            img.thumbnail((size, size))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=82)
            return buf.getvalue()
    except Exception:
        return _placeholder(filename)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quieter
        pass

    # --- helpers ---------------------------------------------------------
    def _send(self, code, body: bytes, ctype="application/json", filename=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _body_json(self):
        ln = int(self.headers.get("Content-Length") or 0)
        if not ln:
            return {}
        return json.loads(self.rfile.read(ln).decode("utf-8"))

    @contextmanager
    def _conn(self):
        # sqlite3's own `with` commits but does NOT close; on Windows a
        # leaked handle locks the DB file. Always close deterministically.
        conn = core.connect(DB_PATH)
        try:
            yield conn
        finally:
            conn.close()

    # --- routes ----------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path
        try:
            if path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/share.jpg":
                with self._conn() as c:
                    row = c.execute(
                        "SELECT path, filename FROM assets WHERE path IS NOT NULL ORDER BY capture_time DESC LIMIT 1"
                    ).fetchone()
                if row:
                    self._send(200, _thumb(row["path"], 1200, row["filename"]), "image/jpeg")
                else:
                    self._send(200, _placeholder("Amazon Photos Cleanup"), "image/jpeg")
            elif path == "/api/stats":
                with self._conn() as c:
                    self._json(core.get_stats(c))
            elif path == "/api/assets":
                limit = min(int(qs.get("limit", ["120"])[0]), 500)
                offset = int(qs.get("offset", ["0"])[0])
                where, params = [], []
                qv = qs["q"][0].strip() if qs.get("q") else ""
                # Exact-id jumps (DB number or Amazon id) ignore the band pill
                id_jump = qv.isdigit() or bool(re.fullmatch(r"[A-Za-z0-9_-]{20,}", qv))
                if qs.get("band") and not id_jump:
                    where.append("band=?"); params.append(qs["band"][0])
                if qs.get("decision"):
                    where.append("decision=?"); params.append(qs["decision"][0])
                if qs.get("tag"):
                    where.append("tags LIKE ?"); params.append(f'%{qs["tag"][0]}%')
                if qs.get("cluster_id"):
                    where.append("cluster_id=?"); params.append(qs["cluster_id"][0])
                if qs.get("q"):
                    qv = qs["q"][0].strip()
                    if qv.isdigit():
                        # pure number = exact DB primary key jump (e.g. "30")
                        where.append("(id=? OR external_id=?)")
                        params += [int(qv), qv]
                    else:
                        where.append("(external_id=? OR filename LIKE ? OR ocr_text LIKE ?)")
                        params += [qv, f'%{qv}%', f'%{qv}%']
                sql = "SELECT * FROM assets" + (f" WHERE {' AND '.join(where)}" if where else "") \
                      + " ORDER BY capture_time DESC, filename LIMIT ? OFFSET ?"
                with self._conn() as c:
                    rows = [dict(r) for r in c.execute(sql, params + [limit, offset])]
                for r in rows:
                    r["tags"] = json.loads(r["tags"] or "[]")
                    r["reasons"] = json.loads(r["reasons"] or "[]")
                self._json(rows)
            elif path == "/api/asset":
                aid = int(qs.get("id", ["0"])[0])
                with self._conn() as c:
                    row = c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
                if not row:
                    self._json({"error": "not found"}, 404); return
                d = dict(row)
                d["tags"] = json.loads(d["tags"] or "[]")
                d["reasons"] = json.loads(d["reasons"] or "[]")
                self._json(d)
            elif path == "/api/clusters":
                with self._conn() as c:
                    grows = c.execute(
                        "SELECT cluster_id, cluster_kind FROM assets WHERE cluster_id!='' "
                        "GROUP BY cluster_id ORDER BY MIN(capture_time) DESC LIMIT 80").fetchall()
                    out = []
                    for g in grows:
                        members = [dict(r) for r in c.execute(
                            "SELECT id, filename, capture_time, band, decision, blur_score, is_canonical, cloud_status "
                            "FROM assets WHERE cluster_id=? ORDER BY cluster_rank", (g["cluster_id"],))]
                        out.append({"id": g["cluster_id"], "kind": g["cluster_kind"], "members": members})
                    fgroups = c.execute(
                        "SELECT finance_group FROM assets WHERE finance_group!='' GROUP BY finance_group").fetchall()
                    for fg in fgroups:
                        members = [dict(r) for r in c.execute(
                            "SELECT id, filename, capture_time, band, decision, blur_score, is_newest_finance AS is_canonical, cloud_status "
                            "FROM assets WHERE finance_group=? ORDER BY capture_time", (fg["finance_group"],))]
                        if len(members) > 1:
                            out.append({"id": f"finance:{fg['finance_group']}", "kind": "finance_ephemeral", "members": members})
                self._json(out)
            elif path == "/thumb":
                aid = int(qs.get("id", ["0"])[0])
                size = min(int(qs.get("size", ["320"])[0]), 1200)
                with self._conn() as c:
                    row = c.execute(
                        "SELECT path, filename, external_id FROM assets WHERE id=?", (aid,)).fetchone()
                if not row:
                    self._send(404, b"", "text/plain"); return
                path = row["path"]
                if not path or not Path(path).exists():
                    cand = core.preview_path_for(row["external_id"]) if row["external_id"] else None
                    if cand is not None and cand.exists():
                        path = str(cand)
                self._send(200, _thumb(path, size, row["filename"]), "image/jpeg")
            elif path == "/api/export.csv":
                kind = qs.get("kind", ["amazon"])[0]
                import tempfile

                with self._conn() as c, tempfile.TemporaryDirectory() as td:
                    core.export_manifests(c, td)
                    name = "amazon_trash_manifest.csv" if kind == "amazon" else "phone_cleanup_instructions.csv"
                    data = (Path(td) / name).read_bytes()
                self._send(200, data, "text/csv", filename=name)
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:  # keep server alive, surface message to UI
            self._json({"error": str(e)}, 500)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _same_origin(self):
        origin = self.headers.get("Origin", "")
        return not origin or urlparse(origin).netloc == self.headers.get("Host", "")

    def _make_backup(self):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = PROJECT_ROOT / "data" / f"cleanup_backup_{stamp}_pre_ui_trash_execute.sqlite3"
        src = sqlite3.connect(DB_PATH); dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
        return str(path)

    @staticmethod
    def _ephemeral_ok(tags_raw):
        try:
            tags = json.loads(tags_raw or "[]") if isinstance(tags_raw, str) else list(tags_raw or [])
        except Exception:
            tags = []
        s = {str(t) for t in tags}
        return bool(s & EPHEMERAL_MARKERS) and not (s & DURABLE_MARKERS)

    def _trash_marked(self, body):
        """Dry-run or execute API-trash for all marked (decision=junk,
        cloud not already TRASH) items via amazon_trash_api.py.
        Protected-band candidates refuse the whole run (handle those
        individually with the CLI reviewed override)."""
        if not self._same_origin():
            self._json({"error": "cross-origin trash requests refused"}, 403)
            return
        if not _TRASH_LOCK.acquire(blocking=False):
            self._json({"error": "a trash run is already in progress"}, 409)
            return
        try:
            execute = bool(body.get("execute"))
            with self._conn() as c:
                rows = c.execute(
                    "SELECT * FROM assets WHERE decision='junk' "
                    "AND COALESCE(cloud_status,'') != 'TRASH' "
                    "ORDER BY capture_time, filename").fetchall()
                already = c.execute(
                    "SELECT COUNT(*) FROM assets WHERE decision='junk' "
                    "AND cloud_status='TRASH'").fetchone()[0]
                protected_ids = [r["id"] for r in rows if r["band"] == "protected"]
                rows = [r for r in rows if r["band"] != "protected"]
                canonical_excluded_ids = [r["id"] for r in rows
                                          if r["is_canonical"] and r["band"] != "likely_junk"]
                rows = [r for r in rows
                        if not (r["is_canonical"] and r["band"] != "likely_junk")]
                try:
                    _limit = int(body.get("limit") or 0)
                except (TypeError, ValueError):
                    _limit = 0
                if _limit > 0:
                    rows = rows[:_limit]
                if not rows:
                    self._json({"ok": True, "execute": execute, "candidates": 0,
                                "already_trashed": already,
                                "protected_excluded_ids": protected_ids,
                                "canonical_excluded_ids": canonical_excluded_ids, "counts": {},
                                "output_tail": "No non-protected marked items awaiting trash."})
                    return
                backup_path = ""
                if execute:
                    try:
                        backup_path = self._make_backup()
                    except Exception as e:
                        self._json({"error": f"DB backup before execute failed: {e}",
                                    "candidates": len(rows)}, 500)
                        return
                with tempfile.TemporaryDirectory() as td:
                    manifest = Path(td) / "amazon_trash_manifest.csv"
                    with open(manifest, "w", newline="", encoding="utf-8") as f:
                        w = csv.writer(f)
                        w.writerow(["id", "amazon_id", "filename", "capture_time", "band", "tags", "reasons", "path"])
                        for row in rows:
                            w.writerow([row["id"], row["external_id"] or "", row["filename"],
                                        row["capture_time"] or "", row["band"],
                                        ";".join(json.loads(row["tags"] or "[]")),
                                        "; ".join(json.loads(row["reasons"] or "[]")),
                                        row["path"] or ""])
                    manifest = Path(td) / "amazon_trash_manifest.csv"
                    cmd = [sys.executable, "-u", str(PROJECT_ROOT / "amazon_trash_api.py"),
                           "--manifest", str(manifest), "--db", str(DB_PATH)]
                    if execute:
                        cmd.append("--execute")
                    try:
                        proc = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True,
                                              text=True, timeout=900)
                        out, code = proc.stdout or "", proc.returncode
                        err_tail = (proc.stderr or "")[-1000:]
                    except subprocess.TimeoutExpired as e:
                        self._json({"error": "trash run timed out after 900s",
                                    "candidates": len(rows),
                                    "output_tail": (e.stdout or "")[-2000:] if isinstance(e.stdout, str) else ""}, 504)
                        return
            counts = {}
            m = re.search(r"counts=(\{.*?\}) log=", out, re.S)
            if m:
                try:
                    counts = ast.literal_eval(m.group(1))
                except Exception:
                    counts = {}
            logs = re.findall(r"log=([^\r\n]+)", out)
            result = {"ok": code == 0, "execute": execute, "candidates": len(rows),
                      "already_trashed": already, "protected_excluded_ids": protected_ids, "canonical_excluded_ids": canonical_excluded_ids, "returncode": code, "counts": counts,
                      "backup": backup_path,
                      "log": logs[-1].strip() if logs else "",
                      "output_tail": (out[-2000:] + ("\nSTDERR: " + err_tail if err_tail else ""))}
            self._json(result, 200 if code == 0 else 502)
        finally:
            _TRASH_LOCK.release()

    def _trash_one(self, body):
        """Trash ONE reviewed, marked photo by API via amazon_trash_api.py.
        Protected: only ephemeral-tagged items with an explicit override
        flag; durable/legal/ambiguous stay refused (manual Amazon only)."""
        if not self._same_origin():
            self._json({"error": "cross-origin trash requests refused"}, 403)
            return
        if not _TRASH_LOCK.acquire(blocking=False):
            self._json({"error": "a trash run is already in progress"}, 409)
            return
        try:
            try:
                db_id = int(body.get("id"))
            except (TypeError, ValueError):
                self._json({"error": "bad id"}, 400)
                return
            execute = bool(body.get("execute"))
            override = bool(body.get("allow_protected_override"))
            backup_path = ""
            with self._conn() as c:
                row = c.execute("SELECT * FROM assets WHERE id=?", (db_id,)).fetchone()
                if row is None:
                    self._json({"error": "not found"}, 404)
                    return
                if (row["cloud_status"] or "") == "TRASH":
                    self._json({"ok": True, "execute": execute, "candidates": 1,
                                "already_trashed": True, "db_id": db_id,
                                "filename": row["filename"], "counts": {}})
                    return
                if row["is_canonical"] and row["band"] != "likely_junk":
                    self._json({"error": "cluster canonical keeper - refusing individual trash",
                                "db_id": db_id}, 409)
                    return
                if row["decision"] != "junk":
                    self._json({"error": "mark this photo for trash first (decision != junk)",
                                "db_id": db_id}, 409)
                    return
                protected_override = False
                if row["band"] == "protected":
                    if not override:
                        self._json({"error": "protected item - explicit override confirmation required",
                                    "db_id": db_id}, 409)
                        return
                    if not self._ephemeral_ok(row["tags"]):
                        self._json({"error": "protected item is not a proven ephemeral snapshot "
                                             "(durable/legal/ambiguous) - refusing; handle manually in Amazon",
                                    "db_id": db_id}, 409)
                        return
                    protected_override = True
                if execute:
                    try:
                        backup_path = self._make_backup()
                    except Exception as e:
                        self._json({"error": f"DB backup before execute failed: {e}",
                                    "db_id": db_id}, 500)
                        return
                with tempfile.TemporaryDirectory() as td:
                    manifest = Path(td) / "amazon_trash_manifest_one.csv"
                    with open(manifest, "w", newline="", encoding="utf-8") as f:
                        w = csv.writer(f)
                        w.writerow(["id", "amazon_id", "filename", "capture_time",
                                    "band", "tags", "reasons", "path"])
                        w.writerow([row["id"], row["external_id"] or "", row["filename"],
                                    row["capture_time"] or "", row["band"],
                                    ";".join(json.loads(row["tags"] or "[]")),
                                    "; ".join(json.loads(row["reasons"] or "[]")),
                                    row["path"] or ""])
                    cmd = [sys.executable, "-u", str(PROJECT_ROOT / "amazon_trash_api.py"),
                           "--manifest", str(manifest), "--db", str(DB_PATH)]
                    if protected_override:
                        cmd += ["--allow-protected-id", str(db_id)]
                    if execute:
                        cmd.append("--execute")
                    try:
                        proc = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True,
                                              text=True, timeout=300)
                        out, code = proc.stdout or "", proc.returncode
                        err_tail = (proc.stderr or "")[-1000:]
                    except subprocess.TimeoutExpired as e:
                        self._json({"error": "single trash run timed out after 300s",
                                    "db_id": db_id}, 504)
                        return
            counts = {}
            m = re.search(r"counts=(\{.*?\}) log=", out, re.S)
            if m:
                try:
                    counts = ast.literal_eval(m.group(1))
                except Exception:
                    counts = {}
            logs = re.findall(r"log=([^\r\n]+)", out)
            self._json({"ok": code == 0, "execute": execute, "candidates": 1,
                        "db_id": db_id, "filename": row["filename"], "band": row["band"],
                        "protected_override": protected_override,
                        "returncode": code, "counts": counts, "backup": backup_path,
                        "log": logs[-1].strip() if logs else "",
                        "output_tail": (out[-2000:] + ("\nSTDERR: " + err_tail if err_tail else ""))},
                       200 if code == 0 else 502)
        finally:
            _TRASH_LOCK.release()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._body_json()
        except Exception:
            self._json({"error": "bad JSON"}, 400); return
        # Catalogue chunk ingest (used by the in-browser Amazon harvester).
        # Writes only validated JSON arrays to data/catalogue_chunks/.
        if path == "/api/catalogue-chunk":
            try:
                chunk_idx = int(body.get("chunk", -1))
                assets = body.get("assets")
                if chunk_idx < 0 or chunk_idx > 10000 or not isinstance(assets, list):
                    self._json({"error": "bad chunk"}, 400); return
                outdir = Path(__file__).resolve().parent.parent / "data" / "catalogue_chunks"
                outdir.mkdir(parents=True, exist_ok=True)
                target = outdir / f"catalogue_chunk_{chunk_idx:03d}.json"
                target.write_text(json.dumps(body), encoding="utf-8")
                self._json({"ok": True, "chunk": chunk_idx, "count": len(assets)})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return
        if path == "/api/trash-one":
            self._trash_one(body)
            return
        if path == "/api/trash-marked":
            self._trash_marked(body)
            return
        try:
            with self._conn() as c:
                if path == "/api/decision":
                    ids = [int(x) for x in body.get("ids", [])]
                    decision = body.get("decision", "pending")
                    if decision not in ("keep", "junk", "pending"):
                        self._json({"error": "bad decision"}, 400); return
                    with c:
                        cur = c.executemany("UPDATE assets SET decision=?, updated_at=datetime('now') WHERE id=? AND COALESCE(cloud_status,'') != 'TRASH'",
                                      [(decision, i) for i in ids])
                    self._json({"updated": cur.rowcount if cur.rowcount and cur.rowcount >= 0 else len(ids)})
                elif path == "/api/bulk-confirm":
                    where = ["band='likely_junk'", "decision='pending'", "COALESCE(cloud_status,'') != 'TRASH'"]
                    params = []
                    if body.get("tag"):
                        where.append("tags LIKE ?"); params.append(f'%{body["tag"]}%')
                    if body.get("ids"):
                        ids = [int(x) for x in body["ids"]]
                        where.append(f"id IN ({','.join('?'*len(ids))})"); params += ids
                    with c:
                        cur = c.execute(
                            f"UPDATE assets SET decision='junk', updated_at=datetime('now') WHERE {' AND '.join(where)}",
                            params)
                        c.commit()
                    self._json({"updated": cur.rowcount})
                else:
                    self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 500)


def main(port: int = 8765, db_path=None, host: str = "127.0.0.1"):
    if db_path:
        configure(db_path)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Review UI: http://{host}:{port}  (db={DB_PATH})")
    print("Ctrl+C to stop. Nothing is deleted from the UI.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main(8765, Path(__file__).resolve().parent.parent / "data" / "cleanup.sqlite3")
