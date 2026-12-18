"""B 站视频解析：BV 号提取、WBI 签名、字幕轨、DASH 音轨。

个人学习自用。不存储视频/音频/字幕，仅内存中转。
"""

from __future__ import annotations

import hashlib
import re
import time
import urllib.parse
from typing import Any

import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_wbi_cache: dict[str, float | str] = {}


class BiliError(Exception):
    pass


def make_session(sessdata: str | None = None) -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    if sessdata:
        s.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")
    return s


def resolve_short_link(url: str, session: requests.Session) -> str:
    """b23.tv 短链跟随跳转到完整地址。"""
    if "b23.tv" in url:
        try:
            r = session.get(url, allow_redirects=True, timeout=15)
            return r.url
        except requests.RequestException as exc:
            raise BiliError(f"短链解析失败: {exc}") from exc
    return url


def parse_bvid(text: str) -> str:
    m = re.search(r"(BV[0-9A-Za-z]{10})", text)
    if m:
        return m.group(1)
    raise BiliError("没找到 BV 号，请粘贴完整的 B 站视频链接或 BV 号")


def get_view(session: requests.Session, bvid: str, page: int = 1) -> dict[str, Any]:
    r = session.get(
        "https://api.bilibili.com/x/web-interface/view",
        params={"bvid": bvid},
        timeout=15,
    )
    data = r.json()
    if data.get("code") != 0:
        raise BiliError(f"读取视频信息失败: {data.get('message', '未知错误')}")
    info = data["data"]
    pages = info.get("pages") or []
    if not pages:
        raise BiliError("这个视频没有可解析的分 P")
    idx = min(max(page - 1, 0), len(pages) - 1)
    target = pages[idx]
    return {
        "bvid": bvid,
        "aid": info["aid"],
        "cid": target["cid"],
        "page": idx + 1,
        "page_count": len(pages),
        "title": info["title"],
        "part": target.get("part", ""),
        "duration": target.get("duration", info.get("duration", 0)),
    }


def _get_wbi_keys(session: requests.Session) -> tuple[str, str]:
    now = time.time()
    cached = _wbi_cache
    if cached.get("img_key") and now - float(cached.get("ts", 0)) < 86400:
        return str(cached["img_key"]), str(cached["sub_key"])
    r = session.get("https://api.bilibili.com/x/web-interface/nav", timeout=15)
    data = r.json().get("data") or {}
    wbi = data.get("wbi_img") or {}
    img_url = wbi.get("img_url", "")
    sub_url = wbi.get("sub_url", "")
    if not img_url or not sub_url:
        raise BiliError("拿不到 WBI 签名密钥，稍后再试")
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    _wbi_cache.update({"img_key": img_key, "sub_key": sub_key, "ts": now})
    return img_key, sub_key


def wbi_sign(params: dict[str, Any], img_key: str, sub_key: str) -> dict[str, Any]:
    raw = img_key + sub_key
    mixin = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    p = dict(params)
    p["wts"] = int(time.time())
    p = dict(sorted(p.items()))
    query = urllib.parse.urlencode(p)
    p["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return p


def get_subtitle_tracks(
    session: requests.Session, bvid: str, cid: int
) -> list[dict[str, Any]]:
    """取字幕轨列表。未登录时 B 站返回空数组。"""
    img_key, sub_key = _get_wbi_keys(session)
    params = wbi_sign({"bvid": bvid, "cid": cid}, img_key, sub_key)
    r = session.get(
        "https://api.bilibili.com/x/player/wbi/v2",
        params=params,
        timeout=15,
    )
    data = r.json().get("data") or {}
    return ((data.get("subtitle") or {}).get("subtitles")) or []


def pick_track(
    tracks: list[dict[str, Any]], cid: int
) -> dict[str, Any] | None:
    """优先 UP 主中文字幕，其次 AI 中文字幕。"""
    for t in tracks:
        lan = t.get("lan", "")
        if lan.startswith("zh") and not lan.startswith("ai"):
            return t
    for t in tracks:
        if t.get("lan", "").startswith("ai-zh"):
            return t
    return tracks[0] if tracks else None


def download_subtitle(
    session: requests.Session, track: dict[str, Any], cid: int
) -> list[dict[str, Any]] | None:
    url = track.get("subtitle_url") or ""
    # 防止拿到不属于当前视频的字幕（CID 校验）
    if str(cid) not in url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    try:
        r = session.get(url, timeout=15)
        body = r.json().get("body") or []
    except (requests.RequestException, ValueError):
        return None
    segments = [
        {
            "start": float(x.get("from", 0)),
            "end": float(x.get("to", 0)),
            "text": (x.get("content") or "").strip(),
        }
        for x in body
        if (x.get("content") or "").strip()
    ]
    return segments or None


def get_audio_url(
    session: requests.Session, bvid: str, cid: int
) -> str:
    """取 DASH 独立音轨，选最小带宽（语音识别足够，上传量最小）。"""
    base = {
        "bvid": bvid,
        "cid": cid,
        "fnval": 4048,
        "fnver": 0,
        "fourk": 0,
    }
    audios: list[dict[str, Any]] = []
    try:
        img_key, sub_key = _get_wbi_keys(session)
        signed = wbi_sign(base, img_key, sub_key)
        r = session.get(
            "https://api.bilibili.com/x/player/wbi/playurl",
            params=signed,
            timeout=15,
        )
        audios = ((r.json().get("data") or {}).get("dash") or {}).get("audio") or []
    except (requests.RequestException, ValueError, BiliError):
        pass
    if not audios:
        r = session.get(
            "https://api.bilibili.com/x/player/playurl",
            params=base,
            timeout=15,
        )
        audios = ((r.json().get("data") or {}).get("dash") or {}).get("audio") or []
    if not audios:
        raise BiliError(
            "取不到音轨：可能是付费/大会员/互动视频，或接口临时变动。"
            "可改用「上传自己的音频」方式"
        )
    audio = min(audios, key=lambda a: a.get("bandwidth", 10**9))
    url = audio.get("baseUrl") or ""
    if not url and audio.get("backupUrl"):
        url = audio["backupUrl"][0]
    if not url:
        raise BiliError("音轨地址为空")
    return url


def download_audio(session: requests.Session, url: str, out_path: str) -> int:
    """下载音轨到临时文件，返回字节数。"""
    total = 0
    with session.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    total += len(chunk)
    return total
