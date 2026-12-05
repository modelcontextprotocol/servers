"""Protocol-level tests for how a fetched body is decoded and a robots.txt read.

These cover three things a robots.txt or page body may carry: a byte order
mark ahead of a robots.txt's first line, a header charset that names a Python
codec which is not a web text encoding, and a robots.txt whose groups would
cost the parser more than ``ROBOTS_MAX_AGENT_RULE_PAIRS`` allows. They drive
the real server through an MCP client (``harness.connect``) with HTTP served
by ``harness.FakeWeb``; the bound's counter is also tested directly, since its
edges are easier to read as numbers, and against what Protego actually stores
for a seeded spread of files built from lines on the edges of its grammar.
"""

from __future__ import annotations

import codecs
import random

import httpx
import pytest
from mcp.types import CallToolResult
from protego import Protego

from mcp_server_fetch.server import (
    ROBOTS_MAX_AGENT_RULE_PAIRS,
    robots_txt_agent_rule_pairs,
)

from .harness import FakeWeb, connect

PAGE = "https://example.com/page"
ROBOTS = "https://example.com/robots.txt"
RULES = "User-agent: *\nDisallow: /page\n"
DISALLOWED = "specifies that autonomous fetching of this page is not allowed"
TOO_COMPLEX = f"The sites robots.txt ({ROBOTS}) is too complex to evaluate"


def response(body: bytes, content_type: str) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": content_type})


def texts(result: CallToolResult) -> tuple[bool, str]:
    data = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    return data.get("isError", False), "".join(c["text"] for c in data["content"])


async def call(web: FakeWeb, robots: httpx.Response) -> tuple[bool, str]:
    web.add(ROBOTS, robots)
    web.add(PAGE, response(b"the page", "text/plain"))
    async with connect() as (session, _):
        return texts(await session.call_tool("fetch", {"url": PAGE}))


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (codecs.BOM_UTF8 + RULES.encode(), "text/plain"),
        (codecs.BOM_UTF8 + RULES.encode(), "text/plain; charset=utf-8"),
        (codecs.BOM_UTF16_LE + RULES.encode("utf-16-le"), "text/plain"),
        (codecs.BOM_UTF16_BE + RULES.encode("utf-16-be"), "text/plain"),
        (codecs.BOM_UTF16_LE + RULES.encode("utf-16-le"), "text/plain; charset=utf-16"),
    ],
    ids=["utf-8", "utf-8-header", "utf-16-le", "utf-16-be", "utf-16-header"],
)
async def test_a_robots_txt_opening_with_a_byte_order_mark_is_honored(
    web: FakeWeb, body: bytes, content_type: str
) -> None:
    is_error, text = await call(web, response(body, content_type))
    assert is_error and DISALLOWED in text
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    "codec", ["punycode", "idna", "unicode-escape", "raw-unicode-escape"]
)
async def test_a_robots_txt_header_charset_that_is_no_text_encoding_reads_as_utf_8(
    web: FakeWeb, codec: str
) -> None:
    robots = response(RULES.encode(), f"text/plain; charset={codec}")
    is_error, text = await call(web, robots)
    assert is_error and DISALLOWED in text
    assert web.urls() == [ROBOTS]


@pytest.mark.parametrize(
    "codec", ["punycode", "idna", "unicode-escape", "raw-unicode-escape"]
)
async def test_a_page_header_charset_that_is_no_text_encoding_reads_as_utf_8(
    web: FakeWeb, codec: str
) -> None:
    body = "Grüße aus Köln\n"
    web.add(ROBOTS, httpx.Response(404))
    web.add(PAGE, response(body.encode(), f"text/plain; charset={codec}"))
    async with connect() as (session, _):
        is_error, text = texts(await session.call_tool("fetch", {"url": PAGE}))
    assert not is_error
    assert text.endswith(body)


async def test_a_robots_txt_past_the_bound_is_refused_without_parsing(
    web: FakeWeb,
) -> None:
    # One group naming 1,100 agents over 1,000 rules, none of which matches
    # this server or its page: parsed, it would allow the fetch.
    agents = "".join(f"User-agent: bot{i}\n" for i in range(1100))
    rules = "".join(f"Disallow: /other{i}\n" for i in range(1000))
    is_error, text = await call(web, response((agents + rules).encode(), "text/plain"))
    assert is_error and TOO_COMPLEX in text
    assert web.urls() == [ROBOTS]


