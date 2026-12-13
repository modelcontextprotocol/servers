# Protocol-level tests for mcp-server-time, driven through the MCP protocol
# in-process (#4855, #5174).
#
# Each test runs the real `serve()` coroutine with the SDK's `stdio_server`
# swapped for an in-memory stream pair, and talks to it with a real
# `ClientSession`. That exercises what a client actually sees: `MCPServer`'s
# argument validation, the `isError` results a tool's `ToolError` becomes,
# the JSON-RPC error for an unknown tool, the advertised tool schemas and the
# initialize handshake. The pure helpers in `server.py` are covered directly
# in `test_server.py`.
#
# Assertions compare wire JSON (`model_dump(by_alias=True, mode="json")`)
# rather than SDK attribute names wherever practical.
#
# Time is frozen with `frozen_at()`, which swaps the server module's
# `datetime` for a subclass whose `now()` returns a fixed instant. freezegun is
# not used here: its fake `now(tz)` drops `fold`, so during a fall-back hour it
# reports the first occurrence's offset for an instant in the second (it would
# claim 01:30 UTC on 2024-10-27 is 01:30+01:00 in London).

import json
import zoneinfo
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, tzinfo
from importlib.metadata import version
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import INVALID_PARAMS, JSONRPCRequest
from pydantic import BaseModel

from mcp_server_time.server import known_timezones, serve


@contextmanager
def frozen_at(instant: str) -> Iterator[None]:
    """Make `datetime.now()` inside the server return `instant`."""
    timestamp = datetime.fromisoformat(instant).timestamp()

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None):
            return cls.fromtimestamp(timestamp, tz)

    with patch("mcp_server_time.server.datetime", FrozenDatetime):
        yield


def wire(model: BaseModel) -> Any:
    """Serialize an SDK model the way it travels over the wire."""
    # exclude_unset: SDK v2 result models default fields the 2025-11-25 wire
    # does not carry (resultType, ttlMs, cacheScope), so only what the server
    # actually sent is compared.
    return model.model_dump(
        by_alias=True, mode="json", exclude_none=True, exclude_unset=True
    )


@asynccontextmanager
async def serving(
    local_timezone: str | None = "Europe/Warsaw",
) -> AsyncIterator[ClientSession]:
    """Run `serve()` over in-memory streams and yield a not-yet-initialized client."""
    async with create_client_server_memory_streams() as (
        client_streams,
        server_streams,
    ):

        @asynccontextmanager
        async def fake_stdio_server():
            yield server_streams

        with patch("mcp.server.mcpserver.server.stdio_server", fake_stdio_server):
            async with anyio.create_task_group() as tg:
                tg.start_soon(serve, local_timezone)
                async with ClientSession(*client_streams) as session:
                    yield session
                tg.cancel_scope.cancel()


@asynccontextmanager
async def connected(
    local_timezone: str | None = "Europe/Warsaw",
) -> AsyncIterator[ClientSession]:
    """Run `serve()` in-process and yield an initialized client."""
    async with serving(local_timezone) as session:
        await session.initialize()
        yield session


