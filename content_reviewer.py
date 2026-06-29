#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse
from xml.etree import ElementTree as ET

import httpx
from bs4 import BeautifulSoup, Tag
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse


ASSET_EXTENSIONS = {
    ".7z",
    ".avi",
    ".bmp",
    ".css",
    ".csv",
    ".doc",
    ".docx",
    ".eot",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".js",
    ".json",
    ".map",
    ".mov",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".otf",
    ".pdf",
    ".png",
    ".ppt",
    ".pptx",
    ".rar",
    ".rss",
    ".svg",
    ".tar",
    ".ttf",
    ".txt",
    ".wav",
    ".webm",
    ".webp",
    ".woff",
    ".woff2",
    ".xls",
    ".xlsx",
    ".zip",
}

REVIEW_FIELDS = {"status", "affected_excerpt", "suggestion", "notes", "updated_at"}
VALID_STATUSES = {"unreviewed", "edited", "reviewed", "excluded"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def normalize_url(url: str, base: str | None = None) -> str | None:
    joined = urljoin(base, url) if base else url
    defragged, _ = urldefrag(joined.strip())
    parsed = urlparse(defragged)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    port = parsed.port
    netloc = hostname
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    path = parsed.path or "/"
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def origin_of(url: str) -> tuple[str, str, int | None]:
    parsed = urlparse(url)
    port = parsed.port
    if port is None and parsed.scheme == "http":
        port = 80
    if port is None and parsed.scheme == "https":
        port = 443
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


def same_origin(url: str, origin: tuple[str, str, int | None]) -> bool:
    return origin_of(url) == origin


def is_probably_asset(url: str) -> bool:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix
    return suffix in ASSET_EXTENSIONS


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap_locs(xml_text: str) -> tuple[list[str], bool]:
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    is_index = local_name(root.tag) == "sitemapindex"
    locs: list[str] = []
    for node in root.iter():
        if local_name(node.tag) == "loc" and node.text:
            loc = node.text.strip()
            if loc:
                locs.append(loc)
    return locs, is_index


def looks_like_sitemap_url(url: str) -> bool:
    parsed = urlparse(url)
    name = Path(parsed.path.lower()).name
    return name.endswith(".xml") or "sitemap" in name


def response_looks_like_xml(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "").lower()
    prefix = response.text[:200].lstrip().lower()
    return "xml" in content_type or prefix.startswith("<?xml") or "<urlset" in prefix or "<sitemapindex" in prefix


def body_looks_like_html(text: str) -> bool:
    prefix = text[:500].lstrip().lower()
    return prefix.startswith("<!doctype html") or prefix.startswith("<html") or "<body" in prefix or "<main" in prefix


def discover_links(html_text: str, base_url: str, origin: tuple[str, str, int | None]) -> list[str]:
    soup = BeautifulSoup(html_text, "lxml")
    links: list[str] = []
    for anchor in soup.find_all("a", href=True):
        url = normalize_url(str(anchor.get("href")), base_url)
        if not url or is_probably_asset(url) or not same_origin(url, origin):
            continue
        links.append(url)
    return links


def dom_hint_for(node: Tag) -> str:
    parts: list[str] = []
    current: Tag | None = node
    while isinstance(current, Tag) and current.name not in {"[document]", "html"}:
        label = current.name
        node_id = current.get("id")
        classes = current.get("class") or []
        if node_id:
            label += f"#{node_id}"
        elif classes:
            label += "." + ".".join(str(c) for c in classes[:2])
        parts.append(label)
        current = current.parent if isinstance(current.parent, Tag) else None
        if len(parts) >= 4:
            break
    return " > ".join(reversed(parts))


def remove_unwanted_nodes(soup: BeautifulSoup, include_boilerplate: bool) -> None:
    for selector in ["script", "style", "noscript", "svg", "canvas", "template"]:
        for node in soup.select(selector):
            node.decompose()
    if include_boilerplate:
        return
    selectors = [
        "nav",
        "footer",
        "header",
        "aside",
        "form",
        "[role='banner']",
        "[role='navigation']",
        "[role='contentinfo']",
        "[role='complementary']",
        "[role='search']",
        "[aria-hidden='true']",
        ".cookie",
        ".cookies",
        ".newsletter",
        ".site-header",
        ".site-footer",
        ".sidebar",
        "#cookie",
        "#cookies",
    ]
    for selector in selectors:
        for node in soup.select(selector):
            node.decompose()


def find_main_container(soup: BeautifulSoup, include_boilerplate: bool) -> Tag:
    if include_boilerplate:
        return soup.body or soup
    candidates: list[Tag] = []
    for selector in ["main", "article", "[role='main']", "#main", "#content", ".content", ".page-content"]:
        candidates.extend(node for node in soup.select(selector) if isinstance(node, Tag))
    if not candidates:
        return soup.body or soup
    return max(candidates, key=lambda node: len(normalize_space(node.get_text(" "))))


def node_text(node: Tag) -> str:
    return normalize_space(node.get_text(" ", strip=True))


def should_keep_text(tag_name: str, text: str) -> bool:
    if not text:
        return False
    if tag_name and re.fullmatch(r"h[1-6]", tag_name):
        return len(text) >= 4
    return len(text) >= 12 and len(text.split()) >= 3


def extract_page_blocks(html_text: str, url: str, include_boilerplate: bool = False) -> tuple[str, list[dict[str, str]]]:
    soup = BeautifulSoup(html_text, "lxml")
    title = normalize_space(soup.title.get_text(" ", strip=True)) if soup.title else ""
    remove_unwanted_nodes(soup, include_boilerplate)
    container = find_main_container(soup, include_boilerplate)
    block_tags = "h1,h2,h3,h4,h5,h6,p,li,blockquote"
    blocks: list[dict[str, str]] = []
    seen_texts: set[str] = set()
    for node in container.select(block_tags):
        if not isinstance(node, Tag):
            continue
        text = node_text(node)
        if not should_keep_text(node.name, text):
            continue
        if text in seen_texts:
            continue
        seen_texts.add(text)
        blocks.append({"text": text, "dom_hint": dom_hint_for(node)})
    if not blocks:
        fallback = node_text(container)
        if should_keep_text("p", fallback):
            blocks.append({"text": fallback, "dom_hint": dom_hint_for(container)})
    return title, blocks


def item_id(url: str, index: int, text: str) -> str:
    digest = hashlib.sha1(f"{url}\n{index}\n{text}".encode("utf-8")).hexdigest()
    return digest[:16]


@dataclass
class ReviewItem:
    id: str
    url: str
    page_title: str
    text: str
    dom_hint: str
    status: str = "unreviewed"
    affected_excerpt: str = ""
    suggestion: str = ""
    notes: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReviewItem":
        allowed = {field_name for field_name in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in raw.items() if k in allowed})

    def review_patch(self) -> dict[str, Any]:
        return {field_name: getattr(self, field_name) for field_name in REVIEW_FIELDS}


