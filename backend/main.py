import json
import logging
import os
import sys
import time
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel


load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("SynthGrid-Backend")

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import database


try:
    database.init_db()
    logger.info("Database initialized successfully.")
except Exception as exc:
    logger.error("Failed to initialize database: %s", exc)


app = FastAPI(title="SynthGrid API", description="AI Music Command Center & Automated Video Pipeline")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

workspace_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "workspace"))
for folder in ["audio", "images", "videos", "hotfolder"]:
    os.makedirs(os.path.join(workspace_dir, folder), exist_ok=True)
app.mount("/workspace", StaticFiles(directory=workspace_dir), name="workspace")


try:
    from google import genai
    from google.genai import types

    GENAI_IMPORT_ERROR = None
except Exception as import_error:
    genai = None
    types = None
    GENAI_IMPORT_ERROR = import_error


api_key = os.environ.get("GEMINI_API_KEY")
if not api_key:
    logger.warning("GEMINI_API_KEY is not set. Agent endpoints will fail loudly until configured.")
if GENAI_IMPORT_ERROR:
    logger.warning("google-genai is not importable: %s", GENAI_IMPORT_ERROR)


class ProjectCreate(BaseModel):
    topic_prompt: str
    genre: str


class ProjectUpdate(BaseModel):
    title: Optional[str] = None
    draft_lyrics: Optional[str] = None
    final_lyrics: Optional[str] = None
    status: Optional[str] = None
    audio_file_path: Optional[str] = None
    video_file_path: Optional[str] = None
    error_log: Optional[str] = None


class DraftRequest(BaseModel):
    project_id: int


class RefineRequest(BaseModel):
    project_id: int
    draft_lyrics: str


class MetadataRequest(BaseModel):
    project_id: int


class GenerateRequest(BaseModel):
    project_id: int


RETRYABLE_STATUS_CODES = {429, 500, 502, 503}
GEMINI_RETRY_DELAYS_SECONDS = [1, 3, 8]


def _require_genai_client(project_id: int | None = None):
    """Create a Gemini client, assuming google-genai is installed and the key is set."""
    if GENAI_IMPORT_ERROR:
        err_msg = f"google-genai is not installed or importable: {GENAI_IMPORT_ERROR}"
        if project_id is not None:
            database.update_project_status(project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg)
    local_api_key = os.environ.get("GEMINI_API_KEY")
    if not local_api_key:
        err_msg = "GEMINI_API_KEY is not configured. Add it to backend/.env."
        if project_id is not None:
            database.update_project_status(project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=400, detail=err_msg)
    return genai.Client(api_key=local_api_key)


def _exception_status_code(exc: Exception) -> int | None:
    """Best-effort status extraction across google-genai/http exception variants."""
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int):
        return value
    text = str(exc).lower()
    for code in [400, 401, 403, 404, 429, 500, 502, 503]:
        if str(code) in text:
            return code
    return None


def _is_retryable_gemini_error(exc: Exception) -> bool:
    """Retry transient Gemini failures only; never retry bad keys, bad models, or malformed requests."""
    status_code = _exception_status_code(exc)
    if status_code is not None:
        return status_code in RETRYABLE_STATUS_CODES
    text = str(exc).lower()
    retryable_tokens = ["timeout", "timed out", "connection", "temporarily unavailable", "rate limit"]
    non_retryable_tokens = ["api key", "permission", "not found", "invalid", "bad request", "404", "400"]
    if any(token in text for token in non_retryable_tokens):
        return False
    return any(token in text for token in retryable_tokens)


def _extract_text(response: Any) -> str:
    """Extract text from a google-genai response object without assuming one SDK minor version."""
    text = getattr(response, "text", None)
    if text:
        return text.strip()

    chunks: list[str] = []
    for candidate in getattr(response, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", []) or []:
            part_text = getattr(part, "text", None)
            if part_text:
                chunks.append(part_text)
    return "\n".join(chunks).strip()


def _generate_text(client: Any, model_name: str, system_instruction: str, prompt: str, temperature: float) -> str:
    last_error: Exception | None = None
    for attempt, delay in enumerate([0, *GEMINI_RETRY_DELAYS_SECONDS], start=1):
        if delay:
            time.sleep(delay)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                ),
            )
            text = _extract_text(response)
            if not text:
                raise RuntimeError("Gemini returned an empty text response.")
            return text
        except Exception as exc:
            last_error = exc
            if attempt > len(GEMINI_RETRY_DELAYS_SECONDS) or not _is_retryable_gemini_error(exc):
                raise
            logger.warning("Retryable Gemini error on attempt %s: %s", attempt, exc)
    raise RuntimeError(f"Gemini call failed after retries: {last_error}")


