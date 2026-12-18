"""B 站视频转文字 - 后端服务（个人自用）。

启动:
    uvicorn app:app --host 0.0.0.0 --port 8000

环境变量见 .env.example。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import asr
import bili

app = FastAPI(title="B 站视频转文字", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _load_env_file() -> None:
    """读取同目录下的 .env 配置文件（不覆盖已存在的环境变量）。"""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_env_file()

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

tasks: dict[str, dict[str, Any]] = {}
_tasks_lock = threading.Lock()


def _update(task_id: str, **fields: Any) -> None:
    with _tasks_lock:
        if task_id in tasks:
            tasks[task_id].update(fields)


def _check_token(token: str | None) -> None:
    if ACCESS_TOKEN and token != ACCESS_TOKEN:
        raise HTTPException(status_code=401, detail="访问口令不对")


class LinkRequest(BaseModel):
    url: str
    page: int = 1
    token: str | None = None


def _process_link(task_id: str, url: str, page: int, sessdata: str | None) -> None:
    workdir = tempfile.mkdtemp(prefix="b2t_")
    try:
        _update(task_id, status="running", progress=5, message="解析链接…")
        session = bili.make_session(sessdata)
        full_url = bili.resolve_short_link(url, session)
        bvid = bili.parse_bvid(full_url)
        info = bili.get_view(session, bvid, page)
        _update(
            task_id,
            progress=15,
            message=f"找到视频：{info['title'][:40]}（第 {info['page']}/{info['page_count']} P）",
            title=info["title"],
        )

        segments: list[dict[str, Any]] | None = None
        source = ""

        # 路径 A：官方字幕
        if sessdata:
            try:
                _update(task_id, progress=25, message="尝试读取已有字幕…")
                tracks = bili.get_subtitle_tracks(session, info["bvid"], info["cid"])
                track = bili.pick_track(tracks, info["cid"])
                if track:
                    segments = bili.download_subtitle(session, track, info["cid"])
                    if segments:
                        source = "官方字幕"
            except Exception:
                segments = None

        # 路径 B：音频转写
        if not segments:
            _update(task_id, progress=35, message="没有现成字幕，取音轨中…")
            audio_url = bili.get_audio_url(session, info["bvid"], info["cid"])
            audio_path = os.path.join(workdir, "audio.m4s")
            bili.download_audio(session, audio_url, audio_path)
            _update(task_id, progress=50, message="切分音频…")
            chunks = asr.split_audio(audio_path, workdir, float(info["duration"]))

            def cb(msg: str) -> None:
                _update(task_id, progress=55, message=msg)

            segments, provider = asr.transcribe_all(chunks, cb)
            source = f"语音识别（{provider}）"

        _update(task_id, progress=92, message="整理文字…")
        result = asr.build_outputs(segments, info["title"])
        result["source"] = source
        result["title"] = info["title"]
        _update(
            task_id,
            status="done",
            progress=100,
            message="完成",
            result=result,
        )
    except Exception as exc:
        _update(task_id, status="error", message=str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _process_upload(
    task_id: str, data: bytes, filename: str, title: str
) -> None:
    workdir = tempfile.mkdtemp(prefix="b2t_up_")
    try:
        _update(task_id, status="running", progress=10, message="保存音频…")
        src = os.path.join(workdir, "upload" + Path(filename).suffix)
        with open(src, "wb") as f:
            f.write(data)
        _update(task_id, progress=30, message="切分音频…")

        # 上传文件先统一转码为 16kHz 单声道，再按时间切片
        unified = os.path.join(workdir, "unified.mp3")
        import subprocess

        subprocess.run(
            [
                asr.ffmpeg_cmd(), "-y", "-loglevel", "error", "-i", src,
                "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "libmp3lame", "-q:a", "5", unified,
            ],
            check=True,
            capture_output=True,
            timeout=600,
        )
        duration = _probe_duration(unified)
        chunks = asr.split_audio(unified, workdir, duration)

        def cb(msg: str) -> None:
            _update(task_id, progress=50, message=msg)

        segments, provider = asr.transcribe_all(chunks, cb)
        result = asr.build_outputs(segments, title or filename)
        result["source"] = f"语音识别（{provider}）"
        result["title"] = title or filename
        _update(task_id, status="done", progress=100, message="完成", result=result)
    except Exception as exc:
        _update(task_id, status="error", message=str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _probe_duration(path: str) -> float:
    """用 ffmpeg 自带的 stderr 输出解析音频时长（无需 ffprobe）。"""
    import re
    import subprocess

    try:
        r = subprocess.run(
            [asr.ffmpeg_cmd(), "-hide_banner", "-i", path],
            capture_output=True,
            timeout=60,
        )
        m = re.search(
            r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)",
            r.stderr.decode("utf-8", "ignore"),
        )
        if m:
            h, mi, s, cs = (int(x) for x in m.groups())
            return h * 3600 + mi * 60 + s + cs / 100.0
    except Exception:
        pass
    return 86400.0  # 兜底：按 24 小时切，足够覆盖


@app.get("/api/config")
def config() -> JSONResponse:
    return JSONResponse(
        {
            "need_token": bool(ACCESS_TOKEN),
            "has_asr": bool(asr.available_providers()),
            "max_upload_mb": MAX_UPLOAD_MB,
        }
    )


@app.post("/api/transcribe")
def transcribe(req: LinkRequest) -> JSONResponse:
    _check_token(req.token)
    task_id = uuid.uuid4().hex
    with _tasks_lock:
        tasks[task_id] = {
            "status": "queued",
            "progress": 0,
            "message": "排队中",
            "result": None,
            "created": time.time(),
        }
    sessdata = os.getenv("SESSDATA", "").strip() or None
    threading.Thread(
        target=_process_link,
        args=(task_id, req.url.strip(), req.page, sessdata),
        daemon=True,
    ).start()
    return JSONResponse({"task_id": task_id})


@app.post("/api/upload")
async def upload(
    file: UploadFile = File(...),
    title: str = Form(""),
    token: str | None = Form(None),
) -> JSONResponse:
    _check_token(token)
    data = await file.read()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail="文件太大")
    task_id = uuid.uuid4().hex
    with _tasks_lock:
        tasks[task_id] = {
            "status": "queued",
            "progress": 0,
            "message": "排队中",
            "result": None,
            "created": time.time(),
        }
    threading.Thread(
        target=_process_upload,
        args=(task_id, data, file.filename or "audio.mp3", title),
        daemon=True,
    ).start()
    return JSONResponse({"task_id": task_id})


@app.get("/api/task/{task_id}")
def task_status(task_id: str) -> JSONResponse:
    with _tasks_lock:
        t = tasks.get(task_id)
        if not t:
            raise HTTPException(status_code=404, detail="任务不存在")
        snapshot = dict(t)
    if snapshot.get("status") in ("done", "error"):
        snapshot.pop("result", None) if snapshot.get("status") == "error" else None
    return JSONResponse(snapshot)


@app.get("/api/result/{task_id}")
def task_result(task_id: str, format: str = "plain") -> Any:
    with _tasks_lock:
        t = tasks.get(task_id)
        if not t:
            raise HTTPException(status_code=404, detail="任务不存在")
        if t.get("status") != "done":
            raise HTTPException(status_code=409, detail="任务还没完成")
        result = dict(t["result"] or {})
    text = result.get(format, result.get("plain", ""))
    return JSONResponse({"text": text, "source": result.get("source", "")})


@app.get("/api/download/{task_id}")
def task_download(task_id: str, format: str = "plain") -> FileResponse:
    with _tasks_lock:
        t = tasks.get(task_id)
        if not t or t.get("status") != "done":
            raise HTTPException(status_code=404, detail="任务不存在或未完成")
        result = dict(t["result"] or {})
    ext = {"plain": "txt", "timed": "txt", "srt": "srt"}.get(format, "txt")
    text = result.get(format, result.get("plain", ""))
    name = (result.get("title") or "transcript").replace("/", "_")[:50]
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=f".{ext}", delete=False
    )
    tmp.write(text)
    tmp.close()
    return FileResponse(
        tmp.name,
        filename=f"{name}.{ext}",
        media_type="text/plain; charset=utf-8",
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/manifest.webmanifest")
def manifest() -> FileResponse:
    return FileResponse(
        FRONTEND_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def service_worker() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "sw.js", media_type="application/javascript")


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