@dataclass
class PageRecord:
    url: str
    status_code: int | None = None
    title: str = ""
    paragraph_count: int = 0
    rendered: bool = False
    error: str = ""


class PageRenderer:
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self._playwright = None
        self._browser = None
        self._context = None
        self.available = True
        self.error = ""

    async def start(self) -> bool:
        if self._context:
            return True
        try:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._context = await self._browser.new_context()
            return True
        except Exception as exc:  # pragma: no cover - depends on local browser install
            self.available = False
            self.error = str(exc)
            await self.close()
            return False

    async def html(self, url: str) -> str | None:
        if not await self.start():
            return None
        page = await self._context.new_page()
        try:
            await page.goto(url, wait_until="networkidle", timeout=int(self.timeout * 1000))
            return await page.content()
        finally:
            await page.close()

    async def close(self) -> None:
        if self._context:
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        self._context = None
        self._browser = None
        self._playwright = None


def needs_render(html_text: str, blocks: list[dict[str, str]]) -> bool:
    text_len = sum(len(block["text"]) for block in blocks)
    lower = html_text.lower()
    script_count = lower.count("<script")
    app_marker = any(marker in lower for marker in ['id="root"', "id='root'", 'id="app"', "id='app'", "__next"])
    return (script_count >= 2 and (len(blocks) < 2 or text_len < 220)) or (app_marker and not blocks)


def drop_repeated_boilerplate(items: list[ReviewItem], page_count: int) -> list[ReviewItem]:
    if page_count < 3:
        return items
    pages_by_text: dict[str, set[str]] = {}
    for item in items:
        pages_by_text.setdefault(item.text, set()).add(item.url)
    noisy = {
        text
        for text, pages in pages_by_text.items()
        if len(pages) >= 3 and len(pages) / max(page_count, 1) >= 0.5 and len(text) < 300
    }
    return [item for item in items if item.text not in noisy]


