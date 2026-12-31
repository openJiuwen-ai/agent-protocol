"""E2A tool bridges for OPA collaboration."""

from importlib.resources import files


def load_skill() -> str:
    """Return the packaged instructions for an AgentServer session."""
    return files(__package__).joinpath("skills", "opa-tool", "SKILL.md").read_text(encoding="utf-8")
