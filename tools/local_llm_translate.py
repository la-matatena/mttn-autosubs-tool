#!/usr/bin/env python3
"""Local LLM subtitle polisher & translator (ES, EN, DE) via llama-server."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
  sys.path.insert(0, str(ROOT))

from tools.youtube_batch_subs import SrtCue, format_srt, parse_srt


def _post_chat_json(
    base_url: str,
    system_prompt: str,
    user_prompt: str,
    schema: dict,
    max_tokens: int = 1200,
    timeout: int = 90,
) -> dict:
  payload = {
      "model": "local",
      "temperature": 0.2,
      "repeat_penalty": 1.08,
      "max_tokens": max_tokens,
      "messages": [
          {"role": "system", "content": system_prompt},
          {"role": "user", "content": user_prompt},
      ],
      "response_format": {
          "type": "json_schema",
          "json_schema": {
              "name": "subtitle_batch",
              "strict": True,
              "schema": schema,
          },
      },
  }
  data = json.dumps(payload).encode("utf-8")
  req = urllib.request.Request(
      f"{base_url.rstrip('/')}/v1/chat/completions",
      data=data,
      headers={"Content-Type": "application/json"},
      method="POST",
  )
  with urllib.request.urlopen(req, timeout=timeout) as resp:
    body = json.loads(resp.read().decode("utf-8"))
  choice = body["choices"][0]
  if choice.get("finish_reason") == "length":
    raise ValueError("Truncated JSON output (finish_reason=length)")
  content = choice["message"]["content"]
  return json.loads(content)


def _clean_cue_text(text: str, fallback: str) -> str:
  lines = [ln.strip() for ln in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]
  return "\n".join(lines) if lines else fallback


def _atomic_write(path: Path, text: str) -> None:
  tmp = path.with_suffix(path.suffix + ".tmp")
  tmp.write_text(text, encoding="utf-8")
  os.replace(tmp, path)


def translate_de_only(
    es_srt: str,
    title: str,
    *,
    base_url: str,
    chunk_size: int = 16,
    max_workers: int = 4,
) -> str:
  """Translates already-polished Spanish SRT into natural German."""
  cues = parse_srt(es_srt)
  if not cues:
    return ""

  system_prompt = (
      "You are a professional German subtitle translator for La Matatena, "
      "a Mexican board-game YouTube channel. Translate each Spanish subtitle "
      "cue into natural, idiomatic German for board gamers (Brettspiele). "
      "Preserve official board-game titles (use the standard German or "
      "international title as appropriate) and hobby terms (Meeples, "
      "Deckbuilding, Worker Placement, Eurogame, etc.).\n"
      f"Video Title: {title}"
  )

  def _run_batch(batch: list[SrtCue]) -> list[SrtCue]:
    texts = [c.text for c in batch]
    n = len(texts)
    schema = {
        "type": "object",
        "properties": {
            "de": {
                "type": "array",
                "items": {"type": "string"},
            }
        },
        "required": ["de"],
        "additionalProperties": False,
    }
    user_prompt = (
        f"Translate these {n} Spanish subtitle cues into German. "
        f"Return JSON with `de` containing EXACTLY {n} strings in the same "
        "order (do NOT merge or split cues). Keep lines concise (<= 42 chars "
        "per line, max 2 lines using \\n).\n\n"
        f"INPUT CUES:\n{json.dumps(texts, ensure_ascii=False)}"
    )
    max_tok = max(300, min(1400, sum(len(t) for t in texts) + 120))
    try:
      parsed = _post_chat_json(
          base_url, system_prompt, user_prompt, schema, max_tokens=max_tok
      )
      de_texts = list(parsed.get("de", []))
    except Exception:
      de_texts = []
    if len(de_texts) != n:
      if n > 1:
        mid = n // 2
        return _run_batch(batch[:mid]) + _run_batch(batch[mid:])
      de_texts = [de_texts[0]] if de_texts else [batch[0].text]
    return [
        SrtCue(o.index, o.timing, _clean_cue_text(t, o.text))
        for o, t in zip(batch, de_texts)
    ]

  batches = [cues[i : i + chunk_size] for i in range(0, len(cues), chunk_size)]
  de_all: list[SrtCue] = []
  with ThreadPoolExecutor(max_workers=max_workers) as pool:
    for res in pool.map(_run_batch, batches):
      de_all.extend(res)
  return format_srt(de_all)


def polish_and_translate_es_en_de(
    raw_srt: str,
    title: str,
    *,
    base_url: str,
    chunk_size: int = 12,
    max_workers: int = 4,
) -> tuple[str, str, str]:
  """Polishes ES and translates EN + DE in one structured pass."""
  cues = parse_srt(raw_srt)
  if not cues:
    return raw_srt, "", ""

  system_prompt = (
      "You are a multilingual subtitle editor and translator for La Matatena, "
      "a Mexican board-game YouTube channel. For each input Spanish Whisper "
      "cue, return:\n"
      "1. `es`: polished Spanish fixing only Whisper typos, proper nouns, "
      "publisher names, and board-game titles.\n"
      "2. `en`: natural, idiomatic English translation for board gamers, "
      "keeping official game titles and hobby terms (meeples, deckbuilding, "
      "worker placement, eurogame).\n"
      "3. `de`: natural, idiomatic German translation for board gamers "
      "(Brettspiele), keeping official game titles and hobby terms.\n"
      f"Video Title: {title}"
  )

  def _run_batch(
      batch: list[SrtCue],
  ) -> tuple[list[SrtCue], list[SrtCue], list[SrtCue]]:
    texts = [c.text for c in batch]
    n = len(texts)
    arr_schema = {
        "type": "array",
        "items": {"type": "string"},
    }
    schema = {
        "type": "object",
        "properties": {
            "es": arr_schema,
            "en": arr_schema,
            "de": arr_schema,
        },
        "required": ["es", "en", "de"],
        "additionalProperties": False,
    }
    user_prompt = (
        f"Return JSON with `es`, `en`, and `de`, each containing EXACTLY {n} "
        "strings one-for-one in the exact same order (do NOT merge or split "
        "cues). Keep each cue concise (<= 42 chars/line, max 2 lines using "
        "\\n).\n\n"
        f"INPUT CUES:\n{json.dumps(texts, ensure_ascii=False)}"
    )
    max_tok = max(600, min(2600, int(sum(len(t) for t in texts) * 2.4) + 200))
    try:
      parsed = _post_chat_json(
          base_url, system_prompt, user_prompt, schema, max_tokens=max_tok
      )
      es_t = list(parsed.get("es", []))
      en_t = list(parsed.get("en", []))
      de_t = list(parsed.get("de", []))
    except Exception:
      es_t, en_t, de_t = [], [], []
    if len(es_t) != n or len(en_t) != n or len(de_t) != n:
      if n > 1:
        mid = n // 2
        es1, en1, de1 = _run_batch(batch[:mid])
        es2, en2, de2 = _run_batch(batch[mid:])
        return es1 + es2, en1 + en2, de1 + de2
      es_t = [es_t[0]] if es_t else [batch[0].text]
      en_t = [en_t[0]] if en_t else [batch[0].text]
      de_t = [de_t[0]] if de_t else [batch[0].text]
    es_out = [
        SrtCue(o.index, o.timing, _clean_cue_text(t, o.text))
        for o, t in zip(batch, es_t)
    ]
    en_out = [
        SrtCue(o.index, o.timing, _clean_cue_text(t, o.text))
        for o, t in zip(batch, en_t)
    ]
    de_out = [
        SrtCue(o.index, o.timing, _clean_cue_text(t, o.text))
        for o, t in zip(batch, de_t)
    ]
    return es_out, en_out, de_out

  batches = [cues[i : i + chunk_size] for i in range(0, len(cues), chunk_size)]
  es_all: list[SrtCue] = []
  en_all: list[SrtCue] = []
  de_all: list[SrtCue] = []
  with ThreadPoolExecutor(max_workers=max_workers) as pool:
    for es_b, en_b, de_b in pool.map(_run_batch, batches):
      es_all.extend(es_b)
      en_all.extend(en_b)
      de_all.extend(de_b)
  return format_srt(es_all), format_srt(en_all), format_srt(de_all)


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--out-dir", default="youtube_subs_out")
  parser.add_argument("--base-url", default="http://127.0.0.1:8088")
  parser.add_argument("--workers", type=int, default=4)
  parser.add_argument("--limit", type=int, default=0)
  parser.add_argument("--video", default="")
  args = parser.parse_args()

  out = Path(args.out_dir)
  state_path = out / "state.json"
  titles: dict[str, str] = {}
  if state_path.is_file():
    try:
      data = json.loads(state_path.read_text(encoding="utf-8"))
      for vid, info in data.get("videos", {}).items():
        if isinstance(info, dict) and info.get("title"):
          titles[vid] = info["title"]
    except Exception:
      pass

  # Collect all video dirs that have either .es.srt or .raw.es.srt
  dirs = []
  for d in out.iterdir():
    if not d.is_dir():
      continue
    vid = d.name
    if args.video and vid != args.video:
      continue
    es_p = d / f"{vid}.es.srt"
    en_p = d / f"{vid}.en.srt"
    de_p = d / f"{vid}.de.srt"
    raw_p = d / f"{vid}.raw.es.srt"
    if es_p.is_file() and en_p.is_file() and de_p.is_file():
      continue
    if es_p.is_file() and en_p.is_file():
      # Priority 0: already has ES+EN, just needs DE!
      dirs.append((0, es_p.stat().st_mtime, vid, d))
    elif raw_p.is_file():
      # Priority 1: needs ES polish + EN + DE
      dirs.append((1, raw_p.stat().st_mtime, vid, d))

  dirs.sort(key=lambda x: (x[0], x[1]))
  if args.limit > 0:
    dirs = dirs[: args.limit]

  print(f"[LocalLLM] {len(dirs)} videos queued (workers={args.workers})")
  done = 0
  for prio, _, vid, d in dirs:
    es_p = d / f"{vid}.es.srt"
    en_p = d / f"{vid}.en.srt"
    de_p = d / f"{vid}.de.srt"
    raw_p = d / f"{vid}.raw.es.srt"
    title = titles.get(vid, vid)
    t0 = time.monotonic()
    try:
      if prio == 0:
        print(f"[LocalLLM] ({done + 1}/{len(dirs)}) DE-only: {vid} — {title}")
        de_txt = translate_de_only(
            es_p.read_text(encoding="utf-8"),
            title,
            base_url=args.base_url,
            max_workers=args.workers,
        )
        _atomic_write(de_p, de_txt)
        dt = time.monotonic() - t0
        done += 1
        print(f"  ✓ Saved {vid}.de.srt in {dt:.1f}s ({done}/{len(dirs)})")
      else:
        print(f"[LocalLLM] ({done + 1}/{len(dirs)}) ES+EN+DE: {vid} — {title}")
        es_txt, en_txt, de_txt = polish_and_translate_es_en_de(
            raw_p.read_text(encoding="utf-8"),
            title,
            base_url=args.base_url,
            max_workers=args.workers,
        )
        if not es_p.is_file():
          _atomic_write(es_p, es_txt)
        if not en_p.is_file():
          _atomic_write(en_p, en_txt)
        _atomic_write(de_p, de_txt)
        dt = time.monotonic() - t0
        done += 1
        print(
            f"  ✓ Saved {vid}.{{es,en,de}}.srt in {dt:.1f}s "
            f"({done}/{len(dirs)})"
        )
    except Exception as exc:
      print(f"  ✗ Failed {vid}: {exc}")

  print(f"[LocalLLM] Finished: {done}/{len(dirs)} videos.")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
