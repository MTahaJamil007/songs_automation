import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path
from queue import Empty, Queue
from typing import Any

try:
    from dotenv import load_dotenv
except Exception:
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
WORKSPACE_DIR = PROJECT_ROOT / "workspace"
AUDIO_DIR = WORKSPACE_DIR / "audio"
IMAGES_DIR = WORKSPACE_DIR / "images"
VIDEOS_DIR = WORKSPACE_DIR / "videos"
HOTFOLDER_DIR = WORKSPACE_DIR / "hotfolder"
PROJECTS_DIR = WORKSPACE_DIR / "projects"
UNMATCHED_DIR = HOTFOLDER_DIR / "_unmatched"

SUBTITLE_GAP_SECONDS = 0.45
SUBTITLE_MAX_CHARS = 38
SILENCE_MEAN_VOLUME_DB = -50.0
DURATION_TOLERANCE_SECONDS = 2.0
BLANK_BRIGHTNESS_LOW = 3.0
BLANK_BRIGHTNESS_HIGH = 252.0
MIN_AUDIO_DURATION_SECONDS = 5.0
TRANSCRIPT_MIN_COVERAGE_RATIO = 0.30
RETRYABLE_STATUS_CODES = {429, 500, 502, 503}
GEMINI_RETRY_DELAYS_SECONDS = [1, 3, 8]
MAX_STAGE_RETRIES = 4
STAGE_RETRY_DELAY_SECONDS = [20, 45, 90, 180]
BACKGROUND_FADE_SECONDS = 1.0
BACKGROUND_MIN_CLIPS = 2
BACKGROUND_MAX_CLIPS = 3

