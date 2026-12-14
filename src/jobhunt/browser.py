"""Reading and filling application forms in the user's own Chrome. Nothing here sends anything.

This is the only module that imports playwright. Three properties protect the user:

1. Navigation is guarded. `open()` runs the guard first, and a route on the browser context
   aborts any main-frame page navigation (typed, clicked or from a popup) whose URL the guard
   refuses. Redirect hops are not routed by Playwright, so a page that lands off the list is
   sent to a blank page immediately and open() raises BlockedURL. Sub-resources and captcha
   frames load normally: the page needs them.
2. Typing is never trusted. Every fill reads the page back, and `ok` only means "the page now
   holds what we meant".
3. There is no public way to submit. `_click_submit` is private; only gate.submit may call it
   (a guard test in tests/test_no_phone_home.py enforces that).

Field values are always set through Playwright actions (fill, check, click), never by writing
to the page from JavaScript, so the page's own event handlers run exactly as for a person.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, cast

from playwright.sync_api import (
    BrowserContext,
    Frame,
    Locator,
    Page,
    Playwright,
    Route,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from jobhunt.hosts import APPLY_HOSTS, BlockedURL, check_url
from jobhunt.models import (
    Captcha,
    FieldKind,
    FillOutcome,
    FormField,
    FormSnapshot,
    Verdict,
)

log = logging.getLogger(__name__)


class BrowserError(RuntimeError):
    """The browser could not do what was asked (not installed, closed, page unusable)."""


def default_nav_guard(url: str) -> None:
    """Raise BlockedURL unless the URL is an application host over https."""
    check_url(url, APPLY_HOSTS)


# ---- the page-side scripts -------------------------------------------------------------------

# One function, run by page.evaluate. It READS the page and returns plain JSON. The only writes
# are bookkeeping attributes (never field values):
#   data-jobhunt-key     the field's key; every control of a radio/checkbox group gets the group key
#   data-jobhunt-opt     a group control's index into the field's options
#   data-jobhunt-submit  "1" on the single identified submit button
# Python finds a control again later with those attributes (see Browser._locator).
_SNAPSHOT_JS = r"""
() => {
  // ---- text helpers -------------------------------------------------------------------------
  const collapse = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const TRAILING_MARK = /\s*(\*|✱|\(required\))\s*$/i;
  const cleanLabel = (raw) => {
    let s = collapse(raw);
    for (;;) {
      const next = s.replace(TRAILING_MARK, '');
      if (next === s) return s;
      s = next;
    }
  };
  const endsRequired = (raw) => /(\*|✱)\s*$/.test(collapse(raw));

  // ---- visibility ---------------------------------------------------------------------------
  const isRendered = (el) => {
    if (!el.getClientRects().length) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden';
  };
  const hasZeroBox = (el) => {
    const r = el.getBoundingClientRect();
    return r.width === 0 && r.height === 0;
  };
  // Controls we may read: rendered, not aria-hidden, not zero-sized. File inputs are exempt
  // because they are usually hidden behind a button.
  const isUsable = (el, isFile) =>
    isFile || (isRendered(el) && el.getAttribute('aria-hidden') !== 'true' && !hasZeroBox(el));

  // ---- labels -------------------------------------------------------------------------------
  const textWithoutControls = (node) => {
    const clone = node.cloneNode(true);
    clone.querySelectorAll('input,select,textarea,script,style').forEach((n) => n.remove());
    return collapse(clone.textContent);
  };
  const textOfIds = (idList) =>
    collapse(
      (idList || '')
        .split(/\s+/)
        .filter(Boolean)
        .map((id) => {
          const n = document.getElementById(id);
          return n ? textWithoutControls(n) : '';
        })
        .join(' ')
    );

  // Raw label text (marks like "*" still present), first match wins.
  const labelFor = (el) => {
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      const t = l ? textWithoutControls(l) : '';
      if (t) return t;
    }
    const wrap = el.closest('label');
    if (wrap) {
      const t = textWithoutControls(wrap);
      if (t) return t;
    }
    const byIds = textOfIds(el.getAttribute('aria-labelledby'));
    if (byIds) return byIds;
    const aria = collapse(el.getAttribute('aria-label'));
    if (aria) return aria;
    // Ashby's search boxes have a title in the same entry, not linked to the input.
    const entry = el.closest('[data-field-path]');
    const title = entry && entry.querySelector('label.ashby-application-form-question-title');
    if (title && textWithoutControls(title)) return textWithoutControls(title);
    const box = el.parentElement && el.parentElement.closest('div,fieldset,li');
    if (box) {
      const before = [...box.querySelectorAll('label,legend')].filter(
        (n) => !n.contains(el) && n.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING
      );
      for (let i = before.length - 1; i >= 0; i--) {
        const t = textWithoutControls(before[i]);
        if (t) return t;
      }
    }
    return '';
  };

  const commonAncestor = (nodes) => {
    let a = nodes[0].parentElement;
    while (a && !nodes.every((n) => a.contains(n))) a = a.parentElement;
    return a;
  };

  // Raw label of a group of controls. `start` is the first control (or the group element itself
  // for a button group), `members` the group's controls, `everyMember` also the hidden ones.
  const groupLabel = (start, members, everyMember) => {
    const fieldset = start.closest('fieldset');
    if (fieldset) {
      const legend = [...fieldset.children].find((c) => c.tagName === 'LEGEND') ||
        fieldset.querySelector('legend');
      const t = legend ? textWithoutControls(legend) : '';
      if (t) return t;
    }
    const role = start.closest('[role=group],[role=radiogroup]');
    if (role) {
      const t = textOfIds(role.getAttribute('aria-labelledby')) ||
        collapse(role.getAttribute('aria-label'));
      if (t) return t;
    }
    // First element whose class contains "label", in the nearest container holding the whole
    // group. Stop climbing once the container also holds some other field's controls.
    let box = commonAncestor(members);
    while (box && box !== document.documentElement) {
      const foreign = [...box.querySelectorAll('input,select,textarea')].some(
        (c) => !everyMember.includes(c)
      );
      if (foreign) break;
      const hit = [...box.querySelectorAll('[class*="label" i]')].find(
        (n) => !members.some((m) => n.contains(m)) && textWithoutControls(n)
      );
      if (hit) return textWithoutControls(hit);
      box = box.parentElement;
    }
    return '';
  };

  // ---- what kind of control is this? --------------------------------------------------------
  const TEXT_TYPES = new Set(['text', 'email', 'tel', 'url', 'number', 'date', 'search', '']);
  const SKIP_TYPES = new Set(['hidden', 'submit', 'button', 'reset', 'image', 'password']);
  const CAPTCHA_FIELD = /recaptcha|h-captcha|cf-turnstile/i;

  const kindOf = (el, type, label) => {
    const tag = el.tagName.toLowerCase();
    const isCombo = el.getAttribute('role') === 'combobox' ||
      (tag === 'input' && TEXT_TYPES.has(type) && el.closest('[role=combobox]'));
    if (isCombo) return 'combobox';
    if (tag === 'textarea') return 'textarea';
    if (tag === 'select') return 'select';
    if (type === 'file') return 'file';
    if (TEXT_TYPES.has(type)) return type === 'search' && !label ? null : 'text';
    return label ? 'unknown' : null;
  };

  const comboOptions = (el) => {
    const holder = el.getAttribute('aria-controls') ? el : el.closest('[aria-controls]');
    const ids = holder ? holder.getAttribute('aria-controls').split(/\s+/).filter(Boolean) : [];
    const out = [];
    for (const id of ids) {
      const list = document.getElementById(id);
      if (list) {
        list.querySelectorAll('[role=option]').forEach((o) => {
          const t = collapse(o.textContent);
          if (t) out.push(t);
        });
      }
    }
    return out;
  };

  const isRequired = (el, raw) =>
    !!el.required || el.getAttribute('aria-required') === 'true' || endsRequired(raw);

  // ---- scope: the <form> with the most controls, else the whole document --------------------
  let root = document.body;
  let most = 0;
  for (const form of document.querySelectorAll('form')) {
    const n = form.querySelectorAll('input,select,textarea').length;
    if (n > most) {
      most = n;
      root = form;
    }
  }

  // Forget the stamps of any earlier snapshot.
  document
    .querySelectorAll('[data-jobhunt-key],[data-jobhunt-opt],[data-jobhunt-submit]')
    .forEach((n) => {
      n.removeAttribute('data-jobhunt-key');
      n.removeAttribute('data-jobhunt-opt');
      n.removeAttribute('data-jobhunt-submit');
    });

  // ---- collect fields in document order -----------------------------------------------------
  const fields = [];
  const keysSeen = new Map();
  const uniqueKey = (key) => {
    const n = (keysSeen.get(key) || 0) + 1;
    keysSeen.set(key, n);
    return n === 1 ? key : key + '#' + n;
  };
  // Some sites (Ashby) put a random UUID in a control's name that changes on every page load.
  // A key built from it would differ between two visits to the same form, so such a control is
  // keyed by its question text instead.
  const RANDOM_NAME = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  const nameKey = (name, label) =>
    RANDOM_NAME.test(name) && label ? 'label:' + label : 'name:' + name;
  const keyFor = (el, label) =>
    el.id ? 'id:' + el.id : el.name ? nameKey(el.name, label) : 'label:' + label;

  const addField = (key, kind, label, required, options, multiple, elements) => {
    const finalKey = uniqueKey(key);
    elements.forEach((el, i) => {
      el.setAttribute('data-jobhunt-key', finalKey);
      if (elements.length > 1 || kind === 'radio' || kind === 'checkbox') {
        el.setAttribute('data-jobhunt-opt', String(i));
      }
    });
    fields.push({ key: finalKey, kind, label, required, options, multiple });
  };

  const YESNO = '.ashby-application-form-input-yesno';
  const doneGroups = new Set();
  const candidates = root.querySelectorAll(
    'input,select,textarea,[role=combobox],[role=group],[role=radiogroup],' + YESNO
  );
  for (const el of candidates) {
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role');

    // Ashby draws a Yes/No question as two plain buttons: read it as one radio question.
    if (el.matches(YESNO)) {
      const buttons = [...el.querySelectorAll('button[data-option]')].filter(isRendered);
      const entry = el.closest('[data-field-path]') || el.parentElement;
      const title = entry && entry.querySelector('label');
      if (!buttons.length || !title) continue;
      const raw = textWithoutControls(title);
      const label = cleanLabel(raw);
      if (!label) continue;
      // The asterisk is drawn by CSS here, so "required" shows only in the class name.
      const required = /required/i.test(title.className) || endsRequired(raw);
      addField(
        'label:' + label, 'radio', label, required,
        buttons.map((b) => collapse(b.textContent)), false, buttons
      );
      continue;
    }
    if (el.closest(YESNO)) continue; // the hidden checkbox behind the two buttons

    // A group of buttons and no inputs is one "unknown" field the user answers by hand.
    if (role === 'group' || role === 'radiogroup') {
      if (!isRendered(el) || el.getAttribute('aria-hidden') === 'true') continue;
      if (el.querySelector('input,select,textarea,[role=group],[role=radiogroup]')) continue;
      const buttons = [...el.querySelectorAll('button,[role=button]')].filter(isRendered);
      if (!buttons.length) continue;
      const raw = groupLabel(el, [el], [el]);
      if (!collapse(raw)) continue;
      const label = cleanLabel(raw);
      addField(
        'label:' + label, 'unknown', label, isRequired(el, raw),
        buttons.map((b) => collapse(b.textContent)).filter(Boolean), false, [el]
      );
      continue;
    }

    // The input inside a combobox wrapper is the control; skip the wrapper itself.
    if (role === 'combobox' && tag !== 'input' && el.querySelector('input,textarea,select')) {
      continue;
    }
    const type = tag === 'input' ? el.type.toLowerCase() : tag;
    if (tag === 'input' && SKIP_TYPES.has(type)) continue;
    if (CAPTCHA_FIELD.test((el.name || '') + ' ' + (el.id || ''))) continue;
    if (!isUsable(el, type === 'file')) continue;

    // Radio and checkbox groups: all controls sharing a name are one field.
    if (type === 'radio' || type === 'checkbox') {
      const everyMember = el.name
        ? [...root.querySelectorAll('input[type=' + type + ']')].filter((i) => i.name === el.name)
        : [el];
      const groupId = type + ':' + el.name;
      if (el.name) {
        if (doneGroups.has(groupId)) continue;
        doneGroups.add(groupId);
      }
      const shown = everyMember.filter((m) => isUsable(m, false));
      const own = shown.map((m) => labelFor(m));
      const options = own.map(cleanLabel);
      let raw;
      let multiple = false;
      if (type === 'checkbox' && shown.length === 1) {
        raw = own[0];
      } else {
        raw = groupLabel(shown[0], shown, everyMember) || own[0];
        multiple = type === 'checkbox';
      }
      const label = cleanLabel(raw);
      const required = shown.some((m) => isRequired(m, '')) || endsRequired(raw);
      const base = el.name ? nameKey(el.name, label) : keyFor(el, label);
      addField(base, type, label, required, options, multiple, shown);
      continue;
    }

    const rawLabel = labelFor(el);
    const label = cleanLabel(rawLabel);
    const kind = kindOf(el, type, label);
    if (!kind) continue;
    let options = [];
    let multiple = false;
    let required = isRequired(el, rawLabel);
    if (kind === 'select') {
      options = [...el.options]
        .filter((o) => o.value !== '')
        .map((o) => collapse(o.label || o.textContent));
      multiple = !!el.multiple;
    } else if (kind === 'combobox') {
      options = comboOptions(el);
      const wrapper = el.closest('[role=combobox]');
      if (wrapper && wrapper.getAttribute('aria-required') === 'true') required = true;
    }
    addField(keyFor(el, label), kind, label, required, options, multiple, [el]);
  }

  // ---- submit button: exactly one candidate counts as identified ----------------------------
  const SUBMIT_TEXT = /^(submit|apply|send)( application)?$/i;
  const submitButtons = new Set(
    [...root.querySelectorAll('button[type=submit],input[type=submit]')].filter(isRendered)
  );
  root.querySelectorAll('button').forEach((b) => {
    if (isRendered(b) && SUBMIT_TEXT.test(collapse(b.textContent))) submitButtons.add(b);
  });
  if (submitButtons.size === 1) {
    [...submitButtons][0].setAttribute('data-jobhunt-submit', '1');
  }

  // ---- whole-page signals -------------------------------------------------------------------
  const CAPTCHA_SRC = /recaptcha|hcaptcha|turnstile/i;
  const captchaFrames = [...document.querySelectorAll('iframe')].filter((f) =>
    CAPTCHA_SRC.test(f.getAttribute('src') || f.src || '')
  );
  const isInvisibleFrame = (f) =>
    /size=invisible/i.test(f.getAttribute('src') || '') ||
    f.getAttribute('data-size') === 'invisible' ||
    !!f.closest('[data-size="invisible"]');
  const visibleCaptcha = captchaFrames.some((f) => {
    const r = f.getBoundingClientRect();
    return isRendered(f) && r.width >= 60 && r.height >= 60 && !isInvisibleFrame(f);
  });
  let captcha = 'none';
  if (visibleCaptcha) {
    captcha = 'visible';
  } else if (
    captchaFrames.length ||
    document.querySelector('.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey]')
  ) {
    captcha = 'invisible';
  }

  const loginWall = [...document.querySelectorAll('input[type=password]')].some(isRendered);
  const CODE_LABEL = /verification code|one-time code|security code/i;
  const codePrompt =
    !!document.querySelector('input[autocomplete~="one-time-code"]') ||
    [...document.querySelectorAll('input')].some(
      (i) => isRendered(i) && CODE_LABEL.test(labelFor(i))
    );

  // Signals for verify(): is a form still shown, and does it complain?
  const formShown = [...document.querySelectorAll('form')].some(isRendered);
  const invalidCount = [...document.querySelectorAll('[aria-invalid="true"]')].filter(
    isRendered
  ).length;
  const errorTexts = [
    ...document.querySelectorAll('[role=alert],[aria-live=assertive],[class*="error" i]'),
  ]
    .filter(isRendered)
    .map((n) => collapse(n.textContent))
    .filter(Boolean);

  return {
    fields,
    captcha,
    loginWall,
    codePrompt,
    submitCount: submitButtons.size,
    formShown,
    invalidCount,
    errorTexts,
  };
}
"""

# Reads (never writes) what a combobox widget displays: the text of its container, without the
# typing box and without the pop-up list of options (which would also contain every option).
_COMBO_DISPLAY_JS = r"""
(el) => {
  // The chosen value is not always beside the input: in React-select it sits in a sibling of
  // the input's own wrapper. Climb a few levels and stop at the first one that shows text, but
  // never into an ancestor that holds a <label> (that is the whole question, not the widget).
  let box = el.parentElement;
  for (let depth = 0; box && depth < 4; depth++, box = box.parentElement) {
    if (box.querySelector('label')) break;
    const clone = box.cloneNode(true);
    clone.querySelectorAll('input,textarea,[role=listbox],[role=option],script,style,svg,button')
      .forEach((n) => n.remove());
    const text = clone.textContent.replace(/\s+/g, ' ').trim();
    if (text) return text;
  }
  return '';
}
"""

# Listens for the person pressing Submit. Runs as an init script (every page load) and is also
# evaluated on the current page. The window flag keeps it from registering twice.
# A choice drawn as a <button> with no type would submit its form when clicked. Block submission for
# the length of this one click: sending is only ever done through the gate or by the person.
_PRESS_CHOICE_JS = r"""
(button) => {
  if (button.getAttribute('aria-pressed') === 'true') return;
  const form = button.closest('form');
  const block = (event) => { event.preventDefault(); event.stopImmediatePropagation(); };
  if (form) window.addEventListener('submit', block, true);
  try {
    button.click();
  } finally {
    if (form) window.removeEventListener('submit', block, true);
  }
}
"""

_SUBMIT_LISTENER_JS = r"""
(() => {
  if (window.__jobhuntListening) return;
  window.__jobhuntListening = true;
  const notify = () => {
    if (typeof window.__jobhuntSubmitted === 'function') {
      Promise.resolve(window.__jobhuntSubmitted()).catch(() => {});
    }
  };
  document.addEventListener('submit', notify, true);
  document.addEventListener('click', (e) => {
    const t = e.target;
    if (t instanceof Element && t.closest('[data-jobhunt-submit="1"]')) notify();
  }, true);
})();
"""

_SUBMITTED_URL = re.compile(r"confirmation|thank|success|submitted", re.I)
_SUBMITTED_TEXT = re.compile(
    r"thank you for (applying|your (application|interest))"
    r"|application (has been )?(submitted|received)",
    re.I,
)
_REJECTED_TEXT = re.compile(r"required|please (fix|correct|complete)|invalid", re.I)
# A flat refusal, often in a banner that is not marked up as a field error.
_REFUSED_TEXT = re.compile(r"we couldn.t submit your application|flagged as (possible )?spam", re.I)

_FILL_YOURSELF = "fill this one yourself"
_STEP_MS = 100  # polling step for waits, in milliseconds
_VERIFY_WAIT_MS = 60_000  # longest wait for the site to answer after a send
_CODE_WAIT_MS = 600_000  # longer when it asks the person for an emailed code
_SETTLE_MS = 3_000  # an error must stay this long to count as a refusal


# ---- small helpers ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    """Collapse all whitespace runs to single spaces."""
    return " ".join(text.split())


_TYPOGRAPHIC = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"}
)


def _fold(text: str) -> str:
    """Case-, space- and typography-insensitive form, for comparing labels.

    Curly quotes and long dashes become plain ones, so "Bachelor's" matches "Bachelor\u2019s".
    """
    return _norm(text).translate(_TYPOGRAPHIC).lower()


def _index_of(options: Sequence[str], value: str) -> int | None:
    """Index of the option equal to value (case/space-insensitive), else None."""
    wanted = _fold(value)
    for i, option in enumerate(options):
        if _fold(option) == wanted:
            return i
    return None


def _pick_option(texts: Sequence[str], value: str) -> int | None:
    """Pick the option equal to value, else the only one starting or containing it."""
    exact = _index_of(texts, value)
    if exact is not None:
        return exact
    wanted = _fold(value)
    starts = [i for i, t in enumerate(texts) if wanted and _fold(t).startswith(wanted)]
    if len(starts) == 1:
        return starts[0]
    inside = [i for i, t in enumerate(texts) if wanted and wanted in _fold(t)]
    return inside[0] if len(inside) == 1 and not starts else None


def _look(box: Locator, page: Page, value: str) -> tuple[Locator, int | None]:
    """The visible options of a dropdown, and which one (if any) is the value."""
    controls = box.get_attribute("aria-controls")
    listbox = page.locator(f'[id="{_quote(controls)}"]') if controls else None
    scope = listbox if listbox is not None and listbox.count() else page
    found = scope.locator("[role=option]:visible")
    return found, _pick_option(found.all_inner_texts(), value)


def _shorter_queries(value: str) -> list[str]:
    """The value, then the value with its last comma part dropped, and so on.

    A place search often knows "Springfield, Illinois" but not "Springfield, IL, USA": the extra
    detail we saved matches nothing. Each shorter form is tried only after the longer one fails.
    """
    queries = [value]
    parts = [p.strip() for p in value.split(",")]
    while len(parts) > 1:
        parts.pop()
        shorter = ", ".join(parts)
        if len(shorter) >= 3 and shorter not in queries:
            queries.append(shorter)
    return queries


def _quote(text: str) -> str:
    """Escape text for use inside a double-quoted CSS attribute value."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _key_selector(key: str) -> str:
    return f'[data-jobhunt-key="{_quote(key)}"]'