async def call(session: ClientSession, name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool and return the wire form of its result."""
    return wire(await session.call_tool(name, arguments))


async def call_json(
    session: ClientSession, name: str, arguments: dict[str, Any]
) -> Any:
    """Call a tool that succeeds and return the JSON object in its text block."""
    result = await call(session, name, arguments)
    assert result["isError"] is False, result
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"])


def error_result(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def tool_error(tool: str, message: str) -> dict[str, Any]:
    """A `ToolError` the tool raised, as the client receives it."""
    return error_result(f"Error executing tool {tool}: {message}")


def assert_validation_error(result: dict[str, Any], tool: str, *needles: str) -> None:
    """An argument `MCPServer` rejected against the tool's signature.

    The text is pydantic's, so only its stable parts are pinned: the tool, the
    argument and the reason.
    """
    assert result["isError"] is True, result
    assert len(result["content"]) == 1
    text = result["content"][0]["text"]
    assert text.startswith(
        f"Error executing tool {tool}: 1 validation error for {tool}Arguments\n"
    ), text
    for needle in needles:
        assert needle in text, (needle, text)


# ---------------------------------------------------------------------------
# Initialize handshake
# ---------------------------------------------------------------------------


async def test_initialize_reports_server_info_and_capabilities() -> None:
    async with serving("UTC") as session:
        init = wire(await session.initialize())

    # #360: serverInfo.version is mcp-server-time's own version (from
    # pyproject.toml via the installed metadata), not the `mcp` SDK's.
    assert init["serverInfo"] == {
        "name": "mcp-time",
        "version": version("mcp-server-time"),
    }
    assert init["serverInfo"]["version"] != version("mcp")
    # MCPServer serves prompts/list and resources/list for every server, so
    # both are advertised even though this one registers neither (both lists
    # are empty). No logging. Nothing claims listChanged: the tools are fixed.
    assert init["capabilities"] == {
        "prompts": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
        "tools": {"listChanged": False},
    }
    assert "instructions" not in init


# ---------------------------------------------------------------------------
# tools/list
# ---------------------------------------------------------------------------

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


TIME_RESULT_SCHEMA = {
    "type": "object",
    "title": "TimeResult",
    "properties": {
        "timezone": {"title": "Timezone", "type": "string"},
        "datetime": {"title": "Datetime", "type": "string"},
        "day_of_week": {"title": "Day Of Week", "type": "string"},
        "is_dst": {"title": "Is Dst", "type": "boolean"},
    },
    "required": ["timezone", "datetime", "day_of_week", "is_dst"],
}


def expected_tools(local_tz: str) -> list[dict[str, Any]]:
    # Names, descriptions, argument names, required sets and annotations are
    # the published interface and do not change with the move to MCPServer
    # (#5174). MCPServer adds a `title` to each input schema and property, and
    # an `outputSchema` derived from the result model.
    return [
        {
            "name": "get_current_time",
            "description": "Get current time in a specific timezone",
            "inputSchema": {
                "type": "object",
                "title": "get_current_timeArguments",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "title": "Timezone",
                        "description": (
                            "IANA timezone name (e.g., 'America/New_York', "
                            "'Europe/London'). Optional: defaults to the "
                            f"server's local timezone, '{local_tz}', when omitted."
                        ),
                        "default": local_tz,
                    }
                },
            },
            "outputSchema": TIME_RESULT_SCHEMA,
            "annotations": READ_ONLY_ANNOTATIONS,
        },
        {
            "name": "convert_time",
            "description": "Convert time between timezones",
            "inputSchema": {
                "type": "object",
                "title": "convert_timeArguments",
                "properties": {
                    "source_timezone": {
                        "type": "string",
                        "title": "Source Timezone",
                        "description": (
                            "Source IANA timezone name (e.g., 'America/New_York', "
                            "'Europe/London'). Optional: defaults to the "
                            f"server's local timezone, '{local_tz}', when omitted."
                        ),
                        "default": local_tz,
                    },
                    "time": {
                        "type": "string",
                        "title": "Time",
                        "description": (
                            "Time to convert in 24-hour format: HH:MM, HH:MM:SS "
                            "or HH:MM:SS.ffffff (1 to 6 fractional digits)"
                        ),
                    },
                    "target_timezone": {
                        "type": "string",
                        "title": "Target Timezone",
                        "description": (
                            "Target IANA timezone name (e.g., 'Asia/Tokyo', "
                            "'America/San_Francisco'). Optional: defaults to the "
                            f"server's local timezone, '{local_tz}', when omitted."
                        ),
                        "default": local_tz,
                    },
                    "date": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "title": "Date",
                        "description": (
                            "Calendar date of the time in the source timezone, "
                            "as YYYY-MM-DD (e.g., '2027-03-15'). Optional: "
                            "defaults to the current date in the source timezone "
                            "when omitted. Set it when the time is on another "
                            "day, since UTC offsets change with daylight saving."
                        ),
                        "default": None,
                    },
                },
                "required": ["time"],
            },
            "outputSchema": {
                "type": "object",
                "title": "TimeConversionResult",
                "properties": {
                    "source": {"$ref": "#/$defs/TimeResult"},
                    "target": {"$ref": "#/$defs/TimeResult"},
                    "time_difference": {"title": "Time Difference", "type": "string"},
                    "later_occurrence": {
                        "anyOf": [
                            {"$ref": "#/$defs/LaterOccurrence"},
                            {"type": "null"},
                        ],
                        "default": None,
                        "description": (
                            "Set only when the source time occurs twice on this "
                            "date because a clock change repeats it (a DST "
                            "fall-back): the same conversion at its second "
                            "occurrence. source and target are the first."
                        ),
                    },
                },
                "required": ["source", "target", "time_difference"],
                "$defs": {
                    "LaterOccurrence": {
                        "type": "object",
                        "title": "LaterOccurrence",
                        "description": (
                            "The second reading of an ambiguous source time (#5196)."
                        ),
                        "properties": {
                            "note": {"title": "Note", "type": "string"},
                            "source": {"$ref": "#/$defs/TimeResult"},
                            "target": {"$ref": "#/$defs/TimeResult"},
                            "time_difference": {
                                "title": "Time Difference",
                                "type": "string",
                            },
                        },
                        "required": ["note", "source", "target", "time_difference"],
                    },
                    "TimeResult": TIME_RESULT_SCHEMA,
                },
            },
            "annotations": READ_ONLY_ANNOTATIONS,
        },
        {
            "name": "get_time_ago",
            "description": (
                "Get the time a given number of days, hours, minutes and seconds "
                "ago in a specific timezone"
            ),
            "inputSchema": {
                "type": "object",
                "title": "get_time_agoArguments",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "title": "Timezone",
                        "default": local_tz,
                        "description": (
                            "IANA timezone name (e.g., 'America/New_York', "
                            "'Europe/London'). Optional: defaults to the server's "
                            f"local timezone, '{local_tz}', when omitted."
                        ),
                    },
                    **{
                        f"{unit}_ago": {
                            "type": "integer",
                            "title": f"{unit.capitalize()} Ago",
                            "default": 0,
                            "minimum": 0,
                            "description": f"Whole {unit} before now",
                        }
                        for unit in ("days", "hours", "minutes", "seconds")
                    },
                },
            },
            "outputSchema": TIME_RESULT_SCHEMA,
            "annotations": READ_ONLY_ANNOTATIONS,
        },
    ]


async def test_list_tools_with_local_timezone_override() -> None:
    async with connected("Europe/Warsaw") as session:
        result = wire(await session.list_tools())
    # No tool title, icons or pagination cursor.
    assert result == {"tools": expected_tools("Europe/Warsaw")}


async def test_list_tools_uses_detected_local_timezone() -> None:
    with patch("mcp_server_time.server.get_localzone_name", return_value="Asia/Tokyo"):
        async with connected(None) as session:
            result = wire(await session.list_tools())
    assert result == {"tools": expected_tools("Asia/Tokyo")}


async def test_list_tools_falls_back_to_utc_when_local_timezone_unknown() -> None:
    with patch("mcp_server_time.server.get_localzone_name", return_value=None):
        async with connected(None) as session:
            result = wire(await session.list_tools())
    assert result == {"tools": expected_tools("UTC")}


async def test_empty_local_timezone_override_is_treated_as_absent() -> None:
    # `--local-timezone ""` is falsy, so detection runs instead.
    with patch(
        "mcp_server_time.server.get_localzone_name", return_value="Africa/Cairo"
    ):
        async with connected("") as session:
            result = wire(await session.list_tools())
    assert result == {"tools": expected_tools("Africa/Cairo")}


@pytest.mark.parametrize(
    "local_timezone",
    [
        "Not/AZone",  # unknown name: ZoneInfoNotFoundError
        "America",  # a tzdata directory, not a zone: OSError
        "../etc/passwd",  # outside TZPATH: ValueError
        "europe/warsaw",  # not the exact key, on any filesystem (#5060)
    ],
)
async def test_invalid_local_timezone_fails_before_the_transport_opens(
    local_timezone: str,
) -> None:
    # An invalid `--local-timezone` stops `serve()` before stdio is opened,
    # with a one-line message naming the value and a non-zero exit, rather
    # than a traceback (#5001). A `SystemExit` whose code is a string prints
    # that string to stderr and exits 1.
    def unexpected_stdio_server():
        raise AssertionError("stdio_server must not be reached")

    with (
        patch("mcp.server.mcpserver.server.stdio_server", unexpected_stdio_server),
        pytest.raises(SystemExit) as exit_info,
    ):
        await serve(local_timezone)
    assert exit_info.value.code == (
        f"Error: invalid --local-timezone {local_timezone!r}: "
        "not a known IANA timezone name"
    )


# ---------------------------------------------------------------------------
# tools/call get_current_time
# ---------------------------------------------------------------------------


async def test_get_current_time_wire_result() -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call(session, "get_current_time", {"timezone": "UTC"})
    # The result model as structuredContent, and the same object as indented
    # JSON in one text block for a client that does not read structured output.
    expected = {
        "timezone": "UTC",
        "datetime": "2024-01-01T12:00:00+00:00",
        "day_of_week": "Monday",
        "is_dst": False,
    }
    assert result == {
        "content": [{"type": "text", "text": json.dumps(expected, indent=2)}],
        "structuredContent": expected,
        "isError": False,
    }


@pytest.mark.parametrize(
    "instant,timezone,expected_datetime,day_of_week,is_dst",
    [
        # Northern hemisphere, winter and summer.
        (
            "2024-01-01 12:00:00+00:00",
            "Europe/Warsaw",
            "2024-01-01T13:00:00+01:00",
            "Monday",
            False,
        ),
        (
            "2024-07-01 12:00:00+00:00",
            "Europe/Warsaw",
            "2024-07-01T14:00:00+02:00",
            "Monday",
            True,
        ),
        (
            "2024-01-01 12:00:00+00:00",
            "America/New_York",
            "2024-01-01T07:00:00-05:00",
            "Monday",
            False,
        ),
        # Southern hemisphere: DST in January.
        (
            "2024-01-01 12:00:00+00:00",
            "Australia/Sydney",
            "2024-01-01T23:00:00+11:00",
            "Monday",
            True,
        ),
        (
            "2024-07-01 12:00:00+00:00",
            "Australia/Sydney",
            "2024-07-01T22:00:00+10:00",
            "Monday",
            False,
        ),
        # US spring-forward: the last second of EST, then the first of EDT.
        (
            "2024-03-10 06:59:59+00:00",
            "America/New_York",
            "2024-03-10T01:59:59-05:00",
            "Sunday",
            False,
        ),
        (
            "2024-03-10 07:00:00+00:00",
            "America/New_York",
            "2024-03-10T03:00:00-04:00",
            "Sunday",
            True,
        ),
        # UK fall-back: 01:00 local happens twice, once in BST then in GMT.
        (
            "2024-10-27 00:30:00+00:00",
            "Europe/London",
            "2024-10-27T01:30:00+01:00",
            "Sunday",
            True,
        ),
        (
            "2024-10-27 01:30:00+00:00",
            "Europe/London",
            "2024-10-27T01:30:00+00:00",
            "Sunday",
            False,
        ),
        # Half-hour DST shift and a 45-minute standard offset.
        (
            "2024-01-01 12:00:00+00:00",
            "Australia/Lord_Howe",
            "2024-01-01T23:00:00+11:00",
            "Monday",
            True,
        ),
        (
            "2024-01-01 12:00:00+00:00",
            "Asia/Kathmandu",
            "2024-01-01T17:45:00+05:45",
            "Monday",
            False,
        ),
        # Date line: already the next day.
        (
            "2024-01-01 12:00:00+00:00",
            "Pacific/Kiritimati",
            "2024-01-02T02:00:00+14:00",
            "Tuesday",
            False,
        ),
        # Behind UTC: still the previous day.
        (
            "2024-01-01 05:00:00+00:00",
            "Pacific/Pago_Pago",
            "2023-12-31T18:00:00-11:00",
            "Sunday",
            False,
        ),
        # Non-region keys that ZoneInfo also accepts.
        (
            "2024-07-01 12:00:00+00:00",
            "UTC",
            "2024-07-01T12:00:00+00:00",
            "Monday",
            False,
        ),
        (
            "2024-07-01 12:00:00+00:00",
            "Etc/GMT+5",
            "2024-07-01T07:00:00-05:00",
            "Monday",
            False,
        ),
        (
            "2024-07-01 12:00:00+00:00",
            "EST5EDT",
            "2024-07-01T08:00:00-04:00",
            "Monday",
            True,
        ),
    ],
)
async def test_get_current_time_across_zones_and_dst(
    instant: str,
    timezone: str,
    expected_datetime: str,
    day_of_week: str,
    is_dst: bool,
) -> None:
    async with connected() as session:
        with frozen_at(instant):
            result = await call_json(
                session, "get_current_time", {"timezone": timezone}
            )
    assert result == {
        "timezone": timezone,
        "datetime": expected_datetime,
        "day_of_week": day_of_week,
        "is_dst": is_dst,
    }


async def test_get_current_time_echoes_the_requested_name_not_a_canonical_one() -> None:
    # Aliases resolve, but the reply echoes what the client sent.
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(
                session, "get_current_time", {"timezone": "US/Eastern"}
            )
    assert result["timezone"] == "US/Eastern"
    assert result["datetime"] == "2024-01-01T07:00:00-05:00"


async def test_get_current_time_ignores_extra_arguments() -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(
                session, "get_current_time", {"timezone": "UTC", "extra": 1}
            )
    assert result["datetime"] == "2024-01-01T12:00:00+00:00"


async def test_get_current_time_does_not_default_an_empty_timezone() -> None:
    # Only an omitted timezone takes the local default (#2853). An explicitly
    # empty one is a mistake, reported as missing rather than guessed at.
    async with connected("Europe/Warsaw") as session:
        result = await call(session, "get_current_time", {"timezone": ""})
    assert result == tool_error(
        "get_current_time", "Missing required argument: timezone"
    )


async def test_get_current_time_defaults_to_the_local_timezone() -> None:
    # An omitted timezone is the server's local one (#2853): the
    # --local-timezone override here.
    async with connected("Asia/Kolkata") as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(session, "get_current_time", {})
    assert result == {
        "timezone": "Asia/Kolkata",
        "datetime": "2024-01-01T17:30:00+05:30",
        "day_of_week": "Monday",
        "is_dst": False,
    }


async def test_get_current_time_defaults_to_the_detected_local_timezone() -> None:
    # With no --local-timezone, the default is the detected zone, the same one
    # the argument's description names.
    with patch("mcp_server_time.server.get_localzone_name", return_value="Asia/Tokyo"):
        async with connected(None) as session:
            with frozen_at("2024-01-01 12:00:00+00:00"):
                result = await call_json(session, "get_current_time", {})
    assert result["timezone"] == "Asia/Tokyo"
    assert result["datetime"] == "2024-01-01T21:00:00+09:00"


@pytest.mark.parametrize(
    "arguments,source,target",
    [
        # Either timezone, or both, may be omitted (#2853); each omitted one
        # is the local timezone, Europe/Warsaw here.
        (
            {"time": "12:00", "target_timezone": "Asia/Tokyo"},
            ("Europe/Warsaw", "2024-01-01T12:00:00+01:00"),
            ("Asia/Tokyo", "2024-01-01T20:00:00+09:00"),
        ),
        (
            {"source_timezone": "Asia/Tokyo", "time": "12:00"},
            ("Asia/Tokyo", "2024-01-01T12:00:00+09:00"),
            ("Europe/Warsaw", "2024-01-01T04:00:00+01:00"),
        ),
        (
            {"time": "12:00"},
            ("Europe/Warsaw", "2024-01-01T12:00:00+01:00"),
            ("Europe/Warsaw", "2024-01-01T12:00:00+01:00"),
        ),
    ],
)
async def test_convert_time_defaults_omitted_timezones_to_the_local_timezone(
    arguments: dict[str, Any],
    source: tuple[str, str],
    target: tuple[str, str],
) -> None:
    async with connected("Europe/Warsaw") as session:
        with frozen_at("2024-01-01 06:00:00+00:00"):
            result = await call_json(session, "convert_time", arguments)
    assert (result["source"]["timezone"], result["source"]["datetime"]) == source
    assert (result["target"]["timezone"], result["target"]["datetime"]) == target


@pytest.mark.parametrize(
    "arguments,needles",
    [
        # Rejected by MCPServer against the tool's signature, before it runs.
        # An omitted timezone is not an error: it defaults (#2853).
        ({"timezone": 5}, ["timezone\n  Input should be a valid string"]),
        ({"timezone": None}, ["timezone\n  Input should be a valid string"]),
    ],
)
async def test_get_current_time_argument_validation(
    arguments: dict[str, Any], needles: list[str]
) -> None:
    async with connected() as session:
        result = await call(session, "get_current_time", arguments)
    assert_validation_error(result, "get_current_time", *needles)


@pytest.mark.parametrize(
    "arguments,message",
    [
        # Raised by the tool as a ToolError.
        ({"timezone": ""}, "Missing required argument: timezone"),
        (
            {"timezone": "Invalid/Timezone"},
            "Invalid timezone: 'Invalid/Timezone' is not a known IANA timezone name",
        ),
        (
            {"timezone": "europe/warsaw"},
            "Invalid timezone: 'europe/warsaw' is not a known IANA timezone name",
        ),
        (
            {"timezone": "../etc/passwd"},
            "Invalid timezone: '../etc/passwd' is not a known IANA timezone name",
        ),
        (
            {"timezone": "/etc/localtime"},
            "Invalid timezone: '/etc/localtime' is not a known IANA timezone name",
        ),
        # A tzdata directory, not a zone: zoneinfo's OSError quotes the host's
        # absolute path to it, which must not reach the client (#5559).
        (
            {"timezone": "America"},
            "Invalid timezone: 'America' is not a known IANA timezone name",
        ),
    ],
)
async def test_get_current_time_errors(arguments: dict[str, Any], message: str) -> None:
    async with connected() as session:
        result = await call(session, "get_current_time", arguments)
    assert result == tool_error("get_current_time", message)


# ---------------------------------------------------------------------------
# tools/call convert_time
# ---------------------------------------------------------------------------


async def test_convert_time_wire_result() -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 00:00:00+00:00"):
            result = await call(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/Warsaw",
                    "time": "12:00",
                    "target_timezone": "Asia/Tokyo",
                },
            )
    expected = {
        "source": {
            "timezone": "Europe/Warsaw",
            "datetime": "2024-01-01T12:00:00+01:00",
            "day_of_week": "Monday",
            "is_dst": False,
        },
        "target": {
            "timezone": "Asia/Tokyo",
            "datetime": "2024-01-01T20:00:00+09:00",
            "day_of_week": "Monday",
            "is_dst": False,
        },
        "time_difference": "+8.0h",
        # Only an ambiguous source time sets it (#5196).
        "later_occurrence": None,
    }
    assert result == {
        "content": [{"type": "text", "text": json.dumps(expected, indent=2)}],
        "structuredContent": expected,
        "isError": False,
    }


@pytest.mark.parametrize(
    "instant,source,time,target,source_dt,target_dt,target_dst,difference",
    [
        # Whole-hour differences carry one decimal place.
        (
            "2024-01-01 00:00:00+00:00",
            "Europe/London",
            "12:00",
            "Europe/Warsaw",
            "2024-01-01T12:00:00+00:00",
            "2024-01-01T13:00:00+01:00",
            False,
            "+1.0h",
        ),
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "12:00",
            "UTC",
            "2024-01-01T12:00:00+00:00",
            "2024-01-01T12:00:00+00:00",
            False,
            "+0.0h",
        ),
        # Fractional differences are trimmed: +5.75h, +5.5h, -4.75h.
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "12:00",
            "Asia/Kathmandu",
            "2024-01-01T12:00:00+00:00",
            "2024-01-01T17:45:00+05:45",
            False,
            "+5.75h",
        ),
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "12:00",
            "Asia/Kolkata",
            "2024-01-01T12:00:00+00:00",
            "2024-01-01T17:30:00+05:30",
            False,
            "+5.5h",
        ),
        (
            "2024-01-01 00:00:00+00:00",
            "Asia/Kathmandu",
            "12:00",
            "Europe/Warsaw",
            "2024-01-01T12:00:00+05:45",
            "2024-01-01T07:15:00+01:00",
            False,
            "-4.75h",
        ),
        # The week Europe has left DST and the US has not.
        (
            "2024-10-28 00:00:00+00:00",
            "Europe/Warsaw",
            "12:00",
            "America/New_York",
            "2024-10-28T12:00:00+01:00",
            "2024-10-28T07:00:00-04:00",
            True,
            "-5.0h",
        ),
        # Crossing the date line moves the day forward.
        (
            "2024-01-01 00:00:00+00:00",
            "Europe/Warsaw",
            "23:00",
            "Pacific/Kiritimati",
            "2024-01-01T23:00:00+01:00",
            "2024-01-02T12:00:00+14:00",
            False,
            "+13.0h",
        ),
        # And backwards.
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "05:00",
            "Pacific/Pago_Pago",
            "2024-01-01T05:00:00+00:00",
            "2023-12-31T18:00:00-11:00",
            False,
            "-11.0h",
        ),
        # Single-digit hour and minute are accepted by strptime's %H:%M.
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "9:5",
            "UTC",
            "2024-01-01T09:05:00+00:00",
            "2024-01-01T09:05:00+00:00",
            False,
            "+0.0h",
        ),
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "00:00",
            "UTC",
            "2024-01-01T00:00:00+00:00",
            "2024-01-01T00:00:00+00:00",
            False,
            "+0.0h",
        ),
        (
            "2024-01-01 00:00:00+00:00",
            "UTC",
            "23:59",
            "UTC",
            "2024-01-01T23:59:00+00:00",
            "2024-01-01T23:59:00+00:00",
            False,
            "+0.0h",
        ),
    ],
)
async def test_convert_time_offsets(
    instant: str,
    source: str,
    time: str,
    target: str,
    source_dt: str,
    target_dt: str,
    target_dst: bool,
    difference: str,
) -> None:
    async with connected() as session:
        with frozen_at(instant):
            result = await call_json(
                session,
                "convert_time",
                {"source_timezone": source, "time": time, "target_timezone": target},
            )
    assert result["source"]["timezone"] == source
    assert result["source"]["datetime"] == source_dt
    assert result["target"]["timezone"] == target
    assert result["target"]["datetime"] == target_dt
    assert result["target"]["is_dst"] is target_dst
    assert result["time_difference"] == difference


@pytest.mark.parametrize(
    "time,source_dt,target_dt",
    [
        # Unchanged: HH:MM, and whole seconds, carry no fraction.
        ("07:15", "2027-03-15T07:15:00+00:00", "2027-03-15T16:15:00+09:00"),
        ("07:15:42", "2027-03-15T07:15:42+00:00", "2027-03-15T16:15:42+09:00"),
        ("07:15:42.000", "2027-03-15T07:15:42+00:00", "2027-03-15T16:15:42+09:00"),
        # Milliseconds when that is exact, however many digits were given.
        (
            "07:15:42.125",
            "2027-03-15T07:15:42.125+00:00",
            "2027-03-15T16:15:42.125+09:00",
        ),
        (
            "07:15:42.5",
            "2027-03-15T07:15:42.500+00:00",
            "2027-03-15T16:15:42.500+09:00",
        ),
        # Microseconds otherwise.
        (
            "07:15:42.125001",
            "2027-03-15T07:15:42.125001+00:00",
            "2027-03-15T16:15:42.125001+09:00",
        ),
        # Past midnight, the target is on the day after the source date.
        ("20:15", "2027-03-15T20:15:00+00:00", "2027-03-16T05:15:00+09:00"),
        ("20:15:42", "2027-03-15T20:15:42+00:00", "2027-03-16T05:15:42+09:00"),
        (
            "20:15:42.125",
            "2027-03-15T20:15:42.125+00:00",
            "2027-03-16T05:15:42.125+09:00",
        ),
    ],
)
async def test_convert_time_keeps_seconds_and_fractions(
    time: str, source_dt: str, target_dt: str
) -> None:
    # #5929
    async with connected() as session:
        with frozen_at("2027-03-15 12:00:00+00:00"):
            result = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "UTC",
                    "time": time,
                    "target_timezone": "Asia/Tokyo",
                },
            )
    assert result["source"]["datetime"] == source_dt
    assert result["target"]["datetime"] == target_dt


async def test_convert_time_keeps_fractions_in_both_occurrences() -> None:
    async with connected() as session:
        with frozen_at("2024-11-03 12:00:00+00:00"):
            result = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "America/New_York",
                    "time": "01:30:42.125",
                    "target_timezone": "UTC",
                },
            )
    assert result["source"]["datetime"] == "2024-11-03T01:30:42.125-04:00"
    assert result["target"]["datetime"] == "2024-11-03T05:30:42.125+00:00"
    later = result["later_occurrence"]
    assert later["source"]["datetime"] == "2024-11-03T01:30:42.125-05:00"
    assert later["target"]["datetime"] == "2024-11-03T06:30:42.125+00:00"
    assert "first at 2024-11-03T01:30:42.125-04:00" in later["note"]


@pytest.mark.parametrize(
    "time,exists",
    [
        ("01:59:59.999999", True),
        ("02:00:00.000001", False),
        ("02:59:59.999999", False),
        ("03:00:00.000001", True),
    ],
)
async def test_convert_time_skipped_hour_to_the_microsecond(
    time: str, exists: bool
) -> None:
    # 02:00 to 03:00 is skipped in New York on 2024-03-10.
    async with connected() as session:
        with frozen_at("2024-03-10 12:00:00+00:00"):
            result = await call(
                session,
                "convert_time",
                {
                    "source_timezone": "America/New_York",
                    "time": time,
                    "target_timezone": "UTC",
                },
            )
    if exists:
        source = result["structuredContent"]["source"]["datetime"]
        assert source.startswith(f"2024-03-10T{time}-0")
    else:
        assert result == tool_error(
            "convert_time",
            f"Invalid time: {time} does not exist in America/New_York on "
            "2024-03-10 (skipped by a clock change)",
        )


async def test_convert_time_gap_check_is_exact_on_a_far_date() -> None:
    # A float timestamp cannot hold microseconds this far from 1970, so a gap
    # check through one reports times that exist as skipped. The year is not
    # later because Windows' `fromtimestamp()`, which `frozen_at` uses, stops
    # at the year 3000.
    async with connected() as session:
        with frozen_at("2999-06-15 12:00:00+00:00"):
            for time in ("12:34:56.123457", "12:34:56.789013", "12:34:56.999999"):
                result = await call_json(
                    session,
                    "convert_time",
                    {
                        "source_timezone": "Asia/Tokyo",
                        "time": time,
                        "target_timezone": "UTC",
                    },
                )
                assert result["source"]["datetime"] == f"2999-06-15T{time}+09:00"


async def test_convert_time_anchors_to_today_in_the_source_timezone() -> None:
    # The date is "now" in the SOURCE timezone, not in UTC or the local zone.
    # At 2024-01-01 20:00 UTC it is already Jan 2 in Tokyo.
    async with connected() as session:
        with frozen_at("2024-01-01 20:00:00+00:00"):
            result = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "Asia/Tokyo",
                    "time": "09:00",
                    "target_timezone": "UTC",
                },
            )
    assert result["source"]["datetime"] == "2024-01-02T09:00:00+09:00"
    assert result["source"]["day_of_week"] == "Tuesday"
    assert result["target"]["datetime"] == "2024-01-02T00:00:00+00:00"


# The optional source date (#5914). Time stays frozen on 2024-01-01 in each of
# these, so a date that was ignored would show up as 2024-01-01 in the result.


async def convert_on(date: str | None, source: str, time: str, target: str) -> Any:
    """Call convert_time with a `date`, with today frozen at 2024-01-01."""
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            return await call(
                session,
                "convert_time",
                {
                    "source_timezone": source,
                    "time": time,
                    "target_timezone": target,
                    "date": date,
                },
            )


@pytest.mark.parametrize(
    "date,source_dt,source_dst,target_dt,difference",
    [
        # New York has changed to summer time and London has not yet.
        (
            "2027-03-15",
            "2027-03-15T09:30:00-04:00",
            True,
            "2027-03-15T13:30:00+00:00",
            "+4.0h",
        ),
        # The control, two days earlier: neither has changed.
        (
            "2027-03-13",
            "2027-03-13T09:30:00-05:00",
            False,
            "2027-03-13T14:30:00+00:00",
            "+5.0h",
        ),
        # An explicit null is the same as leaving the argument out: today.
        (
            None,
            "2024-01-01T09:30:00-05:00",
            False,
            "2024-01-01T14:30:00+00:00",
            "+5.0h",
        ),
    ],
)
async def test_convert_time_uses_the_offsets_of_the_given_date(
    date: str | None,
    source_dt: str,
    source_dst: bool,
    target_dt: str,
    difference: str,
) -> None:
    result = await convert_on(date, "America/New_York", "09:30", "Europe/London")
    assert result["isError"] is False, result
    data = result["structuredContent"]
    assert data["source"]["datetime"] == source_dt
    assert data["source"]["is_dst"] is source_dst
    assert data["target"]["datetime"] == target_dt
    assert data["target"]["is_dst"] is False
    assert data["time_difference"] == difference


async def test_convert_time_date_is_the_source_calendar_date() -> None:
    # 09:00 on the 15th in Tokyo is still the 14th in New York.
    result = await convert_on("2027-03-15", "Asia/Tokyo", "09:00", "America/New_York")
    data = result["structuredContent"]
    assert data["source"]["datetime"] == "2027-03-15T09:00:00+09:00"
    assert data["source"]["day_of_week"] == "Monday"
    assert data["target"]["datetime"] == "2027-03-14T20:00:00-04:00"
    assert data["target"]["day_of_week"] == "Sunday"


@pytest.mark.parametrize(
    "date,source,time",
    [
        ("2027-03-14", "America/New_York", "02:30"),
        # Samoa skipped the whole of 2011-12-30 by crossing the date line.
        ("2011-12-30", "Pacific/Apia", "12:00"),
    ],
)
async def test_convert_time_rejects_a_time_skipped_on_the_given_date(
    date: str, source: str, time: str
) -> None:
    assert await convert_on(date, source, time, "UTC") == tool_error(
        "convert_time",
        f"Invalid time: {time} does not exist in {source} on {date} "
        "(skipped by a clock change)",
    )


async def test_convert_time_reports_a_time_repeated_on_the_given_date() -> None:
    result = await convert_on("2027-11-07", "America/New_York", "01:30", "UTC")
    data = result["structuredContent"]
    assert data["source"]["datetime"] == "2027-11-07T01:30:00-04:00"
    assert data["target"]["datetime"] == "2027-11-07T05:30:00+00:00"
    later = data["later_occurrence"]
    assert later["source"]["datetime"] == "2027-11-07T01:30:00-05:00"
    assert later["target"]["datetime"] == "2027-11-07T06:30:00+00:00"
    assert "occurs twice in America/New_York on 2027-11-07" in later["note"]


@pytest.mark.parametrize(
    "date",
    [
        "",
        "tomorrow",
        "03/15/2027",
        # Forms strptime or a newer date.fromisoformat would accept.
        "2027-3-15",
        "20270315",
        "2027-W11-1",
        "2027-03-15T00:00:00",
        " 2027-03-15",
        "2027-03-15\n",
        "\uff12\uff10\uff12\uff17-03-15",
        # The right shape, but not on the calendar.
        "2027-02-29",
        "2027-13-01",
        "0000-01-01",
    ],
)
async def test_convert_time_rejects_bad_dates(date: str) -> None:
    assert await convert_on(date, "UTC", "12:00", "UTC") == tool_error(
        "convert_time",
        f"Invalid date: {date!r} is not a calendar date. Expected YYYY-MM-DD",
    )


async def test_convert_time_accepts_a_leap_day() -> None:
    result = await convert_on("2028-02-29", "UTC", "12:00", "UTC")
    assert (
        result["structuredContent"]["source"]["datetime"] == "2028-02-29T12:00:00+00:00"
    )


async def test_convert_time_rejects_a_date_that_is_not_a_string() -> None:
    async with connected() as session:
        result = await call(
            session, "convert_time", {"time": "12:00", "date": 20270315}
        )
    assert_validation_error(
        result, "convert_time", "date\n  Input should be a valid string"
    )


async def test_convert_time_checks_zones_then_time_then_date() -> None:
    result = await convert_on("nope", "Bad/Zone", "nope", "UTC")
    assert "Invalid timezone: 'Bad/Zone'" in result["content"][0]["text"]
    result = await convert_on("nope", "UTC", "nope", "UTC")
    assert "Invalid time format" in result["content"][0]["text"]


@pytest.mark.parametrize(
    "date,source,time,target",
    [
        # The instant is outside datetime's range in UTC.
        ("0001-01-01", "Asia/Tokyo", "00:00", "UTC"),
        ("9999-12-31", "America/New_York", "23:59", "UTC"),
        # It is in range in UTC, and outside it in the target zone.
        ("0001-01-01", "UTC", "00:00", "America/New_York"),
        ("9999-12-31", "UTC", "23:59", "Asia/Tokyo"),
        # Converting to the same zone still goes through UTC.
        ("9999-12-31", "America/New_York", "23:59", "America/New_York"),
    ],
)
async def test_convert_time_rejects_a_date_converting_out_of_range(
    date: str, source: str, time: str, target: str
) -> None:
    assert await convert_on(date, source, time, target) == tool_error(
        "convert_time",
        f"Invalid date: {time} on {date} in {source} cannot be converted to "
        f"{target} (years 1 to 9999 are supported)",
    )


@pytest.mark.parametrize("date", ["0001-01-01", "9999-12-31"])
async def test_convert_time_accepts_the_ends_of_the_range(date: str) -> None:
    # is_dst looks for the neighbouring periods past either end of the range.
    result = await convert_on(date, "Europe/London", "12:00", "Europe/Dublin")
    assert result["isError"] is False, result
    assert result["structuredContent"]["source"]["datetime"].startswith(date)


# A given date together with seconds and fractions (#5914 with #5929).


@pytest.mark.parametrize(
    "date,source,time,source_dt,target_dt",
    [
        (
            "2027-03-15",
            "America/New_York",
            "09:30:15.125",
            "2027-03-15T09:30:15.125-04:00",
            "2027-03-15T13:30:15.125+00:00",
        ),
        # The last microsecond before the skipped hour.
        (
            "2027-03-14",
            "America/New_York",
            "01:59:59.999999",
            "2027-03-14T01:59:59.999999-05:00",
            "2027-03-14T06:59:59.999999+00:00",
        ),
        # Too far from 1970 for a float timestamp to hold the microseconds.
        (
            "9998-07-01",
            "Asia/Tokyo",
            "12:34:56.123457",
            "9998-07-01T12:34:56.123457+09:00",
            "9998-07-01T03:34:56.123457+00:00",
        ),
        # The last instant `datetime` can hold.
        (
            "9999-12-31",
            "UTC",
            "23:59:59.999999",
            "9999-12-31T23:59:59.999999+00:00",
            "9999-12-31T23:59:59.999999+00:00",
        ),
    ],
)
async def test_convert_time_keeps_fractions_on_a_given_date(
    date: str, source: str, time: str, source_dt: str, target_dt: str
) -> None:
    result = await convert_on(date, source, time, "UTC")
    assert result["isError"] is False, result
    assert result["structuredContent"]["source"]["datetime"] == source_dt
    assert result["structuredContent"]["target"]["datetime"] == target_dt


async def test_convert_time_rejects_a_fraction_skipped_on_the_given_date() -> None:
    result = await convert_on(
        "2027-03-14", "America/New_York", "02:59:59.999999", "UTC"
    )
    assert result == tool_error(
        "convert_time",
        "Invalid time: 02:59:59.999999 does not exist in America/New_York on "
        "2027-03-14 (skipped by a clock change)",
    )


async def test_convert_time_keeps_fractions_repeated_on_the_given_date() -> None:
    result = await convert_on("2027-11-07", "America/New_York", "01:30:15.5", "UTC")
    data = result["structuredContent"]
    assert data["target"]["datetime"] == "2027-11-07T05:30:15.500+00:00"
    later = data["later_occurrence"]
    assert later["source"]["datetime"] == "2027-11-07T01:30:15.500-05:00"
    assert later["target"]["datetime"] == "2027-11-07T06:30:15.500+00:00"


async def test_convert_time_into_a_nonexistent_local_time() -> None:
    # 02:30 on 2024-03-10 does not exist in New York (clocks jump 02:00 ->
    # 03:00), so the conversion is rejected rather than reporting a
    # wall-clock time that never happened (#5002).
    async with connected() as session:
        with frozen_at("2024-03-10 12:00:00+00:00"):
            result = await call(
                session,
                "convert_time",
                {
                    "source_timezone": "America/New_York",
                    "time": "02:30",
                    "target_timezone": "UTC",
                },
            )
    assert result == tool_error(
        "convert_time",
        "Invalid time: 02:30 does not exist in America/New_York on 2024-03-10 "
        "(skipped by a clock change)",
    )


async def test_convert_time_at_an_ambiguous_local_time() -> None:
    # 01:30 on 2024-11-03 happens twice in New York: first on EDT, then, after
    # the clocks go back at 02:00, on EST. source and target are the first
    # occurrence; later_occurrence carries the second, with a note saying the
    # time is ambiguous rather than presenting one answer as certain (#5196).
    async with connected() as session:
        with frozen_at("2024-11-03 12:00:00+00:00"):
            result = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "America/New_York",
                    "time": "01:30",
                    "target_timezone": "UTC",
                },
            )
    assert result["source"] == {
        "timezone": "America/New_York",
        "datetime": "2024-11-03T01:30:00-04:00",
        "day_of_week": "Sunday",
        "is_dst": True,
    }
    assert result["target"]["datetime"] == "2024-11-03T05:30:00+00:00"
    assert result["time_difference"] == "+4.0h"
    assert result["later_occurrence"] == {
        "note": (
            "01:30 occurs twice in America/New_York on 2024-11-03 because a "
            "clock change repeats it: first at 2024-11-03T01:30:00-04:00, then "
            "at 2024-11-03T01:30:00-05:00. source and target are the first "
            "occurrence; this is the second."
        ),
        "source": {
            "timezone": "America/New_York",
            "datetime": "2024-11-03T01:30:00-05:00",
            "day_of_week": "Sunday",
            "is_dst": False,
        },
        "target": {
            "timezone": "UTC",
            "datetime": "2024-11-03T06:30:00+00:00",
            "day_of_week": "Sunday",
            "is_dst": False,
        },
        "time_difference": "+5.0h",
    }


async def test_convert_time_ambiguity_is_in_the_structured_result() -> None:
    # The structured content carries the same later_occurrence as the text.
    async with connected() as session:
        with frozen_at("2024-10-27 12:00:00+00:00"):
            result = await call(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/Warsaw",
                    "time": "02:30",
                    "target_timezone": "UTC",
                },
            )
    structured = result["structuredContent"]
    assert structured == json.loads(result["content"][0]["text"])
    assert structured["source"]["datetime"] == "2024-10-27T02:30:00+02:00"
    assert structured["target"]["datetime"] == "2024-10-27T00:30:00+00:00"
    later = structured["later_occurrence"]
    assert later["source"]["datetime"] == "2024-10-27T02:30:00+01:00"
    assert later["target"]["datetime"] == "2024-10-27T01:30:00+00:00"
    assert later["time_difference"] == "-1.0h"


@pytest.mark.parametrize(
    "instant,source,time,target,later_target,later_difference",
    [
        # Lord Howe Island moves its clocks back by only 30 minutes (02:00 ->
        # 01:30), so 01:45 repeats with a fractional difference.
        (
            "2024-04-07 00:00:00+00:00",
            "Australia/Lord_Howe",
            "01:45",
            "UTC",
            "2024-04-06T15:15:00+00:00",
            "-10.5h",
        ),
        # The target's own zone does not matter: only the source is ambiguous.
        (
            "2024-11-03 12:00:00+00:00",
            "America/New_York",
            "01:00",
            "Asia/Kolkata",
            "2024-11-03T11:30:00+05:30",
            "+10.5h",
        ),
    ],
)
async def test_convert_time_later_occurrence_in_other_zones(
    instant: str,
    source: str,
    time: str,
    target: str,
    later_target: str,
    later_difference: str,
) -> None:
    async with connected() as session:
        with frozen_at(instant):
            result = await call_json(
                session,
                "convert_time",
                {"source_timezone": source, "time": time, "target_timezone": target},
            )
    later = result["later_occurrence"]
    assert later["note"].startswith(f"{time} occurs twice in {source} on ")
    assert later["source"]["timezone"] == source
    assert later["target"]["datetime"] == later_target
    assert later["time_difference"] == later_difference


@pytest.mark.parametrize(
    "instant,source,time",
    [
        # The hour after the repeated one, on the fall-back day itself.
        ("2024-11-03 12:00:00+00:00", "America/New_York", "02:00"),
        # The hour before it, also on the fall-back day.
        ("2024-11-03 12:00:00+00:00", "America/New_York", "00:59"),
        # The same wall time on an ordinary day.
        ("2024-11-10 12:00:00+00:00", "America/New_York", "01:30"),
        # The same date in a zone with no clock change.
        ("2024-11-03 12:00:00+00:00", "UTC", "01:30"),
    ],
)
async def test_convert_time_unambiguous_time_has_no_later_occurrence(
    instant: str, source: str, time: str
) -> None:
    async with connected() as session:
        with frozen_at(instant):
            result = await call_json(
                session,
                "convert_time",
                {"source_timezone": source, "time": time, "target_timezone": "UTC"},
            )
    assert result["later_occurrence"] is None


async def test_convert_time_difference_uses_offsets_at_the_converted_instant() -> None:
    # On Europe's fall-back day, 00:30 London is still BST and 12:00 is GMT,
    # so the same pair of zones reports different differences.
    async with connected() as session:
        with frozen_at("2024-10-27 12:00:00+00:00"):
            early = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/London",
                    "time": "00:30",
                    "target_timezone": "America/New_York",
                },
            )
            late = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/London",
                    "time": "12:00",
                    "target_timezone": "America/New_York",
                },
            )
    assert early["source"]["is_dst"] is True
    assert early["time_difference"] == "-5.0h"
    assert late["source"]["is_dst"] is False
    assert late["time_difference"] == "-4.0h"


async def test_convert_time_ignores_extra_arguments() -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 00:00:00+00:00"):
            result = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "UTC",
                    "time": "12:00",
                    "target_timezone": "UTC",
                    "target_tz_list": ["Asia/Tokyo"],
                },
            )
    assert result["target"]["timezone"] == "UTC"


@pytest.mark.parametrize(
    "arguments,needles",
    [
        # Rejected by MCPServer against the tool's signature, before it runs.
        # `time` stays required; the timezones default when omitted (#2853).
        (
            {"source_timezone": "UTC", "target_timezone": "UTC"},
            ["time\n  Field required [type=missing"],
        ),
        (
            {"source_timezone": 5, "time": "12:00"},
            ["source_timezone\n  Input should be a valid string"],
        ),
        (
            {"source_timezone": "UTC", "time": 1200, "target_timezone": "UTC"},
            ["time\n  Input should be a valid string"],
        ),
    ],
)
async def test_convert_time_argument_validation(
    arguments: dict[str, Any], needles: list[str]
) -> None:
    async with connected() as session:
        result = await call(session, "convert_time", arguments)
    assert_validation_error(result, "convert_time", *needles)


@pytest.mark.parametrize(
    "arguments,message",
    [
        # Raised by the tool as a ToolError.
        (
            {"source_timezone": "Bad/Zone", "time": "12:00", "target_timezone": "UTC"},
            "Invalid timezone: 'Bad/Zone' is not a known IANA timezone name",
        ),
        (
            {"source_timezone": "UTC", "time": "12:00", "target_timezone": "Bad/Zone"},
            "Invalid timezone: 'Bad/Zone' is not a known IANA timezone name",
        ),
        # A tzdata directory: the fixed message, not zoneinfo's OSError with
        # the host's path (#5559).
        (
            {"source_timezone": "America", "time": "12:00", "target_timezone": "UTC"},
            "Invalid timezone: 'America' is not a known IANA timezone name",
        ),
        (
            {"source_timezone": "UTC", "time": "12:00", "target_timezone": "America"},
            "Invalid timezone: 'America' is not a known IANA timezone name",
        ),
        # Like get_current_time, an empty timezone is reported as a missing
        # argument rather than as zoneinfo's own message.
        (
            {"source_timezone": "", "time": "12:00", "target_timezone": "UTC"},
            "Missing required argument: source_timezone",
        ),
        (
            {"source_timezone": "UTC", "time": "12:00", "target_timezone": ""},
            "Missing required argument: target_timezone",
        ),
    ],
)
async def test_convert_time_argument_errors(
    arguments: dict[str, Any], message: str
) -> None:
    async with connected() as session:
        result = await call(session, "convert_time", arguments)
    assert result == tool_error("convert_time", message)


@pytest.mark.parametrize(
    "time",
    [
        "25:00",
        "12:60",
        "24:00",
        "",
        "noon",
        "12",
        "12:00 PM",
        "-1:00",
        # Seconds and fractions (#5929). A seventh digit is refused rather than
        # silently cut, and so is a leap second, which `datetime` cannot hold.
        "12:00:60",
        "12:00:",
        "12:00:00.",
        "12:00:00.1234567",
        "12:00:00,125",
        "12:00.5",
        "12:00:00Z",
    ],
)
async def test_convert_time_rejects_bad_time_strings(time: str) -> None:
    async with connected() as session:
        result = await call(
            session,
            "convert_time",
            {"source_timezone": "UTC", "time": time, "target_timezone": "UTC"},
        )
    assert result == tool_error(
        "convert_time",
        "Invalid time format. Expected HH:MM, HH:MM:SS or HH:MM:SS.ffffff "
        "(1 to 6 fractional digits) [24-hour format]",
    )


async def test_convert_time_checks_timezones_before_the_time_string() -> None:
    async with connected() as session:
        result = await call(
            session,
            "convert_time",
            {"source_timezone": "UTC", "time": "nope", "target_timezone": "Bad/Zone"},
        )
    assert result == tool_error(
        "convert_time", "Invalid timezone: 'Bad/Zone' is not a known IANA timezone name"
    )


# ---------------------------------------------------------------------------
# tools/call get_time_ago
# ---------------------------------------------------------------------------


async def test_get_time_ago_wire_result() -> None:
    # The issue's own example (#2710): two and a half hours ago.
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call(
                session,
                "get_time_ago",
                {"timezone": "UTC", "hours_ago": 2, "minutes_ago": 30},
            )
    expected = {
        "timezone": "UTC",
        "datetime": "2024-01-01T09:30:00+00:00",
        "day_of_week": "Monday",
        "is_dst": False,
    }
    assert result == {
        "content": [{"type": "text", "text": json.dumps(expected, indent=2)}],
        "structuredContent": expected,
        "isError": False,
    }


@pytest.mark.parametrize(
    "arguments,expected",
    [
        # No offset at all is now.
        ({}, "2024-01-01T12:00:00+00:00"),
        ({"seconds_ago": 1}, "2024-01-01T11:59:59+00:00"),
        ({"minutes_ago": 90}, "2024-01-01T10:30:00+00:00"),
        # Every unit at once, crossing back into the previous year.
        (
            {"days_ago": 1, "hours_ago": 2, "minutes_ago": 3, "seconds_ago": 4},
            "2023-12-31T09:56:56+00:00",
        ),
        # 2023 is not a leap year: 365 days back is the same date.
        ({"days_ago": 365}, "2023-01-01T12:00:00+00:00"),
    ],
)
async def test_get_time_ago_offsets(arguments: dict[str, Any], expected: str) -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(
                session, "get_time_ago", {"timezone": "UTC", **arguments}
            )
    assert result["datetime"] == expected


async def test_get_time_ago_defaults_to_the_local_timezone() -> None:
    # An omitted timezone is the server's local timezone, as the schema's
    # `default` says.
    async with connected("Europe/Warsaw") as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(session, "get_time_ago", {"hours_ago": 1})
    assert result == {
        "timezone": "Europe/Warsaw",
        "datetime": "2024-01-01T12:00:00+01:00",
        "day_of_week": "Monday",
        "is_dst": False,
    }


@pytest.mark.parametrize(
    "arguments,expected,is_dst",
    [
        # 03:30 CEST on the spring-forward day is 01:30 UTC; two real hours
        # back is 23:30 UTC, 00:30 CET. Subtracting from the wall clock would
        # wrongly give 01:30.
        ({"hours_ago": 2}, "2024-03-31T00:30:00+01:00", False),
        # A day ago is 24 elapsed hours, 01:30 UTC the day before, so across
        # the change the wall clock reads 02:30 CET, not 03:30.
        ({"days_ago": 1}, "2024-03-30T02:30:00+01:00", False),
        ({"minutes_ago": 30}, "2024-03-31T03:00:00+02:00", True),
    ],
)
async def test_get_time_ago_counts_elapsed_time_across_a_clock_change(
    arguments: dict[str, Any], expected: str, is_dst: bool
) -> None:
    async with connected() as session:
        with frozen_at("2024-03-31 01:30:00+00:00"):
            result = await call_json(
                session, "get_time_ago", {"timezone": "Europe/Warsaw", **arguments}
            )
    assert (result["datetime"], result["is_dst"]) == (expected, is_dst)


async def test_get_time_ago_echoes_the_requested_name_not_a_canonical_one() -> None:
    async with connected() as session:
        with frozen_at("2024-01-01 12:00:00+00:00"):
            result = await call_json(
                session, "get_time_ago", {"timezone": "US/Eastern", "days_ago": 1}
            )
    assert result["timezone"] == "US/Eastern"
    assert result["datetime"] == "2023-12-31T07:00:00-05:00"
    assert result["day_of_week"] == "Sunday"


@pytest.mark.parametrize(
    "arguments,needles",
    [
        # Rejected by MCPServer against the tool's signature, before it runs.
        (
            {"hours_ago": -1},
            ["hours_ago\n  Input should be greater than or equal to 0"],
        ),
        # The offsets are strict integers: no fraction, numeric string or
        # boolean is coerced into a different cutoff.
        ({"days_ago": 1.5}, ["days_ago\n  Input should be a valid integer"]),
        ({"hours_ago": "2"}, ["hours_ago\n  Input should be a valid integer"]),
        ({"hours_ago": True}, ["hours_ago\n  Input should be a valid integer"]),
        ({"minutes_ago": "ten"}, ["minutes_ago\n  Input should be a valid integer"]),
        ({"seconds_ago": None}, ["seconds_ago\n  Input should be a valid integer"]),
        ({"timezone": None}, ["timezone\n  Input should be a valid string"]),
    ],
)
async def test_get_time_ago_argument_validation(
    arguments: dict[str, Any], needles: list[str]
) -> None:
    async with connected() as session:
        result = await call(session, "get_time_ago", arguments)
    assert_validation_error(result, "get_time_ago", *needles)


@pytest.mark.parametrize(
    "arguments,message",
    [
        # Raised by the tool as a ToolError.
        ({"timezone": ""}, "Missing required argument: timezone"),
        (
            {"timezone": "europe/warsaw"},
            "Invalid timezone: 'europe/warsaw' is not a known IANA timezone name",
        ),
        # A tzdata directory: no host path in the message (#5559).
        (
            {"timezone": "America"},
            "Invalid timezone: 'America' is not a known IANA timezone name",
        ),
        # Past what timedelta can hold, and past year 1.
        (
            {"days_ago": 10**10},
            "Time offset out of range: the result would be before year 1",
        ),
        (
            {"days_ago": 999_999_999},
            "Time offset out of range: the result would be before year 1",
        ),
        # The timezone is checked before the offset.
        (
            {"timezone": "Bad/Zone", "days_ago": 10**10},
            "Invalid timezone: 'Bad/Zone' is not a known IANA timezone name",
        ),
    ],
)
async def test_get_time_ago_errors(arguments: dict[str, Any], message: str) -> None:
    async with connected() as session:
        result = await call(session, "get_time_ago", arguments)
    assert result == tool_error("get_time_ago", message)


# ---------------------------------------------------------------------------
# Unknown tools
# ---------------------------------------------------------------------------


async def test_unknown_tool_is_a_protocol_error() -> None:
    # Both spec revisions make an unknown tool a JSON-RPC -32602 error, not an
    # isError result (#5174). Era by era coverage is in test_eras.py.
    async with connected() as session:
        with pytest.raises(MCPError) as excinfo:
            await session.call_tool("no_such_tool", {"timezone": "UTC"})
    assert excinfo.value.error.code == INVALID_PARAMS
    assert excinfo.value.error.message == "Unknown tool: no_such_tool"


async def test_session_survives_errors() -> None:
    # A failed call does not take the server down.
    async with connected() as session:
        with pytest.raises(MCPError):
            await session.call_tool("no_such_tool", {})
        await call(session, "get_current_time", {"timezone": "Bad/Zone"})
        result = await call(session, "get_current_time", {"timezone": "UTC"})
    assert result["isError"] is False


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
                tg.start_soon(serve, "UTC")
                await client_write.send(SessionMessage(discover))
                with anyio.fail_after(5):
                    response = await client_read.receive()
                tg.cancel_scope.cancel()

    assert isinstance(response, SessionMessage)
    assert response.message.model_dump(by_alias=True, exclude_none=True) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            # The same capabilities as the 2025-11-25 handshake; with
            # subscriptions/listen unserved, none claims listChanged.
            "capabilities": {
                "prompts": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "tools": {"listChanged": False},
            },
            "supportedVersions": ["2026-07-28"],
            "resultType": "complete",
            "ttlMs": 0,
            "cacheScope": "private",
            "_meta": {
                "io.modelcontextprotocol/serverInfo": {
                    "name": "mcp-time",
                    "version": version("mcp-server-time"),
                }
            },
        },
    }


@pytest.fixture(params=["host", "tzdata-package"])
def tz_data_source(request: pytest.FixtureRequest) -> Iterator[str]:
    """Run a test against the host's tz database, then the PyPI `tzdata` one.

    The two can disagree on the sign of a zone's DST: the PyPI package (and
    Debian, so the Docker image) ship the main format, where Irish winter
    time is a negative DST, while macOS ships the rearguard format, where it
    is positive (#5686). An empty TZPATH makes zoneinfo read the package.
    """
    if request.param == "tzdata-package":
        zoneinfo.reset_tzpath(to=[])
    zoneinfo.ZoneInfo.clear_cache()
    known_timezones.cache_clear()
    try:
        yield request.param
    finally:
        zoneinfo.reset_tzpath()
        zoneinfo.ZoneInfo.clear_cache()
        known_timezones.cache_clear()


@pytest.mark.parametrize(
    "instant,timezone,expected_datetime,is_dst",
    [
        # Ireland: GMT in winter, IST (+01:00) in summer. The main format
        # calls winter the negative-DST half, but summer is the DST half.
        (
            "2026-01-15 12:00:00+00:00",
            "Europe/Dublin",
            "2026-01-15T12:00:00+00:00",
            False,
        ),
        (
            "2026-07-15 12:00:00+00:00",
            "Europe/Dublin",
            "2026-07-15T13:00:00+01:00",
            True,
        ),
        # Morocco: +01:00 most of the year, +00:00 over Ramadan (negative DST
        # in the main format).
        (
            "2026-02-25 12:00:00+00:00",
            "Africa/Casablanca",
            "2026-02-25T12:00:00+00:00",
            False,
        ),
        (
            "2026-07-01 12:00:00+00:00",
            "Africa/Casablanca",
            "2026-07-01T13:00:00+01:00",
            True,
        ),
        # Morocco's last +01:00 summer before it settled on +00:00 (tzdata
        # 2026f) is still DST; the +00:00 after it is not.
        (
            "2026-10-15 12:00:00+00:00",
            "Africa/Casablanca",
            "2026-10-15T12:00:00+00:00",
            False,
        ),
        # Namibia: +02:00 summers with +01:00 negative-DST winters until it
        # kept +02:00 for good in 2017. Once no winter follows, +02:00 is
        # standard time, not DST, however recent the last winter was.
        (
            "2016-12-01 12:00:00+00:00",
            "Africa/Windhoek",
            "2016-12-01T14:00:00+02:00",
            True,
        ),
        (
            "2017-07-01 12:00:00+00:00",
            "Africa/Windhoek",
            "2017-07-01T13:00:00+01:00",
            False,
        ),
        (
            "2018-07-01 12:00:00+00:00",
            "Africa/Windhoek",
            "2018-07-01T14:00:00+02:00",
            False,
        ),
        (
            "2018-09-15 12:00:00+00:00",
            "Africa/Windhoek",
            "2018-09-15T14:00:00+02:00",
            False,
        ),
        # Lithuania's 1998-99 summers (+02:00 over a +01:00 winter): the main
        # format writes them as a negative DST against a +03:00 the zone never
        # had, but they are summer time.
        (
            "1998-07-15 12:00:00+00:00",
            "Europe/Vilnius",
            "1998-07-15T14:00:00+02:00",
            True,
        ),
        (
            "1998-12-15 12:00:00+00:00",
            "Europe/Vilnius",
            "1998-12-15T13:00:00+01:00",
            False,
        ),
        # A standard offset that changed partway through a year is not DST.
        (
            "2018-08-02 12:00:00+00:00",
            "Asia/Pyongyang",
            "2018-08-02T21:00:00+09:00",
            False,
        ),
        (
            "2016-06-01 12:00:00+00:00",
            "America/Caracas",
            "2016-06-01T08:00:00-04:00",
            False,
        ),
        # Positive-DST and no-DST zones are unchanged.
        (
            "2026-07-01 12:00:00+00:00",
            "Europe/London",
            "2026-07-01T13:00:00+01:00",
            True,
        ),
        (
            "2026-01-15 12:00:00+00:00",
            "Europe/London",
            "2026-01-15T12:00:00+00:00",
            False,
        ),
        ("2026-07-01 12:00:00+00:00", "Asia/Tokyo", "2026-07-01T21:00:00+09:00", False),
    ],
)
async def test_is_dst_agrees_across_tz_data_sources(
    tz_data_source: str,
    instant: str,
    timezone: str,
    expected_datetime: str,
    is_dst: bool,
) -> None:
    async with connected() as session:
        with frozen_at(instant):
            result = await call_json(
                session, "get_current_time", {"timezone": timezone}
            )
    assert (result["datetime"], result["is_dst"]) == (expected_datetime, is_dst)


async def test_convert_time_reports_london_and_dublin_alike(
    tz_data_source: str,
) -> None:
    # The reported case (#5686): both on winter time, so neither is DST.
    async with connected() as session:
        with frozen_at("2026-11-27 10:00:00+00:00"):
            winter = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/London",
                    "time": "12:00",
                    "target_timezone": "Europe/Dublin",
                },
            )
        with frozen_at("2026-07-15 10:00:00+00:00"):
            summer = await call_json(
                session,
                "convert_time",
                {
                    "source_timezone": "Europe/London",
                    "time": "12:00",
                    "target_timezone": "Europe/Dublin",
                },
            )
    assert (winter["source"]["is_dst"], winter["target"]["is_dst"]) == (False, False)
    assert (summer["source"]["is_dst"], summer["target"]["is_dst"]) == (True, True)
    assert winter["time_difference"] == summer["time_difference"] == "+0.0h"


async def test_get_time_ago_reports_dublin_summer_as_dst(tz_data_source: str) -> None:
    async with connected() as session:
        with frozen_at("2026-11-27 12:00:00+00:00"):
            result = await call_json(
                session, "get_time_ago", {"timezone": "Europe/Dublin", "days_ago": 135}
            )
    assert (result["datetime"], result["is_dst"]) == (
        "2026-07-15T13:00:00+01:00",
        True,
    )
