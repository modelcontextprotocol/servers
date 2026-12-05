"""Under --repository, a repository's own configuration cannot make git read files outside it.

`core.attributesFile`, `core.excludesFile` and `diff.orderFile` name files git
reads as it works. A repository's `.git/config` (or a file it includes, or a
worktree's `config.worktree`) setting one of them to a file outside the
allowed repository is refused, and no part of that file appears in the
result. Each checked-out submodule, nested ones included, is held to the same
rule, since git runs inside it under its own configuration. An `include.path`
or `includeIf.<condition>.path` in that configuration naming a file outside
is refused before any git command reads the configuration, at open and again
after a tool writes the working tree. Git older than 2.32 is refused under
--repository, since it follows a `.gitattributes` that is a symbolic link.
The same settings from the user's global or system configuration, and a
repository's own pointing inside it, still work.

Each test drives the real server through a client and asserts on what comes
back over the wire, except the unit tests of the helpers at the end.
"""

import os
import stat
import sys
from pathlib import Path

import git
import pytest
from conftest import connect, make_repo, wire

from mcp_server_git import server
from mcp_server_git.server import (
    _expand_config_path,
    _submodule_git_dirs,
    refuse_outside_includes,
)

MARKER = "outside/content+marker"
OUTSIDE_TEXT = f"pattern {MARKER}\n"


def text_of(result: dict[str, object]) -> str:
    content = result["content"]
    assert isinstance(content, list)
    return "".join(block["text"] for block in content)


@pytest.fixture(autouse=True)
def isolated_global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty global configuration, so the host's own cannot interfere."""
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    return global_config


def blocked_merge(root: Path) -> git.Repo:
    """A repository whose merge of `other` fails: an untracked file is in the way.

    `other` also changes a tracked file, so git reads the attributes before
    it stops on the untracked one.
    """
    repo = make_repo(root)
    repo.git.checkout("-q", "-b", "other")
    # A tracked change as well, so git reads attributes before it stops.
    (root / "test.txt").write_text("changed\n")
    (root / "u.txt").write_text("u\n")
    repo.index.add(["test.txt", "u.txt"])
    repo.index.commit("u")
    repo.git.checkout("-q", "main")
    (root / "u.txt").write_text("local\n")
    return repo


async def merge(root: Path) -> dict[str, object]:
    async with connect(root) as session:
        return wire(
            await session.call_tool(
                "git_merge", {"repo_path": str(root), "source_branch": "other"}
            )
        )


async def status(root: Path) -> dict[str, object]:
    async with connect(root) as session:
        return wire(await session.call_tool("git_status", {"repo_path": str(root)}))


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside" / "file"
    path.parent.mkdir()
    path.write_text(OUTSIDE_TEXT)
    return path


async def test_outside_attributes_file_is_refused_on_a_failing_merge(
    tmp_path: Path, outside: Path
):
    root = tmp_path / "repo"
    blocked_merge(root).git.config("core.attributesFile", str(outside))
    result = await merge(root)
    assert result["isError"] is True
    assert MARKER not in text_of(result)
    assert "core.attributesFile" in text_of(result)
    assert "outside the allowed repository" in text_of(result)


async def test_tilde_attributes_file_is_expanded_and_refused(
    tmp_path: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(outside.parent))
    root = tmp_path / "repo"
    blocked_merge(root).git.config("core.attributesFile", "~/file")
    result = await merge(root)
    assert result["isError"] is True
    assert MARKER not in text_of(result)
    assert "core.attributesFile" in text_of(result)


@pytest.mark.parametrize(
    "key", ["core.attributesFile", "core.excludesFile", "diff.orderFile"]
)
@pytest.mark.parametrize("value", ["absolute", "relative"])
async def test_outside_path_setting_is_refused(
    tmp_path: Path, outside: Path, key: str, value: str
):
    root = tmp_path / "repo"
    path = str(outside) if value == "absolute" else "../outside/file"
    make_repo(root).git.config(key, path)
    result = await status(root)
    assert result["isError"] is True
    assert key in text_of(result)
    assert MARKER not in text_of(result)


