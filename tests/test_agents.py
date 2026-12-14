"""Spec section 15: installing the skill into coding agents, and the guard rules."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from jobhunt import agents
from jobhunt.agents import AGENTS, MARKER, AgentError
from jobhunt.cli import main

CLAUDE = AGENTS["claude"]


@pytest.fixture
def user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A pretend home folder, so no test can touch the real ~/.claude."""
    path = tmp_path / "user"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


def settings_file(user_home: Path) -> Path:
    return user_home / ".claude" / "settings.json"


def write_settings(user_home: Path, text: str) -> Path:
    path = settings_file(user_home)
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_g1_the_package_ships_the_whole_skill() -> None:
    assert set(agents.skill_files()) == {
        "SKILL.md",
        "discovery.md",
        "onboarding.md",
        "sites/ashby.md",
        "sites/greenhouse.md",
        "sites/lever.md",
        "tailoring.md",
    }


@pytest.mark.parametrize("name", list(AGENTS))
def test_g2_install_puts_the_skill_where_the_agent_looks(user_home: Path, name: str) -> None:
    agent = AGENTS[name]
    folder = agents.install_skill(agent, user_home)
    assert folder == user_home / agent.skills_dir / "jobhunt"
    assert (folder / "SKILL.md").read_text().startswith("---\nname: jobhunt\n")
    assert (folder / "sites" / "lever.md").is_file()
    assert agents.skill_state(agent, user_home) == "current"


def test_g3_installing_again_updates_an_old_copy_and_keeps_extra_files(user_home: Path) -> None:
    folder = agents.install_skill(CLAUDE, user_home)
    (folder / "SKILL.md").write_text("old")
    (folder / "my-notes.md").write_text("mine")
    assert agents.skill_state(CLAUDE, user_home) == "outdated"
    agents.install_skill(CLAUDE, user_home)
    assert agents.skill_state(CLAUDE, user_home) == "current"
    assert (folder / "my-notes.md").read_text() == "mine"


def test_g4_someone_elses_folder_is_never_overwritten(user_home: Path) -> None:
    folder = agents.skill_folder(CLAUDE, user_home)
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("another skill")
    with pytest.raises(AgentError, match="left alone"):
        agents.install_skill(CLAUDE, user_home)
    assert (folder / "SKILL.md").read_text() == "another skill"
    assert not (folder / MARKER).exists()


def test_g5_a_symlinked_folder_is_not_written_through(user_home: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / MARKER).write_text("")
    folder = agents.skill_folder(CLAUDE, user_home)
    folder.parent.mkdir(parents=True)
    folder.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(AgentError):
        agents.install_skill(CLAUDE, user_home)
    assert list(elsewhere.iterdir()) == [elsewhere / MARKER]


def test_g6_guard_rules_cover_default_and_custom_data_folders(
    user_home: Path, tmp_path: Path
) -> None:
    default = agents.guard_rules(user_home / ".jobhunt", user_home)
    assert default == [
        "Bash(jobhunt auto on:*)",
        "Bash(*jobhunt* auto on*)",
        "Edit(~/.jobhunt/**)",
        "Read(~/.jobhunt/browser/**)",
    ]
    outside = (tmp_path / "data").resolve()
    custom = agents.guard_rules(outside, user_home)
    # "//" means an absolute path in Claude Code rules; a single "/" would not.
    assert f"Edit(//{outside.as_posix().lstrip('/')}/**)" in custom
    assert "Edit(~/.jobhunt/**)" in custom


def test_g7_guard_creates_settings_when_there_are_none(user_home: Path) -> None:
    path, added = agents.add_guard(user_home / ".jobhunt", user_home)
    assert json.loads(path.read_text()) == {"permissions": {"deny": added}}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not path.with_name("settings.json.jobhunt-backup").exists()


def test_g8_guard_only_appends_and_backs_up_the_old_file(user_home: Path) -> None:
    original = json.dumps(
        {"model": "x", "permissions": {"allow": ["Bash(ls:*)"], "deny": ["Read(~/.ssh/**)"]}}
    )
    path = write_settings(user_home, original)
    path.chmod(0o640)
    _, added = agents.add_guard(user_home / ".jobhunt", user_home)
    new = json.loads(path.read_text())
    assert new["model"] == "x"
    assert new["permissions"]["allow"] == ["Bash(ls:*)"]
    assert new["permissions"]["deny"] == ["Read(~/.ssh/**)", *added]
    assert path.with_name("settings.json.jobhunt-backup").read_text() == original
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_g9_guard_twice_changes_nothing_the_second_time(user_home: Path) -> None:
    path, first = agents.add_guard(user_home / ".jobhunt", user_home)
    before = path.read_bytes()
    _, second = agents.add_guard(user_home / ".jobhunt", user_home)
    assert first and second == []
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[1, 2]",
        '{"permissions": []}',
        '{"permissions": {"deny": "Bash(x)"}}',
    ],
)
def test_g10_a_settings_file_we_cannot_understand_is_left_alone(user_home: Path, text: str) -> None:
    path = write_settings(user_home, text)
    with pytest.raises(AgentError):
        agents.add_guard(user_home / ".jobhunt", user_home)
    assert path.read_text() == text
    assert list(path.parent.iterdir()) == [path]


def test_g11_a_symlinked_settings_file_stays_a_symlink(user_home: Path, tmp_path: Path) -> None:
    real = tmp_path / "dotfiles.json"
    real.write_text("{}")
    path = settings_file(user_home)
    path.parent.mkdir(parents=True)
    path.symlink_to(real)
    agents.add_guard(user_home / ".jobhunt", user_home)
    assert path.is_symlink()
    assert json.loads(real.read_text())["permissions"]["deny"]


def test_g12_cli_install_reports_folder_and_how_to_start(
    user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--json", "skill", "install", "codex"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["folder"] == str(user_home / ".agents" / "skills" / "jobhunt")
    assert out["invoke"] == "type $jobhunt"
    assert out["guard"] is None
    assert not settings_file(user_home).exists()  # no --guard, no settings change


def test_g13_cli_guard_is_claude_only_and_refusal_changes_nothing(
    user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["skill", "install", "cursor", "--guard"]) == 1
    assert "only works with" in capsys.readouterr().err
    assert list(user_home.iterdir()) == []


def test_g14_cli_install_with_guard(user_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "skill", "install", "claude", "--guard"]) == 0
    out = json.loads(capsys.readouterr().out)
    deny = json.loads(settings_file(user_home).read_text())["permissions"]["deny"]
    assert out["guard"]["added"] == deny


def test_g15_cli_show_prints_pages_and_refuses_unknown_ones(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for page in ([], ["onboarding"], ["sites/lever"]):
        assert main(["skill", "show", *page]) == 0
        assert capsys.readouterr().out.strip()
    assert main(["skill", "show", "../../pyproject.toml"]) == 1
    assert "no page" in capsys.readouterr().err


def test_g16_skill_md_lists_the_same_rules_the_guard_adds(user_home: Path) -> None:
    text = agents.skill_files()["SKILL.md"]
    for rule in agents.guard_rules(user_home / ".jobhunt", user_home):
        assert f'"{rule}"' in text
