# Onboarding a new user

You are setting jobhunt up with a person who may never have used a command line tool.
You run the commands; they make the decisions. The goal is a shortlist of real jobs as
early as possible, then the details needed to apply.

## How to run it

1. Run `jobhunt --json onboard`. It changes nothing and reports every step, whether it is
   done, and `next`.
2. Do the `next` step using its section below.
3. Run `jobhunt --json onboard` again. Repeat until `complete` is true.

Never keep your own record of progress: the report is worked out from what really exists,
so it is right even if the user started in another chat or another coding agent. Skip
whatever is already done.

## Talking to the user

- One step at a time. Say in a sentence what you are about to do and why.
- Plain words. Say "your list of employers", not "companies.yaml", until they need the file.
- Ask for what a step needs in one batch, not one message per question.
- Ask before you install software or change their agent's settings.
- The hard rules in `SKILL.md` apply during onboarding too: never submit, never invent
  facts, never handle secrets.

## Before you start, tell them

- Their data stays in a private folder on this computer (`home` in the report). The tool
  has no telemetry.
- **You, the coding agent, will read their resume and saved answers**, so that text goes to
  the AI service behind you. Ask if that is fine before importing the resume.
- Nothing is ever sent to an employer unless they click Submit. Auto mode starts off.

## The steps (`id` in the report)

### `skill` (optional)
`jobhunt --json skill install AGENT`, where AGENT is the one you are: `claude`, `codex`,
`cursor`, `gemini`, `antigravity`, `copilot` or `opencode`. Tell them the `invoke` line from
the result. Do this even if the step shows done, when your name is not in its `detail`: it
may have been installed for a different agent. If you are none of these, skip it and read
the pages with `jobhunt skill show`.

**Claude Code only:** offer the safety rules. Explain that they stop you from switching auto
mode on or editing jobhunt's records, and that they are added to `~/.claude/settings.json`
(a backup copy is made). Only after a yes: `jobhunt --json skill install claude --guard`.
For other agents, say there are no such rules yet, so the CLI's own checks are the
protection.

### `home`
`jobhunt --json init`.

### `resume`
Ask for the full path to their resume (`.pdf`, `.docx`, `.txt` or `.md`), then
`jobhunt --json profile import PATH`. Open only the file they name. If the CLI says it
found no text, the file is probably a scan: ask for a text PDF or a `.docx`.

### `companies`
Explain: jobhunt only searches employers they list, because anyone can open a page on a job
board. The file starts with examples. Ask which employers they want.

For each one, help them find the careers page and the board link on it (Greenhouse, Lever or
Ashby; other systems are not supported, so say so). Then show the entry and let **them**
paste it into the file and check that the careers page really links to that board:
```yaml
  - name: Example Co
    platform: greenhouse        # greenhouse | lever | ashby
    board: exampleco
    careers_page: https://www.example.com/careers
```
Do not edit the file yourself. Then `jobhunt --json companies check` and fix errors with
them. Only if they say they want the examples as they are:
`jobhunt --json companies keep-starter`.

### `plan`
Read the resume (`jobhunt --json profile show` gives its path). Ask what they want that a
resume doesn't say: roles, level, locations, remote, anything to avoid. Write `plan.json` in
a working folder (not the jobhunt home folder), in the shape described in `SKILL.md` step 2:
```json
{
  "version": 1,
  "nodes": [
    {"id": "role", "weight": 10, "phrases": ["marketing coordinator", "marketing associate"]},
    {"id": "skills", "weight": 6, "phrases": ["market research", "consumer insights"]}
  ],
  "demote": [{"phrase": "senior", "factor": 0.3}],
  "filters": {"locations": ["Remote"], "exclude_title": ["intern"], "max_age_days": 60}
}
```
The values above are only an example: use theirs. Tell them the plan in plain words, then
`jobhunt --json plan set plan.json`.

### `jobs`
`jobhunt --json search sync`. If one company failed, say which and carry on. If all failed,
check the internet connection and the company list.

### `scores`
`jobhunt --json search rank --top 10`, read each with `jobhunt --json job show ID`, score
them as in `SKILL.md` step 4, and `jobhunt --json score save scores.json`. Show the best
three to five with your honest reason for each. This is the first thing they came for.

If ranking returns nothing, loosen the plan (more phrasings, wider locations, older jobs),
tell them what you changed, and rank again. If it is still empty, their companies may have no
matching openings: suggest adding employers.

### `answers`
The step's `questions` list holds what is unanswered. Ask the `required` ones together, then
offer the optional ones and say they may skip them. Save each with
`jobhunt --json answers set KEY VALUE`.

- Save only what they actually said. Never take an answer from the resume without
  confirming it, and never guess work authorization or visa sponsorship.
- If they have no LinkedIn, GitHub or website, save an empty value: `answers set KEY ""`.
- Gender, race, veteran and disability questions are voluntary. They may answer, answer
  "Decline to self-identify", or skip. Do not push.

### `chrome` (optional)
Needed only to fill in applications. If missing, ask them to install Google Chrome.

## When `complete` is true
Tell them, briefly:
- what is set up, and where their data is;
- what to say next: "show me new jobs", "apply to job 12";
- that applying opens a Chrome window and **they** click Submit.

Then ask whether they want to pick one of their matches now. If so, continue at
`SKILL.md` step 4 (`job pick`) and step 5.
