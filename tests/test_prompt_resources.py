import pytest

from lisan.prompts import list_prompts, load_prompt


def test_explicit_prompt_directory_is_an_override_not_a_fallback(tmp_path):
    root = tmp_path / "prompts"
    assert list_prompts(tmp_path) == []
    root.mkdir()
    (root / "conversation_v1.md").write_text("Local override", encoding="utf-8")
    (root / "not-a-file.md").mkdir()
    assert list_prompts(tmp_path) == ["conversation_v1"]
    assert load_prompt("conversation_v1", tmp_path) == "Local override"
    with pytest.raises(FileNotFoundError):
        load_prompt("writer_full_turn_v1", tmp_path)
    assert load_prompt("writer_full_turn_v1").strip()
