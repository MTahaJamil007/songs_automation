import os
import sys
import re
import time
import subprocess
import logging
from datetime import datetime
from dotenv import load_dotenv

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - [%(levelname)s] - %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher.log"), encoding="utf-8")
    ]
)
logger = logging.getLogger("SynthGrid-Watcher")

# Load environment configuration sharing with backend
backend_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend")
dotenv_path = os.path.join(backend_dir, ".env")
if os.path.exists(dotenv_path):
    load_dotenv(dotenv_path)
    logger.info(f"Loaded environment config from {dotenv_path}")
else:
    logger.warning("No backend/.env file found! Falling back to standard env variables.")

# Add backend directory to path for database actions
sys.path.append(backend_dir)
import database

# Check for essential paths and create workspace directories
workspace_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "workspace"))
audio_dir = os.path.join(workspace_dir, "audio")
images_dir = os.path.join(workspace_dir, "images")
videos_dir = os.path.join(workspace_dir, "videos")
hotfolder_dir = os.path.join(workspace_dir, "hotfolder")

for d in [audio_dir, images_dir, videos_dir, hotfolder_dir]:
    os.makedirs(d, exist_ok=True)

# OS Notification helper using plyer
def send_notification(title, message):
    try:
        from plyer import notification
        notification.notify(
            title=title,
            message=message,
            app_name="SynthGrid",
            timeout=5
        )
    except Exception as e:
        logger.debug(f"OS Notification skipped: {e}")

# FFmpeg Path Resolver
def get_ffmpeg_command(cmd_name="ffmpeg"):
    env_ffmpeg = os.environ.get("FFMPEG_PATH")
    if env_ffmpeg and os.path.exists(env_ffmpeg):
        # If user pointed to the direct executable
        if env_ffmpeg.endswith(".exe") and cmd_name == "ffmpeg":
            return env_ffmpeg
        # If it points to a bin directory
        executable = os.path.join(env_ffmpeg, f"{cmd_name}.exe" if os.name == "nt" else cmd_name)
        if os.path.exists(executable):
            return executable
    return cmd_name

