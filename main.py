# -*- coding: utf-8 -*-
"""QQ机器人每日CS2资讯插件：不依赖任何搜索 API key。

- `/搜 关键词`：Bing 的 RSS 输出（免 key）取前 5 条，直接拼成文字回给你 —— 不经过模型，0 token。
- `/网页 网址`：抓一个网页，抽出正文前 1500 字 —— 也不经过模型。
- `/资讯`：看每天 12:00 自动同步下来的 CS 资讯清单；`/资讯 2026-12-25`（或 `/资讯 昨天`）查指定那天每日CS2的视频总结；`/资讯 刷新` 立刻重抓。

为什么用 Bing RSS：本机能直连 bing.com（0.3s），RSS 的 <item> 里就有标题/摘要/链接，
比抓 HTML 稳，也不容易触发反爬。所有请求都带超时、限频和 5 分钟缓存，避免刷爆。

CS 资讯默认从 B站 UP「每日CS2」(mid 494669258) 当天视频里提取文案（官方字幕，没有就
ffmpeg 截帧 + Windows OCR 读底部烧录字幕），再用 DeepSeek 总结成条目；抓不到才回退
esportsinsider / esports.net 的 RSS。HLTV、Dot Esports、Dexerto 这些都 403，别再试了。
同步结果落在 plugin_data/astrbot_plugin_dailycs2_news/cs_news.json。
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star

try:  # 同目录的「每日CS2」视频文案抓取模块
    from .dailycs2 import collect_dailycs2_news, parse_date_arg
except Exception:  # noqa: BLE001
    try:
        from dailycs2 import collect_dailycs2_news, parse_date_arg
    except Exception:  # noqa: BLE001
        collect_dailycs2_news = None  # type: ignore[assignment]
        parse_date_arg = None  # type: ignore[assignment]

try:  # 不同版本路径不一样，取不到就退回相对目录
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # noqa: BLE001
    get_astrbot_plugin_data_path = None  # type: ignore[assignment]

SEARCH_TIMEOUT = 12
PAGE_TIMEOUT = 15
CACHE_TTL = 300  # 秒
MAX_RESULTS = 5
RATE_LIMIT_PER_MIN = 10
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

PLUGIN_NAME = "astrbot_plugin_dailycs2_news"
NEWS_FILE = "cs_news.json"
NEWS_FRESH_SECONDS = 6 * 3600  # 超过 6 小时就当旧了，`/资讯` 会自动重抓

# 实测可用的 CS 资讯源（名字, RSS 地址）
NEWS_SOURCES: tuple[tuple[str, str], ...] = (
    ("Esports Insider", "https://esportsinsider.com/feed"),
    ("Esports.net", "https://www.esports.net/feed/"),
)
# RSS 都不给东西时的兜底搜索词
NEWS_FALLBACK_QUERIES = (
    "CS2 Major 赛事",
    "Counter-Strike 2 更新",
    "CS2 战队 比赛",
)
# 判断一条新闻是不是跟 CS 有关：强信号词（游戏/赛事/地图）命中即算；
# 弱信号词（战队、选手、社区黑话）要凑够两个才算 —— 这样可以滤掉同站混发的 LoL 新闻。
CS_STRONG = (
    "cs2", "csgo", "cs:go", "counter-strike", "counter strike", "hltv",
    "反恐精英", "valve", "awp", "mirage", "inferno", "dust2", "nuke",
    "ancient", "overpass", "major", "iem", "blast", "pgl", "esl", "bounty",
)
CS_WEAK = (
    "niko", "falcons", "navi", "vitality", "spirit", "faze", "heroic",
    "m0nesy", "zonic", "karrigan", "kyousuke", "teses", "s1mple", "zywoo",
    "donk", "astralis", "mouz", "fnatic", "virtus", "aurora", "3dmax",
    "g2", "liquid", "complexity", "nip",
)
# 明显不是 CS 的（同站会混发 LoL/Dota 之类）
CS_NEGATIVE = (
    "league of legends", "dota", "valorant", "overwatch", "rocket league",
    "lck", "lpl", "lec", "lta", "hanwha", "kanavi", "doran", "faker",
    "worlds 2026", "riot games", "mobile legends", "pubg", "razork", "lospa",
)


def _is_cs_related(title: str, summary: str = "") -> bool:
    t = (title or "").lower()
    if any(bad in t for bad in CS_NEGATIVE):
        return False
    if any(word in t for word in CS_STRONG):
        return True
    both = t + " " + (summary or "").lower()
    weak = sum(1 for word in CS_WEAK if word in both)
    return weak >= 2


@dataclass
class Hit:
    title: str
    link: str
    snippet: str


@dataclass
class NewsItem:
    title: str
    link: str
    source: str
    summary: str = ""
    published: float = 0.0
    extra: dict = field(default_factory=dict)


def _fetch(url: str, timeout: int, headers: dict | None = None) -> bytes:
    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _strip_tags(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def search_bing_rss(query: str, limit: int = MAX_RESULTS) -> list[Hit]:
    url = (
        "https://www.bing.com/search?format=rss&mkt=zh-CN&q="
        + urllib.parse.quote(query)
    )
    body = _fetch(url, SEARCH_TIMEOUT).decode("utf-8", "ignore")
    root = ET.fromstring(body)
    hits: list[Hit] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = _strip_tags(item.findtext("description") or "")
        if not title or not link:
            continue
        hits.append(Hit(title=title, link=link, snippet=desc[:180]))
        if len(hits) >= limit:
            break
    return hits


def fetch_page_text(url: str, max_chars: int = 1500) -> str:
    body = _fetch(url, PAGE_TIMEOUT).decode("utf-8", "ignore")
    text = _strip_tags(body)
    return text[:max_chars]


# ----------------------------------------------------------------------
# CS 资讯同步
# ----------------------------------------------------------------------
def _parse_pubdate(text: str) -> float:
    text = (text or "").strip()
    if not text:
        return 0.0
    try:
        return parsedate_to_datetime(text).timestamp()
    except Exception:  # noqa: BLE001
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[: len(fmt) + 6], fmt).timestamp()
        except Exception:  # noqa: BLE001
            continue
    return 0.0


def _read_rss(source_name: str, url: str) -> list[NewsItem]:
    items: list[NewsItem] = []
    raw = _fetch(url, SEARCH_TIMEOUT, {"Accept": "application/rss+xml,application/xml,text/xml,*/*"})
    root = ET.fromstring(raw.decode("utf-8", "ignore"))
    for node in root.iter():
        if node.tag.split("}")[-1] not in ("item", "entry"):
            continue
        title = ""
        link = ""
        summary = ""
        published = 0.0
        for child in node:
            tag = child.tag.split("}")[-1]
            text = (child.text or "").strip()
            if tag == "title":
                title = _strip_tags(text)
            elif tag == "link":
                link = text or (child.get("href") or "").strip()
            elif tag in ("description", "summary", "content"):
                summary = _strip_tags(text)[:200]
            elif tag in ("pubDate", "published", "updated"):
                published = _parse_pubdate(text)
        if not title or not link:
            continue
        items.append(
            NewsItem(
                title=title,
                link=link,
                source=source_name,
                summary=summary,
                published=published,
            )
        )
    return items


def _news_from_bing(query: str) -> list[NewsItem]:
    out: list[NewsItem] = []
    for hit in search_bing_rss(query, limit=8):
        if not _is_cs_related(hit.title, hit.snippet):
            continue
        out.append(
            NewsItem(
                title=hit.title,
                link=hit.link,
                source="Bing",
                summary=hit.snippet[:200],
            )
        )
    return out


def fetch_cs_news(
    limit: int = 10, conf: dict | None = None, target_date: date | None = None,
) -> tuple[list[NewsItem], dict]:
    """抓一批 CS 资讯：优先 B站 UP「每日CS2」当天视频的文案总结，失败再用 RSS/Bing 兜底。

    target_date 指定时只查那一天的每日CS2视频，不回退 RSS。
    """
    conf = conf or {}
    meta: dict = {
        "source": "", "today": False, "videos": [], "error": "",
        "date": target_date.isoformat() if target_date else "",
    }

    if conf.get("dailycs2_enabled", True) and collect_dailycs2_news is not None:
        try:
            res = collect_dailycs2_news(
                {
                    "dailycs2_mid": conf.get("dailycs2_mid") or "494669258",
                    "dailycs2_max_videos": conf.get("dailycs2_max_videos") or 1,
                    "dailycs2_fallback_hours": conf.get("dailycs2_fallback_hours", 30),
                    "news_items": limit,
                    "summary_api_base": conf.get("summary_api_base") or "",
                    "summary_model": conf.get("summary_model") or "",
                    "summary_api_key": conf.get("summary_api_key") or "",
                    "ffmpeg_path": conf.get("ffmpeg_path") or "",
                    "ocr_ps_path": conf.get("ocr_ps_path") or "",
                    "bili_cookie": conf.get("bili_cookie") or "",
                    "work_dir": os.path.join(_plugin_data_dir(), "work"),
                },
                target_date,
            )
            meta["source"] = "每日CS2"
            meta["today"] = bool(res.get("today"))
            meta["videos"] = res.get("videos") or []
            meta["error"] = res.get("error") or ""
            news = res.get("items") or []
            if news:
                return [
                    NewsItem(
                        title=str(it.get("title") or ""),
                        link=str(it.get("link") or ""),
                        source=str(it.get("source") or "每日CS2"),
                        summary=str(it.get("summary") or ""),
                        published=float(it.get("published") or 0),
                    )
                    for it in news
                ][:limit], meta
            if target_date is not None:
                return [], meta
            logger.info(f"[dailycs2_news] dailycs2 无产出（{meta.get('error') or 'empty'}），回退 RSS")
        except Exception as exc:  # noqa: BLE001
            meta["error"] = str(exc)
            logger.warning(f"[dailycs2_news] dailycs2 failed: {exc}，回退 RSS")

    if target_date is not None:
        return [], meta

    pool: list[NewsItem] = []
    errors: list[str] = []
    for name, url in NEWS_SOURCES:
        try:
            pool.extend(_read_rss(name, url))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
            logger.warning(f"[dailycs2_news] news source {name} failed: {exc}")

    cs_items = [it for it in pool if _is_cs_related(it.title, it.summary)]
    if len(cs_items) < 3:
        for query in NEWS_FALLBACK_QUERIES:
            try:
                cs_items.extend(_news_from_bing(query))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"bing:{query}: {exc}")
                logger.warning(f"[dailycs2_news] news fallback {query} failed: {exc}")

    seen: set[str] = set()
    uniq: list[NewsItem] = []
    for it in sorted(cs_items, key=lambda x: x.published or 0, reverse=True):
        key = re.sub(r"\W+", "", it.title.lower())[:60] or it.link
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
        if len(uniq) >= limit:
            break
    if errors:
        logger.info(f"[dailycs2_news] news sync errors: {errors[:3]}")
    meta["source"] = meta["source"] or "rss"
    return uniq, meta


def _plugin_data_dir() -> str:
    base = ""
    if get_astrbot_plugin_data_path is not None:
        try:
            base = str(get_astrbot_plugin_data_path())
        except Exception:  # noqa: BLE001
            base = ""
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".astrbot", "data", "plugin_data")
    path = os.path.join(base, PLUGIN_NAME)
    os.makedirs(path, exist_ok=True)
    return path


class NikoWeb(Star):
    """联网查资料（免 API key）+ 每天自动同步 CS 资讯。"""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self._cache: dict[str, tuple[float, list[Hit]]] = {}
        self._calls: list[float] = []
        self._sync_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        hour, minute = self._sync_time()
        logger.info(
            f"[dailycs2_news] config: sync={hour:02d}:{minute:02d} "
            f"push_targets={self._push_targets() or 'none'}"
        )
        try:
            self._task = asyncio.create_task(self._daily_loop())
        except RuntimeError:  # 还没有事件循环
            self._task = None

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def _rate_ok(self) -> bool:
        now = time.time()
        self._calls = [t for t in self._calls if now - t < 60]
        if len(self._calls) >= RATE_LIMIT_PER_MIN:
            return False
        self._calls.append(now)
        return True

    def _cache_get(self, key: str) -> list[Hit] | None:
        hit = self._cache.get(key)
        if not hit:
            return None
        ts, hits = hit
        if time.time() - ts > CACHE_TTL:
            self._cache.pop(key, None)
            return None
        return hits

    def _cache_put(self, key: str, hits: list[Hit]) -> None:
        if len(self._cache) > 200:
            self._cache.clear()
        self._cache[key] = (time.time(), hits)

    @staticmethod
    def _render(query: str, hits: list[Hit]) -> str:
        if not hits:
            return f"……“{query}”在网上什么都没搜到。别看我，是网不给面子。"
        lines = [f"「{query}」搜到 {len(hits)} 条："]
        for i, h in enumerate(hits, 1):
            snippet = h.snippet.strip()
            lines.append(f"{i}. {h.title}")
            if snippet:
                lines.append(f"   {snippet}")
            lines.append(f"   {h.link}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 资讯存储
    # ------------------------------------------------------------------
    def _news_path(self) -> str:
        return os.path.join(_plugin_data_dir(), NEWS_FILE)

    def _history_path(self, date_str: str) -> str:
        folder = os.path.join(_plugin_data_dir(), "news_history")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, f"{date_str}.json")

    def _load_news_file(self, path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dailycs2_news] read news cache failed: {exc}")
        return {}

    def _load_news(self) -> dict:
        return self._load_news_file(self._news_path())

    def _save_news(
        self, items: list[NewsItem], meta: dict | None = None, path: str | None = None,
    ) -> dict:
        meta = meta or {}
        payload = {
            "updated_at": time.time(),
            "updated_text": datetime.now().strftime("%m-%d %H:%M"),
            "source": meta.get("source") or "",
            "date": meta.get("date") or "",
            "today": bool(meta.get("today")),
            "videos": meta.get("videos") or [],
            "error": meta.get("error") or "",
            "items": [
                {
                    "title": it.title,
                    "link": it.link,
                    "source": it.source,
                    "summary": it.summary,
                    "published": it.published,
                    "published_text": (
                        datetime.fromtimestamp(it.published).strftime("%m-%d")
                        if it.published
                        else ""
                    ),
                }
                for it in items
            ],
        }
        try:
            with open(path or self._news_path(), "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dailycs2_news] write news cache failed: {exc}")
        return payload

    async def _sync_news(self, limit: int = 10, target_date: date | None = None) -> dict:
        async with self._sync_lock:
            try:
                items, meta = await asyncio.to_thread(
                    fetch_cs_news, limit, dict(self.config), target_date
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[dailycs2_news] news sync crashed: {exc}")
                return self._load_news()
            logger.info(
                f"[dailycs2_news] news synced: {len(items)} items source={meta.get('source')} "
                f"today={meta.get('today')} date={meta.get('date')} "
                f"videos={meta.get('videos')} err={meta.get('error')}"
            )
            if target_date is not None:
                path = self._history_path(target_date.isoformat())
                if items:
                    return self._save_news(items, meta, path=path)
                return {
                    "updated_at": time.time(),
                    "updated_text": datetime.now().strftime("%m-%d %H:%M"),
                    "source": meta.get("source") or "",
                    "date": target_date.isoformat(),
                    "today": False,
                    "videos": meta.get("videos") or [],
                    "error": meta.get("error") or "",
                    "items": [],
                }
            return self._save_news(items, meta) if items else self._load_news()

    @staticmethod
    def _render_news(payload: dict) -> str:
        items = payload.get("items") or []
        if not items:
            err = str(payload.get("error") or "").strip()
            if err:
                return f"没找到：{err}。可以换一天试试，比如 `/资讯 昨天`。"
            return "CS 资讯箱还是空的。等下一次同步，或者 `/资讯 刷新` 让我现在去翻。"
        if payload.get("date"):
            head = f"CS 资讯 · {payload['date']}"
        else:
            head = f"CS 资讯 · 更新于 {payload.get('updated_text') or '未知'}"
        if payload.get("source"):
            head += f" · 来源 {payload['source']}"
        lines = [head]
        for i, it in enumerate(items[:10], 1):
            date = it.get("published_text") or ""
            src = it.get("source") or ""
            tail = " · ".join(x for x in (src, date) if x)
            lines.append(f"{i}. {it.get('title', '')}")
            summary = (it.get("summary") or "").strip()
            if summary:
                lines.append(f"   {summary[:100]}")
            if tail:
                lines.append(f"   [{tail}]")
            lines.append(f"   {it.get('link', '')}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 每天定时同步
    # ------------------------------------------------------------------
    def _sync_time(self) -> tuple[int, int]:
        try:
            hour = int(self.config.get("news_sync_hour", 12))
        except Exception:  # noqa: BLE001
            hour = 12
        try:
            minute = int(self.config.get("news_sync_minute", 0))
        except Exception:  # noqa: BLE001
            minute = 0
        return max(0, min(23, hour)), max(0, min(59, minute))

    async def _daily_loop(self) -> None:
        await asyncio.sleep(5)  # 避开启动瞬间
        # 启动时如果缓存缺失或隔了一天以上，先补一次，免得 /资讯 打开是空的
        try:
            cached = self._load_news()
            updated = float(cached.get("updated_at") or 0)
            if time.time() - updated > 24 * 3600:
                payload = await self._sync_news()
                await self._push_news(payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dailycs2_news] startup news sync failed: {exc}")
        while True:
            hour, minute = self._sync_time()
            now = datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait = (target - now).total_seconds()
            logger.info(
                f"[dailycs2_news] next CS news sync at {target.strftime('%m-%d %H:%M')} "
                f"({wait / 3600:.1f}h later)"
            )
            try:
                await asyncio.sleep(wait)
                payload = await self._sync_news()
                # 每日CS2 一般 12:00~15:00 发片：当天视频还没出就每 30 分钟重试，直到 21 点
                tries = 0
                while (not payload.get("today")) and tries < 10 and datetime.now().hour < 21:
                    await asyncio.sleep(1800)
                    tries += 1
                    payload = await self._sync_news()
                await self._push_news(payload)
                await asyncio.sleep(60)  # 防止同一分钟内重复触发
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[dailycs2_news] daily sync loop error: {exc}")
                await asyncio.sleep(300)

    def _push_targets(self) -> list[str]:
        raw = str(self.config.get("news_push_targets") or "").strip()
        if not raw:
            return []
        return [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]

    def _platform_prefix(self) -> str:
        """Return the real platform id (UMO prefix) from AstrBot config."""
        try:
            for item in self.context.get_config().get("platform") or []:
                if isinstance(item, dict) and item.get("id"):
                    return str(item["id"]).strip()
        except Exception:  # noqa: BLE001
            pass
        return "default"

    async def _push_news(self, payload: dict) -> None:
        """把当天资讯发到配置里的会话（g:群号 / f:QQ号），没配就只落盘。"""
        targets = self._push_targets()
        items = payload.get("items") or []
        if not targets or not items:
            return
        top = items[:6]
        lines = [f"📰 CS 资讯 · {payload.get('updated_text', '')}"]
        for i, it in enumerate(top, 1):
            lines.append(f"{i}. {it.get('title', '')}")
            summary = (it.get("summary") or "").strip()
            if summary:
                lines.append(f"   {summary[:60]}")
            if it.get("link"):
                lines.append(f"   {it['link']}")
        text = "\n".join(lines)
        for target in targets:
            kind, _, ident = target.partition(":")
            if not ident:
                continue
            prefix = self._platform_prefix()
            umo = (
                f"{prefix}:GroupMessage:{ident}"
                if kind.lower() in ("g", "group")
                else f"{prefix}:FriendMessage:{ident}"
            )
            try:
                await self.context.send_message(umo, MessageChain([Plain(text=text)]))
                logger.info(f"[dailycs2_news] news pushed to {umo}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[dailycs2_news] push to {umo} failed: {exc}")

    async def terminate(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    # ------------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------------
    @filter.command("搜", alias={"搜索", "search"})
    async def search(self, event: AstrMessageEvent):
        """联网搜索：/搜 关键词"""
        raw = (event.message_str or "").strip()
        query = re.sub(r"^[／/!#！]?\s*(搜|搜索|search)\s*", "", raw, flags=re.I).strip()
        event.stop_event()
        if not query:
            yield event.plain_result("搜什么？你就不能把话说完吗。")
            return
        if not self._rate_ok():
            yield event.plain_result("搜太勤了，让我喘口气。一分钟后再来。")
            return

        cached = self._cache_get(query)
        if cached is not None:
            yield event.plain_result(self._render(query, cached))
            return

        try:
            hits = await asyncio.to_thread(search_bing_rss, query)
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError) as exc:
            logger.warning(f"[dailycs2_news] search failed: {exc}")
            yield event.plain_result("没连上。网线又抽风了，等会儿再试。")
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dailycs2_news] search crashed: {exc}")
            yield event.plain_result("搜出错了……不是我技术不行，是网的问题。")
            return

        self._cache_put(query, hits)
        yield event.plain_result(self._render(query, hits))

    @filter.command("网页", alias={"读网页"})
    async def page(self, event: AstrMessageEvent):
        """抓取网页正文：/网页 https://..."""
        raw = (event.message_str or "").strip()
        url = re.sub(r"^[／/!#！]?\s*(网页|读网页)\s*", "", raw, flags=re.I).strip()
        event.stop_event()
        if not url:
            yield event.plain_result("网址呢？")
            return
        if not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        if not self._rate_ok():
            yield event.plain_result("读太勤了，等一下。")
            return
        try:
            text = await asyncio.to_thread(fetch_page_text, url)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dailycs2_news] page failed: {exc}")
            yield event.plain_result("这个页面打不开，换一个。")
            return
        if not text:
            yield event.plain_result("页面是空的，没什么好读的。")
            return
        yield event.plain_result(f"{text}\n\n（{url}）")

    @filter.command("资讯", alias={"咨询", "cs资讯", "cs咨询", "新闻"})
    async def news(self, event: AstrMessageEvent):
        """CS 资讯：/资讯、/资讯 昨天、/资讯 2026-12-25、/资讯 刷新、/资讯 推送、/资讯 目标"""
        raw = (event.message_str or "").strip()
        arg = re.sub(
            r"^[／/!#！]?\s*(资讯|咨询|cs资讯|cs咨询|新闻)\s*", "", raw, flags=re.I
        ).strip()
        event.stop_event()
        if arg in ("目标", "target", "targets"):
            targets = self._push_targets()
            hour, minute = self._sync_time()
            tip = "、".join(targets) if targets else "（没配，只在 12:00 抓下来存着）"
            yield event.plain_result(
                f"每天 {hour:02d}:{minute:02d} 抓一次。推送目标：{tip}"
            )
            return

        force = arg in ("刷新", "更新", "refresh", "r") or "刷新" in arg
        target_day = None
        if parse_date_arg is not None:
            for token in arg.split():
                parsed = parse_date_arg(token)
                if parsed is not None:
                    target_day = parsed
                    break
        if target_day is not None:
            today = datetime.now().date()
            if target_day > today:
                yield event.plain_result("那天还没到呢。")
                return
            path = self._history_path(target_day.isoformat())
            payload = self._load_news_file(path)
            need_refresh = force or not payload.get("items")
            if not need_refresh and target_day == today:
                updated = float(payload.get("updated_at") or 0)
                if time.time() - updated > NEWS_FRESH_SECONDS:
                    need_refresh = True
            if need_refresh:
                if not self._rate_ok():
                    yield event.plain_result("刚翻过一轮，等一分钟。")
                    return
                payload = await self._sync_news(
                    limit=int(self.config.get("news_items", 10)),
                    target_date=target_day,
                )
            yield event.plain_result(self._render_news(payload))
            return

        payload = self._load_news()
        want_push = arg in ("推送", "push", "发群")
        need_refresh = force or want_push
        if not payload.get("items"):
            need_refresh = True
        if not need_refresh:
            updated = float(payload.get("updated_at") or 0)
            if time.time() - updated > NEWS_FRESH_SECONDS:
                need_refresh = True
        if need_refresh:
            if not self._rate_ok():
                yield event.plain_result("刚翻过一轮，等一分钟。")
                return
            payload = await self._sync_news(limit=int(self.config.get("news_items", 10)))
        if want_push:
            targets = self._push_targets()
            if not targets:
                yield event.plain_result("推送目标还没配。/资讯 目标 看当前设置。")
                return
            await self._push_news(payload)
            yield event.plain_result("推了。" + "目标：" + "、".join(targets))
            return
        yield event.plain_result(self._render_news(payload))
