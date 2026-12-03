
import os
import shutil
import subprocess
import uuid
import asyncio
import time
from pathlib import Path
from threading import Lock, Thread

import httpx
import edge_tts
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

AGNES_BASE = "https://apihub.agnes-ai.com"
AGNES_MODEL = "agnes-video-2.5-flash"
AGNES_MAX_WAIT = int(os.getenv("AGNES_MAX_WAIT_SECONDS", "600"))

# Safety defaults: no sample video and no automatic generation.
MOCK_MODE = os.getenv("MOCK_MODE", "true").lower() == "true"
ENABLE_AGNES_GENERATION = (
    os.getenv("ENABLE_AGNES_GENERATION", "false").lower() == "true"
)

JOBS = {}
JOBS_LOCK = Lock()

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
    duration_seconds: int = Field(default=8, ge=4, le=12)
    aspect_ratio: str = "9:16"
    voice_language: str = "hi"
    add_music: bool = True


def log_video(message):
    print(f"[VIDEO_MAKER] {message}", flush=True)


def ffmpeg_path():
    return shutil.which("ffmpeg")


def update_job(job_id, **values):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(values)


def agnes_call(method, endpoint, api_key, **kwargs):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    with httpx.Client(
        timeout=httpx.Timeout(90.0, connect=30.0),
        follow_redirects=True,
    ) as client:
        response = client.request(
            method,
            AGNES_BASE + endpoint,
            headers=headers,
            **kwargs,
        )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Agnes API error {response.status_code}: "
            + response.text[:600]
        )

    return response.json()


def create_agnes_video(request, api_key):
    prompt = (
        "Create a high quality 3D animated cartoon story. "
        "Show visible character movement, expressive actions, "
        "smooth camera motion, detailed animated environments "
        "and consistent character appearance. Story: "
        + request.prompt
    )

    payload = {
        "model": AGNES_MODEL,
        "prompt": prompt,
        "mode": "text",
        "seconds": str(request.duration_seconds),
        "size": "720P",
        "aspect_ratio": request.aspect_ratio,
        "n": 1,
    }

    result = agnes_call(
        "POST",
        "/v1/videos",
        api_key,
        json=payload,
    )

    video_id = result.get("video_id")

    if not video_id:
        video_id = result.get("id")

    if not video_id:
        raise RuntimeError(
            "Agnes response mein video_id nahi mila."
        )

    return video_id


def wait_for_video(video_id, api_key, job_id):
    deadline = time.time() + AGNES_MAX_WAIT

    while time.time() < deadline:
        result = agnes_call(
            "GET",
            "/agnesapi",
            api_key,
            params={
                "video_id": video_id,
                "model_name": AGNES_MODEL,
            },
        )

        status = str(result.get("status", "")).lower()
        progress = int(result.get("progress", 0) or 0)

        update_job(
            job_id,
            progress=max(15, min(85, progress)),
            message="Agnes AI video bana raha hai...",
        )

        if status == "completed":
            video_url = result.get("url")

            if not video_url:
                raise RuntimeError(
                    "Video complete hua, lekin download URL nahi mila."
                )

            return video_url

        if status == "failed":
            raise RuntimeError(
                "Agnes video failed: "
                + str(result.get("error") or result)[:500]
            )

        time.sleep(8)

    raise TimeoutError(
        "Agnes video ka wait time khatam ho gaya."
    )


def download_video(url, destination):
    with httpx.Client(
        timeout=httpx.Timeout(180.0, connect=30.0),
        follow_redirects=True,
    ) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()

            with open(destination, "wb") as file:
                for chunk in response.iter_bytes():
                    if chunk:
                        file.write(chunk)

    if not destination.exists() or destination.stat().st_size == 0:
        raise RuntimeError("Downloaded video file khaali hai.")

    return destination


def make_voice(text, language, output_file):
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


def add_voice(video_file, prompt, language, folder):
    ffmpeg = ffmpeg_path()

    if not ffmpeg:
        return video_file

    voice_file = folder / "narration.mp3"
    final_file = folder / "final_video.mp4"

    make_voice(prompt, language, voice_file)

    command = [
        ffmpeg, "-y",
        "-i", str(video_file),
        "-i", str(voice_file),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        "-movflags", "+faststart",
        str(final_file),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    if result.returncode == 0 and final_file.exists():
        return final_file

    log_video("Hindi voice add nahi hui: " + result.stderr[-500:])
    return video_file


def run_generation(job_id, request):
    folder = OUT / job_id
    folder.mkdir(parents=True, exist_ok=True)

    try:
        if MOCK_MODE:
            raise RuntimeError(
                "Mock mode ON hai. Fake sample video nahi banaya jayega."
            )

        if not ENABLE_AGNES_GENERATION:
            raise RuntimeError(
                "Agnes generation abhi OFF hai. "
                "Koi video request nahi bheji gayi."
            )

        api_key = os.getenv("AGNES_API_KEY")

        if not api_key:
            raise RuntimeError(
                "Render Environment mein AGNES_API_KEY nahi mila."
            )

        if not ffmpeg_path():
            raise RuntimeError("Server par FFmpeg available nahi hai.")

        update_job(
            job_id,
            status="processing",
            progress=5,
            message="Agnes AI request taiyar ho rahi hai...",
        )

        video_id = create_agnes_video(request, api_key)

        update_job(
            job_id,
            progress=15,
            message="Agnes AI video bana raha hai...",
            agnes_video_id=video_id,
        )

        video_url = wait_for_video(
            video_id,
            api_key,
            job_id,
        )

        update_job(
            job_id,
            progress=88,
            message="Video download ho raha hai...",
        )

        downloaded = download_video(
            video_url,
            folder / "agnes_video.mp4",
        )

        update_job(
            job_id,
            progress=92,
            message="Hindi narration taiyar ho rahi hai...",
        )

        final_file = add_voice(
            downloaded,
            request.prompt,
            request.voice_language,
            folder,
        )

        public_file = OUT / f"{job_id}.mp4"
        shutil.copy2(final_file, public_file)

        update_job(
            job_id,
            status="completed",
            progress=100,
            message="Video taiyar hai.",
            video_url=f"/outputs/{public_file.name}",
            mock_test=False,
            agnes_video_id=video_id,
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
    return {
        "status": "ok",
        "app": "Free AI Cartoon Video Maker API",
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "ffmpeg_available": bool(ffmpeg_path()),
        "video_provider": AGNES_MODEL,
        "background_jobs": True,
        "mock_mode": MOCK_MODE,
        "paid_generation_enabled": ENABLE_AGNES_GENERATION,
        "scene_timeout_seconds": AGNES_MAX_WAIT,
    }


@app.post("/generate")
def generate_video(request: GenerateRequest):
    if MOCK_MODE:
        raise HTTPException(
            status_code=403,
            detail="Mock mode ON hai. Fake video generate nahi hoga.",
        )

    if not ENABLE_AGNES_GENERATION:
        raise HTTPException(
            status_code=403,
            detail="Agnes generation abhi OFF hai.",
        )

    if request.aspect_ratio not in {"9:16", "16:9", "1:1"}:
        raise HTTPException(
            status_code=400,
            detail="Video size supported nahi hai.",
        )

    job_id = str(uuid.uuid4())

    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 0,
            "message": "Request queue mein hai.",
        }

    Thread(
        target=run_generation,
        args=(job_id, request),
        daemon=True,
    ).start()

    return {
        "job_id": job_id,
        "status": "queued",
    }


@app.get("/status/{job_id}")
def get_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)

        if job is None:
            raise HTTPException(
                status_code=404,
                detail="Job nahi mila.",
            )

        return dict(job)