async def test_a_robots_txt_of_user_agents_alone_past_the_bound_is_refused(
    web: FakeWeb,
) -> None:
    # One group naming 1,100 agents and no rules: parsed, it would allow
    # the fetch.
    agents = "".join(f"User-agent: bot{i}\n" for i in range(1100))
    is_error, text = await call(web, response(agents.encode(), "text/plain"))
    assert is_error and TOO_COMPLEX in text
    assert web.urls() == [ROBOTS]


async def test_a_large_robots_txt_of_many_small_groups_is_parsed(
    web: FakeWeb,
) -> None:
    # 2,000 one-agent groups and a long group for everyone else: a big file
    # that costs the parser little, so its rules are read and honored.
    groups = "".join(f"User-agent: bot{i}\nDisallow: /\n" for i in range(2000))
    everyone = "User-agent: *\n" + "".join(f"Disallow: /p{i}\n" for i in range(5000))
    robots = response((groups + everyone + "Disallow: /page\n").encode(), "text/plain")
    is_error, text = await call(web, robots)
    assert is_error and DISALLOWED in text
    assert robots_txt_agent_rule_pairs(groups + everyone) < ROBOTS_MAX_AGENT_RULE_PAIRS


@pytest.mark.parametrize(
    ("robot_txt", "pairs"),
    [
        # Each user agent line counts one per agent already in its group,
        # and each rule line two per agent of its group.
        ("User-agent: a\nUser-agent: b\nDisallow: /x\nAllow: /y", 1 + 2 * 2 + 2 * 2),
        # A Disallow line ends the group at the next User-agent line.
        ("User-agent: a\nDisallow: /x\nUser-agent: b\nDisallow: /y", 2 + 2),
        # A Sitemap line does not end a group in Protego, so it does not here.
        ("User-agent: a\nSitemap: /s\nUser-agent: b\nDisallow: /x", 2 + 1 + 2 * 2),
        # A rule holding "agent" is also counted as an agent, erring high,
        # and does not end the group either.
        ("User-agent: a\nDisallow: /agent\nDisallow: /x", 2 + 2 * 2),
        (
            (
                "User-agent: a\nUser-agent: b\nDisallow: /x\nSitemap: /agent\n"
                "Disallow: /y\nDisallow: /z"
            ),
            1 + 2 * 2 + 2 * 2 + 3 * 2 + 3 * 2,
        ),
        # A group of user agents alone still counts, repeated names included.
        ("User-agent: a\nUser-agent: b\nUser-agent: a\nUser-agent: b", 1 + 2 + 3),
        # A "$" doubles what a rule line may store.
        ("User-agent: a\nAllow: $/q/index.html", 4),
        # A wildcard agent is filed twice by Protego, with and without the *.
        ("User-agent: bot*\nDisallow: /x", 2 * 2),
        # Comments and blank lines count for nothing.
        ("# User-agent: a\n\nUser-agent: b # agent\nDisallow: /x", 2),
    ],
)
def test_the_pair_count(robot_txt: str, pairs: int) -> None:
    assert robots_txt_agent_rule_pairs(robot_txt) == pairs
    assert pairs >= stored_rules(robot_txt)


def stored_rules(robot_txt: str) -> int:
    """The rules Protego actually stores for ``robot_txt``, across all agents."""
    parser = Protego.parse(robot_txt)
    return sum(len(rule_set._rules) for rule_set in parser._user_agents.values())


# Lines chosen to sit on the edges of Protego's grouping and rule filing:
# user agent fields in every form it reads, rules and other directives that
# mention "agent", site-wide directives, empty values, comments, and values
# that make it store more than one rule.
FUZZ_LINES = [
    "User-agent: a",
    "User-agent: b*",
    "useragent: c",
    "User agent: d",
    "User agent e",
    "User-agent f",
    "User-Agent:",
    "Disallow: /x",
    "Disallow: /agent",
    "Disallow:",
    "Disallow /y",
    "Allow: /z",
    "Allow: /r/index.html",
    "Allow: $/q/index.html",
    "Allow: /p/%69ndex.html$",
    "Disallow: /d$",
    "Crawl-delay: agent",
    "Crawl-delay: 5",
    "Sitemap: /agent",
    "Host: example.com",
    "Foo: agent",
    "# User-agent: g",
    "Disallow: /h # agent",
    "",
]


def test_the_pair_count_never_falls_below_what_protego_stores() -> None:
    rng = random.Random(20261204)
    for _ in range(2000):
        robot_txt = "\n".join(rng.choices(FUZZ_LINES, k=rng.randint(1, 40)))
        assert robots_txt_agent_rule_pairs(robot_txt) >= stored_rules(robot_txt), (
            robot_txt
        )
