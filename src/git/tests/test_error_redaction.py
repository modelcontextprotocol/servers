"""Tests that a credential in a URL never reaches the client through an error.

`git_remote` redacts the URLs it lists, but a failed git command's message can
quote a remote URL too: a partial clone's lazy fetch from its promisor remote,
failing, reports the URL it tried, username or query and fragment included.
Tool errors (`ToolError`) and prompt errors (JSON-RPC -32602) go to the model
like any other output, so both pass every URL in their message through
`redact_url`, and remove every remote-helper address, from the configuration or
as git resolves it, that `git_remote` withholds whole, since git quotes that
address with nothing to mark it as a URL. The protocol tests build a real
partial clone whose promisor remote fails, once with a 401 (where git quotes
the username) and once with a refused connection (where it quotes the query and
fragment), and assert on what the client receives; the unit tests pin
`redact_urls_in` on message shapes.
"""

import http.server
import socket
import sys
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

from mcp_server_git.server import _withheld_helper_addresses, redact_urls_in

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
        (f"?private_token={SECRET}", "?<redacted>"),
        (f"#{SECRET}", "#<redacted>"),
        # Whitespace in the token ends neither the URL nor its redaction.
        (f"?private_token=x {SECRET}", "?<redacted>"),
        (f"?private_token=x\u2028{SECRET}", "?<redacted>"),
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


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Git for Windows reads //host/... as a UNC path, with its own error",
)
async def test_scheme_relative_address_is_redacted(partial_clone: git.Repo):
    # git reads it as a local path, and quotes it when there is none.
    point_origin_at(partial_clone, f"//{SECRET}@host.invalid/r.git")
    text = await diff_error(partial_clone)
    assert "//<redacted>@host.invalid/r.git' does not appear" in text
    assert SECRET not in text


async def test_helper_address_with_no_scheme_is_redacted(
    partial_clone: git.Repo, refused_port: int
):
    # git quotes the address without its `http::`, so only the configuration
    # says it is one; git_remote shows it as `http::<redacted>`.
    point_origin_at(partial_clone, f"http::{SECRET}@127.0.0.1:{refused_port}/r.git")
    text = await diff_error(partial_clone)
    assert "<redacted>" in text
    assert SECRET not in text


async def test_helper_address_in_an_insteadof_base_is_redacted(
    partial_clone: git.Repo, refused_port: int
):
    # The remote's own URL is an alias; the address comes from the rewrite.
    base = f"http::{SECRET}@127.0.0.1:{refused_port}/"
    partial_clone.git.config(f"url.{base}.insteadOf", "alias:")
    point_origin_at(partial_clone, "alias:r.git")
    text = await diff_error(partial_clone)
    assert "<redacted>" in text
    assert SECRET not in text


@pytest.mark.parametrize("base", ["http::", "http::user:"])
@pytest.mark.parametrize("token", [SECRET, f"x\n{SECRET}"], ids=["plain", "newline"])
async def test_helper_address_joined_by_insteadof_is_redacted(
    partial_clone: git.Repo, refused_port: int, base: str, token: str
):
    # Neither the base nor the remote's own URL is the address git quotes:
    # git joins the two.
    partial_clone.git.config(f"url.{base}.insteadOf", "alias:")
    point_origin_at(partial_clone, f"alias:{token}@127.0.0.1:{refused_port}/r.git")
    text = await diff_error(partial_clone)
    assert "<redacted>" in text
    assert SECRET not in text


@pytest.mark.parametrize(("mode", "negotiated"), ERAS)
async def test_prompt_error_redacts_a_joined_helper_address(
    partial_clone: git.Repo, refused_port: int, mode: str, negotiated: str
):
    partial_clone.git.config("url.http::.insteadOf", "alias:")
    point_origin_at(partial_clone, f"alias:{SECRET}@127.0.0.1:{refused_port}/r.git")
    async with connect_era(mode, Path(partial_clone.working_dir)) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.get_prompt(
                "git_summarize_changes",
                {"repo_path": str(partial_clone.working_dir), "target": "HEAD~1"},
            )
    assert excinfo.value.error.code == INVALID_PARAMS
    assert "<redacted>" in excinfo.value.error.message
    assert SECRET not in excinfo.value.error.message