for directory in [AUDIO_DIR, IMAGES_DIR, VIDEOS_DIR, HOTFOLDER_DIR, PROJECTS_DIR, UNMATCHED_DIR]:
    directory.mkdir(parents=True, exist_ok=True)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - [%(levelname)s] - %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(PROJECT_ROOT / "watcher.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("SynthGrid-Watcher")

dotenv_path = BACKEND_DIR / ".env"
if dotenv_path.exists():
    load_dotenv(dotenv_path)
    logger.info("Loaded environment config from %s", dotenv_path)
else:
    logger.warning("No backend/.env file found. Falling back to process environment.")

sys.path.append(str(BACKEND_DIR))
import database


@dataclass(frozen=True)
class EngineRuntime:
    ffmpeg: str
    ffprobe: str
    video_encoder: str


RUNTIME: EngineRuntime | None = None


class EngineConfigurationError(RuntimeError):
    pass


class NeedsReviewError(RuntimeError):
    pass


class PipelineStage(str, Enum):
    INGEST = "ingest"
    TRANSCRIBE = "transcribe"
    RENDER = "render"
    QUALITY = "quality"


@dataclass(frozen=True)
class IngestTask:
    project_id: int
    source_path: str


@dataclass(frozen=True)
class ProjectTask:
    project_id: int


@dataclass(frozen=True)
class ProjectArtifacts:
    folder_path: Path
    audio_path: Path
    thumbnail_path: Path
    lyrics_path: Path
    ass_path: Path
    output_video_path: Path
    manifest_path: Path


def build_artifacts(project_id: int) -> ProjectArtifacts:
    project = database.get_project(project_id)
    if not project:
        folder = PROJECTS_DIR / f"{project_id}_song"
    else:
        folder = Path(database.ensure_project_folder(project))
    return ProjectArtifacts(
        folder_path=folder,
        audio_path=folder / "audio.mp3",
        thumbnail_path=folder / "thumbnail.png",
        lyrics_path=folder / "lyrics.txt",
        ass_path=folder / "subtitles.ass",
        output_video_path=folder / "video.mp4",
        manifest_path=folder / "manifest.json",
    )


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise EngineConfigurationError(f"{name} must be an integer, got {value!r}.") from exc


def resolve_audio_artifact(project: dict[str, Any], prefer_recorded: bool = True) -> Path | None:
    """Resolve the best available audio path for a project from durable state."""
    project_id = int(project["id"])
    candidates: list[str] = []

    recorded_path = project.get("audio_file_path")
    if recorded_path:
        candidates.append(str(recorded_path))

    processed = database.get_processed_file_for_project(project_id)
    if processed and processed.get("moved_audio_path"):
        candidates.append(str(processed["moved_audio_path"]))

    artifacts = build_artifacts(project_id)
    candidates.append(str(artifacts.folder_path / "audio.mp3"))
    for ext in [".wav", ".m4a", ".ogg"]:
        candidates.append(str(artifacts.folder_path / f"audio{ext}"))

    for ext in [".mp3", ".wav", ".m4a", ".ogg"]:
        candidates.append(str(AUDIO_DIR / f"synthgrid_{project_id}{ext}"))

    ordered = candidates if prefer_recorded else list(reversed(candidates))
    for candidate in ordered:
        path = Path(candidate)
        if path.exists():
            return path
    return None


def send_notification(title: str, message: str) -> None:
    """Send an OS notification when plyer is installed; notification failure is non-critical."""
    try:
        from plyer import notification

        notification.notify(title=title, message=message, app_name="SynthGrid", timeout=5)
    except Exception as exc:
        logger.debug("OS notification skipped: %s", exc)


def _candidate_executable_paths(cmd_name: str) -> list[str]:
    env_ffmpeg = os.environ.get("FFMPEG_PATH", "").strip()
    candidates: list[str] = []
    exe_name = f"{cmd_name}.exe" if os.name == "nt" else cmd_name

    if env_ffmpeg:
        env_path = Path(env_ffmpeg)
        if env_path.is_file() and env_path.name.lower() == exe_name.lower():
            candidates.append(str(env_path))
        elif env_path.is_dir():
            candidates.append(str(env_path / exe_name))

    found = shutil.which(exe_name) or shutil.which(cmd_name)
    if found:
        candidates.append(found)
    return candidates


def resolve_executable(cmd_name: str) -> str:
    """Resolve ffmpeg/ffprobe from FFMPEG_PATH or PATH and verify it starts."""
    for candidate in _candidate_executable_paths(cmd_name):
        try:
            result = subprocess.run(
                [candidate, "-version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            if result.returncode == 0:
                return candidate
        except Exception:
            continue
    raise EngineConfigurationError(
        f"{cmd_name} not found - set FFMPEG_PATH in backend/.env to the folder containing {cmd_name}.exe"
    )


def probe_video_encoder(ffmpeg_bin: str) -> str:
    """Select a safe H.264 encoder for this machine.

    The target machine is CPU-only. Default to libx264 unless an explicit override is set.
    """
    forced = os.environ.get("FFMPEG_ENCODER", "").strip()
    if forced:
        return forced

    result = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-encoders"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    encoders = f"{result.stdout}\n{result.stderr}"
    if "h264_nvenc" in encoders or "h264_qsv" in encoders or "hevc_videotoolbox" in encoders:
        logger.info("Hardware encoders are visible in ffmpeg, but CPU-safe libx264 remains the default.")
    return "libx264"


def validate_runtime() -> EngineRuntime:
    """Validate engine dependencies at startup instead of failing mid-project."""
    try:
        from google import genai as _genai  # noqa: F401
    except Exception as exc:
        raise EngineConfigurationError(
            "google-genai is not installed in the Engine environment. "
            "Install engine/requirements-engine.txt into engine/venv311."
        ) from exc

    ffmpeg = resolve_executable("ffmpeg")
    ffprobe = resolve_executable("ffprobe")
    encoder = probe_video_encoder(ffmpeg)
    logger.info("Engine runtime validated. ffmpeg=%s ffprobe=%s encoder=%s", ffmpeg, ffprobe, encoder)
    return EngineRuntime(ffmpeg=ffmpeg, ffprobe=ffprobe, video_encoder=encoder)


def get_runtime() -> EngineRuntime:
    global RUNTIME
    if RUNTIME is None:
        RUNTIME = validate_runtime()
    return RUNTIME


def fail_project(project_id: int, message: str) -> None:
    logger.error(message)
    database.update_project_status(project_id, "failed", error_log=message)
    send_notification("SynthGrid Render Failed", f"Project {project_id} failed. See Dashboard details.")


def run_checked(cmd: list[str], cwd: Path | None = None, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    """Run a subprocess and raise with stderr when it fails."""
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}\n{result.stderr}")
    return result


def ffprobe_json(path: str | Path) -> dict[str, Any]:
    runtime = get_runtime()
    result = run_checked(
        [
            runtime.ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=30,
    )
    return json.loads(result.stdout)


def get_audio_duration(audio_path: str | Path) -> float:
    """Measure audio duration with ffprobe; callers must stop if this fails."""
    probe = ffprobe_json(audio_path)
    duration = probe.get("format", {}).get("duration")
    if duration is None:
        raise RuntimeError(f"ffprobe did not report a duration for {audio_path}")
    return float(duration)


def _exception_status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def _is_retryable_gemini_error(exc: Exception) -> bool:
    status_code = _exception_status_code(exc)
    if status_code is not None:
        return status_code in RETRYABLE_STATUS_CODES
    error_name = exc.__class__.__name__.lower()
    return any(token in error_name for token in ("timeout", "connection", "temporarilyunavailable"))


def run_gemini_with_retry(action: Any) -> Any:
    last_error: Exception | None = None
    for attempt, delay in enumerate([0, *GEMINI_RETRY_DELAYS_SECONDS], start=1):
        if delay:
            time.sleep(delay)
        try:
            return action()
        except Exception as exc:
            last_error = exc
            if attempt > len(GEMINI_RETRY_DELAYS_SECONDS) or not _is_retryable_gemini_error(exc):
                raise
            logger.warning("Retryable Gemini error on attempt %s: %s", attempt, exc)
    raise RuntimeError(f"Gemini call failed after retries: {last_error}")


def _retry_delay_seconds(retry_count: int) -> int:
    if retry_count <= 0:
        return STAGE_RETRY_DELAY_SECONDS[0]
    index = min(retry_count - 1, len(STAGE_RETRY_DELAY_SECONDS) - 1)
    return STAGE_RETRY_DELAY_SECONDS[index]


def _stage_label(stage: PipelineStage) -> str:
    return stage.value


def _status_for_stage(stage: PipelineStage) -> str:
    if stage in {PipelineStage.INGEST, PipelineStage.TRANSCRIBE, PipelineStage.RENDER}:
        return "video_processing"
    return "quality_review"


def _is_transient_pipeline_error(exc: Exception) -> bool:
    message = str(exc).lower()
    if isinstance(exc, FileNotFoundError):
        return False
    transient_tokens = (
        "timeout",
        "timed out",
        "connection",
        "temporarily unavailable",
        "rate limit",
        "resource busy",
        "try again",
        "broken pipe",
        "deadlock",
    )
    if any(token in message for token in transient_tokens):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code in {429, 500, 502, 503}:
        return True
    return False


def _is_permanent_pipeline_error(exc: Exception) -> bool:
    message = str(exc).lower()
    permanent_tokens = (
        "api key",
        "invalid",
        "permission",
        "not installed",
        "missing dependency",
        "unsupported",
        "bad request",
        "not found",
        "no such file",
        "module not found",
    )
    return any(token in message for token in permanent_tokens)


def _project_retry_source(project: dict[str, Any], task: IngestTask | ProjectTask, stage: PipelineStage) -> str | None:
    if stage == PipelineStage.INGEST and isinstance(task, IngestTask):
        return task.source_path
    return str(project.get("audio_file_path") or "") or None


def _record_success(project_id: int) -> None:
    database.clear_retry_state(project_id)


def _lower_text(value: Any) -> str:
    return str(value or "").lower()


def _ass_color(hex_rgb: str) -> str:
    raw = hex_rgb.lstrip("#")
    if len(raw) != 6:
        return "&H00FFFFFF"
    return f"&H00{raw[4:6]}{raw[2:4]}{raw[0:2]}"


SUBTITLE_PRESETS: dict[str, dict[str, Any]] = {
    "aurora": {
        "font": "Outfit",
        "size": 56,
        "preview_size": 34,
        "primary": "#f8fafc",
        "secondary": "#22d3ee",
        "outline": "#111827",
        "preview_primary": "#cbd5e1",
        "preview_secondary": "#64748b",
        "outline_width": 3.0,
        "preview_outline_width": 2.0,
        "margin_v": 182,
        "preview_margin_v": 252,
    },
    "ember": {
        "font": "Montserrat SemiBold",
        "size": 58,
        "preview_size": 34,
        "primary": "#fff7ed",
        "secondary": "#fb923c",
        "outline": "#1c1917",
        "preview_primary": "#fed7aa",
        "preview_secondary": "#a16207",
        "outline_width": 3.5,
        "preview_outline_width": 2.0,
        "margin_v": 178,
        "preview_margin_v": 246,
    },
    "mono": {
        "font": "Aptos",
        "size": 54,
        "preview_size": 32,
        "primary": "#f8fafc",
        "secondary": "#cbd5e1",
        "outline": "#0f172a",
        "preview_primary": "#94a3b8",
        "preview_secondary": "#475569",
        "outline_width": 2.5,
        "preview_outline_width": 1.6,
        "margin_v": 186,
        "preview_margin_v": 250,
    },
}


VISUALIZER_STYLES: dict[str, dict[str, Any]] = {
    "waves": {
        "filter": "showwaves=s=1920x120:mode=cline:colors=0x06b6d4@0.70:rate=30",
        "height": 120,
        "y": 960,
    },
    "radial": {
        "filter": "avectorscope=s=1920x120:mode=line:rate=30:colors=0xf472b6@0.68",
        "height": 120,
        "y": 960,
    },
    "minimal": {
        "filter": "showwaves=s=1920x92:mode=point:colors=0xe2e8f0@0.30:rate=30",
        "height": 92,
        "y": 988,
    },
}


def select_caption_preset(project: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    text = " ".join([_lower_text(project.get("genre")), _lower_text(project.get("topic_prompt")), _lower_text(project.get("title"))])
    if any(token in text for token in ("metal", "rock", "punk", "aggressive", "hard")):
        return "ember", SUBTITLE_PRESETS["ember"]
    if any(token in text for token in ("acoustic", "folk", "lo-fi", "lofi", "mellow", "soft", "chill")):
        return "mono", SUBTITLE_PRESETS["mono"]
    if any(token in text for token in ("trap", "synth", "cyber", "electronic", "dance", "pop", "urban")):
        return "aurora", SUBTITLE_PRESETS["aurora"]
    preset_name = ["aurora", "ember", "mono"][int(project["id"]) % 3]
    return preset_name, SUBTITLE_PRESETS[preset_name]


def select_visualizer_style(project: dict[str, Any]) -> str:
    text = " ".join([_lower_text(project.get("genre")), _lower_text(project.get("topic_prompt")), _lower_text(project.get("title"))])
    if any(token in text for token in ("metal", "rock", "punk", "aggressive", "hard")):
        return "radial"
    if any(token in text for token in ("acoustic", "folk", "lo-fi", "lofi", "mellow", "soft", "chill")):
        return "minimal"
    if any(token in text for token in ("trap", "synth", "cyber", "electronic", "dance", "pop", "urban")):
        return "waves"
    return ["waves", "radial", "minimal"][int(project["id"]) % 3]


def _http_json(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> Any:
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _download_binary(url: str, output_path: Path, headers: dict[str, str] | None = None, timeout: int = 60) -> None:
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response, open(output_path, "wb") as handle:
        shutil.copyfileobj(response, handle)


def _slug_token(value: str, fallback: str = "clip") -> str:
    token = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return token[:40].strip("-") or fallback


def _extract_text_response(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    chunks: list[str] = []
    for candidate in getattr(response, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", []) or []:
            part_text = getattr(part, "text", None)
            if part_text:
                chunks.append(part_text)
    return "\n".join(chunks).strip()


def derive_background_keywords(project: dict[str, Any]) -> list[str]:
    fallback_tokens = re.split(r"[^a-z0-9]+", f"{project.get('genre', '')} {project.get('topic_prompt', '')}")
    fallback = [token for token in fallback_tokens if len(token) > 3]
    fallback = list(dict.fromkeys(fallback))[:6]

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return fallback[:6] or ["neon", "city", "night"]

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash")
        prompt = (
            "Return 3 to 6 short visual keywords for stock video search. "
            "Use only comma-separated nouns or noun phrases. No numbering, no markdown.\n"
            f"Genre: {project.get('genre')}\n"
            f"Topic: {project.get('topic_prompt')}\n"
        )
        response = run_gemini_with_retry(
            lambda: client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.2),
            )
        )
        text = _extract_text_response(response)
        keywords: list[str] = []
        for chunk in re.split(r"[,;\n]+", text):
            token = chunk.strip().strip("-*• ").strip("\"'")
            if token and token not in keywords:
                keywords.append(token)
        return keywords[:6] or fallback[:6] or ["neon", "city", "night"]
    except Exception as exc:
        logger.warning("Background keyword generation failed; using fallback keywords: %s", exc)
        return fallback[:6] or ["neon", "city", "night"]


def _segment_breakpoints(lines_data: list[list[dict[str, Any]]], total_duration: float) -> list[float]:
    if total_duration <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    ends = sorted({round(float(words[-1]["end"]), 3) for words in lines_data if words})
    if len(ends) < 2:
        first = total_duration / 3
        second = total_duration * 2 / 3
        return [0.0, first, second, total_duration]

    targets = [total_duration / 3, total_duration * 2 / 3]
    breaks = [0.0]
    min_gap = max(6.0, total_duration * 0.12)
    for target in targets:
        chosen = min(ends, key=lambda value: abs(value - target))
        if chosen <= breaks[-1] + min_gap:
            candidates = [value for value in ends if value > breaks[-1] + min_gap and value < total_duration - min_gap]
            if candidates:
                chosen = min(candidates, key=lambda value: abs(value - target))
        breaks.append(float(chosen))
    breaks.append(total_duration)
    if breaks[1] >= breaks[2]:
        midpoint = total_duration / 2
        breaks[1] = min(midpoint - 1.0, total_duration * 0.35)
        breaks[2] = max(midpoint + 1.0, total_duration * 0.65)
    return breaks


def _search_pexels_videos(api_key: str, query: str, per_page: int = 3) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({"query": query, "per_page": per_page, "orientation": "landscape"})
    data = _http_json(f"https://api.pexels.com/videos/search?{qs}", headers={"Authorization": api_key})
    return list(data.get("videos", []) or [])


def _search_pixabay_videos(api_key: str, query: str, per_page: int = 3) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({"key": api_key, "q": query, "per_page": per_page, "safesearch": "true"})
    data = _http_json(f"https://pixabay.com/api/videos/?{qs}")
    return list(data.get("hits", []) or [])


def _pick_pexels_video_url(video: dict[str, Any]) -> str | None:
    files = list(video.get("video_files", []) or [])
    if not files:
        return None
    files.sort(key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0), reverse=True)
    for item in files:
        link = item.get("link")
        if link:
            return str(link)
    return None


def _pick_pixabay_video_url(video: dict[str, Any]) -> str | None:
    sources = video.get("videos", {}) or {}
    for size_name in ("large", "medium", "small", "tiny"):
        source = sources.get(size_name) or {}
        if source.get("url"):
            return str(source["url"])
    return None


def _download_stock_clips(project: dict[str, Any], keywords: list[str], background_dir: Path) -> list[dict[str, Any]]:
    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not pexels_key and not pixabay_key:
        return []

    background_dir.mkdir(parents=True, exist_ok=True)
    clip_records: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    queries = keywords[: max(BACKGROUND_MAX_CLIPS, BACKGROUND_MIN_CLIPS)]
    if not queries:
        queries = [_slug_token(str(project.get("genre") or "music")), _slug_token(str(project.get("topic_prompt") or "night"))]

    for keyword in queries:
        candidates: list[tuple[str, str, str]] = []
        if pexels_key:
            for video in _search_pexels_videos(pexels_key, keyword):
                url = _pick_pexels_video_url(video)
                if url and url not in seen_urls:
                    candidates.append(("pexels", url, keyword))
                    break
        if pixabay_key:
            for video in _search_pixabay_videos(pixabay_key, keyword):
                url = _pick_pixabay_video_url(video)
                if url and url not in seen_urls:
                    candidates.append(("pixabay", url, keyword))
                    break

        if not candidates:
            continue

        provider, url, chosen_keyword = candidates[0]
        seen_urls.add(url)
        raw_path = background_dir / f"{len(clip_records) + 1}_{provider}_{_slug_token(chosen_keyword)}.mp4"
        try:
            _download_binary(url, raw_path)
            clip_records.append(
                {
                    "provider": provider,
                    "keyword": chosen_keyword,
                    "source_url": url,
                    "raw_path": str(raw_path),
                }
            )
        except Exception as exc:
            logger.warning("Failed downloading stock clip for %s (%s): %s", chosen_keyword, provider, exc)

        if len(clip_records) >= BACKGROUND_MAX_CLIPS:
            break

    return clip_records


def _normalize_clip(project_id: int, source_path: str, output_path: Path) -> None:
    runtime = get_runtime()
    run_checked(
        [
            runtime.ffmpeg,
            "-y",
            "-i",
            source_path,
            "-vf",
            "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=30,format=yuv420p",
            "-an",
            "-c:v",
            runtime.video_encoder if runtime.video_encoder != "libx264" else "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(output_path),
        ],
        timeout=None,
    )


def _build_stock_background_video(
    project: dict[str, Any],
    lines_data: list[list[dict[str, Any]]],
    duration: float,
    fallback_thumbnail: Path,
) -> tuple[Path, dict[str, Any]]:
    try:
        project_id = int(project["id"])
        background_dir = Path(database.ensure_project_folder(project)) / "background"
        background_dir.mkdir(parents=True, exist_ok=True)
        keywords = derive_background_keywords(project)
        clip_records = _download_stock_clips(project, keywords, background_dir)
        if len(clip_records) < BACKGROUND_MIN_CLIPS:
            raise RuntimeError("insufficient stock clips")

        selected_records = clip_records[: min(len(clip_records), BACKGROUND_MAX_CLIPS)]
        if len(selected_records) == 2:
            segment_durations = [max(10.0, duration / 2), max(10.0, duration / 2)]
        else:
            breakpoints = _segment_breakpoints(lines_data, duration)
            segment_durations = [
                max(8.0, breakpoints[1] - breakpoints[0]),
                max(8.0, breakpoints[2] - breakpoints[1]),
                max(8.0, breakpoints[3] - breakpoints[2]),
            ]

        normalized_paths: list[Path] = []
        for index, record in enumerate(selected_records, start=1):
            normalized_path = background_dir / f"{index}_normalized.mp4"
            _normalize_clip(project_id, str(record["raw_path"]), normalized_path)
            normalized_paths.append(normalized_path)
            record["normalized_path"] = str(normalized_path)

        output_path = background_dir / "background.mp4"
        runtime = get_runtime()
        cmd = [runtime.ffmpeg, "-y"]
        for path in normalized_paths:
            cmd.extend(["-stream_loop", "-1", "-i", str(path)])

        filters: list[str] = []
        fade = BACKGROUND_FADE_SECONDS
        for index, segment_duration in enumerate(segment_durations):
            filters.append(
                f"[{index}:v]setpts=PTS-STARTPTS,trim=duration={segment_duration + fade:.3f},"
                "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=30,format=yuv420p"
                f"[v{index}]"
            )
        if len(selected_records) == 2:
            filters.append(f"[v0][v1]xfade=transition=fade:duration={fade:.3f}:offset={segment_durations[0] - fade:.3f}[bg]")
        else:
            filters.append(f"[v0][v1]xfade=transition=fade:duration={fade:.3f}:offset={segment_durations[0] - fade:.3f}[x1]")
            filters.append(
                f"[x1][v2]xfade=transition=fade:duration={fade:.3f}:offset={segment_durations[0] + segment_durations[1] - (fade * 2):.3f}[bg]"
            )

        cmd.extend(["-filter_complex", ";".join(filters), "-map", "[bg]", "-an", "-c:v", runtime.video_encoder, "-pix_fmt", "yuv420p", str(output_path)])
        run_checked(cmd, timeout=None)

        preset_name, _preset = select_caption_preset(project)
        visualizer_style = select_visualizer_style(project)
        manifest = {
            "mode": "stock_video_xfade",
            "source": "pexels_pixabay",
            "keywords": keywords,
            "subtitle_preset": preset_name,
            "visualizer_style": visualizer_style,
            "segment_durations": segment_durations,
            "stock_clips": clip_records,
            "background_video_path": str(output_path),
            "model_used": None,
        }
        return output_path, manifest
    except Exception as exc:
        logger.warning("Stock background assembly failed; using thumbnail fallback: %s", exc)
        return fallback_thumbnail, {
            "mode": "thumbnail_motion",
            "source": "local_fallback" if not fallback_thumbnail.exists() else "thumbnail",
            "keywords": derive_background_keywords(project),
            "model_used": None,
            "subtitle_preset": select_caption_preset(project)[0],
            "visualizer_style": select_visualizer_style(project),
            "stock_clips": [],
            "background_video_path": str(fallback_thumbnail),
            "fallback_reason": str(exc),
        }


def format_ass_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    c = int(round((seconds - int(seconds)) * 100))
    if c >= 100:
        s += 1
        c = 0
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", " ")


def generate_gradient_background(genre: str, title: str, output_path: Path) -> None:
    """Create a deterministic fallback thumbnail; callers must record that fallback in the DB."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1920, 1080))
    draw = ImageDraw.Draw(img)
    genre_lower = genre.lower()
    if "trap" in genre_lower or "urdu" in genre_lower:
        c1, c2 = (8, 13, 28), (139, 24, 64)
    elif "synth" in genre_lower or "retro" in genre_lower:
        c1, c2 = (25, 16, 71), (10, 82, 116)
    else:
        c1, c2 = (12, 18, 32), (48, 83, 98)

    for y in range(1080):
        ratio = y / 1079
        color = tuple(int(c1[i] + (c2[i] - c1[i]) * ratio) for i in range(3))
        draw.line([(0, y), (1920, y)], fill=color)

    font_title = ImageFont.load_default()
    for font_name in ["arialbd.ttf", "arial.ttf"]:
        try:
            font_title = ImageFont.truetype(font_name, 76)
            break
        except OSError:
            continue
    text = title[:48].upper()
    bbox = draw.textbbox((0, 0), text, font=font_title)
    draw.text(((1920 - (bbox[2] - bbox[0])) // 2, 455), text, fill=(255, 255, 255), font=font_title)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path)


def find_manual_thumbnail(project: dict[str, Any], output_path: Path) -> Path | None:
    artifacts = build_artifacts(int(project["id"]))
    candidates = [
        artifacts.folder_path / "manual_thumbnail.png",
        artifacts.folder_path / "manual_thumbnail.jpg",
        artifacts.folder_path / "manual_thumbnail.jpeg",
        artifacts.folder_path / "manual_thumbnail.webp",
        artifacts.folder_path / "cover.png",
        artifacts.folder_path / "cover.jpg",
        artifacts.folder_path / "cover.jpeg",
        artifacts.folder_path / "cover.webp",
    ]
    if output_path.exists() and not project.get("background_manifest"):
        candidates.insert(0, output_path)
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def generate_thumbnail(project: dict[str, Any], output_path: Path) -> tuple[bool, str, str]:
    """Generate a Gemini thumbnail, falling back visibly when credentials or SDK are missing."""
    manual_thumbnail = find_manual_thumbnail(project, output_path)
    if manual_thumbnail:
        from PIL import Image

        output_path.parent.mkdir(parents=True, exist_ok=True)
        if manual_thumbnail.resolve() != output_path.resolve():
            with Image.open(manual_thumbnail) as image:
                image.convert("RGB").save(output_path)
        return True, f"Used manual thumbnail: {manual_thumbnail.name}", "manual"

    if str(project.get("thumbnail_mode") or "").strip().lower() == "manual":
        generate_gradient_background(project["genre"], project["title"], output_path)
        return False, "Manual thumbnail mode enabled; no manual image was found, used local gradient fallback.", "manual"

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        generate_gradient_background(project["genre"], project["title"], output_path)
        return False, "GEMINI_API_KEY missing; used local gradient fallback thumbnail.", "local_fallback"

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        image_model = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
        model_chain = [model.strip() for model in os.environ.get("GEMINI_IMAGE_MODEL_CHAIN", "").split(",") if model.strip()]
        if not model_chain:
            model_chain = [image_model]
        prompt = (
            "Create a real YouTube thumbnail composition for a music video: one strong focal subject, "
            "rule-of-thirds framing, high-contrast lighting, emotion-forward expression or imagery, "
            "cinematic depth, and no text, no logos, and no signatures. "
            f"Genre: {project['genre']}. Theme: {project['topic_prompt']}. "
            "Premium, clickable, poster-quality still."
        )
        last_error: Exception | None = None
        for model_name in model_chain:
            try:
                response = run_gemini_with_retry(
                    lambda: client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_modalities=["TEXT", "IMAGE"],
                            image_config=types.ImageConfig(aspect_ratio="16:9", image_size="1K"),
                        ),
                    )
                )
                parts = list(getattr(response, "parts", []) or [])
                for candidate in getattr(response, "candidates", []) or []:
                    content = getattr(candidate, "content", None)
                    parts.extend(getattr(content, "parts", []) or [])
                for part in parts:
                    inline_data = getattr(part, "inline_data", None)
                    if inline_data is not None:
                        part.as_image().save(output_path)
                        return True, f"Generated thumbnail with {model_name}.", model_name
                raise RuntimeError("Gemini image response contained no image part.")
            except Exception as exc:
                last_error = exc
                if _is_permanent_pipeline_error(exc):
                    break
                logger.warning("Gemini image model %s failed: %s", model_name, exc)
                continue
        if last_error is not None:
            raise last_error
        raise RuntimeError("Gemini image response contained no image part.")
    except Exception as exc:
        generate_gradient_background(project["genre"], project["title"], output_path)
        return False, f"Gemini thumbnail generation failed ({exc}); used local gradient fallback.", "local_fallback"


def transcribe_audio(audio_path: Path, language: str | None = None) -> list[dict[str, Any]]:
    """Transcribe actual audio with faster-whisper; singing is harder than speech by model design."""
    duration = get_audio_duration(audio_path)
    if duration < MIN_AUDIO_DURATION_SECONDS:
        raise NeedsReviewError(
            f"Audio is too short to process reliably ({duration:.2f}s). Replace the file and reset the project."
        )

    try:
        from faster_whisper import WhisperModel
    except Exception as exc:
        raise RuntimeError(
            "faster-whisper is not installed in the Engine environment. "
            "Create engine/venv311 with Python 3.11 and install engine/requirements-engine.txt."
        ) from exc

    model_size = os.environ.get("WHISPER_MODEL_SIZE", "small")
    cpu_threads = env_int("TRANSCRIBE_CPU_THREADS", 4)
    vad_filter = env_bool("TRANSCRIBE_VAD_FILTER", False)
    model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=cpu_threads)
    segments, _info = model.transcribe(
        str(audio_path),
        word_timestamps=True,
        language=language or None,
        vad_filter=vad_filter,
        beam_size=5,
    )

    words: list[dict[str, Any]] = []
    for segment in segments:
        for word in segment.words or []:
            text = (word.word or "").strip()
            if text and word.start is not None and word.end is not None:
                words.append({"word": text, "start": float(word.start), "end": float(word.end)})
    if not words:
        raise NeedsReviewError("faster-whisper returned no word-level timestamps. Review the audio or transcription settings.")
    if vad_filter:
        coverage = (max(float(word["end"]) for word in words) - min(float(word["start"]) for word in words)) / duration
        if duration > 30.0 and coverage < TRANSCRIPT_MIN_COVERAGE_RATIO:
            raise NeedsReviewError(
                f"VAD kept only {coverage:.0%} of the audio. Set TRANSCRIBE_VAD_FILTER=false or review the audio."
            )
    return words


def load_or_transcribe(project: dict[str, Any], audio_path: Path) -> list[dict[str, Any]]:
    cached = project.get("transcript_json")
    if cached:
        try:
            words = json.loads(cached)
            if isinstance(words, list) and words:
                logger.info("Using cached transcript_json for project %s", project["id"])
                return words
        except json.JSONDecodeError:
            logger.warning("Invalid cached transcript_json; retranscribing project %s", project["id"])

    words = transcribe_audio(audio_path, language=str(project.get("language") or "") or None)
    database.record_transcript(project["id"], words)
    return words


def group_transcript_words(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group transcribed words by real vocal pauses and readable line length."""
    lines: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    previous_end: float | None = None

    for word in words:
        text = str(word["word"]).strip()
        gap = 0.0 if previous_end is None else float(word["start"]) - previous_end
        should_break = bool(current) and (gap > SUBTITLE_GAP_SECONDS or current_chars + len(text) + 1 > SUBTITLE_MAX_CHARS)
        if should_break:
            lines.append(current)
            current = []
            current_chars = 0
        current.append(word)
        current_chars += len(text) + (1 if current_chars else 0)
        previous_end = float(word["end"])

    if current:
        lines.append(current)
    return lines


def create_ass_subtitles(lines_data: list[list[dict[str, Any]]], project: dict[str, Any]) -> str:
    _, preset = select_caption_preset(project)
    paragraph_mode = len(lines_data) > 1
    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "WrapStyle: 2",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        (
            f"Style: Active,{preset['font']},{preset['size']},{_ass_color(preset['primary'])},{_ass_color(preset['secondary'])},"
            f"{_ass_color(preset['outline'])},&H00000000,-1,0,0,0,100,100,0,0,1,{preset['outline_width']},1.5,2,24,24,{preset['margin_v']},1"
        ),
        (
            f"Style: Preview,{preset['font']},{preset['preview_size']},{_ass_color(preset['preview_primary'])},{_ass_color(preset['preview_secondary'])},"
            f"{_ass_color(preset['outline'])},&H00000000,-1,0,0,0,100,100,0,0,1,{preset['preview_outline_width']},1.0,2,24,24,{preset['preview_margin_v']},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for index, words in enumerate(lines_data):
        if not words:
            continue
        line_start = float(words[0]["start"])
        line_end = float(words[-1]["end"])
        k_text = ""
        prev_end = line_start
        for index, word in enumerate(words):
            word_text = escape_ass_text(str(word["word"]))
            word_start = float(word["start"])
            word_end = float(word["end"])
            gap = int(round(max(0.0, word_start - prev_end) * 100))
            duration = max(1, int(round(max(0.01, word_end - word_start) * 100)))
            if gap:
                k_text += f"{{\\k{gap}}} "
            k_text += f"{{\\k{duration}}}{word_text}"
            if index < len(words) - 1:
                k_text += " "
            prev_end = word_end
        ass_lines.append(
            f"Dialogue: 0,{format_ass_time(line_start)},{format_ass_time(line_end)},Active,,0,0,0,,{k_text}"
        )
        if paragraph_mode and index < len(lines_data) - 1:
            preview_words = lines_data[index + 1]
            preview_text = escape_ass_text(" ".join(str(word["word"]).strip() for word in preview_words if str(word.get("word", "")).strip()))
            if preview_text:
                ass_lines.append(
                    f"Dialogue: 1,{format_ass_time(line_start)},{format_ass_time(line_end)},Preview,,0,0,0,,{preview_text}"
                )
    return "\n".join(ass_lines)


def ffmpeg_ass_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def render_video(
    project_id: int,
    background_media_path: Path,
    ass_path: Path,
    audio_path: Path,
    output_path: Path,
    visualizer_style: str,
) -> None:
    runtime = get_runtime()
    encoder_args = ["-c:v", runtime.video_encoder]
    if runtime.video_encoder == "libx264":
        encoder_args.extend(["-preset", "veryfast", "-crf", "21"])

    background_is_video = background_media_path.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}
    background_input_args = ["-i", str(background_media_path)] if background_is_video else ["-loop", "1", "-i", str(background_media_path)]
    if background_is_video:
        background_chain = "[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=30,setpts=PTS-STARTPTS[bg]"
    else:
        background_chain = (
            "[0:v]scale=2200:-1,zoompan=z='min(zoom+0.0008,1.08)':d=1:"
            "x='iw/2-(iw/zoom/2)+20*sin(on/85)':y='ih/2-(ih/zoom/2)+12*sin(on/71)':s=1920x1080:fps=30[bg]"
        )

    visualizer = VISUALIZER_STYLES.get(visualizer_style, VISUALIZER_STYLES["waves"])
    if visualizer_style == "radial":
        vis_chain = f"[1:a]{visualizer['filter']}[vis];[bg][vis]overlay=x=0:y={visualizer['y']}:shortest=1[bg_vis]"
    else:
        vis_chain = f"[1:a]{visualizer['filter']}[vis];[bg][vis]overlay=x=0:y={visualizer['y']}:shortest=1[bg_vis]"

    filter_graph = f"{background_chain};{vis_chain};[bg_vis]ass='{ffmpeg_ass_path(ass_path)}'[outv]"
    cmd = [
        runtime.ffmpeg,
        "-y",
        *background_input_args,
        "-i",
        str(audio_path),
        "-filter_complex",
        filter_graph,
        "-map",
        "[outv]",
        "-map",
        "1:a",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        *encoder_args,
        "-pix_fmt",
        "yuv420p",
        "-shortest",
        str(output_path),
    ]
    run_checked(cmd, timeout=None)
    database.update_project_status(project_id, "quality_review", video_file_path=str(output_path), error_log="[5/6] Render complete. Running quality gate.")


def run_volumedetect(video_path: Path) -> dict[str, float]:
    runtime = get_runtime()
    result = subprocess.run(
        [runtime.ffmpeg, "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )
    output = f"{result.stdout}\n{result.stderr}"
    for line in output.splitlines():
        if "mean_volume:" in line:
            value = line.split("mean_volume:", 1)[1].strip().split(" ", 1)[0]
            return {"mean_volume_db": float(value)}
    raise RuntimeError("volumedetect did not report mean_volume.")


def extract_frame(video_path: Path, at_seconds: float) -> Path:
    runtime = get_runtime()
    fd, frame_name = tempfile.mkstemp(prefix="synthgrid_frame_", suffix=".png", dir=str(VIDEOS_DIR))
    os.close(fd)
    frame_path = Path(frame_name)
    run_checked(
        [
            runtime.ffmpeg,
            "-y",
            "-ss",
            f"{at_seconds:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(frame_path),
        ],
        timeout=60,
    )
    return frame_path


def frame_mean_brightness(frame_path: Path) -> float:
    from PIL import Image, ImageStat

    with Image.open(frame_path).convert("L") as image:
        return float(ImageStat.Stat(image).mean[0])


def self_review(video_path: Path, expected_duration: float) -> tuple[bool, dict[str, Any]]:
    report: dict[str, Any] = {}
    try:
        probe = ffprobe_json(video_path)
        streams = probe.get("streams", [])
        duration = float(probe.get("format", {}).get("duration", 0.0))
        report["has_video_stream"] = any(stream.get("codec_type") == "video" for stream in streams)
        report["has_audio_stream"] = any(stream.get("codec_type") == "audio" for stream in streams)
        report["duration_delta_ok"] = abs(duration - expected_duration) < DURATION_TOLERANCE_SECONDS

        volume = run_volumedetect(video_path)
        report["mean_volume_db"] = volume["mean_volume_db"]
        report["audio_not_silent"] = volume["mean_volume_db"] > SILENCE_MEAN_VOLUME_DB

        for pct, label in [(0.1, "early"), (0.5, "mid"), (0.9, "late")]:
            frame_path = extract_frame(video_path, expected_duration * pct)
            try:
                brightness = frame_mean_brightness(frame_path)
                report[f"frame_{label}_mean_brightness"] = brightness
                report[f"frame_{label}_not_blank"] = BLANK_BRIGHTNESS_LOW < brightness < BLANK_BRIGHTNESS_HIGH
            finally:
                frame_path.unlink(missing_ok=True)
    except Exception as exc:
        report["quality_gate_exception"] = str(exc)

    boolean_checks = [value for value in report.values() if isinstance(value, bool)]
    passed = bool(boolean_checks) and all(boolean_checks) and "quality_gate_exception" not in report
    return passed, report


class ProjectPipelineOrchestrator:
    """Queue-backed stage runner that keeps ingest, transcribe, render, and review independent."""

    def __init__(self) -> None:
        self._queues: dict[PipelineStage, Queue] = {
            PipelineStage.INGEST: Queue(),
            PipelineStage.TRANSCRIBE: Queue(),
            PipelineStage.RENDER: Queue(),
            PipelineStage.QUALITY: Queue(),
        }
        self._stop_event = threading.Event()
        self._worker_threads: list[threading.Thread] = []
        self._scheduled: set[tuple[PipelineStage, int]] = set()
        self._scheduled_lock = threading.Lock()

    def start(self) -> None:
        if self._worker_threads:
            return
        for stage in PipelineStage:
            thread = threading.Thread(
                target=self._worker_loop,
                args=(stage,),
                name=f"SynthGrid-{stage.value}",
                daemon=True,
            )
            thread.start()
            self._worker_threads.append(thread)

    def stop(self) -> None:
        self._stop_event.set()

    def _claim(self, stage: PipelineStage, project_id: int) -> bool:
        key = (stage, project_id)
        with self._scheduled_lock:
            if key in self._scheduled:
                return False
            self._scheduled.add(key)
            return True

    def _release(self, stage: PipelineStage, project_id: int) -> None:
        with self._scheduled_lock:
            self._scheduled.discard((stage, project_id))

    def _schedule_stage_retry(self, stage: PipelineStage, task: IngestTask | ProjectTask, exc: Exception) -> None:
        project_id = task.project_id
        project = database.get_project(project_id)
        if not project:
            return

        retry_count = int(project.get("retry_count") or 0) + 1
        retry_source_path = _project_retry_source(project, task, stage)
        retry_message = f"{stage.value} stage failed: {exc}"

        if retry_count > MAX_STAGE_RETRIES or _is_permanent_pipeline_error(exc):
            database.clear_retry_state(project_id)
            database.update_project_status(
                project_id,
                "needs_review",
                error_log=retry_message,
                retry_stage=stage.value,
            )
            send_notification("SynthGrid Needs Review", f"Project {project_id} needs review. See Dashboard details.")
            return

        next_retry_at = (datetime.utcnow() + timedelta(seconds=_retry_delay_seconds(retry_count))).isoformat()
        database.schedule_retry(
            project_id=project_id,
            retry_count=retry_count,
            next_retry_at=next_retry_at,
            retry_stage=stage.value,
            error_log=retry_message,
            retry_source_path=retry_source_path,
        )
        logger.warning(
            "Scheduled retry %s/%s for project %s stage %s at %s",
            retry_count,
            MAX_STAGE_RETRIES,
            project_id,
            stage.value,
            next_retry_at,
        )

    def dispatch_due_retries(self) -> None:
        now_iso = datetime.utcnow().isoformat()
        for project in database.get_retrying_projects_due(now_iso):
            project_id = int(project["id"])
            stage_name = str(project.get("retry_stage") or "").strip().lower()
            stage = next((candidate for candidate in PipelineStage if candidate.value == stage_name), None)
            if stage is None:
                database.update_project_status(
                    project_id,
                    "needs_review",
                    error_log=f"retrying state has unknown stage '{stage_name or 'missing'}'.",
                )
                continue

            if stage == PipelineStage.INGEST:
                source_path = str(project.get("retry_source_path") or "").strip()
                if source_path and Path(source_path).exists():
                    if self.enqueue_ingest(project_id, source_path):
                        logger.info("Re-enqueued ingest retry for project %s", project_id)
                    continue

                if project.get("audio_file_path") or resolve_audio_artifact(project):
                    if self.enqueue_transcribe(project_id):
                        logger.info("Escalated ingest retry to transcription for project %s", project_id)
                    continue

                if not source_path:
                    database.update_project_status(
                        project_id,
                        "needs_review",
                        error_log="[retry] ingest retry had no source or recoverable audio artifact.",
                    )
                    continue
                if self.enqueue_ingest(project_id, source_path):
                    logger.info("Re-enqueued ingest retry for project %s", project_id)
                continue

            if stage == PipelineStage.TRANSCRIBE:
                if self.enqueue_transcribe(project_id):
                    logger.info("Re-enqueued transcribe retry for project %s", project_id)
                continue

            if stage == PipelineStage.RENDER:
                if self.enqueue_render(project_id):
                    logger.info("Re-enqueued render retry for project %s", project_id)
                continue

            if stage == PipelineStage.QUALITY:
                if self.enqueue_quality(project_id):
                    logger.info("Re-enqueued quality retry for project %s", project_id)
                continue

    def enqueue_ingest(self, project_id: int, source_path: str) -> bool:
        if not self._claim(PipelineStage.INGEST, project_id):
            return False
        self._queues[PipelineStage.INGEST].put(IngestTask(project_id=project_id, source_path=source_path))
        return True

    def enqueue_transcribe(self, project_id: int) -> bool:
        if not self._claim(PipelineStage.TRANSCRIBE, project_id):
            return False
        self._queues[PipelineStage.TRANSCRIBE].put(ProjectTask(project_id=project_id))
        return True

    def enqueue_render(self, project_id: int) -> bool:
        if not self._claim(PipelineStage.RENDER, project_id):
            return False
        self._queues[PipelineStage.RENDER].put(ProjectTask(project_id=project_id))
        return True

    def enqueue_quality(self, project_id: int) -> bool:
        if not self._claim(PipelineStage.QUALITY, project_id):
            return False
        self._queues[PipelineStage.QUALITY].put(ProjectTask(project_id=project_id))
        return True

    def _worker_loop(self, stage: PipelineStage) -> None:
        queue = self._queues[stage]
        while not self._stop_event.is_set():
            try:
                task = queue.get(timeout=1.0)
            except Empty:
                continue
            try:
                if stage == PipelineStage.INGEST:
                    self._handle_ingest(task)
                elif stage == PipelineStage.TRANSCRIBE:
                    self._handle_transcribe(task)
                elif stage == PipelineStage.RENDER:
                    self._handle_render(task)
                elif stage == PipelineStage.QUALITY:
                    self._handle_quality(task)
            except NeedsReviewError as exc:
                project_id = getattr(task, "project_id", -1)
                message = f"{stage.value} stage needs review: {exc}"
                logger.warning(message)
                database.clear_retry_state(project_id)
                database.update_project_status(project_id, "needs_review", error_log=message)
                send_notification("SynthGrid Needs Review", f"Project {project_id} needs review. See Dashboard details.")
            except Exception as exc:
                self._schedule_stage_retry(stage, task, exc)
            finally:
                project_id = getattr(task, "project_id", -1)
                self._release(stage, project_id)
                queue.task_done()

    def _handle_ingest(self, task: IngestTask) -> None:
        project = database.get_project(task.project_id)
        if not project:
            raise RuntimeError(f"Project {task.project_id} does not exist.")

        source_path = Path(task.source_path)
        if not source_path.exists():
            recovered_audio = resolve_audio_artifact(project)
            if recovered_audio:
                database.update_project_status(
                    task.project_id,
                    "video_processing",
                    audio_file_path=str(recovered_audio),
                    error_log="[recovery] Source moved before ingest ran. Resuming transcription.",
                )
                self.enqueue_transcribe(task.project_id)
                return
            raise FileNotFoundError(f"Source file missing before ingest could run: {source_path}")

        target_audio_path, _file_size = move_audio_into_workspace(task.project_id, source_path)
        duration = get_audio_duration(target_audio_path)
        database.record_audio_ingestion(task.project_id, str(target_audio_path), duration)
        _record_success(task.project_id)
        database.update_project_status(
            task.project_id,
            "video_processing",
            error_log="[1/6] Audio ingested and duration measured. Transcribing next.",
        )
        self.enqueue_transcribe(task.project_id)

    def _handle_transcribe(self, task: ProjectTask) -> None:
        project = database.get_project(task.project_id)
        if not project:
            raise RuntimeError(f"Project {task.project_id} does not exist.")

        audio_path = resolve_audio_artifact(project)
        if not audio_path:
            raise FileNotFoundError("Cannot transcribe without an audio file artifact.")
        if str(audio_path) != str(project.get("audio_file_path") or ""):
            database.update_project_fields(task.project_id, audio_file_path=str(audio_path))

        words = load_or_transcribe(project, audio_path)
        lines = group_transcript_words(words)
        artifacts = build_artifacts(task.project_id)
        artifacts.ass_path.write_text(create_ass_subtitles(lines, project), encoding="utf-8")
        _record_success(task.project_id)

        database.update_project_status(
            task.project_id,
            "video_processing",
            error_log=f"[2/6] Transcribed {len(words)} words into {len(lines)} subtitle lines. Rendering next.",
        )
        self.enqueue_render(task.project_id)

    def _handle_render(self, task: ProjectTask) -> None:
        project = database.get_project(task.project_id)
        if not project:
            raise RuntimeError(f"Project {task.project_id} does not exist.")

        audio_path = resolve_audio_artifact(project)
        if not audio_path:
            raise FileNotFoundError("Cannot render without an audio artifact.")

        artifacts = build_artifacts(task.project_id)
        if not artifacts.ass_path.exists():
            words = load_or_transcribe(project, audio_path)
            artifacts.ass_path.write_text(create_ass_subtitles(group_transcript_words(words), project), encoding="utf-8")

        database.update_project_status(
            task.project_id,
            "video_processing",
            error_log="[3/6] Generating thumbnail/background and rendering video.",
        )
        thumb_generated, thumb_message, model_used = generate_thumbnail(project, artifacts.thumbnail_path)
        words = load_or_transcribe(project, audio_path)
        lines = group_transcript_words(words)
        background_media_path, background_manifest = _build_stock_background_video(project, lines, get_audio_duration(audio_path), artifacts.thumbnail_path)
        thumbnail_source = "manual" if thumb_message.startswith("Used manual thumbnail") else ("gemini" if thumb_generated else "local_fallback")
        background_manifest = {
            **background_manifest,
            "thumbnail_source": thumbnail_source,
            "thumbnail_message": thumb_message,
            "thumbnail_model_used": model_used,
        }
        database.record_visual_assets(task.project_id, str(artifacts.thumbnail_path), background_manifest)
        render_video(task.project_id, background_media_path, artifacts.ass_path, audio_path, artifacts.output_video_path, background_manifest["visualizer_style"])
        _record_success(task.project_id)
        self.enqueue_quality(task.project_id)

    def _handle_quality(self, task: ProjectTask) -> None:
        project = database.get_project(task.project_id)
        if not project:
            raise RuntimeError(f"Project {task.project_id} does not exist.")

        audio_path = resolve_audio_artifact(project)
        if not audio_path:
            raise FileNotFoundError("Quality gate cannot run without audio reference.")

        video_path = Path(project.get("video_file_path") or build_artifacts(task.project_id).output_video_path)
        if not video_path.exists():
            if project.get("transcript_json"):
                self.enqueue_render(task.project_id)
                return
            raise FileNotFoundError(f"Quality gate cannot run without a rendered video: {video_path}")

        duration = project.get("audio_duration_seconds")
        if duration is None:
            duration = get_audio_duration(audio_path)

        passed, report = self_review(video_path, float(duration))
        database.record_quality_gate(task.project_id, passed, report, str(video_path))
        _record_success(task.project_id)


class RecoveryManager:
    """Requeue unfinished durable work when the process restarts."""

    def __init__(self, orchestrator: ProjectPipelineOrchestrator) -> None:
        self._orchestrator = orchestrator

    def recover(self) -> None:
        projects = database.get_projects_by_status(["audio_pending", "video_processing", "quality_review"])
        for project in projects:
            self._recover_project(project)

    def _recover_project(self, project: dict[str, Any]) -> None:
        project_id = int(project["id"])
        status = project["status"]
        artifacts = build_artifacts(project_id)
        audio_path = resolve_audio_artifact(project)
        audio_exists = bool(audio_path and audio_path.exists())
        video_path = Path(project.get("video_file_path") or artifacts.output_video_path)
        video_exists = video_path.exists()

        if status == "audio_pending":
            if audio_exists:
                database.clear_retry_state(project_id)
                database.update_project_status(
                    project_id,
                    "video_processing",
                    audio_file_path=str(audio_path),
                    error_log="[recovery] Audio already ingested. Resuming transcription.",
                )
                self._orchestrator.enqueue_transcribe(project_id)
            else:
                database.update_project_status(
                    project_id,
                    "needs_review",
                    error_log="[recovery] Audio was not found on restart.",
                )
            return

        if status == "video_processing":
            if project.get("transcript_json") and video_exists:
                database.clear_retry_state(project_id)
                database.update_project_status(
                    project_id,
                    "quality_review",
                    error_log="[recovery] Render already exists. Resuming quality gate.",
                )
                self._orchestrator.enqueue_quality(project_id)
                return

            if project.get("transcript_json") and audio_exists:
                self._orchestrator.enqueue_render(project_id)
                return

            if audio_exists:
                self._orchestrator.enqueue_transcribe(project_id)
                return

            database.update_project_status(
                project_id,
                "needs_review",
                error_log="[recovery] Video processing resumed but no audio artifact was recoverable.",
            )
            return

        if status == "quality_review":
            if video_exists:
                database.clear_retry_state(project_id)
                self._orchestrator.enqueue_quality(project_id)
            elif project.get("transcript_json") and audio_exists:
                database.clear_retry_state(project_id)
                self._orchestrator.enqueue_render(project_id)
            elif audio_exists:
                database.clear_retry_state(project_id)
                self._orchestrator.enqueue_transcribe(project_id)
            else:
                database.update_project_status(
                    project_id,
                    "needs_review",
                    error_log="[recovery] Quality review resumed but no render or audio artifact was recoverable.",
                )


def move_audio_into_workspace(project_id: int, original_audio_path: Path) -> tuple[Path, int]:
    file_size = original_audio_path.stat().st_size
    artifacts = build_artifacts(project_id)
    target_audio_path = artifacts.folder_path / "audio.mp3"
    target_audio_path.parent.mkdir(parents=True, exist_ok=True)
    if target_audio_path.exists():
        target_audio_path.unlink()
    shutil.move(str(original_audio_path), str(target_audio_path))
    database.mark_processed_file(str(original_audio_path), file_size, str(target_audio_path), project_id)
    return target_audio_path, file_size


def process_project_pipeline(project_id: int, original_audio_path: str) -> None:
    project = database.get_project(project_id)
    if not project:
        logger.error("Cannot run pipeline: project ID %s does not exist.", project_id)
        return

    source_path = Path(original_audio_path)
    logger.info("=== Starting SynthGrid pipeline for project %s: %s ===", project_id, project["title"])

    artifacts = build_artifacts(project_id)
    thumbnail_path = artifacts.thumbnail_path
    ass_path = artifacts.ass_path
    output_video_path = artifacts.output_video_path

    try:
        get_runtime()
        if not source_path.exists():
            logger.info("Source file already moved or deleted; duplicate event ignored: %s", source_path)
            return

        target_audio_path, _file_size = move_audio_into_workspace(project_id, source_path)
        duration = get_audio_duration(target_audio_path)
        database.record_audio_ingestion(project_id, str(target_audio_path), duration)

        database.update_project_status(project_id, "video_processing", error_log="[1/6] Generating thumbnail/background.")
        thumb_generated, thumb_message, model_used = generate_thumbnail(project, thumbnail_path)
        thumbnail_source = "manual" if thumb_message.startswith("Used manual thumbnail") else ("gemini" if thumb_generated else "local_fallback")
        background_manifest = {
            "mode": "thumbnail_motion",
            "source": thumbnail_source,
            "message": thumb_message,
            "motion": "ffmpeg_zoompan",
            "model_used": model_used,
        }
        database.record_visual_assets(project_id, str(thumbnail_path), background_manifest)

        database.update_project_status(project_id, "video_processing", error_log=f"[2/6] {thumb_message}")
        refreshed_project = database.get_project(project_id) or project
        words = load_or_transcribe(refreshed_project, target_audio_path)
        lines = group_transcript_words(words)
        database.update_project_status(project_id, "video_processing", error_log=f"[3/6] Transcribed {len(words)} words into {len(lines)} subtitle lines.")

        ass_path.write_text(create_ass_subtitles(lines, project), encoding="utf-8")
        database.update_project_status(project_id, "video_processing", error_log="[4/6] ASS subtitles written. Rendering video.")

        background_media_path, background_manifest = _build_stock_background_video(project, lines, duration, thumbnail_path)
        background_manifest = {
            **background_manifest,
            "thumbnail_source": background_manifest.get("source"),
            "thumbnail_message": None,
            "thumbnail_model_used": None,
        }
        database.record_visual_assets(project_id, str(thumbnail_path), background_manifest)
        render_video(project_id, background_media_path, ass_path, target_audio_path, output_video_path, background_manifest["visualizer_style"])
        passed, report = self_review(output_video_path, duration)
        database.record_quality_gate(project_id, passed, report, str(output_video_path))
        if passed:
            database.clear_retry_state(project_id)

        if passed:
            logger.info("=== Project %s Render Complete ===", project_id)
            send_notification("SynthGrid Complete", f"Rendered project '{project['title']}' successfully.")
        else:
            logger.warning("Project %s needs review: %s", project_id, report)
            send_notification("SynthGrid Needs Review", f"Project {project_id} rendered but failed quality gate.")
    except NeedsReviewError as exc:
        message = f"Watchdog pipeline needs review: {exc}"
        logger.warning(message)
        database.update_project_status(project_id, "needs_review", error_log=message)
        send_notification("SynthGrid Needs Review", f"Project {project_id} needs review. See Dashboard details.")
    except Exception as exc:
        fail_project(project_id, f"Watchdog pipeline error: {exc}")


def wait_for_stable_file(file_path: Path) -> int:
    """Wait until a browser download stops growing, then return final size."""
    last_size = -1
    while True:
        if not file_path.exists():
            raise FileNotFoundError(f"File disappeared while stabilizing: {file_path}")
        current_size = file_path.stat().st_size
        if current_size == last_size and current_size > 0:
            return current_size
        last_size = current_size
        time.sleep(1.0)


def infer_project_id(filename: str) -> int | None:
    import re

    match = re.match(r"^(\d+)[_-]", filename)
    if match:
        return int(match.group(1))
    match = re.search(r"synthgrid_(\d+)", filename, re.IGNORECASE)
    if match:
        return int(match.group(1))
    pending = database.get_pending_project()
    return int(pending["id"]) if pending else None


def quarantine_unmatched_file(path: Path, file_size: int) -> None:
    UNMATCHED_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time())
    target = UNMATCHED_DIR / f"{timestamp}_{path.name}"
    if target.exists():
        target = UNMATCHED_DIR / f"{timestamp}_{target.stem}_{file_size}{target.suffix}"
    shutil.move(str(path), str(target))
    sidecar_path = target.with_suffix(target.suffix + ".json")
    sidecar = {
        "original_path": str(path),
        "original_filename": path.name,
        "quarantine_path": str(target),
        "file_size": file_size,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    sidecar_path.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    database.record_unmatched_file(str(path), str(target), path.name, file_size, str(sidecar_path))
    logger.warning("No project match for %s. Moved to unmatched quarantine: %s", path.name, target)


def on_file_created(file_path: str) -> None:
    path = Path(file_path).resolve()
    logger.info("New audio file detected: %s", path.name)

    try:
        initial_size = path.stat().st_size if path.exists() else 0
        if initial_size and database.processed_file_exists(str(path), initial_size):
            logger.info("Duplicate file event ignored before stabilization: %s", path)
            return

        final_size = wait_for_stable_file(path)
        if database.processed_file_exists(str(path), final_size):
            logger.info("Duplicate file event ignored after stabilization: %s", path)
            return
        if not path.exists():
            logger.info("File no longer exists after stabilization; duplicate event ignored: %s", path)
            return

        project_id = infer_project_id(path.name)
        if project_id is None:
            quarantine_unmatched_file(path, final_size)
            return
        if not ORCHESTRATOR.enqueue_ingest(project_id, str(path)):
            logger.info("Project %s already scheduled; duplicate file event ignored.", project_id)
    except Exception as exc:
        logger.error("Error handling file creation event for %s: %s", path, exc)


ORCHESTRATOR = ProjectPipelineOrchestrator()


def start_watchdog() -> None:
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except Exception as exc:
        raise EngineConfigurationError(
            "watchdog is not installed in the Engine environment. Install engine/requirements-engine.txt."
        ) from exc

    class AudioFileHandler(FileSystemEventHandler):
        def on_created(self, event: Any) -> None:
            if event.is_directory:
                return
            ext = Path(event.src_path).suffix.lower()
            if ext in {".mp3", ".wav", ".m4a", ".ogg"}:
                on_file_created(event.src_path)

    database.init_db()
    get_runtime()
    ORCHESTRATOR.start()
    observer = Observer()
    handler = AudioFileHandler()
    observer.schedule(handler, path=str(HOTFOLDER_DIR), recursive=False)
    logger.info("Monitoring local hotfolder: %s", HOTFOLDER_DIR)

    watch_dir = os.environ.get("WATCH_DIR")
    if watch_dir and Path(watch_dir).exists():
        observer.schedule(handler, path=str(Path(watch_dir).resolve()), recursive=False)
        logger.info("Monitoring designated downloads folder: %s", Path(watch_dir).resolve())
    else:
        logger.warning("WATCH_DIR '%s' is invalid or missing. Monitoring hotfolder only.", watch_dir)

    observer.start()
    recovery_manager = RecoveryManager(ORCHESTRATOR)
    recovery_manager.recover()

    def retry_loop() -> None:
        while True:
            time.sleep(10)
            ORCHESTRATOR.dispatch_due_retries()

    def recovery_loop() -> None:
        while True:
            time.sleep(10)
            recovery_manager.recover()

    threading.Thread(target=retry_loop, name="SynthGrid-RetryScheduler", daemon=True).start()
    threading.Thread(target=recovery_loop, name="SynthGrid-Recovery", daemon=True).start()
    logger.info("Watchdog engine started successfully. Waiting for files...")
    try:
        while True:
            time.sleep(2)
    except KeyboardInterrupt:
        logger.info("Shutting down Watchdog engine...")
        observer.stop()
    observer.join()


if __name__ == "__main__":
    logger.info("--- SynthGrid Watchdog Daemon Starting ---")
    try:
        start_watchdog()
    except EngineConfigurationError as exc:
        logger.critical(str(exc))
