# Master resume and tailored resumes

Use this when the user wants each application to carry a resume shaped for that job. It is
optional: with no tailored resume, `apply fill` uploads the user's original file, as before.

**The promise:** a tailored resume only picks, orders and rewords what the user already
approved. You never add a job, skill, number, tool, result or certificate that is not in
their resume. The CLI checks numbers and capitalised names and tools; the user's yes covers
meaning. Never run `master-accept` or `approve` unless the user said yes to what you showed.

## A. Make the master resume (once, and again when the resume changes)

1. `jobhunt --json profile show` gives the resume path. Read the text (`resume.txt` in the
   home folder's `profile` folder through the CLI, or the file the user gave you).
2. Write `master.json` in a scratch folder (never inside the jobhunt home). Shape:
```json
{"version": 1, "name": "Ada Example", "contact": "Boston, MA | ada@example.com",
 "summary": "",
 "skills": ["Python", "FastAPI"],
 "sections": [{"id": "experience", "title": "Experience", "entries": [
   {"id": "e1", "heading": "Backend Developer, Acme Corp", "subheading": "", "dates": "2024-2025",
    "bullets": [{"id": "e1b1", "text": "Built an invoice API in FastAPI used by 40 clients."}]}]}]}
```
   Copy the user's wording; split a job into one bullet per fact. Ids are lowercase letters,
   digits and underscores, unique across the whole file. Put education, projects and
   certifications in their own sections.
3. `jobhunt --json resume master-propose master.json`. It refuses anything the resume does not
   say (a number, a name, a tool, a skill) and names the path. Fix and retry. It does not
   change the master yet.
4. Show the user the `changes` list in plain words. If they say yes:
   `jobhunt --json resume master-accept`.

**When the user gets a new job, skill or certificate:** they give you the new resume file.
Run `profile import NEWFILE`, then rebuild `master.json` **keeping the old ids for anything
unchanged** (run `resume master-show` to see them), add new ids for new things, and propose.
The diff then shows only what is new, changed or removed. The old master is kept in
`master-history`.

## B. Tailor for one job

1. `jobhunt --json job show ID` and `resume master-show`. Decide what this job cares about.
2. Write `variant.json` in a scratch folder:
```json
{"version": 1, "job_id": 64,
 "summary": "optional, one or two lines, only facts from the master",
 "skills": ["Python", "FastAPI"],
 "sections": [{"id": "experience", "entries": [{"id": "e1", "bullets": [
   {"from": ["e1b1"]},
   {"from": ["e1b2"], "text": "Reduced report time by 30% by adding PostgreSQL indexes."}]}]}]}
```
   - Pick and order what matters most for this job. Leaving things out is fine.
   - `{"from": ["e1b1"]}` keeps a bullet word for word.
   - `text` rewords. Keep every fact true: the same numbers, the same tools, the same result.
     You may change the verb, the order and the emphasis (lead with the outcome, name the
     tool that matches the posting). `from` lists every bullet whose facts you used, and they
     must be in the same entry. Do not add a capitalised name, tool or number that none of
     those bullets, the entry heading or the skills list contains: the CLI refuses it.
   - Headings and dates cannot be changed. Skills must come from the master's skills.
3. `jobhunt --json resume tailor ID variant.json`. It saves a pending version and returns a
   review: every kept line, and every reworded line as before and after.
4. Show the user the review. Point out each reworded line. If they say yes:
   `jobhunt --json resume approve ID` (it prints the PDF path). If they want changes, edit
   `variant.json` and run `tailor` again; the old approval is cleared.
5. Continue with `apply prepare`, `apply map` (map the resume field to `{"file": "resume"}` as
   usual) and `apply fill`. If a tailored resume is pending, `apply fill` stops and tells
   you to review it. It never sends the original by accident.

`resume list` shows every tailored resume and its status. `resume drop ID` deletes one (the
job then uses the original resume again).

## What not to do
- Do not reword a result into something bigger ("improved" into "transformed"). If you are
  unsure a rewording is still true, keep the bullet word for word.
- Do not approve for the user, and do not batch-approve without showing each review.
- Do not edit `variant.json` or `master.json` inside the jobhunt home folder. Use the commands.
