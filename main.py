
import os
import shutil
import subprocess
import time
import uuid
import asyncio
from pathlib import Path

import edge_tts
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "outputs"
OUT.mkdir(exist_ok=True)

AGNES_API = "https://apihub.agnes-ai.com"
AGNES_MODEL = "agnes-video-2.5-flash"

# Temporary job storage. Jobs clear if the server restarts.
JOBS = {}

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
    duration_seconds: int = Field(default=5, ge=4, le=8)
    aspect_ratio: str = "9:16"
    voice_language: str = "hi"
    add_music: bool = True


def ffmpeg_path():
    return shutil.which("ffmpeg")


def make_video(prompt, ratio, folder, seconds):
    api_key = os.getenv("AGNES_API_KEY")

    if not api_key:
        raise RuntimeError(
            "AGNES_API_KEY Render Environment mein nahi mila."
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": AGNES_MODEL,
        "prompt": prompt,
        "mode": "text",
        "seconds": str(seconds),
        "size": "720P",
        "aspect_ratio": ratio,
        "n": 1
    }

    with httpx.Client(timeout=90) as client:

        # Create video task
        response = client.post(
            f"{AGNES_API}/v1/videos",
            headers=headers,
            json=payload
        )

        if response.is_error:
            raise RuntimeError(
                f"Agnes create error {response.status_code}: "
                + response.text[:300]
            )

        data = response.json()
        video_id = data.get("video_id")

        if not video_id and isinstance(data.get("data"), dict):
            video_id = data["data"].get("video_id")

        if not video_id:
            raise RuntimeError(
                "Agnes response mein video_id nahi mila. "
                f"Response keys: {list(data.keys())}"
            )

        # Poll the video task
        result = None

        for attempt in range(180):
            time.sleep(5)

            try:
                check = client.get(
                    f"{AGNES_API}/agnesapi",
                    headers=headers,
                    params={
                        "video_id": video_id,
                        "model_name": AGNES_MODEL
                    },
                    timeout=60
                )

                if check.status_code in (
                    408, 429, 500, 502, 503, 504, 520, 522, 524
                ):
                    continue

                check.raise_for_status()
                result = check.json()

            except httpx.TimeoutException:
                continue

            status = str(
                result.get("status", "")
            ).lower()

            if status == "completed":
                break

            if status in ("failed", "error", "cancelled"):
                raise RuntimeError(
                    str(result.get("error") or "Video generation failed.")
                )

        else:
            raise TimeoutError(
                "Video banne mein bahut samay laga. Baad mein try karein."
            )

        video_url = result.get("url")

        if not video_url:
            raise RuntimeError(
                "Video complete hua, lekin video URL nahi mila."
            )

        if not video_url.startswith(("https://", "http://")):
            raise RuntimeError("Agnes ne valid video URL nahi diya.")

        download = client.get(video_url, timeout=240)
        download.raise_for_status()

        target = folder / "scene.mp4"
        target.write_bytes(download.content)

        if not target.exists() or target.stat().st_size == 0:
            raise RuntimeError("Downloaded video file khaali hai.")

        return target


async def make_voice(text, output, language):
    if language.lower().startswith("hi"):
        voice = "hi-IN-SwaraNeural"
    else:
        voice = "en-US-AriaNeural"

    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(output))


def make_music(output, seconds):
    # This is a soft background tone, not a real music track.
    fade = max(0, seconds - 1)

    subprocess.run(
        [
            ffmpeg_path(), "-y",
            "-f", "lavfi", "-i",
            f"sine=frequency=220:duration={seconds}",
            "-filter:a",
            f"volume=0.025,afade=t=in:st=0:d=1,afade=t=out:st={fade}:d=1",
            "-ac", "2",
            str(output)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=60
    )


async def run_job(job_id, req):
    folder = OUT / job_id
    folder.mkdir(parents=True, exist_ok=True)

    seconds = req.duration_seconds

    try:
        JOBS[job_id]["status"] = "processing"
        JOBS[job_id]["message"] = "AI video scene ban raha hai..."

        scene = await asyncio.to_thread(
            make_video,
            req.prompt,
            req.aspect_ratio,
            folder,
            seconds
        )

        JOBS[job_id]["message"] = "Hindi voice taiyar ho rahi hai..."

        voice = folder / "voice.mp3"

        await make_voice(
            req.prompt,
            voice,
            req.voice_language
        )

        final = folder / "final.mp4"

        if req.add_music:
            JOBS[job_id]["message"] = "Audio aur video jode ja rahe hain..."

            music = folder / "music.wav"

            await asyncio.to_thread(
                make_music,
                music,
                seconds
            )

            cmd = [
                ffmpeg_path(), "-y",
                "-i", str(scene),
                "-i", str(voice),
                "-i", str(music),
                "-filter_complex",
                "[1:a]volume=1[v];"
                "[2:a]volume=0.16[m];"
                "[v][m]amix=inputs=2:duration=first[a]",
                "-map", "0:v:0",
                "-map", "[a]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-shortest",
                "-movflags", "+faststart",
                str(final)
            ]

        else:
            cmd = [
                ffmpeg_path(), "-y",
                "-i", str(scene),
                "-i", str(voice),
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "copy",
                "-c:a", "aac",
                "-shortest",
                "-movflags", "+faststart",
                str(final)
            ]

        await asyncio.to_thread(
            subprocess.run,
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=300
        )

        if not final.exists() or final.stat().st_size == 0:
            raise RuntimeError("Final MP4 file nahi bani.")

        JOBS[job_id]["status"] = "completed"
        JOBS[job_id]["message"] = "Aapka video ready hai!"
        JOBS[job_id]["video_url"] = (
            f"/outputs/{job_id}/final.mp4"
        )

    except Exception as exc:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["message"] = str(exc)[:500]
        JOBS[job_id]["video_url"] = None


@app.get("/")
def home():
    return {
        "app": "Free AI Cartoon Video Maker",
        "status": "backend running"
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "ffmpeg_available": bool(ffmpeg_path()),
        "video_provider": AGNES_MODEL,
        "background_jobs": True
    }


@app.post("/generate")
async def generate(req: GenerateRequest):
    if not ffmpeg_path():
        raise HTTPException(
            status_code=500,
            detail="FFmpeg installed nahi hai."
        )

    if req.aspect_ratio not in ("9:16", "16:9"):
        raise HTTPException(
            status_code=400,
            detail="9:16 ya 16:9 select karein."
        )

    job_id = uuid.uuid4().hex[:12]

    JOBS[job_id] = {
        "status": "queued",
        "message": "Aapki kahani queue mein hai.",
        "video_url": None
    }

    # Start generation in the background
    asyncio.create_task(run_job(job_id, req))

    return {
        "job_id": job_id,
        "status": "processing",
        "message": "Aapki kahani banani shuru ho gayi hai."
    }


@app.get("/status/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Job nahi mila. Ho sakta hai server restart hua ho."
        )

    return {
        "job_id": job_id,
        "status": job["status"],
        "message": job["message"],
        "video_url": job["video_url"]
    }
