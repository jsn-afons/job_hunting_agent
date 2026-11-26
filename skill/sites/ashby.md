# Ashby (jobs.ashbyhq.com)

Checked against a live form on 2026-11-26.

- **Captcha:** invisible reCAPTCHA Enterprise. Auto mode will not fire; the user clicks Submit.
- **No `<form>` element:** the page is an app; the submit button is a plain button
  ("Submit Application"). The CLI handles this.
- **Apply URL** ends in `/application`.
- **System fields:** `id:_systemfield_name` (legal name, one field), `id:_systemfield_email`,
  `id:_systemfield_resume` (file, required: `{"file": "resume"}`). Phone has a random id.
- **Yes/No questions are buttons**, not inputs: the snapshot shows them as kind `unknown`.
  Map them with the saved answer anyway (e.g. `{"answer": "work_authorization_us"}`); the CLI
  will list them for the user to click, because it can't verify button state reliably.
- **SMS / WhatsApp consent** radio groups are optional. Skip unless the user asked to be texted.
- **Puzzle and essay questions** (some companies put a coding puzzle in a textarea): these
  are the user's to answer. Create a pending question; draft only if it is about their
  experience, never solve a test question for them.
