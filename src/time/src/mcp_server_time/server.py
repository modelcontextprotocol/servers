# The time MCP server: `get_current_time` and `convert_time` over IANA
# timezones, with the local timezone detected (or set with --local-timezone)
# and named in the tool descriptions so a model can default to it.
#
# Built on the MCP Python SDK's high-level `MCPServer` (#5174), which these
# reference servers use to show the SDK's recommended API. Each tool is a
# typed function: `MCPServer` derives its input schema from the parameters,
# validates arguments, and returns the pydantic result model as both
# `structuredContent` (with an `outputSchema`) and a JSON text block. A
# failure the tool anticipates raises `ToolError`, which the model reads as an
# `isError` result. An unknown tool name is a JSON-RPC `-32602` protocol error,
# as both spec revisions require (see `reject_unknown_tools`). `serve()` serves
# both protocol eras (#4853): a 2025-11-25 client through the initialize
# handshake, and a 2026-07-28 client sessionlessly. No tool reads the session
# or calls back to the client, so nothing differs between them.

import re
import sys
from datetime import date, datetime, timedelta
from enum import Enum
from functools import cache
from importlib.metadata import version
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, ToolAnnotations
from pydantic import BaseModel, Field
from tzlocal import get_localzone_name  # ← returns "Europe/Paris", etc.

from .transport import run

# The version this server reports in serverInfo, read from the installed
# distribution's metadata (pyproject.toml) so it cannot drift from the
# published version (#360). Without it the SDK reports its own `mcp` version.
SERVER_VERSION = version("mcp-server-time")


class TimeTools(str, Enum):
    GET_CURRENT_TIME = "get_current_time"
    CONVERT_TIME = "convert_time"
    GET_TIME_AGO = "get_time_ago"


class TimeResult(BaseModel):
    timezone: str
    datetime: str
    day_of_week: str
    is_dst: bool


class TimeConversionResult(BaseModel):
    source: TimeResult
    target: TimeResult
    time_difference: str
    later_occurrence: "LaterOccurrence | None" = Field(
        default=None,
        description=(
            "Set only when the source time occurs twice on this date because "
            "a clock change repeats it (a DST fall-back): the same conversion "
            "at its second occurrence. source and target are the first."
        ),
    )


class LaterOccurrence(BaseModel):
    """The second reading of an ambiguous source time (#5196)."""

    note: str
    source: TimeResult
    target: TimeResult
    time_difference: str


TimeConversionResult.model_rebuild()


class TimeConversionInput(BaseModel):
    source_tz: str
    time: str
    target_tz_list: list[str]


ZERO = timedelta()

# How far either side of an instant `is_dst` looks for the neighbouring period
# (a stretch of one UTC offset and one `dst()`). A seasonal pair alternates
# within every year, so a year each way always reaches both neighbours.
NEIGHBOUR_SEARCH_DAYS = 366

Period = tuple[timedelta, timedelta]


def period_of(at: datetime) -> Period:
    """`at`'s UTC offset and `dst()`, the two things a tz period is made of."""
    return at.utcoffset() or ZERO, at.dst() or ZERO


def neighbouring_period(at: datetime, direction: int) -> Period | None:
    """The period just before (`direction` -1) or after (+1) the one `at` is in.

    Stepped a day at a time, so a period shorter than a day is not seen; a
    seasonal period lasts weeks at the least. `None` when nothing changes within
    `NEIGHBOUR_SEARCH_DAYS`, or the search runs off the end of `datetime`.
    """
    here = period_of(at)
    instant = at.astimezone(ZoneInfo("UTC"))
    for days in range(1, NEIGHBOUR_SEARCH_DAYS + 1):
        try:
            other = (instant + timedelta(days=direction * days)).astimezone(at.tzinfo)
        except OverflowError:
            return None
        if period_of(other) != here:
            return period_of(other)
    return None


