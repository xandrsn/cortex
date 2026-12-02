"""Desk widgets brought over from Sidecar: news (RSS/Atom), GitHub, quick links and scripts.

Everything is read from config.yaml (news_feeds, links, scripts) and the GitHub token from .env
(GITHUB_TOKEN). Links and scripts are only ever run by their position in that list: the panel never
sends a path or a command of its own.
"""

import asyncio
import email.utils
import html
import logging
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import settings

log = logging.getLogger("hub.desk")

DEFAULT_FEEDS = [
    {"title": "OpenAI", "url": "https://openai.com/news/rss.xml"},
    {"title": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml"},
    {"title": "Hugging Face", "url": "https://huggingface.co/blog/feed.xml"},
    {"title": "Simon Willison", "url": "https://simonwillison.net/atom/everything/"},
    {"title": "Hacker News", "url": "https://hnrss.org/newest?points=100"},
]
MAX_FEED_BYTES = 2_000_000
NEWS_TTL = 15 * 60
GITHUB_TTL = 2 * 60
SCRIPT_KINDS = {".ps1": "powershell", ".py": "python", ".bat": "cmd", ".cmd": "cmd"}
SCRIPT_TIMEOUT = 300
OUTPUT_TAIL = 4000
UA = {"User-Agent": "Cortex-Hub/1.0"}


# ---------- news ----------
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _date(text: str | None) -> float:
    if not text:
        return 0.0
    text = text.strip()
    try:
        return email.utils.parsedate_to_datetime(text).timestamp()   # RSS: RFC 822
    except (TypeError, ValueError):
        pass
    try:
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))   # Atom: ISO 8601
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0.0


def _clean(text: str | None, limit: int = 220) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[: limit - 1] + "…" if len(text) > limit else text


def parse_feed(xml: bytes, source: str) -> list[dict]:
    """RSS 2.0 or Atom → [{title, url, source, ts, summary}]. Items without a title or an http(s) link are dropped."""
    root = ET.fromstring(xml)   # stdlib expat: no external entities; size capped by the caller
    items = []
    for node in root.iter():
        kind = _local(node.tag)
        if kind not in ("item", "entry"):
            continue
        fields = {_local(c.tag): c for c in node}
        title = _clean(fields["title"].text if "title" in fields else "", 200)
        link = ""
        if kind == "item":
            link = (fields["link"].text or "").strip() if "link" in fields else ""
        else:
            for c in node:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "")
                    break
        when = next((fields[k].text for k in ("pubDate", "published", "updated", "date") if k in fields), None)
        summary = next((fields[k].text for k in ("description", "summary", "content") if k in fields), "")
        if title and urlparse(link).scheme in ("http", "https"):
            items.append({"title": title, "url": link, "source": source, "ts": _date(when), "summary": _clean(summary)})
    return items


_news = {"at": 0.0, "items": [], "errors": []}


async def news(force: bool = False) -> dict:
    if not force and time.time() - _news["at"] < NEWS_TTL:
        return _news
    feeds = settings.all().get("news_feeds") or DEFAULT_FEEDS
    feeds = [f for f in feeds if isinstance(f, dict) and urlparse(str(f.get("url", ""))).scheme == "https"]

    async def one(client, feed):
        try:
            async with client.stream("GET", feed["url"]) as r:
                r.raise_for_status()
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_FEED_BYTES:
                        raise ValueError("feed too large")
            return parse_feed(body, feed.get("title") or urlparse(feed["url"]).hostname), None
        except Exception as e:   # one broken feed must not hide the others
            log.info("News: %s failed: %s", feed["url"], e)
            return [], feed.get("title") or feed["url"]

    async with httpx.AsyncClient(timeout=12, follow_redirects=True, headers=UA) as client:
        results = await asyncio.gather(*(one(client, f) for f in feeds))
    seen, items = set(), []
    for found, _ in results:
        for it in found:
            key = it["url"].split("#")[0].rstrip("/")
            if key not in seen:
                seen.add(key)
                items.append(it)
    items.sort(key=lambda i: i["ts"], reverse=True)
    _news.update(at=time.time(), items=items[:60], errors=[e for _, e in results if e])
    return _news


# ---------- GitHub ----------
_github = {"at": 0.0, "data": None}


def github_token() -> str:
    return os.environ.get("GITHUB_TOKEN", "").strip()