@pytest.mark.parametrize("key", ["include.path", "includeIf.gitdir:**/.path"])
async def test_setting_from_an_included_file_is_refused(
    tmp_path: Path, outside: Path, key: str
):
    root = tmp_path / "repo"
    repo = make_repo(root)
    # Untracked in the working tree: one in the Git directory is refused
    # sooner, as a file git writes.
    included = root / "included.cfg"
    included.write_text(f"[core]\n\texcludesFile = {outside.as_posix()}\n")
    repo.git.config(key, str(included))
    result = await status(root)
    assert result["isError"] is True
    assert "core.excludesFile" in text_of(result)


async def test_worktree_scope_setting_is_refused(tmp_path: Path, outside: Path):
    root = tmp_path / "repo"
    repo = make_repo(root)
    repo.git.config("extensions.worktreeConfig", "true")
    repo.git.config("--worktree", "core.attributesFile", str(outside))
    result = await status(root)
    assert result["isError"] is True
    assert "core.attributesFile" in text_of(result)


async def test_global_settings_outside_are_accepted(
    tmp_path: Path, outside: Path, isolated_global_config: Path
):
    isolated_global_config.write_text(
        f"[core]\n\tattributesFile = {outside.as_posix()}\n"
        f"\texcludesFile = {outside.as_posix()}\n"
        f"[diff]\n\torderFile = {outside.as_posix()}\n"
    )
    root = tmp_path / "repo"
    make_repo(root).close()
    result = await status(root)
    assert result["isError"] is False, result


async def test_settings_inside_the_repository_are_accepted(tmp_path: Path):
    root = tmp_path / "repo"
    repo = make_repo(root)
    (root / "attrs").write_text("*.txt text\n")
    repo.git.config("core.attributesFile", str(root / "attrs"))
    repo.git.config("core.excludesFile", "attrs")
    repo.git.config("diff.orderFile", str(Path(repo.git_dir) / "info" / "order"))
    result = await status(root)
    assert result["isError"] is False, result


async def test_settings_are_not_checked_without_repository(
    tmp_path: Path, outside: Path
):
    root = tmp_path / "repo"
    make_repo(root).git.config("core.excludesFile", str(outside))
    async with connect(None) as session:
        result = wire(await session.call_tool("git_status", {"repo_path": str(root)}))
    assert result["isError"] is False, result


@pytest.mark.parametrize(
    ("value", "expanded"),
    [
        ("plain", "plain"),
        (":(optional)plain", "plain"),
        ("~", "HOME"),
        ("~/x", "HOME/x"),
        ("%(prefix)/x", None),
        pytest.param(
            "~no-such-user-for-mcp-git-tests/x",
            None,
            marks=pytest.mark.skipif(
                os.name == "nt", reason="ntpath expands any ~user unchecked"
            ),
        ),
    ],
)
def test_expand_config_path(
    monkeypatch: pytest.MonkeyPatch, value: str, expanded: str | None
):
    monkeypatch.setenv("HOME", "HOME")
    assert _expand_config_path(value, windows=False) == expanded


def test_expand_config_path_named_user_on_windows():
    assert _expand_config_path("~someone/x", windows=True) is None