class AsyncCrawler:
    def __init__(
        self,
        out_dir: Path,
        max_pages: int,
        concurrency: int,
        timeout: float,
        render: str,
        include_boilerplate: bool,
    ) -> None:
        self.out_dir = out_dir
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.timeout = timeout
        self.render = render
        self.include_boilerplate = include_boilerplate
        self.pages: list[PageRecord] = []
        self.items: list[ReviewItem] = []
        self.seen: set[str] = set()
        self.origin: tuple[str, str, int | None] | None = None
        self.discover = True
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.renderer = PageRenderer(timeout)

    async def resolve_sitemap_url(
        self,
        client: httpx.AsyncClient,
        url: str,
        visited: set[str] | None = None,
    ) -> list[str]:
        visited = visited or set()
        if url in visited or len(visited) > 50:
            return []
        visited.add(url)
        response = await client.get(url)
        response.raise_for_status()
        locs, is_index = parse_sitemap_locs(response.text)
        if not is_index:
            return locs
        output: list[str] = []
        for loc in locs:
            normalized = normalize_url(loc, url)
            if normalized:
                output.extend(await self.resolve_sitemap_url(client, normalized, visited))
        return output

    async def resolve_source(self, source: str, client: httpx.AsyncClient) -> tuple[list[str], tuple[str, str, int | None], bool]:
        path = Path(source).expanduser()
        if path.exists():
            xml_text = path.read_text(encoding="utf-8")
            locs, _ = parse_sitemap_locs(xml_text)
            urls = [url for loc in locs if (url := normalize_url(loc))]
            if not urls:
                raise ValueError(f"No URLs found in sitemap file: {source}")
            origin = origin_of(urls[0])
            return [url for url in urls if same_origin(url, origin) and not is_probably_asset(url)], origin, False

        source_url = normalize_url(source)
        if not source_url:
            raise ValueError(f"Source must be a URL or sitemap file: {source}")

        response = await client.get(source_url)
        response.raise_for_status()
        if looks_like_sitemap_url(source_url) or response_looks_like_xml(response):
            locs = await self.resolve_sitemap_url(client, source_url)
            urls = [url for loc in locs if (url := normalize_url(loc, source_url))]
            if not urls:
                raise ValueError(f"No URLs found in sitemap: {source_url}")
            origin = origin_of(source_url)
            return [url for url in urls if same_origin(url, origin) and not is_probably_asset(url)], origin, False

        return [source_url], origin_of(source_url), True

    async def enqueue(self, url: str) -> None:
        if not self.origin or not same_origin(url, self.origin) or is_probably_asset(url):
            return
        async with self.lock:
            if url in self.seen or len(self.seen) >= self.max_pages:
                return
            self.seen.add(url)
            await self.queue.put(url)

    async def fetch_html(self, client: httpx.AsyncClient, url: str) -> tuple[int | None, str, str]:
        response = await client.get(url)
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code >= 400:
            return response.status_code, "", f"HTTP {response.status_code}"
        if "html" not in content_type and not body_looks_like_html(response.text):
            return response.status_code, "", "Non-HTML response"
        return response.status_code, response.text, ""

    async def process_url(self, client: httpx.AsyncClient, url: str) -> None:
        page_record = PageRecord(url=url)
        try:
            status_code, html_text, error = await self.fetch_html(client, url)
            page_record.status_code = status_code
            if error:
                page_record.error = error
                return

            title, blocks = extract_page_blocks(html_text, url, self.include_boilerplate)
            rendered = False
            if self.render == "on" or (self.render == "auto" and needs_render(html_text, blocks)):
                rendered_html = await self.renderer.html(url)
                if rendered_html:
                    rendered = True
                    html_text = rendered_html
                    title, blocks = extract_page_blocks(html_text, url, self.include_boilerplate)

            page_record.title = title
            page_record.rendered = rendered
            page_record.paragraph_count = len(blocks)
            for index, block in enumerate(blocks):
                self.items.append(
                    ReviewItem(
                        id=item_id(url, index, block["text"]),
                        url=url,
                        page_title=title,
                        text=block["text"],
                        dom_hint=block["dom_hint"],
                    )
                )
            if self.discover:
                for link in discover_links(html_text, url, self.origin):
                    await self.enqueue(link)
        except Exception as exc:
            page_record.error = str(exc)
        finally:
            self.pages.append(page_record)
            self.save_progress(final=False)

    async def worker(self, client: httpx.AsyncClient) -> None:
        while True:
            url = await self.queue.get()
            try:
                await self.process_url(client, url)
            finally:
                self.queue.task_done()

    def crawl_payload(self) -> dict[str, Any]:
        return {
            "source_crawled_at": utc_now(),
            "pages": [asdict(page) for page in self.pages],
            "items": [asdict(item) for item in self.items],
        }

    def save_progress(self, final: bool) -> None:
        payload = self.crawl_payload()
        payload["complete"] = final
        atomic_write_json(self.out_dir / "crawl.json", payload)

    async def crawl(self, source: str) -> dict[str, Any]:
        limits = httpx.Limits(max_connections=max(self.concurrency * 2, 20), max_keepalive_connections=self.concurrency)
        async with httpx.AsyncClient(follow_redirects=True, timeout=self.timeout, limits=limits) as client:
            seeds, self.origin, self.discover = await self.resolve_source(source, client)
            for seed in seeds[: self.max_pages]:
                await self.enqueue(seed)
            workers = [asyncio.create_task(self.worker(client)) for _ in range(max(1, self.concurrency))]
            await self.queue.join()
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        await self.renderer.close()
        if not self.include_boilerplate:
            self.items = drop_repeated_boilerplate(self.items, len(self.pages))
        self.save_progress(final=True)
        payload = self.crawl_payload()
        payload["complete"] = True
        return payload