def is_dst(at: datetime) -> bool:
    """Whether `at` is on summer time: the ahead half of a seasonal pair.

    `bool(at.dst())` is not that. The tz database's main format (Debian, so
    the Docker image, and the PyPI `tzdata` package) writes Irish winter time,
    and Morocco's Ramadan time, as a *negative* DST: `dst()` is `-1:00` in
    that half and `0` in the other, so `bool()` reads them inverted. The
    "rearguard" format (macOS's `/usr/share/zoneinfo`) writes the same zones
    with a positive DST, so the same call gave opposite answers by host
    (#5686). This reads the main format the way rearguard writes it:

    - A positive `dst()` is DST.
    - A negative `dst()` is the lower half of a pair, so not DST, when a
      neighbouring period sits at the standard offset it names
      (`utcoffset - dst`). When none does, the format is using the sign for
      something else (Vilnius in 1998-99 names a +03:00 it never had), and
      the period is still DST.
    - A zero `dst()` is the upper half of a negative-DST pair, so DST, when
      both neighbouring periods are at a lower offset and one of them is a
      negative DST naming this offset as its standard. Requiring both means
      that a zone which kept its summer offset for good (`Africa/Windhoek`
      from 2017) is not DST once the last winter has passed, and a one-off
      change of standard offset (`Asia/Pyongyang` in 2018), which has no
      negative period, never is.
    """
    dst = at.dst()
    if dst is None:
        return False
    if dst > ZERO:
        return True

    offset = at.utcoffset() or ZERO
    neighbours = [
        p
        for p in (neighbouring_period(at, -1), neighbouring_period(at, 1))
        if p is not None
    ]
    if dst < ZERO:
        standard = offset - dst
        return all(p_offset != standard for p_offset, _ in neighbours)

    if len(neighbours) < 2 or any(p_offset >= offset for p_offset, _ in neighbours):
        return False
    return any(
        p_dst < ZERO and p_offset - p_dst == offset for p_offset, p_dst in neighbours
    )


# The forms `convert_time` accepts for a time, tried in order. `%f` takes 1 to 6
# digits, so a fraction finer than `datetime` can hold is an error, never
# silently cut to microseconds.
TIME_FORMATS = ("%H:%M", "%H:%M:%S", "%H:%M:%S.%f")


def parse_time(time_str: str) -> datetime:
    """Parse `time_str` by `TIME_FORMATS`, or raise a `ToolError` naming them.

    Only the result's `time()` means anything: `strptime` fills in a 1900 date.
    """
    for time_format in TIME_FORMATS:
        try:
            return datetime.strptime(time_str, time_format)
        except ValueError:
            continue
    raise ToolError(
        "Invalid time format. Expected HH:MM, HH:MM:SS or HH:MM:SS.ffffff "
        "(1 to 6 fractional digits) [24-hour format]"
    )


def iso_timestamp(at: datetime) -> str:
    """`at` in ISO 8601, to the coarsest precision that loses nothing (#5929).

    Whole seconds print without a fraction, then milliseconds, then
    microseconds, so `42.125` seconds stays `42.125` and not `42.125000`.
    """
    if at.microsecond == 0:
        return at.isoformat(timespec="seconds")
    if at.microsecond % 1000 == 0:
        return at.isoformat(timespec="milliseconds")
    return at.isoformat(timespec="microseconds")


def get_local_tz(local_tz_override: str | None = None) -> ZoneInfo:
    if local_tz_override:
        return ZoneInfo(local_tz_override)

    # Get local timezone from datetime.now()
    local_tzname = get_localzone_name()
    if local_tzname is not None:
        return ZoneInfo(local_tzname)
    # Default to UTC if local timezone cannot be determined
    return ZoneInfo("UTC")


@cache
def known_timezones() -> frozenset[str]:
    """The exact IANA keys this host's tz database holds, read once."""
    return frozenset(available_timezones())