def test_expand_config_path_without_home(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOME", raising=False)
    assert _expand_config_path("~/x") is None


@pytest.mark.skipif(os.name == "nt", reason="looks a user up in the password file")
def test_expand_config_path_named_user():
    import pwd

    entry = pwd.getpwuid(os.getuid())
    assert _expand_config_path(f"~{entry.pw_name}/x") == f"{entry.pw_dir}/x"


def with_submodule(tmp_path: Path) -> tuple[git.Repo, Path]:
    """A repository at tmp_path/repo with a submodule checked out at `sub`."""
    source = make_repo(tmp_path / "subsrc")
    source.close()
    root = tmp_path / "repo"
    repo = make_repo(root)
    repo.git(c="protocol.file.allow=always").submodule(
        "add", "-q", str(tmp_path / "subsrc"), "sub"
    )
    repo.index.commit("sub")
    return repo, root / "sub"


async def call(root: Path, tool: str, **arguments: object) -> dict[str, object]:
    async with connect(root) as session:
        return wire(
            await session.call_tool(tool, {"repo_path": str(root), **arguments})
        )


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a file the server cannot read",
)
async def test_a_submodules_outside_attributes_file_is_refused(
    tmp_path: Path, outside: Path
):
    repo, sub = with_submodule(tmp_path)
    root = Path(repo.working_dir)
    git.Git(sub).config("core.attributesFile", str(outside))
    # A same-size change in the submodule makes git compare its contents,
    # reading attributes there; the unreadable file makes `git add` fail
    # after it has.
    text = (sub / "test.txt").read_text()
    (sub / "test.txt").write_text(text.upper())
    (root / "y.txt").write_text("y\n")
    unreadable = root / "z.txt"
    unreadable.write_text("z\n")
    unreadable.chmod(0)
    try:
        result = await call(root, "git_add", files=["."])
    finally:
        unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert result["isError"] is True
    assert MARKER not in text_of(result)
    assert "submodule at 'sub'" in text_of(result)
    assert "core.attributesFile" in text_of(result)


async def test_a_nested_submodules_setting_is_refused(tmp_path: Path, outside: Path):
    inner = make_repo(tmp_path / "inner")
    inner.close()
    middle = make_repo(tmp_path / "middle")
    middle.git(c="protocol.file.allow=always").submodule(
        "add", "-q", str(tmp_path / "inner"), "inner"
    )
    middle.index.commit("inner")
    middle.close()
    root = tmp_path / "repo"
    repo = make_repo(root)
    repo.git(c="protocol.file.allow=always").submodule(
        "add", "-q", str(tmp_path / "middle"), "middle"
    )
    repo.git(c="protocol.file.allow=always").submodule(
        "update", "--init", "--recursive", "-q"
    )
    git.Git(root / "middle" / "inner").config("diff.orderFile", str(outside))
    result = await status(root)
    assert result["isError"] is True
    assert "submodule at 'middle/inner'" in text_of(result)
    assert "diff.orderFile" in text_of(result)


async def test_a_submodule_setting_inside_is_accepted(tmp_path: Path):
    repo, sub = with_submodule(tmp_path)
    git.Git(sub).config("core.excludesFile", "ignored")
    result = await status(Path(repo.working_dir))
    assert result["isError"] is False, result


async def test_a_submodule_not_checked_out_is_skipped(tmp_path: Path):
    repo, _ = with_submodule(tmp_path)
    repo.git.submodule("deinit", "-q", "-f", "sub")
    result = await status(Path(repo.working_dir))
    assert result["isError"] is False, result


async def test_a_submodule_with_unreadable_configuration_is_refused(tmp_path: Path):
    repo, _ = with_submodule(tmp_path)
    config = Path(repo.git_dir) / "modules" / "sub" / "config"
    config.write_text(config.read_text() + "not a config line\n")
    result = await status(Path(repo.working_dir))
    assert result["isError"] is True
    assert "submodule at 'sub' that has a configuration git cannot read" in (
        text_of(result)
    )


async def test_a_submodule_with_unreadable_index_is_refused(tmp_path: Path):
    repo, _ = with_submodule(tmp_path)
    (Path(repo.git_dir) / "modules" / "sub" / "index").write_bytes(b"not an index")
    result = await status(Path(repo.working_dir))
    assert result["isError"] is True
    assert "submodule at 'sub' that has an index git cannot read" in text_of(result)


