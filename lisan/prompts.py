from __future__ import annotations

from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path


def prompts_root(base: Path | None = None) -> Traversable:
    """Bundled defaults, or the caller's explicit `base/prompts` directory."""
    return base / "prompts" if base is not None else files("lisan").joinpath("prompt_templates")


def load_prompt(name: str, base: Path | None = None) -> str:
    path = prompts_root(base).joinpath(f"{name}.md")
    if not path.is_file():
        raise FileNotFoundError(path)
    return path.read_text(encoding="utf-8")


def list_prompts(base: Path | None = None) -> list[str]:
    root = prompts_root(base)
    if not root.is_dir():
        return []
    return sorted(path.name.removesuffix(".md")
                  for path in root.iterdir() if path.is_file() and path.name.endswith(".md"))
