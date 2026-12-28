"""Fleet regression for the external Gemini native adapter."""

import importlib

import pytest


@pytest.fixture
def gemini_native_adapter():
    import providers
    from hermes_constants import get_hermes_home

    if providers.get_provider_profile("gemini") is None or providers.provider_source("gemini") != "user":
        pytest.skip("Requires Gemini installed in the isolated rehearsal home")

    target = get_hermes_home() / "plugins/google"
    layer, _, home_key = providers._bound_home_layer()
    _, module = layer.trees[providers._user_module_name(target, home_key)]
    return importlib.import_module(f"{module}.native_adapter")


def test_leading_model_function_call_turn_gets_user_placeholder(gemini_native_adapter):
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "ok"},
        {"role": "user", "content": "next"},
    ]
    contents, _ = gemini_native_adapter._build_gemini_contents(
        messages, include_tool_call_ids=True, is_gemini3=True
    )
    assert contents[0]["role"] == "user", contents
    assert "functionCall" in contents[1]["parts"][0], contents[1]
