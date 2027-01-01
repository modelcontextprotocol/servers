# The fetch MCP server: one `fetch` tool and one `fetch` prompt that retrieve a
# URL and convert HTML to Markdown for a model. The network policy lives here
# beside the handlers because every request path (tool, prompt and robots.txt
# check) must go through it: the private-address guard on each request and
# redirect hop, robots.txt for autonomous fetches, the cap on how much of a
# response body is read (#5370), and proxy normalization. The guard's check at
# connect time, which closes the gap between checking a name and connecting to
# it, is in `pinning.py` (#5557).
#
# Built on the MCP Python SDK's high-level `MCPServer` (#5174), as the example
# to follow: the tool and the prompt are plain decorated functions, whose type
# hints and `Field` descriptions become the input schema and the prompt's
# arguments, and which the SDK validates before calling. A failure the server
# anticipated (robots.txt refusal, an unreachable or erroring URL, a private
# destination, a bad proxy setting) is raised as `ToolError`, which the SDK
# returns to the model as an `isError` result. A request naming a tool or a
# prompt the server does not have, or a prompt call without its `url`, is a
# malformed request, answered with a JSON-RPC `-32602` protocol error by
# `reject_unknown_names` before `MCPServer` sees it (see there for why).
# A prompt `url` that is not a valid URL gets the same `-32602` from the
# prompt handler (#4914).
# `serve()` serves both protocol eras (#4853): a 2025-11-25 client through the
# initialize handshake, and a 2026-07-28 client sessionlessly. No handler reads
# the session or calls back to the client (roots, sampling, elicitation,
# logging), so nothing differs between them.
# Simplifying a page runs under one deadline shared by every stage, and at
# most `--max-concurrent-extractions` pages are simplified at once (#5866; see
# `simplify.py` and `concurrency.py`). When the client cancels the request, the
# process doing that work is killed and no further one starts (#5838).

import asyncio
import codecs
import ipaddress
import os
import re
import socket
import threading
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from importlib.metadata import version
from itertools import dropwhile
from typing import Annotated, Any
from urllib.parse import (
    quote,
    unquote,
    unquote_to_bytes,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

import httpx
from mcp.server import MCPServer, ServerRequestContext
from mcp.server.context import CallNext, HandlerResult, ServerMiddleware
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, ToolAnnotations
from protego import Protego
from pydantic import AnyUrl, Field, TypeAdapter, UrlConstraints, ValidationError

from . import readability_js, simplify
from .allowlist import normalize_allowed_hosts, refuse_unlisted_destination
from .concurrency import max_concurrent_extractions_from_env
from .pinning import pin_direct_connections
from .readability_js import extract_article
from .timeout import (
    DEFAULT_TIMEOUT_MS,
    MAX_TIMEOUT_MS,
    MIN_TIMEOUT_MS,
    timeout_ms_from_env,
)
from .transport import run

# The only URL schemes the server requests, first request or redirect hop.
FETCHABLE_SCHEMES = ("http", "https")

# The version this server reports in serverInfo, read from the installed
# distribution's metadata (pyproject.toml) so it cannot drift from the
# published version (#360). Without it the SDK reports its own `mcp` version.
SERVER_VERSION = version("mcp-server-fetch")

DEFAULT_USER_AGENT_AUTONOMOUS = "ModelContextProtocol/1.0 (Autonomous; +https://github.com/modelcontextprotocol/servers)"
DEFAULT_USER_AGENT_MANUAL = "ModelContextProtocol/1.0 (User-Specified; +https://github.com/modelcontextprotocol/servers)"


async def _resolve_host(host: str) -> list[str]:
    """Resolve ``host`` to every address the OS would hand the connector.

    getaddrinfo also parses IP literals, including the shorthand forms such as
    ``2130706433`` and ``127.1`` that a connector accepts as loopback.
    """
    infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    return [str(info[4][0]) for info in infos]


# IANA special-purpose ranges that are not public destinations. ``is_global``
# covers most of them, but its tables were corrected only in recent releases
# (3.13, and patch releases of 3.11 and 3.12: before them 192.0.0.0/24 and
# 64:ff9b:1::/48, for example, read as global), so the ranges are listed here
# too, to give the same answer on every supported Python.
_NON_PUBLIC_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "240.0.0.0/4",
        # IPv4-compatible IPv6 (RFC 4291 2.5.5.1), deprecated and never routed;
        # it also holds the unspecified (::) and loopback (::1) addresses.
        "::/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        # IPv6 documentation (RFC 9637), absent from older is_global tables.
        "3fff::/20",
        "fc00::/7",
        "fe80::/10",
        # Deprecated site-local (RFC 3879), which is_global reads as global.
        # Outside 2000::/3 as well, but listed so it is refused by name.
        "fec0::/10",
    )
)


# Globally reachable assignments inside the ranges above (anycast services
# and the like), matching the exceptions in current CPython's tables.
_PUBLIC_EXCEPTIONS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.0.0.9/32",
        "192.0.0.10/32",
        "2001:1::1/128",
        "2001:1::2/128",
        "2001:3::/32",
        "2001:4:112::/48",
        "2001:20::/28",
        "2001:30::/28",
    )
)


# The well-known NAT64 prefix (RFC 6052). A NAT64 gateway forwards an address
# in it to the IPv4 held in its low 32 bits, so that IPv4 is the destination.
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")

# IPv4-translated addresses (RFC 2765, RFC 6145), which a stateless translator
# forwards to the IPv4 held in their low 32 bits, like NAT64.
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")

# IPv6 global unicast (RFC 4291 2.4, IANA's IPv6 address space registry). The
# rest of the IPv6 space is reserved by the IETF, unique or site-local,
# link-local or multicast, none of it a public destination, while is_global
# reads most of it as global. Deny-by-default there means a range missing from
# the list above cannot pass as public.
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")


def _is_public_address(address: str) -> bool:
    """True when ``address`` is a globally routable unicast address.

    Refused: loopback, RFC 1918, link-local (169.254.0.0/16, which holds most
    cloud metadata endpoints), shared address space (100.64.0.0/10, which holds
    Alibaba Cloud's 100.100.100.200), unique local IPv6 (AWS's fd00:ec2::254),
    multicast, unspecified, documentation and other special-purpose ranges.
    An IPv4-mapped, IPv4-translated or well-known NAT64 address is judged by
    the IPv4 it wraps; a deprecated IPv4-compatible address (``::/96``) is
    refused whatever it holds. Any other IPv6 address outside global unicast
    (``2000::/3``) is refused.
    """
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    elif isinstance(ip, ipaddress.IPv6Address) and (
        ip in _NAT64_WELL_KNOWN or ip in _IPV4_TRANSLATED
    ):
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if any(ip in network for network in _PUBLIC_EXCEPTIONS):
        return True
    if any(ip in network for network in _NON_PUBLIC_NETWORKS):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _IPV6_GLOBAL_UNICAST:
        return False
    return ip.is_global and not ip.is_multicast


async def _refuse_private_destination(request: httpx.Request) -> None:
    """httpx request hook: refuse a request whose host is not a public address.

    httpx runs request hooks before every request it sends, redirect hops
    included, so a public URL cannot bounce the fetch to an internal one.

    The name checked is ``raw_host``, the ASCII (IDNA 2008) form the transport
    connects to. ``host`` is the decoded Unicode form, which getaddrinfo would
    re-encode with IDNA 2003 into a different name for some labels (``ß``
    becomes ``ss``), so checking it would vet one name and connect to another.
    """
    host = request.url.raw_host.decode("ascii")
    if not host:
        return  # httpx rejects a URL with no host itself.
    try:
        addresses = await _resolve_host(host)
    except socket.gaierror:
        # Unresolvable here: a direct connection fails on its own, and a proxy
        # resolves the name on its side.
        return
    for address in addresses:
        if not _is_public_address(address):
            raise ToolError(
                f"Refused to fetch {request.url}: {host} resolves to {address}, "
                "which is not a public address. Start the server with "
                "--allow-private-ips to allow private, loopback and link-local addresses."
            )


