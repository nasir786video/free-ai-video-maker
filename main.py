import os
import re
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

# Maximum number of scenes generated at the same time.
SCENE_CONCURRENCY = 2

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
    duration_seconds: int = Field(default=60, ge=4, le=60)
    aspect_ratio: str = "9:16"
    voice_language: str = "hi"
    add_music: bool = True


def ffmpeg_path():
    return shutil.which("ffmpeg")


def split_story(prompt, count):
    sentences = [
        s.strip() for s in re.split(r"(?<=[.!?।])\s+", prompt)
        if s.strip()
    ]

    if len(sentences) < count:
        words = prompt.split()
        sentences = []
        for i in range(count):
            start = len(words) * i // count
            end = len(words) * (i + 1) // count
            part = " ".join(words[start:end])
            sentences.append(part if part else prompt)

    groups = []
    for i in range(count):
        start = len(sentences) * i // count
        end = len(sentences) * (i + 1) // count
        part = " ".join(sentences[start:end])
        groups.append(part or prompt)

    return groups


def make_video(prompt, ratio, folder, seconds, scene_number, total):
    api_key = os.getenv("AGNES_API_KEY")

    if not api_key:
        raise RuntimeError("AGNES_API_KEY Render Environment mein nahi mila.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    scene_prompt = (
        "Create a high quality animated cartoon story video. "
        "Keep the same characters, clothing, faces and visual style "
        "consistent across all scenes. "
        f"This is scene {scene_number} of {total}. "
        "Show this scene clearly with natural animation and camera movement. "
        f"Story: {prompt}"
    )

    payload = {
        "model": AGNES_MODEL,
        "prompt": scene_prompt[:4000],
        "mode": "text",
        "seconds": str(seconds),
        "size": "720P",
        "aspect_ratio": ratio,
        "n": 1
    }

    with httpx.Client(timeout=90) as client:
        response = None

        # Retry temporary busy/rate-limit responses with increasing waits.
        retry_waits = [20, 40, 60, 60, 60, 60]

        for retry, wait_seconds in enumerate(retry_waits):
            response = client.post(
                f"{AGNES_API}/v1/videos",
                headers=headers,
                json=payload
            )

            if not response.is_error:
                break

            error_text = response.text[:500].lower()
            temporary_error = (
                response.status_code == 429
                or (
                    response.status_code == 503
                    and (
                        "video_queue_full" in error_text
                        or "queue is full" in error_text
                    )
                )
            )

            if not temporary_error:
                raise RuntimeError(
                    f"Agnes create error {response.status_code}: "
                    + response.text[:300]
                )

            if retry == len(retry_waits) - 1:
                raise RuntimeError(
                    "Agnes server abhi busy hai. "
                    "Kuch der baad dobara try karein."
                )

            time.sleep(wait_seconds)

        if response is None or response.is_error:
            raise RuntimeError("Agnes se video request accept nahi hui.")

        data = response.json()
        video_id = data.get("video_id")

        if not video_id and isinstance(data.get("data"), dict):
            video_id = data["data"].get("video_id")

        if not video_id:
            raise RuntimeError("Agnes response mein video_id nahi mila.")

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

            status = str(result.get("status", "")).lower()

            if status == "completed":
                break

            if status in ("failed", "error", "cancelled"):
                raise RuntimeError(
                    str(result.get("error") or "Video generation failed.")
                )
        else:
            raise TimeoutError("Agnes video banane mein bahut samay laga.")

        video_url = result.get("url")

        if not video_url or not video_url.startswith(("https://", "http://")):
            raise RuntimeError("Agnes se valid video URL nahi mila.")

        download = client.get(video_url, timeout=240)
        download.raise_for_status()

        target = folder / f"scene_{scene_number:02d}.mp4"
        target.write_bytes(download.content)

        if not target.exists() or target.stat().st_size == 0:
            raise RuntimeError("Downloaded scene khaali hai.")

        return target


async def make_voice(text, output, language):
    if language.lower().startswith("hi"):
        voice = "hi-IN-SwaraNeural"
    else:
        voice = "en-US-AriaNeural"

    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(output))


