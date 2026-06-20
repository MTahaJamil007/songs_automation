SynthGrid: AI Music Command Center & Automated Video Pipeline

Comprehensive Software Requirements Specification (SRS) & System Architecture Master Plan

This document serves as the definitive technical blueprint and operational roadmap for the SynthGrid project. It is meticulously structured to provide clear, actionable instructions for AI-assisted development tools (such as Cline, Aider, or Roo Code) and solo software engineers. By defining strict boundaries between the user interface, the API orchestration layer, and the local file-processing engine, this specification ensures the creation of a highly scalable, cost-efficient, and fault-tolerant content generation pipeline.

1. System Overview

SynthGrid is a robust, hybrid microservices application engineered specifically to automate the heavy lifting of producing high-quality, AI-generated music videos while completely bypassing exorbitant third-party API costs for audio generation. It achieves this by strictly decoupling the lyric generation pipeline (which leverages highly capable, virtually free text APIs) from the computationally expensive audio generation phase (which the user triggers manually via a free-tier Web UI). Once the audio is downloaded, the system seamlessly retakes control, fully automating the final video rendering via a highly resilient local "Hot Folder" watcher.

To ensure maximum modularity and ease of debugging, the system is segmented into three distinct, loosely coupled components:

The Dashboard (Frontend - The Creative Hub): A sleek, locally-hosted HTML/JS/Tailwind interface. This serves as the user's creative control center for ideation, tracking project states, and overseeing the generation process. It acts as a lightweight client that communicates asynchronously with the backend, ensuring a snappy, responsive experience without the overhead of heavy frontend frameworks.

The Brain (FastAPI Backend - The Orchestrator): The central nervous system of SynthGrid. It handles persistent state management via SQLite database interactions and choreographs the complex API calls to the Gemini models. It employs an "Agentic Workflow," utilizing two distinct AI profiles (Agent 1 for rapid, creative drafting; Agent 2 for meticulous structural editing) to guarantee high-quality lyrical output.

The Engine (Background Python Worker - The Factory): A completely headless, local watchdog script that operates invisibly in the system background. It actively listens for downloaded audio files in the user's OS, triggers a cascade of data-processing tasks, and automatically renders beat-matched .ass lyric videos using advanced machine learning transcription (WhisperX) and high-performance multimedia frameworks (FFmpeg).

2. Tech Stack Justification and Architecture

The chosen technology stack prioritizes zero-configuration setups, local execution, lightning-fast iteration cycles, and minimal dependency bloat.

Frontend: Vanilla HTML5, JavaScript, Tailwind CSS (via CDN), and FontAwesome.

Rationale: By avoiding build steps (like Webpack or Vite) and heavy frameworks (like React or Angular), the frontend remains an instantly executable, easily modifiable single file. Tailwind ensures a modern, responsive UI right out of the box.

Backend API: Python 3.11+, FastAPI, Uvicorn.

Rationale: FastAPI is chosen for its native asynchronous capabilities (async/await), which are critical when waiting for long-running AI API calls. It also automatically generates interactive OpenAPI (/docs) documentation, drastically speeding up frontend integration and testing.

