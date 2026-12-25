"""Tests that a credential in a URL never reaches the client through an error.

`git_remote` redacts the URLs it lists, but a failed git command's message can
quote a remote URL too: a partial clone's lazy fetch from its promisor remote,
failing, reports the URL it tried, username or query and fragment included.
Tool errors (`ToolError`) and prompt errors (JSON-RPC -32602) go to the model
like any other output, so both pass every URL in their message through
`redact_url`. The protocol tests build a real partial clone whose promisor
remote fails, once with a 401 (where git quotes the username) and once with a
refused connection (where it quotes the query and fragment), and assert on what
the client receives; the unit tests pin `redact_urls_in` on message shapes.
"""

import http.server
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import git
import pytest
from conftest import connect, make_repo, rmtree, wire
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS
from test_eras import ERAS
from test_eras import connect as connect_era

from mcp_server_git.server import redact_urls_in

SECRET = "PROBETOKEN123"


@pytest.fixture(autouse=True)
def no_credential_prompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fetch that needs a credential fail at once, as on a server.

    No terminal prompt, no askpass program, and no global or system config, so
    no credential helper on the test machine answers the 401. No proxy either,
    so the fetch reaches the local stub and fails the way the test expects.
    """
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.delenv("SSH_ASKPASS", raising=False)
    for proxy in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(proxy, raising=False)
        monkeypatch.delenv(proxy.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")


class _Unauthorized(http.server.BaseHTTPRequestHandler):
    """Answers every request with a Basic challenge, as a host would a bad token."""

    def do_GET(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def unauthorized_port() -> Iterator[int]:
    """A local HTTP server that answers 401 to everything."""
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _Unauthorized)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def refused_port() -> Iterator[int]:
    """A local port that refuses connections: bound, so nothing else takes it,
    but never listening."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    yield sock.getsockname()[1]
    sock.close()


@pytest.fixture
def partial_clone(tmp_path: Path) -> Iterator[git.Repo]:
    """A blobless clone of a two-commit repository, with no blobs fetched.

    Any command that needs a file's contents has to lazy-fetch it from the
    promisor remote, which each test points at a URL that fails.
    """
    source = make_repo(tmp_path / "source")
    (tmp_path / "source" / "test.txt").write_text("changed\n")
    source.index.add(["test.txt"])
    source.index.commit("second commit")
    with source.config_writer() as config:
        config.set_value("uploadpack", "allowfilter", "true")
    clone_path = tmp_path / "clone"
    clone = git.Repo.clone_from(
        (tmp_path / "source").as_uri(),
        clone_path,
        multi_options=["--filter=blob:none", "--no-checkout"],
    )
    source.close()
    yield clone
    clone.close()
    rmtree(clone_path)


def point_origin_at(repo: git.Repo, url: str) -> None:
    repo.git.remote("set-url", "origin", url)


async def diff_error(repo: git.Repo) -> str:
    """The text of the error `git_diff` returns when its lazy fetch fails."""
    async with connect(None) as session:
        result = wire(
            await session.call_tool(
                "git_diff",
                {"repo_path": str(repo.working_dir), "target": "HEAD~1"},
            )
        )
    assert result["isError"] is True
    return result["content"][0]["text"]


async def test_username_token_is_redacted_from_a_failed_lazy_fetch(
    partial_clone: git.Repo, unauthorized_port: int
):
    point_origin_at(
        partial_clone, f"http://{SECRET}@127.0.0.1:{unauthorized_port}/r.git"
    )
    text = await diff_error(partial_clone)
    # The failure itself still reaches the client, with the URL it was about.
    assert f"'http://<redacted>@127.0.0.1:{unauthorized_port}'" in text
    assert SECRET not in text


@pytest.mark.parametrize(
    ("suffix", "shown"),
    [
        (f"?private_token={SECRET}", "?private_token=<redacted>"),
        (f"#{SECRET}", "#<redacted>"),
        # Whitespace in the token ends neither the URL nor its redaction.
        (f"?private_token=x {SECRET}", "?private_token=<redacted>"),
        (f"?private_token=x\u2028{SECRET}", "?private_token=<redacted>"),
        (f"#x {SECRET}", "#<redacted>"),
    ],
    ids=[
        "query",
        "fragment",
        "query-space",
        "query-line-separator",
        "fragment-space",
    ],
)
async def test_query_and_fragment_tokens_are_redacted_from_a_failed_lazy_fetch(
    partial_clone: git.Repo, refused_port: int, suffix: str, shown: str
):
    point_origin_at(partial_clone, f"http://127.0.0.1:{refused_port}/r.git{suffix}")
    text = await diff_error(partial_clone)
    assert f"http://127.0.0.1:{refused_port}/r.git{shown}" in text
    assert SECRET not in text


