"""search_files registered schema platform and path-scope contracts."""

import json

import pytest

from agent.runtime_scope import bind_profile_scope
from tools.file_tools import SEARCH_FILES_SCHEMA
from tools.registry import registry


@pytest.mark.platforms("macos")
def test_macos_schema_explains_protected_folder_pruning():
    assert "TCC-protected folders" in SEARCH_FILES_SCHEMA["description"]


@pytest.mark.platforms("not macos")
def test_other_hosts_schema_omits_macos_pruning():
    description = SEARCH_FILES_SCHEMA["description"]
    assert "macOS" not in description and "TCC" not in description


def test_registered_schema_path_contract_is_profile_invariant(tmp_path):
    definitions = []
    for name in ("alpha", "beta"):
        home = tmp_path / "profiles" / name
        home.mkdir(parents=True)
        with bind_profile_scope(home, hydrate_secrets=False):
            definitions.append(registry.definition_for("search_files"))

    assert definitions[0] is not None
    assert json.dumps(definitions[0], sort_keys=True) == json.dumps(definitions[1], sort_keys=True)

    params = definitions[0]["function"]["parameters"]
    assert "path" not in params["required"]
    assert params["properties"]["path"]["default"] == "."

    path_desc = params["properties"]["path"]["description"]
    assert "~/.hermes" not in path_desc and "~/.openclaw" not in path_desc
    assert "profiles/alpha" not in path_desc
    assert "rejected" not in path_desc
    assert "file_glob" in params["properties"] and "file_glob" in path_desc
