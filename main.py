import os
import shutil
import subprocess
import uuid
import asyncio
from pathlib import Path
from threading import Lock, Thread

import edge_tts
from magic_hour import Client
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

MAGIC_HOUR_MODEL = os.getenv("MAGIC_HOUR_MODEL", "ltx-2.5")
MAGIC_HOUR_RESOLUTION = os.getenv("MAGIC_HOUR_RESOLUTION", "480p")
MAGIC_HOUR_MAX_WAIT_SECONDS = int(os.getenv("MAGIC_HOUR_MAX_WAIT_SECONDS", "240"))

# MOCK_MODE=true tests the app without calling Magic Hour or spending credits.
MOCK_MODE = os.getenv("MOCK_MODE", "true").lower() == "true"

# Real paid generation remains OFF unless explicitly enabled by an adult.
ENABLE_PAID_GENERATION = (
    os.getenv("ENABLE_PAID_GENERATION", "false").lower() == "true"
)

JOBS = {}
JOBS_LOCK = Lock()


def log_video(message: str):
    print(f"[VIDEO_MAKER] {message}", flush=True)


app = FastAPI(title="Free AI Cartoon Video Maker API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/outputs", StaticFiles(directory=str(OUT)), name="outputs")


class GenerateRequest(BaseModel):
    prompt: str = Field(min_length=8, max_length=3000)
    duration_seconds: int = Field(default=8, ge=4, le=60)
    aspect_ratio: str = "9:16"
    voice_language: str = "hi"
    add_music: bool = True


def ffmpeg_path():
    return shutil.which("ffmpeg")


def find_video_file(folder: Path):
    files = [
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm"}
    ]
    return max(files, key=lambda p: p.stat().st_size) if files else None


