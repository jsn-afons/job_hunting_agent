"""B1-B9: the browser module, driven by headless Chrome against the local practice forms.

Everything stays on this machine: the forms are served from 127.0.0.1, the navigation guard
allows only that origin, and Chrome is started with CHROME_OFFLINE_ARGS so any other host name
fails to resolve.
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import CHROME_OFFLINE_ARGS

from jobhunt.browser import Browser, BrowserError
from jobhunt.hosts import BlockedURL
from jobhunt.models import FormField, FormSnapshot

pytestmark = pytest.mark.browser

FORMS = Path(__file__).parent / "forms"
CHROME_APP = Path("/Applications/Google Chrome.app")


# ---- fixtures ---------------------------------------------------------------------------------


class _QuietHandler(SimpleHTTPRequestHandler):
    """Serves tests/forms; /redirect-off bounces to a different host name (localhost)."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (stdlib signature)
        return

    def do_GET(self) -> None:
        if self.path == "/redirect-off":
            port = self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{port}/thanks.html")
            self.end_headers()
            return
        super().do_GET()


class _Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse-DNS lookup we neither need nor want.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()[:2]
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]


@pytest.fixture(scope="session")
def server():
    httpd = _Server(("127.0.0.1", 0), partial(_QuietHandler, directory=str(FORMS)))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(scope="session")
