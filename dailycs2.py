# -*- coding: utf-8 -*-
"""每日CS2 当天视频 → 提取文案（字幕或烧录字幕 OCR）→ 大模型总结成 CS 资讯。

对外只有一个同步入口：
    collect_dailycs2_news(conf) -> {"items": [...], "today": bool, "videos": [...]}

依赖：ffmpeg（截帧）、PowerShell + Windows OCR（zh-Hans-CN，读烧录字幕）、
PIL（拼图裁剪，AstrBot 自带 pillow）。所有子进程都带 CREATE_NO_WINDOW，避免弹窗。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_MID = "494669258"  # UP 每日CS2
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_API_BASE = "https://api.deepseek.com/v1"


# ----------------------------------------------------------------------
# B站接口 & WBI 签名
# ----------------------------------------------------------------------
_COOKIE_OVERRIDE = ""


def _load_bili_cookies() -> str:
    """B 站 Cookie：只使用本插件配置项 bili_cookie（留空则匿名访问），
    不读取其它插件或 AstrBot 全局配置里的凭据。"""
    return _COOKIE_OVERRIDE


def _headers() -> dict:
    cookie = _load_bili_cookies()
    h = {
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }
    if cookie:
        h["Cookie"] = cookie
    return h


def _raw_get_json(url: str, params: dict | None = None, timeout: int = 20) -> dict:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


_WBI_CACHE: dict = {"key": "", "at": 0.0}


def _wbi_key() -> str:
    now = time.time()
    if _WBI_CACHE["key"] and now - _WBI_CACHE["at"] < 600:
        return str(_WBI_CACHE["key"])
    nav = _raw_get_json("https://api.bilibili.com/x/web-interface/nav")
    wbi = (nav.get("data") or {}).get("wbi_img") or {}
    img = str(wbi.get("img_url", "")).rsplit("/", 1)[-1].split(".")[0]
    sub = str(wbi.get("sub_url", "")).rsplit("/", 1)[-1].split(".")[0]
    raw = img + sub
    key = "".join(raw[i] for i in MIXIN_TAB)[:32]
    _WBI_CACHE["key"] = key
    _WBI_CACHE["at"] = now
    return key


def _sign(params: dict) -> dict:
    key = _wbi_key()
    p = {k: str(v) for k, v in dict(params, wts=int(time.time())).items()}
    p = {k: p[k] for k in sorted(p)}
    clean = {k: "".join(ch for ch in v if ch not in "!'()*") for k, v in p.items()}
    query = urllib.parse.urlencode(clean)
    clean["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
    return clean


def _api_get(url: str, params: dict | None = None, wbi: bool = False, timeout: int = 20) -> dict:
    if wbi:
        params = _sign(params or {})
    return _raw_get_json(url, params, timeout)


# ----------------------------------------------------------------------
# 找当天的视频
# ----------------------------------------------------------------------
def list_recent_videos(mid: str, ps: int = 20, pn: int = 1) -> list[dict]:
    data = _api_get(
        "https://api.bilibili.com/x/space/wbi/arc/search",
        {"mid": str(mid), "ps": ps, "pn": pn, "order": "pubdate"},
        wbi=True,
    )
    vlist = (((data.get("data") or {}).get("list") or {}).get("vlist") or [])
    return [v for v in vlist if v.get("bvid")]


def pick_today_videos(videos: list[dict], fallback_hours: int = 30) -> tuple[list[dict], bool]:
    """返回 (选中的视频, 是否确实是今天的视频)。"""
    today = datetime.now().date()
    todays = [
        v for v in videos
        if datetime.fromtimestamp(float(v.get("created") or 0)).date() == today
    ]
    if todays:
        return todays, True
    if not fallback_hours:
        return [], False
    now = time.time()
    recent = [
        v for v in videos
        if now - fallback_hours * 3600 <= float(v.get("created") or 0) <= now
    ]
    return recent[:1], False


def parse_date_arg(text: str) -> date | None:
    """把「2026-12-25」「12-25」「12月25日」「昨天」「3天前」等解析成本地日期。"""
    s = (text or "").strip()
    if not s:
        return None
    today = datetime.now().date()
    rel = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2, "大前天": -3}
    if s in rel:
        return today + timedelta(days=rel[s])
    m = re.match(r"^(\d{1,3})\s*天前$", s)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})[日号]?$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})[-/.月](\d{1,2})[日号]?$", s)
    if m:
        mo, dy = int(m.group(1)), int(m.group(2))
        for year in (today.year, today.year - 1):
            try:
                d = date(year, mo, dy)
            except ValueError:
                continue
            if d <= today:
                return d
        return None
    return None


def find_videos_on_date(
    mid: str, target: date, ps: int = 30, max_pages: int = 15,
) -> list[dict]:
    """翻 UP 主投稿页，找出 target 这一天发布的视频（按发布时间升序）。"""
    start = datetime(target.year, target.month, target.day).timestamp()
    end = start + 86400
    found: list[dict] = []
    for pn in range(1, max_pages + 1):
        try:
            data = _api_get(
                "https://api.bilibili.com/x/space/wbi/arc/search",
                {"mid": str(mid), "ps": ps, "pn": pn, "order": "pubdate"},
                wbi=True,
            )
        except Exception:  # noqa: BLE001
            break
        vlist = (((data.get("data") or {}).get("list") or {}).get("vlist") or [])
        if not vlist:
            break
        for v in vlist:
            c = float(v.get("created") or 0)
            if start <= c < end and v.get("bvid"):
                found.append(v)
        oldest = min(float(v.get("created") or 0) for v in vlist)
        if oldest < start or len(vlist) < ps:
            break
        time.sleep(0.2)
    found.sort(key=lambda v: float(v.get("created") or 0))
    return found


# ----------------------------------------------------------------------
# 视频文案：字幕接口 → 兜底 OCR 烧录字幕
# ----------------------------------------------------------------------
def _video_subtitles(bvid: str, cid: int) -> str:
    try:
        pv = _api_get(
            "https://api.bilibili.com/x/player/wbi/v2",
            {"bvid": bvid, "cid": cid},
            wbi=True,
        )
        subs = (((pv.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
        for sub in subs:
            url = str(sub.get("subtitle_url") or "")
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                js = json.loads(resp.read().decode("utf-8", "replace"))
            lines = [str(x.get("content") or "").strip() for x in (js.get("body") or [])]
            text = "\n".join(x for x in lines if x)
            if text:
                return text
    except Exception:  # noqa: BLE001
        pass
    return ""


def _download_video(bvid: str, cid: int, out_path: str, timeout: int = 180) -> bool:
    pu = _api_get(
        "https://api.bilibili.com/x/player/wbi/playurl",
        {
            "bvid": bvid, "cid": cid, "qn": 32, "fnval": 1, "fnver": 0,
            "fourk": 0, "platform": "html5", "high_quality": 1,
        },
        wbi=True,
    )
    durl = ((pu.get("data") or {}).get("durl") or [])
    url = str(durl[0].get("url") or "") if durl else ""
    if not url:
        return False
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": f"https://www.bilibili.com/video/{bvid}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(out_path, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    return os.path.getsize(out_path) > 10000


def _find_ffmpeg(conf_ffmpeg: str = "") -> str:
    candidates = [
        conf_ffmpeg,
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "ffmpeg.exe"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
        os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "chocolatey", "bin", "ffmpeg.exe"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    found = shutil.which("ffmpeg")
    return found or "ffmpeg"


def _cjk_join(line: str) -> str:
    line = re.sub(
        r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])",
        "", line,
    )
    line = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[A-Za-z0-9])", " ", line)
    line = re.sub(r"(?<=[A-Za-z0-9])\s+(?=[\u4e00-\u9fff])", " ", line)
    return line.strip()


def _ocr_page(page_path: str, txt_path: str, ocr_ps: str) -> str:
    """单张图 OCR（保留兼容；批处理走 _ocr_pages）。"""
    return _ocr_pages([page_path], txt_path, ocr_ps)


def _ocr_pages(page_paths: list[str], txt_path: str, ocr_ps: str) -> str:
    """一次 PowerShell 调用 OCR 多张拼页图（省掉每页重启进程的开销）。"""
    if os.path.exists(txt_path):
        try:
            os.remove(txt_path)
        except OSError:
            pass
    if not page_paths:
        return ""
    if len(page_paths) == 1:
        args = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", ocr_ps, "-ImagePath", page_paths[0], "-OutPath", txt_path,
        ]
    else:
        list_path = txt_path + ".list.txt"
        with open(list_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(page_paths))
        args = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", ocr_ps, "-ImageList", list_path, "-OutPath", txt_path,
        ]
    try:
        subprocess.run(args, capture_output=True, timeout=240, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return ""
    if os.path.exists(txt_path):
        with open(txt_path, encoding="utf-8") as fh:
            return fh.read()
    return ""


def _band_sig(band) -> list[int]:
    small = band.resize((48, 8))
    return list(small.getdata())


def _bands_similar(a: list[int], b: list[int], threshold: float = 5.0) -> bool:
    if not a or not b or len(a) != len(b):
        return False
    diff = sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    return diff < threshold


def ocr_video_captions(video_path: str, workdir: str, ffmpeg: str, ocr_ps: str) -> str:
    """把视频底部烧录字幕逐秒截出来，拼页后交给 Windows OCR。"""
    from PIL import Image

    frames_dir = os.path.join(workdir, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    for f in os.listdir(frames_dir):
        if f.startswith("cap_"):
            try:
                os.remove(os.path.join(frames_dir, f))
            except OSError:
                pass
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", video_path,
         "-vf", "fps=1", os.path.join(frames_dir, "cap_%04d.jpg")],
        capture_output=True, timeout=180, creationflags=NO_WINDOW,
    )
    frames = sorted(
        f for f in os.listdir(frames_dir) if f.startswith("cap_") and f.endswith(".jpg")
    )
    if not frames:
        return ""

    bands = []
    prev_sig = None
    for name in frames:
        im = Image.open(os.path.join(frames_dir, name)).convert("L")
        w, h = im.size
        band = im.crop((0, int(h * 0.875), w, int(h * 0.995)))
        band = band.resize((band.size[0] * 2, band.size[1] * 2), Image.LANCZOS)
        # 连续秒字幕没变就跳过，减少 OCR 页数（视频里字幕常常停留 2-4 秒）
        sig = _band_sig(band)
        if prev_sig is not None and _bands_similar(prev_sig, sig):
            continue
        prev_sig = sig
        bands.append(band)

    pages: list[tuple[str, str]] = []
    page_rows = 8
    for b in range(0, len(bands), page_rows):
        chunk = bands[b:b + page_rows]
        w = max(bd.size[0] for bd in chunk)
        gap = 20
        hh = sum(bd.size[1] + gap for bd in chunk)
        page = Image.new("L", (w, hh), 255)
        y = 0
        for bd in chunk:
            page.paste(bd, (0, y))
            y += bd.size[1] + gap
        pp = os.path.join(workdir, f"_page_{b}.png")
        page.save(pp)
        pages.append((pp, os.path.join(workdir, f"_page_{b}.txt")))

    raw_lines: list[str] = []
    if pages:
        # 一次 PowerShell 进程把全部页面 OCR 完，用分隔符拆回每页
        text = _ocr_pages([p for p, _ in pages], pages[0][1], ocr_ps)
        if "<<<PAGE>>>" in text:
            chunks = text.split("\n<<<PAGE>>>\n")
        else:
            chunks = [text]
        # 万一脚本不支持批量，回退逐页
        if len(chunks) != len(pages):
            chunks = []
            for pp, tp in pages:
                chunks.append(_ocr_page(pp, tp, ocr_ps))
        for text in chunks:
            for line in text.splitlines():
                line = line.strip()
                if line and line != "<<<PAGE>>>":
                    raw_lines.append(line)

    merged: list[str] = []
    for line in raw_lines:
        clean = _cjk_join(line)
        if not clean:
            continue
        if merged:
            prev = merged[-1]
            ratio = difflib.SequenceMatcher(
                None, prev.replace(" ", ""), clean.replace(" ", "")
            ).ratio()
            if ratio >= 0.75:
                if len(clean.replace(" ", "")) > len(prev.replace(" ", "")):
                    merged[-1] = clean
                continue
        merged.append(clean)
    return "\n".join(merged)


def video_script_text(bvid: str, conf: dict | None = None) -> tuple[str, dict]:
    """返回 (文案, 视频信息)。优先官方字幕，没有就 OCR 烧录字幕。"""
    global _COOKIE_OVERRIDE
    conf = conf or {}
    _COOKIE_OVERRIDE = str(conf.get("bili_cookie") or "")
    info = _api_get("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
    data = info.get("data") or {}
    cid = data.get("cid")
    if not cid:
        return "", data
    text = _video_subtitles(bvid, int(cid))
    if text:
        return text, data
    ffmpeg = _find_ffmpeg(str(conf.get("ffmpeg_path") or ""))
    ocr_ps = str(conf.get("ocr_ps_path") or "")
    if not ocr_ps:
        ocr_ps = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ocr_win.ps1")
    workdir = str(conf.get("work_dir") or "") or os.path.join(
        os.path.expanduser("~"), ".astrbot", "data", "plugin_data",
        "astrbot_plugin_dailycs2_news", "work",
    )
    os.makedirs(workdir, exist_ok=True)
    mp4 = os.path.join(workdir, f"{bvid}.mp4")
    try:
        if _download_video(bvid, int(cid), mp4):
            text = ocr_video_captions(mp4, workdir, ffmpeg, ocr_ps)
    finally:
        try:
            if os.path.exists(mp4):
                os.remove(mp4)
        except OSError:
            pass
    return text, data


# ----------------------------------------------------------------------
# 大模型总结
# ----------------------------------------------------------------------
def _deepseek_key(conf_key: str = "", api_base: str = "") -> str:
    """总结用的 key。

    1) 只使用本插件显式配置的 summary_api_key；
    2) 留空时才从 AstrBot 全局 cmd_config.json 的 provider_sources 里
       精确挑选「DeepSeek 官方」供应商（provider 含 deepseek、api_base 主机
       为 api.deepseek.com），且仅当总结请求本身也发往 api.deepseek.com 时复用；
    3) 绝不把其它供应商（OpenAI / Anthropic 等）的密钥发给任何地方。
    """
    if conf_key:
        return conf_key
    try:
        host = (urllib.parse.urlparse(api_base or DEFAULT_API_BASE).hostname or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    if host != "api.deepseek.com" and not host.endswith(".deepseek.com"):
        return ""
    path = os.path.join(os.path.expanduser("~"), ".astrbot", "data", "cmd_config.json")
    try:
        with open(path, encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
    except Exception:  # noqa: BLE001
        return ""
    for src in (cfg.get("provider_sources") or []):
        if not isinstance(src, dict):
            continue
        if src.get("enable") is False:
            continue
        provider = str(src.get("provider") or "").strip().lower()
        src_base = str(src.get("api_base") or "").strip()
        try:
            src_host = (urllib.parse.urlparse(src_base).hostname or "").lower()
        except Exception:  # noqa: BLE001
            src_host = ""
        if "deepseek" not in provider and src_host != "api.deepseek.com":
            continue
        if src_host and not src_host.endswith("deepseek.com"):
            continue
        keys = src.get("key") or []
        if isinstance(keys, str):
            keys = [keys]
        for k in keys:
            if k:
                return str(k)
    return ""


def summarize_captions(
    captions: str, title: str, link: str, key: str,
    api_base: str = DEFAULT_API_BASE, model: str = DEFAULT_MODEL,
    timeout: int = 120,
) -> list[dict]:
    prompt = (
        "你是 CS2 电竞资讯编辑。下面是 B 站 UP 主「每日CS2」一条视频的口播/字幕文案（OCR 识别，"
        "可能有错字、错词、重复行、英文名大小写/拼写混乱，请按 CS2 常识还原，例如 FaIcon→Falcons、"
        "slmple→s1mple、TeSeS、kyousuke、zont1x、syph0、HLTV、TOP20 等）。\n"
        "请把文案整理成 2-6 条中文资讯条目。每条：title 不超过 30 字、概括这条新闻；summary 40-90 字，"
        "讲清谁做了什么/为什么重要，不要编造文案里没有的事实，数字和名字要准确。\n"
        '只输出 JSON 对象：{"items":[{"title":"...","summary":"..."}]}\n\n'
        f"视频标题：{title}\n\n字幕文案：\n{captions[:8000]}"
    )
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你输出严格合法的 JSON，不要 Markdown 代码块。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 1600,
        "response_format": {"type": "json_object"},
        "reasoning_effort": "none",
    }
    url = api_base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    obj = json.loads(content)
    items = obj.get("items") if isinstance(obj, dict) else obj
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("title") or "").strip()
        s = str(it.get("summary") or "").strip()
        if not t and not s:
            continue
        out.append({"title": t[:120], "summary": s[:400]})
        if len(out) >= 6:
            break
    return out


# ----------------------------------------------------------------------
# 对外入口
# ----------------------------------------------------------------------
def collect_dailycs2_news(
    conf: dict | None = None, target_date: date | None = None,
) -> dict:
    """抓「每日CS2」视频 → 文案 → 总结成资讯条目。

    target_date 为空：抓当天（当天没发就按 fallback_hours 取最近一条兜底）；
    target_date 指定：只找那一天的视频，找不到就不出结果。
    返回 {"items": [...], "today": bool, "videos": [...], "date": str, "error": str}
    """
    global _COOKIE_OVERRIDE
    conf = conf or {}
    _COOKIE_OVERRIDE = str(conf.get("bili_cookie") or "")
    mid = str(conf.get("dailycs2_mid") or DEFAULT_MID)
    max_videos = max(1, int(conf.get("dailycs2_max_videos") or 1))
    fallback_hours = int(conf.get("dailycs2_fallback_hours") or 30)
    limit = int(conf.get("news_items") or 10)
    api_base = str(conf.get("summary_api_base") or DEFAULT_API_BASE)
    key = _deepseek_key(str(conf.get("summary_api_key") or ""), api_base)
    model = str(conf.get("summary_model") or DEFAULT_MODEL)

    result: dict = {
        "items": [], "today": False, "videos": [], "error": "",
        "date": target_date.isoformat() if target_date else "",
    }
    if not key:
        result["error"] = "no deepseek key"
        return result

    if target_date is not None:
        picked = find_videos_on_date(mid, target_date)
        if not picked:
            result["error"] = f"每日CS2 在 {target_date.isoformat()} 没有视频"
            return result
    else:
        videos = list_recent_videos(mid)
        picked, is_today = pick_today_videos(videos, fallback_hours)
        result["today"] = bool(is_today and picked)
    picked = picked[:max_videos]
    result["videos"] = [v.get("bvid") for v in picked]

    all_items: list[dict] = []
    for v in picked:
        bvid = str(v.get("bvid") or "")
        if not bvid:
            continue
        link = f"https://www.bilibili.com/video/{bvid}"
        title = str(v.get("title") or "").strip()
        created = float(v.get("created") or 0)
        try:
            captions, info = video_script_text(bvid, conf)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{bvid}: {exc}"
            continue
        if not captions or len(captions.strip()) < 20:
            continue
        if not title:
            title = str(info.get("title") or "")
        try:
            items = summarize_captions(captions, title, link, key, api_base, model)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{bvid} summary: {exc}"
            continue
        for it in items:
            all_items.append({
                "title": it["title"],
                "summary": it["summary"],
                "link": link,
                "source": "每日CS2",
                "published": created,
            })
        if len(all_items) >= limit:
            break
    result["items"] = all_items[:limit]
    return result
