# Lever (jobs.lever.co, jobs.eu.lever.co)

Checked against a live form on 2026-11-26.

- **Captcha:** hCaptcha on the form. Auto mode will not fire; the user clicks Submit.
- **Apply URL** ends in `/apply`; the posting page itself has no form.
- **Resume first:** `id:resume-upload-input` (required) is the first field. Map to
  `{"file": "resume"}`. Lever may try to pre-fill other fields from the resume after upload;
  the CLI fills afterwards and reads everything back, so this is harmless.
- **Standard fields:** `name:name` (full name in one field), `name:email`, `name:phone`,
  `id:location-input` (current location; a type-ahead that may also set a hidden field),
  `name:org` (current company), `name:urls[LinkedIn]`, `name:urls[GitHub]`, `name:urls[Portfolio]`.
- **Custom question cards:** keys look like `name:cards[<uuid>][field<n>]`. Checkbox groups
  (e.g. languages) take several options: map `"option"` to the labels joined with `" | "`.
- **Consent checkboxes:** the user must approve the exact text before you map them to "yes".
  Ask them as a pending question that quotes the checkbox label.
- **EEO survey** (US jobs): optional selects at the end; use saved demographic answers.