def test_submodule_git_dirs(tmp_path: Path):
    plain = tmp_path / "plain"
    (plain / ".git").mkdir(parents=True)
    assert _submodule_git_dirs(plain) == (plain / ".git", plain / ".git")

    linked = tmp_path / "linked"
    linked.mkdir()
    target = tmp_path / "gitdir"
    target.mkdir()
    (linked / ".git").write_text(f"gitdir: {target}\n")
    assert _submodule_git_dirs(linked) == (target, target)
    (target / "commondir").write_text("../common\n")
    assert _submodule_git_dirs(linked) == (target, target / "../common")

    (linked / ".git").write_text("not a gitfile\n")
    assert _submodule_git_dirs(linked) is None
    (linked / ".git").write_text(f"gitdir: {tmp_path / 'missing'}\n")
    assert _submodule_git_dirs(linked) is None
    assert _submodule_git_dirs(tmp_path / "absent") is None


def includes_refused(repo: git.Repo) -> bool:
    root = Path(repo.working_dir)
    try:
        refuse_outside_includes(repo, root, root)
    except ValueError as e:
        assert "includes configuration from a file outside" in str(e)
        return True
    return False


@pytest.mark.parametrize(
    "key", ["include.path", "includeIf.gitdir:/.path", "includeIf.onbranch:x.path"]
)
@pytest.mark.parametrize("exists", [True, False])
def test_an_outside_include_is_refused(
    tmp_path: Path, outside: Path, key: str, exists: bool
):
    repo = make_repo(tmp_path / "repo")
    target = outside if exists else outside.parent / "missing"
    repo.git.config(key, str(target))
    assert includes_refused(repo)


@pytest.mark.parametrize("value", ["~/file", "%(prefix)/etc/gitconfig"])
def test_an_expanded_include_is_refused(
    tmp_path: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, value: str
):
    monkeypatch.setenv("HOME", str(outside.parent))
    repo = make_repo(tmp_path / "repo")
    repo.git.config("include.path", value)
    assert includes_refused(repo)


def test_an_inside_include_is_accepted_and_followed(tmp_path: Path, outside: Path):
    root = tmp_path / "repo"
    repo = make_repo(root)
    # Relative to .git/config's directory, so `../inner.cfg` is in the tree.
    repo.git.config("include.path", "../inner.cfg")
    (root / "inner.cfg").write_text("[include]\n\tpath = inner.cfg\n")
    assert not includes_refused(repo)
    (root / "inner.cfg").write_text(f"[include]\n\tpath = {outside.as_posix()}\n")
    assert includes_refused(repo)


def test_an_include_in_the_git_directory_is_accepted(tmp_path: Path):
    repo = make_repo(tmp_path / "repo")
    (Path(repo.git_dir) / "extra.cfg").write_text("[user]\n\tname = x\n")
    repo.git.config("include.path", "extra.cfg")
    assert not includes_refused(repo)


@pytest.mark.skipif(sys.platform == "win32", reason="makes a symbolic link")
def test_an_include_through_a_symbolic_link_is_refused(tmp_path: Path, outside: Path):
    root = tmp_path / "repo"
    repo = make_repo(root)
    (root / "cfg").symlink_to(outside)
    repo.git.config("include.path", "../cfg")
    assert includes_refused(repo)


def test_a_worktree_include_is_refused(tmp_path: Path, outside: Path):
    repo = make_repo(tmp_path / "repo")
    repo.git.config("extensions.worktreeConfig", "true")
    repo.git.config("--worktree", "include.path", str(outside))
    assert includes_refused(repo)


def test_an_unreadable_inside_include_raises(tmp_path: Path):
    root = tmp_path / "repo"
    repo = make_repo(root)
    (root / "bad.cfg").write_text("not a config line\n")
    repo.git.config("include.path", "../bad.cfg")
    with pytest.raises(git.GitCommandError):
        includes_refused(repo)


def test_includes_are_not_checked_without_repository(tmp_path: Path, outside: Path):
    repo = make_repo(tmp_path / "repo")
    repo.git.config("include.path", str(outside))
    refuse_outside_includes(repo, tmp_path / "repo", None)


def test_a_global_include_is_not_read(
    tmp_path: Path, outside: Path, isolated_global_config: Path
):
    work = outside.parent / "work.gitconfig"
    work.write_text("[user]\n\tname = Work\n")
    isolated_global_config.write_text(f"[include]\n\tpath = {work.as_posix()}\n")
    repo = make_repo(tmp_path / "repo")
    assert not includes_refused(repo)


