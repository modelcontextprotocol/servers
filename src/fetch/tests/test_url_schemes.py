"""Only http and https URLs are fetched, and any other is named as such (#6052).

The tool and the prompt used to accept any URL scheme. Nothing but http and
https was ever read, since httpx has no transport for the rest, but the answer
was misleading: a robots.txt "connection issue" from the tool, or httpx's
exception repr with `--ignore-robots-txt` and from the prompt. These tests pin,
at the protocol level, that such a URL is refused before any request, that a
redirect to one is refused by naming it, and that no http or https URL that
used to work is refused with it (a long one included, which pydantic's HttpUrl
would refuse).
"""

import httpx
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult, GetPromptResult, TextContent

from .harness import FakeWeb
from .test_eras import ERAS, plain
from .test_eras import connect as connect_era

PAGE = "https://example.com/page"
ROBOTS = "https://example.com/robots.txt"
REASON = "URL scheme should be 'http' or 'https'"
NON_HTTP = [
    "file:///tmp/example.txt",
    "ftp://example.com/file",
    "FTP://example.com/file",
    "mailto:someone@example.com",
]
IGNORE_ROBOTS = [
    pytest.param(False, id="robots"),
    pytest.param(True, id="ignore-robots"),
]


def text(result: CallToolResult | GetPromptResult) -> str:
    content = (
        result.content[0]
        if isinstance(result, CallToolResult)
        else result.messages[0].content
    )
    assert isinstance(content, TextContent)
    return content.text


def redirect(location: str) -> httpx.Response:
    return httpx.Response(302, headers={"location": location})


@pytest.mark.parametrize("ignore_robots_txt", IGNORE_ROBOTS)
@pytest.mark.parametrize("url", NON_HTTP)
@pytest.mark.parametrize(("mode", "negotiated"), ERAS)
async def test_tool_refuses_a_non_http_url_before_any_request(
    web: FakeWeb, mode: str, negotiated: str, url: str, ignore_robots_txt: bool
) -> None:
    async with connect_era(mode, ignore_robots_txt=ignore_robots_txt) as client:
        assert client.session.protocol_version == negotiated
        result = await client.call_tool("fetch", {"url": url})
    assert result.is_error
    assert REASON in text(result)
    assert "robots.txt" not in text(result)
    assert web.requests == []
    assert web.lookups == []


@pytest.mark.parametrize("ignore_robots_txt", IGNORE_ROBOTS)
@pytest.mark.parametrize("url", NON_HTTP)
@pytest.mark.parametrize(("mode", "negotiated"), ERAS)
async def test_prompt_refuses_a_non_http_url_as_invalid_params(
    web: FakeWeb, mode: str, negotiated: str, url: str, ignore_robots_txt: bool
) -> None:
    async with connect_era(mode, ignore_robots_txt=ignore_robots_txt) as client:
        assert client.session.protocol_version == negotiated
        with pytest.raises(MCPError) as excinfo:
            await client.get_prompt("fetch", {"url": url})
    assert excinfo.value.error.code == INVALID_PARAMS
    assert excinfo.value.error.message == f"Invalid URL {url!r}: {REASON}"
    assert web.requests == []
    assert web.lookups == []


@pytest.mark.parametrize(
    ("url", "requested"),
    [
        pytest.param("HTTP://Example.com/A", "http://example.com/A", id="uppercase"),
        pytest.param("HTTPS://example.com/A", "https://example.com/A", id="https"),
        pytest.param(
            "https://example.com/" + "a" * 3000,
            "https://example.com/" + "a" * 3000,
            id="over-2083-characters",
        ),
    ],
)
async def test_http_urls_are_still_fetched(
    web: FakeWeb, url: str, requested: str
) -> None:
    web.add(requested, plain("hello"))
    async with connect_era("legacy", ignore_robots_txt=True) as client:
        result = await client.call_tool("fetch", {"url": url})
        prompt = await client.get_prompt("fetch", {"url": url})
    assert not result.is_error
    assert text(result).endswith("hello")
    assert text(prompt).endswith("hello")
    assert web.urls() == [requested, requested]