@pytest.mark.parametrize(
    ("directory", "content"),
    [("remotes", "URL: {url}\n"), ("branches", "{url}\n")],
    ids=["remotes", "branches"],
)
async def test_helper_address_in_a_legacy_remote_file_is_redacted(
    partial_clone: git.Repo, refused_port: int, directory: str, content: str
):
    # git reads the remote from these files, and `git config` does not.
    partial_clone.git.config("--unset-all", "remote.origin.url")
    legacy = Path(partial_clone.git_dir) / directory
    legacy.mkdir(exist_ok=True)
    url = f"http::{SECRET}@127.0.0.1:{refused_port}/r.git"
    (legacy / "origin").write_text(content.format(url=url))
    text = await diff_error(partial_clone)
    assert "<redacted>" in text
    assert SECRET not in text


async def test_helper_address_of_a_remote_in_the_global_config_is_redacted(
    partial_clone: git.Repo, refused_port: int
):
    # `git remote get-url` refuses a remote the repository does not configure.
    partial_clone.git.config("--remove-section", "remote.origin")
    for key, value in (
        ("url.http::.insteadOf", "alias:"),
        ("remote.origin.url", f"alias:{SECRET}@127.0.0.1:{refused_port}/r.git"),
        ("remote.origin.promisor", "true"),
        ("remote.origin.partialCloneFilter", "blob:none"),
    ):
        partial_clone.git.config("--global", key, value)
    text = await diff_error(partial_clone)
    assert "<redacted>" in text
    assert SECRET not in text


@pytest.mark.parametrize("address", ["/", "http", "//"])
async def test_short_helper_address_does_not_unmask_a_url(
    partial_clone: git.Repo, unauthorized_port: int, address: str
):
    # Another remote's address, short enough to occur inside the URL git
    # quotes, must not split that URL before its credential is redacted.
    point_origin_at(
        partial_clone, f"http://{SECRET}@127.0.0.1:{unauthorized_port}/r.git"
    )
    partial_clone.git.config("remote.other.url", f"file::{address}")
    text = await diff_error(partial_clone)
    assert SECRET not in text