def base(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


class Guard:
    """Allows only the practice-form origin and remembers every URL it was asked about."""

    def __init__(self, base: str) -> None:
        self.prefix = base + "/"
        self.asked: list[str] = []

    def __call__(self, url: str) -> None:
        self.asked.append(url)
        if not url.startswith(self.prefix):
            raise BlockedURL(f"not the practice server: {url}")


@pytest.fixture(scope="module")
def guard(base) -> Guard:
    return Guard(base)


class SharedBrowser:
    """One headless Chrome for the whole module (fast). Playwright's sync API allows only one
    running instance per thread, so tests that need a Browser of their own call close() first;
    the next test that asks for `browser` gets a fresh one."""

    def __init__(self, guard: Guard, root: Path) -> None:
        self.guard, self.root, self.browser, self.count = guard, root, None, 0

    def get(self) -> Browser:
        if self.browser is None:
            if not CHROME_APP.exists():
                pytest.skip("Google Chrome is not installed")
            self.count += 1
            candidate = Browser(
                self.root / f"profile{self.count}",
                headless=True,
                nav_guard=self.guard,
                extra_args=CHROME_OFFLINE_ARGS,
            )
            try:
                candidate.__enter__()
            except BrowserError as exc:  # Chrome present but cannot start
                pytest.skip(str(exc))
            self.browser = candidate
        return self.browser

    def close(self) -> None:
        if self.browser is not None:
            self.browser.__exit__(None, None, None)
            self.browser = None


@pytest.fixture(scope="module")
def shared(guard, tmp_path_factory):
    holder = SharedBrowser(guard, tmp_path_factory.mktemp("chrome"))
    yield holder
    holder.close()


@pytest.fixture
def browser(shared) -> Browser:
    return shared.get()


PAGES = (
    "greenhouse_like.html",
    "greenhouse_like_nocaptcha.html",
    "lever_like.html",
    "ashby_like.html",
    "visible_captcha.html",
    "login.html",
    "code.html",
    "plain.html",
    "thanks.html",
)


def load(browser: Browser, base: str, page: str) -> None:
    """Load a practice page quickly (the route still guards it). open() has its own tests."""
    browser._page.goto(f"{base}/{page}")


def snap(browser: Browser, base: str, page: str) -> FormSnapshot:
    load(browser, base, page)
    return browser.snapshot()


@pytest.fixture(scope="module")
def snapshots(shared, base) -> dict[str, FormSnapshot]:
    """Every practice page, opened through the real open() once and snapshotted once."""
    browser = shared.get()
    result = {}
    for page in PAGES:
        browser.open(f"{base}/{page}")
        result[page] = browser.snapshot()
    return result


def field(snapshot: FormSnapshot, key: str) -> FormField:
    return next(f for f in snapshot.fields if f.key == key)


def row(f: FormField) -> tuple:
    return (f.key, f.kind, f.label, f.required, list(f.options), f.multiple)


# ---- B1: snapshot lists exactly the expected fields -----------------------------------------

GREENHOUSE_FIELDS = [
    ("id:first_name", "text", "First Name", True, [], False),
    ("id:last_name", "text", "Last Name", True, [], False),
    ("id:email", "text", "Email", True, [], False),
    ("id:phone", "text", "Phone", True, [], False),
    ("id:resume", "file", "Resume/CV", False, [], False),
    ("id:question_101", "combobox", "Do you require visa sponsorship?", True, ["Yes", "No"], False),
    ("id:question_102", "textarea", "Why Example Co?", True, [], False),
    ("id:question_103", "text", "Website", False, [], False),
    ("name:question_104", "radio", "Are you open to relocation?", True, ["Yes", "No"], False),
]
LEVER_FIELDS = [
    ("id:resume-upload-input", "file", "Resume/CV", True, [], False),
    ("name:name", "text", "Full name", True, [], False),
    ("name:email", "text", "Email", True, [], False),
    ("name:phone", "text", "Phone", False, [], False),
    ("id:location-input", "text", "Current location", True, [], False),
    ("name:urls[LinkedIn]", "text", "LinkedIn URL", False, [], False),
    (
        "name:cards[a1][field0]",
        "checkbox",
        "Which languages do you speak?",
        True,
        ["English", "Spanish", "French"],
        True,
    ),
    (
        "name:consent",
        "checkbox",
        "I agree to the privacy notice",
        True,
        ["I agree to the privacy notice"],
        False,
    ),
    ("name:comments", "textarea", "Additional information", False, [], False),
]
ASHBY_FIELDS = [
    ("id:_systemfield_name", "text", "Legal Name", True, [], False),
    ("id:_systemfield_email", "text", "Email", True, [], False),
    ("id:phone_1", "text", "Phone", True, [], False),
    (
        "name:smsConsent",
        "radio",
        "SMS consent",
        False,
        ["Yes - I consent", "No - I do not consent"],
        False,
    ),
    ("id:_systemfield_resume", "file", "Resume", True, [], False),
    (
        "id:essay_1",
        "textarea",
        "Please elaborate on your experience building software",
        True,
        [],
        False,
    ),
    (
        "label:Are you authorized to work in the US?",
        "unknown",
        "Are you authorized to work in the US?",
        True,
        ["Yes", "No"],
        False,
    ),
]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("greenhouse_like.html", GREENHOUSE_FIELDS),
        ("greenhouse_like_nocaptcha.html", GREENHOUSE_FIELDS),
        ("lever_like.html", LEVER_FIELDS),
        ("ashby_like.html", ASHBY_FIELDS),
    ],
)
def test_b1_snapshot_lists_exactly_the_expected_fields(snapshots, base, page, expected):
    snapshot = snapshots[page]
    assert [row(f) for f in snapshot.fields] == expected
    assert snapshot.url == f"{base}/{page}"


def test_b1_snapshot_matches_expected_json_for_every_practice_form(snapshots):
    expected = json.loads((FORMS / "EXPECTED.json").read_text())
    checked = 0
    for page, want in expected.items():
        if page.startswith("_"):
            continue
        snapshot = snapshots[page]
        assert snapshot.captcha == want["captcha"], page
        assert snapshot.login_wall == want["login_wall"], page
        assert snapshot.code_prompt == want["code_prompt"], page
        assert snapshot.submit_found == want["submit_found"], page
        fields = want.get("fields")
        if fields == "same as greenhouse_like.html":
            fields = expected["greenhouse_like.html"]["fields"]
        if isinstance(fields, list):
            assert [list(row(f)) for f in snapshot.fields] == fields, page
        checked += 1
    assert checked == 7


