import json
import os
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
from scrapy import FormRequest, Request, Spider
from scrapy.crawler import CrawlerProcess

from scrapy_patchwright.page import PageMethod


def _should_abort(request) -> bool:
    return "/aborted" in request.url


async def _page_title(page):
    return await page.title()


def _browser_launch_options() -> dict | None:
    executable = os.environ.get("PATCHRIGHT_TEST_EXECUTABLE")
    if executable:
        return {"headless": True, "executable_path": executable}

    candidates = []
    if sys.platform == "win32":
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(env_var)
            if root:
                candidates.append(Path(root) / "Google/Chrome/Application/chrome.exe")
    else:
        for command in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(command)
            if found:
                candidates.append(Path(found))

    for candidate in candidates:
        if candidate.is_file():
            if "chrome" in candidate.name.lower():
                return {"headless": True, "channel": "chrome"}
            return {"headless": True, "executable_path": str(candidate)}
    return None


class _Handler(BaseHTTPRequestHandler):
    def _read_body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _echo(self) -> None:
        payload = {
            "path": urlparse(self.path).path,
            "method": self.command,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": self._read_body().decode("utf-8", "replace"),
        }
        text = json.dumps(payload)
        body = f"<html><body><pre>{text}</pre></body></html>".encode("utf-8")
        self._send(200, body, {"Content-Type": "text/html; charset=utf-8"})

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/redirect":
            self._send(302, b"", {"Location": "/final"})
        elif path == "/final":
            self._send(200, b"<html><title>final</title></html>", {"Content-Type": "text/html"})
        elif path == "/download":
            self._send(
                200,
                b"download-data",
                {
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": 'attachment; filename="sample.bin"',
                },
            )
        elif path == "/page":
            self._send(
                200,
                b"<html><title>page-title</title><div id='ready'>ready</div></html>",
                {"Content-Type": "text/html; charset=utf-8"},
            )
        elif path == "/slow":
            time.sleep(0.2)
            self._send(200, b"<html><title>slow</title></html>", {"Content-Type": "text/html"})
        else:
            self._echo()

    def do_POST(self) -> None:
        self._echo()

    def log_message(self, *args) -> None:
        pass