def make_mock_video(job_id: str, ratio: str) -> Path:
    """Create a clearly labelled test clip locally; no external API is called."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("FFmpeg available nahi hai; mock test video nahi ban saka.")

    width, height = (480, 854) if ratio == "9:16" else (854, 480)
    output = OUT / f"{job_id}.mp4"
    command = [
        ffmpeg, "-y",
        "-f", "lavfi", "-i",
        f"color=c=0x1c293b:s={width}x{height}:d=2:r=24",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(output),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=60, check=False
    )
    if result.returncode != 0 or not output.exists() or output.stat().st_size == 0:
        raise RuntimeError("Mock MP4 nahi ban saka: " + result.stderr[-700:])
    return output


def make_voice(text: str, language: str, output_file: Path):
    voices = {
        "hi": "hi-IN-MadhurNeural",
        "en": "en-US-GuyNeural",
        "ur": "ur-PK-AsadNeural",
    }
    voice = voices.get(language, voices["hi"])

    async def save_audio():
        tts = edge_tts.Communicate(text=text, voice=voice)
        await tts.save(str(output_file))

    asyncio.run(save_audio())


def add_voice(video_file: Path, prompt: str, language: str, folder: Path) -> Path:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return video_file

    voice_file = folder / "narration.mp3"
    final_file = folder / "final_video.mp4"
    make_voice(prompt, language, voice_file)

    command = [
        ffmpeg, "-y", "-i", str(video_file), "-i", str(voice_file),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        "-shortest", str(final_file),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=180, check=False
    )
    if result.returncode == 0 and final_file.exists() and final_file.stat().st_size:
        return final_file

    log_video("Voice add nahi ho saki: " + result.stderr[-700:])
    return video_file


def update_job(job_id: str, **values):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(values)


def run_generation(job_id: str, request: GenerateRequest):
    folder = OUT / job_id
    folder.mkdir(parents=True, exist_ok=True)

    try:
        if MOCK_MODE:
            update_job(
                job_id,
                status="processing",
                progress=35,
                message="No-credit test MP4 ban raha hai...",
            )
            mock_file = make_mock_video(job_id, request.aspect_ratio)
            update_job(
                job_id,
                status="completed",
                progress=100,
                message=(
                    "TEST SUCCESSFUL: Yeh sirf sample MP4 hai, asli cartoon nahi. "
                    "Magic Hour call nahi hui aur credits kharch nahi hue."
                ),
                video_url=f"/outputs/{mock_file.name}",
                mock_test=True,
            )
            log_video(f"Mock test complete for job {job_id}; no provider call made.")
            return

        if not ENABLE_PAID_GENERATION:
            raise RuntimeError(
                "Real video generation abhi OFF hai. Mock test chalu hai; "
                "real generation ke liye adult approval aur sufficient credits zaroori hain."
            )

        api_key = os.getenv("MAGIC_HOUR_API_KEY")
        if not api_key:
            raise RuntimeError("Render Environment mein MAGIC_HOUR_API_KEY nahi mila.")
        if not ffmpeg_path():
            raise RuntimeError("Server par FFmpeg available nahi hai.")
        if request.aspect_ratio not in {"9:16", "16:9", "1:1"}:
            raise RuntimeError("Video size 9:16, 16:9 ya 1:1 hona chahiye.")

        update_job(job_id, status="processing", progress=15,
                   message="AI video request bheji ja rahi hai...")

        prompt = (
            "Create a polished 3D animated cartoon story video with visible character "
            "movement, expressive actions, smooth camera motion, and consistent style. "
            "Story: " + request.prompt
        )

        client = Client(token=api_key)
        result = client.v1.text_to_video.generate(
            end_seconds=float(request.duration_seconds),
            style={"prompt": prompt[:3900]},
            aspect_ratio=request.aspect_ratio,
            audio=bool(request.add_music),
            model=MAGIC_HOUR_MODEL,
            name=f"Cartoon story {job_id[:8]}",
            resolution=MAGIC_HOUR_RESOLUTION,
            wait_for_completion=True,
            download_outputs=True,
            download_directory=str(folder),
            max_wait_seconds=MAGIC_HOUR_MAX_WAIT_SECONDS,
        )

        status = str(getattr(result, "status", "") or "").lower()
        project_id = getattr(result, "id", None)

        if status in {"queued", "rendering", "processing", "in_progress"}:
            if not project_id:
                raise RuntimeError("Magic Hour project ID nahi mila.")
            update_job(job_id, progress=65, message="AI video render ho raha hai...")
            result = client.v1.video_projects.check_result(
                id=project_id,
                wait_for_completion=True,
                download_outputs=True,
                download_directory=str(folder),
                max_wait_seconds=MAGIC_HOUR_MAX_WAIT_SECONDS,
            )
            status = str(getattr(result, "status", "") or "").lower()

        if status in {"error", "failed", "canceled", "cancelled"}:
            raise RuntimeError(f"Magic Hour generation status: {status}")

        video_file = find_video_file(folder)
        if video_file is None:
            raise RuntimeError("Magic Hour se downloaded video file nahi mili.")

        update_job(job_id, progress=85, message="Hindi narration taiyar ho rahi hai...")
        final_file = add_voice(
            video_file, request.prompt, request.voice_language, folder
        )

        public_file = OUT / f"{job_id}.mp4"
        if final_file.resolve() != public_file.resolve():
            shutil.copy2(final_file, public_file)

        update_job(
            job_id,
            status="completed",
            progress=100,
            message="Video taiyar hai.",
            video_url=f"/outputs/{public_file.name}",
            mock_test=False,
            magic_hour_project_id=project_id,
        )

    except Exception as exc:
        log_video(f"Job {job_id} failed: {exc}")
        update_job(
            job_id,
            status="failed",
            progress=100,
            message=str(exc),
            error=str(exc),
        )


@app.get("/")
def root():
    return {"status": "ok", "app": "Free AI Cartoon Video Maker API"}


@app.get("/health")
def health():
    return {
        "status": "ok",
        "ffmpeg_available": bool(ffmpeg_path()),
        "video_provider": MAGIC_HOUR_MODEL,
        "background_jobs": True,
        "mock_mode": MOCK_MODE,
        "paid_generation_enabled": ENABLE_PAID_GENERATION,
        "scene_timeout_seconds": MAGIC_HOUR_MAX_WAIT_SECONDS,
    }


@app.post("/generate")
def generate_video(request: GenerateRequest):
    if not MOCK_MODE and not ENABLE_PAID_GENERATION:
        raise HTTPException(
            status_code=403,
            detail="Real paid video generation OFF hai. Mock mode enable karein.",
        )

    if request.aspect_ratio not in {"9:16", "16:9", "1:1"}:
        raise HTTPException(status_code=400, detail="Video size supported nahi hai.")

    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 0,
            "message": "Request queue mein hai.",
        }

    Thread(target=run_generation, args=(job_id, request), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/status/{job_id}")
def get_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job nahi mila.")
        return dict(job)
