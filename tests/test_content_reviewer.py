from __future__ import annotations

import asyncio
import functools
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from content_reviewer import (
    AsyncCrawler,
    ReviewStore,
    create_app,
    discover_links,
    extract_page_blocks,
    normalize_url,
    origin_of,
    parse_sitemap_locs,
    same_origin,
)


class DummyOllama:
    model = "dummy"

    async def suggest(self, item, excerpt):
        return f"Improved: {excerpt or item.text}"


def test_parse_sitemap_locs() -> None:
    xml = """<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>http://localhost:8000/</loc></url>
      <url><loc>http://localhost:8000/about</loc></url>
    </urlset>"""
    locs, is_index = parse_sitemap_locs(xml)
    assert is_index is False
    assert locs == ["http://localhost:8000/", "http://localhost:8000/about"]


def test_url_normalization_and_same_origin() -> None:
    url = normalize_url("/about#team", "http://LOCALHOST:3000/root")
    assert url == "http://localhost:3000/about"
    assert same_origin(url, origin_of("http://localhost:3000/"))
    assert not same_origin("http://localhost:3001/about", origin_of("http://localhost:3000/"))


def test_discover_links_stays_same_origin_and_skips_assets() -> None:
    html = """
    <a href="/about">About</a>
    <a href="/file.pdf">PDF</a>
    <a href="https://example.com/offsite">Offsite</a>
    """
    links = discover_links(html, "http://localhost:3000/", origin_of("http://localhost:3000/"))
    assert links == ["http://localhost:3000/about"]


def test_extract_page_blocks_removes_boilerplate() -> None:
    html = """
    <html><head><title>Home</title></head><body>
      <header><p>Repeated menu text should disappear</p></header>
      <main>
        <h1>Homepage</h1>
        <p>This is the main paragraph reviewers should see.</p>
        <footer><p>Nested footer should disappear too.</p></footer>
      </main>
    </body></html>
    """
    title, blocks = extract_page_blocks(html, "http://localhost/")
    assert title == "Home"
    assert [block["text"] for block in blocks] == [
        "Homepage",
        "This is the main paragraph reviewers should see.",
    ]


def test_non_html_page_records_once(tmp_path: Path) -> None:
    async def run():
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "application/json"}, json={"ok": True})

        crawler = AsyncCrawler(
            out_dir=tmp_path,
            max_pages=5,
            concurrency=1,
            timeout=5,
            render="off",
            include_boilerplate=False,
        )
        crawler.origin = origin_of("http://example.test/")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await crawler.process_url(client, "http://example.test/data")
        return crawler

    crawler = asyncio.run(run())
    assert len(crawler.pages) == 1
    assert crawler.pages[0].error == "Non-HTML response"
    assert crawler.items == []


def test_store_update_and_export(tmp_path: Path) -> None:
    crawl = {
        "source": "http://localhost/",
        "items": [
            {
                "id": "abc",
                "url": "http://localhost/",
                "page_title": "Home",
                "text": "Original paragraph text for review.",
                "dom_hint": "main > p",
            }
        ],
        "pages": [],
    }
    (tmp_path / "crawl.json").write_text(json.dumps(crawl), encoding="utf-8")
    store = ReviewStore(tmp_path, "http://localhost/")
    store.load()
    updated = store.update_item(
        "abc",
        {
            "affected_excerpt": "Original paragraph",
            "suggestion": "Replacement paragraph",
            "notes": "Tighten wording",
        },
    )
    assert updated["status"] == "edited"
    paths = store.export()
    assert Path(paths["markdown"]).read_text(encoding="utf-8").count("Replacement paragraph") == 1
    exported = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert exported["suggestions"][0]["affected_excerpt"] == "Original paragraph"


def test_api_update_ai_and_export(tmp_path: Path) -> None:
    crawl = {
        "source": "http://localhost/",
        "items": [
            {
                "id": "abc",
                "url": "http://localhost/",
                "page_title": "Home",
                "text": "Original paragraph text for review.",
                "dom_hint": "main > p",
            }
        ],
        "pages": [],
    }
    (tmp_path / "crawl.json").write_text(json.dumps(crawl), encoding="utf-8")
    store = ReviewStore(tmp_path, "http://localhost/")
    store.load()
    client = TestClient(create_app(store, DummyOllama()))

    response = client.get("/api/items")
    assert response.status_code == 200
    assert response.json()["counts"]["all"] == 1

    response = client.post("/api/items/abc/ai-suggest", json={"excerpt": "Original paragraph"})
    assert response.status_code == 200
    assert response.json()["suggestion"] == "Improved: Original paragraph"

    response = client.patch("/api/items/abc", json={"suggestion": "Use better copy"})
    assert response.status_code == 200
    assert response.json()["status"] == "edited"

    response = client.post("/api/export")
    assert response.status_code == 200
    assert Path(response.json()["markdown"]).exists()


def test_async_crawler_against_local_site(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text(
        """
        <html><head><title>Home</title></head><body>
          <nav><a href="/about.html">About</a></nav>
          <main><h1>Home</h1><p>Welcome to the crawler test homepage.</p></main>
        </body></html>
        """,
        encoding="utf-8",
    )
    (site / "about.html").write_text(
        """
        <html><head><title>About</title></head><body>
          <main><h1>About</h1><p>This about page has useful review copy.</p></main>
        </body></html>
        """,
        encoding="utf-8",
    )

    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(site))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        crawler = AsyncCrawler(
            out_dir=tmp_path / "review",
            max_pages=10,
            concurrency=4,
            timeout=5,
            render="off",
            include_boilerplate=False,
        )
        data = asyncio.run(crawler.crawl(f"http://127.0.0.1:{port}/"))
    finally:
        server.shutdown()
        thread.join(timeout=5)

    urls = {page["url"] for page in data["pages"]}
    texts = {item["text"] for item in data["items"]}
    assert f"http://127.0.0.1:{port}/" in urls
    assert f"http://127.0.0.1:{port}/about.html" in urls
    assert "Welcome to the crawler test homepage." in texts
    assert "This about page has useful review copy." in texts