async def test_the_advertised_url_schema_is_unchanged(web: FakeWeb) -> None:
    async with connect_era("legacy") as client:
        tools = (await client.list_tools()).tools
    assert tools[0].input_schema["properties"]["url"] == {
        "description": "URL to fetch",
        "format": "uri",
        "minLength": 1,
        "type": "string",
    }


@pytest.mark.parametrize(
    "location", ["file:///etc/x", "ftp://example.com/x", "mailto:a@b", "data:,hi"]
)
async def test_a_redirect_to_a_non_http_url_is_refused_by_name(
    web: FakeWeb, location: str
) -> None:
    web.add(PAGE, redirect(location))
    async with connect_era("legacy") as client:
        result = await client.call_tool("fetch", {"url": PAGE})
        prompt = await client.get_prompt("fetch", {"url": PAGE})
    refusal = (
        f"Refused to follow the redirect from {PAGE} to {location}: "
        "only http and https URLs can be fetched"
    )
    assert result.is_error
    assert text(result) == f"Error executing tool fetch: {refusal}"
    assert text(prompt) == refusal
    assert web.urls() == [ROBOTS, PAGE, PAGE]


async def test_a_robots_txt_redirect_to_a_non_http_url_is_refused_by_name(
    web: FakeWeb,
) -> None:
    web.add(ROBOTS, redirect("ftp://example.com/robots.txt"))
    async with connect_era("legacy") as client:
        result = await client.call_tool("fetch", {"url": PAGE})
    assert result.is_error
    assert (
        f"Refused to follow the redirect from {ROBOTS} to ftp://example.com/robots.txt"
        in text(result)
    )
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize("location", ["/next", "HTTPS://example.com/next"])
async def test_an_http_redirect_is_still_followed(web: FakeWeb, location: str) -> None:
    web.add(PAGE, redirect(location))
    web.add("https://example.com/next", plain("hello"))
    async with connect_era("legacy", ignore_robots_txt=True) as client:
        result = await client.call_tool("fetch", {"url": PAGE})
    assert not result.is_error
    assert text(result).endswith("hello")


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("http:next", id="http-without-host"),
        pytest.param("https://example.com:port/", id="unparsable"),
    ],
)
async def test_an_invalid_redirect_target_is_a_failed_fetch(
    web: FakeWeb, location: str
) -> None:
    # httpx.InvalidURL is not an HTTPError, so it used to escape the prompt,
    # which the SDK answers with JSON-RPC code 0.
    web.add(PAGE, redirect(location))
    async with connect_era("legacy", ignore_robots_txt=True) as client:
        result = await client.call_tool("fetch", {"url": PAGE})
        prompt = await client.get_prompt("fetch", {"url": PAGE})
    assert result.is_error
    assert f"Failed to fetch {PAGE}: " in text(result)
    assert text(prompt).startswith(f"Failed to fetch {PAGE}: ")


async def test_an_invalid_robots_txt_redirect_is_a_failed_check(web: FakeWeb) -> None:
    web.add(ROBOTS, redirect("http:next"))
    async with connect_era("legacy") as client:
        result = await client.call_tool("fetch", {"url": PAGE})
    assert result.is_error
    assert f"Failed to fetch robots.txt {ROBOTS}" in text(result)
    assert web.urls() == [ROBOTS]


async def test_a_url_too_long_for_httpx_is_a_failed_fetch(web: FakeWeb) -> None:
    url = "https://example.com/" + "a" * 70_000
    async with connect_era("legacy") as client:
        prompt = await client.get_prompt("fetch", {"url": url})
    assert "InvalidURL('URL too long')" in text(prompt)
    assert web.requests == []
