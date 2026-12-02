import os
import re
import shutil
import subprocess
import time
import uuid
import asyncio
from pathlib import Path
from threading import Lock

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

# Safety switch: paid video generation stays OFF until a parent/guardian
# checks the current credit price and explicitly enables it in Render.
ENABLE_PAID_GENERATION = os.getenv("ENABLE_PAID_GENERATION", "false").lower() == "true"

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


def ffprobe_has_audio(path: Path) -> bool:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return False
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        return result.returncode == 0 and "audio" in result.stdout.lower()
    except Exception:
        return False


def find_video_file(folder: Path) -> Path | None:
    candidates = [
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm"}
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_size)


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


def add_voice_to_video(video_file: Path, prompt: str, language: str, folder: Path) -> Path:
    if not ffmpeg_path():
        return video_file

    voice_file = folder / "narration.mp3"
    final_file = folder / "final_video.mp4"
    make_voice(prompt, language, voice_file)

    if ffprobe_has_audio(video_file):
        cmd = [
            ffmpeg_path(), "-y", "-i", str(video_file), "-i", str(voice_file),
            "-filter_complex",
            "[0:a]volume=0.35[bg];[1:a]volume=1.0[voice];"
            "[bg][voice]amix=inputs=2:duration=first:dropout_transition=2[a]",
            "-map", "0:v:0", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            "-shortest", str(final_file),
        ]
    else:
        cmd = [
            ffmpeg_path(), "-y", "-i", str(video_file), "-i", str(voice_file),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            "-shortest", str(final_file),
        ]

    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=180, check=False
    )
    if result.returncode == 0 and final_file.exists() and final_file.stat().st_size > 0:
        return final_file

    log_video("Voice mux failed; returning generated video without narration: " + result.stderr[-1200:])
    return video_file


def run_generation(job_id: str, request: GenerateRequest):
    folder = OUT / job_id
    folder.mkdir(parents=True, exist_ok=True)

    def update(**values):
        with JOBS_LOCK:
            JOBS[job_id].update(values)

    try:
        if not ENABLE_PAID_GENERATION:
            raise RuntimeError(
                "Paid video generation abhi safety ke liye OFF hai. "
                "Parent/guardian ko current Magic Hour credit price check karke "
                "approval dena hoga; tabhi Render mein ENABLE_PAID_GENERATION=true karein."
            )

        api_key = os.getenv("MAGIC_HOUR_API_KEY")
        if not api_key:
            raise RuntimeError("Render Environment mein MAGIC_HOUR_API_KEY nahi mila.")

        if not ffmpeg_path():
            raise RuntimeError("Server par FFmpeg available nahi hai.")

        if request.aspect_ratio not in {"9:16", "16:9", "1:1"}:
            raise RuntimeError("Video size 9:16, 16:9 ya 1:1 hona chahiye.")

        update(status="processing", progress=10, message="Video request taiyar ho rahi hai")

        prompt = (
            "Create a polished 3D animated cartoon story video. "
            "Use expressive character animation, clear actions, smooth camera movement, "
            "cinematic lighting, and a consistent visual style. "
            "Avoid still-image slideshow effects. Story: "
            + request.prompt
        )

        log_video(
            f"Job {job_id}: starting one video, duration={request.duration_seconds}s, "
            f"ratio={request.aspect_ratio}, model={MAGIC_HOUR_MODEL}"
        )
        update(progress=20, message="AI video generate ho raha hai")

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
        log_video(f"Job {job_id}: result id={project_id}, status={status}")

        if status in {"queued", "rendering", "processing", "in_progress"}:
            if not project_id:
                raise RuntimeError("Magic Hour ne project ID nahi diya.")
            update(progress=65, message="AI video render ho raha hai")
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
            raise RuntimeError(
                "Video response mil gaya lekin downloaded MP4 file nahi mili. "
                "Render Logs mein MAGIC_HOUR details check karein."
            )

        update(progress=82, message="Hindi voice taiyar ho rahi hai")
        final_file = add_voice_to_video(
            video_file, request.prompt, request.voice_language, folder
        )

        # Copy to a predictable output filename for the frontend.
        public_file = OUT / f"{job_id}.mp4"
        if final_file.resolve() != public_file.resolve():
            shutil.copy2(final_file, public_file)

        video_url = f"/outputs/{public_file.name}"
        update(
            status="completed",
            progress=100,
            message="Video taiyar hai",
            video_url=video_url,
            filename=public_file.name,
            magic_hour_project_id=project_id,
        )
        log_video(f"Job {job_id}: completed at {video_url}")

    except Exception as exc:
        log_video(f"Job {job_id}: ERROR {exc}")
        update(status="failed", progress=100, message=str(exc), error=str(exc))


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
        "paid_generation_enabled": ENABLE_PAID_GENERATION,
        "scene_timeout_seconds": MAGIC_HOUR_MAX_WAIT_SECONDS,
    }


@app.post("/generate")
def generate_video(request: GenerateRequest):
    if not ENABLE_PAID_GENERATION:
        raise HTTPException(
            status_code=403,
            detail=(
                "Paid video generation safety ke liye OFF hai. "
                "Guardian approval aur current credit-price check ke baad hi enable karein."
            ),
        )

    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 0,
            "message": "Request queue mein hai",
        }

    import threading
    thread = threading.Thread(
        target=run_generation, args=(job_id, request), daemon=True
    )
    thread.start()

    return {"job_id": job_id, "status": "queued"}


@app.get("/status/{job_id}")
def get_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job nahi mila.")

    response = dict(job)
    if response.get("video_url"):
        response["video_url"] = response["video_url"]
    return response