def _parse_metadata_json(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Metadata agent did not return valid JSON: {raw_text[:400]}") from exc

    required = {"youtube_title", "youtube_description", "youtube_tags"}
    missing = required - set(data)
    if missing:
        raise RuntimeError(f"Metadata JSON missing keys: {', '.join(sorted(missing))}")
    return data


def _draft_project(client: Any, project: dict[str, Any]) -> str:
    """Draft lyrics for a project whose topic and genre are already persisted."""
    draft_model = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash")
    system_instruction = (
        "You are an expert creative songwriter. Output only a full lyric draft, no commentary. "
        "Write in Urdu, English, or a natural mix when the genre supports it. Prioritize raw emotion, "
        "strong hooks, rhythmic phrasing, and enough structure for later conversion into a music prompt."
    )
    prompt = (
        f"Genre: {project['genre']}\n"
        f"Topic / Theme / Seed Idea: {project['topic_prompt']}\n\n"
        "Write a full lyric draft with verses, chorus/hook, bridge, and outro."
    )
    return _generate_text(client, draft_model, system_instruction, prompt, temperature=1.2)


def _refine_project(client: Any, project: dict[str, Any], draft_lyrics: str) -> tuple[str, str]:
    """Convert draft lyrics into the required Lyria 3 prompt and a short title."""
    refine_model = os.environ.get("GEMINI_REFINE_MODEL", "gemini-2.5-flash")
    system_instruction = (
        "You are a music-prompt engineer preparing a finished, copy-paste-ready prompt for "
        "Google Gemini's Lyria 3 music generator. Output ONLY the final prompt block, no commentary, "
        "in exactly this structure:\n\n"
        "Style: <genre, era, 2-3 production/instrument descriptors, tempo feel>\n"
        "Vocals: <gender, timbre, range - e.g. \"raspy male baritone\", \"airy female alto\">\n"
        "Lyrics:\n"
        "[Verse 1]\n"
        "...\n"
        "[Chorus]\n"
        "...\n"
        "[Verse 2]\n"
        "...\n"
        "[Bridge]\n"
        "...\n"
        "[Chorus]\n"
        "...\n"
        "[Outro]\n"
        "...\n\n"
        "Rules:\n"
        "- Never name a real, identifiable artist, band, or song.\n"
        "- Describe style by genre, era, and sonic qualities only.\n"
        "- Keep the draft meaning and emotional core, but smooth meter and weak rhymes.\n"
        "- Total sung duration should fit naturally within roughly 2.5-3 minutes."
    )
    prompt = (
        f"Original Topic: {project['topic_prompt']}\n"
        f"Musical Genre: {project['genre']}\n\n"
        f"Draft Lyrics to Refine:\n\"\"\"\n{draft_lyrics}\n\"\"\"\n"
    )
    lyria_prompt = _generate_text(client, refine_model, system_instruction, prompt, temperature=0.25)

    title_model = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash")
    title_system = "Output only one short song title, no quotes, no punctuation, maximum five words."
    title_prompt = f"Create a title for this Lyria 3 prompt:\n\n{lyria_prompt}"
    try:
        title = _generate_text(client, title_model, title_system, title_prompt, temperature=0.4)
        title = title.replace('"', "").replace("'", "").strip()
    except Exception as title_error:
        logger.warning("Failed to generate title: %s", title_error)
        title = f"{project['genre']} Song #{project['id']}"
    return lyria_prompt, title


def _metadata_project(client: Any, project: dict[str, Any], final_text: str) -> dict[str, Any]:
    """Generate YouTube metadata from a completed Lyria prompt."""
    metadata_model = os.environ.get("GEMINI_METADATA_MODEL", os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash"))
    system_instruction = (
        "You generate YouTube metadata for AI-assisted music videos. Return valid JSON only with keys: "
        "youtube_title, youtube_description, youtube_tags. youtube_tags must be an array of 8-15 concise tags. "
        "The description must include one honest sentence disclosing AI involvement in the music and lyrics."
    )
    prompt = (
        f"Genre: {project['genre']}\n"
        f"Topic: {project['topic_prompt']}\n"
        f"Lyria Prompt / Final Lyrics:\n{final_text}\n"
    )
    raw = _generate_text(client, metadata_model, system_instruction, prompt, temperature=0.45)
    return _parse_metadata_json(raw)


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "api_key_configured": bool(api_key),
        "google_genai_importable": GENAI_IMPORT_ERROR is None,
    }


@app.get("/api/projects")
def list_projects() -> list[dict[str, Any]]:
    try:
        return database.get_projects()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Database error: {exc}") from exc


@app.get("/api/projects/{project_id}")
def get_project(project_id: int) -> dict[str, Any]:
    project = database.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@app.post("/api/projects")
def create_project(data: ProjectCreate) -> dict[str, Any]:
    try:
        return database.create_project(data.topic_prompt, data.genre)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to create project: {exc}") from exc


@app.put("/api/projects/{project_id}")
def update_project(project_id: int, data: ProjectUpdate) -> dict[str, Any]:
    project = database.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        database.update_project_status(
            project_id=project_id,
            status=data.status if data.status is not None else project["status"],
            error_log=data.error_log,
            audio_file_path=data.audio_file_path,
            video_file_path=data.video_file_path,
            title=data.title,
        )
        database.update_project_lyrics(
            project_id=project_id,
            draft_lyrics=data.draft_lyrics,
            final_lyrics=data.final_lyrics,
        )
        return database.get_project(project_id) or {}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to update project: {exc}") from exc


@app.post("/api/agent/draft")
def draft_lyrics(request: DraftRequest) -> dict[str, Any]:
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    client = _require_genai_client(request.project_id)
    draft_model = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash")
    system_instruction = (
        "You are an expert creative songwriter. Output only a full lyric draft, no commentary. "
        "Write in Urdu, English, or a natural mix when the genre supports it. Prioritize raw emotion, "
        "strong hooks, rhythmic phrasing, and enough structure for later conversion into a music prompt."
    )
    prompt = (
        f"Genre: {project['genre']}\n"
        f"Topic / Theme / Seed Idea: {project['topic_prompt']}\n\n"
        "Write a full lyric draft with verses, chorus/hook, bridge, and outro."
    )

    try:
        database.update_project_status(request.project_id, "generating_draft")
        lyrics_text = _generate_text(client, draft_model, system_instruction, prompt, temperature=1.2)
        database.update_project_draft(request.project_id, lyrics_text)
        return {"project_id": request.project_id, "draft_lyrics": lyrics_text, "status": "drafted"}
    except Exception as exc:
        err_msg = f"Gemini Draft Error: {exc}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg) from exc


@app.post("/api/agent/refine")
def refine_lyrics(request: RefineRequest) -> dict[str, Any]:
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    client = _require_genai_client(request.project_id)
    refine_model = os.environ.get("GEMINI_REFINE_MODEL", "gemini-2.5-flash")
    database.update_project_lyrics(request.project_id, draft_lyrics=request.draft_lyrics)

    system_instruction = (
        "You are a music-prompt engineer preparing a finished, copy-paste-ready prompt for "
        "Google Gemini's Lyria 3 music generator. Output ONLY the final prompt block, no commentary, "
        "in exactly this structure:\n\n"
        "Style: <genre, era, 2-3 production/instrument descriptors, tempo feel>\n"
        "Vocals: <gender, timbre, range - e.g. \"raspy male baritone\", \"airy female alto\">\n"
        "Lyrics:\n"
        "[Verse 1]\n"
        "...\n"
        "[Chorus]\n"
        "...\n"
        "[Verse 2]\n"
        "...\n"
        "[Bridge]\n"
        "...\n"
        "[Chorus]\n"
        "...\n"
        "[Outro]\n"
        "...\n\n"
        "Rules:\n"
        "- Never name a real, identifiable artist, band, or song.\n"
        "- Describe style by genre, era, and sonic qualities only.\n"
        "- Keep the draft meaning and emotional core, but smooth meter and weak rhymes.\n"
        "- Total sung duration should fit naturally within roughly 2.5-3 minutes."
    )
    prompt = (
        f"Original Topic: {project['topic_prompt']}\n"
        f"Musical Genre: {project['genre']}\n\n"
        f"Draft Lyrics to Refine:\n\"\"\"\n{request.draft_lyrics}\n\"\"\"\n"
    )

    try:
        database.update_project_status(request.project_id, "refining_lyrics")
        lyria_prompt = _generate_text(client, refine_model, system_instruction, prompt, temperature=0.25)

        title_model = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash")
        title_system = "Output only one short song title, no quotes, no punctuation, maximum five words."
        title_prompt = f"Create a title for this Lyria 3 prompt:\n\n{lyria_prompt}"
        try:
            title = _generate_text(client, title_model, title_system, title_prompt, temperature=0.4)
            title = title.replace('"', "").replace("'", "").strip()
        except Exception as title_error:
            logger.warning("Failed to generate title: %s", title_error)
            title = f"{project['genre']} Song #{project['id']}"

        database.update_project_refine(request.project_id, lyria_prompt, title=title)
        return {
            "project_id": request.project_id,
            "final_lyrics": lyria_prompt,
            "lyria_prompt": lyria_prompt,
            "title": title,
            "status": "audio_pending",
        }
    except Exception as exc:
        err_msg = f"Gemini Refine Error: {exc}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg) from exc


@app.post("/api/agent/metadata")
def generate_metadata(request: MetadataRequest) -> dict[str, Any]:
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    final_text = project.get("lyria_prompt") or project.get("final_lyrics")
    if not final_text:
        raise HTTPException(status_code=400, detail="Project has no final Lyria prompt yet.")

    client = _require_genai_client(request.project_id)
    metadata_model = os.environ.get("GEMINI_METADATA_MODEL", os.environ.get("GEMINI_DRAFT_MODEL", "gemini-2.5-flash"))
    system_instruction = (
        "You generate YouTube metadata for AI-assisted music videos. Return valid JSON only with keys: "
        "youtube_title, youtube_description, youtube_tags. youtube_tags must be an array of 8-15 concise tags. "
        "The description must include one honest sentence disclosing AI involvement in the music and lyrics."
    )
    prompt = (
        f"Genre: {project['genre']}\n"
        f"Topic: {project['topic_prompt']}\n"
        f"Lyria Prompt / Final Lyrics:\n{final_text}\n"
    )

    try:
        raw = _generate_text(client, metadata_model, system_instruction, prompt, temperature=0.45)
        metadata = _parse_metadata_json(raw)
        database.update_project_metadata(
            request.project_id,
            youtube_title=str(metadata["youtube_title"]).strip(),
            youtube_description=str(metadata["youtube_description"]).strip(),
            youtube_tags=metadata["youtube_tags"],
        )
        return {"project_id": request.project_id, **metadata}
    except Exception as exc:
        err_msg = f"Gemini Metadata Error: {exc}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, project["status"], error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg) from exc


@app.post("/api/agent/generate")
def generate_project(request: GenerateRequest) -> dict[str, Any]:
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    client = _require_genai_client(request.project_id)
    try:
        database.update_project_status(
            request.project_id,
            "generating_draft",
            error_log="[1/3] Drafting lyrics with Gemini.",
        )
        draft_lyrics = _draft_project(client, project)
        database.update_project_draft(request.project_id, draft_lyrics)

        project = database.get_project(request.project_id) or project
        database.update_project_status(
            request.project_id,
            "refining_lyrics",
            error_log="[2/3] Refining draft into a Lyria 3 prompt.",
        )
        lyria_prompt, title = _refine_project(client, project, draft_lyrics)
        database.update_project_refine(request.project_id, lyria_prompt, title=title)

        project = database.get_project(request.project_id) or project
        database.update_project_status(
            request.project_id,
            "audio_pending",
            error_log="[3/3] Generating YouTube metadata.",
        )
        metadata = _metadata_project(client, project, lyria_prompt)
        database.update_project_metadata(
            request.project_id,
            youtube_title=str(metadata["youtube_title"]).strip(),
            youtube_description=str(metadata["youtube_description"]).strip(),
            youtube_tags=metadata["youtube_tags"],
        )
        database.update_project_status(
            request.project_id,
            "audio_pending",
            error_log="Ready for Lyria audio. Place synthgrid_PROJECTID_anything.mp3 in the hotfolder.",
        )
        return {
            "project_id": request.project_id,
            "draft_lyrics": draft_lyrics,
            "final_lyrics": lyria_prompt,
            "lyria_prompt": lyria_prompt,
            "title": title,
            "status": "audio_pending",
            **metadata,
        }
    except Exception as exc:
        err_msg = f"Gemini Generate Error: {exc}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg) from exc


@app.post("/api/projects/{project_id}/reset")
def reset_project(project_id: int) -> dict[str, Any]:
    project = database.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        status = "drafted" if project.get("draft_lyrics") else "ideation"
        database.update_project_fields(
            project_id,
            status=status,
            error_log="",
            audio_file_path="",
            video_file_path="",
            quality_gate_passed=0,
            quality_gate_report="",
        )
        return database.get_project(project_id) or {}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to reset project: {exc}") from exc
