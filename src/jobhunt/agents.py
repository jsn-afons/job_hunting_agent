"""The coding agents that can drive jobhunt: installing the skill where each one looks.

Spec section 15. Folders and permission-rule syntax were checked against each agent's
documentation in Nov 2026. If an agent moves its skills folder, fix AGENTS below.

Nothing here prints and nothing here touches the network.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal

SKILL_NAME = "jobhunt"
# Written into every folder we create. Without it, a folder is somebody else's: never overwrite.
MARKER = ".installed-by-jobhunt"
GUARD_AGENT = "claude"
_BACKUP_SUFFIX = ".jobhunt-backup"

SkillState = Literal["missing", "current", "outdated", "foreign"]


@dataclass(frozen=True)
class Agent:
    name: str
    title: str
    skills_dir: str  # relative to the user's home folder
    invoke: str  # how the user starts the skill


AGENTS: dict[str, Agent] = {
    a.name: a
    for a in (
        Agent("claude", "Claude Code", ".claude/skills", "type /jobhunt"),
        Agent("codex", "OpenAI Codex", ".agents/skills", "type $jobhunt"),
        Agent("cursor", "Cursor", ".agents/skills", "type /jobhunt"),
        Agent("gemini", "Gemini CLI", ".agents/skills", "ask it to use the jobhunt skill"),
        Agent("antigravity", "Google Antigravity", ".gemini/config/skills", "type /jobhunt"),
        Agent("copilot", "GitHub Copilot", ".agents/skills", "ask it to use the jobhunt skill"),
        Agent("opencode", "OpenCode", ".config/opencode/skills", "ask it to use the jobhunt skill"),
    )
}


class AgentError(ValueError):
    """The skill or the guard rules could not be installed. The message says why."""


def skill_files() -> dict[str, str]:
    """The skill shipped inside this package: {relative path: text}."""
    root = resources.files("jobhunt") / "skill"
    files: dict[str, str] = {}
    for prefix, folder in (("", root), ("sites/", root / "sites")):
        for entry in folder.iterdir():
            if entry.is_file() and entry.name.endswith(".md"):
                files[prefix + entry.name] = entry.read_text(encoding="utf-8")
    return dict(sorted(files.items()))


def skill_folder(agent: Agent, user_home: Path) -> Path:
    return user_home / agent.skills_dir / SKILL_NAME


def skill_state(agent: Agent, user_home: Path) -> SkillState:
    folder = skill_folder(agent, user_home)
    # A symlink is checked first: writing through it would change files somewhere else.
    if folder.is_symlink():
        return "foreign"
    if not folder.exists():
        return "missing"
    if not (folder / MARKER).is_file():
        return "foreign"
    for name, text in skill_files().items():
        try:
            if (folder / name).read_text(encoding="utf-8") != text:
                return "outdated"
        except (OSError, UnicodeDecodeError):
            return "outdated"
    return "current"


def install_skill(agent: Agent, user_home: Path) -> Path:
    """Copy the skill into the agent's skills folder. Safe to run again (it updates)."""
    folder = skill_folder(agent, user_home)
    if skill_state(agent, user_home) == "foreign":
        raise AgentError(
            f"{folder} already exists and jobhunt did not create it, so it was left alone. "
            "Move it somewhere else, then run this again."
        )
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # Marker first: if the copy stops halfway, the next run still knows the folder is ours.
        (folder / MARKER).write_text("jobhunt skill install manages this folder.\n", "utf-8")
        for name, text in skill_files().items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise AgentError(f"cannot install the skill into {folder}: {exc}") from exc
    return folder


# ---- guard rules (Claude Code) -------------------------------------------------------------


def _rule_path(path: Path, user_home: Path) -> str:
    """A folder in Claude Code rule syntax: ~/x under home, else //x (absolute)."""
    path = path.resolve()
    home = user_home.resolve()
    if path.is_relative_to(home):
        return f"~/{path.relative_to(home).as_posix()}"
    return f"//{path.as_posix().lstrip('/')}"


def guard_rules(data_home: Path, user_home: Path) -> list[str]:
    """Deny rules that stop the agent switching auto mode on or editing the safety record."""
    rules = ["Bash(jobhunt auto on:*)", "Bash(*jobhunt* auto on*)"]
    for folder in (user_home / ".jobhunt", data_home):
        shown = _rule_path(folder, user_home)
        # Claude Code enforces file rules written as Edit() and Read(); Edit covers writes too.
        for rule in (f"Edit({shown}/**)", f"Read({shown}/browser/**)"):
            if rule not in rules:
                rules.append(rule)
    return rules


def add_guard(data_home: Path, user_home: Path) -> tuple[Path, list[str]]:
    """Add the missing deny rules to the user's Claude Code settings. Returns what was added.

    Only ever appends to permissions.deny. The old file is copied next to it first, and a
    file we cannot fully understand is left untouched.
    """
    path = user_home / ".claude" / "settings.json"
    target = path.resolve()  # if settings.json is a symlink, update the file it points to
    try:
        old = target.read_bytes() if target.exists() else None
    except OSError as exc:
        raise AgentError(f"cannot read {path}: {exc}") from exc
    settings = _parse_settings(path, old)
    permissions = settings.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise AgentError(f"{path}: 'permissions' is not an object. Nothing changed.")
    deny = permissions.setdefault("deny", [])
    if not isinstance(deny, list):
        raise AgentError(f"{path}: 'permissions.deny' is not a list. Nothing changed.")
    added = [rule for rule in guard_rules(data_home, user_home) if rule not in deny]
    if not added:
        return path, []
    deny.extend(added)
    new = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(target.stat().st_mode) if old is not None else 0o600
        if old is not None:
            _replace(target.with_name(target.name + _BACKUP_SUFFIX), old, mode)
        _replace(target, new, mode)
    except OSError as exc:
        raise AgentError(f"cannot write {path}: {exc}") from exc
    return path, added


def _parse_settings(path: Path, data: bytes | None) -> dict[str, Any]:
    if data is None or not data.strip():
        return {}
    try:
        settings = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgentError(f"{path} is not valid JSON, so it was left alone: {exc}") from exc
    if not isinstance(settings, dict):
        raise AgentError(f"{path} is not a JSON object, so it was left alone.")
    return settings


def _replace(path: Path, data: bytes, mode: int) -> None:
    """Write a whole file in one step: a crash leaves the old file or the new one, not half."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".jobhunt-")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        temp.chmod(mode)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
