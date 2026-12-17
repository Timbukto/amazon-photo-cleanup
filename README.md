# Amazon Photos Cleanup

**Experimental, single-user tool — use at your own risk, on your own Amazon
account only.** It automates the Amazon Photos web app through your own
signed-in browser session and undocumented internal endpoints; that may
violate Amazon's terms and can get an account throttled or actioned. Nothing
is ever deleted without a dry run and your own item-level confirmation, and
the only cloud action implemented is Move to Trash (90-day recoverable) —
never permanent delete. Released under the MIT licence (see `LICENSE`).

A local tool that trims junk (Discord/news screenshots, memes, gaming
captures) out of an Amazon Photos library that backs up the whole iPhone
camera roll. Amazon iOS Auto-Save is on/off over the full library — there
is no album scoping — so cleanup happens downstream on the cloud copy,
monthly, with human confirmation. Phone backup settings are never changed:
filtering at the source (Limited Access, manual upload) would leave real
photos unbacked if the phone were lost.

## Safety model

- Nothing is ever deleted by the indexer/classifier/UI. Confirmed items
  only reach a **manifest**.
- Amazon purge = **Move to Trash only** (90-day reversible window).
  Permanent delete is not implemented and must not be added casually.
- Dry-run first, test item first, counts reconciled, restore verified.
- Protected categories (durable finance records, receipts/statements,
  IDs, tickets, medical, legal) can never enter a bulk purge.
- All processing is local (localhost UI, SQLite, optional local
  Tesseract). No cloud APIs, no telemetry, no stored Amazon credentials.
- `data/`, `exports/`, `sample-data/`, `amazon-profile/`, `purge_logs/`
  are gitignored and must stay that way — they contain your photo
  metadata, OCR text (including financial snippets), and session cookies.

## Classification policy

Each asset gets tags (source type, content, quality, cluster) and a band:

| Band | Meaning |
|---|---|
| `protected` | Records that must never be bulk-purged (see below) |
| `likely_junk` | Bulk-confirm candidates (chat/meme/gaming/news, duplicates, superseded bursts, stale ephemeral finance) |
| `uncertain` | Needs a human look (unknown screenshots, blurry unique photos, duplicate variants, aging finance snapshots) |
| `keep` | Camera photos etc. |

Rules, in override order:

1. **Durable finance records** — receipts/invoices (merchant + total +
   tax), statements (period + transactions), tax docs → `protected`, any age.
2. **Ephemeral finance snapshots** — balance/portfolio point-in-time
   screens: ≤30d protected, 31–180d uncertain, >180d likely-junk **in a
   separate finance band**; older snapshots superseded by a newer
   same-institution/account one are likely-junk regardless of age; the
   newest per institution/account is always kept. Ambiguous finance →
   protected review.
3. **Other protected** — IDs/passports, tickets/boarding passes, medical,
   legal, QR codes → `protected`.
4. **Duplicates** — exact/perceptual-hash clusters keep one canonical
   (protected policy first, then camera original, resolution, sharpness);
   exact copies and near-dupes (hamming ≤3) are likely-junk, looser
   variants go to uncertain.
5. **Bursts** — frames ≤2s apart in a similarity cluster: best
   sharpness/exposure frame kept; near-identical siblings likely-junk;
   frames differing materially (possible expression change) → uncertain.
6. **Blur** — a blurry photo is only junk when a sharper
   duplicate/burst sibling exists. Unique blurry photos are
   uncertain/review-only, forever.
7. **Content junk** — screenshots/downloads tagged chat (Discord etc.),
   gaming, meme, or news → likely-junk; text-heavy screenshots with no
   protected signals → likely-junk; unknown screenshots → uncertain.

OCR comes from `.txt` sidecars in the scanned folder, or local
`Tesseract` if installed (`--ocr tesseract`). CLIP content models are on
the roadmap behind the same per-category precision gates; until then,
content bands rely on metadata + OCR keywords and low-confidence items
fall to `uncertain`, never to junk.

## Setup (Windows)

Requires Python 3.13+ with Pillow/numpy:

```powershell
py -3.13 -m pip install -r requirements.txt
```

Optional: Tesseract OCR (https://github.com/UB-Mannheim/tesseract/wiki),
HEIC support (`pip install pillow-heif`), browser automation
(`pip install -r requirements-amazon.txt` — see below).

Try it on synthetic data first (no real photos):

```powershell
py -3.13 make_sample_data.py
py -3.13 -m app.cli scan sample-data
py -3.13 -m app.cli serve        # http://127.0.0.1:8765
py -3.13 tests/smoke_test.py     # full self-test
```

Or double-click `start-ui.bat`.

## Bringing in your Amazon library (Phase 0)

Amazon Photos has no public API. Two supported inputs:

1. **Folder scan (works today):** on amazon.com/photos, select photos →
   Download (bulk batches), unzip, then `scan` that folder. Previews are
   enough for classification; originals are optional.
2. **Catalogue probe (Phase 0):** `python amazon_probe.py` opens a headed
   browser with a persistent profile — sign in yourself, scroll the
   library, press Enter. It dumps DOM/network diagnostics so the
   harvester mapping (filename/date/type/preview URL) can be built
   against reality. Output JSON can later be fed to
   `import-catalogue --preview-dir <previews>`.

Phase 0 must also answer, on a test item, before any real purge:
whether Amazon re-uploads a trashed item whose phone copy remains
(Auto-Save is full-library), whether burst frames are stored as
separate assets, and bulk-download naming/limits. Do not run any destructive
step until these are verified on a test item and you have confirmed the
exact set yourself.

## Monthly workflow

1. Refresh inputs (new downloads since last run / new probe catalogue).
2. `scan` or `import-catalogue`, then `classify`.
3. `serve` → review Likely-junk (bulk-confirm), work the Uncertain pile,
   glance at Protected and Clusters (bursts/dupes side-by-side).
4. `export` → check `amazon_trash_manifest.csv` counts/samples.
5. Dry-run the API trash tool (the default) and review its log, **then**
   (only with your explicit confirmation) re-run with `--execute` to Move
   to Trash — never permanent delete:
   `python amazon_trash_api.py --manifest exports/amazon_trash_manifest.csv --db data/cleanup.sqlite3`
6. Phone side is manual by necessity (no web/PC hooks into iOS Photos):
   use `phone_cleanup_instructions.csv` grouped by date, iOS's built-in
   Screenshots album for button shots, and Photos search for the rest.
   Deleting in Amazon never deletes the phone copy.

## Project layout

```
app/core.py        indexer, features (EXIF/hash/blur/OCR), policy classifier
app/server.py      localhost review UI + API (stdlib only)
app/cli.py         scan / import-catalogue / classify / stats / export / serve
amazon_probe.py    Phase-0 headed-browser diagnostics for amazon.com/photos
amazon_trash_api.py  dry-run-first, ID-addressed Move-to-Trash / restore (API)
make_sample_data.py  synthetic fixtures (no real photos)
tests/smoke_test.py  end-to-end synthetic test
```

Not affiliated with Amazon. Amazon Photos web behaviour is undocumented
and changes without notice — treat every selector/field as a probe.