def load_zoneinfo(timezone_name: str) -> ZoneInfo:
    """`ZoneInfo(timezone_name)`, accepting only an exact IANA key.

    zoneinfo looks a key up as a file path, so on a case-insensitive
    filesystem (macOS's APFS) `europe/warsaw` resolves to `Europe/Warsaw`
    while Linux rejects it (#5060). Checking the key against the database's
    own list makes every platform reject it. `ZoneInfo` runs first so a path
    or a directory keeps the error zoneinfo gives it.
    """
    zone = ZoneInfo(timezone_name)
    if timezone_name not in known_timezones():
        raise ZoneInfoNotFoundError(f"No time zone found with key {timezone_name}")
    return zone


def get_zoneinfo(timezone_name: str) -> ZoneInfo:
    """`load_zoneinfo`, failing with a `ToolError` the model can read.

    The message is fixed and names only the input. zoneinfo raises a
    different type per kind of bad key, and some of its messages carry the
    host's path to the tz database: a key that names a tzdata directory
    (`America`) is an `OSError` quoting that directory's absolute path
    (#5559). So none of zoneinfo's own text reaches the client, as at startup
    (`serve`).
    """
    try:
        return load_zoneinfo(timezone_name)
    except Exception as e:
        raise ToolError(
            f"Invalid timezone: {timezone_name!r} is not a known IANA timezone name"
        ) from e


def parse_date(date_str: str) -> date:
    """The calendar date `date_str` names, accepting only `YYYY-MM-DD`.

    The shape is checked first so every supported Python accepts the same
    input: from 3.11 `date.fromisoformat` also takes `20270315` and
    `2027-W11-1`.
    """
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_str):
        try:
            return date.fromisoformat(date_str)
        except ValueError:
            pass  # the right shape, but not a day on the calendar
    raise ToolError(
        f"Invalid date: {date_str!r} is not a calendar date. Expected YYYY-MM-DD"
    )


