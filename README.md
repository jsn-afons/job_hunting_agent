# jobhunt

A personal job-search CLI that an AI coding agent can drive. It reads jobs only from
employers you list, on trusted boards (Greenhouse, Lever, Ashby), ranks them against your
resume, fills application forms from answers you approved, and **only sends when you click
Submit** (or, if you switch it on yourself, when seven safety checks all pass).

No telemetry, no referral links, no captcha solving, no bot-detection evasion.

## How it works

```
companies.yaml ─► search sync ─► SQLite ─► search rank (plan.json) ─► score save (AI) ─► job pick (you)
                                                                                         │
           apply prepare (reads the form) ◄──────────────────────────────────────────────┘
                 │  AI writes mapping.json
           apply map ─► pending questions ─► answers accept / answer (you)
                 │
           apply fill ─► Chrome window, every field read back ─► YOU click Submit
                 │                                                └► recorded "sending" ─► verified
           apply auto ─► the same, then the 7-check gate (falls back to you clicking)
```
The AI agent supplies judgement (plan, scores, field mappings, draft answers). The CLI supplies
guarantees. See `src/jobhunt/skill/SKILL.md` for the agent's playbook and `docs/SPEC.md` for the contract.

## Get started with your coding agent

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), and, for filling applications, Google
Chrome (driven through Playwright; no extra browser is downloaded).

Open this folder in your coding agent and say:

> Set up jobhunt for me.

The agent reads `AGENTS.md`, installs the command, installs its skill and walks you through
the rest. Stop any time; ask again and it continues where you left off, even in a different
agent.

| Agent | Skill goes in | Start it later with |
|---|---|---|
| Claude Code (`claude`) | `~/.claude/skills` | `/jobhunt` |
| OpenAI Codex (`codex`) | `~/.agents/skills` | `$jobhunt` |
| Cursor (`cursor`) | `~/.agents/skills` | `/jobhunt` |
| Gemini CLI (`gemini`) | `~/.agents/skills` | ask for the jobhunt skill |
| Antigravity (`antigravity`) | `~/.gemini/config/skills` | `/jobhunt` |
| GitHub Copilot (`copilot`) | `~/.agents/skills` | ask for the jobhunt skill |
| OpenCode (`opencode`) | `~/.config/opencode/skills` | ask for the jobhunt skill |
| Anything else with a terminal | not needed | "run `jobhunt skill show` and follow it" |

### By hand
```bash
uv tool install .                   # puts `jobhunt` on your PATH
jobhunt skill install claude        # or codex, cursor, ...
jobhunt onboard                     # what is done, and the next step
```
After updating the code: `uv tool install --reinstall .`, then `skill install` again.

## Commands

| Area | Commands |
|---|---|
| Setup | `onboard`, `skill install AGENT [--guard]`, `skill show [PAGE]`, `init`, `companies check`, `companies keep-starter`, `profile import FILE`, `profile show` |
| Finding | `search sync`, `plan set FILE`, `plan show`, `search rank [--top N]`, `search list` |
| Employers | `discover sponsors FILE [--title W] [--state XX]`, `discover boards`, `discover show`, `companies add NAME PLATFORM BOARD --careers-page URL` |
| Resume | `resume master-propose FILE`, `master-accept`, `master-show`, `resume tailor ID FILE`, `review ID`, `approve ID`, `drop ID`, `list` |
| Judging | `score save FILE`, `job show ID`, `job pick ID`, `job close ID`, `job check ID` |
| Answers | `answers set KEY VALUE [--company C \| --job ID]`, `answers list`, `answers pending`, `answers answer QID VALUE`, `answers accept QID` |
| Applying | `apply prepare ID`, `apply automap ID` (common fields, no file needed), `apply map ID FILE`, `apply fill ID [--timeout MIN]`, `apply approve ID --yes` (one approved application), `apply auto ID` |
| After | `history [ID]`, `job resolve ID submitted\|rejected` (for `unknown`), `job retry ID` (after `rejected`) |
| Auto mode | `auto status`, `auto off`, `auto on` (typed phrase, your own terminal only), `auto set-cap N`, `auto set-min-score N` |

