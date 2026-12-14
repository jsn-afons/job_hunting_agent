# jobhunt: instructions for coding agents

This folder holds jobhunt, a job-search CLI that you drive for the user. First work out
which of these the user wants.

## They want to set it up or use it

Run these from this folder. Tell the user what each one does before you run it.

1. `uv --version`. If uv is missing, ask them to install it from uv's official
   installation instructions, and wait.
2. If `jobhunt --help` fails, ask, then run `uv tool install .` (this puts the `jobhunt`
   command on their PATH). If the command is still not found, `uv tool dir --bin` shows
   where it was put; ask before changing their shell setup.
3. `jobhunt skill install AGENT`, where AGENT is the one you are: `claude`, `codex`,
   `cursor`, `gemini`, `antigravity`, `copilot` or `opencode`. Skip it if you are none of
   these.
4. `jobhunt skill show onboarding` and follow that guide. `jobhunt skill show` is the
   playbook it refers to as `SKILL.md`. Read both now; don't wait for the skill to load.

Already installed and just updated this folder? `uv tool install --reinstall .`, then
step 3 again.

Submit an application only with `jobhunt apply approve ID --yes`, and only after the user
said yes to that one application. Never run `jobhunt auto on`, and never edit files in the
user's jobhunt home folder.

## They want to change the code

Read `docs/SPEC.md` first; it is the contract. Done means all three pass:
```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```
The skill lives in `src/jobhunt/skill/`.