# ---- B2: page-level signals -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "captcha", "login_wall", "code_prompt", "submit_found"),
    [
        ("greenhouse_like.html", "invisible", False, False, True),
        ("greenhouse_like_nocaptcha.html", "none", False, False, True),
        ("lever_like.html", "invisible", False, False, True),
        ("ashby_like.html", "invisible", False, False, True),
        ("visible_captcha.html", "visible", False, False, True),
        ("login.html", "none", True, False, True),
        ("code.html", "none", False, True, True),
        ("plain.html", "none", False, False, False),
        ("thanks.html", "none", False, False, False),
    ],
)
def test_b2_page_signals(snapshots, page, captcha, login_wall, code_prompt, submit_found):
    snapshot = snapshots[page]
    assert snapshot.captcha == captcha
    assert snapshot.login_wall is login_wall
    assert snapshot.code_prompt is code_prompt
    assert snapshot.submit_found is submit_found


def test_b2_two_submit_buttons_is_not_found(browser, base):
    browser._page.set_content(
        "<form><input id=a><button type=submit>Go</button><button type=submit>Apply</button></form>"
    )
    assert browser.snapshot().submit_found is False


def test_b2_password_field_is_never_listed(snapshots):
    assert [f.key for f in snapshots["login.html"].fields] == ["id:u"]


# ---- B3: the form hash -----------------------------------------------------------------------


def test_b3_form_hash_is_stable_and_changes_with_the_form(browser, base):
    first = snap(browser, base, "greenhouse_like.html")
    second = snap(browser, base, "greenhouse_like.html")
    assert first.form_hash == second.form_hash
    assert len(first.form_hash) == 64

    browser._page.evaluate(
        """() => {
          const d = document.createElement('div');
          d.innerHTML = '<label for="extra">Pronouns</label><input id="extra" type="text">';
          document.getElementById('application-form').prepend(d);
        }"""
    )
    changed = browser.snapshot()
    assert "id:extra" in [f.key for f in changed.fields]
    assert changed.form_hash != first.form_hash
    # Another form entirely hashes differently too.
    assert snap(browser, base, "lever_like.html").form_hash != first.form_hash


def test_b3_form_hash_follows_the_documented_recipe(snapshots):
    import hashlib

    snapshot = snapshots["ashby_like.html"]
    recipe = [[f.key, f.kind, f.label, f.required, list(f.options)] for f in snapshot.fields]
    digest = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()
    assert snapshot.form_hash == digest


def test_b3_duplicate_keys_get_numbered_suffixes(browser, base):
    browser._page.set_content(
        "<form><label for=a>One</label><input id=a>"
        "<input name=n><input name=n><input name=n></form>"
    )
    assert [f.key for f in browser.snapshot().fields] == ["id:a", "name:n", "name:n#2", "name:n#3"]


# ---- B4: filling every kind, read back -----------------------------------------------------