class TimeServer:
    def get_current_time(self, timezone_name: str) -> TimeResult:
        """Get current time in specified timezone"""
        timezone = get_zoneinfo(timezone_name)
        current_time = datetime.now(timezone)

        return TimeResult(
            timezone=timezone_name,
            datetime=current_time.isoformat(timespec="seconds"),
            day_of_week=current_time.strftime("%A"),
            is_dst=is_dst(current_time),
        )

    def get_time_ago(
        self,
        timezone_name: str,
        days: int = 0,
        hours: int = 0,
        minutes: int = 0,
        seconds: int = 0,
    ) -> TimeResult:
        """Get the time an elapsed span before now, in specified timezone.

        The span is subtracted from the current instant in UTC, not from the
        local wall clock, so "5 hours ago" across a clock change is the instant
        five real hours back (#2710). An offset that reaches past what
        `datetime` can hold is a `ToolError`, not an `OverflowError`.
        """
        timezone = get_zoneinfo(timezone_name)
        try:
            span = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
            past_time = (datetime.now(ZoneInfo("UTC")) - span).astimezone(timezone)
        except OverflowError:
            raise ToolError(
                "Time offset out of range: the result would be before year 1"
            )

        return TimeResult(
            timezone=timezone_name,
            datetime=past_time.isoformat(timespec="seconds"),
            day_of_week=past_time.strftime("%A"),
            is_dst=is_dst(past_time),
        )

    def convert_time(
        self, source_tz: str, time_str: str, target_tz: str, date_str: str | None = None
    ) -> TimeConversionResult:
        """Convert time between timezones

        `date_str` is the calendar date of `time_str` in `source_tz`, and
        today there when omitted. It decides which UTC offsets apply (#5914).
        """
        source_timezone = get_zoneinfo(source_tz)
        target_timezone = get_zoneinfo(target_tz)

        parsed_time = parse_time(time_str).time()

        source_date = (
            datetime.now(source_timezone).date()
            if date_str is None
            else parse_date(date_str)
        )
        source_time = datetime.combine(source_date, parsed_time, tzinfo=source_timezone)

        # On the first and last days `datetime` can hold, the same instant may
        # fall outside its range in UTC or in the target zone. Everything below
        # converts between these three, so checking here covers all of it.
        try:
            source_time.astimezone(ZoneInfo("UTC")).astimezone(target_timezone)
        except (OverflowError, ValueError):
            raise ToolError(
                f"Invalid date: {time_str} on {source_date.isoformat()} in "
                f"{source_tz} cannot be converted to {target_tz} (years 1 to "
                "9999 are supported)"
            )

        # A wall-clock time skipped by a clock change (e.g. 02:30 on a DST
        # spring-forward day) does not survive a round trip through UTC.
        round_trip = source_time.astimezone(ZoneInfo("UTC")).astimezone(source_timezone)
        if round_trip.replace(tzinfo=None) != source_time.replace(tzinfo=None):
            raise ToolError(
                f"Invalid time: {time_str} does not exist in {source_tz} on "
                f"{source_time.date().isoformat()} (skipped by a clock change)"
            )

        def convert(at: datetime) -> tuple[TimeResult, TimeResult, str]:
            """`at` as a source and target `TimeResult`, and their difference."""
            target_time = at.astimezone(target_timezone)
            source_offset = at.utcoffset() or timedelta()
            target_offset = target_time.utcoffset() or timedelta()
            hours_difference = (target_offset - source_offset).total_seconds() / 3600

            if hours_difference.is_integer():
                time_diff_str = f"{hours_difference:+.1f}h"
            else:
                # For fractional hours like Nepal's UTC+5:45
                time_diff_str = f"{hours_difference:+.2f}".rstrip("0").rstrip(".") + "h"

            return (
                TimeResult(
                    timezone=source_tz,
                    datetime=iso_timestamp(at),
                    day_of_week=at.strftime("%A"),
                    is_dst=is_dst(at),
                ),
                TimeResult(
                    timezone=target_tz,
                    datetime=iso_timestamp(target_time),
                    day_of_week=target_time.strftime("%A"),
                    is_dst=is_dst(target_time),
                ),
                time_diff_str,
            )

        source, target, time_difference = convert(source_time)

        # A wall-clock time a clock change repeats (e.g. 01:30 on a DST
        # fall-back day) has two instants. The datetime above is the first
        # (fold=0); fold=1 is the second, at a different UTC offset. Report
        # both rather than presenting the first as the only answer (#5196).
        later_occurrence = None
        later_time = source_time.replace(fold=1)
        if later_time.utcoffset() != source_time.utcoffset():
            later_source, later_target, later_difference = convert(later_time)
            later_occurrence = LaterOccurrence(
                note=(
                    f"{time_str} occurs twice in {source_tz} on "
                    f"{source_time.date().isoformat()} because a clock change "
                    f"repeats it: first at {source.datetime}, then at "
                    f"{later_source.datetime}. source and target are the first "
                    "occurrence; this is the second."
                ),
                source=later_source,
                target=later_target,
                time_difference=later_difference,
            )

        return TimeConversionResult(
            source=source,
            target=target,
            time_difference=time_difference,
            later_occurrence=later_occurrence,
        )


READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def require(name: str, value: str) -> None:
    """Report an empty timezone as missing, rather than as zoneinfo's own error."""
    if not value:
        raise ToolError(f"Missing required argument: {name}")