class ReviewStore:
    def __init__(self, out_dir: Path, source: str = "") -> None:
        self.out_dir = out_dir
        self.source = source
        self.crawl_path = out_dir / "crawl.json"
        self.reviews_path = out_dir / "reviews.json"
        self.lock = threading.RLock()
        self.crawl_data: dict[str, Any] = {}
        self.items: list[ReviewItem] = []
        self.item_by_id: dict[str, ReviewItem] = {}

    def save_crawl(self, data: dict[str, Any]) -> None:
        data = dict(data)
        data.setdefault("source", self.source)
        atomic_write_json(self.crawl_path, data)

    def load(self) -> None:
        if not self.crawl_path.exists():
            raise FileNotFoundError(f"Missing crawl file: {self.crawl_path}")
        self.crawl_data = json.loads(self.crawl_path.read_text(encoding="utf-8"))
        review_data: dict[str, Any] = {}
        if self.reviews_path.exists():
            review_data = json.loads(self.reviews_path.read_text(encoding="utf-8")).get("items", {})

        items: list[ReviewItem] = []
        for raw in self.crawl_data.get("items", []):
            item = ReviewItem.from_dict(raw)
            patch = review_data.get(item.id, {})
            for field_name in REVIEW_FIELDS:
                if field_name in patch:
                    setattr(item, field_name, patch[field_name])
            if item.status not in VALID_STATUSES:
                item.status = "unreviewed"
            items.append(item)
        self.items = items
        self.item_by_id = {item.id: item for item in self.items}

    def save_reviews(self) -> None:
        payload = {
            "source": self.source or self.crawl_data.get("source", ""),
            "updated_at": utc_now(),
            "items": {item.id: item.review_patch() for item in self.items},
        }
        atomic_write_json(self.reviews_path, payload)

    def list_items(self, status: str = "all", q: str = "") -> list[dict[str, Any]]:
        q_norm = q.strip().lower()
        with self.lock:
            output = []
            for item in self.items:
                if status != "all" and item.status != status:
                    continue
                if q_norm and q_norm not in f"{item.text} {item.url} {item.page_title} {item.suggestion} {item.notes}".lower():
                    continue
                output.append(asdict(item))
            return output

    def counts(self) -> dict[str, int]:
        with self.lock:
            counts = {status: 0 for status in sorted(VALID_STATUSES)}
            for item in self.items:
                counts[item.status] = counts.get(item.status, 0) + 1
            counts["all"] = len(self.items)
            return counts

    def update_item(self, item_id_value: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            item = self.item_by_id.get(item_id_value)
            if not item:
                raise KeyError(item_id_value)
            for field_name in ["status", "affected_excerpt", "suggestion", "notes"]:
                if field_name not in payload:
                    continue
                value = payload[field_name]
                if field_name == "status":
                    if value not in VALID_STATUSES:
                        raise ValueError(f"Invalid status: {value}")
                    item.status = value
                else:
                    setattr(item, field_name, str(value or ""))
            if item.suggestion.strip() and item.status == "unreviewed":
                item.status = "edited"
            item.updated_at = utc_now()
            self.save_reviews()
            return asdict(item)

    def suggestions(self) -> list[ReviewItem]:
        with self.lock:
            return [item for item in self.items if item.suggestion.strip() and item.status != "excluded"]

    def export(self) -> dict[str, str]:
        suggestions = self.suggestions()
        generated_at = utc_now()
        markdown_path = self.out_dir / "review.md"
        json_path = self.out_dir / "review.json"
        lines = [
            "# Content Review Export",
            "",
            f"Generated: {generated_at}",
            f"Suggestions: {len(suggestions)}",
            "",
        ]
        for index, item in enumerate(suggestions, start=1):
            affected = item.affected_excerpt.strip() or item.text
            lines.extend(
                [
                    f"## {index}. {item.page_title or item.url}",
                    "",
                    f"URL: {item.url}",
                    "",
                    "Affected text:",
                    quote_markdown(affected),
                    "",
                    "Original paragraph:",
                    quote_markdown(item.text),
                    "",
                    "Suggested edit:",
                    item.suggestion.strip(),
                    "",
                ]
            )
            if item.notes.strip():
                lines.extend(["Notes:", item.notes.strip(), ""])
        markdown_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        json_payload = {
            "generated_at": generated_at,
            "source": self.source or self.crawl_data.get("source", ""),
            "suggestions": [
                {
                    "id": item.id,
                    "url": item.url,
                    "page_title": item.page_title,
                    "dom_hint": item.dom_hint,
                    "status": item.status,
                    "affected_excerpt": item.affected_excerpt.strip() or item.text,
                    "original_text": item.text,
                    "suggestion": item.suggestion.strip(),
                    "notes": item.notes.strip(),
                    "updated_at": item.updated_at,
                }
                for item in suggestions
            ],
        }
        atomic_write_json(json_path, json_payload)
        return {"markdown": str(markdown_path), "json": str(json_path)}


def quote_markdown(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


class OllamaClient:
    def __init__(self, base_url: str, model: str | None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model

    async def resolve_model(self) -> str:
        if self.model:
            return self.model
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(f"{self.base_url}/api/tags")
                response.raise_for_status()
                models = response.json().get("models", [])
        except Exception as exc:
            raise RuntimeError("Ollama is not reachable") from exc
        if not models:
            raise RuntimeError("No Ollama models are installed")
        self.model = models[0].get("name")
        if not self.model:
            raise RuntimeError("No usable Ollama model name was returned")
        return self.model

    async def suggest(self, item: ReviewItem, excerpt: str) -> str:
        model = await self.resolve_model()
        target = excerpt.strip() or item.text
        prompt = (
            "You are editing website copy. Return only a polished suggested replacement for the selected text. "
            "Keep meaning intact, improve clarity, and do not explain your reasoning.\n\n"
            f"Page URL: {item.url}\n"
            f"Page title: {item.page_title}\n"
            f"Full paragraph: {item.text}\n\n"
            f"Selected text to improve: {target}\n"
        )
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                f"{self.base_url}/api/generate",
                json={"model": model, "prompt": prompt, "stream": False},
            )
            response.raise_for_status()
            return str(response.json().get("response", "")).strip()


def create_app(store: ReviewStore, ollama: OllamaClient) -> FastAPI:
    app = FastAPI(title="Content Reviewer")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(UI_HTML)

    @app.get("/api/items")
    def api_items(status: str = Query("all"), q: str = Query("")) -> dict[str, Any]:
        if status != "all" and status not in VALID_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid status")
        items = store.list_items(status=status, q=q)
        return {"items": items, "counts": store.counts()}

    @app.patch("/api/items/{item_id_value}")
    def api_update_item(item_id_value: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return store.update_item(item_id_value, payload)
        except KeyError:
            raise HTTPException(status_code=404, detail="Item not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/items/{item_id_value}/ai-suggest")
    async def api_ai_suggest(item_id_value: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        item = store.item_by_id.get(item_id_value)
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        try:
            suggestion = await ollama.suggest(item, str(payload.get("excerpt", "")))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"suggestion": suggestion, "model": ollama.model}

    @app.post("/api/export")
    def api_export() -> JSONResponse:
        return JSONResponse(store.export())

    return app


UI_HTML = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Content Reviewer</title>
  <style>
    :root {
      --bg: #f6f7f4;
      --panel: #ffffff;
      --ink: #17211b;
      --muted: #637067;
      --line: #dce2dc;
      --accent: #0d7a5f;
      --accent-ink: #ffffff;
      --warn: #9f4b1e;
      --danger: #a23838;
      --focus: #b7e2d4;
      color-scheme: light;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      min-width: 320px;
    }
    button, input, textarea, select {
      font: inherit;
    }
    button {
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--ink);
      border-radius: 6px;
      padding: 8px 10px;
      cursor: pointer;
      min-height: 36px;
    }
    button:hover, button:focus-visible {
      border-color: var(--accent);
      outline: 2px solid transparent;
    }
    button.primary {
      background: var(--accent);
      color: var(--accent-ink);
      border-color: var(--accent);
    }
    button.danger {
      color: var(--danger);
    }
    .app {
      display: grid;
      grid-template-columns: minmax(260px, 360px) minmax(0, 1fr) minmax(280px, 390px);
      min-height: 100vh;
    }
    .sidebar, .inspector {
      background: var(--panel);
      border-color: var(--line);
      min-height: 100vh;
    }
    .sidebar {
      border-right: 1px solid var(--line);
      display: grid;
      grid-template-rows: auto auto 1fr;
      min-width: 0;
    }
    .inspector {
      border-left: 1px solid var(--line);
      display: grid;
      grid-template-rows: auto 1fr auto;
      min-width: 0;
    }
    .topbar {
      padding: 16px;
      border-bottom: 1px solid var(--line);
      display: grid;
      gap: 10px;
    }
    .brand {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
    }
    .brand h1 {
      font-size: 18px;
      line-height: 1.2;
      margin: 0;
      letter-spacing: 0;
    }
    .counts {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      color: var(--muted);
      font-size: 12px;
    }
    .filters {
      display: grid;
      gap: 8px;
      padding: 12px 16px;
      border-bottom: 1px solid var(--line);
    }
    .filter-row {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .search {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 6px;
      min-height: 36px;
      padding: 8px 10px;
      background: #fff;
    }
    .list {
      overflow: auto;
      min-height: 0;
    }
    .item {
      display: grid;
      gap: 5px;
      padding: 12px 16px;
      border-bottom: 1px solid var(--line);
      cursor: pointer;
    }
    .item:hover, .item.active {
      background: #eef5ef;
    }
    .item-title {
      font-weight: 700;
      font-size: 13px;
      line-height: 1.25;
      overflow-wrap: anywhere;
    }
    .item-text {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .status {
      width: max-content;
      max-width: 100%;
      border-radius: 999px;
      border: 1px solid var(--line);
      padding: 2px 7px;
      font-size: 11px;
      color: var(--muted);
    }
    .status.edited { color: var(--accent); border-color: var(--focus); }
    .status.excluded { color: var(--danger); }
    .workspace {
      min-width: 0;
      display: grid;
      grid-template-rows: auto 1fr;
    }
    .workspace-header {
      padding: 18px 24px;
      border-bottom: 1px solid var(--line);
      background: rgba(246, 247, 244, 0.92);
      position: sticky;
      top: 0;
      z-index: 2;
    }
    .workspace-header h2 {
      margin: 0 0 7px;
      font-size: 20px;
      line-height: 1.25;
      letter-spacing: 0;
      overflow-wrap: anywhere;
    }
    .url {
      color: var(--muted);
      font-size: 13px;
      overflow-wrap: anywhere;
    }
    .reading {
      padding: 30px min(6vw, 72px);
      overflow: auto;
    }
    .paragraph {
      max-width: 860px;
      font-size: 22px;
      line-height: 1.6;
      letter-spacing: 0;
      background: transparent;
      white-space: pre-wrap;
    }
    .dom {
      margin-top: 24px;
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .inspector-header {
      padding: 16px;
      border-bottom: 1px solid var(--line);
      display: grid;
      gap: 10px;
    }
    .button-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }
    .inspector-body {
      padding: 16px;
      display: grid;
      gap: 14px;
      align-content: start;
      overflow: auto;
      min-height: 0;
    }
    label {
      display: grid;
      gap: 6px;
      font-size: 12px;
      font-weight: 700;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0;
    }
    textarea {
      width: 100%;
      resize: vertical;
      min-height: 80px;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 10px;
      line-height: 1.45;
      color: var(--ink);
      background: #fff;
    }
    textarea:focus, .search:focus {
      outline: 3px solid var(--focus);
      border-color: var(--accent);
    }
    #suggestion { min-height: 170px; }
    #notes { min-height: 90px; }
    .inspector-footer {
      border-top: 1px solid var(--line);
      padding: 12px 16px;
      display: grid;
      gap: 8px;
      color: var(--muted);
      font-size: 12px;
    }
    .shortcuts {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    kbd {
      border: 1px solid var(--line);
      background: #f9faf8;
      border-radius: 4px;
      padding: 1px 5px;
      color: var(--ink);
      font-size: 11px;
    }
    .toast {
      min-height: 18px;
      color: var(--accent);
    }
    .empty {
      padding: 32px;
      color: var(--muted);
    }
    @media (max-width: 1020px) {
      .app {
        grid-template-columns: 290px minmax(0, 1fr);
      }
      .inspector {
        grid-column: 1 / -1;
        border-left: 0;
        border-top: 1px solid var(--line);
        min-height: auto;
      }
      .paragraph { font-size: 19px; }
    }
    @media (max-width: 720px) {
      .app {
        display: block;
      }
      .sidebar, .inspector {
        min-height: auto;
        border-right: 0;
      }
      .list {
        max-height: 260px;
      }
      .reading {
        padding: 22px 18px;
      }
      .paragraph {
        font-size: 18px;
      }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside class="sidebar">
      <div class="topbar">
        <div class="brand">
          <h1>Content Reviewer</h1>
          <button id="exportBtn" title="Export Markdown and JSON">Export</button>
        </div>
        <div class="counts" id="counts"></div>
      </div>
      <div class="filters">
        <input class="search" id="search" placeholder="Search text, URL, notes" autocomplete="off">
        <div class="filter-row">
          <select id="statusFilter" class="search" aria-label="Status filter">
            <option value="all">All</option>
            <option value="unreviewed">Unreviewed</option>
            <option value="edited">Edited</option>
            <option value="reviewed">Reviewed</option>
            <option value="excluded">Excluded</option>
          </select>
        </div>
      </div>
      <div class="list" id="list"></div>
    </aside>

    <main class="workspace">
      <div class="workspace-header">
        <h2 id="title">No item selected</h2>
        <div class="url" id="url"></div>
      </div>
      <div class="reading">
        <article class="paragraph" id="paragraph"></article>
        <div class="dom" id="domHint"></div>
      </div>
    </main>

    <aside class="inspector">
      <div class="inspector-header">
        <div class="button-grid">
          <button id="reviewedBtn">Reviewed</button>
          <button id="excludeBtn" class="danger">Exclude</button>
          <button id="aiBtn">AI draft</button>
          <button id="saveBtn" class="primary">Save</button>
        </div>
      </div>
      <div class="inspector-body">
        <label>Affected text
          <textarea id="affected" placeholder="Select text in the paragraph, or type the affected excerpt"></textarea>
        </label>
        <label>Suggested edit
          <textarea id="suggestion" placeholder="Write your replacement or note the proposed change"></textarea>
        </label>
        <label>Notes
          <textarea id="notes" placeholder="Optional reviewer notes"></textarea>
        </label>
      </div>
      <div class="inspector-footer">
        <div class="toast" id="toast"></div>
        <div class="shortcuts">
          <kbd>j</kbd><span>next</span>
          <kbd>k</kbd><span>previous</span>
          <kbd>/</kbd><span>search</span>
          <kbd>e</kbd><span>edit</span>
          <kbd>g</kbd><span>AI</span>
          <kbd>r</kbd><span>reviewed</span>
          <kbd>x</kbd><span>exclude</span>
          <kbd>s</kbd><span>save</span>
        </div>
      </div>
    </aside>
  </div>

  <script>
    const state = {
      items: [],
      activeIndex: 0,
      activeId: null,
      selectedText: "",
      saveTimer: null,
      dirty: false
    };

    const els = {
      list: document.getElementById("list"),
      counts: document.getElementById("counts"),
      search: document.getElementById("search"),
      statusFilter: document.getElementById("statusFilter"),
      title: document.getElementById("title"),
      url: document.getElementById("url"),
      paragraph: document.getElementById("paragraph"),
      domHint: document.getElementById("domHint"),
      affected: document.getElementById("affected"),
      suggestion: document.getElementById("suggestion"),
      notes: document.getElementById("notes"),
      toast: document.getElementById("toast"),
      reviewedBtn: document.getElementById("reviewedBtn"),
      excludeBtn: document.getElementById("excludeBtn"),
      aiBtn: document.getElementById("aiBtn"),
      saveBtn: document.getElementById("saveBtn"),
      exportBtn: document.getElementById("exportBtn")
    };

    function toast(message, isError = false) {
      els.toast.textContent = message;
      els.toast.style.color = isError ? "var(--danger)" : "var(--accent)";
      window.clearTimeout(toast._timer);
      toast._timer = window.setTimeout(() => { els.toast.textContent = ""; }, 4200);
    }

    function activeItem() {
      return state.items[state.activeIndex] || null;
    }

    function isTypingTarget(target) {
      return ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
    }

    async function loadItems(keepId = state.activeId) {
      const params = new URLSearchParams({
        status: els.statusFilter.value,
        q: els.search.value.trim()
      });
      const response = await fetch(`/api/items?${params.toString()}`);
      const data = await response.json();
      state.items = data.items || [];
      renderCounts(data.counts || {});
      let index = state.items.findIndex(item => item.id === keepId);
      if (index < 0) index = Math.min(state.activeIndex, Math.max(state.items.length - 1, 0));
      state.activeIndex = index;
      renderList();
      renderActive();
    }

    function renderCounts(counts) {
      const order = ["all", "unreviewed", "edited", "reviewed", "excluded"];
      els.counts.innerHTML = order.map(name => `<span>${name}: ${counts[name] || 0}</span>`).join("");
    }

    function renderList() {
      if (!state.items.length) {
        els.list.innerHTML = `<div class="empty">No review items match the current filter.</div>`;
        return;
      }
      els.list.innerHTML = state.items.map((item, index) => {
        const title = escapeHtml(item.page_title || item.url);
        const text = escapeHtml(item.text);
        const status = escapeHtml(item.status);
        return `<div class="item ${index === state.activeIndex ? "active" : ""}" data-index="${index}">
          <div class="item-title">${title}</div>
          <div class="item-text">${text}</div>
          <div class="status ${status}">${status}</div>
        </div>`;
      }).join("");
      els.list.querySelectorAll(".item").forEach(node => {
        node.addEventListener("click", () => {
          state.activeIndex = Number(node.dataset.index);
          renderActive();
          renderList();
        });
      });
    }

    function renderActive() {
      const item = activeItem();
      state.selectedText = "";
      if (!item) {
        state.activeId = null;
        els.title.textContent = "No item selected";
        els.url.textContent = "";
        els.paragraph.textContent = "";
        els.domHint.textContent = "";
        els.affected.value = "";
        els.suggestion.value = "";
        els.notes.value = "";
        return;
      }
      state.activeId = item.id;
      els.title.textContent = item.page_title || item.url;
      els.url.textContent = item.url;
      els.paragraph.textContent = item.text;
      els.domHint.textContent = item.dom_hint || "";
      els.affected.value = item.affected_excerpt || "";
      els.suggestion.value = item.suggestion || "";
      els.notes.value = item.notes || "";
      document.querySelector(".item.active")?.scrollIntoView({block: "nearest"});
    }

    function escapeHtml(value) {
      return String(value || "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
    }

    async function save(status = null, advance = false) {
      const item = activeItem();
      if (!item) return;
      const payload = {
        affected_excerpt: els.affected.value,
        suggestion: els.suggestion.value,
        notes: els.notes.value
      };
      if (status) payload.status = status;
      const response = await fetch(`/api/items/${item.id}`, {
        method: "PATCH",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
      });
      if (!response.ok) {
        toast(await response.text(), true);
        return;
      }
      const updated = await response.json();
      state.items[state.activeIndex] = updated;
      state.activeId = updated.id;
      state.dirty = false;
      toast("Saved");
      await loadItems(updated.id);
      if (advance) move(1);
    }

    function queueSave() {
      state.dirty = true;
      window.clearTimeout(state.saveTimer);
      state.saveTimer = window.setTimeout(() => save(), 700);
    }

    function move(delta) {
      if (!state.items.length) return;
      state.activeIndex = Math.max(0, Math.min(state.items.length - 1, state.activeIndex + delta));
      renderActive();
      renderList();
    }

    function captureSelection() {
      const selection = window.getSelection();
      if (!selection || selection.isCollapsed) return;
      const range = selection.getRangeAt(0);
      if (!els.paragraph.contains(range.commonAncestorContainer)) return;
      const value = selection.toString().trim();
      if (value) {
        state.selectedText = value;
        els.affected.value = value;
        queueSave();
      }
    }

    async function askAi() {
      const item = activeItem();
      if (!item) return;
      toast("Asking Ollama...");
      const response = await fetch(`/api/items/${item.id}/ai-suggest`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({excerpt: els.affected.value || state.selectedText || item.text})
      });
      if (!response.ok) {
        const detail = await response.json().catch(() => ({}));
        toast(detail.detail || "AI draft failed", true);
        return;
      }
      const data = await response.json();
      els.suggestion.value = data.suggestion || "";
      queueSave();
      toast(data.model ? `Drafted with ${data.model}` : "Drafted");
      els.suggestion.focus();
    }

    async function exportReview() {
      const response = await fetch("/api/export", {method: "POST"});
      if (!response.ok) {
        toast("Export failed", true);
        return;
      }
      const data = await response.json();
      toast(`Exported ${data.markdown}`);
    }

    els.search.addEventListener("input", () => loadItems());
    els.statusFilter.addEventListener("change", () => loadItems());
    els.affected.addEventListener("input", queueSave);
    els.suggestion.addEventListener("input", queueSave);
    els.notes.addEventListener("input", queueSave);
    els.paragraph.addEventListener("mouseup", captureSelection);
    els.paragraph.addEventListener("keyup", captureSelection);
    els.reviewedBtn.addEventListener("click", () => save("reviewed"));
    els.excludeBtn.addEventListener("click", () => save("excluded", true));
    els.aiBtn.addEventListener("click", askAi);
    els.saveBtn.addEventListener("click", () => save());
    els.exportBtn.addEventListener("click", exportReview);

    document.addEventListener("keydown", event => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        event.preventDefault();
        save(null, true);
        return;
      }
      if (isTypingTarget(event.target)) {
        if (event.key === "Escape") event.target.blur();
        return;
      }
      if (event.key === "j") { event.preventDefault(); move(1); }
      if (event.key === "k") { event.preventDefault(); move(-1); }
      if (event.key === "/") { event.preventDefault(); els.search.focus(); }
      if (event.key === "e") { event.preventDefault(); if (state.selectedText) els.affected.value = state.selectedText; els.suggestion.focus(); }
      if (event.key === "g") { event.preventDefault(); askAi(); }
      if (event.key === "r") { event.preventDefault(); save("reviewed", true); }
      if (event.key === "x") { event.preventDefault(); save("excluded", true); }
      if (event.key === "s") { event.preventDefault(); save(); }
    });

    loadItems();
  </script>
</body>
</html>
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Crawl a local site and review extracted content in a fast browser UI.")
    parser.add_argument("source", help="Website root URL, sitemap URL, or local sitemap XML file.")
    parser.add_argument("--out", default="reviews/site-review", help="Output directory for crawl/review/export files.")
    parser.add_argument("--render", choices=["auto", "off", "on"], default="auto", help="Use Playwright rendering never, always, or only for likely JS-empty pages.")
    parser.add_argument("--concurrency", type=int, default=20, help="Concurrent HTTP fetches.")
    parser.add_argument("--max-pages", type=int, default=300, help="Maximum pages to crawl.")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP and browser timeout in seconds.")
    parser.add_argument("--include-boilerplate", action="store_true", help="Include nav/footer/sidebar and repeated layout text.")
    parser.add_argument("--port", type=int, default=8765, help="Local review UI port.")
    parser.add_argument("--resume", action="store_true", help="Reuse an existing crawl.json from the output directory.")
    parser.add_argument("--open", action="store_true", help="Open the review UI in your default browser.")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="Ollama base URL.")
    parser.add_argument("--ollama-model", default=None, help="Ollama model name. If omitted, the first local model is used.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    store = ReviewStore(out_dir=out_dir, source=args.source)
    if args.resume and store.crawl_path.exists():
        print(f"Reusing crawl: {store.crawl_path}")
    else:
        print(f"Crawling {args.source} ...")
        crawler = AsyncCrawler(
            out_dir=out_dir,
            max_pages=max(1, args.max_pages),
            concurrency=max(1, args.concurrency),
            timeout=max(1.0, args.timeout),
            render=args.render,
            include_boilerplate=args.include_boilerplate,
        )
        data = asyncio.run(crawler.crawl(args.source))
        data["source"] = args.source
        store.save_crawl(data)
        print(f"Crawled {len(data.get('pages', []))} pages and extracted {len(data.get('items', []))} review items.")

    store.load()
    if not store.items:
        print("No review items were extracted. Try --include-boilerplate or --render on.", file=sys.stderr)

    app = create_app(store, OllamaClient(args.ollama_url, args.ollama_model))
    url = f"http://127.0.0.1:{args.port}"
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    print(f"Review UI: {url}")
    print(f"Output: {out_dir}")
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
