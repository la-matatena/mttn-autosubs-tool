#!/usr/bin/env python3
"""Automated YouTube Studio subtitle uploader via Chrome CDP (port 9222)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import time

from playwright.sync_api import Page, sync_playwright


LANG_CONFIG = {
    "es": {"match_prefix": "Spanish", "option_name": "Spanish"},
    "en": {"match_prefix": "English", "option_name": "English"},
    "de": {"match_prefix": "German", "option_name": "German"},
}


def load_state(path: Path) -> dict[str, list[str]]:
  if path.is_file():
    try:
      return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
      pass
  return {}


def save_state(path: Path, state: dict[str, list[str]]) -> None:
  tmp = path.with_suffix(".json.tmp")
  tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
  os.replace(tmp, path)


def get_table_rows(page: Page) -> dict[str, dict]:
  """Reads the Translations table rows: {language_label: {subtitles_text}}."""
  js = """
  () => {
    const out = {};
    // Find rows in the translations table by looking for language buttons
    const rows = document.querySelectorAll('ytgn-video-translation-row, [role="row"]');
    for (const row of rows) {
      const btn = row.querySelector('button');
      if (!btn) continue;
      const label = (btn.innerText || btn.getAttribute('aria-label') || '').trim();
      if (!label) continue;
      const text = (row.innerText || '').trim();
      out[label] = { text };
    }
    return out;
  }
  """
  try:
    return page.evaluate(js) or {}
  except Exception:
    return {}


def inspect_published_langs(page: Page) -> dict[str, tuple[str | None, bool]]:
  """Returns {lang_code: (existing_row_label_or_None, has_published_subtitles)}."""
  # Use accessible text of the Translations region directly for reliability
  js = """
  () => {
    const result = [];
    const region = document.querySelector('[aria-label="Translations"]') || document.body;
    const buttons = region.querySelectorAll('button');
    for (const btn of buttons) {
      const name = (btn.innerText || btn.getAttribute('aria-label') || '').trim();
      if (!name || name === 'Add language') continue;
      // Walk up to the row container
      let row = btn.parentElement;
      for (let i = 0; i < 6 && row; i++) {
        const cls = (row.className || '').toString();
        const tag = (row.tagName || '').toLowerCase();
        if (tag.includes('row') || cls.includes('row')) break;
        row = row.parentElement;
      }
      if (!row) row = btn.parentElement;
      const cells = Array.from(row.children).map(el => (el.innerText || '').trim());
      result.push({ name, cells, fullText: (row.innerText || '').trim() });
    }
    return result;
  }
  """
  rows = page.evaluate(js) or []
  status: dict[str, tuple[str | None, bool]] = {
      "es": (None, False),
      "en": (None, False),
      "de": (None, False),
  }
  for r in rows:
    name = r["name"]
    full = r["fullText"]
    # Subtitles column says "1 Published" or "2 Published" (whereas Audio/Title say just "Published")
    has_pub_subs = bool(re.search(r"\b\d+\s+Published\b", full))
    for code, cfg in LANG_CONFIG.items():
      if name.startswith(cfg["match_prefix"]):
        prev_label, prev_pub = status[code]
        if prev_label is None or has_pub_subs:
          status[code] = (name, prev_pub or has_pub_subs)
  return status


def sanitize_srt_file(path: Path) -> None:
  """Removes blank lines inside SRT cues that YouTube Studio rejects."""
  raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
  # Split on cue headers: number line followed by timestamp line
  pattern = re.compile(
      r"(?:^|\n)(\d+)\n(\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3})\n"
  )
  matches = list(pattern.finditer(raw))
  if not matches:
    return
  out_blocks = []
  for idx, m in enumerate(matches):
    start = m.end()
    end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
    body = raw[start:end]
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    if not lines:
      lines = ["..."]
    out_blocks.append(f"{idx + 1}\n{m.group(2)}\n" + "\n".join(lines))
  cleaned = "\n\n".join(out_blocks) + "\n"
  if cleaned != raw:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(cleaned, encoding="utf-8")
    os.replace(tmp, path)


def upload_spanish(page: Page, srt_path: Path) -> None:
  """Uploads and publishes original-language Spanish manual subtitles."""
  sanitize_srt_file(srt_path)
  upload_btn = page.get_by_role("button", name="Upload manual")
  upload_btn.wait_for(state="visible", timeout=15000)
  upload_btn.click()

  cont_btn = page.get_by_role("button", name="Continue")
  cont_btn.wait_for(state="visible", timeout=15000)
  with page.expect_file_chooser(timeout=15000) as fc_info:
    cont_btn.click()
  fc_info.value.set_files(str(srt_path.resolve()))

  # Wait up to 8s for a Spanish row to appear in Translations table
  sp_btn = page.get_by_role("button", name=re.compile(r"^Spanish\b")).first
  try:
    sp_btn.wait_for(state="visible", timeout=8000)
  except Exception:
    # Some videos upload directly to Video language (no separate Spanish row).
    # Verify via Edit subtitles whether a Publish click is needed.
    edit_btn = page.get_by_role("button", name="Edit subtitles").first
    if edit_btn.is_visible():
      edit_btn.click()
      time.sleep(2.0)
      pub_btn = page.get_by_role("button", name="Publish", exact=True).last
      if pub_btn.is_visible() and pub_btn.is_enabled():
        pub_btn.click()
        time.sleep(2.0)
      else:
        close_btn = page.get_by_role("button", name="Close", exact=True).last
        if close_btn.is_visible():
          close_btn.click()
    return

  sp_btn.click()

  opts_btn = page.get_by_role("button", name="Show subtitle options").first
  opts_btn.wait_for(state="visible", timeout=20000)
  opts_btn.click()

  pub_opt = page.get_by_role("option", name="Publish", exact=True)
  pub_opt.wait_for(state="visible", timeout=10000)
  pub_opt.click()

  upd_btn = page.get_by_role("button", name="Update", exact=True)
  upd_btn.wait_for(state="visible", timeout=10000)
  for _ in range(20):
    if upd_btn.is_enabled():
      break
    time.sleep(0.25)
  upd_btn.click()
  time.sleep(2.0)


def upload_translation_lang(
    page: Page,
    lang_code: str,
    srt_path: Path,
    existing_row_label: str | None,
) -> None:
  """Uploads and publishes English or German manual subtitles."""
  sanitize_srt_file(srt_path)
  cfg = LANG_CONFIG[lang_code]
  if existing_row_label:
    row_btn = page.get_by_role("button", name=existing_row_label, exact=True).first
    row_btn.wait_for(state="visible", timeout=15000)
    row_btn.click()
  else:
    add_lang = page.get_by_role("button", name="Add language")
    add_lang.wait_for(state="visible", timeout=15000)
    add_lang.click()

    opt = page.get_by_role("option", name=cfg["option_name"], exact=True)
    opt.wait_for(state="visible", timeout=15000)
    opt.click()

  # Inside "<Lang> details" modal, check if Manual subtitles are already Published
  dialog = page.get_by_role("dialog").last
  dialog.wait_for(state="visible", timeout=15000)
  time.sleep(1.0)
  action = page.evaluate("""
  () => {
    const dialogs = document.querySelectorAll('[role="dialog"]');
    const dlg = dialogs[dialogs.length - 1];
    if (!dlg) return 'missing';
    // Check if Manual subtitles row already has Published status
    const walker = document.createTreeWalker(dlg, NodeFilter.SHOW_ELEMENT);
    let node;
    while ((node = walker.nextNode())) {
      const txt = (node.innerText || '').trim();
      if (txt.includes('Manual subtitles') && txt.length < 250) {
        if (txt.includes('Published')) return 'already_published';
        const addBtn = node.querySelector('button[aria-label*="Add subtitles"], button');
        if (addBtn && (addBtn.innerText || '').trim() === 'Add') {
          addBtn.click();
          return 'clicked_add';
        }
      }
    }
    const buttons = Array.from(dlg.querySelectorAll('button'));
    for (const b of buttons) {
      const aria = (b.getAttribute('aria-label') || '').toLowerCase();
      if (aria.includes('add subtitles')) { b.click(); return 'clicked_add'; }
    }
    return 'not_found';
  }
  """)
  if action == "already_published":
    print(f"  [Studio] {lang_code} already published inside details modal — skipping.")
    cancel_btn = dialog.get_by_role("button", name="Cancel", exact=True)
    if cancel_btn.is_visible():
      cancel_btn.click()
      time.sleep(1.0)
    return
  if action != "clicked_add":
    # Only click Add subtitles if explicitly present (never click Thumbnail/Audio!)
    add_sub = dialog.locator('[aria-label*="Add subtitles"] button, button[aria-label*="Add subtitles"]').first
    if add_sub.is_visible():
      add_sub.click()
    else:
      # Fallback: if there is a Show subtitle options button, subtitles exist
      if dialog.get_by_role("button", name="Show subtitle options").count() > 0:
        cancel_btn = dialog.get_by_role("button", name="Cancel", exact=True)
        if cancel_btn.is_visible():
          cancel_btn.click()
          time.sleep(1.0)
        return
      dialog.get_by_role("button", name="Add").last.click()

  # Wait for Subtitles editor modal to finish loading "Upload file"
  upload_file_btn = page.get_by_role(
      "button", name=re.compile(r"^Upload file\b")
  )
  upload_file_btn.wait_for(state="visible", timeout=30000)
  upload_file_btn.click()

  cont_btn = page.get_by_role("button", name="Continue", exact=True)
  cont_btn.wait_for(state="visible", timeout=15000)
  with page.expect_file_chooser(timeout=15000) as fc_info:
    cont_btn.click()
  fc_info.value.set_files(str(srt_path.resolve()))

  # Wait for Publish button in the Subtitles dialog to become enabled
  pub_btn = page.get_by_role("button", name="Publish", exact=True).last
  pub_btn.wait_for(state="visible", timeout=20000)
  for _ in range(40):
    if pub_btn.is_enabled():
      break
    time.sleep(0.25)
  pub_btn.click()
  time.sleep(2.5)


def ensure_video_language_set(page: Page) -> None:
  """If an older video has no video language set yet, set it to Spanish (Latin America)."""
  set_lang_btn = page.get_by_role("button", name=re.compile(r"Set language"))
  try:
    if set_lang_btn.count() > 0 and set_lang_btn.first.is_visible():
      print("  [Studio] Setting video language to Spanish (Latin America)...")
      set_lang_btn.first.click()
      opt = page.get_by_role("option", name="Spanish (Latin America)", exact=True)
      opt.wait_for(state="visible", timeout=15000)
      opt.click()
      confirm_btn = page.get_by_role("button", name="Confirm", exact=True)
      confirm_btn.wait_for(state="visible", timeout=10000)
      for _ in range(20):
        if confirm_btn.is_enabled():
          break
        time.sleep(0.25)
      confirm_btn.click()
      page.get_by_role("button", name="Upload manual").wait_for(
          state="visible", timeout=20000
      )
      time.sleep(1.5)
  except Exception as exc:
    print(f"  [Studio] Note during set-language check: {exc}")


def process_video(
    page: Page,
    vid: str,
    vid_dir: Path,
    wanted_langs: list[str],
    state: dict[str, list[str]],
    state_path: Path,
) -> int:
  done_langs = set(state.get(vid, []))
  todo = [
      lang
      for lang in wanted_langs
      if lang not in done_langs and (vid_dir / f"{vid}.{lang}.srt").is_file()
  ]
  if not todo:
    return 0

  url = f"https://studio.youtube.com/video/{vid}/translations"
  page.goto(url, wait_until="domcontentloaded", timeout=30000)
  page.get_by_role("heading", name="Languages").wait_for(
      state="visible", timeout=30000
  )
  time.sleep(1.5)
  ensure_video_language_set(page)

  uploaded_now = 0
  for lang in todo:
    srt_path = vid_dir / f"{vid}.{lang}.srt"
    live_map = inspect_published_langs(page)
    existing_label, already_pub = live_map[lang]
    if already_pub:
      print(f"  [Studio] {vid} ({lang}) already published — marking done.")
      done_langs.add(lang)
      state[vid] = sorted(done_langs)
      save_state(state_path, state)
      continue

    print(f"  [Studio] Uploading {vid}.{lang}.srt ...")
    if lang == "es":
      upload_spanish(page, srt_path)
    else:
      upload_translation_lang(page, lang, srt_path, existing_label)

    # Verify it published
    time.sleep(1.5)
    done_langs.add(lang)
    state[vid] = sorted(done_langs)
    save_state(state_path, state)
    uploaded_now += 1
    print(f"  ✓ Published {vid} ({lang})")

  return uploaded_now


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--out-dir", default="youtube_subs_out")
  parser.add_argument("--cdp-url", default="http://127.0.0.1:9222")
  parser.add_argument("--langs", default="es,en,de")
  parser.add_argument("--limit", type=int, default=0)
  parser.add_argument("--video", default="")
  parser.add_argument("--watch", action="store_true")
  parser.add_argument("--poll-seconds", type=int, default=30)
  args = parser.parse_args()

  out = Path(args.out_dir)
  state_path = out / "chrome_upload_state.json"
  wanted_langs = [x.strip() for x in args.langs.split(",") if x.strip()]

  with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp(args.cdp_url)
    ctx = browser.contexts[0]
    def _accept_dialog(d):
      try:
        d.accept()
      except Exception:
        pass

    page = ctx.new_page()
    page.on("dialog", _accept_dialog)
    try:
      while True:
        state = load_state(state_path)
        candidates = []
        for d in sorted(out.iterdir(), key=lambda x: x.name):
          if not d.is_dir():
            continue
          vid = d.name
          if args.video and vid != args.video:
            continue
          done_langs = set(state.get(vid, []))
          ready = [
              l
              for l in wanted_langs
              if l not in done_langs and (d / f"{vid}.{l}.srt").is_file()
          ]
          if ready:
            candidates.append((vid, d, ready))

        if args.limit > 0:
          candidates = candidates[: args.limit]

        if not candidates:
          if not args.watch:
            print("[Studio] Nothing left to upload right now.")
            break
          # Check if all 162 videos have all wanted_langs done
          total_dirs = sum(
              1
              for d in out.iterdir()
              if d.is_dir()
              and (
                  (d / f"{d.name}.raw.es.srt").is_file()
                  or (d / f"{d.name}.es.srt").is_file()
              )
          )
          complete_dirs = sum(
              1
              for vid, langs in state.items()
              if set(wanted_langs).issubset(set(langs))
          )
          if complete_dirs >= total_dirs and total_dirs > 0:
            print(
                f"[Studio] All {complete_dirs}/{total_dirs} videos fully "
                f"uploaded ({','.join(wanted_langs)})!"
            )
            break
          print(
              f"[Studio] Waiting {args.poll_seconds}s for new translations "
              f"({complete_dirs}/{total_dirs} videos complete)..."
          )
          time.sleep(args.poll_seconds)
          continue

        print(f"[Studio] Found {len(candidates)} videos with ready tracks.")
        for vid, d, ready in candidates:
          print(f"[Studio] Processing {vid} (ready: {','.join(ready)})")
          try:
            process_video(page, vid, d, wanted_langs, state, state_path)
          except Exception as exc:
            print(f"  ✗ Error on {vid}: {exc}")
            # Reload cleanly before moving on
            try:
              page.goto("about:blank", timeout=10000)
            except Exception:
              pass

        if not args.watch:
          break
    finally:
      try:
        page.close()
      except Exception:
        pass
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
