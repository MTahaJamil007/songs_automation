import os
import sys
import logging
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("SynthGrid-Backend")

# Add current dir to path for imports
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import database

# Initialize Database on Startup
try:
    database.init_db()
    logger.info("Database initialized successfully.")
except Exception as e:
    logger.error(f"Failed to initialize database: {e}")

app = FastAPI(title="SynthGrid API", description="AI Music Command Center & Automated Video Pipeline")

# Configure CORS so local HTML file can talk to it
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Workspace directory if it exists, to serve generated audios, images, videos
workspace_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "workspace"))
os.makedirs(workspace_dir, exist_ok=True)
os.makedirs(os.path.join(workspace_dir, "audio"), exist_ok=True)
os.makedirs(os.path.join(workspace_dir, "images"), exist_ok=True)
os.makedirs(os.path.join(workspace_dir, "videos"), exist_ok=True)
os.makedirs(os.path.join(workspace_dir, "hotfolder"), exist_ok=True)

app.mount("/workspace", StaticFiles(directory=workspace_dir), name="workspace")

# Initialize Gemini SDK
import google.generativeai as genai
api_key = os.environ.get("GEMINI_API_KEY")
if api_key:
    genai.configure(api_key=api_key)
    logger.info("Google GenAI SDK configured.")
else:
    logger.warning("GEMINI_API_KEY is not set in environment. Gemini features will fail until a key is supplied.")

# Pydantic Schemas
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

@app.get("/api/health")
def health_check():
    return {"status": "ok", "api_key_configured": bool(api_key)}

@app.get("/api/projects")
def list_projects():
    try:
        return database.get_projects()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

@app.get("/api/projects/{project_id}")
def get_project(project_id: int):
    project = database.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project

@app.post("/api/projects")
def create_project(data: ProjectCreate):
    try:
        project = database.create_project(data.topic_prompt, data.genre)
        return project
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create project: {str(e)}")

@app.put("/api/projects/{project_id}")
def update_project(project_id: int, data: ProjectUpdate):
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
            title=data.title
        )
        database.update_project_lyrics(
            project_id=project_id,
            draft_lyrics=data.draft_lyrics,
            final_lyrics=data.final_lyrics
        )
        return database.get_project(project_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update project: {str(e)}")

@app.post("/api/agent/draft")
def draft_lyrics(request: DraftRequest):
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    # Retrieve API key
    local_api_key = os.environ.get("GEMINI_API_KEY")
    if not local_api_key:
        err_msg = "GEMINI_API_KEY is not configured. Please add it to your .env file."
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=400, detail=err_msg)
    
    genai.configure(api_key=local_api_key)
    
    draft_model = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-1.5-flash")
    
    # System Instruction for Agent 1
    system_instruction = (
        "You are an expert creative songwriter. Your goal is to write a highly creative, "
        "imaginative, and uninhibited lyric draft based on the user's topic and genre. "
        "Emphasize raw emotion, catchy hooks, and rhythmic rhymes. "
        "Write in Urdu, English, or a mix of both if appropriate for the genre. "
        "Do not include any chat filler or explanations; output only the lyrics."
    )
    
    prompt = (
        f"Genre: {project['genre']}\n"
        f"Topic / Theme / Seed Idea: {project['topic_prompt']}\n\n"
        f"Please write a full lyric draft. Include a structure with a Hook/Chorus, Verses, and a Bridge."
    )
    
    try:
        database.update_project_status(request.project_id, "generating_draft")
        model = genai.GenerativeModel(
            model_name=draft_model,
            system_instruction=system_instruction
        )
        
        response = model.generate_content(
            prompt,
            generation_config={"temperature": 1.2} # high variance
        )
        
        lyrics_text = response.text.strip()
        database.update_project_draft(request.project_id, lyrics_text)
        
        return {"project_id": request.project_id, "draft_lyrics": lyrics_text, "status": "drafted"}
        
    except Exception as e:
        err_msg = f"Gemini Draft Error: {str(e)}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg)

@app.post("/api/agent/refine")
def refine_lyrics(request: RefineRequest):
    project = database.get_project(request.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    # Retrieve API key
    local_api_key = os.environ.get("GEMINI_API_KEY")
    if not local_api_key:
        err_msg = "GEMINI_API_KEY is not configured. Please add it to your .env file."
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=400, detail=err_msg)
        
    genai.configure(api_key=local_api_key)
    
    refine_model = os.environ.get("GEMINI_REFINE_MODEL", "gemini-1.5-pro")
    
    # Save the current draft state if the user edited it in the front-end
    database.update_project_lyrics(request.project_id, draft_lyrics=request.draft_lyrics)
    
    # System Instruction for Agent 2 (Pro)
    system_instruction = (
        "You are an expert lyric editor and structural polish agent. "
        "You take draft lyrics and optimize them for modern AI audio models (like Suno or Udio). "
        "Ensure structural integrity, fix weak rhymes, clean up the flow, and structure the lyrics "
        "strictly with uppercase bracketed AI prompt tags, such as:\n"
        "[Verse 1]\n"
        "[Chorus]\n"
        "[Verse 2]\n"
        "[Bridge]\n"
        "[Chorus]\n"
        "[Outro]\n\n"
        "Verify that the poetic meter is smooth. Do not add any conversational text, introductory statements, "
        "or explanations. Return ONLY the refined lyrics with structure tags."
    )
    
    prompt = (
        f"Original Topic: {project['topic_prompt']}\n"
        f"Musical Genre: {project['genre']}\n\n"
        f"Draft Lyrics to Refine:\n"
        f"\"\"\"\n{request.draft_lyrics}\n\"\"\"\n\n"
        f"Please provide the final structurally polished version ready to copy-paste."
    )
    
    try:
        database.update_project_status(request.project_id, "refining_lyrics")
        model = genai.GenerativeModel(
            model_name=refine_model,
            system_instruction=system_instruction
        )
        
        response = model.generate_content(
            prompt,
            generation_config={"temperature": 0.2} # low temperature for strict adherence
        )
        
        refined_lyrics = response.text.strip()
        
        # Also generate a quick title dynamically using Gemini Flash
        title_model_name = os.environ.get("GEMINI_DRAFT_MODEL", "gemini-1.5-flash")
        title_prompt = f"Based on these lyrics, generate a very catchy, short song title (max 5 words, do not include quotes or punctuation):\n\n{refined_lyrics}"
        
        try:
            title_model = genai.GenerativeModel(model_name=title_model_name)
            title_response = title_model.generate_content(title_prompt)
            title = title_response.text.strip().replace('"', '').replace("'", "")
        except Exception as te:
            logger.warning(f"Failed to generate title: {te}")
            title = f"{project['genre']} Song #{project['id']}"
            
        # Update final lyrics, title, and set status to 'audio_pending'
        database.update_project_refine(request.project_id, refined_lyrics, title=title)
        
        return {"project_id": request.project_id, "final_lyrics": refined_lyrics, "title": title, "status": "audio_pending"}
        
    except Exception as e:
        err_msg = f"Gemini Refine Error: {str(e)}"
        logger.error(err_msg)
        database.update_project_status(request.project_id, "failed", error_log=err_msg)
        raise HTTPException(status_code=500, detail=err_msg)

@app.post("/api/projects/{project_id}/reset")
def reset_project(project_id: int):
    project = database.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        # Reset to draft/ideation based on what is available
        status = "ideation"
        if project["draft_lyrics"]:
            status = "drafted"
        database.update_project_status(
            project_id=project_id,
            status=status,
            error_log="",
            audio_file_path="",
            video_file_path=""
        )
        return database.get_project(project_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to reset project: {str(e)}")
