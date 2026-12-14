# Greenhouse (job-boards.greenhouse.io, boards.greenhouse.io)

Checked against a live form on 2026-11-26.

- **Captcha:** invisible reCAPTCHA Enterprise on every form seen. Auto mode will not fire;
  the user clicks Submit.
- **Standard fields:** `id:first_name`, `id:last_name`, `id:email`, `id:phone` (with a
  country-code picker beside it: ignore the picker's search box), `id:country` (a dropdown).
- **Resume:** `id:resume`, a file input behind an "Attach" button. Map to `{"file": "resume"}`.
  Often shown as optional even when the employer expects it: map it anyway.
- **Custom questions:** keys look like `id:question_<number>`. Yes/no and multiple choice
  questions are **comboboxes** (type-ahead dropdowns). Map them with `"option"` set to the exact
  option text from the snapshot. If the snapshot shows no options, use the plain word
  ("Yes"/"No") and the CLI will pick the matching option, or report it for the user.
- **Essays** ("Why <company>?") are textareas. Draft from the resume only, under 150 words,
  specific to the job, `scope: "job"`.
- **Demographic questions** (gender, race, veteran, disability) appear at the end and are
  voluntary. Use the user's saved answers; "Decline to self-identify" is a valid answer.
- **Location questions** may ask about in-person work in a specific office: that's a
  per-company answer (`scope: "company"`).
- Questions are also published by the API (`/v1/boards/{board}/jobs/{id}?questions=true`);
  the CLI reads the page itself, so the two can differ slightly in wording.