class _IntegrationSpider(Spider):
    name = "scrapy-patchwright-integration"
    result = None

    custom_settings = {
        "LOG_LEVEL": "ERROR",
        "CONCURRENT_REQUESTS": 4,
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "DOWNLOAD_HANDLERS": {
            "http": "scrapy_patchwright.handler.ScrapyPlaywrightDownloadHandler",
            "https": "scrapy_patchwright.handler.ScrapyPlaywrightDownloadHandler",
        },
        "PLAYWRIGHT_LAUNCH_OPTIONS": _browser_launch_options() or {},
        "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 15000,
        "PLAYWRIGHT_MAX_PAGES_PER_CONTEXT": 2,
        "PLAYWRIGHT_ABORT_REQUEST": _should_abort,
        "ROBOTSTXT_OBEY": False,
        "REMOTE_CONTROL_ENABLED": False,
        "TELNETCONSOLE_ENABLED": False,
        "MEMUSAGE_ENABLED": False,
    }

    def __init__(self, base_url: str, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.base_url = base_url
        self.seen = {}
        self.abort_errors = []

    async def start(self):
        common_meta = {"playwright": True}
        yield Request(
            f"{self.base_url}/echo",
            meta=common_meta,
            headers={"User-Agent": "scrapy-patchwright-test", "X-Custom": "get"},
            cb_kwargs={"case": "get"},
        )
        yield FormRequest(
            f"{self.base_url}/echo",
            formdata={"foo": "bar"},
            headers={"User-Agent": "scrapy-patchwright-test", "X-Custom": "post"},
            meta=common_meta,
            cb_kwargs={"case": "post"},
        )
        yield Request(
            f"{self.base_url}/redirect",
            meta=common_meta,
            cb_kwargs={"case": "redirect"},
        )
        yield Request(
            f"{self.base_url}/download",
            meta=common_meta,
            cb_kwargs={"case": "download"},
        )
        yield Request(
            f"{self.base_url}/page",
            meta={
                **common_meta,
                "playwright_page_methods": [
                    PageMethod("wait_for_selector", "#ready"),
                    PageMethod(_page_title),
                ],
            },
            cb_kwargs={"case": "page"},
        )
        yield Request(
            f"{self.base_url}/echo?ctx=alt",
            meta={**common_meta, "playwright_context": "alt"},
            cb_kwargs={"case": "context"},
        )
        yield Request(
            f"{self.base_url}/aborted",
            meta={**common_meta, "dont_retry": True},
            errback=self.errback,
            cb_kwargs={"case": "aborted"},
        )
        for index in range(4):
            yield Request(
                f"{self.base_url}/slow?i={index}",
                meta=common_meta,
                cb_kwargs={"case": f"slow-{index}"},
            )

    def parse(self, response, case):
        if case in {"get", "post", "context"}:
            self.seen[case] = json.loads(response.css("pre::text").get())
        elif case == "redirect":
            self.seen[case] = {
                "url": response.url,
                "times": response.meta.get("redirect_times"),
                "urls": response.meta.get("redirect_urls"),
            }
        elif case == "download":
            self.seen[case] = {
                "body": response.body,
                "filename": response.meta.get("playwright_suggested_filename"),
                "flags": response.flags,
            }
        elif case == "page":
            self.seen[case] = {
                "title": response.css("title::text").get(),
                "method_result": response.meta["playwright_page_methods"][1].result,
            }
        elif case.startswith("slow-"):
            self.seen[case] = response.css("title::text").get()

    def errback(self, failure):
        self.abort_errors.append(failure.getErrorMessage())

    def closed(self, reason):
        type(self).result = {
            "seen": self.seen,
            "abort_errors": self.abort_errors,
            "reason": reason,
            "stats": self.crawler.stats.get_stats(),
        }


@pytest.fixture()
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_latest_scrapy_and_patchright_end_to_end(local_server):
    launch_options = _browser_launch_options()
    if launch_options is None:
        pytest.skip("Google Chrome or Chromium is required for the browser test")

    _IntegrationSpider.result = None
    process = CrawlerProcess()
    process.crawl(_IntegrationSpider, base_url=local_server)
    process.start()

    result = _IntegrationSpider.result
    assert result is not None
    assert result["reason"] == "finished"
    assert result["stats"]["finish_reason"] == "finished"
    assert result["stats"].get("log_count/ERROR", 0) == 0

    seen = result["seen"]
    assert seen["get"]["method"] == "GET"
    assert seen["get"]["headers"]["user-agent"] == "scrapy-patchwright-test"
    assert seen["get"]["headers"]["x-custom"] == "get"

    assert seen["post"]["method"] == "POST"
    assert "foo=bar" in seen["post"]["body"]
    assert seen["post"]["headers"]["x-custom"] == "post"

    assert seen["redirect"]["url"].endswith("/final")
    assert seen["redirect"]["times"] == 1
    assert seen["redirect"]["urls"] == [f"{local_server}/redirect"]

    assert seen["download"]["body"] == b"download-data"
    assert seen["download"]["filename"] == "sample.bin"
    assert seen["download"]["flags"] == ["playwright"]

    assert seen["page"] == {"title": "page-title", "method_result": "page-title"}
    assert seen["context"]["method"] == "GET"
    assert len(result["abort_errors"]) == 1
    assert "ERR_FAILED" in result["abort_errors"][0]
    assert all(seen[f"slow-{index}"] == "slow" for index in range(4))

    assert result["stats"]["playwright/page_count/max_concurrent"] <= 4
    assert result["stats"]["playwright/request_count/aborted"] == 1
    assert result["stats"]["playwright/context_count"] >= 2