# Probe audio file duration using ffprobe
def get_audio_duration(audio_path):
    ffprobe_cmd = get_ffmpeg_command("ffprobe")
    try:
        cmd = [
            ffprobe_cmd,
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            audio_path
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        return float(result.stdout.strip())
    except Exception as e:
        logger.error(f"FFprobe failed to get audio duration: {e}. Defaulting to 180.0s")
        return 180.0

# Generate ASS timestamps string formatter (h:mm:ss.cc)
def format_ass_time(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    c = int(round((seconds - int(seconds)) * 100))
    if c >= 100:
        s += 1
        c = 0
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"

# Generation fallback for premium gradient background using Pillow
def generate_gradient_background(genre, title, output_path):
    logger.info(f"Generating beautiful PIL fallback gradient background for genre: {genre}")
    try:
        from PIL import Image, ImageDraw, ImageFont
        
        # 1920x1080 canvas
        img = Image.new("RGB", (1920, 1080))
        draw = ImageDraw.Draw(img)
        
        # Theme color combinations
        genre_lower = genre.lower()
        if "trap" in genre_lower or "urdu" in genre_lower:
            c1 = (10, 10, 26)     # deep violet
            c2 = (141, 10, 56)    # neon crimson
        elif "synth" in genre_lower or "retro" in genre_lower or "cyber" in genre_lower:
            c1 = (54, 9, 109)     # deep retro magenta
            c2 = (10, 37, 100)    # deep blue
        elif "lo-fi" in genre_lower or "acoustic" in genre_lower:
            c1 = (139, 92, 26)    # warm amber
            c2 = (30, 41, 59)     # slate-800
        else:
            c1 = (15, 23, 42)     # charcoal
            c2 = (88, 28, 135)    # purple-900
            
        # Write vertical linear gradient
        for y in range(1080):
            r = int(c1[0] + (c2[0] - c1[0]) * (y / 1080))
            g = int(c1[1] + (c2[1] - c1[1]) * (y / 1080))
            b = int(c1[2] + (c2[2] - c1[2]) * (y / 1080))
            draw.line([(0, y), (1920, y)], fill=(r, g, b))
            
        # Draw retro grid shapes for synthwave
        if "synth" in genre_lower or "retro" in genre_lower:
            # Draw perspective lines/grid at bottom half
            for i in range(11):
                y = 650 + int(i * i * 3.5)
                if y < 1080:
                    draw.line([(0, y), (1920, y)], fill=(236, 72, 153), width=1)
            
        # Attempt to load fonts
        font_title = None
        font_sub = None
        for font_name in ["Outfit-Bold.ttf", "arialbd.ttf", "arial.ttf", "msyh.ttc"]:
            try:
                font_title = ImageFont.truetype(font_name, 75)
                font_sub = ImageFont.truetype(font_name, 32)
                break
            except IOError:
                continue
        if not font_title:
            font_title = ImageFont.load_default()
            font_sub = ImageFont.load_default()
            
        title_text = title.upper()
        genre_text = f"GENRE: {genre.upper()}"
        
        # Center texts
        try:
            t_bbox = draw.textbbox((0, 0), title_text, font=font_title)
            t_w = t_bbox[2] - t_bbox[0]
            g_bbox = draw.textbbox((0, 0), genre_text, font=font_sub)
            g_w = g_bbox[2] - g_bbox[0]
        except AttributeError:
            # Fallback for older PIL
            t_w = len(title_text) * 40
            g_w = len(genre_text) * 16
            
        # Drawing
        draw.text(((1920 - t_w)//2, 380), title_text, fill=(255, 255, 255), font=font_title)
        draw.text(((1920 - g_w)//2, 500), genre_text, fill=(6, 182, 212), font=font_sub)
        
        img.save(output_path)
        logger.info(f"PIL fallback gradient background saved to {output_path}")
        return True
    except Exception as ex:
        logger.error(f"Failed to generate PIL fallback gradient: {ex}")
        return False

# Generate Background Image using Imagen
def generate_background_art(project, output_path):
    topic = project["topic_prompt"]
    genre = project["genre"]
    
    # Check if API Key is configured
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.warning("GEMINI_API_KEY not configured. Skipping Imagen generation.")
        generate_gradient_background(genre, project["title"], output_path)
        return
        
    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        
        image_prompt = (
            f"A gorgeous, atmospheric cinematic widescreen 16:9 widescreen 4k landscape. "
            f"Aesthetic style matches '{genre}' music. Details: {topic}. "
            f"Vibrant colors, rich lighting, digital art, high fidelity, no text, no signatures."
        )
        
        logger.info(f"Calling Imagen API for prompt: {image_prompt[:60]}...")
        
        # Use ImageGenerationModel
        model = genai.ImageGenerationModel("imagen-3.0-generate-002")
        result = model.generate_images(
            prompt=image_prompt,
            number_of_images=1,
            aspect_ratio="16:9"
        )
        
        if result and result.images:
            result.images[0].image.save(output_path)
            logger.info(f"Imagen background successfully generated and saved to {output_path}")
        else:
            raise Exception("Imagen API returned empty image results.")
            
    except Exception as e:
        logger.error(f"Imagen image generation failed: {e}. Falling back to gradient.")
        generate_gradient_background(genre, project["title"], output_path)

# Heuristic Aligner for word timestamps
def run_heuristic_aligner(audio_path, lyrics_text):
    logger.info("Running Heuristic time-division lyric aligner...")
    duration = get_audio_duration(audio_path)
    
    # Process text lines
    raw_lines = lyrics_text.splitlines()
    lines_data = []
    
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        # Skip bracket structure tags
        if line.startswith("[") and line.endswith("]"):
            continue
        lines_data.append(line)
        
    if not lines_data:
        lines_data = ["(Instrumental / Vocal track)"]
        
    # Standard pacing timeline
    intro_padding = duration * 0.08  # 8% of song instrumental intro
    outro_padding = duration * 0.05  # 5% fade out padding
    vocal_window = duration - intro_padding - outro_padding
    
    line_duration = vocal_window / len(lines_data)
    aligned_lines = []
    
    for i, line_text in enumerate(lines_data):
        line_start = intro_padding + i * line_duration
        # Each line takes 85% of its allocated slot, leaving 15% silence/pause
        line_end = line_start + line_duration * 0.85
        
        words = line_text.split()
        if not words:
            continue
            
        word_duration = (line_end - line_start) / len(words)
        word_list = []
        for j, w in enumerate(words):
            w_start = line_start + j * word_duration
            w_end = w_start + word_duration
            word_list.append({
                "word": w,
                "start": w_start,
                "end": w_end
            })
        aligned_lines.append(word_list)
        
    return aligned_lines

# Main alignment selector (WhisperX -> Whisper -> Heuristic)
def align_lyrics(audio_path, lyrics_text):
    # Try WhisperX
    try:
        logger.info("Attempting WhisperX transcription...")
        import whisperx
        import torch
        
        device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info(f"WhisperX loading models on device: {device}...")
        
        # Load whisperx model
        model = whisperx.load_model("tiny", device, compute_type="float32")
        audio = whisperx.load_audio(audio_path)
        
        # Transcribe
        result = model.transcribe(audio, batch_size=16)
        
        # Load forced aligner model
        model_a, metadata = whisperx.load_align_model(language_code=result["language"], device=device)
        aligned_result = whisperx.align(result["segments"], model_a, metadata, audio, device, return_char_alignments=False)
        
        # Convert WhisperX aligned segments to lines-words structure
        lines_data = []
        for segment in aligned_result["segments"]:
            if "words" in segment:
                word_list = []
                for w in segment["words"]:
                    if "start" in w and "end" in w:
                        word_list.append({
                            "word": w["word"],
                            "start": w["start"],
                            "end": w["end"]
                        })
                if word_list:
                    lines_data.append(word_list)
        
        if lines_data:
            logger.info("WhisperX alignment complete!")
            return lines_data
        else:
            raise Exception("WhisperX returned empty aligned words.")
            
    except Exception as wx_err:
        logger.warning(f"WhisperX failed: {wx_err}. Trying standard Whisper...")
        
        # Try standard Whisper
        try:
            import whisper
            logger.info("Loading standard Whisper model...")
            model = whisper.load_model("tiny")
            
            result = model.transcribe(audio_path, word_timestamps=True)
            lines_data = []
            
            for segment in result["segments"]:
                if "words" in segment:
                    word_list = []
                    for w in segment["words"]:
                        word_list.append({
                            "word": w["word"],
                            "start": w["start"],
                            "end": w["end"]
                        })
                    if word_list:
                        lines_data.append(word_list)
            
            if lines_data:
                logger.info("Standard Whisper alignment complete!")
                return lines_data
            else:
                raise Exception("Whisper returned empty word segments.")
                
        except Exception as w_err:
            logger.warning(f"Standard Whisper failed: {w_err}. Falling back to Heuristic Aligner.")
            return run_heuristic_aligner(audio_path, lyrics_text)

# Build ASS Subtitle contents
def create_ass_subtitles(lines_data):
    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        # Style: White font fills, highlights with Neon Cyan (&H00FFFF00 in ABGR color formatting)
        "Style: Default,Outfit,55,&H00FFFFFF,&H00FFFF00,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,0,2,10,10,135,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
    ]
    
    for words in lines_data:
        if not words:
            continue
        line_start = words[0]["start"]
        line_end = words[-1]["end"]
        
        k_text = ""
        prev_end = line_start
        
        for idx, w in enumerate(words):
            word_txt = w["word"]
            w_start = w["start"]
            w_end = w["end"]
            
            # Duration in centiseconds
            w_dur = int(round((w_end - w_start) * 100))
            if w_dur < 1:
                w_dur = 1
                
            gap = int(round((w_start - prev_end) * 100))
            if gap > 0:
                k_text += f"{{\\k{gap}}} "
                
            k_text += f"{{\\k{w_dur}}}{word_txt}"
            # Add space if not last word
            if idx < len(words) - 1:
                k_text += " "
                
            prev_end = w_end
            
        start_str = format_ass_time(line_start)
        end_str = format_ass_time(line_end)
        
        ass_lines.append(f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{k_text}")
        
    return "\n".join(ass_lines)

# Process automation pipeline for project
def process_project_pipeline(project_id, original_audio_path):
    project = database.get_project(project_id)
    if not project:
        logger.error(f"Cannot run pipeline: project ID {project_id} does not exist.")
        return
        
    logger.info(f"=== Starting SynthGrid Automation Pipeline for Project {project_id}: '{project['title']}' ===")
    
    # Paths setup
    audio_filename = f"synthgrid_{project_id}{os.path.splitext(original_audio_path)[1]}"
    target_audio_path = os.path.join(audio_dir, audio_filename)
    bg_image_path = os.path.join(images_dir, f"synthgrid_{project_id}.png")
    ass_path = os.path.join(videos_dir, f"synthgrid_{project_id}.ass")
    output_video_path = os.path.join(videos_dir, f"synthgrid_{project_id}.mp4")
    
    try:
        # Move audio file into structured audio/ folder
        logger.info(f"Moving file: {original_audio_path} -> {target_audio_path}")
        if os.path.exists(target_audio_path):
            os.remove(target_audio_path)
        os.rename(original_audio_path, target_audio_path)
        
        # Update database with current state
        database.update_project_status(
            project_id=project_id,
            status="video_processing",
            audio_file_path=target_audio_path,
            error_log="[0/4] Initializing video render pipeline..."
        )
        
        # Step 1: Generate Background Art
        logger.info("Step 1/4: Background Image Generation...")
        database.update_project_status(project_id, "video_processing", error_log="[1/4] Generating background art...")
        generate_background_art(project, bg_image_path)
        database.update_project_status(project_id, "video_processing", error_log="Completed background image.")
        
        # Step 2: High-Precision Transcription
        logger.info("Step 2/4: Transcription...")
        database.update_project_status(project_id, "video_processing", error_log="[2/4] Transcribing audio frequencies...")
        lyrics_to_transcribe = project["final_lyrics"] or project["draft_lyrics"] or ""
        aligned_words = align_lyrics(target_audio_path, lyrics_to_transcribe)
        database.update_project_status(project_id, "video_processing", error_log="Completed lyrics transcription.")
        
        # Step 3: Bake Subtitles
        logger.info("Step 3/4: Writing subtitles ASS file...")
        ass_content = create_ass_subtitles(aligned_words)
        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(ass_content)
        logger.info(f"ASS file written: {ass_path}")
        
        # Step 4: FFmpeg multiplex compile
        logger.info("Step 4/4: Compiling video using FFmpeg...")
        database.update_project_status(project_id, "video_processing", error_log="[3/4] Compiling video with FFmpeg...")
        
        ffmpeg_bin = get_ffmpeg_command("ffmpeg")
        
        # Relative file paths to evade FFmpeg colon-backslash escaping bugs on Windows
        # We run the command with working directory = videos_dir (where ass is written)
        rel_bg_path = os.path.relpath(bg_image_path, videos_dir)
        rel_audio_path = os.path.relpath(target_audio_path, videos_dir)
        rel_ass_name = f"synthgrid_{project_id}.ass"
        rel_output_name = f"synthgrid_{project_id}.mp4"
        
        # FFmpeg visualizer + ASS subtitle filters multiplex graph
        filter_graph = (
            f"[1:a]showwaves=s=1920x220:mode=cline:colors=0x06b6d4@0.6:rate=30[vis];"
            f"[0:v][vis]overlay=x=0:y=820:shortest=1[bg_vis];"
            f"[bg_vis]ass={rel_ass_name}[outv]"
        )
        
        cmd = [
            ffmpeg_bin,
            "-y",
            "-loop", "1",
            "-i", rel_bg_path,
            "-i", rel_audio_path,
            "-filter_complex", filter_graph,
            "-map", "[outv]",
            "-map", "1:a",
            "-c:a", "copy",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-shortest",
            rel_output_name
        ]
        
        logger.info(f"Running FFmpeg command in {videos_dir}: {' '.join(cmd)}")
        
        # Execute Subprocess
        result = subprocess.run(cmd, cwd=videos_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        
        if result.returncode != 0:
            raise Exception(f"FFmpeg compile failed (code {result.returncode}):\n{result.stderr}")
            
        logger.info(f"Video compiled successfully: {output_video_path}")
        
        # Clean up temporary ASS file
        if os.path.exists(ass_path):
            os.remove(ass_path)
            
        # Update database project completed status
        database.update_project_status(
            project_id=project_id,
            status="completed",
            video_file_path=output_video_path,
            error_log=""
        )
        
        logger.info(f"=== Project {project_id} Render Complete! ===")
        send_notification("SynthGrid Complete", f"Rendered project '{project['title']}' successfully!")
        
    except Exception as err:
        err_msg = f"Watchdog pipeline error: {str(err)}"
        logger.error(err_msg)
        # Update status to failed and store log
        database.update_project_status(
            project_id=project_id,
            status="failed",
            error_log=err_msg
        )
        send_notification("SynthGrid Render Failed", f"Project {project_id} compile crashed.")

# File created event logic
def on_file_created(file_path):
    filename = os.path.basename(file_path)
    logger.info(f"New audio file detected: {filename}")
    
    # 1. Size stabilization lock (e.g. browser downloads in progress)
    last_size = -1
    while True:
        try:
            curr_size = os.path.getsize(file_path)
            if curr_size == last_size and curr_size > 0:
                break
            last_size = curr_size
        except Exception:
            pass
        time.sleep(1.0)
        
    logger.info(f"File size stabilized: {filename} ({last_size} bytes)")
    
    # 2. Extract project ID
    project_id = None
    
    # Check for synthgrid_<id> regex
    match = re.search(r"synthgrid_(\d+)", filename, re.IGNORECASE)
    if match:
        project_id = int(match.group(1))
        logger.info(f"Extracted Project ID {project_id} from naming convention.")
    else:
        # Fallback: Query the oldest 'audio_pending' project
        pending = database.get_pending_project()
        if pending:
            project_id = pending["id"]
            logger.info(f"No ID matched. Associating file with oldest pending project ID {project_id}.")
        else:
            logger.warning(f"No pending projects found to associate with file {filename}. Skipping.")
            return
            
    # 3. Trigger processing
    process_project_pipeline(project_id, file_path)

# Custom Watchdog Event Handler
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

class AudioFileHandler(FileSystemEventHandler):
    def on_created(self, event):
        if event.is_directory:
            return
        ext = os.path.splitext(event.src_path)[1].lower()
        if ext in [".mp3", ".wav", ".m4a", ".ogg"]:
            # Process in thread/try to prevent blocking the observer loop
            try:
                on_file_created(event.src_path)
            except Exception as e:
                logger.error(f"Error handling file creation event: {e}")

# Monitor runner
def start_watchdog():
    watch_dir = os.environ.get("WATCH_DIR")
    
    observer = Observer()
    handler = AudioFileHandler()
    
    # Watch hotfolder
    observer.schedule(handler, path=hotfolder_dir, recursive=False)
    logger.info(f"Monitoring local hotfolder: {hotfolder_dir}")
    
    # Watch system Downloads folder if configured and exists
    if watch_dir and os.path.exists(watch_dir):
        # Standardize slashes
        watch_dir = os.path.abspath(watch_dir)
        observer.schedule(handler, path=watch_dir, recursive=False)
        logger.info(f"Monitoring designated system downloads folder: {watch_dir}")
    else:
        logger.warning(f"WATCH_DIR '{watch_dir}' is invalid or missing. Monitoring hotfolder only.")
        
    observer.start()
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
    start_watchdog()