Database: SQLite3 (via Python's standard sqlite3 library or a lightweight ORM like SQLAlchemy/SQLModel).

Rationale: SQLite requires no separate server processes, user management, or complex configurations. The entire state of the application is encapsulated in a single local .db file, making backups, resets, and version control effortless.

AI SDK: google-generativeai package.

Strategy: Leveraging Gemini 2.5 Flash for Agent 1 (prioritizing high-speed, high-variance creative output) and Gemini 2.5 Pro for Agent 2 (prioritizing deep reasoning, structural adherence, and formatting precision).

Video Render Engine:

watchdog: For cross-platform, efficient file system event monitoring without heavy polling overhead.

whisperx: Chosen over standard Whisper for its forced-alignment capabilities, yielding exact word-level timestamps essential for high-fidelity karaoke effects.

ffmpeg-python: A robust wrapper for the industry-standard FFmpeg, allowing complex video filtering and subtitle baking via Python subprocesses.

3. Database Schema (SQLite)

The system relies on a state-machine-driven database architecture. The status field is the most critical component, acting as the ultimate source of truth that dictates which UI elements are active and which background processes should trigger.

Table: projects

id (Integer, Primary Key): Auto-incrementing unique identifier.

title (String, max 100): A human-readable title generated dynamically based on the topic.

genre (String, max 50): The selected musical style (e.g., "Urdu Trap", "Synthwave").

topic_prompt (Text): The raw seed idea or emotional direction provided by the user.

draft_lyrics (Text, nullable): The raw, unformatted output generated by Agent 1.

final_lyrics (Text, nullable): The polished, structurally sound lyrics refined by Agent 2.

status (String): A strict enumerated state tracking the project lifecycle. Valid states: 'ideation', 'drafted', 'refined', 'audio_pending', 'video_processing', 'completed', 'failed'.

created_at (Timestamp): UTC timestamp of project initialization for sorting the history sidebar.

audio_file_path (String, nullable): The absolute local system path where the watchdog moved the final MP3/WAV.

video_file_path (String, nullable): The absolute local system path to the rendered MP4 output.

error_log (Text, nullable): Captures any tracebacks or API failures for debugging.

4. API Endpoints (FastAPI Orchestration)

The backend exposes a clean RESTful interface. Each endpoint handles specific business logic, data validation, and error catching to ensure the frontend never crashes due to malformed AI responses.

GET /api/projects:

Function: Retrieves a lightweight list of all projects, ordered by created_at descending.

Output: JSON array used to populate the frontend sidebar history.

POST /api/projects:

Function: Initializes a new project row in the database with the topic_prompt and genre, setting the status to 'ideation'.

POST /api/agent/draft:

Input: project_id, topic, genre

Action: Constructs a dynamic prompt instructing Agent 1 to act as an uninhibited, creative lyricist. Calls Gemini 2.5 Flash with a high temperature (1.2) to encourage unique rhymes and unexpected cultural references.

Output: Returns the raw draft string, updates the database draft_lyrics, and transitions the DB status to 'drafted'.

POST /api/agent/refine:

Input: project_id, draft_lyrics

Action: Constructs a strict analytical prompt for Agent 2. Calls Gemini 2.5 Pro with a very low temperature (0.2) to force logical consistency. The model is instructed to fix poetic meter, improve flow, and strictly inject structural tags (e.g., [Verse 1], [Chorus], [Bridge]) required by AI audio generators.

Output: Returns the final, copy-paste-ready prompt string, updates final_lyrics, and transitions DB status to 'refined', moving the project into the 'audio_pending' state.

5. The "Hot Folder" Video Engine Specification

The video_watcher.py script is a resilient, continuously running daemon. It must handle edge cases like incomplete file downloads, corrupted audio, or overlapping processing jobs.

Workflow Trigger & Safety Mechanisms:

The watchdog observer monitors the user's designated Downloads directory.

It listens for on_created and on_modified events for files matching a specific regex or naming convention (e.g., synthgrid_*.wav).

Safety Lock: Before processing, the script implements a "file size stabilization" check (polling the file size every 1 second until it stops growing) to ensure the browser has completely finished downloading the audio file before locking it for reading.

Advanced Execution Pipeline:

Move & Link: Safely moves the verified audio file from the messy Downloads folder to a structured workspace/audio/ directory. It queries the SQLite DB for the most recent project stuck in the 'audio_pending' state and links the file path to that record, updating the status to 'video_processing'.

Thumbnail Generation: Utilizes the Gemini API (Nano Banana Pro / Image model endpoint). It formulates an image generation prompt using the original topic_prompt and genre, requesting a moody, 16:9 cinematic background. The resulting image is saved locally to workspace/images/.

High-Precision Transcription: Executes WhisperX against the audio file. Unlike standard transcription, WhisperX performs forced phoneme alignment, outputting a JSON payload that contains the exact start and end millisecond for every single word spoken in the track.

Advanced Subtitle Baking: A custom Python utility parses the WhisperX JSON array. It programmatically calculates line breaks (to prevent text overflowing the screen bounds) and generates an .ass (Advanced SubStation Alpha) subtitle file. The script injects specific ASS override tags ({\k...}) to create a dynamic karaoke effect, where each word changes from a primary color (e.g., White) to an accent color (e.g., Cyan) precisely as the singer vocalizes it.

FFmpeg Hardware-Accelerated Render: Constructs and executes a complex ffmpeg subprocess command. This command multiplexes three distinct layers:

Base: The AI-generated static background image, looped for the duration of the audio.

Audio/Visualizer: The audio file itself, piped through a complex filtergraph (e.g., showwaves=s=1920x200:mode=cline:colors=cyan) to overlay a dynamic waveform at the bottom of the screen.

Text: The ass=lyrics.ass video filter, which burns the styled karaoke subtitles directly into the video frames.

Note: The command should be optimized for speed, utilizing hardware encoders (like h264_nvenc or hevc_videotoolbox) if available on the host machine.

Cleanup & Notification: Moves the final, heavily optimized MP4 file to a pristine Completed_Videos folder. It updates the database status to 'completed' and can optionally trigger an OS-level notification (e.g., using plyer) to alert the user that their video is ready for YouTube upload.

6. Phased Implementation Plan for the AI Agent

To ensure systematic development and prevent overwhelming the coding agent, development must proceed in strictly isolated phases.

Phase 1: Backend Foundation & Architecture Setup

Initialize the Python virtual environment (venv) and create the requirements.txt.

Install core dependencies: fastapi, uvicorn, google-generativeai, pydantic.

Construct database.py: Define the SQLite connection, cursor management, and table creation scripts based on the schema.

Construct main.py: Set up the FastAPI application boilerplate, configure CORS middleware to allow local HTML access, and define basic health-check endpoints.

Validation: The server must run successfully via uvicorn main:app --reload without errors.

Phase 2: The AI Agent Orchestration

Implement the Google GenAI SDK logic within main.py.

Securely load API keys via .env variables using python-dotenv.

Craft and hardcode the highly specific system instructions (System Prompts) for Agent 1 (Flash) and Agent 2 (Pro).

Wire up the /api/agent/draft and /api/agent/refine endpoints to handle asynchronous LLM calls and parse the responses.

Validation: Test endpoints extensively via the FastAPI Swagger UI (http://localhost:8000/docs) to ensure prompt chaining works and the DB updates correctly.

Phase 3: Frontend Integration & State Binding

Ingest the provided index.html frontend file.

Replace all mock Javascript (setTimeout blocks) with robust fetch() or axios calls pointing to the newly created FastAPI endpoints.

Implement error handling in the UI (e.g., showing toasts if the API fails or times out).

Ensure the sidebar dynamically fetches and renders project history from the SQLite database on page load.

Validation: Full end-to-end test. A user should be able to type a prompt, see Agent 1 draft it, see Agent 2 refine it, and view the project in the sidebar.

Phase 4: The Watchdog Engine (File System Hook)

Create the standalone video_watcher.py script.

Implement the watchdog library's observer and event handler loops.

Build the safety mechanisms (file size stabilization) to handle slow browser downloads.

Write placeholder/mock functions for the WhisperX and FFmpeg steps to first verify that file routing, directory creation, and database state updates ('video_processing' -> 'completed') function flawlessly.

Validation: Manually dropping a .wav file into the Downloads folder should result in it being moved, and the DB status updating automatically.

Phase 5: The Video Assembly Engine (Final Integration)

Install the heavy multimedia dependencies: whisperx and ffmpeg-python. (Note: Ensure the host machine has FFmpeg installed at the OS level).

Write the complex translation logic that converts WhisperX's flat JSON word timestamps into the highly specific syntax of .ass subtitle files, ensuring proper color codes and alignment.

Construct and tune the final FFmpeg subprocess command to successfully merge the image, audio, visualizer, and subtitles.

Validation: End-to-end automated render of a fully stylized, beat-matched lyrical video suitable for immediate social media publication.