"""Local CLIP classification of cached previews (ONNX, CPU, thread-capped).

Downloads nothing at runtime beyond the model files already in
data/models/clip-vit-base-patch32/ (Xenova/clip-vit-base-patch32 quantized).
Scores are stored per asset (clip_label/clip_score/clip_details) and fed
into the policy classifier in core.base_classify. CLIP only proposes
bands; human confirmation is still required for every purge candidate.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import numpy as np

MODEL_DIR = Path(__file__).resolve().parent.parent / "data" / "models" / "clip-vit-base-patch32"
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26660878, 0.27577711], dtype=np.float32)

PROMPTS: dict[str, list[str]] = {
    "chat_screenshot": [
        "a screenshot of a chat conversation",
        "a discord chat screenshot",
        "a messaging app conversation on a phone screen",
    ],
    "meme": [
        "a meme image with text overlaid on the picture",
        "a funny internet meme",
    ],
    "gaming": [
        "a screenshot from a video game",
        "gameplay footage from a video game",
    ],
    "news_article": [
        "a screenshot of a news article",
        "a news headline story on a phone screen",
    ],
    "finance_record": [
        "a bank statement document screenshot",
        "a paper receipt document with a total",
        "an invoice document screenshot",
    ],
    "finance_snapshot": [
        "a bank account balance app screen",
        "a stock portfolio value app screen",
    ],
    "photo_people": [
        "a candid photograph of people",
        "a family photograph of people",
    ],
    "photo_scene": [
        "a photograph of a landscape or scenery",
        "a photograph of a place or object",
    ],
}

_session = None
_label_embeds = None
_labels: list[str] = []


def _load():
    global _session, _label_embeds, _labels
    if _session is not None:
        return _session
    import onnxruntime as ort
    from tokenizers import Tokenizer

    model_path = MODEL_DIR / "model_quantized.onnx"
    if not model_path.exists():
        raise FileNotFoundError(f"CLIP model missing at {model_path} (see README setup)")
    threads = int(os.environ.get("CLIP_THREADS", "4"))
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    _session = ort.InferenceSession(str(model_path), sess_options=so,
                                    providers=["CPUExecutionProvider"])
    tok = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    try:
        tok.enable_padding(length=77)
    except Exception:
        pass
    flat_prompts: list[str] = []
    spans: dict[str, tuple[int, int]] = {}
    for label, prompts in PROMPTS.items():
        start = len(flat_prompts)
        flat_prompts.extend(prompts)
        spans[label] = (start, len(flat_prompts))
    encs = tok.encode_batch(flat_prompts)
    maxlen = max(len(e.ids) for e in encs)
    input_ids = np.zeros((len(encs), maxlen), dtype=np.int64)
    attention = np.zeros((len(encs), maxlen), dtype=np.int64)
    pad_id = tok.token_to_id("<|endoftext|>") or 49407
    input_ids[:] = pad_id
    for i, e in enumerate(encs):
        ids = list(e.ids)[:maxlen]
        input_ids[i, :len(ids)] = ids
        attention[i, :len(ids)] = 1
    dummy_img = np.zeros((1, 3, 224, 224), dtype=np.float32)
    text_embeds = _session.run(
        ["text_embeds"],
        {"input_ids": input_ids, "attention_mask": attention, "pixel_values": dummy_img},
    )[0]
    text_embeds = text_embeds / np.maximum(np.linalg.norm(text_embeds, axis=1, keepdims=True), 1e-9)
    _labels = list(PROMPTS.keys())
    _label_embeds = []
    for label in _labels:
        s, e = spans[label]
        v = text_embeds[s:e].mean(axis=0)
        v = v / max(np.linalg.norm(v), 1e-9)
        _label_embeds.append(v)
    _label_embeds = np.stack(_label_embeds).astype(np.float32)
    return _session


def _preprocess(path: Path) -> np.ndarray:
    from PIL import Image

    with Image.open(path) as img:
        img = img.convert("RGB").resize((224, 224), Image.BICUBIC)
        arr = np.asarray(img, dtype=np.float32) / 255.0
    arr = (arr - MEAN) / STD
    return np.transpose(arr, (2, 0, 1)).astype(np.float32)


def classify_paths(paths: list[Path], batch: int = 16) -> list[dict]:
    sess = _load()
    dummy_ids = np.zeros((1, 77), dtype=np.int64)
    dummy_mask = np.ones((1, 77), dtype=np.int64)
    results: list[dict] = []
    for i in range(0, len(paths), batch):
        chunk = paths[i:i + batch]
        imgs = np.stack([_preprocess(p) for p in chunk])
        embeds = sess.run(
            ["image_embeds"],
            {"pixel_values": imgs, "input_ids": dummy_ids, "attention_mask": dummy_mask},
        )[0]
        embeds = embeds / np.maximum(np.linalg.norm(embeds, axis=1, keepdims=True), 1e-9)
        sims = embeds @ _label_embeds.T * 100.0
        sims = sims - sims.max(axis=1, keepdims=True)
        exps = np.exp(sims)
        probs = exps / exps.sum(axis=1, keepdims=True)
        for row in probs:
            order = np.argsort(-row)
            top = int(order[0])
            results.append({
                "label": _labels[top],
                "score": float(row[top]),
                "top3": [[_labels[int(j)], float(row[int(j)])] for j in order[:3]],
            })
    return results


def clip_preview_pass(conn, limit: int = 0, band: str = "uncertain", core=None) -> dict:
    from .core import preview_path_for

    rows = conn.execute(
        "SELECT id, external_id FROM assets WHERE band=? AND external_id IS NOT NULL "
        "AND (clip_label IS NULL OR clip_label='') ORDER BY capture_time DESC",
        (band,),
    ).fetchall()
    todo = []
    for r in rows:
        p = preview_path_for(r["external_id"])
        if p.exists() and p.stat().st_size > 500:
            todo.append((r["id"], p))
    if limit:
        todo = todo[:limit]
    print(f"clip todo={len(todo)} band={band}", flush=True)
    done = 0
    t0 = time.time()
    BATCH = 16
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        try:
            results = classify_paths([p for _, p in chunk], batch=BATCH)
        except Exception as e:
            print(f"clip batch failed at {i}: {type(e).__name__}: {str(e)[:160]}", flush=True)
            break
        with conn:
            for (aid, _p), res in zip(chunk, results):
                conn.execute(
                    "UPDATE assets SET clip_label=?, clip_score=?, clip_details=?, updated_at=datetime('now') WHERE id=?",
                    (res["label"], res["score"], json.dumps(res["top3"]), aid))
        done += len(chunk)
        if done % 160 < BATCH:
            rate = done / max(1e-9, time.time() - t0)
            print(f"clip progress {done}/{len(todo)} ({rate:.1f} img/s)", flush=True)
    result = core.classify_all(conn) if core is not None else {"assets": 0}
    result["clip_done"] = done
    result["clip_seconds"] = round(time.time() - t0, 1)
    return result
