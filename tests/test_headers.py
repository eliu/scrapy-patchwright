import asyncio
import warnings

from scrapy import Request
from scrapy.exceptions import ScrapyDeprecationWarning

from scrapy_patchwright.headers import use_scrapy_headers


class _PlaywrightRequest:
    def __init__(self, *, navigation: bool, headers: dict[str, str]) -> None:
        self.url = "https://example.com/page"
        self._navigation = navigation
        self._headers = headers

    def is_navigation_request(self) -> bool:
        return self._navigation

    async def all_headers(self) -> dict[str, str]:
        return dict(self._headers)


def _use_scrapy_headers(*, navigation: bool, request: Request, payload: dict) -> dict:
    playwright_request = _PlaywrightRequest(navigation=navigation, headers=payload)
    return asyncio.run(
        use_scrapy_headers(
            browser_type_name="chromium",
            playwright_request=playwright_request,
            scrapy_request_data={"headers": request.headers},
        )
    )


def test_navigation_headers_use_scrapy_values_without_deprecation_warning():
    request = Request(
        "https://example.com/page",
        headers={"User-Agent": "scrapy-ua", "X-Test": ["one", "two"]},
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ScrapyDeprecationWarning)
        result = _use_scrapy_headers(
            navigation=True,
            request=request,
            payload={
                "user-agent": "browser-ua",
                "referer": "https://referer.example/",
                "x-extra": "ignored",
            },
        )

    assert result == {
        "user-agent": "scrapy-ua",
        "x-test": "one,two",
        "referer": "https://referer.example/",
    }
    assert not caught


def test_subresource_headers_only_override_user_agent():
    request = Request("https://example.com/page", headers={"User-Agent": "scrapy-ua"})
    result = _use_scrapy_headers(
        navigation=False,
        request=request,
        payload={"user-agent": "browser-ua", "x-extra": "kept"},
    )

    assert result == {"user-agent": "scrapy-ua", "x-extra": "kept"}
