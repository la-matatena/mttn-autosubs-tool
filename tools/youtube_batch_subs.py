#!/usr/bin/env python3
"""Batch-generate Spanish & English subtitles for a YouTube channel.

Uses:
  1. YouTube Data API v3 (if client_secret.json is present) or yt-dlp
     --flat-playlist to list channel videos and filter Shorts.
  2. yt-dlp to download audio-only streams.
  3. mttn-autosubs-tool (`autosubs_server.run_cli_transcription`) for
     local Whisper transcription + Spanish board-game NLP + RAE wrapping.
  4. Gemini (`GEMINI_API_KEY` or n8n webhook `srt-gemini`) to polish
     board-game titles / proper nouns and translate Spanish SRT to English.
  5. YouTube Data API v3 (`captions.insert`) if OAuth is configured, or
     saves `.es.srt` / `.en.srt` locally for YouTube Studio upload.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.request

# Allow importing mttn-autosubs-tool modules from repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(REPO_ROOT))

import autosubs_server  # noqa: E402

DEFAULT_CHANNEL_ID = "UCVdGj_QhwAOzwC0_vuEJjTA"
DEFAULT_N8N_GEMINI_WEBHOOK = "https://pihole.tail504823.ts.net/webhook/srt-gemini"
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
SRT_BLOCK_RE = re.compile(
    r"^\s*(\d+)\s*\n"
    r"(\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3})\s*\n"
    r"([\s\S]*?)(?=\n\s*\n|\Z)",
    re.MULTILINE,
)
ISO_DUR_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


@dataclass(frozen=True)
class SrtCue:
  """Single parsed SRT cue."""

  index: int
  timing: str
  text: str


def parse_srt(srt_text: str) -> list[SrtCue]:
  """Parses SRT text into a list of SrtCue blocks."""
  normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").strip()
  if not normalized:
    return []
  cues: list[SrtCue] = []
  for match in SRT_BLOCK_RE.finditer(normalized):
    cues.append(
        SrtCue(
            index=int(match.group(1)),
            timing=match.group(2).strip(),
            text=match.group(3).strip(),
        )
    )
  return cues


def format_srt(cues: list[SrtCue]) -> str:
  """Formats SrtCue blocks back into standard SRT text."""
  blocks = [f"{i}\n{c.timing}\n{c.text}" for i, c in enumerate(cues, start=1)]
  return "\n\n".join(blocks) + ("\n" if blocks else "")


def parse_iso8601_duration(duration: str) -> int:
  """Converts YouTube ISO 8601 duration (e.g. PT3M5S) to total seconds."""
  m = ISO_DUR_RE.match(duration or "")
  if not m:
    return 0
  hours = int(m.group(1) or 0)
  minutes = int(m.group(2) or 0)
  seconds = int(m.group(3) or 0)
  return hours * 3600 + minutes * 60 + seconds


def is_short_video(duration_sec: int, title: str, description: str) -> bool:
  """Matches n8n cross-poster Short filter (<= 185s or #shorts)."""
  if 0 < duration_sec <= 185:
    return True
  haystack = f"{title}\n{description}".lower()
  return "#shorts" in haystack or "#short" in haystack


def load_dotenv_file(env_path: Path) -> None:
  """Loads simple KEY=VALUE lines into os.environ if not already set."""
  if not env_path.is_file():
    return
  for raw_line in env_path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
      continue
    key, _, val = line.partition("=")
    key = key.strip()
    val = val.strip().strip('"').strip("'")
    if key and key not in os.environ:
      os.environ[key] = val


def _yt_dlp_bin() -> str:
  candidate = str(Path(sys.executable).parent / "yt-dlp")
  return candidate if Path(candidate).is_file() else "yt-dlp"


def _node_bin() -> str:
  found = shutil.which("node")
  if found:
    return found
  for candidate in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
    if Path(candidate).is_file():
      return candidate
  return "node"


def get_youtube_service(client_secrets: Path, token_path: Path) -> Any:
  """Authenticates and returns a YouTube Data API v3 service client."""
  from google.auth.transport.requests import Request
  from google.oauth2.credentials import Credentials
  from google_auth_oauthlib.flow import InstalledAppFlow
  from googleapiclient.discovery import build

  creds = None
  if token_path.is_file():
    creds = Credentials.from_authorized_user_file(
        str(token_path), YOUTUBE_SCOPES
    )
  if not creds or not creds.valid:
    if creds and creds.expired and creds.refresh_token:
      creds.refresh(Request())
    else:
      flow = InstalledAppFlow.from_client_secrets_file(
          str(client_secrets), YOUTUBE_SCOPES
      )
      creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
  return build("youtube", "v3", credentials=creds)


def fetch_channel_videos_api(yt: Any, channel_id: str) -> list[dict[str, Any]]:
  """Lists all videos from the channel's uploads playlist via YouTube API."""
  uploads_playlist = (
      "UU" + channel_id[2:] if channel_id.startswith("UC") else channel_id
  )
  video_ids: list[str] = []
  page_token: str | None = None
  while True:
    resp = (
        yt.playlistItems()
        .list(
            part="contentDetails",
            playlistId=uploads_playlist,
            maxResults=50,
            pageToken=page_token,
        )
        .execute()
    )
    for item in resp.get("items", []):
      vid = item.get("contentDetails", {}).get("videoId")
      if vid:
        video_ids.append(vid)
    page_token = resp.get("nextPageToken")
    if not page_token:
      break

  videos: list[dict[str, Any]] = []
  for i in range(0, len(video_ids), 50):
    chunk = video_ids[i : i + 50]
    resp = (
        yt.videos()
        .list(part="snippet,contentDetails", id=",".join(chunk))
        .execute()
    )
    for item in resp.get("items", []):
      snippet = item.get("snippet", {})
      dur_str = item.get("contentDetails", {}).get("duration", "")
      videos.append({
          "id": item["id"],
          "title": snippet.get("title", ""),
          "description": snippet.get("description", ""),
          "published_at": snippet.get("publishedAt", ""),
          "duration_sec": parse_iso8601_duration(dur_str),
      })
  return videos


def fetch_channel_videos_ytdlp(channel_id: str) -> list[dict[str, Any]]:
  """Lists all videos from the channel's /videos tab via yt-dlp."""
  url = f"https://www.youtube.com/channel/{channel_id}/videos"
  cmd = [_yt_dlp_bin(), "--flat-playlist", "--dump-json", url]
  proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
  if proc.returncode != 0:
    raise RuntimeError(f"yt-dlp playlist failed: {proc.stderr.strip()}")
  videos: list[dict[str, Any]] = []
  for line in proc.stdout.splitlines():
    line = line.strip()
    if not line:
      continue
    item = json.loads(line)
    videos.append({
        "id": item["id"],
        "title": item.get("title", ""),
        "description": item.get("description", "") or "",
        "published_at": item.get("upload_date", "") or "",
        "duration_sec": int(item.get("duration") or 0),
    })
  return videos


def get_existing_manual_caption_langs(yt: Any, video_id: str) -> set[str]:
  """Returns language codes of non-ASR captions already on the video."""
  resp = yt.captions().list(part="snippet", videoId=video_id).execute()
  langs: set[str] = set()
  for item in resp.get("items", []):
    snip = item.get("snippet", {})
    if snip.get("trackKind", "").lower() != "asr":
      lang = snip.get("language", "").lower()
      if lang:
        langs.add(lang.split("-")[0])
  return langs


def download_audio_only(video_id: str, tmp_dir: Path) -> Path:
  """Downloads best audio stream for a YouTube video using yt-dlp."""
  url = f"https://www.youtube.com/watch?v={video_id}"
  out_tpl = str(tmp_dir / f"{video_id}.%(ext)s")
  cmd = [
      _yt_dlp_bin(),
      "--js-runtimes",
      f"node:{_node_bin()}",
      "--remote-components",
      "ejs:github",
      "-f",
      "bestaudio/best",
      "--no-playlist",
      "-o",
      out_tpl,
      url,
  ]
  last_err = ""
  for attempt in range(2):
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
      matches = sorted(tmp_dir.glob(f"{video_id}.*"))
      if matches:
        return matches[0]
      last_err = f"yt-dlp produced no audio file for {video_id}"
    else:
      last_err = f"yt-dlp failed for {video_id}: {proc.stderr.strip()}"
    if attempt == 0:
      time.sleep(3)
  raise RuntimeError(last_err)


def _call_n8n_gemini_bilingual(
    webhook_url: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[list[str], list[str]]:
  payload = {
      "systemPrompt": system_prompt,
      "userPrompt": user_prompt,
      "schema": {
          "type": "object",
          "properties": {
              "es": {"type": "array", "items": {"type": "string"}},
              "en": {"type": "array", "items": {"type": "string"}},
          },
          "required": ["es", "en"],
      },
      "temperature": 0.2,
      "preferModel": "flash",
  }
  req = urllib.request.Request(
      webhook_url,
      data=json.dumps(payload).encode("utf-8"),
      headers={"Content-Type": "application/json"},
      method="POST",
  )
  with urllib.request.urlopen(req, timeout=120) as resp:
    data = json.loads(resp.read().decode("utf-8"))
  if not data.get("ok"):
    raise RuntimeError(f"n8n Gemini webhook error: {data}")
  return list(data["data"]["es"]), list(data["data"]["en"])


_GEMINI_LOCK = threading.Lock()
_GEMINI_LAST_CALL = 0.0
_GEMINI_MIN_INTERVAL = 4.2
_EXHAUSTED_GEMINI_MODELS: set[str] = set()


def _throttle_gemini() -> None:
  global _GEMINI_LAST_CALL
  with _GEMINI_LOCK:
    now = time.monotonic()
    wait = _GEMINI_MIN_INTERVAL - (now - _GEMINI_LAST_CALL)
    if wait > 0:
      time.sleep(wait)
    _GEMINI_LAST_CALL = time.monotonic()


def _parse_retry_delay(msg: str, default: float = 15.0) -> float:
  m = re.search(r"retry in (\d+(?:\.\d+)?)s", msg, re.IGNORECASE)
  if m:
    return min(float(m.group(1)) + 2.0, 70.0)
  return default


def _call_direct_gemini_bilingual(
    client: Any,
    model_name: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[list[str], list[str]]:
  from google.genai import types

  candidates = [model_name]
  for fb in ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"):
    if fb not in candidates:
      candidates.append(fb)

  last_exc: Exception | None = None
  for candidate in candidates:
    if candidate in _EXHAUSTED_GEMINI_MODELS:
      continue
    max_attempts = 4
    for attempt in range(max_attempts):
      _throttle_gemini()
      try:
        resp = client.models.generate_content(
            model=candidate,
            contents=f"{system_prompt}\n\n{user_prompt}",
            config=types.GenerateContentConfig(
                temperature=0.2,
                response_mime_type="application/json",
                response_schema={
                    "type": "object",
                    "properties": {
                        "es": {"type": "array", "items": {"type": "string"}},
                        "en": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["es", "en"],
                },
            ),
        )
        parsed = json.loads(resp.text or "{}")
        return list(parsed["es"]), list(parsed["en"])
      except Exception as exc:
        last_exc = exc
        msg = str(exc)
        err_name = type(exc).__name__
        if "PerDay" in msg:
          _EXHAUSTED_GEMINI_MODELS.add(candidate)
          print(f"  [Gemini] {candidate} hit daily quota; trying next model.")
          break
        retryable = (
            "429" in msg
            or "503" in msg
            or "504" in msg
            or "500" in msg
            or "DEADLINE_EXCEEDED" in msg
            or "timeout" in msg.lower()
            or "Timeout" in err_name
            or "JSONDecodeError" in err_name
        )
        if retryable and attempt < max_attempts - 1:
          delay = (
              _parse_retry_delay(msg, default=15.0 * (attempt + 1))
              if "429" in msg
              else 4.0 * (attempt + 1)
          )
          print(
              f"  [Gemini] {candidate} ({err_name}) retry {attempt + 1} "
              f"in {delay:.0f}s..."
          )
          time.sleep(delay)
          continue
        print(f"  [Gemini] {candidate} failed ({err_name}: {msg[:120]})")
        break
  assert last_exc is not None
  raise last_exc


def polish_and_translate_srt(
    raw_srt: str,
    title: str,
    description: str,
    *,
    gemini_client: Any = None,
    gemini_model: str = "gemini-3.5-flash-lite",
    n8n_webhook: str = "",
    chunk_size: int = 30,
    max_workers: int = 2,
) -> tuple[str, str]:
  """Polishes Spanish cues and translates to English in one concurrent pass."""
  cues = parse_srt(raw_srt)
  if not cues:
    return raw_srt, ""

  system_prompt = (
      "You are a bilingual subtitle editor for La Matatena, a Mexican "
      "board-game YouTube channel. For each input Spanish cue, return:\n"
      "1. `es`: polished Spanish fixing only Whisper errors, proper nouns, "
      "publisher names, and board-game titles using the metadata below.\n"
      "2. `en`: natural, idiomatic English translation for board gamers, "
      "keeping official English game titles and hobby terms (meeples, "
      "deckbuilding, worker placement, eurogame, etc.).\n"
      f"Video Title: {title}\n"
      f"Video Description (excerpt): {description[:800]}"
  )

  def _run_batch(batch: list[SrtCue]) -> tuple[list[SrtCue], list[SrtCue]]:
    texts = [c.text for c in batch]
    user_prompt = (
        f"Return JSON with `es` and `en`, each containing EXACTLY "
        f"{len(texts)} strings one-for-one in the exact same order (do NOT "
        "merge or split cues). Keep each cue concise (<= 42 chars/line, "
        "max 2 lines using \\n).\n\n"
        f"INPUT CUES JSON:\n{json.dumps(texts, ensure_ascii=False)}"
    )
    if gemini_client is not None:
      es_texts, en_texts = _call_direct_gemini_bilingual(
          gemini_client, gemini_model, system_prompt, user_prompt
      )
    elif n8n_webhook:
      es_texts, en_texts = _call_n8n_gemini_bilingual(
          n8n_webhook, system_prompt, user_prompt
      )
    else:
      raise RuntimeError("No Gemini backend configured")

    if len(es_texts) != len(batch) or len(en_texts) != len(batch):
      if len(batch) > 1:
        mid = len(batch) // 2
        es1, en1 = _run_batch(batch[:mid])
        es2, en2 = _run_batch(batch[mid:])
        return es1 + es2, en1 + en2
      es_texts = [es_texts[0]] if es_texts else [batch[0].text]
      en_texts = [en_texts[0]] if en_texts else [batch[0].text]
    es_out = [
        SrtCue(o.index, o.timing, str(t).strip() or o.text)
        for o, t in zip(batch, es_texts)
    ]
    en_out = [
        SrtCue(o.index, o.timing, str(t).strip() or o.text)
        for o, t in zip(batch, en_texts)
    ]
    return es_out, en_out

  batches = [
      cues[start : start + chunk_size]
      for start in range(0, len(cues), chunk_size)
  ]
  es_all: list[SrtCue] = []
  en_all: list[SrtCue] = []
  with ThreadPoolExecutor(max_workers=max_workers) as pool:
    for es_b, en_b in pool.map(_run_batch, batches):
      es_all.extend(es_b)
      en_all.extend(en_b)
  return format_srt(es_all), format_srt(en_all)


def upload_caption(
    yt: Any,
    video_id: str,
    srt_path: Path,
    language: str,
    name: str,
    is_draft: bool = False,
) -> None:
  """Uploads an SRT file to YouTube via captions.insert."""
  from googleapiclient.http import MediaFileUpload

  body = {
      "snippet": {
          "videoId": video_id,
          "language": language,
          "name": name,
          "isDraft": is_draft,
      }
  }
  media = MediaFileUpload(str(srt_path), mimetype="application/x-subrip")
  yt.captions().insert(part="snippet", body=body, media_body=media).execute()


def is_quota_exceeded_error(exc: Exception) -> bool:
  """Checks whether a Google API HttpError is a daily quota error."""
  msg = str(exc)
  return "quotaExceeded" in msg or "rateLimitExceeded" in msg


def load_state(state_path: Path) -> dict[str, Any]:
  if state_path.is_file():
    return json.loads(state_path.read_text(encoding="utf-8"))
  return {"videos": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
  state_path.parent.mkdir(parents=True, exist_ok=True)
  state_path.write_text(
      json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
  )


def build_arg_parser() -> argparse.ArgumentParser:
  p = argparse.ArgumentParser(
      description="Batch-generate ES/EN subtitles for @LaMatatenaBG on YouTube."
  )
  p.add_argument("--channel-id", default=DEFAULT_CHANNEL_ID)
  p.add_argument("--out-dir", default=str(REPO_ROOT / "youtube_subs_out"))
  p.add_argument(
      "--client-secrets",
      default=os.getenv("YOUTUBE_CLIENT_SECRETS", "client_secret.json"),
  )
  p.add_argument("--token", default="")
  p.add_argument("--gemini-model", default="gemini-3.5-flash-lite")
  p.add_argument("--n8n-gemini-webhook", default=DEFAULT_N8N_GEMINI_WEBHOOK)
  p.add_argument("--model-id", default=None, help="AutoSubs Whisper model id")
  p.add_argument("--dialect", default="neutro")
  p.add_argument("--domain", default="juegos_mesa")
  p.add_argument("--preset", default="youtube_16_9")
  p.add_argument("--limit", type=int, default=0, help="Max videos to process")
  p.add_argument("--video-id", default="", help="Process one video ID only")
  p.add_argument(
      "--include-shorts",
      action="store_true",
      help="Include Shorts (<=185s or #shorts)",
  )
  p.add_argument("--dry-run", action="store_true")
  p.add_argument("--no-upload", action="store_true")
  p.add_argument("--skip-gemini", action="store_true")
  p.add_argument(
      "--transcribe-only",
      action="store_true",
      help="Only download audio and save Whisper .raw.es.srt (skip Gemini & upload)",
  )
  p.add_argument("--draft", action="store_true", help="Upload as draft")
  return p


def main() -> int:
  args = build_arg_parser().parse_args()
  out_dir = Path(args.out_dir).expanduser().resolve()
  out_dir.mkdir(parents=True, exist_ok=True)

  load_dotenv_file(REPO_ROOT / ".env")
  load_dotenv_file(out_dir / ".env")

  client_secrets_path = Path(args.client_secrets).expanduser()
  token_path = (
      Path(args.token).expanduser().resolve()
      if args.token
      else out_dir / "youtube_token.json"
  )
  yt = None
  if client_secrets_path.is_file() or token_path.is_file():
    yt = get_youtube_service(client_secrets_path, token_path)
  else:
    print(
        "No YouTube OAuth client_secret.json found; using yt-dlp discovery "
        "and saving .srt files locally for YouTube Studio upload."
    )

  gemini_client = None
  n8n_webhook = ""
  if not args.skip_gemini and not args.transcribe_only and not args.dry_run:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if api_key:
      from google import genai
      from google.genai import types

      gemini_client = genai.Client(
          api_key=api_key,
          http_options=types.HttpOptions(timeout=120000),
      )
    else:
      n8n_webhook = args.n8n_gemini_webhook

  if yt is not None and not args.transcribe_only:
    try:
      videos = fetch_channel_videos_api(yt, args.channel_id)
    except Exception as exc:
      if is_quota_exceeded_error(exc):
        print(
            "YouTube API quota exceeded during listing; falling back to "
            "yt-dlp channel discovery."
        )
        videos = fetch_channel_videos_ytdlp(args.channel_id)
      else:
        raise
  else:
    videos = fetch_channel_videos_ytdlp(args.channel_id)
  if args.video_id:
    videos = [v for v in videos if v["id"] == args.video_id]

  if not args.include_shorts:
    videos = [
        v
        for v in videos
        if not is_short_video(v["duration_sec"], v["title"], v["description"])
    ]

  if args.limit > 0:
    videos = videos[: args.limit]

  print(f"Found {len(videos)} target video(s).")
  if args.dry_run:
    for v in videos:
      existing = (
          sorted(get_existing_manual_caption_langs(yt, v["id"]))
          if yt is not None
          else ["unknown (no API)"]
      )
      print(
          f"  {v['id']} ({v['duration_sec']}s) | existing={existing} | "
          f"{v['title']}"
      )
    return 0

  state_path = out_dir / "state.json"
  state = load_state(state_path)
  quota_hit = False
  pending_uploads: list[str] = []
  backend_kwargs = {
      "gemini_client": gemini_client,
      "gemini_model": args.gemini_model,
      "n8n_webhook": n8n_webhook,
  }

  for idx, v in enumerate(videos, start=1):
    vid = v["id"]
    v_state = state["videos"].setdefault(vid, {"title": v["title"]})
    v_dir = out_dir / vid
    v_dir.mkdir(parents=True, exist_ok=True)
    raw_es_srt = v_dir / f"{vid}.raw.es.srt"
    es_srt = v_dir / f"{vid}.es.srt"
    en_srt = v_dir / f"{vid}.en.srt"

    print(f"\n[{idx}/{len(videos)}] {vid} — {v['title']}")
    existing = (
        set(v_state.get("uploaded_langs", []))
        if (yt is None or quota_hit or args.transcribe_only)
        else get_existing_manual_caption_langs(yt, vid)
    )
    need_es = "es" not in existing
    need_en = "en" not in existing
    if not need_es and not need_en:
      print("  Already has manual ES and EN captions. Skipping.")
      continue

    if args.transcribe_only and (raw_es_srt.is_file() or (es_srt.is_file() and en_srt.is_file())):
      print("  Already transcribed locally. Skipping.")
      continue

    if not es_srt.is_file() or not en_srt.is_file():
      if not raw_es_srt.is_file():
        with tempfile.TemporaryDirectory(prefix=f"yt_{vid}_") as tmp:
          try:
            audio_path = download_audio_only(vid, Path(tmp))
          except Exception as exc:
            print(f"  Audio download failed for {vid}: {exc}", file=sys.stderr)
            v_state["error"] = f"download_failed: {exc}"
            save_state(state_path, state)
            continue
          rc = autosubs_server.run_cli_transcription(
              media_file=str(audio_path),
              output_path=str(raw_es_srt),
              fmt="srt",
              model_id=args.model_id,
              domain=args.domain,
              dialect=args.dialect,
              preset_id=args.preset,
          )
          if rc != 0 or not raw_es_srt.is_file():
            print(f"  Transcription failed for {vid}", file=sys.stderr)
            v_state["error"] = "transcription_failed"
            save_state(state_path, state)
            continue
          v_state.pop("error", None)
          v_state["raw_es_srt"] = str(raw_es_srt)
          save_state(state_path, state)

      if args.transcribe_only:
        continue

      raw_text = raw_es_srt.read_text(encoding="utf-8")
      if not args.skip_gemini and (not es_srt.is_file() or (need_en and not en_srt.is_file())):
        try:
          polished_es, translated_en = polish_and_translate_srt(
              raw_text, v["title"], v["description"], **backend_kwargs
          )
          if not es_srt.is_file():
            es_srt.write_text(polished_es, encoding="utf-8")
          if need_en and not en_srt.is_file() and translated_en:
            en_srt.write_text(translated_en, encoding="utf-8")
        except Exception as exc:
          print(f"  Gemini bilingual pass fallback ({exc}); using raw ES SRT.")
          if not es_srt.is_file():
            es_srt.write_text(raw_text, encoding="utf-8")
      elif not es_srt.is_file():
        es_srt.write_text(raw_text, encoding="utf-8")

    v_state["es_srt"] = str(es_srt)
    if en_srt.is_file():
      v_state["en_srt"] = str(en_srt)
    save_state(state_path, state)

    if yt is None or args.no_upload or quota_hit:
      if need_es:
        pending_uploads.append(f"{vid}:es:{es_srt}")
      if need_en and en_srt.is_file():
        pending_uploads.append(f"{vid}:en:{en_srt}")
      continue

    for lang, label, path_obj, needed in (
        ("es", "Español", es_srt, need_es),
        ("en", "English", en_srt, need_en),
    ):
      if not needed or not path_obj.is_file():
        continue
      try:
        upload_caption(yt, vid, path_obj, lang, label, is_draft=args.draft)
        uploaded = set(v_state.get("uploaded_langs", []))
        uploaded.add(lang)
        v_state["uploaded_langs"] = sorted(uploaded)
        save_state(state_path, state)
        print(f"  Uploaded {lang} captions.")
      except Exception as exc:
        if is_quota_exceeded_error(exc):
          print("  YouTube API daily quota exceeded! Switching to local-only.")
          quota_hit = True
          pending_uploads.append(f"{vid}:{lang}:{path_obj}")
        else:
          print(f"  Upload failed for {vid} ({lang}): {exc}", file=sys.stderr)
          v_state[f"upload_error_{lang}"] = str(exc)
          save_state(state_path, state)

  if pending_uploads:
    print("\nPending local SRTs for YouTube Studio upload:")
    for item in pending_uploads:
      print(f"  {item}")
    return 2 if quota_hit else 0
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
