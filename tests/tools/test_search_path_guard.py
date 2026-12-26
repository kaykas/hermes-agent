import os

from tools.builtin.files import search as file_operations
from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.search import _virtual_fs_search_exclusions


def ops(home, monkeypatch):
    monkeypatch.setattr(file_operations, "_HOME", str(home))
    return ShellFileOperations(LocalEnvironment(cwd=str(home)))


def test_tilde_home_root_and_parent_are_broad(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    shell = ops(home, monkeypatch)
    for path in ("/", "~", str(home), str(home.parent)):
        assert shell.searcher._is_broad_local_search_root(path), path


def test_hermes_and_claude_project_stores_are_broad(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "work" / "project"
    project.mkdir(parents=True)
    shell = ops(home, monkeypatch)
    assert shell.searcher._is_broad_local_search_root(str(home / ".hermes"))
    assert shell.searcher._is_broad_local_search_root(str(home / ".claude" / "projects"))
    assert not shell.searcher._is_broad_local_search_root(str(home / ".hermes" / "scripts"))
    assert not shell.searcher._is_broad_local_search_root(str(project))


def test_file_search_over_broad_roots_is_rejected(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "work" / "project"
    project.mkdir(parents=True)
    shell = ops(home, monkeypatch)
    for path in ("/", "~", str(home), str(home / ".hermes"), str(home / ".claude" / "projects")):
        monkeypatch.setenv("HOME", str(home))
        result = shell.searcher._preflight_validate_search("*.py", path, "files", None)
        assert result and result.error and "unbounded" in result.error
    assert shell.searcher._preflight_validate_search("*.py", str(project), "files", None) is None


def test_home_content_search_requires_a_file_glob(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    shell = ops(home, monkeypatch)
    unfiltered = shell.searcher._preflight_validate_search("needle", str(home), "content", None)
    assert unfiltered and unfiltered.error and "file_glob" in unfiltered.error
    assert shell.searcher._preflight_validate_search("needle", str(home), "content", "*.py") is None


def test_virtual_filesystems_and_caches_are_relative_exclusions(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert _virtual_fs_search_exclusions("/", home=str(home), platform="darwin") == [
        "dev/fd", "private/var/agentx", os.path.relpath(home / "Library" / "Caches", "/"),
    ]
    assert _virtual_fs_search_exclusions(str(home), home=str(home), platform="darwin") == [
        "Library/Caches",
    ]
    assert _virtual_fs_search_exclusions("/dev/fd", home=str(home), platform="darwin") == []