def make_music(output, seconds):
    fade = max(0, seconds - 2)

    subprocess.run(
        [
            ffmpeg_path(), "-y",
            "-f", "lavfi", "-i",
            f"sine=frequency=220:duration={seconds}",
            "-filter:a",
            f"volume=0.025,afade=t=in:st=0:d=1,"
            f"afade=t=out:st={fade}:d=1",
            "-ac", "2",
            str(output)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=120
    )


def normalize_scene(source, target, ratio):
    if ratio == "9:16":
        size = "720:1280"
    else:
        size = "1280:720"

    subprocess.run(
        [
            ffmpeg_path(), "-y",
            "-i", str(source),
            "-an",
            "-vf",
            f"scale={size}:force_original_aspect_ratio=decrease,"
            f"pad={size}:(ow-iw)/2:(oh-ih)/2",
            "-r", "24",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(target)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=300
    )


def join_scenes(folder, scenes, ratio):
    normalized = []

    for i, scene in enumerate(scenes, start=1):
        target = folder / f"normalized_{i:02d}.mp4"
        normalize_scene(scene, target, ratio)
        normalized.append(target)

    list_file = folder / "concat_list.txt"

    with list_file.open("w", encoding="utf-8") as f:
        for item in normalized:
            f.write(f"file '{item.name}'\n")

    joined = folder / "joined.mp4"

    subprocess.run(
        [
            ffmpeg_path(), "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(list_file),
            "-c", "copy",
            "-movflags", "+faststart",
            str(joined)
        ],
        cwd=str(folder),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=300
    )

    return joined


async def generate_one_scene(
    story_part, ratio, folder, clip_seconds, scene_number, scene_count
):
    return await asyncio.to_thread(
        make_video,
        story_part,
        ratio,
        folder,
        clip_seconds,
        scene_number,
        scene_count
    )


async def run_job(job_id, req):
    folder = OUT / job_id
    folder.mkdir(parents=True, exist_ok=True)

    seconds = req.duration_seconds
    scene_count = (seconds + 7) // 8
    base = seconds // scene_count
    extra = seconds % scene_count

    scene_durations = [
        base + (1 if i < extra else 0)
        for i in range(scene_count)
    ]

    story_parts = split_story(req.prompt, scene_count)

    try:
        JOBS[job_id]["status"] = "processing"
        scenes = [None] * scene_count

        # Generate scenes in small batches of two, preserving their order.
        for batch_start in range(0, scene_count, SCENE_CONCURRENCY):
            batch_end = min(
                batch_start + SCENE_CONCURRENCY, scene_count
            )
            batch_numbers = list(range(batch_start, batch_end))

            JOBS[job_id]["message"] = (
                f"AI scene {batch_start + 1}-{batch_end}/"
                f"{scene_count} ek saath ban rahe hain..."
            )

            tasks = [
                generate_one_scene(
                    story_parts[i],
                    req.aspect_ratio,
                    folder,
                    scene_durations[i],
                    i + 1,
                    scene_count
                )
                for i in batch_numbers
            ]

            results = await asyncio.gather(
                *tasks, return_exceptions=True
            )

            errors = [
                result for result in results
                if isinstance(result, BaseException)
            ]

            if errors:
                raise RuntimeError(str(errors[0]))

            for i, scene in zip(batch_numbers, results):
                scenes[i] = scene

        JOBS[job_id]["message"] = "Sabhi scenes jode ja rahe hain..."

        joined = await asyncio.to_thread(
            join_scenes,
            folder,
            scenes,
            req.aspect_ratio
        )

        JOBS[job_id]["message"] = "Hindi voice taiyar ho rahi hai..."

        voice = folder / "voice.mp3"
        await make_voice(req.prompt, voice, req.voice_language)

        final = folder / "final.mp4"

        if req.add_music:
            JOBS[job_id]["message"] = "Audio aur video jode ja rahe hain..."

            music = folder / "music.wav"
            await asyncio.to_thread(make_music, music, seconds)

            cmd = [
                ffmpeg_path(), "-y",
                "-i", str(joined),
                "-i", str(voice),
                "-i", str(music),
                "-filter_complex",
                "[1:a]volume=1[v];"
                "[2:a]volume=0.16[m];"
                "[v][m]amix=inputs=2:duration=longest,"
                "apad[a]",
                "-map", "0:v:0",
                "-map", "[a]",
                "-t", str(seconds),
                "-c:v", "copy",
                "-c:a", "aac",
                "-movflags", "+faststart",
                str(final)
            ]
        else:
            cmd = [
                ffmpeg_path(), "-y",
                "-i", str(joined),
                "-i", str(voice),
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-af", "apad",
                "-t", str(seconds),
                "-c:v", "copy",
                "-c:a", "aac",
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
        JOBS[job_id]["video_url"] = f"/outputs/{job_id}/final.mp4"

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