async def github(force: bool = False) -> dict:
    token = github_token()
    if not token:
        return {"connected": False}
    if not force and _github["data"] and time.time() - _github["at"] < GITHUB_TTL:
        return _github["data"]
    headers = {**UA, "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}

    def pr(i: dict) -> dict:
        repo = i.get("repository_url", "").split("/repos/")[-1]
        return {"title": i.get("title", ""), "url": i.get("html_url", ""), "repo": repo, "number": i.get("number"),
                "updated": i.get("updated_at", ""), "draft": bool(i.get("draft"))}

    try:
        async with httpx.AsyncClient(base_url="https://api.github.com", timeout=12, headers=headers) as c:
            q = "is:open is:pr archived:false"
            review, mine, notes = await asyncio.gather(
                c.get("/search/issues", params={"q": f"{q} review-requested:@me", "per_page": 20}),
                c.get("/search/issues", params={"q": f"{q} author:@me", "per_page": 20}),
                c.get("/notifications", params={"per_page": 30}),
            )
        for r in (review, mine, notes):
            if r.status_code == 401:
                return {"connected": False, "error": "The GitHub token was refused"}
            r.raise_for_status()
        data = {
            "connected": True,
            "review": [pr(i) for i in review.json().get("items", [])],
            "mine": [pr(i) for i in mine.json().get("items", [])],
            "notifications": [{"title": n["subject"]["title"], "repo": n["repository"]["full_name"],
                               "kind": n["subject"]["type"], "reason": n.get("reason", ""), "updated": n.get("updated_at", ""),
                               "url": f"https://github.com/{n['repository']['full_name']}"} for n in notes.json()],
        }
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.info("GitHub: %s", e)
        return {**(_github["data"] or {"connected": True}), "error": "GitHub could not be reached"}
    _github.update(at=time.time(), data=data)
    return data


# ---------- quick links ----------
def links() -> list[dict]:
    return [{"label": str(l.get("label", ""))[:60], "target": str(l.get("target", ""))[:2048]}
            for l in settings.all().get("links") or [] if isinstance(l, dict)]


def link_kind(target: str) -> str | None:
    """url (https/http) or folder (an existing local folder); anything else is refused."""
    if urlparse(target).scheme in ("http", "https"):
        return "url"
    p = Path(target)
    if re.match(r"^[A-Za-z]:[\\/]", target) and p.is_dir():   # a drive path, never UNC or a device
        return "folder"
    return None


def open_link(i: int) -> str | None:
    items = links()
    if not 0 <= i < len(items):
        return "Link not found"
    target = items[i]["target"]
    kind = link_kind(target)
    if kind is None:
        return "That link is not a web address or an existing folder"
    os.startfile(target)   # the default browser for a URL, Explorer for a folder
    return None


# ---------- scripts ----------
_runs: dict[int, dict] = {}   # position → {state: running|ok|failed, code, output, at}


def scripts() -> list[dict]:
    out = []
    for i, s in enumerate(settings.all().get("scripts") or []):
        if not isinstance(s, dict):
            continue
        path = str(s.get("path", ""))
        out.append({"i": i, "name": str(s.get("name") or Path(path).stem)[:40], "path": path,
                    "kind": SCRIPT_KINDS.get(Path(path).suffix.lower()), "run": _runs.get(i)})
    return out


def script_command(path: str, args: list[str]) -> list[str]:
    kind = SCRIPT_KINDS.get(Path(path).suffix.lower())
    if kind == "powershell":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path, *args]
    if kind == "python":
        py = "python" if getattr(sys, "frozen", False) else sys.executable
        return [py, path, *args]
    if kind == "cmd":
        if any(re.search(r'[&|<>^"%]', a) for a in args):   # cmd.exe gives these a meaning even inside quotes
            raise ValueError("cmd scripts cannot take arguments with & | < > ^ \" or %")
        return ["cmd", "/c", path, *args]
    raise ValueError("Only .ps1, .py, .bat and .cmd scripts can run")


async def run_script(i: int) -> dict:
    conf = (settings.all().get("scripts") or [])
    if not 0 <= i < len(conf) or not isinstance(conf[i], dict):
        return {"ok": False, "error": "Script not found"}
    if (_runs.get(i) or {}).get("state") == "running":
        return {"ok": False, "error": "It is already running"}
    path = str(conf[i].get("path", ""))
    args = [str(a)[:500] for a in (conf[i].get("args") or [])][:20]
    if not re.match(r"^[A-Za-z]:[\\/]", path) or not Path(path).is_file():
        return {"ok": False, "error": "The script file does not exist (it needs a full path like C:\\…)"}
    try:
        cmd = script_command(path, args)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    _runs[i] = {"state": "running", "at": time.time(), "output": "", "code": None}
    asyncio.get_running_loop().create_task(_run(i, cmd, Path(path).parent))
    return {"ok": True}


async def _run(i: int, cmd: list[str], cwd: Path):
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                    stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), SCRIPT_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            out, _ = await proc.communicate()
            out = (out or b"") + f"\n[stopped after {SCRIPT_TIMEOUT} s]".encode()
        text = out.decode("utf-8", "replace")[-OUTPUT_TAIL:]
        _runs[i] = {"state": "ok" if proc.returncode == 0 else "failed", "code": proc.returncode, "output": text, "at": time.time()}
    except OSError as e:
        _runs[i] = {"state": "failed", "code": None, "output": str(e), "at": time.time()}
    log.info("Script %d finished: %s", i, _runs[i]["state"])