`--json` before the command gives one JSON document (for agents). `--home PATH` or
`JOBHUNT_HOME` moves the data folder.

## Safety rules enforced in code (each has tests)

- **Discovery only proposes:** employers found from sponsor data are never added without your
  yes, and the sponsor file is read from your computer (the tool never downloads it).
- **Allowlist:** the CLI only contacts `boards-api.greenhouse.io`, `api.lever.co`,
  `api.eu.lever.co`, `api.ashbyhq.com`, and opens forms only on the employer's own board on
  `boards.greenhouse.io`, `job-boards.greenhouse.io`, `jobs.lever.co`, `jobs.eu.lever.co`,
  `jobs.ashbyhq.com`. HTTPS only, checked on every redirect.
- **No way for the AI to send:** there is no submit command. The browser's click is private and
  only the gate may call it (a guard test scans the code).
- **Never sent twice:** "sending" is recorded before any click; a job with a sending, submitted
  or unknown record can never be sent again.
- **Nothing invented:** fields are filled only from saved answers (or your resume file), and every
  field is read back from the page. Missing answers become questions for you.
- **Tailored resumes can't add facts:** a per-job resume is built from your approved master resume.
  Every number, tool and name in a reworded line must already be in the facts it cites, and
  nothing is uploaded until you approve it. (Code can't judge meaning: you read each rewording.)
- **No secrets stored:** passwords, PINs, SSNs, card, bank and ID numbers are refused.
- **Captchas, logins, codes:** always handed to you. Note: Greenhouse, Lever and Ashby all run a
  captcha on their forms (checked Nov 2026), so in practice auto mode falls back to you clicking.
- **Auto mode** needs all seven: switched on by you; trusted company whose posting does not look like a scam
  (plus N verified review-mode sends on that platform, only if you set `proven_required`); never sent before; every answer saved and read back; no captcha/login/code;
  score at or above your minimum and under the daily cap (default 10); form unchanged since prepare.
- **Scam and ghost-listing screen:** `search rank` reads every posting for the FTC's job-scam
  signs (asks for money, check and gift-card schemes, personal-email or WhatsApp contact) and for
  ghost-job hints (open 45+ days, talent-pool wording, an "entry" title asking 7+ years). A scam
  is dropped and counted, a caution is shown with its reasons, and the gate refuses to send a scam.
- **Forms that redirect:** a Greenhouse posting that redirects to the employer's own site is
  opened through Greenhouse's standalone embed form instead. The allowlist is not widened.
- **Automatic mapping never agrees for you:** `apply automap` fills common fields from saved
  answers. Consent and terms boxes, and any required question it does not recognise, become
  questions for a person.
- **Outages don't delete data:** a failing or near-empty board closes nothing; only a definite 404
  closes a job.
- **Private files:** the data folder is 0700, the database, resume, plan and evidence are 0600.

## Known limits

- A redirect off the allowlist is caught after the page lands (then sent to a blank page and
  refused), not before. Playwright doesn't route redirect hops.
- Custom widgets beyond standard inputs, native selects and type-ahead comboboxes (e.g. Ashby's
  yes/no buttons) are listed for you to fill by hand.
- Version 1 handles forms that need no account only.
- `auto on` requires a real terminal; an agent with full shell access could still edit the
  database. Use the permission rules in `src/jobhunt/skill/SKILL.md`
  (`jobhunt skill install claude --guard`).

## Development

```bash
uv run pytest                 # ~920 tests; browser tests drive headless Chrome offline
uv run pytest -m "not browser"
uv run ruff check . && uv run ruff format --check .
```
Tests never use the real network: sockets are blocked except loopback, and Chrome is started
with host resolution disabled for everything but localhost.