def test_b4_text_and_textarea_fill_and_read_back(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    out = browser.fill(field(snapshot, "id:first_name"), "Ada")
    assert (out.ok, out.actual, out.expected, out.reason) == (True, "Ada", "Ada", "")
    out = browser.fill(field(snapshot, "id:question_102"), "Because  I like it.")
    assert out.ok and out.actual == "Because  I like it."  # compared after whitespace is normalised


def test_b4_fill_before_snapshot_takes_a_snapshot_first(browser, base):
    load(browser, base, "greenhouse_like.html")
    out = browser.fill(FormField("id:email", "text", "Email", True), "a@b.co")
    assert out.ok and out.actual == "a@b.co"


def test_b4_combobox_picks_the_right_option_and_reads_back_display(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    f = field(snapshot, "id:question_101")
    out = browser.fill(f, "no")  # case-insensitive
    assert out.ok, out
    assert out.actual == "No"
    out = browser.fill(f, "Yes")
    assert out.ok and out.actual == "Yes"  # replaced, not appended


def test_b4_combobox_without_a_matching_option_fails_and_clears_typing(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    f = field(snapshot, "id:question_101")
    out = browser.fill(f, "Maybe")
    assert out.ok is False
    assert "no option" in out.reason
    assert browser._page.input_value("#question_101") == ""
    assert browser._page.inner_text("#question_101-value") == ""


def test_b4_combobox_refuses_a_line_break(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    out = browser.fill(field(snapshot, "id:question_101"), "Yes\n")
    assert out.ok is False and "Enter" in out.reason


def test_b4_radio_by_label_case_insensitive(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    f = field(snapshot, "name:question_104")
    out = browser.fill(f, "  yes ")
    assert out.ok and out.actual == "Yes"
    out = browser.fill(f, "No")
    assert out.ok and out.actual == "No"
    assert browser._page.is_checked("#q104_no") and not browser._page.is_checked("#q104_yes")
    bad = browser.fill(f, "Perhaps")
    assert bad.ok is False and "no option" in bad.reason


def test_b4_radio_inside_a_radiogroup_with_aria_label(browser, base):
    snapshot = snap(browser, base, "ashby_like.html")
    out = browser.fill(field(snapshot, "name:smsConsent"), "no - i do not consent")
    assert out.ok and out.actual == "No - I do not consent"


def test_b4_checkbox_group_and_single_checkbox(browser, base):
    snapshot = snap(browser, base, "lever_like.html")
    langs = field(snapshot, "name:cards[a1][field0]")
    out = browser.fill(langs, "English | French")
    assert out.ok and out.actual == "English | French"
    out = browser.fill(langs, "spanish")  # "set exactly those": the other two are unchecked
    assert out.ok and out.actual == "Spanish"
    assert browser.fill(langs, "German").ok is False

    consent = field(snapshot, "name:consent")
    assert browser.fill(consent, "yes").actual == "yes"
    out = browser.fill(consent, "no")
    assert out.ok and out.actual == "no"
    assert browser.fill(consent, "maybe").ok is False


def test_b4_lever_names_with_brackets_are_found_again(browser, base):
    snapshot = snap(browser, base, "lever_like.html")
    out = browser.fill(field(snapshot, "name:urls[LinkedIn]"), "linkedin.example/ada")
    assert out.ok and out.actual == "linkedin.example/ada"


def test_b4_unknown_is_never_filled(browser, base):
    snapshot = snap(browser, base, "ashby_like.html")
    f = field(snapshot, "label:Are you authorized to work in the US?")
    out = browser.fill(f, "Yes")
    assert out.ok is False
    assert out.reason == "fill this one yourself"
    assert out.actual == ""
    assert browser._page.locator(".yesno[aria-pressed=true]").count() == 0  # nothing clicked


def test_b4_select_is_matched_by_label_and_read_back(browser, base):
    browser._page.set_content(
        "<form><label for=c>Colour</label><select id=c>"
        "<option value=''>Choose</option><option value=r>Red</option><option value=b>Blue</option>"
        "</select><label for=m>Many</label><select id=m multiple>"
        "<option>A</option><option>B</option><option>C</option></select></form>"
    )
    snapshot = browser.snapshot()
    colour, many = field(snapshot, "id:c"), field(snapshot, "id:m")
    assert (colour.kind, colour.options, colour.multiple) == ("select", ("Red", "Blue"), False)
    assert (many.kind, many.multiple) == ("select", True)
    out = browser.fill(colour, "blue")
    assert out.ok and out.actual == "Blue"
    assert browser.fill(colour, "Green").ok is False
    out = browser.fill(many, "A | C")
    assert out.ok and out.actual == "A | C"


def test_b4_a_page_that_rewrites_what_we_typed_is_not_ok(browser, base):
    browser._page.set_content(
        "<form><label for=n>Name</label>"
        '<input id=n oninput="this.value = this.value.toUpperCase()"></form>'
    )
    out = browser.fill(field(browser.snapshot(), "id:n"), "ada")
    assert out.ok is False
    assert out.actual == "ADA" and out.expected == "ada"


def test_b4_keys_with_quotes_are_escaped(browser, base):
    browser._page.set_content("<form><label>Odd<input name='say \"hi\" \\ ok'></label></form>")
    snapshot = browser.snapshot()
    assert snapshot.fields[0].key == 'name:say "hi" \\ ok'
    assert browser.fill(snapshot.fields[0], "x").ok


def test_b4_unknown_input_types_with_a_label_are_unknown(browser, base):
    browser._page.set_content(
        "<form><label for=t>Start time</label><input id=t type=time>"
        "<input type=search id=s><label for=q>Find</label><input type=search id=q></form>"
    )
    kinds = {f.key: f.kind for f in browser.snapshot().fields}
    assert kinds == {"id:t": "unknown", "id:q": "text"}  # unlabelled search box is skipped


def test_b4_hidden_and_aria_hidden_controls_are_skipped_but_not_files(browser, base):
    browser._page.set_content(
        "<form><label for=a>A</label><input id=a>"
        "<input type=hidden name=h><input id=b style='display:none'>"
        "<input id=c aria-hidden=true><input id=d style='width:0;height:0;padding:0;border:0'>"
        "<textarea name='g-recaptcha-response'></textarea>"
        "<label for=f>File</label><input id=f type=file style='display:none'></form>"
    )
    assert [f.key for f in browser.snapshot().fields] == ["id:a", "id:f"]


# ---- B5: upload -------------------------------------------------------------------------------


def test_b5_upload_sets_the_file_name_on_a_hidden_input(browser, base, tmp_path):
    resume = tmp_path / "ada-resume.pdf"
    resume.write_bytes(b"%PDF-1.4 practice")
    snapshot = snap(browser, base, "greenhouse_like.html")
    out = browser.upload(field(snapshot, "id:resume"), resume)
    assert out.ok, out
    assert out.actual == "ada-resume.pdf"
    assert browser._page.evaluate("document.getElementById('resume').files[0].name") == out.actual


def test_b5_upload_on_lever_and_ashby_and_failure_cases(browser, base, tmp_path):
    resume = tmp_path / "cv.txt"
    resume.write_text("hello")
    for page, key in (
        ("lever_like.html", "id:resume-upload-input"),
        ("ashby_like.html", "id:_systemfield_resume"),
    ):
        snapshot = snap(browser, base, page)
        assert browser.upload(field(snapshot, key), resume).ok, page
    snapshot = snap(browser, base, "greenhouse_like.html")
    missing = browser.upload(field(snapshot, "id:resume"), tmp_path / "nope.pdf")
    assert missing.ok is False and missing.reason
    wrong_kind = browser.upload(field(snapshot, "id:first_name"), resume)
    assert wrong_kind.ok is False and "not a file field" in wrong_kind.reason
    assert browser.fill(field(snapshot, "id:resume"), "x").ok is False


# ---- B6: navigation guard -----------------------------------------------------------------


def test_b6_open_of_a_blocked_url_raises_before_any_navigation(browser, base, guard):
    load(browser, base, "plain.html")
    guard.asked.clear()
    with pytest.raises(BlockedURL):
        browser.open("https://example.com/")
    assert browser._page.url == f"{base}/plain.html"
    assert guard.asked == ["https://example.com/"]  # open() asked once itself; nothing was loaded


def test_b6_clicking_a_link_to_another_host_is_aborted(browser, base, guard):
    form = f"{base}/greenhouse_like.html"
    load(browser, base, "greenhouse_like.html")
    guard.asked.clear()
    browser._page.click("#away")
    browser._page.wait_for_timeout(500)
    assert browser._page.url == form
    assert "https://example.org/elsewhere" in guard.asked  # the route saw it and refused it
    # The page is still the form and still usable.
    assert browser.snapshot().fields


def test_b6_link_to_a_host_that_would_load_is_still_aborted(browser, base, guard):
    # "localhost" resolves in the offline Chrome and the server answers, so only the route
    # can be what stops this navigation.
    port = base.rsplit(":", 1)[1]
    browser._page.set_content(f'<a id=x href="http://localhost:{port}/thanks.html">go</a>')
    browser._page.click("#x")
    browser._page.wait_for_timeout(500)
    assert "Thank you" not in browser._page.content()
    assert "localhost" not in browser._page.url


def test_b6_redirect_to_another_host_is_aborted(browser, base):
    browser.open(f"{base}/plain.html")
    with pytest.raises(BlockedURL):
        browser.open(f"{base}/redirect-off")
    assert browser._page.url == "about:blank"
    assert "Thank you" not in browser._page.content()
    assert "localhost" not in browser._page.url


def test_b6_subresources_and_same_origin_navigation_still_load(browser, base):
    snapshot = snap(browser, base, "greenhouse_like.html")
    assert snapshot.fields
    browser.open(f"{base}/thanks.html")  # allowed navigation works
    assert "Thank you" in browser._page.inner_text("body")


# ---- B7: waiting for the person to press Submit --------------------------------------------


def _click_later(browser: Browser, selector: str, ms: int = 300) -> None:
    browser._page.evaluate(
        "([sel, ms]) => setTimeout(() => document.querySelector(sel).click(), ms)",
        [selector, ms],
    )


def test_b7_returns_true_when_the_person_submits_a_form(browser, base):
    snap(browser, base, "greenhouse_like.html")
    _click_later(browser, "button[type=submit]")
    assert browser.wait_for_user_submit(10) is True


def test_b7_returns_true_for_the_submit_button_of_a_page_without_a_form(browser, base):
    snap(browser, base, "ashby_like.html")  # Ashby has no <form>: only the click listener sees it
    _click_later(browser, "#submit")
    assert browser.wait_for_user_submit(10) is True


def test_b7_times_out_with_false_and_can_be_called_again(browser, base):
    snap(browser, base, "greenhouse_like.html")
    assert browser.wait_for_user_submit(0.5) is False
    assert browser.wait_for_user_submit(0.3) is False  # no double registration error
    _click_later(browser, "button[type=submit]")
    assert browser.wait_for_user_submit(10) is True  # the earlier True/False does not linger
    assert browser.wait_for_user_submit(0.3) is False


def test_b7_other_clicks_do_not_count(browser, base):
    snap(browser, base, "greenhouse_like.html")
    _click_later(browser, "#away", 100)  # blocked navigation, not a submit
    _click_later(browser, "button[type=button]", 100)
    assert browser.wait_for_user_submit(1) is False


def test_b7_a_closed_window_returns_false_without_raising(shared, guard, base, tmp_path):
    shared.close()
    with Browser(
        tmp_path / "p", headless=True, nav_guard=guard, extra_args=CHROME_OFFLINE_ARGS
    ) as b:
        b.open(f"{base}/greenhouse_like.html")
        b._page.close()
        assert b.wait_for_user_submit(5) is False
    # leaving the with-block after the window is gone raised nothing


# ---- B8: verify ------------------------------------------------------------------------------


def test_b8_thanks_page_is_submitted(browser, base):
    browser.open(f"{base}/thanks.html")
    verdict, excerpt = browser.verify()
    assert verdict == "submitted"
    assert "Thank you for applying" in excerpt


def test_b8_text_alone_can_say_submitted(browser, base):
    browser._page.set_content("<h1>All done</h1><p>Your application has been received.</p>")
    assert browser.verify()[0] == "submitted"


def test_b8_a_form_with_invalid_fields_is_rejected(browser, base):
    browser.open(f"{base}/invalid.html")
    verdict, excerpt = browser.verify()
    assert verdict == "rejected"
    assert "required" in excerpt


def test_b8_a_failed_real_submit_is_rejected(browser, base):
    snap(browser, base, "greenhouse_like_nocaptcha.html")
    browser._page.click("button[type=submit]")  # test-side click on a local practice form
    assert browser.verify()[0] == "rejected"


def test_b8_aria_invalid_alone_is_enough_when_a_form_is_shown(browser, base):
    browser._page.set_content("<form><input aria-invalid=true><button>Submit</button></form>")
    assert browser.verify()[0] == "rejected"


def test_b8_a_plain_page_is_unknown(browser, base):
    browser.open(f"{base}/plain.html")
    verdict, excerpt = browser.verify()
    assert verdict == "unknown"
    assert "Nothing to see here" in excerpt


def test_b8_required_text_without_a_form_is_not_a_rejection(browser, base):
    browser._page.set_content("<p role=alert>This is required reading</p>")
    assert browser.verify()[0] == "unknown"


# ---- B9: no public way to submit -----------------------------------------------------------


def test_b9_there_is_no_public_method_that_clicks_submit():
    public = {
        name
        for name, member in inspect.getmembers(Browser)
        if not name.startswith("_") and callable(member)
    }
    assert public == {
        "open",
        "snapshot",
        "fill",
        "upload",
        "wait_for_user_submit",
        "verify",
        "save_evidence",
        "render_pdf",  # prints text we built to a PDF (spec 16); it never touches a form
    }
    assert callable(Browser._click_submit)
    for name in public:
        source = inspect.getsource(getattr(Browser, name))
        assert "_click_submit" not in source, name
        assert "submit" not in name.replace("wait_for_user_submit", "")
    assert not any(not n.startswith("_") for n in vars(Browser) if not callable(vars(Browser)[n]))


def test_b9_the_private_click_works_on_the_practice_form_it_identified(browser, base):
    snapshot = snap(browser, base, "greenhouse_like_nocaptcha.html")
    assert snapshot.submit_found
    for f, value in [
        ("id:first_name", "Ada"),
        ("id:last_name", "Lovelace"),
        ("id:email", "ada@example.com"),
        ("id:phone", "555 0100"),
        ("id:question_101", "No"),
        ("id:question_102", "Because."),
        ("name:question_104", "Yes"),
    ]:
        assert browser.fill(field(snapshot, f), value).ok, f
    pdf = Path(__file__).parent / "forms" / "plain.html"  # any real file will do
    assert browser.upload(field(snapshot, "id:resume"), pdf).ok
    browser._click_submit()
    assert browser.verify()[0] == "submitted"


# ---- lifecycle, evidence, profile ---------------------------------------------------------


def test_b10_save_evidence_writes_private_png_and_txt(browser, base, tmp_path):
    browser.open(f"{base}/thanks.html")
    png = browser.save_evidence(tmp_path / "evidence" / "job-7.1")
    assert png == str(tmp_path / "evidence" / "job-7.1.png")
    txt = Path(f"{tmp_path}/evidence/job-7.1.txt")
    assert Path(png).read_bytes().startswith(b"\x89PNG")
    assert "Thank you for applying" in txt.read_text()
    for path in (Path(png), txt):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_b10_evidence_text_is_capped_at_20000_chars(browser, base, tmp_path):
    browser._page.set_content("<p>" + "x" * 30_000 + "</p>")
    browser.save_evidence(tmp_path / "big")
    assert len((tmp_path / "big.txt").read_text()) == 20_000


def test_b10_profile_dir_is_created_private(shared, tmp_path):
    profile = tmp_path / "deep" / "profile"
    if not CHROME_APP.exists():
        pytest.skip("Google Chrome is not installed")
    shared.close()
    with Browser(profile, headless=True, extra_args=CHROME_OFFLINE_ARGS):
        assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700


def test_b10_using_the_browser_outside_a_with_block_fails_loudly(tmp_path):
    b = Browser(tmp_path / "p")
    with pytest.raises(BrowserError):
        b.snapshot()


def test_b10_default_guard_refuses_the_practice_server(tmp_path, base):
    b = Browser(tmp_path / "p")  # default guard = the real allowlist
    with pytest.raises(BlockedURL):
        b.open(f"{base}/greenhouse_like.html")


# ---------------------------------------------------------------- M6: the tailored resume PDF


def test_m6_render_pdf_makes_a_readable_pdf_with_only_the_chosen_text(
    browser: Browser, tmp_path: Path
) -> None:
    from pypdf import PdfReader  # noqa: PLC0415 (only this test reads PDFs)
    from test_master import MASTER, variant  # noqa: PLC0415

    from jobhunt import master  # noqa: PLC0415

    clean, _review = master.parse_variant(variant(), MASTER)
    html = master.render_html(MASTER, clean)
    dest = tmp_path / "Ada_Example_Resume.pdf"
    browser.render_pdf(html, dest)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    text = "\n".join(page.extract_text() for page in PdfReader(dest).pages)
    assert "Ada Example" in text
    assert "Reduced report time by 30% by adding PostgreSQL indexes." in text
    assert "Built an invoice API in FastAPI used by 40 clients." in text
    assert "Backend Developer, Acme Corp" in text
    assert "Cut report time" not in text  # the original of a reworded line
    assert "Budget Tracker" not in text  # an omitted entry


def test_b10_random_group_names_give_the_same_keys_and_hash_on_every_load(browser, base):
    first = snap(browser, base, "ashby_random_names.html")
    second = snap(browser, base, "ashby_random_names.html")
    third = snap(browser, base, "ashby_random_names.html")
    groups = [f for f in first.fields if f.kind == "radio"]
    assert [f.key for f in groups] == [
        "label:Which describes your U.S. person status?",
        "label:Have you worked at PwC?",
    ]
    assert [f.key for f in first.fields] == [f.key for f in second.fields]
    assert first.form_hash == second.form_hash == third.form_hash


def test_b10_a_group_found_by_label_key_can_still_be_filled(browser, base):
    snapshot = snap(browser, base, "ashby_random_names.html")
    group = next(f for f in snapshot.fields if f.key.endswith("PwC?"))
    outcome = browser.fill(group, "No")
    assert outcome.ok, outcome.reason


def test_b11_react_select_like_dropdown_fills_and_reads_back(browser, base):
    # Typing "Bachelor's" (straight apostrophe) would empty this widget's own filtered list, and
    # the chosen value is shown in a sibling of the input's wrapper, not beside the input.
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.kind == "combobox")
    outcome = browser.fill(field, "Bachelor's degree")
    assert outcome.ok, outcome.reason
    assert outcome.actual == "Bachelor’s Degree or Equivalent"


def test_b11_a_value_that_no_option_matches_still_fails(browser, base):
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.kind == "combobox")
    outcome = browser.fill(field, "Wizard school")
    assert not outcome.ok
    assert "no option" in outcome.reason


def test_b11_upload_is_confirmed_when_the_page_replaces_the_file_input(browser, base):
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.kind == "file")
    pdf = Path(__file__).parent / "fixtures" / "resume.pdf"
    outcome = browser.upload(field, pdf)
    assert outcome.ok, outcome.reason
    assert outcome.actual == "resume.pdf"


def test_b12_a_search_box_is_retried_with_shorter_queries(browser, base):
    # The saved value carries ", USA", which this search does not know; "Springfield, IL" works.
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.label.startswith("City"))
    outcome = browser.fill(field, "Springfield, IL, USA")
    assert outcome.ok, outcome.reason
    assert outcome.actual == "Springfield, Illinois, United States"


def test_b12_a_place_the_search_never_finds_still_fails(browser, base):
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.label.startswith("City"))
    outcome = browser.fill(field, "Atlantis, ZZ, USA")
    assert not outcome.ok


