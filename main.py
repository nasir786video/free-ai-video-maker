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
from magic_hour import Client
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "outputs"
OUT.mkdir(exist_ok=True)

MAGIC_HOUR_MODEL = "ltx-2.5"
MAGIC_HOUR_RESOLUTION = "480p"
MAGIC_HOUR_MAX_WAIT_SECONDS = 180

JOBS = {}
SCENE_TIMEOUT_SECONDS = 180


def log_video(message):
    print(f"[MAGIC_HOUR] {message}", flush=True)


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
    api_key = os.getenv("MAGIC_HOUR_API_KEY")
    if not api_key:
        raise RuntimeError(
            "MAGIC_HOUR_API_KEY Render Environment mein nahi mila."
        )

    scene_prompt = (
        "Create a high quality 3D animated cartoon story video. "
        "Keep characters, clothing, faces and visual style consistent. "
        "Use natural character animation and smooth camera movement. "
        f"This is scene {scene_number} of {total}. "
        f"Scene description: {prompt}"
    )

    log_video(
        f"Scene {scene_number}/{total}: starting; "
        f"model={MAGIC_HOUR_MODEL}, seconds={seconds}, "
        f"ratio={ratio}, resolution={MAGIC_HOUR_RESOLUTION}"
    )

    try:
        client = Client(token=api_key)
        result = client.v1.text_to_video.generate(
            end_seconds=float(seconds),
            style={"prompt": scene_prompt[:3900]},
            aspect_ratio=ratio,
            audio=False,
            model=MAGIC_HOUR_MODEL,
            name=f"Cartoon scene {scene_number}",
            resolution=MAGIC_HOUR_RESOLUTION,
            wait_for_completion=True,
            download_outputs=True,
            download_directory=str(folder),
            max_wait_seconds=MAGIC_HOUR_MAX_WAIT_SECONDS,
        )

        status = str(getattr(result, "status", "") or "").lower()
        project_id = getattr(result, "id", None)
        log_video(
            f"Scene {scene_number}: initial result "
            f"id={project_id}, status={status}"
        )

        if status in ("queued", "rendering", "processing", "in_progress"):
            if not project_id:
                raise RuntimeError(
                    "Magic Hour ne project ID nahi diya; status check nahi ho saka."
                )
            result = client.v1.video_projects.check_result(
                id=project_id,
                wait_for_completion=True,
                download_outputs=True,
                download_directory=str(folder),
                max_wait_seconds=MAGIC_HOUR_MAX_WAIT_SECONDS,
            )
            status = str(getattr(result, "status", "") or "").lower()
            log_video(
                f"Scene {scene_number}: resumed result "
                f"id={project_id}, status={status}"
            )

        if status and status not in ("complete", "completed", "success"):
            raise RuntimeError(
                f"Magic Hour video abhi complete nahi hua. Status: {status}. "
                "Dobara Generate dabane se pehle Render Logs check karein."
            )

        downloaded_paths = getattr(result, "downloaded_paths", None) or []
        candidates = []
        for item in downloaded_paths:
            candidates.append(Path(str(item)))

        # SDK versions may return paths in a response object; inspect output
        # folder as a safe fallback, excluding files from other scenes.
        candidates.extend(
            p for p in folder.glob("*")
            if p.suffix.lower() in (".mp4", ".mov", ".webm")
        )

        source = next(
            (
                p for p in candidates
                if p.exists() and p.is_file() and p.stat().st_size > 0
                and p.name != f"scene_{scene_number:02d}.mp4"
            ),
            None
        )

        if source is None:
            raise RuntimeError(
                "Magic Hour ne generation response diya, lekin downloaded "
                "video file nahi mili. Render Logs check karein."
            )

        target = folder / f"scene_{scene_number:02d}.mp4"
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)

        if not target.exists() or target.stat().st_size == 0:
            raise RuntimeError("Downloaded Magic Hour scene khaali hai.")

        log_video(
            f"Scene {scene_number}: downloaded successfully; "
            f"bytes={target.stat().st_size}"
        )
        return target

    except Exception as exc:
        log_video(
            f"Scene {scene_number}: FAILED "
            f"{type(exc).__name__}: {str(exc)[:1000]}"
        )
        raise RuntimeError(f"Magic Hour error: {str(exc)[:450]}")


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
            log_video(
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
        log_video(
            f"Job {job_id}: FAILED: "
            f"{type(exc).__name__}: {str(exc)[:1000]}"
        )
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
        "video_provider": MAGIC_HOUR_MODEL,
        "background_jobs": True,
        "scene_timeout_seconds": MAGIC_HOUR_MAX_WAIT_SECONDS,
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

    if not os.getenv("MAGIC_HOUR_API_KEY"):
        raise HTTPException(
            status_code=500,
            detail="MAGIC_HOUR_API_KEY Render Environment mein nahi mila."
        )

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "status": "queued",
        "message": "Aapki kahani queue mein hai.",
        "video_url": None
    }

    log_video(
        f"Job {job_id}: /generate accepted; "
        f"duration={req.duration_seconds}"
    )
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