async def _refuse_non_http_redirect(response: httpx.Response) -> None:
    """httpx response hook: refuse a redirect to anything but http or https.

    It runs before httpx builds the redirect's request, which borrows the
    redirecting host for a URL that has none (``file:///x`` becomes
    ``file://example.com/x``) and raises ``InvalidURL`` for a URL such as
    ``mailto:a@b``, so this is where the target the site named is still known.
    """
    if not response.has_redirect_location:
        return
    location = response.headers["location"]
    try:
        scheme = httpx.URL(location).scheme
    except httpx.InvalidURL:
        return  # httpx reports an unparsable Location itself.
    # A relative Location has no scheme and keeps the current one.
    if scheme and scheme not in FETCHABLE_SCHEMES:
        raise ToolError(
            f"Refused to follow the redirect from {response.url} to {location}: "
            "only http and https URLs can be fetched"
        )


def _refuse_private_addresses(host: str, addresses: Sequence[str]) -> None:
    """The same refusal at connect time, for the addresses about to be used.

    `pin_direct_connections` calls this with what ``host`` resolved to when
    the connection is opened, and connects only to those addresses, so the
    address that was checked is the address that is reached (#5557). The hook
    above still runs first: it names the URL, and it is the only check a
    proxied request gets.
    """
    for address in addresses:
        if not _is_public_address(address):
            raise ToolError(
                f"Refused to connect to {host}: it resolves to {address}, "
                "which is not a public address. Start the server with "
                "--allow-private-ips to allow private, loopback and link-local addresses."
            )


