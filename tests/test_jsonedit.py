import json

import pytest

from lore.agents.jsonedit import JsonEditError, append, delete, put

LOOSE = '{\n    "keep": "\\u2014 dash",\n    "mcpServers": {\n        "other": {"a": 1}\n    },\n    "tail": [1,2]\n}'


def test_put_adds_a_nested_key_without_touching_other_bytes():
    result = put(LOOSE, ["mcpServers", "lore"], {"type": "http"})
    assert result.startswith(LOOSE[: LOOSE.index("\n    },")])
    assert result.endswith('    },\n    "tail": [1,2]\n}')
    assert json.loads(result)["mcpServers"]["lore"] == {"type": "http"}
    assert '"\\u2014 dash"' in result  # escapes in untouched values survive
    assert delete(result, ["mcpServers", "lore"]) == LOOSE


def test_put_creates_missing_parents_and_replaces_in_place():
    result = put(LOOSE, ["hooks", "Start"], [1])
    assert json.loads(result)["hooks"] == {"Start": [1]}
    assert delete(result, ["hooks", "Start"]) == LOOSE
    changed = put(result, ["hooks", "Start"], [2])
    assert json.loads(changed)["hooks"]["Start"] == [2]
    assert put(changed, ["hooks", "Start"], [2]) == changed


def test_compact_and_empty_documents():
    assert put("{}", ["a", "b"], 1) == '{"a": {"b": 1}}'
    assert put('{"x": 1}', ["a"], {"b": 2}) == '{"x": 1, "a": {"b": 2}}'
    assert put("", ["a", "b"], 1) == '{\n  "a": {\n    "b": 1\n  }\n}\n'
    assert put("  \n", ["a"], 1) == '{\n  "a": 1\n}\n'
    assert delete('{"x": 1, "a": {"b": 2}}', ["a", "b"]) == '{"x": 1}'
    assert delete("{}", ["a"]) == "{}"
    assert json.loads(delete('{"a": 1}', ["a"])) == {}


def test_append_and_delete_array_items():
    text = '{\n  "list": [\n    {"a": 1}\n  ]\n}\n'
    result = append(text, ["list"], {"b": 2})
    assert json.loads(result) == {"list": [{"a": 1}, {"b": 2}]}
    assert delete(result, ["list", 1]) == text
    assert json.loads(delete(result, ["list", 0])) == {"list": [{"b": 2}]}
    assert json.loads(delete(text, ["list", 0])) == {}
    assert json.loads(append('{"list": []}', ["list"], 3)) == {"list": [3]}
    with pytest.raises(JsonEditError):
        append('{"list": 1}', ["list"], 3)


def test_invalid_documents_are_refused():
    for text in ("{broken", "[1]", "null"):
        with pytest.raises(JsonEditError):
            put(text, ["a"], 1)
    with pytest.raises(JsonEditError):
        put('{"a": 1}', ["a", "b"], 1)