async def test_token_holding_a_newline_is_redacted(
    partial_clone: git.Repo, refused_port: int
):
    # git quotes this URL twice, in a warning and in the error.
    point_origin_at(
        partial_clone,
        f"http://127.0.0.1:{refused_port}/r.git?private_token=x\n{SECRET}",
    )
    text = await diff_error(partial_clone)
    assert "http://<redacted>" in text
    assert SECRET not in text


async def test_scheme_relative_address_is_redacted(partial_clone: git.Repo):
    # git reads it as a local path, and quotes it when there is none.
    point_origin_at(partial_clone, f"//{SECRET}@host.invalid/r.git")
    text = await diff_error(partial_clone)
    assert "//<redacted>@host.invalid/r.git' does not appear" in text
    assert SECRET not in text


@pytest.mark.parametrize(("mode", "negotiated"), ERAS)
async def test_prompt_error_is_redacted(
    partial_clone: git.Repo, unauthorized_port: int, mode: str, negotiated: str
):
    # prompts/get reports the same failure as a JSON-RPC error, not a result.
    point_origin_at(
        partial_clone, f"http://{SECRET}@127.0.0.1:{unauthorized_port}/r.git"
    )
    async with connect_era(mode, Path(partial_clone.working_dir)) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.get_prompt(
                "git_summarize_changes",
                {"repo_path": str(partial_clone.working_dir), "target": "HEAD~1"},
            )
    assert excinfo.value.error.code == INVALID_PARAMS
    assert "'http://<redacted>@127.0.0.1:" in excinfo.value.error.message
    assert SECRET not in excinfo.value.error.message


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # git's own quoting stays around a URL whose userinfo is redacted.
        (
            "fatal: could not read Password for 'https://tok@host': no prompt",
            "fatal: could not read Password for 'https://<redacted>@host': no prompt",
        ),
        # Where a query value ends in the text cannot be known, so the rest of
        # the message is withheld with it rather than guessed at.
        (
            "fatal: unable to access 'https://host/r.git?t=tok/': refused",
            "fatal: unable to access 'https://host/r.git?t=<redacted>",
        ),
        # Whitespace of any kind in the userinfo does not end the URL.
        ("a 'https://u:to k@host/r': b", "a 'https://<redacted>@host/r': b"),
        ("a 'https://u:to\tk@host/r': b", "a 'https://<redacted>@host/r': b"),
        ("a 'https://u:to\nk@host/r': b", "a 'https://<redacted>@host/r': b"),
        ("a 'https://u:to\u2028k@host/r': b", "a 'https://<redacted>@host/r': b"),
        # Text after a URL with no credential is kept, later lines included.
        (
            "unable to access 'https://host/r.git/': refused\nfatal: no fetch",
            "unable to access 'https://host/r.git/': refused\nfatal: no fetch",
        ),
        # Several URLs with no sign of a credential are shown as they are.
        ("a https://one/x b https://two/y", "a https://one/x b https://two/y"),
        # With one, which URL it belongs to is a guess: all are withheld.
        ("a https://one/x b https://tok@two/y", "a https://<redacted>"),
        ("a https://to k://en@one/x", "a https://<redacted>"),
        ("a https://one/x\nb https://two/y?t=tok", "a https://<redacted>"),
        ("a https://to 9://en@one/x", "a https://<redacted>"),
        # A scheme-relative address, but not a '//' inside a path.
        ("'//u:tok@host/r' is no repo", "'//<redacted>@host/r' is no repo"),
        ("/srv//r@x: not found", "/srv//r@x: not found"),
        # A remote-helper address is redacted as git_remote redacts it.
        ("a https::https://tok@two/y", "a https::https://<redacted>@two/y"),
        ("a https::https://to k@two/y b", "a https::<redacted>"),
        # An SSH username names an account and stays, as in git_remote.
        ("ssh://git@host/r.git", "ssh://git@host/r.git"),
        # Not a URL: an scp-like address, a path, plain text.
        (
            "git@host:org/r.git and /srv/r.git: not found",
            "git@host:org/r.git and /srv/r.git: not found",
        ),
        ("", ""),
    ],
)
def test_redact_urls_in(text: str, expected: str):
    assert redact_urls_in(text) == expected