def _short(exc: PlaywrightError) -> str:
    """First line of a Playwright error message (the rest is a call log)."""
    lines = (exc.message or str(exc)).strip().splitlines()
    return f"{type(exc).__name__}: {lines[0] if lines else ''}"


def _is_closed_error(exc: PlaywrightError) -> bool:
    return "has been closed" in str(exc)


def _failed(field: FormField, value: str, reason: str, actual: str = "") -> FillOutcome:
    return FillOutcome(key=field.key, ok=False, expected=value, actual=actual, reason=reason)


def _done(field: FormField, value: str, actual: str, ok: bool, reason: str) -> FillOutcome:
    return FillOutcome(
        key=field.key, ok=ok, expected=value, actual=actual, reason="" if ok else reason
    )


class Browser:
    """The user's Chrome, with their saved login profile, restricted to the allowlist."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        headless: bool = False,
        nav_guard: Callable[[str], None] = default_nav_guard,
        extra_args: Sequence[str] = (),
    ) -> None:
        self._profile_dir = Path(profile_dir)
        self._headless = headless
        self._nav_guard = nav_guard
        self._extra_args = tuple(extra_args)
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._blocked_landings: list[str] = []  # off-list pages a redirect landed on
        self._submit_armed = False  # binding + init script registered (do it once)
        self._submitted = False

    # ---- lifecycle ---------------------------------------------------------------------------

    def __enter__(self) -> Browser:
        self._profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._profile_dir, 0o700)
        self._playwright = sync_playwright().start()
        try:
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self._profile_dir),
                channel="chrome",
                headless=self._headless,
                args=[*self._extra_args],
                service_workers="block",  # a service worker could answer requests past our route
                accept_downloads=False,
            )
        except PlaywrightError as exc:
            self._playwright.stop()
            self._playwright = None
            raise BrowserError(f"could not start Google Chrome: {_short(exc)}") from exc
        self._context.route("**/*", self._route)
        self._context.on("page", self._watch_page)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._watch_page(self._page)
        self._page.set_default_timeout(15_000)
        self._page.set_default_navigation_timeout(30_000)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        context, playwright = self._context, self._playwright
        self._context = self._page = self._playwright = None
        try:
            if context is not None:
                context.close()
        except PlaywrightError as close_exc:
            if not _is_closed_error(close_exc):  # a window the user already closed is fine
                raise
        finally:
            if playwright is not None:
                playwright.stop()

    def _require_page(self) -> Page:
        if self._page is None:
            raise BrowserError("the browser is not running: use it as a context manager")
        return self._page

    def _route(self, route: Route) -> None:
        """Abort any page (main-frame) navigation the guard refuses; let everything else load."""
        request = route.request
        if request.is_navigation_request() and request.frame.parent_frame is None:
            try:
                self._nav_guard(request.url)
            except ValueError as exc:  # BlockedURL is a ValueError; refuse on any such error
                log.warning("blocked navigation to %s: %s", request.url, exc)
                route.abort("aborted")
                return
        route.continue_()

    def _watch_page(self, page: Page) -> None:
        """Second line of defence for redirects, which the route does not see.

        Playwright routes the request we continue, but not the hops of a redirect chain it
        starts. So when the top-level page lands somewhere the guard refuses, send it to a blank
        page at once and remember where it landed (open() reports it).
        """
        page.on("framenavigated", lambda frame: self._check_landing(page, frame))

    @staticmethod
    def _leave_blocked_page(page: Page) -> None:
        """Get the page to about:blank. Two callers may both try; one goto then loses a race."""
        if page.url == "about:blank":
            return
        try:
            page.goto("about:blank")
        except PlaywrightError as exc:
            log.info("leaving a blocked page: %s", _short(exc))
        page.wait_for_url("about:blank")

    def _check_landing(self, page: Page, frame: Frame) -> None:
        url = frame.url
        if frame != page.main_frame or url == "about:blank" or url.startswith("chrome-error:"):
            return
        try:
            self._nav_guard(url)
        except ValueError as exc:
            log.warning("page landed on a blocked URL, leaving it: %s (%s)", url, exc)
            self._blocked_landings.append(url)
            self._leave_blocked_page(page)

    # ---- opening and reading -----------------------------------------------------------------

    def open(self, url: str) -> None:
        """Go to url (the guard is asked first; BlockedURL propagates) and wait for it to settle."""
        self._nav_guard(url)
        page = self._require_page()
        self._blocked_landings.clear()
        try:
            page.goto(url, wait_until="load")
        except PlaywrightError as exc:
            if self._blocked_landings:
                self._leave_blocked_page(page)
                raise BlockedURL(f"{url} redirected to a blocked URL") from exc
            raise BrowserError(f"could not open {url}: {_short(exc)}") from exc
        if self._blocked_landings:
            self._leave_blocked_page(page)
            raise BlockedURL(f"{url} redirected to a blocked URL: {self._blocked_landings[-1]}")
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeoutError:
            log.info("page still busy after 30 s, continuing: %s", url)

    def _read_page(self) -> dict[str, Any]:
        return cast("dict[str, Any]", self._require_page().evaluate(_SNAPSHOT_JS))

    def snapshot(self) -> FormSnapshot:
        """Read the form on the current page (and stamp its controls so fill() can find them)."""
        raw = self._read_page()
        fields = tuple(
            FormField(
                key=f["key"],
                kind=cast("FieldKind", f["kind"]),
                label=f["label"],
                required=bool(f["required"]),
                options=tuple(f["options"]),
                multiple=bool(f["multiple"]),
            )
            for f in raw["fields"]
        )
        recipe = [[f.key, f.kind, f.label, f.required, list(f.options)] for f in fields]
        form_hash = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode("utf-8")).hexdigest()
        return FormSnapshot(
            url=self._require_page().url,
            fields=fields,
            captcha=cast("Captcha", raw["captcha"]),
            login_wall=bool(raw["loginWall"]),
            code_prompt=bool(raw["codePrompt"]),
            submit_found=raw["submitCount"] == 1,
            form_hash=form_hash,
        )

    # ---- filling -----------------------------------------------------------------------------

    def _locator(self, field: FormField) -> Locator:
        """The page controls stamped with this field's key (snapshot first if none are)."""
        page = self._require_page()
        loc = page.locator(_key_selector(field.key))
        if loc.count() == 0:
            self.snapshot()
            loc = page.locator(_key_selector(field.key))
        return loc

    def _option(self, field: FormField, index: int) -> Locator:
        """The one control of a radio/checkbox group that stands for options[index]."""
        selector = f'{_key_selector(field.key)}[data-jobhunt-opt="{index}"]'
        return self._require_page().locator(selector)

    def fill(self, field: FormField, value: str) -> FillOutcome:
        """Put value in the field, then read the page back. ok only if the page holds it."""
        if field.kind == "unknown":
            return _failed(field, value, _FILL_YOURSELF)
        if field.kind == "file":
            return _failed(field, value, "this is a file field: use upload()")
        try:
            loc = self._locator(field)
            if loc.count() == 0:
                return _failed(field, value, "field not found on the page")
            if field.kind in ("text", "textarea"):
                return self._fill_text(field, loc, value)
            if field.kind == "select":
                return self._fill_select(field, loc, value)
            if field.kind == "radio":
                return self._fill_radio(field, value)
            if field.kind == "checkbox":
                return self._fill_checkbox(field, value)
            return self._fill_combobox(field, loc, value)
        except PlaywrightError as exc:
            if _is_closed_error(exc):
                raise BrowserError("the browser window was closed") from exc
            return _failed(field, value, _short(exc))

    def _fill_text(self, field: FormField, loc: Locator, value: str) -> FillOutcome:
        el = loc.first
        el.fill(value)
        actual = el.input_value()
        return _done(
            field, value, actual, _norm(actual) == _norm(value), "page holds another value"
        )

    def _fill_select(self, field: FormField, loc: Locator, value: str) -> FillOutcome:
        el = loc.first
        labels: list[str] = el.evaluate("el => [...el.options].map(o => o.label)")
        wanted = [v for v in value.split("|")] if field.multiple else [value]
        chosen: list[str] = []
        for part in wanted:
            index = _index_of(labels, part)
            if index is None:
                return _failed(field, value, f"no option {part.strip()!r} in {labels}")
            chosen.append(labels[index])
        el.select_option(label=chosen)
        selected: list[str] = el.evaluate("el => [...el.selectedOptions].map(o => o.label)")
        actual = " | ".join(_norm(s) for s in selected)
        ok = sorted(map(_fold, selected)) == sorted(map(_fold, chosen))
        return _done(field, value, actual, ok, "page selected another option")

    def _read_group(self, loc: Locator) -> set[int]:
        """Indexes (into options) of the checked controls of a radio/checkbox group."""
        states: list[list[Any]] = loc.evaluate_all(
            "els => els.map(e => [Number(e.dataset.jobhuntOpt), "
            "e.tagName === 'BUTTON' ? e.getAttribute('aria-pressed') === 'true' : e.checked])"
        )
        return {int(index) for index, checked in states if checked}

    def _fill_radio(self, field: FormField, value: str) -> FillOutcome:
        index = _index_of(field.options, value)
        if index is None:
            return _failed(field, value, f"no option {value!r} in {list(field.options)}")
        option = self._option(field, index)
        if option.evaluate("e => e.tagName") == "BUTTON":
            option.evaluate(_PRESS_CHOICE_JS)
        else:
            option.check()
        checked = self._read_group(self._require_page().locator(_key_selector(field.key)))
        actual = " | ".join(field.options[i] for i in sorted(checked) if i < len(field.options))
        return _done(field, value, actual, checked == {index}, "page checked another option")

    def _fill_checkbox(self, field: FormField, value: str) -> FillOutcome:
        if field.multiple:
            parts = [p for p in (_norm(x) for x in value.split("|")) if p]
            wanted: set[int] = set()
            for part in parts:
                index = _index_of(field.options, part)
                if index is None:
                    return _failed(field, value, f"no option {part!r} in {list(field.options)}")
                wanted.add(index)
        else:
            answer = _fold(value)
            if answer not in ("yes", "no"):
                return _failed(field, value, 'a single checkbox takes "yes" or "no"')
            wanted = {0} if answer == "yes" else set()
        for index in range(len(field.options)):
            self._option(field, index).set_checked(index in wanted)
        checked = self._read_group(self._require_page().locator(_key_selector(field.key)))
        if field.multiple:
            actual = " | ".join(field.options[i] for i in sorted(checked) if i < len(field.options))
        else:
            actual = "yes" if checked else "no"
        return _done(field, value, actual, checked == wanted, "page checked other boxes")

    def _fill_combobox(self, field: FormField, loc: Locator, value: str) -> FillOutcome:
        page = self._require_page()
        if "\n" in value or "\r" in value:
            return _failed(field, value, "a line break would press Enter, which we never do")
        box = loc.first
        box.click()

        # 1. A fixed list is already open after the click: pick from what it offers. Typing first
        #    would let the widget filter the list with its own, stricter text match.
        options, index = _look(box, page, value)
        for _ in range(600 // _STEP_MS):
            if index is not None:
                break
            page.wait_for_timeout(_STEP_MS)
            options, index = _look(box, page, value)
        # 2. A search box (a city, say) offers nothing until typed into. Try the value, then
        #    shorter forms of it, since the search may not know everything we saved.
        used = value
        if index is None:
            for attempt, query in enumerate(_shorter_queries(value)):
                if attempt and box.evaluate("el => el.tagName") == "INPUT":
                    box.fill("")  # clear the previous attempt before typing the next
                page.keyboard.type(query)
                for _ in range((5000 if attempt == 0 else 3000) // _STEP_MS):
                    options, index = _look(box, page, query)
                    if index is not None:
                        break
                    page.wait_for_timeout(_STEP_MS)
                if index is not None:
                    used = query
                    break
        if index is None:
            if box.evaluate("el => el.tagName") == "INPUT":
                box.fill("")  # take back the half-typed text
            page.keyboard.press("Escape")  # an open menu would cover the next field
            return _failed(field, value, "no option on the page matches this value")

        chosen = options.all_inner_texts()[index]
        options.nth(index).click()
        shown: str = box.evaluate(_COMBO_DISPLAY_JS)
        # The page may show a shorter rendering of the chosen option (a phone-country box shows
        # "+1" for "United States"). We clicked an option that matched the value by its text, so
        # accept a widget that now holds something and has closed its list.
        closed = box.get_attribute("aria-expanded") != "true"
        matched = _fold(used) in _fold(shown) or (
            bool(shown) and closed and _fold(used) in _fold(chosen)
        )
        if not matched:
            # Some widgets put the choice into the typing box itself, a moment after the click.
            # Accept that only when it is exactly the option that was clicked.
            for _ in range(2000 // _STEP_MS):
                typed: str = box.evaluate("el => el.value || ''")
                if _fold(typed) == _fold(chosen):
                    shown, matched = typed, True
                    break
                page.wait_for_timeout(_STEP_MS)
        return _done(field, value, shown, matched, "the widget does not show the value")

    def _uploaded_name(self, loc: Locator, path: Path) -> str:
        """Read back which file the field holds, up to 8 s.

        Many forms (Greenhouse) swap the file input for a "file attached" display as soon as a
        file is chosen, so the input we filled is gone. Then the proof is the file's name showing
        on the page.
        """
        page = self._require_page()
        for _ in range(8000 // _STEP_MS):
            try:
                name: str = loc.first.evaluate(
                    "el => (el.files && el.files.length ? el.files[0].name : '')", timeout=300
                )
            except PlaywrightError:
                name = ""  # the input was replaced: look for the name on the page instead
            if name:
                return name
            if page.get_by_text(path.name, exact=False).count():
                return path.name
            page.wait_for_timeout(_STEP_MS)
        return ""

    def upload(self, field: FormField, path: Path) -> FillOutcome:
        """Attach a file to a file field (no dialog: the hidden input is set directly)."""
        expected = str(path)
        if field.kind != "file":
            return _failed(field, expected, "not a file field")
        if not path.is_file():
            return _failed(field, expected, "no such file")
        try:
            loc = self._locator(field)
            if loc.count() == 0:
                return _failed(field, expected, "field not found on the page")
            el = loc.first
            el.set_input_files(str(path))
            actual = self._uploaded_name(loc, path)
        except PlaywrightError as exc:
            if _is_closed_error(exc):
                raise BrowserError("the browser window was closed") from exc
            return _failed(field, expected, _short(exc))
        return _done(field, expected, actual, actual == path.name, "page holds another file")

    def render_pdf(self, html: str, dest: Path) -> None:
        """Print an HTML string to a PDF file. The page is built from text: no network is used."""
        if self._context is None:
            raise BrowserError("the browser is not running: use it as a context manager")
        page = self._context.new_page()
        try:
            page.set_content(html, wait_until="load")
            data = page.pdf(format="Letter", print_background=False, prefer_css_page_size=True)
        except PlaywrightError as exc:
            raise BrowserError(f"could not make the PDF: {_short(exc)}") from exc
        finally:
            try:
                page.close()
            except PlaywrightError as exc:
                if not _is_closed_error(exc):
                    raise
        _write_private(dest, data)

    # ---- the person presses Submit -----------------------------------------------------------

    def _on_user_submit(self, source: Any) -> None:
        """Binding called by the page. Only the top-level page counts (not a captcha iframe)."""
        if self._page is not None and source["frame"] == self._page.main_frame:
            self._submitted = True

    def wait_for_user_submit(self, timeout_s: float) -> bool:
        """Review mode: True as soon as the person submits, False on timeout or window closed."""
        page = self._require_page()
        context = cast("BrowserContext", self._context)
        try:
            self._read_page()  # re-stamp the submit button on the page the person will use
            if not self._submit_armed:
                context.expose_binding(
                    "__jobhuntSubmitted", lambda source: self._on_user_submit(source)
                )
                context.add_init_script(_SUBMIT_LISTENER_JS)
                self._submit_armed = True
            page.evaluate(_SUBMIT_LISTENER_JS)  # init scripts only cover later page loads
            self._submitted = False
            remaining = int(timeout_s * 1000)
            while remaining > 0 and not self._submitted:
                page.wait_for_timeout(_STEP_MS)
                remaining -= _STEP_MS
        except PlaywrightError as exc:
            if page.is_closed() or _is_closed_error(exc):
                return (
                    self._submitted
                )  # window closed: not an error (True only if they had submitted)
            raise
        return self._submitted

    # ---- after a send ------------------------------------------------------------------------

    def verify(self) -> tuple[Verdict, str]:
        """Judge the page after a send: (submitted | rejected | unknown, a text excerpt)."""
        page = self._require_page()
        # These forms send in the background without loading a new page, so "the page is idle"
        # says nothing. Keep the window open until the site answers: closing it while the request
        # is still on its way can cancel the application.
        waited = complaining = 0
        excerpt = ""
        while True:
            try:
                raw = self._read_page()
                text = page.inner_text("body")
                excerpt = _norm(text)[:2000]
                if _SUBMITTED_URL.search(page.url) or _SUBMITTED_TEXT.search(text):
                    return "submitted", excerpt
                if _REFUSED_TEXT.search(text):
                    return "rejected", excerpt
                form_shown = bool(raw["formShown"]) or raw["submitCount"] > 0
                complains = raw["invalidCount"] > 0 or any(
                    _REJECTED_TEXT.search(t) for t in raw["errorTexts"]
                )
                asks_code = bool(raw["codePrompt"])  # the person types it in this window
                complaining = complaining + _STEP_MS if form_shown and complains else 0
                if complaining >= _SETTLE_MS and not asks_code:
                    return "rejected", excerpt
                if waited >= (_CODE_WAIT_MS if asks_code else _VERIFY_WAIT_MS):
                    return "unknown", excerpt
            except PlaywrightError as exc:
                if page.is_closed() or _is_closed_error(exc):
                    return "unknown", excerpt  # the person closed the window
                if waited >= _VERIFY_WAIT_MS:  # otherwise the page was mid-move: look again
                    return "unknown", excerpt
            try:
                page.wait_for_timeout(_STEP_MS)
            except PlaywrightError:
                return "unknown", excerpt
            waited += _STEP_MS

    def save_evidence(self, dest_without_ext: Path) -> str:
        """Write <dest>.png (full-page screenshot) and <dest>.txt (page text), both 0600."""
        page = self._require_page()
        dest = Path(dest_without_ext)
        dest.parent.mkdir(parents=True, exist_ok=True)
        png = Path(f"{dest}.png")
        txt = Path(f"{dest}.txt")
        # Write the bytes ourselves so the files are created private (never world-readable).
        _write_private(png, page.screenshot(full_page=True))
        _write_private(txt, page.inner_text("body")[:20_000].encode("utf-8"))
        return str(png)

    # ---- the one way to send (private) -------------------------------------------------------

    def _click_submit(self) -> None:
        """Click the identified submit button. ONLY gate.submit may call this."""
        page = self._require_page()
        button = page.locator('[data-jobhunt-submit="1"]')
        if button.count() != 1:
            if not self.snapshot().submit_found:
                raise BrowserError("no single submit button could be identified on this page")
            button = page.locator('[data-jobhunt-submit="1"]')
        button.click()


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)  # also tightens a file that already existed with looser rights
