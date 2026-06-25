import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import threading
from dataclasses import dataclass
from enum import Enum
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

for directory in [AUDIO_DIR, IMAGES_DIR, VIDEOS_DIR, HOTFOLDER_DIR]:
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
    thumbnail_path: Path
    ass_path: Path
    output_video_path: Path


def build_artifacts(project_id: int) -> ProjectArtifacts:
    return ProjectArtifacts(
        thumbnail_path=IMAGES_DIR / f"synthgrid_{project_id}.png",
        ass_path=VIDEOS_DIR / f"synthgrid_{project_id}.ass",
        output_video_path=VIDEOS_DIR / f"synthgrid_{project_id}.mp4",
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


def generate_thumbnail(project: dict[str, Any], output_path: Path) -> tuple[bool, str]:
    """Generate a Gemini thumbnail, falling back visibly when credentials or SDK are missing."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        generate_gradient_background(project["genre"], project["title"], output_path)
        return False, "GEMINI_API_KEY missing; used local gradient fallback thumbnail."

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        image_model = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
        prompt = (
            "Create a cinematic 16:9 YouTube music thumbnail with no text, no logos, and no signatures. "
            f"Genre: {project['genre']}. Theme: {project['topic_prompt']}. "
            "High contrast, emotionally specific, premium music-video still."
        )
        response = run_gemini_with_retry(
            lambda: client.models.generate_content(
                model=image_model,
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
                return True, f"Generated thumbnail with {image_model}."
        raise RuntimeError("Gemini image response contained no image part.")
    except Exception as exc:
        generate_gradient_background(project["genre"], project["title"], output_path)
        return False, f"Gemini thumbnail generation failed ({exc}); used local gradient fallback."


def transcribe_audio(audio_path: Path) -> list[dict[str, Any]]:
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
        language=None,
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

    words = transcribe_audio(audio_path)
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


def create_ass_subtitles(lines_data: list[list[dict[str, Any]]]) -> str:
    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Outfit,58,&H00FFFFFF,&H0000FFFF,&H00101010,&H00000000,-1,0,0,0,100,100,0,0,1,3,1.5,2,10,10,140,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for words in lines_data:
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
            f"Dialogue: 0,{format_ass_time(line_start)},{format_ass_time(line_end)},Default,,0,0,0,,{k_text}"
        )
    return "\n".join(ass_lines)


def ffmpeg_ass_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def render_video(
    project_id: int,
    thumbnail_path: Path,
    ass_path: Path,
    audio_path: Path,
    output_path: Path,
) -> None:
    runtime = get_runtime()
    encoder_args = ["-c:v", runtime.video_encoder]
    if runtime.video_encoder == "libx264":
        encoder_args.extend(["-preset", "veryfast", "-crf", "21"])

    # The zoompan stage turns a still thumbnail into slow motion so the render is not a frozen slide.
    filter_graph = (
        "[0:v]scale=2200:-1,zoompan=z='min(zoom+0.0008,1.08)':d=1:"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1920x1080:fps=30[bg];"
        "[1:a]showwaves=s=1920x220:mode=cline:colors=0x06b6d4@0.6:rate=30[vis];"
        "[bg][vis]overlay=x=0:y=820:shortest=1[bg_vis];"
        f"[bg_vis]ass='{ffmpeg_ass_path(ass_path)}'[outv]"
    )
    cmd = [
        runtime.ffmpeg,
        "-y",
        "-loop",
        "1",
        "-i",
        str(thumbnail_path),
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
                database.update_project_status(project_id, "needs_review", error_log=message)
                send_notification("SynthGrid Needs Review", f"Project {project_id} needs review. See Dashboard details.")
            except Exception as exc:
                project_id = getattr(task, "project_id", -1)
                fail_project(project_id, f"{stage.value} stage failed: {exc}")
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
        artifacts.ass_path.write_text(create_ass_subtitles(lines), encoding="utf-8")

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
            artifacts.ass_path.write_text(create_ass_subtitles(group_transcript_words(words)), encoding="utf-8")

        database.update_project_status(
            task.project_id,
            "video_processing",
            error_log="[3/6] Generating thumbnail/background and rendering video.",
        )
        thumb_generated, thumb_message = generate_thumbnail(project, artifacts.thumbnail_path)
        background_manifest = {
            "mode": "thumbnail_motion",
            "source": "gemini" if thumb_generated else "local_fallback",
            "message": thumb_message,
            "motion": "ffmpeg_zoompan",
        }
        database.record_visual_assets(task.project_id, str(artifacts.thumbnail_path), background_manifest)
        render_video(task.project_id, artifacts.thumbnail_path, artifacts.ass_path, audio_path, artifacts.output_video_path)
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
                self._orchestrator.enqueue_quality(project_id)
            elif project.get("transcript_json") and audio_exists:
                self._orchestrator.enqueue_render(project_id)
            elif audio_exists:
                self._orchestrator.enqueue_transcribe(project_id)
            else:
                database.update_project_status(
                    project_id,
                    "needs_review",
                    error_log="[recovery] Quality review resumed but no render or audio artifact was recoverable.",
                )


def move_audio_into_workspace(project_id: int, original_audio_path: Path) -> tuple[Path, int]:
    file_size = original_audio_path.stat().st_size
    target_audio_path = AUDIO_DIR / f"synthgrid_{project_id}{original_audio_path.suffix.lower()}"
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

    thumbnail_path = IMAGES_DIR / f"synthgrid_{project_id}.png"
    ass_path = VIDEOS_DIR / f"synthgrid_{project_id}.ass"
    output_video_path = VIDEOS_DIR / f"synthgrid_{project_id}.mp4"

    try:
        get_runtime()
        if not source_path.exists():
            logger.info("Source file already moved or deleted; duplicate event ignored: %s", source_path)
            return

        target_audio_path, _file_size = move_audio_into_workspace(project_id, source_path)
        duration = get_audio_duration(target_audio_path)
        database.record_audio_ingestion(project_id, str(target_audio_path), duration)

        database.update_project_status(project_id, "video_processing", error_log="[1/6] Generating thumbnail/background.")
        thumb_generated, thumb_message = generate_thumbnail(project, thumbnail_path)
        background_manifest = {
            "mode": "thumbnail_motion",
            "source": "gemini" if thumb_generated else "local_fallback",
            "message": thumb_message,
            "motion": "ffmpeg_zoompan",
        }
        database.record_visual_assets(project_id, str(thumbnail_path), background_manifest)

        database.update_project_status(project_id, "video_processing", error_log=f"[2/6] {thumb_message}")
        refreshed_project = database.get_project(project_id) or project
        words = load_or_transcribe(refreshed_project, target_audio_path)
        lines = group_transcript_words(words)
        database.update_project_status(project_id, "video_processing", error_log=f"[3/6] Transcribed {len(words)} words into {len(lines)} subtitle lines.")

        ass_path.write_text(create_ass_subtitles(lines), encoding="utf-8")
        database.update_project_status(project_id, "video_processing", error_log="[4/6] ASS subtitles written. Rendering video.")

        render_video(project_id, thumbnail_path, ass_path, target_audio_path, output_video_path)
        passed, report = self_review(output_video_path, duration)
        database.record_quality_gate(project_id, passed, report, str(output_video_path))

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

    match = re.search(r"synthgrid_(\d+)", filename, re.IGNORECASE)
    if match:
        return int(match.group(1))
    pending = database.get_pending_project()
    return int(pending["id"]) if pending else None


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
            logger.warning("No pending projects found to associate with file %s. Skipping.", path.name)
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
    RecoveryManager(ORCHESTRATOR).recover()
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
