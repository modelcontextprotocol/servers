# Fetch MCP Server

<!-- mcp-name: io.github.modelcontextprotocol/server-fetch -->

A Model Context Protocol server that provides web content fetching capabilities. This server enables LLMs to retrieve and process content from web pages, converting HTML to markdown for easier consumption.

Source: https://github.com/modelcontextprotocol/servers/tree/main/src/fetch

Requires MCP Python SDK 2.x (`mcp>=2.4,<3`).

> [!CAUTION]
> This server can access local/internal IP addresses and may represent a security risk. Exercise caution when using this MCP server to ensure this does not expose any sensitive data.
>
> By default the server refuses to fetch private, loopback, link-local and other non-public addresses, including cloud metadata endpoints such as `169.254.169.254`, and checks every redirect hop the same way. The `--allow-private-ips` argument turns this guard off; see [Customization - Private addresses](#customization---private-addresses). The server connects only to an address the guard checked, so a hostname cannot pass the check with one address and be fetched from another (DNS rebinding). A request sent through a proxy is the exception: the proxy resolves the hostname and makes the connection, so the address it reaches is not the server's to check, and a hostname the server cannot resolve itself (one only a proxy can resolve) is not checked at all.

The fetch tool will truncate the response, but by using the `start_index` argument, you can specify where to start the content extraction. This lets models read a webpage in chunks, until they find the information they need.

The markdown of an HTML page opens with the page's title as a `#` heading (its `og:title`, else its `<h1>` when the `<title>` holds it, else its `<title>` or `<h1>`), because the extraction drops a heading that repeats the title. It is not added when the markdown already opens with it, to a raw result, or to a page that failed to simplify.

### Available Tools

- `fetch` - Fetches a URL from the internet and extracts its contents as markdown.
    - `url` (string, required): URL to fetch, `http` or `https` only
    - `max_length` (integer, optional): Maximum number of characters to return (default: 5000)
    - `start_index` (integer, optional): Start content from this character index (default: 0)
    - `raw` (boolean, optional): Return the HTTP response body without HTML simplification (default: false). Fetch does not run page JavaScript, with or without `raw`: if a script adds the text you need after page load, use a browser tool
    - `timeout_ms` (integer, optional): HTTP request timeout for this call, in milliseconds, from 100 to 600000 (default: the server's timeout, 30000 unless configured; see [Customization - Timeout](#customization---timeout))
    - Annotations: `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: true` (it only reads, and it reaches arbitrary hosts on the internet)

### Prompts

- **fetch**
  - Fetch a URL and extract its contents as markdown
  - Arguments:
    - `url` (string, required): URL to fetch, `http` or `https` only

### Errors

- A failed fetch (a robots.txt refusal, an unreachable page, an HTTP error status, a refused private address, an unusable proxy setting, a response body over the [size limit](#response-size)) and arguments that do not match the tool's schema are returned as a tool result with `isError: true`, whose text starts `Error executing tool fetch:` and says what went wrong, so the model can read it and decide what to do.
- Calling a tool the server does not have is a JSON-RPC protocol error, `-32602` (`Unknown tool: <name>`), as the specification requires. So is getting a prompt it does not have (`Unknown prompt: <name>`), or the `fetch` prompt without its `url` (`URL is required`) or with a `url` that is not a valid `http` or `https` URL (`Invalid URL '<url>': <reason>`).
- A redirect to a URL that is not `http` or `https` is not followed, and the error names the target.
- When the `fetch` prompt's fetch fails, the prompt still returns: its message holds the reason the fetch failed.

The server is built on the MCP Python SDK's high-level `MCPServer`: the tool and the prompt are decorated functions, and their type hints and field descriptions are the input schema and the prompt's arguments.

### Response size

The server reads at most 5 MiB (5,242,880 bytes) of a response body, so a very large or endless response cannot exhaust its memory. The limit is fixed and counts the body after its content encoding is decoded, and decoding itself stops at the limit, so a small compressed body that expands enormously is stopped without being expanded. The encoded body bytes read (before `gzip` or `deflate` decoding) are limited as well, to 64 KiB past the limit (room for the framing of a body sent without compression), so a compressed body that decodes to little or nothing is stopped too. HTTP framing is not counted against the limit: the header of each chunk in a chunked response can carry extensions that the HTTP library reads and discards, so a server can make the fetch read far more bytes than the limit before the body reaches it, without the server's memory growing. The request timeout does not stop this, since it applies to each read rather than the whole transfer, and the same holds for a body sent very slowly; a client that needs to bound a whole fetch should cancel a tool call that runs too long. The server asks for, and decodes, only `gzip` and `deflate` (`Accept-Encoding: gzip, deflate`); a response in any other content encoding (`br`, `zstd`, or more than one encoding applied in turn) is refused with an error. A page whose `Content-Length` is over it is refused before any of the body is read; a page that streams past it is refused once it does. Either way the tool returns an error saying so (and the `fetch` prompt returns that message), rather than part of the page. A robots.txt over the limit is not refused: its rules are read from the first 5 MiB. Each redirect is followed without reading the redirect response's own body. `max_length` and `start_index` page through what was read, so they are not affected by this limit and do not raise it.

### Content negotiation

The tool and the prompt ask for markdown first, with the request header `Accept: text/markdown, text/html;q=0.9, */*;q=0.8`. A site that serves markdown through content negotiation sends it directly, and a `text/markdown` response is returned as-is: it is not simplified and carries no raw-content notice. A site that ignores the header sends what it always did, and HTML is simplified to markdown as before. A `raw` fetch keeps the default `Accept: */*`, so it gets whatever the site serves by default (for a web page, its HTML), unsimplified; a markdown response it receives anyway is returned as-is too.

### Protocol versions

The server speaks both eras of the Model Context Protocol over stdio, with nothing to configure: a **2026-07-28** client (discovered with `server/discover`, no session) and a **2025-11-25** client (the `initialize` handshake). The client's first request decides which. Tools and prompts behave the same in both. Methods the 2026-07-28 specification removes, such as `ping`, are answered only on a 2025-11-25 connection.

## Installation

Requires **Python 3.11.5 or newer**. `uvx` fetches a suitable interpreter on its own; with pip, install into an
environment on 3.11.5 or later.

Optionally: Install node.js, this will cause the fetch server to use a different HTML simplifier that is more robust.
Its JavaScript dependencies are then installed with npm on first use, which contacts the npm registry.
To keep the server from ever starting Node.js, see [Customization - HTML extraction](#customization---html-extraction).

### Using uv (recommended)

When using [`uv`](https://docs.astral.sh/uv/) no specific installation is needed. We will
use [`uvx`](https://docs.astral.sh/uv/guides/tools/) to directly run *mcp-server-fetch*.

### Using PIP

Alternatively you can install `mcp-server-fetch` via pip:

```
pip install mcp-server-fetch
```

After installation, you can run it as a script using:

```
python -m mcp_server_fetch
```

## Configuration

### Configure for Claude.app

Add to your Claude settings:

<details>
<summary>Using uvx</summary>

```json
{
  "mcpServers": {
    "fetch": {
      "command": "uvx",
      "args": ["mcp-server-fetch"]
    }
  }
}
```
</details>

<details>
<summary>Using docker</summary>

```json
{
  "mcpServers": {
    "fetch": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "mcp/fetch"]
    }
  }
}
```
</details>

<details>
<summary>Using pip installation</summary>

```json
{
  "mcpServers": {
    "fetch": {
      "command": "python",
      "args": ["-m", "mcp_server_fetch"]
    }
  }
}
```
</details>

### Configure for VS Code

For quick installation, use one of the one-click install buttons below...

[![Install with UV in VS Code](https://img.shields.io/badge/VS_Code-UV-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=fetch&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22mcp-server-fetch%22%5D%7D) [![Install with UV in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-UV-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=fetch&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22mcp-server-fetch%22%5D%7D&quality=insiders)

[![Install with Docker in VS Code](https://img.shields.io/badge/VS_Code-Docker-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=fetch&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22mcp%2Ffetch%22%5D%7D) [![Install with Docker in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Docker-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=fetch&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22mcp%2Ffetch%22%5D%7D&quality=insiders)

For manual installation, add the following JSON block to your User Settings (JSON) file in VS Code. You can do this by pressing `Ctrl + Shift + P` and typing `Preferences: Open User Settings (JSON)`.

Optionally, you can add it to a file called `.vscode/mcp.json` in your workspace. This will allow you to share the configuration with others.

> Note that the `mcp` key is needed when using the `mcp.json` file.

<details>
<summary>Using uvx</summary>

```json
{
  "mcp": {
    "servers": {
      "fetch": {
        "command": "uvx",
        "args": ["mcp-server-fetch"]
      }
    }
  }
}
```
</details>

<details>
<summary>Using Docker</summary>

```json
{
  "mcp": {
    "servers": {
      "fetch": {
        "command": "docker",
        "args": ["run", "-i", "--rm", "mcp/fetch"]
      }
    }
  }
}
```
</details>

### Customization - robots.txt

By default, the server will obey a websites robots.txt file if the request came from the model (via a tool), but not if
the request was user initiated (via a prompt). Every redirect hop of a tool fetch is checked against the robots.txt of
the host it leads to, the same way as the requested URL. A path is matched against the rules as it is spelled, as an
origin typically resolves it (`%2F` and `%2E` decoded, repeated slashes merged, `.` and `..` segments removed), as an
origin with Windows path semantics resolves it (the same, with a backslash or `%5C` also read as a separator, both with
each segment as it is and with any trailing dots, trailing spaces and default NTFS stream suffix, such as `::$DATA`,
dropped from it, since Windows or software on it may ignore them), and as a servlet container resolves it (the same, with a `;` parameter dropped
from each segment). The fetch is refused if any of these is disallowed, so `//private`, `/x/../private`,
`/x%5C..%5Cprivate` or `/x/..;/private` cannot get past `Disallow: /private`, nor `/private./page` past
`Disallow: /private/`.
Each is matched case-sensitively, as RFC 9309 specifies, and again ignoring case, since an origin on Windows or macOS
usually ignores it: `Disallow: /private` also refuses `/Private`. A segment shaped like a Windows short name, such as
`/PRIVAT~1`, is refused when a `Disallow` rule, for any user agent and whatever the `Allow` rules say, could match the
URL with a name it abbreviates in its place. A rule that matches whatever that name is, such as `Disallow: /`,
applies as usual instead. The long name cannot be known, so this can refuse a page
the rules allow: under `Disallow: /*archive`, `/blog-a~2/post` is refused, since its name could be `blog-archive`. When a
URL holds more than one short name, everything from the second on is assumed to match.
If the robots.txt request fails to connect, or is answered
with 401, 403 or a server error (5xx), the tool refuses the fetch rather than reading the response as rules (RFC 9309
treats a 5xx robots.txt as complete disallow); any other 4xx is treated as no rules. A byte order mark at the start of
a robots.txt is skipped. A robots.txt whose groups would make the parser store more than 500,000 user agent and rule
pairs is not parsed, and the fetch is refused as for an unreachable one. This can be disabled by adding the
argument `--ignore-robots-txt` to the `args` list in the configuration.

### Customization - Private addresses

By default, the server refuses any request, including a redirect hop or a robots.txt fetch, whose host resolves to an
address that is not globally routable: loopback (`127.0.0.0/8`, `::1`), private (`10.0.0.0/8`, `172.16.0.0/12`,
`192.168.0.0/16`, `fc00::/7`), link-local (`169.254.0.0/16`, `fe80::/10`), shared address space (`100.64.0.0/10`),
multicast, unspecified, documentation and the other IANA special-purpose ranges, including deprecated site-local
(`fec0::/10`). An IPv6 address outside global unicast (`2000::/3`) is refused unless it carries an IPv4 address: an
IPv4-mapped (`::ffff:0:0/96`), IPv4-translated (`::ffff:0:0:0/96`) or well-known NAT64 (`64:ff9b::/96`) address is
judged by the IPv4 address it carries; a deprecated IPv4-compatible address (`::/96`, such as `::127.0.0.1`) is
refused whatever IPv4 it carries. A hostname is refused if any one of its addresses is in those ranges.
The client receives an error naming the refused address.

The address that is checked is the address the server connects to. When it opens a connection the server resolves the
hostname itself, checks every address in that answer, and connects to one of those addresses directly, so the name is
not looked up again in between: a hostname whose DNS answer changes from a public address to a private one between the
check and the connection (DNS rebinding) is refused. This holds for every connection the server opens, redirect hops
and robots.txt fetches included. The request still carries the hostname in its `Host` header, and an HTTPS connection
still sends it as the TLS server name and verifies the certificate against it, not against the address.

A request that goes through a proxy (`--proxy-url`, or the proxy environment variables) is different, because the
server connects to the proxy and the proxy resolves the hostname and connects to it. The hostname is still checked
against what it resolves to for the server, but the proxy's own lookup is not pinned to that answer, and a hostname
only the proxy can resolve is not checked.

To fetch from local or internal hosts (a development server, an intranet page), add the argument
`--allow-private-ips` to the `args` list in the configuration.

### Customization - Allowed hosts

By default the server may fetch from any host (subject to the private-address guard above). To restrict it to the
hosts you name, add `--allowed-hosts` followed by one or more entries to the `args` list (the argument can also be
repeated). Each entry is one of:

- an exact host name, such as `docs.python.org`, which matches that host only, not its subdomains;
- `*.` followed by a domain, such as `*.github.com`, which matches every subdomain of it at any depth
  (`api.github.com`, `a.b.github.com`) but not `github.com` itself: list both to allow both;
- an IP address, such as `203.0.113.7` or `2001:db8::7`, which matches a URL that uses that address literally.

A wildcard applies to domain names only. An entry that puts `*.` in front of an IP address or of a numeric suffix of
one, such as `*.10.0.0.1` or `*.0.0.1`, is refused at startup, and a URL that uses an IP address is only ever matched
by an entry naming that exact address.

Matching ignores case and a trailing dot, and an internationalized name may be given in either its Unicode or its
`xn--` form. An entry names a host only, so it carries no scheme, port or path. The list is checked before every request
the server sends, by the host name in the URL rather than by the addresses it resolves to: the requested page, its
robots.txt check, and every redirect hop of either, from the tool and from the prompt alike. A request to any other host
is refused before it is sent, and the client receives an error naming the refused host.

The allowlist and the private-address guard are separate checks, and a request must pass both. Listing an internal
host, such as `localhost` or `10.0.0.5`, does not by itself let the server reach it: that also needs
`--allow-private-ips`, which in turn does not lift the allowlist.

```json
{
  "mcpServers": {
    "fetch": {
      "command": "uvx",
      "args": ["mcp-server-fetch", "--allowed-hosts", "docs.python.org", "*.wikipedia.org"]
    }
  }
}
```

### Customization - User-agent

By default, depending on if the request came from the model (via a tool), or was user initiated (via a prompt), the
server will use either the user-agent
```
ModelContextProtocol/1.0 (Autonomous; +https://github.com/modelcontextprotocol/servers)
```
or
```
ModelContextProtocol/1.0 (User-Specified; +https://github.com/modelcontextprotocol/servers)
```

This can be customized by adding the argument `--user-agent=YourUserAgent` to the `args` list in the configuration.

### Customization - Timeout

The HTTP request for the page waits up to 30 seconds (30000 ms) by default: to connect, and then for each read of the
response. It bounds each of those separately, not the whole download, so a large page that keeps arriving is not cut
off. A request that times out fails with a tool error saying how long it waited.

The timeout can be set at three levels, the most specific winning:

1. The `fetch` tool's `timeout_ms` argument, for one call (for example `120000` for a large download, or `5000` to
   fail fast).
2. The argument `--timeout-ms=60000` in the `args` list in the configuration, for every call.
3. The `FETCH_TIMEOUT_MS` environment variable (for example `"env": {"FETCH_TIMEOUT_MS": "60000"}` in the
   configuration), for every call when `--timeout-ms` is not given.

The server-wide value also applies to the `fetch` prompt, and is the default the tool advertises for `timeout_ms`.
Every level takes a whole number of milliseconds from 100 to 600000 (10 minutes); the server refuses to start with a
value outside that range, and the tool refuses such a `timeout_ms`. This is the HTTP request timeout only: the
robots.txt check before an autonomous fetch keeps its own 5-second timeout, and HTML extraction has limits of its own
(see [Customization - HTML extraction](#customization---html-extraction)).

### Customization - Proxy

The server can be configured to use a proxy by using the `--proxy-url` argument.

Without `--proxy-url`, the server uses the proxy in the standard `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`
environment variables (honoring `NO_PROXY`). Both `http(s)://` and SOCKS5 proxies are supported (SOCKS support is
installed with the server). A `socks://` proxy URL, as many desktop proxy settings export it, is treated as
`socks5://`. A proxy setting the server cannot use makes each fetch fail with a tool error that says so.

### Customization - Concurrent extractions

At most 4 pages are simplified at once, across every client the server serves. Simplifying a page is the costly part of
a fetch (a Node.js process and a Python process, each allowed up to the page's deadline, and the Python one up to 2 GiB
of memory), so the cap bounds what concurrent requests can take together. A page beyond it waits for a slot; the wait
counts against its 60 second deadline, and a page that gets no slot in time fails with a tool error saying the server is
busy. Fetches that simplify nothing (`raw`, Markdown, JSON, plain text) take no slot, and a fetch the client cancels
gives its slot back once its work has stopped (see [Customization - HTML
extraction](#customization---html-extraction)).

Set the cap, from 1 to 64, with `--max-concurrent-extractions` in the `args` list, or with the
`FETCH_MAX_CONCURRENT_EXTRACTIONS` environment variable when the flag is not given. An invalid value stops the server at
startup.

```json
{
  "mcpServers": {
    "fetch": {
      "command": "uvx",
      "args": ["mcp-server-fetch", "--max-concurrent-extractions", "2"]
    }
  }
}
```

### Customization - HTML extraction

HTML is converted to Markdown with [readabilipy](https://github.com/alan-turing-institute/ReadabiliPy). When Node.js 14
or newer is on the `PATH`, the server runs Mozilla's Readability.js (readabilipy's `ExtractArticle.js`) in a Node.js
subprocess; otherwise it uses readabilipy's pure-Python extractor, which keeps headings and text but drops link targets.
The subprocess runs off the server's event loop, so other requests are answered while it works, and under a timeout of
30 seconds or half the time left before the page's deadline (below), whichever is shorter: a Node.js that hangs is
killed, together with anything it started, and that page is extracted with the pure-Python extractor instead. If
Readability.js fails in any other way, the same fallback is used. Every reason for a fallback is written to stderr (the
server's log), never to stdout, which carries the protocol.

The rest of the work (the pure-Python extractor, the conversion to Markdown and the page title) runs in a separate
Python process. **Simplifying a page has one deadline, 60 seconds from when the page has been read**, which every stage
draws from: waiting for an extraction slot (see [Customization - Concurrent
extractions](#customization---concurrent-extractions)), each Readability.js run, and each run of that process. When the
deadline passes, the process is stopped and the tool returns `<error>Page failed to be simplified from HTML</error>` for
the page; it returns the same when the process fails. The deadline does not cover the download, which `timeout_ms`
bounds (see [Customization - Timeout](#customization---timeout)), nor, on the first page after the server starts, the
one-time npm install described below. **When the client cancels the request**, the process working on its page is killed,
together with anything it started, and no later stage runs. Only the one-time check for Node.js and its npm install,
once under way, are left to finish, because later requests use their result; the request that started them keeps its
slot until they do. The Python process is limited
to 2 GiB of memory on every platform: on Linux by its address-space limit, on Windows by a job object, and on macOS,
which refuses both, by the server checking its memory footprint every 50 ms and stopping it once it is over, so there
the limit holds to within what it can allocate in that time. If Windows refuses the job object, that is written to
stderr and only the deadline bounds that process's memory.
The Markdown is capped at 10 MiB (twice the HTML the server reads); longer Markdown is cut there and ends with a note
saying so. Table cells' `colspan` values are limited before conversion, so that a table's Markdown stays proportional to
its HTML: across a page, cells may span at most as many extra columns as the page has cells, or 1000 if that is more.
MathML is written out as linear text (an `<mfrac>` of 17 and 64 as `17/64`, a superscript as `x^2`, a square root as
`sqrt(2)`), so an equation keeps its meaning in the Markdown; `raw` returns the original MathML. Readability.js's result
is read up to 20 MiB; a larger one counts as a failure, and that page is extracted with the pure-Python extractor.

The page is passed to that process over a pipe, so the pure-Python extractor writes no files and works on a read-only
filesystem. Readability.js reads and writes its input and output in a temporary directory; when none can be created,
the page is extracted with the pure-Python extractor.

**Readability.js's dependencies are installed with npm on first use, which reaches the npm registry.** readabilipy
ships only the `package.json` for its JavaScript (`@mozilla/readability`, `jsdom`, `minimist`). The first time the
server extracts HTML with Node.js on the `PATH` and those packages missing, it runs `npm install` in readabilipy's
`javascript` directory, inside that tool call, so:

- `registry.npmjs.org` belongs in the egress allowlist of a deployment that restricts outbound traffic, unless the
  packages are installed ahead of time (below) or Readability.js is turned off. Without it the install fails and the
  server uses the pure-Python extractor.
- The JavaScript that runs is resolved from readabilipy's unpinned version ranges when it is installed, so pinning
  `mcp-server-fetch` does not pin it.
- The install runs at most once per server process, under a 120 second timeout. Its output goes to stderr. If it
  fails, or Node.js is missing or older than 14, the server uses the pure-Python extractor until it is restarted.

To install the packages ahead of time (in a container image, say), run `npm install` in readabilipy's `javascript`
directory from the Python environment the server runs in; the server then finds them and installs nothing:

```bash
cd "$(python -c "import os, readabilipy; print(os.path.join(os.path.dirname(readabilipy.__file__), 'javascript'))")"
npm install --no-audit --no-fund
```

Readability.js discards hidden elements. Pages rendered progressively on the server often send a visible loading
shell, then the real content in a container hidden (`display: none`, `visibility: hidden`, `hidden`) until scripts
run in the browser. When a hidden element other than navigation or similar page furniture holds more text than
Readability.js extracted, the server unhides it and runs Readability.js again, keeping that result only if it has more
text. Other pages are extracted once, exactly as before.

To always use the pure-Python extractor, add the argument `--no-readability-js` to the `args` list in the
configuration. The server then never starts Node.js (or npm), whether or not it is installed, and never contacts the
npm registry.

## Streamable HTTP

The server talks over stdio by default. With `--transport streamable-http` it
runs on its own as an HTTP service instead, serving one MCP endpoint, `/mcp`,
to any number of clients of either protocol era:

```sh
uvx mcp-server-fetch --transport streamable-http
```

It listens on `127.0.0.1:3001` unless `HOST` and `PORT` say otherwise (for
example `PORT=8080`); `HOST=0.0.0.0` exposes it to every machine that can reach
this one, so set it deliberately. Point a client at the URL, such as
`http://127.0.0.1:3001/mcp`, instead of giving it a command:

```json
{
  "mcpServers": {
    "fetch": { "type": "http", "url": "http://127.0.0.1:3001/mcp" }
  }
}
```

Every other option works as it does over stdio. A browser page from any origin but localhost is refused with `403`, whatever `HOST` is, to guard against DNS rebinding; on loopback the SDK also checks each request's `Host` header.

## Windows Configuration

If you're experiencing timeout issues on Windows, you may need to set the `PYTHONIOENCODING` environment variable to ensure proper character encoding:

<details>
<summary>Windows configuration (uvx)</summary>

```json
{
  "mcpServers": {
    "fetch": {
      "command": "uvx",
      "args": ["mcp-server-fetch"],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```
</details>

<details>
<summary>Windows configuration (pip)</summary>

```json
{
  "mcpServers": {
    "fetch": {
      "command": "python",
      "args": ["-m", "mcp_server_fetch"],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```
</details>

This addresses character encoding issues that can cause the server to timeout on Windows systems.

Readability.js works on Windows as it does elsewhere: the server finds Node.js and npm (`npm.cmd`) on the `PATH`, and
installs Readability.js's dependencies on first use as described in
[Customization - HTML extraction](#customization---html-extraction). Only the absolute directories on the `PATH` are
searched, on every platform: a `node` or `npm` in the directory the server was started from is never run, as Windows
would otherwise do, and the `taskkill` that stops a timed-out child is run from `%SystemRoot%\System32`.

## Debugging

You can use the MCP inspector to debug the server. For uvx installations:

```
npx @modelcontextprotocol/inspector uvx mcp-server-fetch
```

Or if you've installed the package in a specific directory or are developing on it:

```
cd path/to/servers/src/fetch
npx @modelcontextprotocol/inspector uv run mcp-server-fetch
```

## Development

From `src/fetch`:

```
uv sync --frozen --all-extras --dev
uv run --frozen pytest
```

The tests drive `serve()` through an MCP `ClientSession` in-process (and, in `tests/test_eras.py`, through a `Client` as a 2026-07-28 and as a 2025-11-25 client), with HTTP mocked, so they need no network. The HTML extraction tests need Node.js and npm on `PATH` (the server uses Readability.js when Node is present and a pure-Python fallback when it is not), and the first run installs Readability.js's dependencies from the npm registry.

Coverage, measured per file with branch coverage:

```
uv run --frozen pytest --cov --cov-report=term-missing --cov-report=json
```

This writes `coverage.json` (git-ignored). The command reports coverage but does not enforce a threshold; the target is at least 90% of lines and 90% of branches for every file under `src/mcp_server_fetch`.

## Contributing

We encourage contributions to help improve mcp-server-fetch. Bug reports, ideas for new tools, enhancements to existing functionality, and documentation improvements are all valuable.

For examples of other MCP servers and implementation patterns, see:
https://github.com/modelcontextprotocol/servers

Contributions arrive as **issues, not pull requests**: the repository maintainers do the implementation. Open an issue with the [bug report or feature request form](https://github.com/modelcontextprotocol/servers/issues/new/choose), and if you have already prototyped a change, share the prompt you used rather than a diff. See [CONTRIBUTING.md](https://github.com/modelcontextprotocol/servers/blob/main/CONTRIBUTING.md) for the full policy.

## License

mcp-server-fetch is licensed under the MIT License. This means you are free to use, modify, and distribute the software, subject to the terms and conditions of the MIT License. For more details, please see the LICENSE file in the project repository.