# Through the server: the include refusal comes before any git reads the configuration.


async def test_an_invalid_outside_include_is_refused_first(
    tmp_path: Path, outside: Path
):
    root = tmp_path / "repo"
    make_repo(root).git.config("include.path", str(outside))
    result = await status(root)
    assert result["isError"] is True
    assert "includes configuration from a file outside" in text_of(result)
    assert "bad config line" not in text_of(result)


async def test_a_valid_outside_include_is_refused(tmp_path: Path):
    other = make_repo(tmp_path / "other")
    other.git.remote("add", "origin", "https://host.example/private/project.git")
    root = tmp_path / "repo"
    make_repo(root).git.config("include.path", str(Path(other.git_dir) / "config"))
    result = await call(root, "git_remote")
    assert result["isError"] is True
    assert "host.example" not in text_of(result)


async def test_a_submodules_outside_include_is_refused(tmp_path: Path, outside: Path):
    repo, sub = with_submodule(tmp_path)
    git.Git(sub).config("include.path", str(outside))
    result = await status(Path(repo.working_dir))
    assert result["isError"] is True
    assert "submodule at 'sub' that includes configuration" in text_of(result)
    assert "bad config line" not in text_of(result)


async def test_an_include_a_checkout_writes_is_refused_before_it_is_read(
    tmp_path: Path, outside: Path
):
    root = tmp_path / "repo"
    repo = make_repo(root)
    (root / "inc.cfg").write_text("[x]\n\ty = 1\n")
    repo.index.add(["inc.cfg"])
    repo.index.commit("inc")
    repo.git.checkout("-q", "-b", "other")
    (root / "inc.cfg").write_text(f"[include]\n\tpath = {outside.as_posix()}\n")
    repo.index.add(["inc.cfg"])
    repo.index.commit("other")
    repo.git.checkout("-q", "main")
    repo.git.config("include.path", "../inc.cfg")
    result = await call(root, "git_checkout", branch_name="other")
    assert result["isError"] is True
    # A tracked file the configuration includes is refused when the call
    # opens the repository, before the checkout can rewrite it.
    assert "The repository's configuration includes '../inc.cfg'" in text_of(result)
    assert repo.active_branch.name == "main"
    assert "bad config line" not in text_of(result)
    assert str(outside) not in text_of(result)


async def test_the_check_after_a_checkout_refuses_an_include_it_writes(
    tmp_path: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    # The same checkout, with the refusal at open of a tracked include
    # turned off, so the check after the write is what stops the call.
    monkeypatch.setattr(server, "_refuse_includes_git_writes", lambda *_: None)
    root = tmp_path / "repo"
    repo = make_repo(root)
    (root / "inc.cfg").write_text("[x]\n\ty = 1\n")
    repo.index.add(["inc.cfg"])
    repo.index.commit("inc")
    repo.git.checkout("-q", "-b", "other")
    (root / "inc.cfg").write_text(f"[include]\n\tpath = {outside.as_posix()}\n")
    repo.index.add(["inc.cfg"])
    repo.index.commit("other")
    repo.git.checkout("-q", "main")
    repo.git.config("include.path", "../inc.cfg")
    result = await call(root, "git_checkout", branch_name="other")
    assert result["isError"] is True
    assert "no longer passes the --repository check" in text_of(result)
    assert "includes configuration from a file outside" in text_of(result)
    assert "bad config line" not in text_of(result)
    assert str(outside) not in text_of(result)


async def test_git_older_than_2_32_is_refused_with_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    make_repo(root).close()
    monkeypatch.setattr(git.Git, "version_info", property(lambda self: (2, 31, 0)))
    result = await status(root)
    assert result["isError"] is True
    assert "Git 2.32 or later is required with --repository" in text_of(result)
    async with connect(None) as session:
        result = wire(await session.call_tool("git_status", {"repo_path": str(root)}))
    assert result["isError"] is False, result
