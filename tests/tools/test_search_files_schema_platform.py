"""search_files schema platform and path-display contracts."""

import pytest

from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import SEARCH_FILES_SCHEMA


@pytest.mark.platforms("macos")
def test_macos_schema_explains_protected_folder_pruning():
    assert "TCC-protected folders" in SEARCH_FILES_SCHEMA["description"]


@pytest.mark.platforms("not macos")
def test_other_hosts_schema_omits_macos_pruning():
    description = SEARCH_FILES_SCHEMA["description"]
    assert "macOS" not in description and "TCC" not in description


def test_schema_path_description_uses_display_hermes_home(monkeypatch):
    monkeypatch.setattr(file_tool, "display_hermes_home", lambda: "/custom/hermes-home")
    assert "/custom/hermes-home" in file_tool._search_files_path_description()