@pytest.mark.parametrize(("mode", "negotiated"), ERAS)
async def test_prompt_error_redacts_a_helper_address(
    partial_clone: git.Repo, refused_port: int, mode: str, negotiated: str
):
    point_origin_at(partial_clone, f"http::{SECRET}@127.0.0.1:{refused_port}/r.git")
    async with connect_era(mode, Path(partial_clone.working_dir)) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.get_prompt(
                "git_summarize_changes",
                {"repo_path": str(partial_clone.working_dir), "target": "HEAD~1"},
            )
    assert excinfo.value.error.code == INVALID_PARAMS
    assert "<redacted>" in excinfo.value.error.message
    assert SECRET not in excinfo.value.error.message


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
        # Where a query ends in the text cannot be known, so it is withheld
        # from its '?' on, with the rest of the message, rather than guessed at.
        (
            "fatal: unable to access 'https://host/r.git?t=tok/': refused",
            "fatal: unable to access 'https://host/r.git?<redacted>",
        ),
        # A bare `?<token>` is withheld whatever follows it, an '=' included.
        (
            "unable to access 'https://host/r.git?tok/': a=b",
            "unable to access 'https://host/r.git?<redacted>",
        ),
        (
            "unable to access 'https://host/r.git#tok/': a=b",
            "unable to access 'https://host/r.git#<redacted>",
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


def test_only_addresses_git_remote_withholds_are_collected(repo: git.Repo):
    # A helper address that is a URL is redacted where git quotes it, as a
    # URL; only one git_remote shows as `<transport>::<redacted>` is collected.
    # Through git config: GitPython refuses to create a `::` remote.
    repo.git.config("remote.url.url", "https::https://tok@host/r.git")
    repo.git.config("remote.bare.url", "http::tok@host/r.git")
    repo.git.config("remote.plain.url", "https://host/r.git")
    assert _withheld_helper_addresses([repo]) == ["tok@host/r.git"]


@pytest.mark.parametrize("url", ["http::{}", "alias:{}"], ids=["helper", "joined"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("extensions.partialClone", "{url}"),
        ("remote.{url}.promisor", "true"),
        ("remote.{url}.partialCloneFilter", "blob:none"),
    ],
    ids=["extension", "promisor", "filter"],
)
def test_url_in_place_of_a_promisor_name_is_resolved(
    repo: git.Repo, key: str, value: str, url: str
):
    # Asked before any fetch, which would add more keys for the same remote.
    url = url.format(f"{SECRET}@host/r.git")
    repo.git.config("url.http::.insteadOf", "alias:")
    repo.git.config(key.format(url=url), value.format(url=url))
    assert _withheld_helper_addresses([repo]) == [f"{SECRET}@host/r.git"]


async def checkout_hook_error(repo: git.Repo, command: str) -> str:
    """The error `git_checkout` returns when its hook's `git <command>` fails."""
    repo.git.branch("other")
    hook = Path(repo.git_dir) / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ngit {command} || exit 1\n")
    hook.chmod(0o755)
    async with connect(None) as session:
        result = wire(
            await session.call_tool(
                "git_checkout",
                {"repo_path": str(repo.working_dir), "branch_name": "other"},
            )
        )
    assert result["isError"] is True
    return result["content"][0]["text"]


HOOK_COMMANDS = pytest.mark.parametrize(
    ("rewrite", "command"),
    [("insteadOf", "fetch origin"), ("pushInsteadOf", "push origin HEAD")],
    ids=["fetch", "push"],
)


@HOOK_COMMANDS
@pytest.mark.parametrize(
    "token",
    [SECRET, f"x\n{SECRET}", f"x\t{SECRET}"],
    ids=["plain", "newline", "tab"],
)
async def test_helper_address_in_a_failed_hook_is_redacted(
    repo: git.Repo, refused_port: int, rewrite: str, command: str, token: str
):
    # A hook can contact a remote that is no promisor, and git reports what the
    # hook printed when it fails.
    repo.git.config(f"url.http::.{rewrite}", "alias:")
    repo.git.config(
        "remote.origin.url", f"alias:{token}@127.0.0.1:{refused_port}/r.git"
    )
    text = await checkout_hook_error(repo, command)
    assert "<redacted>" in text
    assert SECRET not in text


@HOOK_COMMANDS
@pytest.mark.parametrize(
    ("directory", "content"),
    [("remotes", "URL: {url}\n"), ("branches", "{url}\n")],
    ids=["remotes", "branches"],
)
async def test_legacy_remote_in_a_failed_hook_is_redacted(
    repo: git.Repo,
    refused_port: int,
    rewrite: str,
    command: str,
    directory: str,
    content: str,
):
    repo.git.config(f"url.http::.{rewrite}", "alias:")
    legacy = Path(repo.git_dir) / directory
    legacy.mkdir(exist_ok=True)
    url = f"alias:{SECRET}@127.0.0.1:{refused_port}/r.git"
    (legacy / "origin").write_text(content.format(url=url))
    text = await checkout_hook_error(repo, command)
    assert "<redacted>" in text
    assert SECRET not in text


@pytest.mark.parametrize(
    ("key", "command"),
    [
        ("branch.other.remote", "fetch"),
        ("branch.other.pushRemote", "push"),
        ("remote.pushDefault", "push"),
    ],
)
async def test_url_in_place_of_a_remote_name_is_redacted(
    repo: git.Repo, refused_port: int, key: str, command: str
):
    # `git push -u <url>` writes the URL as the branch's remote.
    repo.git.config("url.http::.insteadOf", "alias:")
    repo.git.config("push.default", "current")
    repo.git.config(key, f"alias:{SECRET}@127.0.0.1:{refused_port}/r.git")
    text = await checkout_hook_error(repo, command)
    assert "<redacted>" in text
    assert SECRET not in text


def test_legacy_remote_is_found_from_a_linked_worktree(repo: git.Repo, tmp_path: Path):
    # The files are in the main repository's directory, not the worktree's own.
    legacy = Path(repo.git_dir) / "remotes"
    legacy.mkdir(exist_ok=True)
    (legacy / "origin").write_text(f"URL: http::{SECRET}@host/r.git\n")
    repo.git.worktree("add", str(tmp_path / "linked"), "-b", "linked")
    with git.Repo(tmp_path / "linked") as linked:
        assert _withheld_helper_addresses([linked]) == [f"{SECRET}@host/r.git"]
