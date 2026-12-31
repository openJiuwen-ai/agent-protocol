"""Verify a reviewed Skill package before executing its commands."""
from hashlib import sha256


def check_skill(root, revision, *, include=None):
    files = ([root / name for name in include] if include else
             [root / "SKILL.md", *(root / "scripts").glob("*.py"), *(root / "references").glob("*.md")])
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    if root.is_symlink() or any(p.is_symlink() or p.parent.is_symlink() for p in files):
        raise ValueError("Unexpected link in Skill")
    content = {p.relative_to(root): p.read_bytes().replace(b"\r\n", b"\n") for p in files}
    digest = sha256(b"".join(p.as_posix().encode() + b"\0" + data for p, data in content.items()))
    if digest.hexdigest() != revision:
        raise ValueError("Review the Skill revision before enabling it")
    return content
