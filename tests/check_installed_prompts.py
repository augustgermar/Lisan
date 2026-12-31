"""CI smoke check; run with the installed environment outside the checkout."""
import sys
from pathlib import Path

from lisan.prompts import list_prompts, load_prompt


def main() -> None:
    source = Path(sys.argv[1]).resolve()
    manifest = {path.stem: path.read_text(encoding="utf-8")
                for path in (source / "lisan" / "prompt_templates").glob("*.md")}
    required = {"conversation_v1", "listener_v1", "writer_episode_v1",
                "writer_full_turn_v1", "writer_episode_core_v1", "writer_episode_artifacts_v1"}
    assert required <= manifest.keys(), f"missing required source prompts: {required - manifest.keys()}"
    assert set(list_prompts()) == manifest.keys(), "installed prompt manifest differs from source"
    for name, text in manifest.items():
        assert text.strip() and load_prompt(name) == text, f"incorrect installed resource: {name}"
    print(f"Loaded all {len(manifest)} installed prompts outside the checkout")


if __name__ == "__main__":
    main()