def reject_unknown_tools(server: MCPServer) -> None:
    """Answer a call to an unknown tool with JSON-RPC `-32602`.

    Both spec revisions (2025-11-25 and 2026-07-28, server/tools "Error
    Handling") make an unknown tool a protocol error, but `MCPServer` still
    answers it with an `isError` result (python-sdk#3659). This middleware
    rejects the name before `MCPServer` looks it up. Remove it once
    `MCPServer` does this itself.
    """

    async def middleware(
        ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call" and ctx.params is not None:
            name = ctx.params.get("name")
            if isinstance(name, str) and name not in {
                tool.name for tool in await server.list_tools()
            }:
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        return await call_next(ctx)

    server.middleware.append(middleware)


def create_server(local_tz: str) -> MCPServer:
    """The time server, with `local_tz` named in its tools' argument descriptions."""
    time_server = TimeServer()
    # The tools are fixed at startup, so there is no list change to listen
    # for: `subscriptions=False` leaves 2026-07-28's `subscriptions/listen`
    # unserved, and the server does not claim `listChanged` in either era.
    server = MCPServer("mcp-time", version=SERVER_VERSION, subscriptions=False)
    reject_unknown_tools(server)

    @server.tool(
        name=TimeTools.GET_CURRENT_TIME.value,
        description="Get current time in a specific timezone",
        annotations=READ_ONLY,
    )
    def get_current_time(
        timezone: Annotated[
            str,
            Field(
                description=f"IANA timezone name (e.g., 'America/New_York', 'Europe/London'). Optional: defaults to the server's local timezone, '{local_tz}', when omitted."
            ),
        ] = local_tz,
    ) -> TimeResult:
        require("timezone", timezone)
        return time_server.get_current_time(timezone)

    @server.tool(
        name=TimeTools.CONVERT_TIME.value,
        description="Convert time between timezones",
        annotations=READ_ONLY,
    )
    def convert_time(
        # Keyword-only, so the required `time` can keep its place between the
        # two optional timezones and the schema keeps its property order.
        *,
        source_timezone: Annotated[
            str,
            Field(
                description=f"Source IANA timezone name (e.g., 'America/New_York', 'Europe/London'). Optional: defaults to the server's local timezone, '{local_tz}', when omitted."
            ),
        ] = local_tz,
        time: Annotated[
            str,
            Field(
                description="Time to convert in 24-hour format: HH:MM, HH:MM:SS or HH:MM:SS.ffffff (1 to 6 fractional digits)"
            ),
        ],
        target_timezone: Annotated[
            str,
            Field(
                description=f"Target IANA timezone name (e.g., 'Asia/Tokyo', 'America/San_Francisco'). Optional: defaults to the server's local timezone, '{local_tz}', when omitted."
            ),
        ] = local_tz,
        date: Annotated[
            str | None,
            Field(
                description="Calendar date of the time in the source timezone, as YYYY-MM-DD (e.g., '2027-03-15'). Optional: defaults to the current date in the source timezone when omitted. Set it when the time is on another day, since UTC offsets change with daylight saving."
            ),
        ] = None,
    ) -> TimeConversionResult:
        require("source_timezone", source_timezone)
        require("target_timezone", target_timezone)
        return time_server.convert_time(source_timezone, time, target_timezone, date)

    @server.tool(
        name=TimeTools.GET_TIME_AGO.value,
        description=(
            "Get the time a given number of days, hours, minutes and seconds "
            "ago in a specific timezone"
        ),
        annotations=READ_ONLY,
    )
    def get_time_ago(
        timezone: Annotated[
            str,
            Field(
                description=f"IANA timezone name (e.g., 'America/New_York', 'Europe/London'). Optional: defaults to the server's local timezone, '{local_tz}', when omitted."
            ),
        ] = local_tz,
        days_ago: Annotated[
            int, Field(description="Whole days before now", ge=0, strict=True)
        ] = 0,
        hours_ago: Annotated[
            int, Field(description="Whole hours before now", ge=0, strict=True)
        ] = 0,
        minutes_ago: Annotated[
            int, Field(description="Whole minutes before now", ge=0, strict=True)
        ] = 0,
        seconds_ago: Annotated[
            int, Field(description="Whole seconds before now", ge=0, strict=True)
        ] = 0,
    ) -> TimeResult:
        require("timezone", timezone)
        return time_server.get_time_ago(
            timezone, days_ago, hours_ago, minutes_ago, seconds_ago
        )

    return server


async def serve(local_timezone: str | None = None, transport: str = "stdio") -> None:
    if local_timezone:
        # Fail before the transport opens, with one line naming the bad value
        # rather than a traceback. zoneinfo raises a different type per kind of
        # bad key (unknown name, a tzdata directory, a path, a null byte), and
        # its messages can carry a filesystem path, so none of them is shown.
        try:
            load_zoneinfo(local_timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            sys.exit(
                f"Error: invalid --local-timezone {local_timezone!r}: "
                "not a known IANA timezone name"
            )
    server = create_server(str(get_local_tz(local_timezone)))
    await run(server, transport)