def test_b13_a_dropdown_with_no_matching_option_is_closed_again(browser, base):
    # A menu left open covers the next field on a real form, and its click then times out.
    snapshot = snap(browser, base, "react_select_like.html")
    field = next(f for f in snapshot.fields if f.kind == "combobox")
    assert not browser.fill(field, "Wizard school").ok
    assert browser._page.locator("[role=option]:visible").count() == 0


def test_b14_yes_no_buttons_are_read_as_a_question_and_never_submit_the_form(browser, base):
    snapshot = snap(browser, base, "ashby_yesno.html")
    field = next(f for f in snapshot.fields if f.kind == "radio")
    assert (field.kind, field.required, field.options) == ("radio", True, ("Yes", "No"))
    for answer in ("no", "Yes"):
        outcome = browser.fill(field, answer)
        assert outcome.ok, outcome.reason
        assert outcome.actual.lower() == answer.lower()
    assert browser._page.evaluate("window.submitted === true") is False


def test_b15_a_search_box_titled_like_ashby_takes_a_choice_that_lands_in_the_input(browser, base):
    snapshot = snap(browser, base, "ashby_yesno.html")
    field = next(f for f in snapshot.fields if f.kind == "combobox")
    assert field.label == "Location"
    outcome = browser.fill(field, "Springfield")
    assert outcome.ok, outcome.reason
    assert outcome.actual == "Springfield, Illinois"


def test_b16_verify_waits_for_a_site_that_answers_slowly(browser, base):
    # Judging at once would report "unknown" and close the window while the send is in flight.
    snap(browser, base, "slow_submit.html")
    browser._page.click("#go")
    assert browser.verify()[0] == "submitted"


def test_b17_a_spam_refusal_is_rejected(browser, base):
    snap(browser, base, "spam_flag.html")
    browser._page.click("#go")
    assert browser.verify()[0] == "rejected"