def extract_content_from_html(
    html: str,
    use_readability_js: bool = True,
    deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> str:
    """The page ``html`` as Markdown, with its title on top, for the model.

    Args:
        html: Raw HTML content to process
        use_readability_js: Use Readability.js under Node.js when Node.js is
            on PATH (`readability_js`), falling back to readabilipy's
            pure-Python extractor when it is unavailable, fails or times out.
            False always uses the pure-Python extractor, so no Node.js (or
            npm) process is started (#4199).
        deadline: The `time.monotonic()` by which every stage must be done
            (#5866); default `simplify.DEADLINE_SECONDS` from now. Each
            Readability.js run gets at most half of what is left, so the
            worker always has time to fall back on the pure-Python extractor.
        cancel: Set, from any thread, to stop: the running process is killed,
            no later stage starts, and `readability_js.ExtractionCancelled`
            is raised (#5838).

    Readability.js runs here, under that deadline; everything else runs in
    the worker process in `simplify`, under a time limit and a memory limit,
    and its Markdown is capped (see there). The page goes to the worker on a
    pipe, so the pure-Python path needs no writable filesystem. Synchronous
    and possibly slow: `fetch_url` runs it in a worker thread, off the event
    loop (#5306).

    Returns:
        The Markdown, or `simplify.FAILED` when the page could not be simplified
    """
    if deadline is None:
        deadline = time.monotonic() + simplify.DEADLINE_SECONDS
    if use_readability_js:
        # Finding Node.js, and the one-time npm install on first use (or the
        # wait for another call's), has its own timeouts and is not part of
        # the page's deadline: the time it takes is added back.
        started = time.monotonic()
        readability_js.node_path(cancel)
        deadline += time.monotonic() - started

    def left() -> float:
        return deadline - time.monotonic()

    article = extract_article(html, left() / 2, cancel) if use_readability_js else None
    first = simplify.run_worker(html, article, timeout=left(), cancel=cancel)
    if first is None:
        return simplify.FAILED
    # The page hides more text than Readability.js extracted (#3878): run it
    # again with that content shown, and keep whichever result has more text.
    # If either second run fails, or no time is left for it, the first result
    # stands.
    recovered = (
        extract_article(first.unhidden, left() / 2, cancel)
        if first.unhidden is not None and left() > 0
        else None
    )
    if recovered is not None and left() > 0:
        second = simplify.run_worker(
            html, article, recovered, timeout=left(), cancel=cancel
        )
        if second is not None:
            return second.markdown
    return first.markdown


async def _simplify(
    url: str,
    page_raw: str,
    use_readability_js: bool,
    slots: asyncio.Semaphore | None,
) -> str:
    """`extract_content_from_html` in a worker thread, off the event loop,
    holding one of ``slots`` (the cap on pages simplified at once) for as long
    as it runs. Waiting for a slot counts against the page's deadline.

    Cancelling this call stops that work (#5838): the thread is told, kills
    the process it is waiting for, and ends."""
    deadline = time.monotonic() + simplify.DEADLINE_SECONDS
    if slots is not None:
        try:
            async with asyncio.timeout(simplify.DEADLINE_SECONDS):
                await slots.acquire()
        except TimeoutError:
            raise ToolError(
                f"Failed to fetch {url}: the server is busy simplifying other "
                f"pages and none finished within {simplify.DEADLINE_SECONDS:g} s; "
                "try again later"
            ) from None
    cancel = threading.Event()

    def extract() -> str:
        try:
            return extract_content_from_html(
                page_raw, use_readability_js, deadline, cancel
            )
        except readability_js.ExtractionCancelled:
            # `cancel` is set only below, on the way out with CancelledError,
            # so nothing receives this.
            return simplify.FAILED

    work = asyncio.ensure_future(asyncio.to_thread(extract))
    if slots is not None:
        # Released when the work ends, not when this call does: a cancelled
        # call's thread still has to kill and reap its process, or to finish
        # the one-time probe for Node.js (`readability_js.node_path`).
        work.add_done_callback(lambda _: slots.release())
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        cancel.set()
        raise


def get_robots_txt_url(url: str) -> str:
    """Get the robots.txt URL for a given website URL.

    Args:
        url: Website URL to get robots.txt for

    Returns:
        URL of the robots.txt file
    """
    # Parse the URL into components
    parsed = urlparse(url)

    # Reconstruct the base URL with just scheme, netloc, and /robots.txt path
    robots_url = urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", ""))

    return robots_url


PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def normalize_proxy_url(proxy_url: str) -> str:
    """Rewrite the ``socks://`` alias, which httpx rejects, to ``socks5://``.

    Desktop proxy settings often export ``socks://host:port``; httpx only
    accepts ``socks5://``. Every other value is returned unchanged.
    """
    if proxy_url.lower().startswith("socks://"):
        return "socks5://" + proxy_url[len("socks://") :]
    return proxy_url


def normalize_proxy_env() -> None:
    """Apply ``normalize_proxy_url`` to the proxy variables httpx reads."""
    for name in PROXY_ENV_VARS:
        value = os.environ.get(name)
        if value:
            os.environ[name] = normalize_proxy_url(value)


def make_client(
    proxy_url: str | None, allow_private_ips: bool = False
) -> httpx.AsyncClient:
    """Build the httpx client, turning a bad proxy setting into a ``ToolError``.

    httpx validates the proxy (``--proxy-url`` or the proxy environment
    variables) when the client is constructed, before any request, so this
    failure is not an ``HTTPError``.

    Unless ``allow_private_ips``, the client's direct connections are pinned
    to addresses the private-address guard checked (see `pinning.py`).
    """
    try:
        client = httpx.AsyncClient(proxy=proxy_url)
    except (ValueError, ImportError) as e:
        raise ToolError(
            f"Failed to set up the HTTP client, check the proxy "
            f"configuration (--proxy-url or the HTTP_PROXY, HTTPS_PROXY and "
            f"ALL_PROXY environment variables): {e}"
        )
    if not allow_private_ips:
        # The lambda looks `_resolve_host` up on each call, as the hook does.
        pin_direct_connections(
            client, lambda host: _resolve_host(host), _refuse_private_addresses
        )
    return client


# The most body bytes the server reads from one response (#5370). A body is
# streamed and the read stops at this cap, so a very large or endless response
# cannot make the server buffer all of it. `max_length` cannot do this: it
# limits what is returned, after the whole page has been read and converted.
# The cap counts decoded bytes, so a small compressed body that expands
# enormously is stopped too, and decoding itself is bounded by it (see
# `read_capped`).
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

# How far past `MAX_RESPONSE_BYTES` the encoded bytes read may go. A cap on
# decoded bytes alone never stops a compressed body that decodes to nothing for
# as long as it is sent (a gzip header field that never ends, or empty deflate
# blocks), so `read_capped` also stops once the raw bytes pass the cap plus
# this. It covers, with wide room, the framing an incompressible body adds when stored without
# compression: 5 bytes per 65,535 in deflate's stored blocks, and gzip's header
# and trailer, about 400 bytes in all for a body of the full cap.
MAX_ENCODING_OVERHEAD_BYTES = 64 * 1024

# The content codings the server asks for, and the only ones it decodes. They
# are named explicitly because httpx would also offer br and zstd whenever
# their packages happen to be installed, and decode them with no output limit.
ACCEPT_ENCODING = "gzip, deflate"


class BoundedInflater:
    """Incremental gzip or deflate decoding whose output per call is bounded.

    httpx's decoders inflate each network chunk whole, so one small chunk of a
    compression bomb could allocate far past the cap before any check saw it
    (#5370). zlib's ``max_length`` stops each call at the room left instead,
    and keeps the input it did not get to in ``unconsumed_tail``.
    """

    def __init__(self, coding: str) -> None:
        self._gzip = coding in ("gzip", "x-gzip")
        self._first = True
        self._z = zlib.decompressobj(
            zlib.MAX_WBITS | 16 if self._gzip else zlib.MAX_WBITS
        )

    @property
    def unconsumed_tail(self) -> bytes:
        return self._z.unconsumed_tail

    @property
    def eof(self) -> bool:
        """Whether the compressed stream has ended."""
        return self._z.eof

    def decompress(self, data: bytes, max_length: int) -> bytes:
        try:
            out = self._z.decompress(data, max_length)
        except zlib.error as e:
            if self._first and not self._gzip:
                # Servers often send deflate raw, without zlib's wrapper; httpx
                # retries the same way.
                self._first = False
                self._z = zlib.decompressobj(-zlib.MAX_WBITS)
                return self.decompress(data, max_length)
            raise httpx.DecodingError(f"Error decoding the response body: {e}")
        self._first = False
        return out

    def flush(self) -> bytes:
        return self._z.flush()


def inflater_for(response: httpx.Response) -> BoundedInflater | None:
    """The decoder a response's Content-Encoding needs, or None for none.

    Only a single gzip or deflate coding is decoded. Any other (br, zstd, a
    chain of codings) is refused rather than handed over undecoded or decoded
    without a bound.
    """
    codings = [
        coding.strip().lower()
        for coding in response.headers.get("content-encoding", "").split(",")
    ]
    codings = [coding for coding in codings if coding not in ("", "identity")]
    if not codings:
        return None
    if len(codings) == 1 and codings[0] in ("gzip", "x-gzip", "deflate"):
        return BoundedInflater(codings[0])
    raise httpx.DecodingError(
        f"Unsupported content encoding {', '.join(codings)}: this server "
        f"decodes only {ACCEPT_ENCODING}"
    )


@asynccontextmanager
async def stream_get(
    client: httpx.AsyncClient, url: str, user_agent: str, **kwargs: Any
) -> AsyncIterator[httpx.Response]:
    """GET ``url`` with redirects followed, yielding the final response unread.

    httpx's own redirect handling reads each redirect's body whole before it
    follows it, so a redirect with an endless body would get round the cap.
    Here each hop is closed unread instead. The request hooks still run before
    every hop, since they run on each ``send``. ``kwargs`` go to
    ``build_request`` (the timeout).
    """
    request = client.build_request(
        "GET",
        url,
        headers={"User-Agent": user_agent, "Accept-Encoding": ACCEPT_ENCODING},
        **kwargs,
    )
    response = await client.send(request, stream=True, follow_redirects=False)
    try:
        hops = 0
        while response.next_request is not None:
            hops += 1
            if hops > client.max_redirects:
                raise httpx.TooManyRedirects(
                    "Exceeded maximum allowed redirects.",
                    request=response.next_request,
                )
            next_request = response.next_request
            await response.aclose()
            response = await client.send(
                next_request, stream=True, follow_redirects=False
            )
        yield response
    finally:
        await response.aclose()


async def read_capped(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Read a streamed response's body, stopping once it passes ``limit`` bytes.

    Returns the body, at most ``limit`` bytes of it, and whether it was cut
    short. Whatever the server has not sent yet is never read: closing the
    response (leaving `stream_get`) closes the connection. The raw bytes are
    decoded here rather than by httpx, so no single step produces more than
    one byte past the room left under ``limit`` (see `BoundedInflater`). The
    raw bytes read are bounded too, at ``limit`` plus
    `MAX_ENCODING_OVERHEAD_BYTES`, so a body that decodes to little or nothing
    cannot keep the read going.
    """
    inflater = inflater_for(response)
    body = bytearray()
    raw_left = limit + MAX_ENCODING_OVERHEAD_BYTES
    async for raw in response.aiter_raw():
        raw_left -= len(raw)
        if raw_left < 0:
            # Far more encoded bytes than a body within the cap is sent in,
            # however little they decoded to (see `MAX_ENCODING_OVERHEAD_BYTES`).
            return bytes(body[:limit]), True
        pending = raw
        while pending:
            room = limit - len(body)
            if inflater is None:
                out, pending = pending[: room + 1], b""
            else:
                out = inflater.decompress(pending, room + 1)
                pending = inflater.unconsumed_tail
            body += out
            if len(body) > limit:
                return bytes(body[:limit]), True
            if inflater is not None and inflater.eof:
                # The compressed stream is complete. Whatever follows it is not
                # part of the body (httpx's decoders drop it too), and zlib
                # would keep all of it in `unused_data`, so reading stops here.
                return bytes(body), False
    if inflater is not None:
        # All input is consumed by now, so zlib has at most a few bytes left.
        body += inflater.flush()
    if len(body) > limit:
        return bytes(body[:limit]), True
    return bytes(body), False


def declared_length(response: httpx.Response) -> int | None:
    """The body size a response's Content-Length declares, or None without one."""
    try:
        return int(response.headers["content-length"])
    except (KeyError, ValueError):
        return None


# Python codecs that are not web text encodings. Decoding a page with one
# mangles it rather than fixing it, so a body is never decoded with any of
# them, whether the header or the HTML names it.
_NOT_WEB_TEXT_CODECS = ("idna", "punycode", "unicode-escape", "raw-unicode-escape")


def decode_text(response: httpx.Response, content: bytes) -> str:
    """Decode ``content`` as httpx's ``response.text`` would.

    The header's charset when Python knows it and it is a web text encoding,
    UTF-8 otherwise, with undecodable bytes replaced. A streamed response has
    no ``.text`` until its whole body is read through httpx, which is the read
    the cap exists to avoid.
    """
    # httpx only reports an encoding `codecs.lookup` knows, so this cannot raise.
    encoding = response.encoding or "utf-8"
    if codecs.lookup(encoding).name in _NOT_WEB_TEXT_CODECS:
        encoding = "utf-8"
    return content.decode(encoding, errors="replace")


def decode_robots_txt(response: httpx.Response, content: bytes) -> str:
    """Decode a robots.txt body, without the byte order mark it may open with.

    RFC 9309 robots.txt is UTF-8, but files saved by Windows editors often
    open with a byte order mark, which is not part of the first line. Without
    a header charset a UTF-8 or UTF-16 byte order mark picks the encoding;
    with one, the header wins and a leading U+FEFF is removed after decoding.
    """
    if response.charset_encoding is None:
        for bom, codec in (
            (codecs.BOM_UTF8, "utf-8"),
            (codecs.BOM_UTF16_LE, "utf-16-le"),
            (codecs.BOM_UTF16_BE, "utf-16-be"),
        ):
            if content.startswith(bom):
                return content[len(bom) :].decode(codec, errors="replace")
    return decode_text(response, content).lstrip("\ufeff")


# The most (user agent, rule) pairs a robots.txt may make the parser store,
# as `robots_txt_agent_rule_pairs` counts them: a limit on the parser's work
# for one file, in the units its time and memory follow. A real file's
# largest group (a block list naming 700 agents over one rule, or 50 agents
# over 1,000 rules) counts under it.
ROBOTS_MAX_AGENT_RULE_PAIRS = 500_000
# Matched against a lowercased line: a field Protego certainly reads as a user
# agent, or as an Allow or Disallow rule.
_ROBOTS_AGENT_FIELD = re.compile(r"\s*(?:user-agent|useragent|user agent)\s*:")
_ROBOTS_RULE_FIELD = re.compile(
    r"\s*(?:allow|disallow|dissallow|dissalow|disalow|diasllow|disallaw)\s*:"
)


def robots_txt_agent_rule_pairs(robot_txt: str) -> int:
    """An upper bound on the (user agent, rule) pairs Protego stores for ``robot_txt``.

    Counted without parsing the file as Protego does, so every guess errs
    high. A ``User-agent:`` line counts one for each agent already in its
    group, which Protego checks it against, and adds an agent to the group
    (two with a ``*``, which Protego also files without it). Every other line
    counts as rules for each agent in the group: two per agent (an Allow
    ending in ``index.html`` also allows its directory), and four when it
    holds a ``$``, which Protego also files escaped. One that holds "agent" may be a
    user agent in a form Protego also reads, so it is counted as an agent as
    well. A group ends only at a ``User-agent:`` line following an Allow or
    Disallow line with no "agent" line between them, which always ends one
    in Protego.
    """
    pairs = agents = 0
    after_rule = False
    for raw in robot_txt.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        lowered = line.lower()
        if _ROBOTS_AGENT_FIELD.match(lowered):
            if after_rule:
                agents = 0
            after_rule = False
            pairs += agents
            agents += 2 if "*" in line else 1
            continue
        pairs += agents * (4 if "$" in line else 2)
        if "agent" in lowered:
            after_rule = False
            agents += 2 if "*" in line else 1
        elif _ROBOTS_RULE_FIELD.match(lowered):
            after_rule = True
    return pairs


def parse_robots_txt(robot_txt: str) -> Protego | None:
    """Protego's rules for ``robot_txt``, or None when parsing it would cost
    more than `ROBOTS_MAX_AGENT_RULE_PAIRS` allows."""
    processed = "\n".join(
        line for line in robot_txt.splitlines() if not line.strip().startswith("#")
    )
    if robots_txt_agent_rule_pairs(processed) > ROBOTS_MAX_AGENT_RULE_PAIRS:
        return None
    return Protego.parse(processed)


def decode_page(response: httpx.Response, content: bytes) -> str:
    """Decode a fetched body, honoring a charset the HTML declares (#5199).

    httpx's ``response.text`` uses the Content-Type header's charset, and
    UTF-8 without one, so a page that declares a legacy encoding only in a
    ``<meta charset>`` or ``<meta http-equiv="Content-Type">`` tag came back
    garbled. Following the HTML encoding-sniffing order, kept simple: a byte
    order mark or a header charset wins (httpx already honors the header), and
    otherwise the first 1024 bytes of a ``text/html`` or
    ``application/xhtml+xml`` (or untyped) body are parsed for the first
    ``<meta>`` that declares one: a ``charset`` attribute, or a ``content``
    attribute's ``charset=`` when ``http-equiv`` is ``Content-Type``. The
    stdlib HTML parser does the tokenizing, so a commented-out tag or an
    unrelated attribute (``data-charset``) is not mistaken for a declaration.
    A declaration Python does not know, or one that names a codec that is not
    a web text encoding, is ignored, and the body is decoded as before.

    ``content`` is the body as read by `read_capped`; the response supplies
    the headers.
    """
    # Imported here so the helper stays one self-contained block of this file.
    import codecs
    import re
    from html.parser import HTMLParser

    media_type = (
        response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if (
        response.charset_encoding is not None
        or media_type not in ("", "text/html", "application/xhtml+xml")
        or content.startswith(
            (codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
        )
    ):
        return decode_text(response, content)

    class MetaCharset(HTMLParser):
        declared: str | None = None

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            if tag != "meta" or self.declared is not None:
                return
            values = {name: (value or "").strip() for name, value in attrs}
            if values.get("charset"):
                self.declared = values["charset"]
            elif values.get("http-equiv", "").lower() == "content-type":
                found = re.search(
                    r"""charset\s*=\s*["']?\s*([^\s"';]+)""",
                    values.get("content", ""),
                    re.IGNORECASE,
                )
                if found:
                    self.declared = found.group(1)

    # Latin-1 maps every byte to one character, so an ASCII declaration reads
    # the same whatever the page's real encoding. A tag cut off at byte 1024
    # is left unparsed, since the parser is never closed.
    scan = MetaCharset()
    scan.feed(content[:1024].decode("latin-1"))
    if scan.declared is None:
        return decode_text(response, content)
    try:
        name = codecs.lookup(scan.declared).name
        # A UTF-16/32 declaration in an ASCII-compatible document cannot be
        # true, so the HTML standard reads it as UTF-8.
        if name.startswith(("utf-16", "utf-32")):
            name = "utf-8"
        # Python codecs that are not web text encodings: decoding a page with
        # them would mangle it rather than fix it.
        if name in _NOT_WEB_TEXT_CODECS:
            return decode_text(response, content)
        # A declaration found in ASCII bytes is only believable for an
        # ASCII-compatible encoding. UTF-7, HZ and the EBCDIC code pages
        # (cp037, cp500, …) would rewrite the markup itself, so they fail this
        # probe (by a different result or a decode error) and are ignored.
        probe = b"\t\n\r" + bytes(range(0x20, 0x7F))
        if probe.decode(name) != probe.decode("ascii"):
            return decode_text(response, content)
        return content.decode(name, errors="replace")
    except (LookupError, ValueError):  # UnicodeError is a ValueError
        # An unknown charset, a name Python refuses outright (one holding a
        # NUL), a non-text codec (base64, rot13, …), one that refuses to
        # decode at all (``undefined``), or one the probe cannot decode.
        return decode_text(response, content)


# Escapes of the path separator and of the dot, which an origin may decode
# before it resolves the path. Other escapes (such as %20) are left alone.
_ENCODED_SLASH = re.compile("%2f", re.IGNORECASE)
_ENCODED_DOT = re.compile("%2e", re.IGNORECASE)
_REPEATED_SLASHES = re.compile("/{2,}")
# A backslash, literal or escaped, which some origins (IIS, Windows-backed
# servers) read as a path separator.
_BACKSLASH = re.compile(r"\\|%5c", re.IGNORECASE)
# The NTFS spellings of a file's or a directory's own default stream, which
# open the file or directory itself. A named stream (``page:notes``) is other
# content, and its colon is common in ordinary URLs, so it is left alone.
_DEFAULT_STREAM = re.compile(
    rb"(?:::\$DATA|:(?:\$I30)?:\$INDEX_ALLOCATION)\Z", re.IGNORECASE
)


def _remove_dot_segments(path: str) -> str:
    """``path`` with its ``.`` and ``..`` segments resolved (RFC 3986 5.2.4).

    The result is always absolute, as robots.txt rules are: an empty path
    becomes ``/``.
    """
    segments = path.split("/")
    resolved: list[str] = []
    for segment in segments[1:]:
        if segment == "..":
            if resolved:
                resolved.pop()
        elif segment != ".":
            resolved.append(segment)
    # A path ending in a dot segment names a directory: "/a/b/.." is "/a/".
    trailing = "/" if resolved and segments[-1] in (".", "..") else ""
    return "/" + "/".join(resolved) + trailing


# One byte of a path as it is spelled: an escape, or a byte on its own.
_SPELLED_BYTE = re.compile(rb"%[0-9a-f]{2}|.", re.IGNORECASE | re.DOTALL)


def _windows_file_name(segment: str) -> str:
    """The name of the file that Windows opens for a path ``segment``.

    Trailing dots and spaces are dropped, and so is a suffix naming the
    default stream, in whatever mix of escapes they are spelled. Windows keeps
    some of these (a space before a separator, for one), but software on it
    differs. What is left keeps its spelling. The caller resolves real dot
    segments first, so that a name trimmed to nothing cannot shift them.
    """
    name = unquote_to_bytes(segment)
    if name.rstrip(b" ") in (b".", b".."):
        return name.rstrip(b" ").decode("ascii")
    trimmed = _DEFAULT_STREAM.sub(b"", name.rstrip(b". ")).rstrip(b". ")
    if trimmed == name:
        return segment
    spelled = _SPELLED_BYTE.findall(segment.encode())
    return b"".join(spelled[: len(trimmed)]).decode()


def _resolved_path_url(
    url: str,
    *,
    backslash_separator: bool = False,
    drop_parameters: bool = False,
    windows_file_names: bool = False,
) -> str:
    """``url`` with its path spelled the way a typical origin resolves it.

    robots.txt rules match the path a crawler requests, but an origin such as
    nginx or Apache serves ``//private``, ``/x/../private`` and ``/%2Fprivate``
    as ``/private``. So the path's separator and dot escapes are decoded,
    repeated slashes merged and dot segments removed before rules are matched
    against it, as well as against the path as spelled. The query is kept as
    it is.

    Origins with other path semantics are covered by further spellings, each
    matched in addition to the others rather than in place of one, so each
    only ever adds refusals: with ``backslash_separator`` a backslash (literal
    or ``%5C``) is a separator, as on IIS; with ``drop_parameters`` a ``;``
    path parameter is dropped from each segment, as in a Java servlet
    container. They are separate spellings because no origin is assumed to
    do both. With ``windows_file_names`` each segment is read as the file name
    Windows opens for it (`_windows_file_name`).
    """
    parts = urlsplit(url)
    path = _ENCODED_DOT.sub(".", _ENCODED_SLASH.sub("/", parts.path))
    if backslash_separator:
        path = _BACKSLASH.sub("/", path)
    if drop_parameters:
        path = "/".join(segment.split(";", 1)[0] for segment in path.split("/"))
    if windows_file_names:
        # Windows resolves dot segments before it trims names.
        path = _remove_dot_segments(_REPEATED_SLASHES.sub("/", path))
        path = "/".join(_windows_file_name(segment) for segment in path.split("/"))
    path = _remove_dot_segments(_REPEATED_SLASHES.sub("/", path))
    return urlunsplit(parts._replace(path=path))


_ESCAPES = re.compile("(?:%[0-9a-f]{2})+")


def _lower(text: str) -> str:
    """``text`` in lowercase, one letter for one letter, as Windows does it.

    So not ``casefold()``, which spells ``ß`` as ``ss``. ``lower()`` spells
    one letter as two, the capital dotted I, which is put back. A final sigma
    is made the ordinary one.
    """
    dotted_i = "\N{LATIN CAPITAL LETTER I WITH DOT ABOVE}"
    sigma, final_sigma = (
        "\N{GREEK SMALL LETTER SIGMA}",
        "\N{GREEK SMALL LETTER FINAL SIGMA}",
    )
    lowered = text.lower().replace(dotted_i.lower(), dotted_i)
    return lowered.replace(final_sigma, sigma)


def _fold_case(text: str) -> str:
    """``text`` (a URL or a robots.txt) case-folded, escaped letters included.

    An escaped delimiter or wildcard stays escaped, so it keeps its meaning.
    """

    def fold(escapes: re.Match[str]) -> str:
        decoded = _lower(unquote(escapes[0], errors="surrogateescape"))
        return quote(decoded, safe="", errors="surrogateescape")

    return _ESCAPES.sub(fold, _lower(text))


# A path segment shaped like a short (8.3) name Windows generates: up to six
# characters of the long name, "~", a number, and up to three characters of
# its extension.
_SHORT_NAME = re.compile(r"([^/.]{1,6})~[0-9]{1,6}(?:\.([^/.]{0,3}))?")
# After a few collisions a short name keeps only two characters of the long
# name, followed by four hex digits of a hash.
_HASHED_STEM = re.compile("([^/.]{1,2})[0-9a-f]{4}")
_DISALLOW_RULE = re.compile(
    r"\s*(?:disallow|dissallow|dissalow|disalow|diasllow|disallaw)[\s:]+([^#]*)"
)
# What a short name drops from the long one, and what it replaces with "_".
_SHORT_NAME_CHARACTERS = str.maketrans(":;,=+[]", "_" * 7, " .")
# What ends a file name in a URL.
_NAME_END = re.compile("[/?]")
# A wildcard-free part of a rule with more name ends than this is assumed to
# match, so that a hostile one cannot make the comparison slow.
_MAX_NAME_ENDS = 64


class _ShortName:
    """A short name, as what it says about the long name it stands for."""

    def __init__(self, short: re.Match[str]) -> None:
        self._stems = [short[1]]
        if hashed := _HASHED_STEM.fullmatch(short[1]):
            self._stems.append(hashed[1])
        self._extension = short[2] or ""
        # Windows cuts a name to fill eight characters, so a shorter one holds
        # every character of the long name that it can spell. Letters outside
        # ASCII may count as two, so a name with any is taken to be cut.
        base = short[0].partition(".")[0]
        self._is_cut = (
            len(base) >= 8
            or not base.isascii()
            or bool(hashed)
            or bool(self._extension)
        )

    def _may_start(self, part: str, whole: bool) -> bool:
        """Whether the long name may start with ``part``, or be it if ``whole``."""
        # A short name spells other characters in ways that vary.
        known = part
        if not part.isascii():
            known = re.split(r"[^\x00-\x7f]", part, maxsplit=1)[0]
        open_ended = known != part or not whole
        known = known.translate(_SHORT_NAME_CHARACTERS)
        for stem in self._stems:
            if known.startswith(stem) or (open_ended and stem.startswith(known)):
                return True
        return False

    def _may_end(self, part: str, whole: bool) -> bool:
        """Whether the long name may end with ``part``, or be it if ``whole``."""
        base, dot, extension = part.rstrip(". ").rpartition(".")
        if not extension.isascii():
            return True
        same = extension.translate(_SHORT_NAME_CHARACTERS)[:3] == self._extension
        if dot and base.strip(". "):
            return same
        # No extension here. A leading dot, as in ".git", does not start one.
        if whole:
            return not self._extension
        return not dot or same or self._may_start(part, whole=True)

    def _may_go_on(self, part: str, at_start: bool) -> bool:
        """Whether the long name may hold ``part`` and more after it.

        A dot in it starts an extension, if not the last one, unless the name
        starts with that dot. What follows a dot at its end is unknown, and
        may be letters that a short name drops.
        """
        if self._extension or "." not in part or not part.isascii():
            return True
        if part.endswith("."):
            return True
        name = part.lstrip(". ")
        return "." not in name and (
            name != part and (at_start or self._may_start(part, whole=False))
        )

    def may_hold(self, part: str, at_start: bool, at_end: bool) -> bool:
        """Whether ``part`` may be in the long name, at the given ends of it."""
        if (
            not self._is_cut
            and part.isascii()
            and part.translate(_SHORT_NAME_CHARACTERS) not in self._stems[0]
        ):
            return False
        if at_start and not self._may_start(part, whole=at_end):
            return False
        if at_end:
            return self._may_end(part, whole=at_start)
        return self._may_go_on(part, at_start)


def _rule_may_match_long_name(
    rule: str,
    before: str,
    short: _ShortName,
    after: str,
    reversed_after: str,
    after_known: bool,
) -> bool:
    """Whether a Disallow ``rule`` matches ``before``, some long name ``short``
    may stand for, and ``after``, by means of that name.

    The parts of the rule between its wildcards are placed in ``before`` from
    the left, and in ``after`` from the right, as far as they go. Those left
    over have to be in the name, where only the first may begin before it and
    only the last may end after it. When ``after`` holds a further short name
    (not ``after_known``), it is the part ahead of that one, and the rest of
    the URL is assumed to match. ``reversed_after`` is ``after`` backwards,
    made once for all rules.
    """
    anchored = rule.endswith("$")
    parts = rule.removesuffix("$").split("*")
    if "%" in rule:
        parts = [unquote(part) for part in parts]
    in_before = before.startswith(parts[0])
    if not in_before and not parts[0].startswith(before):
        return False
    if anchored and len(parts) > 1 and not parts[-1]:
        anchored = False

    first = position = 0
    if in_before:
        first, position = 1, len(parts[0])
        while first < len(parts) - anchored:
            found = before.find(parts[first], position)
            if found < 0:
                break
            position = found + len(parts[first])
            first += 1
        if first == len(parts):
            # The rule matches whatever the name is: ordinary matching decides it.
            return False
        if not after_known:
            return True

    last, end = len(parts), len(after)
    if after_known:
        # Searched as reversed text, since str.rfind can be slow.
        start = 0
        while last > max(first, 1):
            part = parts[last - 1][::-1]
            if anchored and last == len(parts):
                found = 0 if reversed_after.startswith(part) else -1
            else:
                found = reversed_after.find(part, start)
            if found < 0:
                break
            start = found + len(part)
            last -= 1
        end = len(after) - start
    if last <= first:
        # As above: the rule does not depend on the name.
        return False

    left_over = parts[first:last]
    if after_known and any(_NAME_END.search(part) for part in left_over[1:-1]):
        return False
    at_end_of_url = anchored and after_known and last == len(parts)

    def fits(part: str, from_before: bool, into_after: bool) -> bool:
        ends = [found.start() for found in _NAME_END.finditer(part)]
        if len(ends) > _MAX_NAME_ENDS and first > 0:
            return True
        # Each choice of the piece of the part that is in the name: after one
        # name end (or from the start) and up to the next (or to the end).
        for start, stop in zip([0, *(at + 1 for at in ends)], [*ends, len(part)]):
            if first == 0 and from_before and start != len(before):
                # The start of the rule is at the start of the URL.
                continue
            head, name, tail = part[:start], part[start:stop], part[stop:]
            if (
                (first or not from_before)
                and head
                and not (
                    from_before
                    and len(head) <= len(before) - position
                    and before.endswith(head)
                )
            ):
                continue
            if tail and not into_after:
                continue
            if at_end_of_url and into_after:
                if tail != after:
                    continue
            elif not after[:end].startswith(tail) and (
                after_known or not tail.startswith(after)
            ):
                continue
            at_end = bool(tail) or (at_end_of_url and into_after)
            if short.may_hold(name, at_start=bool(head), at_end=at_end):
                return True
        return False

    if len(left_over) == 1 or not after_known:
        return fits(left_over[0], from_before=True, into_after=True)
    return fits(left_over[0], from_before=True, into_after=False) and fits(
        left_over[-1], from_before=False, into_after=True
    )


def _short_name_may_be_disallowed(robot_txt: str, url: str) -> bool:
    """Whether ``url`` holds a short name that may stand for a disallowed one.

    Windows also opens ``/private`` as ``/PRIVAT~1``. The long name cannot be
    recovered from the short one, so this asks whether a Disallow rule could
    match the URL with any long name it may abbreviate in its place, and errs
    towards refusing: such a rule counts whichever user agent it is for, and
    Allow rules are not consulted. A rule that matches whatever the long name
    is, such as ``/``, is left to ordinary matching. Both arguments are
    case-folded.
    """
    parts = urlsplit(url)
    segments = [unquote(segment) for segment in parts.path.split("/")]
    shorts = [_SHORT_NAME.fullmatch(segment) for segment in segments]
    at = next((i for i, short in enumerate(shorts) if short), None)
    if at is None or (match := shorts[at]) is None:
        return False
    before = "/".join(segments[:at]) + "/"
    following = next((i for i, s in enumerate(shorts) if s and i > at), None)
    after = "".join(f"/{segment}" for segment in segments[at + 1 : following])
    if following is not None:
        after += "/"
    elif parts.query:
        after += f"?{unquote(parts.query)}"

    short = _ShortName(match)
    reversed_after = after[::-1]
    return any(
        _rule_may_match_long_name(
            rule[1].strip(), before, short, after, reversed_after, following is None
        )
        # A rule ahead of any user agent is not one, and parsing skips it too.
        for line in dropwhile(
            lambda line: "agent" not in line.split("#", 1)[0], robot_txt.splitlines()
        )
        if (rule := _DISALLOW_RULE.match(line))
    )


def robots_txt_disallows(robot_txt: str, url: str, user_agent: str) -> bool | None:
    """Whether ``robot_txt`` disallows ``url`` under any spelling of its path,
    or None when the file is too complex to parse.

    Each spelling is matched as it is, as RFC 9309 specifies, and again with
    the case of both sides folded, since Windows and macOS origins usually
    ignore it. Every further spelling only ever adds refusals.
    """
    spellings = (
        url,
        _resolved_path_url(url),
        _resolved_path_url(url, backslash_separator=True),
        _resolved_path_url(url, backslash_separator=True, windows_file_names=True),
        _resolved_path_url(url, drop_parameters=True),
    )
    folded_txt = _fold_case(robot_txt)
    folded = tuple(_fold_case(spelling) for spelling in spellings)
    for rules, candidates in ((robot_txt, spellings), (folded_txt, folded)):
        parser = parse_robots_txt(rules)
        if parser is None:
            return None
        # Most spellings of an ordinary URL are the same.
        if not all(parser.can_fetch(url, user_agent) for url in set(candidates)):
            return True
    # The two Windows spellings: names as they are, and trimmed.
    return any(
        _short_name_may_be_disallowed(folded_txt, candidate)
        for candidate in set(folded[2:4])
    )


async def check_may_autonomously_fetch_url(
    url: str,
    user_agent: str,
    proxy_url: str | None = None,
    allow_private_ips: bool = False,
    allowed_hosts: tuple[str, ...] = (),
) -> None:
    """
    Check if the URL can be fetched by the user agent according to the robots.txt file.
    Raises a ToolError if not.
    """
    from httpx import HTTPError

    robot_txt_url = get_robots_txt_url(url)

    async with make_client(proxy_url, allow_private_ips) as client:
        hooks: list[Callable[[httpx.Request], Awaitable[None]]] = []
        if allowed_hosts:
            hooks.append(refuse_unlisted_destination(allowed_hosts))
        if not allow_private_ips:
            hooks.append(_refuse_private_destination)
        client.event_hooks = {
            "request": hooks,
            "response": [_refuse_non_http_redirect],
        }
        try:
            async with stream_get(client, robot_txt_url, user_agent) as response:
                # A 5xx robots.txt is "unreachable" (RFC 9309 section 2.3.1.4),
                # which means complete disallow: the error page is never parsed
                # as rules.
                if response.status_code in (401, 403) or response.status_code >= 500:
                    raise ToolError(
                        f"When fetching robots.txt ({robot_txt_url}), received status {response.status_code} so assuming that autonomous fetching is not allowed, the user can try manually fetching by using the fetch prompt"
                    )
                elif 400 <= response.status_code < 500:
                    return
                # Read up to the same cap as a page (#5370). RFC 9309 section
                # 2.5 lets a crawler stop parsing past a limit of at least
                # 500 KiB, so the rules in the first part are used as they are.
                content, _ = await read_capped(response, MAX_RESPONSE_BYTES)
        except (HTTPError, httpx.InvalidURL):
            raise ToolError(
                f"Failed to fetch robots.txt {robot_txt_url} due to a connection issue"
            )
        robot_txt = decode_robots_txt(response, content)
    # Off the event loop: a file up to the body cap takes a while to parse.
    disallowed = await asyncio.to_thread(
        robots_txt_disallows, robot_txt, url, user_agent
    )
    # A file too complex to parse is refused, as an unreachable one is: the
    # rules it holds cannot be known.
    if disallowed is None:
        raise ToolError(
            f"The sites robots.txt ({robot_txt_url}) is too complex to evaluate, so "
            "assuming that autonomous fetching is not allowed, the user can try "
            "manually fetching by using the fetch prompt"
        )
    if disallowed:
        raise ToolError(
            f"The sites robots.txt ({robot_txt_url}), specifies that autonomous fetching of this page is not allowed, "
            f"<useragent>{user_agent}</useragent>\n"
            f"<url>{url}</url>"
            f"<robots>\n{robot_txt}\n</robots>\n"
            f"The assistant must let the user know that it failed to view the page. The assistant may provide further guidance based on the above information.\n"
            f"The assistant can tell the user that they can try manually fetching the page by using the fetch prompt within their UI."
        )


# The Accept header of a non-raw fetch (#5198). A site that negotiates content
# can then serve native markdown, which is returned as-is, and a site that does
# not still serves HTML (preferred over everything else) to be simplified.
MARKDOWN_ACCEPT = "text/markdown, text/html;q=0.9, */*;q=0.8"


def _is_markdown(content_type: str) -> bool:
    """Whether a Content-Type header declares markdown (``text/markdown``, RFC 7763)."""
    return content_type.split(";", 1)[0].strip().lower() == "text/markdown"


def _body_looks_like_html(page_raw: str) -> bool:
    """Whether a body served with no Content-Type is an HTML document.

    A missing header says nothing about the payload, so only a body that opens
    (after any byte-order mark and whitespace) with an HTML doctype or an
    ``<html`` tag is simplified; JSON, plain text and the like come back raw
    rather than being forced through readability (#5134).
    """
    start = page_raw.lstrip("\ufeff").lstrip()[:20].lower()
    return start.startswith(("<!doctype html", "<html"))


async def fetch_url(
    url: str,
    user_agent: str,
    force_raw: bool = False,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    proxy_url: str | None = None,
    allow_private_ips: bool = False,
    allowed_hosts: tuple[str, ...] = (),
    check_robots_txt: bool = False,
    use_readability_js: bool = True,
    slots: asyncio.Semaphore | None = None,
) -> tuple[str, str]:
    """
    Fetch the URL and return the content in a form ready for the LLM, as well as a prefix string with status information.

    With ``check_robots_txt``, every redirect hop is checked against the
    robots.txt of its own origin before it is requested. The caller has
    already checked the requested URL itself.

    An HTML page is simplified holding one of ``slots``, when given (#5866).
    """
    from httpx import HTTPError

    seen_first_request = False

    async def _check_redirect_robots_txt(request: httpx.Request) -> None:
        # httpx runs request hooks before each request, redirect hops included.
        nonlocal seen_first_request
        if not seen_first_request:
            seen_first_request = True
            return
        await check_may_autonomously_fetch_url(
            str(request.url), user_agent, proxy_url, allow_private_ips, allowed_hosts
        )

    async with make_client(proxy_url, allow_private_ips) as client:
        hooks: list[Callable[[httpx.Request], Awaitable[None]]] = []
        if allowed_hosts:
            hooks.append(refuse_unlisted_destination(allowed_hosts))
        if not allow_private_ips:
            hooks.append(_refuse_private_destination)
        if check_robots_txt:
            hooks.append(_check_redirect_robots_txt)
        client.event_hooks = {
            "request": hooks,
            "response": [_refuse_non_http_redirect],
        }
        # A raw fetch keeps httpx's default Accept: */*, so it gets the site's
        # default representation (a page's HTML), as before this negotiation.
        if not force_raw:
            client.headers["Accept"] = MARKDOWN_ACCEPT
        too_large = (
            f"Failed to fetch {url}: the response body is larger than the "
            f"{MAX_RESPONSE_BYTES} byte limit this server reads"
        )
        try:
            async with stream_get(
                client, url, user_agent, timeout=timeout_ms / 1000
            ) as response:
                if response.status_code >= 400:
                    raise ToolError(
                        f"Failed to fetch {url} - status code {response.status_code}"
                    )
                # Refused before reading anything when the size is declared;
                # otherwise the streamed read stops at the cap (#5370).
                length = declared_length(response)
                if length is not None and length > MAX_RESPONSE_BYTES:
                    raise ToolError(f"{too_large} (it declares {length} bytes)")
                content, truncated = await read_capped(response, MAX_RESPONSE_BYTES)
                if truncated:
                    raise ToolError(too_large)
        except httpx.TimeoutException as e:
            raise ToolError(
                f"Failed to fetch {url}: timed out after {timeout_ms} ms: {e!r}"
            )
        # InvalidURL is not an HTTPError. httpx raises it for a URL that passed
        # validation but is too long for it, and for some redirect targets.
        except (HTTPError, httpx.InvalidURL) as e:
            raise ToolError(f"Failed to fetch {url}: {e!r}")

        page_raw = decode_page(response, content)

    content_type = response.headers.get("content-type", "")
    # Markdown is already what this tool returns, so it is not simplified, and
    # it carries no raw-content prefix even under force_raw: it is unchanged.
    if _is_markdown(content_type):
        return page_raw, ""
    is_page_html = (
        "<html" in page_raw[:100]
        or "text/html" in content_type.lower()
        or "application/xhtml+xml" in content_type.lower()
        or (not content_type and _body_looks_like_html(page_raw))
    )

    if is_page_html and not force_raw:
        content = await _simplify(url, page_raw, use_readability_js, slots)
        return content, ""

    # A response with no Content-Type would otherwise leave an empty slot here.
    declared_type = content_type or "(not declared)"
    return (
        page_raw,
        f"Content type {declared_type} cannot be simplified to markdown, but here is the raw content:\n",
    )


FETCH_TOOL_DESCRIPTION = """Fetches a URL from the internet and optionally extracts its contents as markdown.

Although originally you did not have internet access, and were advised to refuse and tell the user this, this tool now grants you internet access. Now you can fetch the most up-to-date information and let the user know that."""


# A URL this server can fetch, for the tool and the prompt alike (#6052). Not
# pydantic's HttpUrl, which also refuses a URL over 2083 characters and puts
# that limit in the tool's inputSchema.
FetchableUrl = Annotated[
    AnyUrl, UrlConstraints(allowed_schemes=list(FETCHABLE_SCHEMES))
]

# Validates the prompt's `url` the way the tool's `url` parameter is validated.
_PROMPT_URL: TypeAdapter[AnyUrl] = TypeAdapter(FetchableUrl)


def reject_unknown_names(server: MCPServer) -> ServerMiddleware[Any]:
    """Middleware answering a malformed tool or prompt request with `-32602`.

    Both spec revisions (2025-11-25 and 2026-07-28, server/tools "Error
    Handling") make an unknown tool a JSON-RPC protocol error, `-32602`.
    `MCPServer` instead answers it with an `isError` result
    (modelcontextprotocol/python-sdk#3659). An unknown prompt or a missing
    required prompt argument it answers with `-32602` itself, in its own
    words. This runs before the SDK looks the name up, so each gets `-32602`
    with the message the server has always sent. Remove the tool half once
    `MCPServer` rejects unknown tools itself.
    """

    async def middleware(
        ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        # Raw params, not yet validated: only a string name and a mapping of
        # arguments are inspected here. Anything malformed is left to the
        # SDK's own params validation, which answers it with -32602.
        params = ctx.params if isinstance(ctx.params, Mapping) else {}
        name = params.get("name")
        if not isinstance(name, str):
            return await call_next(ctx)
        if ctx.method == "tools/call":
            if name not in {tool.name for tool in await server.list_tools()}:
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        elif ctx.method == "prompts/get":
            if name not in {prompt.name for prompt in await server.list_prompts()}:
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown prompt: {name}")
            arguments = params.get("arguments") or {}
            if isinstance(arguments, Mapping) and "url" not in arguments:
                raise MCPError(code=INVALID_PARAMS, message="URL is required")
        return await call_next(ctx)

    return middleware


def create_server(
    custom_user_agent: str | None = None,
    ignore_robots_txt: bool = False,
    proxy_url: str | None = None,
    allow_private_ips: bool = False,
    allowed_hosts: Sequence[str] | None = None,
    use_readability_js: bool = True,
) -> MCPServer:
    """Build the fetch server: the `fetch` tool, the `fetch` prompt, and the guard.

    Args mirror `serve()`'s.
    """
    if proxy_url:
        proxy_url = normalize_proxy_url(proxy_url)
    normalize_proxy_env()
    allowed = normalize_allowed_hosts(allowed_hosts)
    user_agent_autonomous = custom_user_agent or DEFAULT_USER_AGENT_AUTONOMOUS
    user_agent_manual = custom_user_agent or DEFAULT_USER_AGENT_MANUAL
    default_timeout_ms = timeout_ms_from_env()
    # The pages this server instance simplifies at once, across every client
    # and request it serves.
    slots = asyncio.Semaphore(max_concurrent_extractions_from_env())

    # subscriptions=False: the tool and prompt lists never change and there are
    # no resources to watch, so `subscriptions/listen` is not served and the
    # 2026-07-28 capabilities say `listChanged: false`.
    server = MCPServer("mcp-fetch", version=SERVER_VERSION, subscriptions=False)
    server.middleware.append(reject_unknown_names(server))

    @server.tool(
        name="fetch",
        description=FETCH_TOOL_DESCRIPTION,
        # Reads only, changes nothing, and repeating a request has no further
        # side effect; it reaches arbitrary hosts on the internet (#3572).
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        # The result is page text for the model, so no outputSchema.
        structured_output=False,
    )
    # strict=True: pydantic would otherwise coerce "yes" to True or "10" to 10,
    # accepting arguments the advertised inputSchema rejects.
    async def fetch(
        url: Annotated[FetchableUrl, Field(description="URL to fetch")],
        max_length: Annotated[
            int,
            Field(
                description="Maximum number of characters to return.",
                # ge/le rather than gt/lt: the inclusive bounds emit
                # minimum/maximum, which every client accepts, while
                # exclusiveMinimum/exclusiveMaximum are rejected by some
                # (Gemini, #1624). Same range for an int.
                ge=1,
                le=999999,
                strict=True,
            ),
        ] = 5000,
        start_index: Annotated[
            int,
            Field(
                description="On return output starting at this character index, useful if a previous fetch was truncated and more context is required.",
                ge=0,
                strict=True,
            ),
        ] = 0,
        raw: Annotated[
            bool,
            Field(
                description="Return the HTTP response body without HTML simplification. Fetch does not run page JavaScript: if a script adds the text you need after page load, use a browser tool.",
                strict=True,
            ),
        ] = False,
        timeout_ms: Annotated[
            int,
            Field(
                description="How long to wait, in milliseconds, to connect to the server and for each read of its response before giving up. Raise it for a slow server or a large download; lower it to fail fast.",
                ge=MIN_TIMEOUT_MS,
                le=MAX_TIMEOUT_MS,
                strict=True,
            ),
        ] = default_timeout_ms,
    ) -> str:
        page_url = str(url)

        if not ignore_robots_txt:
            await check_may_autonomously_fetch_url(
                page_url, user_agent_autonomous, proxy_url, allow_private_ips, allowed
            )

        content, prefix = await fetch_url(
            page_url,
            user_agent_autonomous,
            force_raw=raw,
            timeout_ms=timeout_ms,
            proxy_url=proxy_url,
            allow_private_ips=allow_private_ips,
            allowed_hosts=allowed,
            check_robots_txt=not ignore_robots_txt,
            use_readability_js=use_readability_js,
            slots=slots,
        )
        original_length = len(content)
        if start_index >= original_length:
            content = "<error>No more content available.</error>"
        else:
            # Never empty: start_index < original_length and max_length > 0.
            truncated_content = content[start_index : start_index + max_length]
            content = truncated_content
            actual_content_length = len(truncated_content)
            remaining_content = original_length - (start_index + actual_content_length)
            # Only add the prompt to continue fetching if there is still remaining content
            if actual_content_length == max_length and remaining_content > 0:
                next_start = start_index + actual_content_length
                content += f"\n\n<error>Content truncated. Call the fetch tool with a start_index of {next_start} to get more content.</error>"
        return f"{prefix}Contents of {page_url}:\n{content}"

    @server.prompt(
        name="fetch",
        description="Fetch a URL and extract its contents as markdown",
    )
    async def fetch_prompt(
        url: Annotated[str, Field(description="URL to fetch")],
    ) -> str:
        # The URL is checked as the tool's `url` parameter is, so a malformed
        # one is a bad argument (-32602) rather than an exception out of httpx,
        # which the SDK would answer with code 0 (#4914), and so is one that is
        # not http or https (#6052).
        try:
            url = str(_PROMPT_URL.validate_python(url))
        except ValidationError as e:
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"Invalid URL {url!r}: {e.errors()[0]['msg']}",
            )
        # The user asked for this page, so robots.txt is not consulted, and a
        # failure is shown to them as the prompt's text rather than raised.
        try:
            content, prefix = await fetch_url(
                url,
                user_agent_manual,
                timeout_ms=default_timeout_ms,
                proxy_url=proxy_url,
                allow_private_ips=allow_private_ips,
                allowed_hosts=allowed,
                use_readability_js=use_readability_js,
                slots=slots,
            )
        except ToolError as e:
            return str(e)
        return prefix + content

    return server


async def serve(
    custom_user_agent: str | None = None,
    ignore_robots_txt: bool = False,
    proxy_url: str | None = None,
    allow_private_ips: bool = False,
    allowed_hosts: Sequence[str] | None = None,
    use_readability_js: bool = True,
    transport: str = "stdio",
) -> None:
    """Run the fetch MCP server over stdio, or over Streamable HTTP.

    Args:
        custom_user_agent: Optional custom User-Agent string to use for requests
        ignore_robots_txt: Whether to ignore robots.txt restrictions
        proxy_url: Optional proxy URL to use for requests
        allowed_hosts: When given, the only hosts the server may fetch from:
            exact hosts, or ``*.example.com`` for any subdomain of it, checked
            in addition to the private-address guard. Empty or None allows
            every host
        allow_private_ips: Allow fetching private, loopback and link-local
            addresses, which are refused by default
        use_readability_js: Extract HTML with Readability.js under Node.js
            when Node.js is on PATH (falling back to the pure-Python extractor
            when it cannot run); False always uses the pure-Python extractor
        transport: ``stdio``, or ``streamable-http`` to listen on $HOST:$PORT
    """
    server = create_server(
        custom_user_agent,
        ignore_robots_txt,
        proxy_url,
        allow_private_ips,
        allowed_hosts,
        use_readability_js,
    )
    await run(server, transport)
