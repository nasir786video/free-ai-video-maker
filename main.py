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

JOBS = {}

SCENE_TIMEOUT_SECONDS = 180
POLL_INTERVAL_SECONDS = 5


def log_agnes(message):
    """Render Logs mein Agnes ki request/response details dikhaye."""
    print(f"[AGNES] {message}", flush=True)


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
        groups.append(" ".join(sentences[start:end]) or prompt)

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

    log_agnes(
        f"Scene {scene_number}/{total}: create request start; "
        f"model={AGNES_MODEL}, seconds={seconds}, ratio={ratio}"
    )

    with httpx.Client(timeout=httpx.Timeout(30, connect=15)) as client:
        try:
            response = client.post(
                f"{AGNES_API}/v1/videos",
                headers=headers,
                json=payload
            )
        except httpx.HTTPError as exc:
            log_agnes(
                f"Scene {scene_number}: connection exception "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )
            raise RuntimeError(
                f"Agnes se connection nahi ho paya: {str(exc)[:180]}"
            )

        # HTTP status aur Agnes ka response body Render Logs mein record hoga.
        response_body = response.text[:2000]
        log_agnes(
            f"Scene {scene_number}: create response "
            f"HTTP {response.status_code}; body={response_body!r}"
        )

        if response.is_error:
            error_text = response.text[:500].lower()

            if response.status_code == 429 or (
                response.status_code == 503 and (
                    "video_queue_full" in error_text
                    or "queue is full" in error_text
                )
            ):
                raise RuntimeError(
                    "Agnes video queue abhi full hai. "
                    "Request turant rok di gayi; lamba intezar nahi karaya. "
                    f"Agnes detail: {response.text[:250]}"
                )

            raise RuntimeError(
                f"Agnes request error {response.status_code}: "
                + response.text[:250]
            )

        try:
            data = response.json()
        except ValueError:
            log_agnes(f"Scene {scene_number}: response JSON parse failed")
            raise RuntimeError("Agnes ka response samajh nahi aaya.")

        video_id = data.get("video_id")
        if not video_id and isinstance(data.get("data"), dict):
            video_id = data["data"].get("video_id")

        if not video_id:
            log_agnes(
                f"Scene {scene_number}: successful HTTP response "
                f"but video_id missing; parsed={str(data)[:1000]}"
            )
            raise RuntimeError("Agnes ne video ID nahi di; video start nahi hua.")

        log_agnes(f"Scene {scene_number}: accepted; video_id={video_id}")

        deadline = time.monotonic() + SCENE_TIMEOUT_SECONDS
        result = None

        while time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL_SECONDS)

            try:
                check = client.get(
                    f"{AGNES_API}/agnesapi",
                    headers=headers,
                    params={
                        "video_id": video_id,
                        "model_name": AGNES_MODEL
                    },
                    timeout=20
                )

                if check.status_code in (
                    408, 429, 500, 502, 503, 504, 520, 522, 524
                ):
                    log_agnes(
                        f"Scene {scene_number}: poll HTTP "
                        f"{check.status_code}; body={check.text[:500]!r}"
                    )
                    continue

                check.raise_for_status()
                result = check.json()

            except (httpx.TimeoutException, httpx.TransportError) as exc:
                log_agnes(
                    f"Scene {scene_number}: poll connection issue "
                    f"{type(exc).__name__}: {str(exc)[:200]}"
                )
                continue
            except httpx.HTTPStatusError as exc:
                log_agnes(
                    f"Scene {scene_number}: poll HTTP error "
                    f"{exc.response.status_code}; "
                    f"body={exc.response.text[:500]!r}"
                )
                raise RuntimeError(
                    f"Agnes status check error {exc.response.status_code}"
                )

            status = str(result.get("status", "")).lower()
            log_agnes(
                f"Scene {scene_number}: poll status={status!r}; "
                f"response={str(result)[:700]}"
            )

            if status == "completed":
                break

            if status in ("failed", "error", "cancelled"):
                raise RuntimeError(
                    str(result.get("error") or "Agnes video generation failed.")
                )
        else:
            log_agnes(
                f"Scene {scene_number}: timed out after "
                f"{SCENE_TIMEOUT_SECONDS} seconds; video_id={video_id}"
            )
            raise TimeoutError(
                f"Scene {scene_number} 3 minute mein complete nahi hua. "
                "Request timeout kar di gayi."
            )

        video_url = result.get("url")
        if not video_url or not video_url.startswith(("https://", "http://")):
            log_agnes(
                f"Scene {scene_number}: completed but valid video URL missing; "
                f"response={str(result)[:1000]}"
            )
            raise RuntimeError("Agnes se valid video URL nahi mila.")

        try:
            download = client.get(video_url, timeout=60)
            download.raise_for_status()
            log_agnes(
                f"Scene {scene_number}: video download HTTP "
                f"{download.status_code}; bytes={len(download.content)}"
            )
        except httpx.HTTPError as exc:
            log_agnes(
                f"Scene {scene_number}: video download failed "
                f"{type(exc).__name__}: {str(exc)[:250]}"
            )
            raise RuntimeError(f"Video download nahi hua: {str(exc)[:180]}")

        target = folder / f"scene_{scene_number:02d}.mp4"
        target.write_bytes(download.content)

        if not target.exists() or target.stat().st_size == 0:
            raise RuntimeError("Downloaded scene khaali hai.")

        return target


async def make_voice(text, output, language):
    voice = (
        "hi-IN-SwaraNeural"
        if language.lower().startswith("hi")
        else "en-US-AriaNeural"
    )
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
    size = "720:1280" if ratio == "9:16" else "1280:720"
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
        scenes = []

        for i, clip_seconds in enumerate(scene_durations):
            scene_number = i + 1
            JOBS[job_id]["message"] = (
                f"AI scene {scene_number}/{scene_count} ban raha hai..."
            )
            log_agnes(
                f"Job {job_id}: starting scene {scene_number}/{scene_count}"
            )

            scene = await asyncio.to_thread(
                make_video,
                story_parts[i],
                req.aspect_ratio,
                folder,
                clip_seconds,
                scene_number,
                scene_count
            )
            scenes.append(scene)

        JOBS[job_id]["message"] = "Scenes jode ja rahe hain..."
        joined = await asyncio.to_thread(
            join_scenes, folder, scenes, req.aspect_ratio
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
                "[v][m]amix=inputs=2:duration=longest,apad[a]",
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
        log_agnes(f"Job {job_id}: FAILED: {type(exc).__name__}: {str(exc)[:1000]}")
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
        "background_jobs": True,
        "scene_timeout_seconds": SCENE_TIMEOUT_SECONDS,
        "parallel_scenes": 1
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

    log_agnes(f"Job {job_id}: /generate accepted; duration={req.duration_seconds}")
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
