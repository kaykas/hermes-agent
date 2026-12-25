"""search_files advertises macOS protected-folder pruning only on the host that prunes."""

import pytest

from tools.builtin.files.tool import SEARCH_FILES_SCHEMA


@pytest.mark.platforms("macos")
def test_macos_schema_explains_protected_folder_pruning():
    assert "TCC-protected folders" in SEARCH_FILES_SCHEMA["description"]


@pytest.mark.platforms("not macos")
def test_other_hosts_schema_omits_macos_pruning():
    description = SEARCH_FILES_SCHEMA["description"]
    assert "macOS" not in description and "TCC" not in description


def test_schema_requires_an_explicit_narrow_search_path():
    description = SEARCH_FILES_SCHEMA["parameters"]["properties"]["path"]["description"]
    assert "Always set an explicit absolute path" in description
    assert "Never omit it or use the filesystem root, home directory, ~/.hermes, or ~/.openclaw" in description
    assert "verified project directory or narrower subdirectory" in description
