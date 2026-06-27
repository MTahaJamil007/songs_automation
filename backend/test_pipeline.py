import os
import sys
import wave
import struct
from dotenv import load_dotenv

# Load env
backend_dir = os.path.dirname(os.path.abspath(__file__))
dotenv_path = os.path.join(backend_dir, ".env")
load_dotenv(dotenv_path)

# Add to path
sys.path.append(backend_dir)
sys.path.append(os.path.dirname(backend_dir))
import database
import video_watcher

def create_silent_wav(path, duration=3.0, sample_rate=11025):
    """Generates a tiny silent WAV file for testing."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        n_frames = int(duration * sample_rate)
        data = struct.pack('<' + 'h' * n_frames, *([0] * n_frames))
        w.writeframes(data)
    print(f"Created silent test wav file: {path}")

def run_test():
    print("--- Starting SynthGrid Pipeline Unit Test ---")
    database.init_db()
    
    # 1. Create a dummy project in the database
    topic = "Walking through cold neon rain in Lahore, reflecting on memories."
    genre = "Urdu Trap"
    lyrics = (
        "Verse 1\n"
        "Neon barish gir rahi hai mere shahr par\n"
        "Yaadon ke saye hain galyon ke mod par\n"
        "Chorus\n"
        "Ye dil toot gaya, dhuaan uth gaya\n"
        "Neon barish mein sab beh gaya"
    )
    
    project = database.create_project(topic, genre)
    project_id = project["id"]
    print(f"Inserted dummy project: ID {project_id}, status: {project['status']}")
    
    # Save refined lyrics to transition to audio_pending
    database.update_project_lyrics(project_id, final_lyrics=lyrics)
    database.update_project_status(project_id, "audio_pending", title="Neon Barish (Test)")
    print("Project updated to status: audio_pending")
    
    # 2. Create a temporary silent WAV file
    temp_audio_path = os.path.join(backend_dir, "temp_test_audio.wav")
    create_silent_wav(temp_audio_path, duration=5.0)
    
    # 3. Manually run the pipeline
    print(f"Executing video_watcher.process_project_pipeline for project {project_id}...")
    video_watcher.process_project_pipeline(project_id, temp_audio_path)
    
    # 4. Check database output
    updated_project = database.get_project(project_id)
    print("\n--- Pipeline Run Results ---")
    print(f"Status: {updated_project['status']}")
    print(f"Audio Path: {updated_project['audio_file_path']}")
    print(f"Video Path: {updated_project['video_file_path']}")
    print(f"Error Log: {updated_project['error_log']}")
    assert updated_project["audio_file_path"], "audio_file_path must survive downstream failures"
    
    # Clean up temp files if still existing
    if os.path.exists(temp_audio_path):
        os.remove(temp_audio_path)

if __name__ == "__main__":
    run_test()
