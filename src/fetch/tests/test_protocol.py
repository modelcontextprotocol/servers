"""Characterization tests that drive ``serve()`` through the MCP protocol.

Every test here runs the real server in-process (see ``harness.connect``) and
talks to it with an SDK ``ClientSession``, so what is asserted is what a client
receives on the wire. Results are compared as wire JSON
(``model_dump(by_alias=True, mode="json")``) where practical, so the
assertions survive an SDK migration that renames Python attributes.

HTTP is served by ``harness.FakeWeb``; nothing here touches the network.

Tests marked "Characterizes" pin current behavior that an open issue asks to
change. They are meant to be updated by the PR that fixes that issue, not
read as an endorsement of the behavior.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import Any
from unittest.mock import patch

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import INVALID_PARAMS, CallToolResult, JSONRPCError, JSONRPCRequest

from mcp_server_fetch.server import (
    DEFAULT_USER_AGENT_AUTONOMOUS,
    DEFAULT_USER_AGENT_MANUAL,
    serve,
)

from .harness import PUBLIC_IP, FakeWeb, connect, raw_request

PAGE = "https://example.com/page"
ROBOTS = "https://example.com/robots.txt"
ALPHABET = "abcdefghijklmnopqrstuvwxyz"
RAW_PREFIX_PLAIN = (
    "Content type text/plain cannot be simplified to markdown, "
    "but here is the raw content:\n"
)

ARTICLE_HTML = """<html><head><title>Test Page</title></head><body>
<article>
<h1>Hello World</h1>
<p>This is a <a href="https://example.com/x">link</a> in a test paragraph
with enough words to count as the main content of the page.</p>
<h2>Sub heading</h2>
<p>More text here.</p>
</article>
</body></html>"""


def wire(model: Any) -> dict[str, Any]:
    # exclude_unset: SDK v2 result models default fields the 2025-11-25 wire
    # does not carry (resultType, ttlMs, cacheScope), so only what the server
    # actually sent is compared.
    return model.model_dump(
        by_alias=True, mode="json", exclude_none=True, exclude_unset=True
    )


def text_of(result: CallToolResult) -> str:
    data = wire(result)
    assert len(data["content"]) == 1
    assert data["content"][0]["type"] == "text"
    return data["content"][0]["text"]


def plain(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, content=body.encode(), headers={"content-type": "text/plain"}
    )


def html(body: str) -> httpx.Response:
    return httpx.Response(
        200, content=body.encode(), headers={"content-type": "text/html"}
    )


async def call(session: ClientSession, arguments: dict[str, Any]) -> CallToolResult:
    return await session.call_tool("fetch", arguments)


# MCPServer prefixes the message of a ToolError the tool raises (#5174).
TOOL_ERROR = "Error executing tool fetch: "
# MCPServer answers prompts/get with the prompt's own description, the same
# for every call, so it no longer names the URL or the failure (#5174).
PROMPT_DESCRIPTION = "Fetch a URL and extract its contents as markdown"


# --------------------------------------------------------------------------
# Initialization
# --------------------------------------------------------------------------


async def test_initialize_advertises_tools_and_prompts(web: FakeWeb) -> None:
    async with connect() as (_, init):
        data = wire(init)
    assert data["serverInfo"]["name"] == "mcp-fetch"
    assert data["capabilities"]["tools"] == {"listChanged": False}
    assert data["capabilities"]["prompts"] == {"listChanged": False}
    # MCPServer always serves resources/list; fetch registers none (#5174).
    assert data["capabilities"]["resources"] == {
        "subscribe": False,
        "listChanged": False,
    }


async def test_resources_list_is_empty(web: FakeWeb) -> None:
    async with connect() as (session, _):
        result = await session.list_resources()
    assert result.resources == []


async def test_server_version_is_the_package_version(web: FakeWeb) -> None:
    # #360: serverInfo.version is this package's version (from pyproject.toml
    # via the installed metadata), not the `mcp` SDK's.
    async with connect() as (_, init):
        data = wire(init)
    assert data["serverInfo"]["version"] == version("mcp-server-fetch")
    assert data["serverInfo"]["version"] != version("mcp")


# --------------------------------------------------------------------------
# tools/list
# --------------------------------------------------------------------------


async def test_list_tools_wire_shape(web: FakeWeb) -> None:
    async with connect() as (session, _):
        result = await session.list_tools()
    tools = wire(result)["tools"]
    assert [t["name"] for t in tools] == ["fetch"]
    tool = tools[0]
    assert tool["description"].startswith(
        "Fetches a URL from the internet and optionally extracts its contents as markdown."
    )
    assert "this tool now grants you internet access" in tool["description"]
    assert "outputSchema" not in tool
    # #3572: the tool declares what it does, for clients' approval policies.
    assert tool["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    # #5923: checked by its guidance, not its wording, in test_eras.py.
    assert tool["inputSchema"]["properties"]["raw"].pop("description")
    # MCPServer derives the schema from the tool function's signature (#5174),
    # so the schema carries no description and, since mcp 2.4, no titles.
    assert tool["inputSchema"] == {
        "properties": {
            "url": {
                "description": "URL to fetch",
                "format": "uri",
                "minLength": 1,
                "type": "string",
            },
            # #1624: inclusive minimum/maximum, never exclusiveMinimum/
            # exclusiveMaximum, which some clients (Gemini) reject.
            "max_length": {
                "default": 5000,
                "description": "Maximum number of characters to return.",
                "maximum": 999999,
                "minimum": 1,
                "type": "integer",
            },
            "start_index": {
                "default": 0,
                "description": "On return output starting at this character index, useful if a previous fetch was truncated and more context is required.",
                "minimum": 0,
                "type": "integer",
            },
            "raw": {
                "default": False,
                "type": "boolean",
            },
            # #4448: the server-wide timeout is the advertised default.
            "timeout_ms": {
                "default": 30000,
                "description": "How long to wait, in milliseconds, to connect to the server and for each read of its response before giving up. Raise it for a slow server or a large download; lower it to fail fast.",
                "maximum": 600000,
                "minimum": 100,
                "type": "integer",
            },
        },
        "required": ["url"],
        "type": "object",
    }


# --------------------------------------------------------------------------
# tools/call: arguments and validation
# --------------------------------------------------------------------------


async def test_call_with_only_url_applies_defaults(web: FakeWeb) -> None:
    # #2035: only `url` is required; max_length, start_index and raw default.
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("hello"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {"type": "text", "text": f"{RAW_PREFIX_PLAIN}Contents of {PAGE}:\nhello"}
        ],
        "isError": False,
    }


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({}, "url"),
        ({"url": ""}, "url"),
        ({"url": 5}, "url"),
        # #1624: the bounds are minimum 1 and maximum 999999, so the rejected
        # values are the same as under the old exclusive 0 and 1000000.
        ({"url": PAGE, "max_length": 0}, "max_length"),
        ({"url": PAGE, "max_length": 1000000}, "max_length"),
        ({"url": PAGE, "start_index": -1}, "start_index"),
        ({"url": PAGE, "raw": "yes"}, "raw"),
        # Strict: a string is not coerced to the integer or boolean the
        # schema declares.
        ({"url": PAGE, "max_length": "10"}, "max_length"),
        ({"url": PAGE, "raw": "true"}, "raw"),
    ],
)
async def test_schema_violations_are_rejected_by_call_tool(
    web: FakeWeb, arguments: dict[str, Any], field: str
) -> None:
    # MCPServer validates the arguments against the tool's signature before
    # the tool runs and returns pydantic's report as an isError result, naming
    # the field. The rest is pydantic's wording, which varies by version.
    async with connect() as (session, _):
        result = await call(session, arguments)
    assert wire(result)["isError"] is True
    text = text_of(result)
    assert text.startswith(
        f"{TOOL_ERROR}1 validation error for fetchArguments\n{field}\n"
    )
    assert web.requests == []


@pytest.mark.parametrize("max_length", [1, 999999])
async def test_max_length_bounds_are_inclusive(web: FakeWeb, max_length: int) -> None:
    # #1624: the edges of the inclusive range pass both the schema check
    # and Fetch's own validation, and the page is fetched.
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("hello"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE, "max_length": max_length})
    assert wire(result)["isError"] is False
    assert web.urls() == [ROBOTS, PAGE]


@pytest.mark.parametrize("url", ["not a url", "example.com/page", "http://"])
async def test_invalid_url_is_rejected_by_pydantic(web: FakeWeb, url: str) -> None:
    # The `url` parameter is an AnyUrl, so pydantic rejects these before the
    # tool runs, as an isError result.
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert text_of(result).startswith(
        f"{TOOL_ERROR}1 validation error for fetchArguments\nurl\n"
    )
    assert web.requests == []


async def test_unknown_tool_name_is_a_jsonrpc_error(web: FakeWeb) -> None:
    # Both spec revisions make an unknown tool a protocol error, -32602
    # (#5174); nothing is fetched.
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("fetched anyway"))
    async with connect() as (session, _):
        with pytest.raises(MCPError) as excinfo:
            await session.call_tool("nope", {"url": PAGE})
    assert wire(excinfo.value.error) == {
        "code": INVALID_PARAMS,
        "message": "Unknown tool: nope",
    }
    assert web.requests == []


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("tools/call", {"name": [], "arguments": {}}),
        ("tools/call", {"name": {}, "arguments": {}}),
        ("prompts/get", {"name": [], "arguments": {}}),
        ("prompts/get", {"name": "fetch", "arguments": 1}),
    ],
    ids=[
        "tool-name-list",
        "tool-name-object",
        "prompt-name-list",
        "prompt-arguments-number",
    ],
)
async def test_malformed_request_is_invalid_params_not_an_internal_error(
    web: FakeWeb, method: str, params: dict[str, Any]
) -> None:
    # #5175 review: the unknown-name middleware sees raw params, so it leaves
    # a non-string name or non-mapping arguments to the SDK's validation,
    # which answers -32602, instead of failing on them with -32603.
    response = await raw_request(method, params)
    assert isinstance(response, JSONRPCError), response
    assert response.error.code == INVALID_PARAMS
    assert web.requests == []


async def test_unknown_tool_name_is_rejected_before_argument_validation(
    web: FakeWeb,
) -> None:
    # An unknown name is reported as such, not as a missing `url` argument.
    async with connect() as (session, _):
        with pytest.raises(MCPError) as excinfo:
            await session.call_tool("nope", {})
    assert excinfo.value.error.code == INVALID_PARAMS
    assert excinfo.value.error.message == "Unknown tool: nope"
    assert web.requests == []


# --------------------------------------------------------------------------
# tools/call: robots.txt
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [404, 410, 400, 499])
async def test_robots_4xx_other_than_401_403_allows_fetch(
    web: FakeWeb, status: int
) -> None:
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /", status=status))
    web.add(PAGE, plain("ok"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    assert text_of(result).endswith("ok")


@pytest.mark.parametrize("status", [401, 403])
async def test_robots_401_403_blocks_fetch(web: FakeWeb, status: int) -> None:
    web.add(ROBOTS, plain("", status=status))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{TOOL_ERROR}When fetching robots.txt ({ROBOTS}), received status {status} "
                "so assuming that autonomous fetching is not allowed, the user can "
                "try manually fetching by using the fetch prompt",
            }
        ],
        "isError": True,
    }
    assert web.urls() == [ROBOTS]


async def test_robots_connection_failure_blocks_fetch(web: FakeWeb) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    web.add(ROBOTS, refuse)
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{TOOL_ERROR}Failed to fetch robots.txt {ROBOTS} due to a connection issue",
            }
        ],
        "isError": True,
    }
    assert web.urls() == [ROBOTS]


async def test_robots_disallow_blocks_fetch(web: FakeWeb) -> None:
    robots = "User-agent: *\nDisallow: /"
    web.add(ROBOTS, plain(robots))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert text_of(result) == (
        f"{TOOL_ERROR}The sites robots.txt ({ROBOTS}), specifies that autonomous fetching of this page is not allowed, "
        f"<useragent>{DEFAULT_USER_AGENT_AUTONOMOUS}</useragent>\n"
        f"<url>{PAGE}</url>"
        f"<robots>\n{robots}\n</robots>\n"
        "The assistant must let the user know that it failed to view the page. "
        "The assistant may provide further guidance based on the above information.\n"
        "The assistant can tell the user that they can try manually fetching the page "
        "by using the fetch prompt within their UI."
    )
    assert web.urls() == [ROBOTS]


async def test_robots_allow_then_fetches_page(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /private"))
    web.add(PAGE, plain("public"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    assert web.urls() == [ROBOTS, PAGE]
    for request in web.requests:
        assert request.headers["user-agent"] == DEFAULT_USER_AGENT_AUTONOMOUS


async def test_robots_comment_lines_are_ignored(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("# User-agent: *\n# Disallow: /\nUser-agent: *\nAllow: /"))
    web.add(PAGE, plain("ok"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False


async def test_robots_redirect_is_followed(web: FakeWeb) -> None:
    web.add(
        ROBOTS,
        httpx.Response(301, headers={"location": "https://www.example.com/robots.txt"}),
    )
    web.add("https://www.example.com/robots.txt", plain("User-agent: *\nDisallow: /"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert web.urls() == [ROBOTS, "https://www.example.com/robots.txt"]


async def test_robots_rules_match_the_custom_user_agent(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("User-agent: MyBot\nDisallow: /\n\nUser-agent: *\nAllow: /"))
    async with connect(custom_user_agent="MyBot") as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert "<useragent>MyBot</useragent>" in text_of(result)
    assert web.requests[0].headers["user-agent"] == "MyBot"


async def test_ignore_robots_txt_skips_the_check(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /"))
    web.add(PAGE, plain("ok"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    assert web.urls() == [PAGE]


PRIVATE_ROBOTS = "User-agent: *\nDisallow: /private"


@pytest.mark.parametrize(
    "path",
    [
        # An origin that merges slashes, decodes %2F, or removes dot segments
        # serves /private for each of these spellings.
        "//private",
        "///private",
        "/./private",
        "/x/../private",
        "/%2Fprivate",
        "/%2fprivate",
        "/a%2f..%2fprivate",
        "/%2e/private",
        "/x/%2E%2E/private",
        "//private//report",
        # An origin that reads a backslash as a separator (IIS) serves
        # /private for these.
        "/public%5c..%5cprivate",
        "/public%5C..%5Cprivate",
        # A servlet container drops ;parameters from each segment first.
        "/public/..;/private",
        "/public;x/..;y/private",
        "/;x/private",
    ],
)
async def test_robots_disallow_matches_the_resolved_path(
    web: FakeWeb, path: str
) -> None:
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain(PRIVATE_ROBOTS))
    web.add(url, plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    text = text_of(result)
    assert text.startswith(
        f"{TOOL_ERROR}The sites robots.txt ({ROBOTS}), specifies that "
        "autonomous fetching of this page is not allowed, "
    )
    assert "private-page" not in text
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    "location",
    [
        "/%2e%2e/private",
        "/%2E/private",
        "/x/..%2Fprivate",
        "/x/%2e%2e//private",
        "/x//%2e%2e/private",
        # A redirect carries a literal backslash as it is, where a tool
        # argument would have it read as a separator first.
        "/public\\..\\private",
        "/public%5c..%5cprivate",
        "/public/..;/private",
    ],
)
async def test_redirect_to_a_disallowed_path_spelled_otherwise_is_refused(
    web: FakeWeb, location: str
) -> None:
    web.add(ROBOTS, plain(PRIVATE_ROBOTS))
    web.add(PAGE, httpx.Response(302, headers={"location": location}))
    web.add(f"https://example.com{location}", plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert "private-page" not in text_of(result)
    assert web.urls() == [ROBOTS, PAGE, ROBOTS]


@pytest.mark.parametrize(
    "path",
    [
        # Resolving never widens a rule: these resolve to allowed paths.
        "//public",
        "/%2Fpublic",
        # Only separator and dot escapes are decoded; %20 stays as it is.
        "/pri%20vate",
        "/public%5cprivate",
        "/public;private",
    ],
)
async def test_robots_allows_a_path_that_resolves_outside_the_rule(
    web: FakeWeb, path: str
) -> None:
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain(PRIVATE_ROBOTS))
    web.add(url, plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert "public-page" in text_of(result)
    assert web.urls() == [ROBOTS, url]


async def test_robots_disallow_still_matches_the_dot_resolved_spelling(
    web: FakeWeb,
) -> None:
    # Dropping ;parameters is matched in addition to the dot-resolved
    # spelling, so a rule naming a parameter still refuses a path that only
    # resolves to it once its dot segments are removed.
    url = "https://example.com/x/%2e%2e/a;b"
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /a;b"))
    web.add(url, plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert "private-page" not in text_of(result)
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    ("rule", "path"),
    [
        # An origin that reads a backslash as a separator keeps ;parameters,
        # and one that drops ;parameters keeps backslashes.
        ("/a;b", "/x%5c..%5ca;b"),
        ("/a%5Cb", "/x/..;/a%5Cb"),
    ],
)
async def test_robots_disallow_matches_each_resolution_on_its_own(
    web: FakeWeb, rule: str, path: str
) -> None:
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain(f"User-agent: *\nDisallow: {rule}"))
    web.add(url, plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert "private-page" not in text_of(result)
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    ("rule", "path"),
    [
        # Windows, or software on it, drops trailing dots and spaces from a
        # name...
        ("/private/", "/private./page"),
        ("/private/", "/private%2e/page"),
        ("/private/", "/private%20/page"),
        ("/private/", "/private%20.%20./page"),
        ("/private.txt$", "/private.txt."),
        ("/private.txt$", "/private.txt%20"),
        ("/private/$", "/private/..."),
        # ...and opens the file or directory itself for its default stream.
        ("/private.txt$", "/private.txt::$DATA"),
        ("/private.txt$", "/private.txt::$data"),
        ("/private.txt$", "/private.txt%3A%3a%24D%41TA"),
        ("/private.txt$", "/private.txt.::$DATA."),
        ("/private/", "/private::$INDEX_ALLOCATION/page"),
        ("/private/", "/private:$I30:$INDEX_ALLOCATION/page"),
        # Together with the separators and dot segments it also resolves.
        ("/private/", "/x%5c..%5cprivate.%5cpage"),
        ("/private/", "/x/..%20/private./page"),
        # Dot segments are resolved before a name is trimmed to nothing.
        ("/private/", "/private./...%5c..%5cpage"),
        ("/private/", "/private./.../%2e%2e/page"),
        ("/private/", "/private./%20/%2e%2e/page"),
        ("/private/", "/private./x/..%20/%2e%2e/page"),
        # Escapes and other characters in a trimmed name still match, and so
        # does a "%" that starts no escape.
        ("/100%/", "/100%./page"),
        ("/%zz/", "/%zz./page"),
        ("/100%25/", "/100%25./page"),
        ("/pri%20v%C3%A4te/", "/pri%20v%C3%A4te./page"),
        # A rule naming the dot is matched by the untrimmed spelling.
        ("/a./", "/x%5c..%5ca./page"),
    ],
)
async def test_robots_disallow_matches_the_windows_file_name(
    web: FakeWeb, rule: str, path: str
) -> None:
    # A redirect carries the path as it is spelled.
    web.add(ROBOTS, plain(f"User-agent: *\nDisallow: {rule}"))
    web.add(PAGE, httpx.Response(302, headers={"location": path}))
    web.add(f"https://example.com{path}", plain("private-page"))
    async with connect() as (session, _):
        redirected = await call(session, {"url": PAGE})
        requested = await call(session, {"url": f"https://example.com{path}"})
    for result in (redirected, requested):
        assert wire(result)["isError"] is True
        assert "specifies that autonomous fetching" in text_of(result)
        assert "private-page" not in text_of(result)
    assert web.urls() == [ROBOTS, PAGE, ROBOTS, ROBOTS]


@pytest.mark.parametrize(
    ("rule", "path"),
    [
        # Case is ignored on either side, in escaped letters too.
        ("/private/", "/Private/page"),
        ("/Private/", "/private/page"),
        ("/private/", "/%50RIVATE./page"),
        ("/%50rivate/", "/private/page"),
        ("/v%C3%84t/", "/v%C3%A4T/page"),
        ("/*/Secret$", "/x/secret"),
        # A short name is refused when a rule could match its long name.
        ("/private/", "/PRIVAT~1/page"),
        ("/private/", "/privat%7E12/page"),
        ("/private/", "/PR3F9A~1/page"),
        ("/docs/private/", "/docs/PRIVAT~1/page"),
        ("/docs/private/", "/DOCS/x/../PRIVAT~1./page"),
        ("/private-notes.html$", "/PRIVAT~1.HTM"),
        ("/my%20private/", "/MYPRIV~1/page"),
        ("/.private/", "/PRIVAT~1/page"),
        ("/a+private/", "/A_PRIV~1/page"),
        ("/pri*te/", "/PRIVAT~1/page"),
        ("/*/private/", "/x/PRIVAT~1/page"),
        ("/pr%C3%A4vate/", "/PRVATE~1/page"),
        # A prefix rule may stop inside the long name.
        ("/.git", "/GITCON~1"),
        ("/my%20pri", "/MYPRIV~1/page"),
        # What follows the short name matches as well.
        ("/private/*.pdf$", "/PRIVAT~1/a.pdf"),
        ("/private/a/", "/PRIVAT~1/a/page"),
        ("/*archive", "/blog-a~2/post"),
        ("/*archive/*.pdf$", "/blog-a~2/a.pdf"),
        ("/blog*/private/", "/blog-a~2/private/page"),
        ("/blog*archive/", "/blog-a~2/post"),
        ("/*/b*archive/p", "/x/blog-a~2/post"),
        ("/x/*/private/", "/x/y/z/PRIVAT~1/page"),
        ("/*.pdf$", "/REPORT~1/a.pdf"),
        ("/report*.html$", "/REPORT~1.HTM"),
        ("/*.git", "/GITCON~1"),
        # A second short name could be anything.
        ("/documents/private/", "/DOCUME~1/PRIVAT~1/page"),
        ("/*/private/", "/DOCUME~1/PRIVAT~1/page"),
        ("/documents/*.pdf$", "/DOCUME~1/PRIVAT~1.PDF"),
        ("/documents/*.pdf$", "/DOCUME~1/QUARTE~1/report.pdf"),
        ("/documents/*/drafts/", "/DOCUME~1/QUARTE~1/drafts/a"),
        ("/documents/*?id=", "/DOCUME~1/PRIVAT~1?id=1"),
        # A short name may drop an extension it cannot spell.
        ("/archive.", "/ARCHIV~1"),
        # A rule on a query.
        ("/*/search-results?q=", "/x/SEARCH~1?q=1"),
        ("/private*?f[]=", "/PRIVAT~1/?f%5B%5D=1"),
        ("/private?q=", "/PRIVAT~1?q=1"),
        # A long name can hold a "~" of its own.
        ("/~private/", "/~PRIVA~1/page"),
        # Letters outside ASCII are not compared in a short name.
        ("/stra%C3%9Fe-archiv/", "/STRAE-~1/page"),
        ("/stra%C3%9Fe-archiv/", "/STRA%C3%9FE~1/page"),
        ("/%C4%B0stanbul-ar%C5%9Fiv/", "/STANBU~1/page"),
        ("/%C4%B0stanbul-ar%C5%9Fiv/", "/%C4%B0STANB~1/page"),
        # Letters of two bytes each fill a short name sooner.
        (
            "/*backup/",
            "/%E9%A1%A7%E5%AE%A2%E5%90%8D~1/page",
        ),
        # A short name that is not cut holds the whole name.
        ("/a+b/", "/A_B~1/page"),
        ("/*b/", "/A_B~1/page"),
        # A final sigma is the same letter.
        ("/%CE%9F%CE%94%CE%9F%CE%A3/", "/%CE%BF%CE%B4%CE%BF%CF%83/page"),
    ],
)
async def test_robots_disallow_matches_case_and_short_name_variants(
    web: FakeWeb, rule: str, path: str
) -> None:
    web.add(ROBOTS, plain(f"User-agent: *\nDisallow: {rule}"))
    web.add(PAGE, httpx.Response(302, headers={"location": path}))
    web.add(f"https://example.com{path}", plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert "specifies that autonomous fetching" in text_of(result)
    assert web.urls() == [ROBOTS, PAGE, ROBOTS]


async def test_short_names_ignore_a_rule_outside_any_group(web: FakeWeb) -> None:
    url = "https://example.com/PRIVAT~1/page"
    web.add(ROBOTS, plain("Disallow: /private/\nUser-agent: *\nDisallow: /x/"))
    web.add(url, plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert "public-page" in text_of(result)


@pytest.mark.parametrize("path", ["/blog~2/post", "/blog~2/post~3/post"])
@pytest.mark.parametrize("rule", ["/", "/*"])
async def test_a_rule_that_matches_any_long_name_applies_as_usual(
    web: FakeWeb, rule: str, path: str
) -> None:
    # Blocking another bot from a site does not refuse its short names here.
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain(f"User-agent: OtherBot\nDisallow: {rule}"))
    web.add(url, plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert "public-page" in text_of(result)


@pytest.mark.parametrize(
    "robots",
    [
        "User-agent: OtherBot\nDisallow: /private/",
        "User-agent: *\nDisallow: /private/\nAllow: /PRIVAT~1/",
    ],
)
async def test_short_names_count_every_agents_rules_and_no_allow_rule(
    web: FakeWeb, robots: str
) -> None:
    url = "https://example.com/PRIVAT~1/page"
    web.add(ROBOTS, plain(robots))
    web.add(url, plain("private-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert "specifies that autonomous fetching" in text_of(result)
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    ("rule", "path"),
    [
        # No rule could match a long name for these.
        ("/private/", "/PUBLIC~1/page"),
        ("/docs/private/", "/PRIVAT~1/page"),
        ("/docs/private/", "/other/PRIVAT~1/page"),
        ("/docs$", "/docs/PRIVAT~1/page"),
        ("/pri$", "/PRIVAT~1"),
        ("/*?sort=", "/PRIVAT~1/page"),
        ("/private?q=", "/PRIVAT~1/page"),
        ("/pri?q=", "/PRIVAT~1?q=1"),
        ("/private?q=", "/PRIVAT~1?other=1"),
        # A name that is not cut to eight characters holds no more than it shows.
        ("/*archive", "/blog~2/post"),
        ("/*print", "/page~2"),
        ("/admin/", "/a~1/page"),
        # Each part of a rule after the name is compared.
        ("/blog*/private/", "/blog~2/post"),
        ("/user*/edit/", "/user~12/profile"),
        ("/doc*/secret/", "/DOCUME~1/public/page"),
        ("/blog*archive/", "/blog~2/post"),
        # The rest of the URL, or the extension, rules the long name out.
        ("/*.pdf$", "/blog~2/post"),
        ("/*.pdf$", "/blog~2"),
        ("/*.pdf", "/blog~2/post"),
        ("/*.pdf$", "/blog~2.htm"),
        ("/documents/secret.html$", "/DOCUME~1/public.html"),
        ("/private.txt$", "/PRIVAT~1.HTM"),
        ("/private$", "/PRIVAT~1/page"),
        ("/*/archive/x*", "/blog~2/post"),
        ("/*a/b*c/d*", "/blog~2/post"),
        ("/private/*.pdf$", "/DOCUME~1/PRIVAT~1.PDF"),
        # Not shaped like a short name.
        ("/private/", "/~private/page"),
        ("/private/", "/private~old/page"),
        # An escaped wildcard is not one.
        ("/%2A/private", "/x/Private"),
        ("", "/PRIVAT~1/page"),
    ],
)
async def test_robots_allows_case_and_short_names_no_rule_could_match(
    web: FakeWeb, rule: str, path: str
) -> None:
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain(f"User-agent: *\nDisallow: {rule}"))
    web.add(url, plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert "public-page" in text_of(result)


@pytest.mark.parametrize(
    "path",
    [
        # A named stream is not the file's own content.
        "/private.txt:notes",
        "/private.txt:notes:$DATA",
        # Only the end of a name is trimmed.
        "/private.txt::$DATA.bak",
        "/private%20.txt",
        "/public.",
    ],
)
async def test_robots_allows_a_windows_file_name_outside_the_rule(
    web: FakeWeb, path: str
) -> None:
    url = f"https://example.com{path}"
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /private.txt$"))
    web.add(url, plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert "public-page" in text_of(result)


async def test_robots_disallow_still_matches_the_literal_spelling(
    web: FakeWeb,
) -> None:
    # A rule written for the unresolved spelling still refuses it, though the
    # path resolves somewhere the rule does not cover. A redirect carries the
    # spelling as it is; a tool argument would have its dots resolved first.
    location = "/a/%2e%2e/public"
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /a/"))
    web.add(PAGE, httpx.Response(302, headers={"location": location}))
    web.add(f"https://example.com{location}", plain("public-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert web.urls() == [ROBOTS, PAGE, ROBOTS]


OTHER_ROBOTS = "https://other.example.org/robots.txt"
OTHER_PAGE = "https://other.example.org/secret"


async def test_redirect_to_host_whose_robots_disallows_is_refused(
    web: FakeWeb,
) -> None:
    # robots.txt belongs to one origin, so a redirect to another host is
    # checked against that host's robots.txt before it is requested.
    other_robots = "User-agent: *\nDisallow: /"
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, httpx.Response(302, headers={"location": OTHER_PAGE}))
    web.add(OTHER_ROBOTS, plain(other_robots))
    web.add(OTHER_PAGE, plain("other-secret"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    text = text_of(result)
    assert text.startswith(
        f"{TOOL_ERROR}The sites robots.txt ({OTHER_ROBOTS}), specifies that "
        "autonomous fetching of this page is not allowed, "
    )
    assert f"<url>{OTHER_PAGE}</url>" in text
    assert "other-secret" not in text
    # The redirect target itself is never requested.
    assert web.urls() == [ROBOTS, PAGE, OTHER_ROBOTS]


async def test_redirect_to_a_disallowed_path_on_the_same_host_is_refused(
    web: FakeWeb,
) -> None:
    private = "https://example.com/private/report"
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /private"))
    web.add(PAGE, httpx.Response(302, headers={"location": "/private/report"}))
    web.add(private, plain("private-report"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert f"<url>{private}</url>" in text_of(result)
    assert web.urls() == [ROBOTS, PAGE, ROBOTS]


async def test_redirect_to_host_answering_robots_403_is_refused(
    web: FakeWeb,
) -> None:
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, httpx.Response(302, headers={"location": OTHER_PAGE}))
    web.add(OTHER_ROBOTS, plain("", status=403))
    web.add(OTHER_PAGE, plain("other-secret"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is True
    assert text_of(result).startswith(
        f"{TOOL_ERROR}When fetching robots.txt ({OTHER_ROBOTS}), received status 403"
    )
    assert web.urls() == [ROBOTS, PAGE, OTHER_ROBOTS]


async def test_redirect_to_an_allowed_target_is_followed(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, httpx.Response(302, headers={"location": OTHER_PAGE}))
    web.add(OTHER_ROBOTS, plain("User-agent: *\nDisallow: /private"))
    web.add(OTHER_PAGE, plain("other-page"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    assert text_of(result) == f"{RAW_PREFIX_PLAIN}Contents of {PAGE}:\nother-page"
    assert web.urls() == [ROBOTS, PAGE, OTHER_ROBOTS, OTHER_PAGE]
    for request in web.requests:
        assert request.headers["user-agent"] == DEFAULT_USER_AGENT_AUTONOMOUS


async def test_redirects_skip_robots_with_ignore_robots_txt_and_on_the_prompt(
    web: FakeWeb,
) -> None:
    # --ignore-robots-txt and the user-initiated prompt never consult
    # robots.txt, for the requested URL or for any redirect hop.
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /"))
    web.add(PAGE, httpx.Response(302, headers={"location": OTHER_PAGE}))
    web.add(OTHER_ROBOTS, plain("User-agent: *\nDisallow: /"))
    web.add(OTHER_PAGE, plain("other-page"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    assert web.urls() == [PAGE, OTHER_PAGE]
    web.requests.clear()
    async with connect() as (session, _):
        prompt = await session.get_prompt("fetch", {"url": PAGE})
    assert "other-page" in wire(prompt)["messages"][0]["content"]["text"]
    assert web.urls() == [PAGE, OTHER_PAGE]


# --------------------------------------------------------------------------
# tools/call: fetching and content handling
# --------------------------------------------------------------------------


@pytest.mark.usefixtures("node_readability")
async def test_html_is_extracted_to_markdown(web: FakeWeb) -> None:
    web.add(PAGE, html(ARTICLE_HTML))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    text = text_of(result)
    assert text.startswith(f"Contents of {PAGE}:\n")
    assert "[link](https://example.com/x)" in text
    assert "## Sub heading" in text
    assert "<article>" not in text


@pytest.mark.usefixtures("node_readability")
async def test_html_without_content_type_is_sniffed(web: FakeWeb) -> None:
    web.add(PAGE, httpx.Response(200, content=ARTICLE_HTML.encode()))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    text = text_of(result)
    assert text.startswith(f"Contents of {PAGE}:\n")
    assert "[link](https://example.com/x)" in text


@pytest.mark.usefixtures("node_readability")
async def test_html_tag_in_body_overrides_content_type(web: FakeWeb) -> None:
    web.add(
        PAGE,
        httpx.Response(
            200,
            content=ARTICLE_HTML.encode(),
            headers={"content-type": "application/octet-stream"},
        ),
    )
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    text = text_of(result)
    assert text.startswith(f"Contents of {PAGE}:\n")
    assert "[link](https://example.com/x)" in text


@pytest.mark.usefixtures("node_readability")
async def test_html_that_cannot_be_simplified(web: FakeWeb) -> None:
    web.add(PAGE, html("<html><body></body></html>"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"Contents of {PAGE}:\n<error>Page failed to be simplified from HTML</error>",
            }
        ],
        "isError": False,
    }


@pytest.mark.usefixtures("python_readability")
async def test_html_without_node_falls_back_to_pure_python(web: FakeWeb) -> None:
    # Without Node, readabilipy's pure-Python extractor is used: headings
    # survive but link targets are dropped.
    web.add(PAGE, html(ARTICLE_HTML))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    text = text_of(result)
    assert "## Sub heading" in text
    assert "This is a link in a test paragraph" in text
    assert "https://example.com/x" not in text


@pytest.mark.usefixtures("python_readability")
async def test_empty_html_without_node_cannot_be_simplified(web: FakeWeb) -> None:
    # The pure-Python extractor returns "<div></div>" for an empty page, which
    # converts to an empty string. It reports the same simplification failure
    # as the Node path, not "No more content available" at start_index 0.
    web.add(PAGE, html("<html><body></body></html>"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"Contents of {PAGE}:\n<error>Page failed to be simplified from HTML</error>",
            }
        ],
        "isError": False,
    }


async def test_raw_returns_html_unsimplified(web: FakeWeb) -> None:
    web.add(PAGE, html(ARTICLE_HTML))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE, "raw": True})
    assert text_of(result) == (
        "Content type text/html cannot be simplified to markdown, but here is the raw content:\n"
        f"Contents of {PAGE}:\n{ARTICLE_HTML}"
    )


async def test_non_html_is_returned_raw_with_prefix(web: FakeWeb) -> None:
    body = '{"key": "value"}'
    web.add(
        PAGE,
        httpx.Response(
            200, content=body.encode(), headers={"content-type": "application/json"}
        ),
    )
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert text_of(result) == (
        "Content type application/json cannot be simplified to markdown, but here is the raw content:\n"
        f"Contents of {PAGE}:\n{body}"
    )


@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_http_error_status(web: FakeWeb, status: int) -> None:
    web.add(PAGE, plain("nope", status=status))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{TOOL_ERROR}Failed to fetch {PAGE} - status code {status}",
            }
        ],
        "isError": True,
    }


async def test_connection_error(web: FakeWeb) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    web.add(PAGE, refuse)
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{TOOL_ERROR}Failed to fetch {PAGE}: ConnectError('connection refused')",
            }
        ],
        "isError": True,
    }


async def test_url_is_normalized_by_pydantic(web: FakeWeb) -> None:
    # AnyUrl normalizes the URL (here, adds a trailing slash to a bare host),
    # and the normalized form is what is fetched and echoed back.
    web.add("https://example.com/", plain("root"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": "https://example.com"})
    assert (
        text_of(result) == f"{RAW_PREFIX_PLAIN}Contents of https://example.com/:\nroot"
    )
    assert web.urls() == ["https://example.com/"]


# --------------------------------------------------------------------------
# tools/call: pagination
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start_index", "max_length", "expected"),
    [
        # Truncated: there is more, so the continuation hint is appended.
        (
            0,
            10,
            (
                "abcdefghij\n\n<error>Content truncated. Call the fetch tool with a "
                "start_index of 10 to get more content.</error>"
            ),
        ),
        (
            10,
            10,
            (
                "klmnopqrst\n\n<error>Content truncated. Call the fetch tool with a "
                "start_index of 20 to get more content.</error>"
            ),
        ),
        # A window that ends exactly at the end: full length, nothing remains.
        (16, 10, "qrstuvwxyz"),
        # A window that runs past the end: short slice, no hint.
        (20, 10, "uvwxyz"),
        # The whole thing fits.
        (0, 5000, ALPHABET),
        # At or past the end.
        (26, 10, "<error>No more content available.</error>"),
        (1000, 10, "<error>No more content available.</error>"),
    ],
)
async def test_pagination(
    web: FakeWeb, start_index: int, max_length: int, expected: str
) -> None:
    web.add(PAGE, plain(ALPHABET))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(
            session,
            {"url": PAGE, "start_index": start_index, "max_length": max_length},
        )
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{RAW_PREFIX_PLAIN}Contents of {PAGE}:\n{expected}",
            }
        ],
        "isError": False,
    }


async def test_pagination_walks_the_whole_document(web: FakeWeb) -> None:
    web.add(PAGE, plain(ALPHABET))
    pieces: list[str] = []
    async with connect(ignore_robots_txt=True) as (session, _):
        start = 0
        # Four pages plus the exhaustion call. Bounded, so a regression that
        # ignores start_index fails here instead of looping forever.
        for _ in range(5):
            text = text_of(
                await call(
                    session, {"url": PAGE, "start_index": start, "max_length": 7}
                )
            )
            body = text.split(f"Contents of {PAGE}:\n", 1)[1]
            if body == "<error>No more content available.</error>":
                break
            chunk = body.split("\n\n<error>", 1)[0]
            pieces.append(chunk)
            start += len(chunk)
        else:
            pytest.fail(f"pagination did not reach the end; pages so far: {pieces}")
    assert "".join(pieces) == ALPHABET
    assert pieces == ["abcdefg", "hijklmn", "opqrstu", "vwxyz"]


# --------------------------------------------------------------------------
# tools/call: transport behavior pinned for open issues
# --------------------------------------------------------------------------


def refused(url: str, host: str, address: str) -> str:
    return (
        f"Refused to fetch {url}: {host} resolves to {address}, which is not a "
        "public address. Start the server with --allow-private-ips to allow "
        "private, loopback and link-local addresses."
    )


async def test_redirect_to_private_address_is_refused(web: FakeWeb) -> None:
    # #4838: every redirect hop is checked, so a public URL cannot bounce the
    # server to a link-local metadata address.
    metadata = "http://169.254.169.254/latest/meta-data/"
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, httpx.Response(302, headers={"location": metadata}))
    web.add(metadata, plain("instance-secret"))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": TOOL_ERROR
                + refused(metadata, "169.254.169.254", "169.254.169.254"),
            }
        ],
        "isError": True,
    }
    # The metadata address is never requested.
    assert web.urls() == [ROBOTS, PAGE]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.200",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fd00:ec2::254",
        "::ffff:127.0.0.1",
        # Read as global by is_global on older Python patch releases.
        "192.0.0.8",
        "64:ff9b:1::1",
        "2002:7f00:1::",
        # The well-known NAT64 prefix (64:ff9b::/96) wraps an IPv4 in its low
        # 32 bits, and a NAT64 gateway forwards to that IPv4.
        "64:ff9b::a9fe:a9fe",
        "64:ff9b::7f00:1",
        "64:ff9b::a00:1",
        # Inside 2001::/23 but outside its global exceptions (benchmarking).
        "2001:2::1",
        # Multicast, which is_global does not exclude.
        "224.0.0.251",
        # Deprecated site-local (RFC 3879), which is_global reads as global.
        "fec0::1",
        # IPv6 documentation (RFC 9637), missing from older is_global tables.
        "3fff::1",
        # Outside IPv6 global unicast (2000::/3): SRv6 SIDs, IETF-reserved.
        "5f00::1",
        "feff::1",
        "4000::1",
    ],
)
async def test_private_address_is_refused_before_any_request(
    web: FakeWeb, address: str
) -> None:
    # robots.txt is the first request on the tool path, so it is refused too.
    host = f"[{address}]" if ":" in address else address
    url = f"http://{host}/admin"
    async with connect() as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    # httpx normalizes the host (::ffff:127.0.0.1 becomes ::ffff:7f00:1), so
    # only the shape of the message is pinned here.
    text = text_of(result)
    assert text.startswith(f"{TOOL_ERROR}Refused to fetch http://")
    assert "/robots.txt: " in text
    assert "which is not a public address" in text
    assert web.requests == []


@pytest.mark.parametrize(
    "address",
    # Globally reachable assignments inside refused special-purpose ranges.
    ["192.0.0.9", "192.0.0.10", "2001:1::1", "2001:3::1", "2001:20::1"],
)
async def test_global_exceptions_in_special_ranges_are_allowed(
    web: FakeWeb, address: str
) -> None:
    web.dns["anycast.example.com"] = [address]
    url = "https://anycast.example.com/"
    web.add(url, plain("ok"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert web.urls() == [url]


async def test_nat64_address_wrapping_a_public_ipv4_is_allowed(web: FakeWeb) -> None:
    # Only the embedded IPv4 decides: 64:ff9b::808:808 is 8.8.8.8 through NAT64.
    web.dns["nat64.example.com"] = ["64:ff9b::808:808"]
    url = "https://nat64.example.com/"
    web.add(url, plain("ok"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert web.urls() == [url]


async def test_hostname_resolving_to_a_private_address_is_refused(
    web: FakeWeb,
) -> None:
    # Fails closed when any one of a name's addresses is private.
    web.dns["intranet.example.com"] = ["93.184.215.14", "10.1.2.3"]
    url = "https://intranet.example.com/"
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert text_of(result) == TOOL_ERROR + refused(
        url, "intranet.example.com", "10.1.2.3"
    )
    assert web.requests == []


async def test_private_address_is_refused_on_the_prompt_path(web: FakeWeb) -> None:
    url = "http://127.0.0.1/"
    async with connect() as (session, _):
        result = await session.get_prompt("fetch", {"url": url})
    assert wire(result)["messages"][0]["content"]["text"] == refused(
        url, "127.0.0.1", "127.0.0.1"
    )
    assert web.requests == []


async def test_robots_redirect_to_private_address_is_refused(web: FakeWeb) -> None:
    internal = "http://127.0.0.1/robots.txt"
    web.add(ROBOTS, httpx.Response(302, headers={"location": internal}))
    async with connect() as (session, _):
        result = await call(session, {"url": PAGE})
    assert text_of(result) == TOOL_ERROR + refused(internal, "127.0.0.1", "127.0.0.1")
    assert web.urls() == [ROBOTS]


async def test_unresolvable_host_is_left_to_the_transport(web: FakeWeb) -> None:
    # A name the server cannot resolve is not refused: a direct connection
    # fails on its own, and a proxy resolves the name on its side.
    url = "https://only-the-proxy-knows.example/"
    web.dns["only-the-proxy-knows.example"] = []
    web.add(url, plain("ok"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is False
    assert web.lookups == ["only-the-proxy-knows.example"]


@pytest.mark.parametrize(
    "url, connected_host",
    [
        # IDNA 2003 (the codec getaddrinfo applies to a Unicode name) maps ß
        # and final sigma to ss and σ; IDNA 2008, which httpx connects with,
        # keeps them. The guard must resolve the name the connection uses.
        ("http://faß.example.com/", "xn--fa-hia.example.com"),
        ("http://xn--fa-hia.example.com/", "xn--fa-hia.example.com"),
        ("http://σοφος.example.com/", "xn--0xaajbq.example.com"),
    ],
)
async def test_guard_resolves_the_name_the_connection_uses(
    web: FakeWeb, url: str, connected_host: str
) -> None:
    web.dns["fass.example.com"] = [PUBLIC_IP]
    web.dns["σοφοσ.example.com"] = [PUBLIC_IP]
    web.dns[connected_host] = ["127.0.0.1"]
    web.add(f"http://{connected_host}/", plain("internal-secret"))
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert f": {connected_host} resolves to 127.0.0.1, which is not a public" in (
        text_of(result)
    )
    assert web.lookups == [connected_host]
    assert web.requests == []


async def test_allow_private_ips_follows_redirect_to_private_address(
    web: FakeWeb,
) -> None:
    metadata = "http://169.254.169.254/latest/meta-data/"
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, httpx.Response(302, headers={"location": metadata}))
    web.add(metadata, plain("instance-secret"))
    async with connect(allow_private_ips=True) as (session, _):
        result = await call(session, {"url": PAGE})
        prompt = await session.get_prompt("fetch", {"url": metadata})
    assert wire(result)["isError"] is False
    assert text_of(result) == f"{RAW_PREFIX_PLAIN}Contents of {PAGE}:\ninstance-secret"
    assert prompt.description == PROMPT_DESCRIPTION
    # The redirect target's own robots.txt (a 404 here) is checked before it.
    metadata_robots = "http://169.254.169.254/robots.txt"
    assert web.urls() == [ROBOTS, PAGE, metadata_robots, metadata, metadata]
    # With the guard off, nothing is resolved by the server.
    assert web.lookups == []


async def test_guard_uses_the_real_resolver() -> None:
    # No `web` fixture: the real getaddrinfo resolves localhost to loopback,
    # and the request is refused before any connection is attempted.
    url = "http://localhost:9/"
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await call(session, {"url": url})
    assert wire(result)["isError"] is True
    assert text_of(result).startswith(
        f"{TOOL_ERROR}Refused to fetch {url}: localhost resolves to "
    )


async def test_default_timeouts(web: FakeWeb) -> None:
    # With nothing configured the page fetch waits 30s and the robots.txt
    # fetch uses httpx's 5s default. Only the page timeout is configurable
    # (#4448; tests/test_timeout.py).
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("ok"))
    async with connect() as (session, _):
        await call(session, {"url": PAGE})
    robots_request, page_request = web.requests
    assert robots_request.extensions["timeout"] == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }
    assert page_request.extensions["timeout"] == {
        "connect": 30,
        "read": 30,
        "write": 30,
        "pool": 30,
    }


async def test_proxy_url_is_passed_to_every_client(web: FakeWeb) -> None:
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("ok"))
    proxy = "http://proxy.example.com:8080"
    async with connect(proxy_url=proxy) as (session, _):
        result = await call(session, {"url": PAGE})
        await session.get_prompt("fetch", {"url": PAGE})
    assert wire(result)["isError"] is False
    assert web.client_kwargs == [{"proxy": proxy}, {"proxy": proxy}, {"proxy": proxy}]


async def test_no_proxy_by_default(web: FakeWeb) -> None:
    web.add(PAGE, plain("ok"))
    async with connect(ignore_robots_txt=True) as (session, _):
        await call(session, {"url": PAGE})
    assert web.client_kwargs == [{"proxy": None}]


async def test_socks_alias_proxy_url_is_passed_as_socks5(web: FakeWeb) -> None:
    # #767: httpx rejects the common socks:// alias, so it reaches the client
    # as socks5:// (supported through httpx[socks], #1401).
    web.add(ROBOTS, plain("", status=404))
    web.add(PAGE, plain("ok"))
    async with connect(proxy_url="socks://127.0.0.1:2080") as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result)["isError"] is False
    socks5 = "socks5://127.0.0.1:2080"
    assert web.client_kwargs == [{"proxy": socks5}, {"proxy": socks5}]


@pytest.mark.parametrize("ignore_robots_txt", [False, True])
async def test_bad_proxy_config_is_a_tool_error(ignore_robots_txt: bool) -> None:
    # #767 and #1401: a proxy httpx cannot use makes httpx.AsyncClient() raise
    # at construction, before any request. The client gets an isError result
    # that names the proxy settings, not httpx's bare exception text.
    # No `web` fixture: the real AsyncClient fails before any request is made.
    async with connect(
        proxy_url="ftp://proxy.example.com", ignore_robots_txt=ignore_robots_txt
    ) as (session, _):
        result = await call(session, {"url": PAGE})
    assert wire(result) == {
        "content": [
            {
                "type": "text",
                "text": f"{TOOL_ERROR}Failed to set up the HTTP client, check the proxy "
                "configuration (--proxy-url or the HTTP_PROXY, HTTPS_PROXY and "
                "ALL_PROXY environment variables): "
                "Unknown scheme for proxy URL URL('ftp://proxy.example.com')",
            }
        ],
        "isError": True,
    }


# --------------------------------------------------------------------------
# prompts
# --------------------------------------------------------------------------


async def test_list_prompts_wire_shape(web: FakeWeb) -> None:
    async with connect() as (session, _):
        result = await session.list_prompts()
    assert wire(result) == {
        "prompts": [
            {
                "name": "fetch",
                "description": "Fetch a URL and extract its contents as markdown",
                "arguments": [
                    {"name": "url", "description": "URL to fetch", "required": True}
                ],
            }
        ]
    }


async def test_get_prompt_fetches_with_manual_agent_and_no_robots(
    web: FakeWeb,
) -> None:
    web.add(ROBOTS, plain("User-agent: *\nDisallow: /"))
    web.add(PAGE, plain("prompt body"))
    async with connect() as (session, _):
        result = await session.get_prompt("fetch", {"url": PAGE})
    assert wire(result) == {
        "description": PROMPT_DESCRIPTION,
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": f"{RAW_PREFIX_PLAIN}prompt body"},
            }
        ],
    }
    # The prompt is the manual path: robots.txt is never consulted.
    assert web.urls() == [PAGE]
    assert web.requests[0].headers["user-agent"] == DEFAULT_USER_AGENT_MANUAL


@pytest.mark.usefixtures("node_readability")
async def test_get_prompt_extracts_markdown(web: FakeWeb) -> None:
    web.add(PAGE, html(ARTICLE_HTML))
    async with connect() as (session, _):
        result = await session.get_prompt("fetch", {"url": PAGE})
    message = wire(result)["messages"][0]["content"]["text"]
    assert "[link](https://example.com/x)" in message


async def test_get_prompt_uses_custom_user_agent(web: FakeWeb) -> None:
    web.add(PAGE, plain("ok"))
    async with connect(custom_user_agent="MyBot") as (session, _):
        await session.get_prompt("fetch", {"url": PAGE})
    assert web.requests[0].headers["user-agent"] == "MyBot"


async def test_get_prompt_fetch_failure_is_a_prompt_message(web: FakeWeb) -> None:
    # A failed fetch is returned as a normal prompt result, not an error.
    web.add(PAGE, plain("gone", status=404))
    async with connect() as (session, _):
        result = await session.get_prompt("fetch", {"url": PAGE})
    assert wire(result) == {
        "description": PROMPT_DESCRIPTION,
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": f"Failed to fetch {PAGE} - status code 404",
                },
            }
        ],
    }


@pytest.mark.parametrize("arguments", [None, {}, {"other": "x"}])
async def test_get_prompt_without_url_is_a_jsonrpc_error(
    web: FakeWeb, arguments: dict[str, str] | None
) -> None:
    async with connect() as (session, _):
        with pytest.raises(MCPError) as excinfo:
            await session.get_prompt("fetch", arguments)
    assert wire(excinfo.value.error) == {
        "code": INVALID_PARAMS,
        "message": "URL is required",
    }
    assert web.requests == []


@pytest.mark.parametrize("arguments", [{"url": PAGE}, None])
async def test_get_prompt_with_unknown_name_is_a_jsonrpc_error(
    web: FakeWeb, arguments: dict[str, str] | None
) -> None:
    # The name is checked first, so an unknown prompt is reported as such
    # whether or not a URL was given, and nothing is fetched.
    web.add(PAGE, plain("ok"))
    async with connect() as (session, _):
        with pytest.raises(MCPError) as excinfo:
            await session.get_prompt("nope", arguments)
    assert wire(excinfo.value.error) == {
        "code": INVALID_PARAMS,
        "message": "Unknown prompt: nope",
    }
    assert web.requests == []


# ---------------------------------------------------------------------------
# Protocol era
# ---------------------------------------------------------------------------


async def test_server_discover_answers_the_2026_07_28_era() -> None:
    # #4853: serve() serves the 2026-07-28 era beside the 2025-11-25 handshake.
    # A `server/discover` carrying the per-request `_meta` envelope opens it.
    # Asserted on the raw JSON-RPC response, so the fields the 2026-07-28
    # spec requires on a result (resultType, ttlMs, cacheScope) are pinned as
    # the server sends them, not as a client model would default them. Era by
    # era behavior through a real client is in test_eras.py.
    #
    # Replaces #4851's test_modern_era_is_not_served, which pinned this request
    # being refused with -32601 "Method not found" until this issue landed.
    discover = JSONRPCRequest(
        jsonrpc="2.0",
        id=1,
        method="server/discover",
        params={
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    )
    response: SessionMessage | Exception | None = None
    async with create_client_server_memory_streams() as (
        (client_read, client_write),
        server_streams,
    ):

        @asynccontextmanager
        async def fake_stdio_server() -> AsyncIterator[Any]:
            yield server_streams

        with patch("mcp.server.mcpserver.server.stdio_server", fake_stdio_server):
            async with anyio.create_task_group() as tg:
                tg.start_soon(serve)
                await client_write.send(SessionMessage(discover))
                with anyio.fail_after(5):
                    response = await client_read.receive()
                tg.cancel_scope.cancel()

    assert isinstance(response, SessionMessage)
    assert response.message.model_dump(by_alias=True, exclude_none=True) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "capabilities": {
                "prompts": {"listChanged": False},
                "resources": {"listChanged": False, "subscribe": False},
                "tools": {"listChanged": False},
            },
            "supportedVersions": ["2026-07-28"],
            "resultType": "complete",
            "ttlMs": 0,
            "cacheScope": "private",
            "_meta": {
                "io.modelcontextprotocol/serverInfo": {
                    "name": "mcp-fetch",
                    "version": version("mcp-server-fetch"),
                }
            },
        },
    }
