"""Read-only loader for DocTology's three canonical reusable skills."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path

CANONICAL_SKILLS = (
    "llm-wiki-bootstrap",
    "llm-wiki-loop",
    "repo-docs-intelligence-bootstrap",
)


@dataclass(frozen=True, slots=True)
class SkillDocument:
    name: str
    path: str
    sha256: str
    content: str
    truncated: bool


class SkillLoader:
    """Loads SKILL.md and bounded references directly from .agents/skills/ without copying."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.skills_root = self.repo_root / ".agents" / "skills"

    def _skill_dir(self, name: str) -> Path:
        if name not in CANONICAL_SKILLS:
            raise ValueError(f"Unknown or disallowed skill: {name!r}")
        skill_dir = self.skills_root / name
        if skill_dir.is_symlink():
            raise ValueError(f"Skill directory must not be a symlink: {name}")
        resolved = skill_dir.resolve()
        if not resolved.is_relative_to(self.skills_root.resolve()) or not resolved.is_dir():
            raise FileNotFoundError(f"Skill directory not found: {name}")
        return resolved

    def list_skills(self) -> list[str]:
        if not self.skills_root.is_dir():
            return []
        available = []
        for name in CANONICAL_SKILLS:
            candidate = self.skills_root / name / "SKILL.md"
            if candidate.is_file() and not candidate.is_symlink():
                available.append(name)
        return available

    def load_skill(self, name: str, *, max_chars: int = 24000) -> SkillDocument:
        skill_dir = self._skill_dir(name)
        target = skill_dir / "SKILL.md"
        return self._read_bounded(name, skill_dir, target, max_chars=max_chars)

    def load_reference(self, name: str, relative_path: str, *, max_chars: int = 24000) -> SkillDocument:
        skill_dir = self._skill_dir(name)
        rel = Path(relative_path)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] != "references":
            raise ValueError("Reference path must stay under references/")
        target = skill_dir / rel
        return self._read_bounded(name, skill_dir, target, max_chars=max_chars)

    def _read_bounded(self, name: str, skill_dir: Path, target: Path, *, max_chars: int) -> SkillDocument:
        if target.is_symlink():
            raise ValueError(f"Skill file must not be a symlink: {target}")
        resolved = target.resolve()
        if not resolved.is_relative_to(skill_dir) or not resolved.is_file():
            raise FileNotFoundError(f"Skill file not found: {target}")
        raw = resolved.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        truncated = len(text) > max_chars
        content = text[:max_chars] if truncated else text
        rel_str = resolved.relative_to(self.repo_root).as_posix()
        return SkillDocument(
            name=name,
            path=rel_str,
            sha256=digest,
            content=content,
            truncated=truncated,
        )
