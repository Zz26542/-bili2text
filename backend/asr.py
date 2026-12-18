"""语音转文字：SiliconFlow SenseVoiceSmall（首选）+ Groq Whisper（备选）。

两个都是免费层；按配置的顺序尝试，前一个失败自动切下一个。
"""

from __future__ import annotations

import os
import re
import subprocess
import wave
from pathlib import Path
from typing import Any

import requests

SILICONFLOW_URL = "https://api.siliconflow.cn/v1/audio/transcriptions"
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"

CHUNK_SECONDS = 600  # 10 分钟一片，确保小于免费层 25MB 上限


def ffmpeg_cmd() -> str:
    """定位 ffmpeg：环境变量 > 项目内置 bin/ > 系统 PATH。"""
    env_path = os.getenv("FFMPEG_PATH", "").strip()
    if env_path:
        return env_path
    local = Path(__file__).resolve().parent / "bin" / "ffmpeg.exe"
    if local.exists():
        return str(local)
    local_unix = Path(__file__).resolve().parent / "bin" / "ffmpeg"
    if local_unix.exists():
        return str(local_unix)
    return "ffmpeg"


class ASRError(Exception):
    pass


def split_audio(src: str, workdir: str, duration: float) -> list[tuple[str, float]]:
    """用 ffmpeg 按时间切片，返回 (文件路径, 起始秒)。"""
    if duration <= 0:
        raise ASRError("音频时长为 0")
    chunks: list[tuple[str, float]] = []
    start = 0.0
    i = 0
    while start < duration:
        out = os.path.join(workdir, f"chunk_{i:04d}.mp3")
        cmd = [
            ffmpeg_cmd(), "-y", "-loglevel", "error",
            "-ss", str(start), "-i", src,
            "-t", str(CHUNK_SECONDS),
            "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-q:a", "5",
            out,
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=300)
        except FileNotFoundError as exc:
            raise ASRError("没找到 ffmpeg，请先安装并加入 PATH") from exc
        except subprocess.CalledProcessError as exc:
            raise ASRError(f"ffmpeg 切片失败: {exc.stderr.decode('utf-8', 'ignore')[:200]}") from exc
        chunks.append((out, start))
        start += CHUNK_SECONDS
        i += 1
    return chunks


def _wav_duration(path: str) -> float:
    try:
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def _clean_sensevoice(text: str) -> str:
    text = re.sub(r"<\|[^|]+\|>", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _post_transcription(
    url: str,
    api_key: str,
    model: str,
    file_path: str,
    extra: dict[str, str] | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    with open(file_path, "rb") as f:
        files = {"file": (os.path.basename(file_path), f, "audio/mpeg")}
        data = {"model": model}
        if extra:
            data.update(extra)
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            files=files,
            data=data,
            timeout=timeout,
        )
    if r.status_code != 200:
        raise ASRError(f"转写接口返回 {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError as exc:
        raise ASRError("转写接口返回的不是 JSON") from exc


def transcribe_chunk(
    path: str,
    offset: float,
    provider: str,
    api_key: str,
) -> list[dict[str, Any]]:
    """转写单个切片，返回带绝对时间戳的片段列表。"""
    if provider == "siliconflow":
        result = _post_transcription(
            SILICONFLOW_URL, api_key,
            "FunAudioLLM/SenseVoiceSmall", path,
        )
        text = _clean_sensevoice(str(result.get("text", "")))
        if not text:
            raise ASRError("SenseVoice 返回空文本")
        return [{"start": offset, "end": offset + CHUNK_SECONDS, "text": text}]

    if provider == "groq":
        result = _post_transcription(
            GROQ_URL, api_key,
            "whisper-large-v3-turbo", path,
            {"response_format": "verbose_json"},
        )
        segs = result.get("segments") or []
        out = [
            {
                "start": offset + float(s.get("start", 0)),
                "end": offset + float(s.get("end", 0)),
                "text": (s.get("text") or "").strip(),
            }
            for s in segs
            if (s.get("text") or "").strip()
        ]
        if not out:
            text = str(result.get("text", "")).strip()
            if text:
                out = [{"start": offset, "end": offset + CHUNK_SECONDS, "text": text}]
        if not out:
            raise ASRError("Groq 返回空文本")
        return out

    raise ASRError(f"未知的 ASR 通道: {provider}")


def available_providers() -> list[tuple[str, str]]:
    """按优先级返回已配置密钥的 (provider, key)。"""
    providers: list[tuple[str, str]] = []
    sf = os.getenv("SILICONFLOW_API_KEY", "").strip()
    groq = os.getenv("GROQ_API_KEY", "").strip()
    if sf:
        providers.append(("siliconflow", sf))
    if groq:
        providers.append(("groq", groq))
    return providers


def transcribe_all(
    chunks: list[tuple[str, float]],
    progress_cb: Any = None,
) -> tuple[list[dict[str, Any]], str]:
    """转写全部分片，返回 (片段列表, 实际使用的通道)。"""
    providers = available_providers()
    if not providers:
        raise ASRError("没有配置任何 ASR 密钥，请设置 SILICONFLOW_API_KEY 或 GROQ_API_KEY")

    last_error: Exception | None = None
    for provider, key in providers:
        try:
            segments: list[dict[str, Any]] = []
            total = len(chunks)
            for i, (path, offset) in enumerate(chunks, 1):
                segments.extend(transcribe_chunk(path, offset, provider, key))
                if progress_cb:
                    progress_cb(f"转写中 {i}/{total}（{provider}）")
            if segments:
                return segments, provider
        except Exception as exc:  # 降级到下一个通道
            last_error = exc
            if progress_cb:
                progress_cb(f"{provider} 失败，尝试下一个通道")
    raise ASRError(f"所有转写通道都失败: {last_error}")


def build_outputs(
    segments: list[dict[str, Any]], title: str
) -> dict[str, str]:
    """把带时间戳的片段拼成三种格式。"""
    plain_lines: list[str] = []
    timed_lines: list[str] = []
    srt_lines: list[str] = []

    def fmt(sec: float) -> str:
        sec = max(0, sec)
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = int(sec % 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    for i, seg in enumerate(segments, 1):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        plain_lines.append(text)
        timed_lines.append(f"[{fmt(seg.get('start', 0))}] {text}")
        srt_lines.extend(
            [
                str(i),
                f"{fmt(seg.get('start', 0))},000 --> {fmt(seg.get('end', 0))},000",
                text,
                "",
            ]
        )

    header = f"# {title}\n\n" if title else ""
    return {
        "title": title,
        "plain": header + "\n".join(plain_lines),
        "timed": header + "\n".join(timed_lines),
        "srt": "\n".join(srt_lines),
    }
