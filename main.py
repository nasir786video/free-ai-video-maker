
import os
import uuid
import asyncio
import subprocess
import logging
import math
import httpx
import edge_tts

from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("video-maker")

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "videos"
BASE.mkdir(exist_ok=True)

app.mount("/videos", StaticFiles(directory=str(BASE)), name="videos")

PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY", "")
jobs = {}


class VideoRequest(BaseModel):
    prompt: str
    duration_seconds: int = 15
    aspect_ratio: str = "9:16"
    voice_language: str = "hi"
    add_music: bool = False


@app.get("/")
def home():
    return FileResponse(str(ROOT / "index.html"))


@app.get("/health")
def health():
    return {
        "status": "ok",
        "video_provider": "Pixabay free stock footage",
        "pixabay_key_configured": bool(PIXABAY_API_KEY),
        "paid_generation_enabled": False
    }


async def make_video(job_id, data):
    folder = BASE / job_id
    folder.mkdir(exist_ok=True)

    try:
        if not PIXABAY_API_KEY:
            raise Exception("PIXABAY_API_KEY Render mein set nahi hai.")

        prompt = data["prompt"].strip()

        # Hindi kahani ke liye safe general footage search
        words = [
            w for w in prompt.replace(",", " ").replace(".", " ").split()
            if w.isascii() and w.isalpha() and len(w) > 2
        ]
        query = " ".join(words[:3]) if words else "nature"

        duration = max(8, min(60, int(data["duration_seconds"])))
        clips_needed = math.ceil(duration / 6)

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(
                "https://pixabay.com/api/videos/",
                params={
                    "key": PIXABAY_API_KEY,
                    "q": query,
                    "per_page": 20,
                    "safesearch": "true"
                }
            )
            response.raise_for_status()
            results = response.json().get("hits", [])

        if not results:
            raise Exception("Free footage nahi mila. Dusri kahani try karein.")

        clips = []
        for i, item in enumerate(results):
            if len(clips) >= clips_needed:
                break

            videos = item.get("videos", {})
            video = videos.get("medium") or videos.get("small")
            if not video:
                continue

            clip_path = folder / f"clip{i}.mp4"

            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.get(video["url"])
                r.raise_for_status()
                clip_path.write_bytes(r.content)

            clips.append(clip_path)

        if not clips:
            raise Exception("Video clips download nahi ho sake.")

        if data["aspect_ratio"] == "16:9":
            scale = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720"
        else:
            scale = "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"

        processed = []
        remaining = duration

        for i, clip in enumerate(clips):
            segment = min(6, remaining)
            out = folder / f"part{i}.mp4"

            subprocess.run([
                "ffmpeg", "-y", "-i", str(clip),
                "-t", str(segment),
                "-vf", scale,
                "-an",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-pix_fmt", "yuv420p",
                str(out)
            ], check=True, capture_output=True, timeout=120)

            processed.append(out)
            remaining -= segment

            if remaining <= 0:
                break

        list_file = folder / "list.txt"
        list_file.write_text(
            "".join(f"file '{p.resolve()}'\n" for p in processed)
        )

        silent = folder / "silent.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(list_file),
            "-c", "copy", str(silent)
        ], check=True, capture_output=True, timeout=120)

        voice = folder / "voice.mp3"
        voice_name = "hi-IN-MadhurNeural"

        if data["voice_language"] == "en":
            voice_name = "en-US-GuyNeural"
        elif data["voice_language"] == "ur":
            voice_name = "ur-PK-AsadNeural"

        speech = edge_tts.Communicate(prompt, voice_name)
        await speech.save(str(voice))

        final = folder / "final.mp4"
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(silent),
            "-i", str(voice),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-shortest",
            "-movflags", "+faststart",
            str(final)
        ], check=True, capture_output=True, timeout=180)

        jobs[job_id] = {
            "status": "completed",
            "video_url": f"/videos/{job_id}/final.mp4"
        }

    except Exception as e:
        log.exception("Video generation failed")
        jobs[job_id] = {
            "status": "failed",
            "error": str(e)
        }


@app.post("/generate")
async def generate(data: VideoRequest):
    if not data.prompt.strip():
        raise HTTPException(400, "Kahani likhiye.")

    job_id = str(uuid.uuid4())
    jobs[job_id] = {"status": "processing"}

    asyncio.create_task(make_video(job_id, data.model_dump()))

    return {
        "job_id": job_id,
        "status": "processing"
    }


@app.get("/status/{job_id}")
def status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Job nahi mila. Dobara video banayein.")

    return jobs[job_id]
