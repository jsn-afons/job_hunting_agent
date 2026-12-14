# jobhunt v0.1 build spec

This is the contract. Code is reviewed against it. If something here is wrong or unclear,
**stop and report it**; do not quietly do something else.

Scope of v0.1: find jobs on trusted boards, store them, track each application's state,
and collect missing answers from the user. **No browser and no form filling yet**, so
nothing in v0.1 can send an application.

## 0. House rules (every module)

1. Python 3.12, type hints on every function, `from __future__ import annotations`.
2. Only these dependencies: stdlib, `httpx`, `pyyaml`. Ask before adding anything.
3. No `print` in library code. Only `cli.py` prints. Use `logging.getLogger(__name__)`.
4. Every URL we contact or store goes through `jobhunt.hosts.check_url`. Never
   re-implement host checking.
5. SQL: always `?` placeholders. Never build SQL with f-strings or `+` from values.
6. No telemetry, analytics, update checks or "phone home" of any kind.
7. Time is injected (`now: Callable[[], datetime]`), never read directly inside logic,
   so tests are deterministic. Store times as ISO 8601 UTC strings ending in `Z`.
8. Tests: pytest, no real network (the autouse fixture in `tests/conftest.py` makes
   sockets fail), `tmp_path` for files, fake HTTP with `httpx.MockTransport`.
   Each test name starts with its spec ID, e.g. `test_n3_redirect_to_blocked_host`.
9. Done means: `uv run pytest`, `uv run ruff check .` and `uv run ruff format --check .`
   all pass, with no `# noqa` you can't justify in one line.
10. Fail loudly with a clear message. Never swallow an exception with a bare `except`.

Files owned by the lead (do not edit): `models.py`, `hosts.py`, `__init__.py`,
`tests/conftest.py`, `tests/test_hosts.py`, this spec, `pyproject.toml`.

---

## 1. `net.py`: the only HTTP client

```python
class FetchError(Exception):          # .url, .status (int | None)
class NotFound(FetchError):           # HTTP 404
class SafeClient:
    def __init__(self, allowed: frozenset[str] = READ_HOSTS, *,
                 transport: httpx.BaseTransport | None = None,
                 timeout: float = 20.0, max_redirects: int = 5,
                 max_bytes: int = 30_000_000,
                 sleep: Callable[[float], None] = time.sleep) -> None
    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any
    def close(self) -> None
    # also usable as a context manager
```

Behaviour:
- Build `httpx.Client(follow_redirects=False, trust_env=False, transport=transport, timeout=timeout, headers={"User-Agent": jobhunt.USER_AGENT, "Accept": "application/json"})`.
  - `trust_env=False` so proxy environment variables can't reroute us.
  - The User-Agent says honestly what we are. No browser disguise.
- Check the URL with `check_url(url, allowed)` **before** any request, including the
  final URL after `params` are added.
- Redirects are followed by our code, one hop at a time. Resolve `Location` against
  the current URL (`urljoin`), check it with `check_url`, then request it. More than
  `max_redirects` hops raises `FetchError`. A blocked hop raises `BlockedURL` and
  **no request is made to that host**.
- 404 raises `NotFound`. Other 4xx raises `FetchError`.
- 429 and 503: retry once. Wait `Retry-After` seconds if it is a number, else 5,
  capped at 30. Use the injected `sleep`. A second failure raises `FetchError`.
- Other 5xx and transport errors (`httpx.TransportError`) raise `FetchError`.
- If `Content-Length` > `max_bytes`, or the body turns out bigger, raise `FetchError`
  (stream the body; don't trust the header alone).
- Body that is not valid JSON raises `FetchError` (with the URL, not the body).

Must avoid: following redirects automatically; reading env proxies; logging response
bodies; retry loops without a limit.

### Tests (tests/test_net.py)
- N1 `get_json` returns parsed JSON and sends our User-Agent.
- N2 A blocked URL raises `BlockedURL` and the transport receives **zero** requests.
- N3 Redirect to an allowed host is followed; redirect to a blocked host raises
  `BlockedURL`, and the transport never sees a request to the blocked host.
- N4 Relative `Location` (e.g. `/v0/postings/x`) resolves against the current host.
- N5 Redirect to `http://` of the same host is blocked.
- N6 Six redirects in a row raise `FetchError` (limit 5).
- N7 404 raises `NotFound`; 400 raises `FetchError` with `.status == 400`.
- N8 429 then 200: returns data, `sleep` called once with the `Retry-After` value.
  429 twice raises `FetchError`. `Retry-After: 999` is capped at 30.
- N9 500 raises `FetchError`; a transport error raises `FetchError`.
- N10 Body over `max_bytes` raises `FetchError`, both with and without Content-Length.
- N11 Invalid JSON raises `FetchError`.
- N12 `trust_env` is False: with `HTTPS_PROXY` set in the environment (monkeypatch),
  the request still goes straight to the transport.

---

## 2. `urlkey.py`: one key per posting URL

```python
def url_key(url: str) -> str
```
Used for de-duplication: two URLs that point at the same posting get the same key.
- Lowercase scheme and host; drop a leading `www.`.
- Drop the fragment.
- For hosts in `APPLY_HOSTS`: drop the whole query string (the path identifies the job).
  For other hosts: drop tracking params only (`utm_*`, `gclid`, `fbclid`, `ref`,
  `source`, `src`, `gh_src`, `lever-source`, `lever-origin`), keep the rest sorted.
- Strip trailing `/`, then one trailing `/apply` or `/application`.
- Percent-decoding: leave the path as given (don't decode).
- Result is `host + path [+ "?" + query]`, no scheme (so http/https copies match).

### Tests (tests/test_urlkey.py)
- U1 Lever `hostedUrl` and `applyUrl` of the same job give the same key.
- U2 Ashby `jobUrl` and `applyUrl` (`/application`) give the same key.
- U3 `https://WWW.Example.com/a/?utm_source=x&id=7#top` -> `example.com/a?id=7`.
- U4 Query is dropped for apply hosts: `...greenhouse.io/x/jobs/1?gh_src=abc` == without.
- U5 Different job ids give different keys.
- U6 A path that merely contains "apply" in the middle (`/apply-now/5`) is not cut.

---

## 3. `store.py`: SQLite and the state machine

```python
class IllegalTransition(Exception)
class SensitiveAnswer(ValueError)
class UnknownJob(KeyError)

@dataclass(frozen=True)
class UpsertResult: new: int; updated: int; duplicates: int

class Store:
    def __init__(self, path: str | Path, *, now: Callable[[], datetime] = utcnow) -> None
    def close(self) -> None   # and context manager
    # jobs
    def upsert_jobs(self, jobs: Iterable[Job]) -> UpsertResult
    def close_missing(self, source: str, company: str, seen_external_ids: set[str]) -> int
    def list_jobs(self, *, state: str | None = None, company: str | None = None,
                  limit: int = 50) -> list[dict[str, Any]]
    def get_job(self, job_id: int) -> dict[str, Any]          # raises UnknownJob
    def count_open(self, source: str, company: str) -> int
    # states
    def state(self, job_id: int) -> str
    def transition(self, job_id: int, to_state: str, note: str = "") -> None
    def history(self, job_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]
    # answers
    def set_answer(self, key: str, value: str, *, scope: str = "global", scope_id: str = "") -> None
    def get_answer(self, key: str, *, company: str | None = None, job_id: int | None = None) -> str | None
    def list_answers(self) -> list[dict[str, Any]]
    # pending questions
    def add_pending_question(self, job_id: int, field_label: str, question: str) -> int
    def pending_questions(self) -> list[dict[str, Any]]
    def answer_question(self, question_id: int, key: str, value: str, *, scope: str = "global") -> None
```

`utcnow()` lives in store.py: `datetime.now(UTC)`.

### Schema
```sql
meta(key TEXT PRIMARY KEY, value TEXT)                     -- schema_version = 1
jobs(id INTEGER PRIMARY KEY, source, company, external_id, title, location, url,
     url_key UNIQUE, apply_url, posted_at, description, remote INTEGER NULL,
     first_seen, last_seen, UNIQUE(source, external_id))
applications(job_id INTEGER PRIMARY KEY REFERENCES jobs(id), state, updated_at)
history(id INTEGER PRIMARY KEY, job_id REFERENCES jobs(id), from_state NULL, to_state, at, note)
answers(key, scope, scope_id, value, updated_at, PRIMARY KEY(key, scope, scope_id))
pending_questions(id INTEGER PRIMARY KEY, job_id REFERENCES jobs(id), field_label, question,
     created_at, answered_at NULL, answer_key NULL, UNIQUE(job_id, field_label))
```
- `PRAGMA foreign_keys = ON`. For file databases: `journal_mode = WAL`, and create the file
  (and its parent folder) with permissions `0600` / `0700`: it holds personal data.
- Opening an existing database with an unknown `schema_version` raises an error. Don't
  silently migrate.

### Jobs
- `upsert_jobs`: match an existing row by `(source, external_id)` first, then by `url_key`.
  - Match: update title, location, urls, description, remote, posted_at, `last_seen`. Count `updated`.
  - Matched only by `url_key` (a different id pointing at the same posting): count
    `duplicates`, don't insert.
  - No match: insert, create `applications` row in `found`, write a history row
    `(from_state NULL -> found)`. Count `new`.
  - The same job twice in one batch counts once.
  - Every job's `url` and `apply_url` must pass `check_url(..., APPLY_HOSTS)`; if not,
    raise `BlockedURL` before writing anything (whole batch is one transaction).
- `close_missing`: jobs of that source+company whose id is **not** in `seen_external_ids`
  and whose state is one of `found, scored, picked, preparing, needs_info, needs_human,
  ready` move to `closed` with note `"no longer on the board"`. Returns how many.
  Jobs in `sending, submitted, rejected, unknown` are never touched.
- `count_open`: jobs of that source+company not in `closed`.
- `list_jobs` returns dicts with all job columns plus `state`, newest `first_seen` first.

### State machine
```
found       -> scored, picked, closed
scored      -> scored, picked, closed
picked      -> preparing, closed
preparing   -> needs_info, needs_human, ready, closed
needs_info  -> preparing, closed
needs_human -> preparing, closed
ready       -> sending, preparing, closed
sending     -> submitted, rejected, unknown
unknown     -> submitted, rejected            (the user checked by hand)
rejected    -> preparing                     (v0.3, lead: only via the user's `job retry`)
submitted, closed: final, nothing leaves them
```
- `transition` runs in one transaction (`BEGIN IMMEDIATE`): read current state, check
  the table, update, write history. Anything else raises `IllegalTransition` with the
  from/to states in the message, and changes nothing.
- An unknown state name raises `IllegalTransition`.
- `found -> picked` is allowed so the user can pick without AI scoring.

### Answers
- Scopes: `global` (scope_id `""`), `company` (scope_id = company name), `job`
  (scope_id = str(job id)). Any other scope raises `ValueError`.
- `get_answer` resolution order: job, then company, then global. `None` if none.
- Keys are normalised: stripped, lowercased, inner whitespace to `_`. Empty key raises.
- **Never store sensitive numbers or secrets.** (Revised by lead after review: block the
  numbers, not facts about them. "Do you have a driver's license? yes" must be storable.)
  `set_answer` raises `SensitiveAnswer` when any of these hold:
  - **Secret key, any value:** the key has a whole `_`-separated word in
    `{password, passcode, passwd, pin, cvv, cvc}`.
  - **ID key with a number-like value:** the key contains (substring) one of `ssn`,
    `social_security`, `passport`, `bank`, `routing`, `account_number`, `iban`, `driver`,
    `national_id`, `tax_id`, `credit_card`, `card_number`, **and** the value contains 4 or more
    digits in total.
  - **Value shape, any key:** the whole value (spaces trimmed) is a US SSN (`\d{3}-?\d{2}-?\d{4}`)
    or a card number (13-19 digits after removing spaces and dashes).
  The error message names the key, never the value, and tells the user to type that field
  themselves at apply time.

### Pending questions
- `add_pending_question` is idempotent per `(job_id, field_label)`: returns the existing id.
- `pending_questions` returns unanswered ones, oldest first, each with job title and company.
- `answer_question`: saves the answer via `set_answer` (same sensitive check; scope
  `company` uses the job's company, `job` uses the job id), marks the question answered
  with `answer_key`, all in one transaction. Then, if that job has no unanswered questions
  left and is in `needs_info`, transition it to `preparing`.
  Answering an already-answered question raises `ValueError`.

Must avoid: string-built SQL; a transition that writes state without history;
storing anything when a batch fails halfway.

### Tests (tests/test_store.py)
- S1 New jobs insert as `found` with one history row each; `UpsertResult(new=2, ...)`.
- S2 Upserting the same jobs again: `updated=2, new=0`; title change is saved; `first_seen` unchanged, `last_seen` moves.
- S3 Same posting under a different external_id (same url_key) counts as duplicate.
- S4 The same job twice in one batch is stored once.
- S5 A job whose url is off the allowlist: `BlockedURL`, and **nothing** from the batch is stored.
- S6 Every allowed transition in the table succeeds (parametrize over the whole table).
- S7 Every disallowed pair fails with `IllegalTransition` and leaves state and history unchanged
  (parametrize over all state pairs not in the table).
- S8 Nothing can reach `sending` except from `ready`; `sending` can never go back to `ready`.
- S9 `close_missing` closes only unseen jobs in open states; a `submitted` and a `sending`
  job that are missing are left alone.
- S10 Answers: job beats company beats global; key normalisation (`" Notice  Period "` == `notice_period`).
- S11 Refused: `password=anything`, `atm_pin=yes`, `ssn=123456789`, `bank_account=00123456`,
  `passport_number=X1234567`, `notes=123-45-6789`, `notes=4111 1111 1111 1111`.
  Accepted: `has_drivers_license=yes`, `valid_passport=yes`, `filed_bankruptcy=no`,
  `shipping_address=12 Main St`, `opinion_on_remote=positive`, `phone=617-555-0123`,
  `salary_expectation=120000`.
- S12 Pending: add twice gives the same id; answering saves the answer, marks it answered;
  last answer moves a `needs_info` job to `preparing`; with two questions, answering one leaves it in `needs_info`.
- S13 Answering an answered question raises; answering with a sensitive value raises and leaves the question pending.
- S14 File database is created with mode 0600 and folder 0700; reopening works; a wrong
  schema_version raises.
- S15 Injected clock: history `at` values come from the injected `now`.

---

## 4. `companies.py`: the trusted employer list

```python
class CompaniesError(ValueError)
def load_companies(path: str | Path) -> list[Company]
```
File format (`companies.yaml`):
```yaml
companies:
  - name: Anthropic
    platform: greenhouse
    board: anthropic
    careers_page: https://www.anthropic.com/careers
  - name: Example EU
    platform: lever
    board: example
    region: eu          # optional, lever only
    careers_page: https://example.com/jobs
```
- `yaml.safe_load` only.
- Required: `name`, `platform`, `board`, `careers_page`. Unknown keys raise (catches typos).
- `platform` in `models.PLATFORMS`. `region` in `global`/`eu`, and `eu` only for lever.
- `board` must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$` (it goes into a URL path; this
  stops `../` and `?` injection).
- `careers_page` must be `https://` (any host; it's the employer's own site, for the user to check).
- No duplicate `(platform, board)` and no duplicate `name`.
- Errors name the entry number and field: `"companies.yaml entry 3 (Acme): board 'a/b' is not a valid board name"`.

### Tests (tests/test_companies.py)
- C1 Valid file loads into `Company` objects in order.
- C2 Each rule above has a failing example with a clear message (parametrize).
- C3 Empty file / missing `companies` key / `companies` not a list raise `CompaniesError`.
- C4 A YAML tag like `!!python/object` is refused (safe_load).

---

## 5. `sources/`: one adapter per platform

Each of `sources/greenhouse.py`, `sources/lever.py`, `sources/ashby.py` exposes:
```python
PLATFORM: Platform
def board_url(company: Company) -> str            # must pass check_url(..., READ_HOSTS)
def parse(company: Company, payload: Any) -> list[Job]
def fetch(company: Company, client: JsonGetter) -> list[Job]   # parse(company, client.get_json(board_url(company)))
```
`sources/__init__.py` exposes `ADAPTERS: dict[Platform, module]` and a `JsonGetter`
Protocol with `get_json(url: str, params: dict[str, str] | None = None) -> Any`, so
sources don't import `net.py` (tests pass a fake getter).
`sources/_text.py` holds shared helpers: `html_to_text(s)` (stdlib `html.parser`; drop
`script`/`style`; block tags become line breaks; collapse blank lines), `clean(s)`
(strip, collapse inner whitespace, `None` -> `""`), `to_utc_iso(value)`.

Real response shapes (checked against the live APIs on 2026-11-26; fixtures in
`tests/fixtures/` are trimmed real responses):

| | Greenhouse | Lever | Ashby |
|---|---|---|---|
| board_url | `https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true` | `https://api.lever.co/v0/postings/{board}?mode=json` (eu: `api.eu.lever.co`) | `https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true` |
| top level | `{"jobs": [...], "meta": {...}}` | a JSON **list** | `{"jobs": [...], "apiVersion": ...}` |
| id | `id` (**int**) -> str | `id` (uuid) | `id` (uuid) |
| title | `title` | `text` | `title` (can have leading spaces) |
| location | `location.name` | `categories.location` | `location` |
| url | `absolute_url` | `hostedUrl` | `jobUrl` |
| apply_url | same as url | `applyUrl` | `applyUrl` |
| posted_at | `first_published`, else `updated_at` (ISO with offset) | `createdAt` (epoch **ms**, int) | `publishedAt` (ISO) |
| description | `content`: **HTML-escaped** HTML: `html.unescape` then `html_to_text` | `descriptionPlain` | `descriptionPlain` |
| remote | `True` if "remote" in location (case-insensitive), else `None` | `workplaceType == "remote"` -> True, other known value -> False, missing -> None | `isRemote` (bool) |
| skip | | | `isListed is False` |

Rules for all adapters:
- If `url`/`apply_url` from the API is not on `APPLY_HOSTS` (e.g. an employer that points
  Greenhouse at its own site), build the canonical one instead:
  Greenhouse `https://job-boards.greenhouse.io/{board}/jobs/{id}`;
  Lever `https://jobs.lever.co/{board}/{id}` (+ `/apply` for apply_url; eu host `jobs.eu.lever.co`);
  Ashby `https://jobs.ashbyhq.com/{board}/{id}` (+ `/application`).
  Never store the off-list URL.
- `company` on the Job is `Company.name` from our file, not the API's company field.
- An entry missing `id` or `title`, or of the wrong type, is skipped with a `logger.warning`;
  the others still parse. A payload of the wrong top-level shape raises `ValueError`.
- `to_utc_iso` outputs `YYYY-MM-DDTHH:MM:SSZ` (drop fractions); bad dates -> `None`.

### Tests (tests/test_sources.py)
- G1/L1/A1 Fixture parses to 3 jobs with correct id (str), title, location, urls, posted_at in UTC, remote.
- G2 Greenhouse `content` HTML becomes readable text: no `<` or `&lt;` left; `&amp;` -> `&`.
- G3 Greenhouse job whose `absolute_url` is `https://www.example.com/careers?gh_jid=1` gets
  the canonical `job-boards.greenhouse.io` URL.
- L2 Lever `createdAt` ms epoch converts correctly (pick a known value and assert the string).
- L3 EU company uses `api.eu.lever.co` and `jobs.eu.lever.co`.
- A2 Ashby title is stripped; `isListed: false` entries are skipped.
- X1 For every adapter: `board_url` passes `check_url(READ_HOSTS)`; every parsed job's urls pass
  `check_url(APPLY_HOSTS)`.
- X2 For every adapter: one malformed entry (no id) is skipped, others parse, a warning is logged (`caplog`).
- X3 For every adapter: wrong top-level shape raises `ValueError`.
- X4 `fetch` calls the getter with exactly `board_url(company)` (fake getter records calls).
- X5 `to_utc_iso`: `"2026-10-19T11:17:24-04:00"` -> `"2026-10-19T15:17:24Z"`; `"2026-04-07T17:12:35.753+00:00"` -> `"2026-04-07T17:12:35Z"`; garbage -> None.

---

## 6. `sync.py`: pull every trusted board into the store

```python
@dataclass
class CompanyResult:
    company: str; platform: str; ok: bool
    fetched: int = 0; new: int = 0; updated: int = 0; duplicates: int = 0; closed: int = 0
    error: str | None = None; warning: str | None = None

@dataclass
class SyncReport:
    results: list[CompanyResult]
    # properties: failed (list of results with ok False), any_failed, all_failed

def sync(companies: list[Company], store: Store, client: JsonGetter, *,
         adapters: Mapping[str, Any] = ADAPTERS,
         pause: Callable[[float], None] = time.sleep, pause_seconds: float = 0.5) -> SyncReport
```
For each company, in file order:
1. `jobs = adapters[company.platform].fetch(company, client)`.
2. Catch **only** `FetchError`, `BlockedURL`, `ValueError` for that company: record `ok=False`
   and a one-line `error`, **close nothing**, move on to the next company.
   `NotFound` gets the message: `board '<board>' not found on <platform>: check companies.yaml`.
   Any other exception is a bug and must propagate (don't hide bugs).
3. `store.upsert_jobs(jobs)`.
4. Safety net before closing missing jobs. Let `open_before = store.count_open(...)` (read
   **before** the upsert). Skip closing and set `warning` when:
   - `fetched == 0` and `open_before > 0` -> `"board returned 0 jobs; kept <n> open jobs"`, or
   - `open_before >= 10` and `fetched < 0.3 * open_before` -> `"board shrank from <n> to <m>; nothing closed"`.
   Otherwise `closed = store.close_missing(source, company, {j.external_id for j in jobs})`.
5. Call `pause(pause_seconds)` between companies (not after the last one): be polite to the APIs.

### Tests (tests/test_sync.py) (fake getter maps board_url -> fixture or exception)
- Y1 Three companies, fixtures: every result ok, `new == 3` each, store lists 9 jobs.
- Y2 One getter raises `FetchError`: other two succeed; failed result has `error`; that company's
  previously stored jobs are **not** closed.
- Y3 Second sync with one job removed from a fixture: that job becomes `closed`, `closed == 1`.
- Y4 Board returns 0 jobs while jobs are open: nothing closed, warning set.
- Y5 Store has 10 open jobs for a company, board returns 2: nothing closed, warning set.
- Y6 `NotFound`: error text names the board and companies.yaml.
- Y7 `pause` called `len(companies) - 1` times with `pause_seconds`.
- Y8 An adapter that raises `RuntimeError` makes `sync` raise (bug not swallowed).
- Y9 A `BlockedURL` from an adapter is recorded as that company's error; others continue.

---

## 7. `cli.py`: the commands

Entry point `main(argv: list[str] | None = None) -> int` (returns the exit code; the
console script calls `sys.exit(main())`). Uses `argparse` only.

Home folder: `--home PATH` > env `JOBHUNT_HOME` > `~/.jobhunt`. Database `<home>/jobhunt.db`,
companies `<home>/companies.yaml` unless `--companies PATH` is given.
`make_client() -> SafeClient` is a module-level function so tests can monkeypatch it.

Commands (v0.1):
```
jobhunt [--home P] [--json] init
jobhunt companies check [--companies P]
jobhunt search sync [--companies P]
jobhunt search list [--state S] [--company NAME] [--limit N]
jobhunt job show ID
jobhunt job pick ID            # -> picked   (from found or scored)
jobhunt job close ID           # -> closed   (you're not interested)
jobhunt job resolve ID {submitted,rejected}   # only from unknown, after you checked by hand
jobhunt answers set KEY VALUE [--company NAME | --job ID]
jobhunt answers list
jobhunt answers pending
jobhunt answers answer QID KEY VALUE [--scope {global,company,job}]
jobhunt history [ID] [--limit N]
```
- `--json` is a global flag (before the subcommand). With it, stdout gets exactly one JSON
  document; errors go to stderr as `{"error": {"type": "...", "message": "..."}}` and stdout stays empty.
- Without `--json`: short, aligned plain text. No colours, no extra dependencies.
- `init`: creates home (0700) and copies the template `src/jobhunt/templates/companies.yaml`
  (package data, read with `importlib.resources`) to `<home>/companies.yaml` if it doesn't exist.
  Never overwrites. Prints what it did and the next command to run.
- Missing companies file: exit 1 with a message saying to run `jobhunt init`.
- Exit codes: 0 ok; 1 user error (`CompaniesError`, `IllegalTransition`, `SensitiveAnswer`,
  `UnknownJob`, `ValueError` from bad input); 2 sync where some companies failed; 3 sync where all failed.
  Unexpected exceptions are not caught (a traceback is the right outcome for a bug).
- **No command in v0.1 can move a job to `preparing`, `ready` or `sending`.** There is no
  `apply`, `submit` or `send` command. (The browser part comes in v0.2, behind the gate.)
- Messages tell the user what to do next, e.g. `Not allowed: job 12 is submitted (final). Nothing changed.`

### Tests (tests/test_cli.py) (call `main([...])`, use `capsys`, `tmp_path` as home, and
monkeypatch `jobhunt.cli.make_client` to return a fake getter backed by the fixtures)
- K1 `init` creates home with mode 0700 and companies.yaml; a second `init` does not overwrite an edited file.
- K2 `companies check`: valid -> exit 0 and the count; invalid -> exit 1 and the entry message on stderr.
- K3 `--json search sync`: valid JSON with one result per company; one failing company -> exit 2; all failing -> exit 3.
- K4 `--json search list` returns jobs with `state`; `--state found` and `--company` filter; `--limit` works.
- K5 `job pick` moves found -> picked; `job pick` on a submitted job -> exit 1, message, state unchanged.
- K6 `job resolve` accepts only submitted/rejected (argparse choices) and only from `unknown`.
- K7 `answers set ssn 123-45-6789` -> exit 1, message says to type it yourself, nothing stored.
- K8 Pending flow: (set up a job in needs_info with a question through `Store`) `answers pending`
  lists it; `answers answer` stores the answer and the job moves to `preparing`.
- K9 `--json history ID` lists the job's transitions in order.
- K10 The parser has no `apply`/`submit`/`send` command anywhere, and `job` has exactly
  `{show, pick, close, resolve}` (walk the argparse tree; don't hard-code help text).
- K11 With `--json`, an error writes JSON to stderr and nothing to stdout.
- K12 `JOBHUNT_HOME` is respected and `--home` overrides it.
- K13 Missing companies file -> exit 1 mentioning `jobhunt init`.

---
---

# Part 2: v0.2 (profile, ranking, scoring, liveness) and v0.3 (assisted applying)

House rules from section 0 still apply. New allowed dependencies: `pypdf`, `playwright`
(driving the user's installed Google Chrome with `channel="chrome"`: no browser download).

Facts checked on 2026-11-26 against the live sites (these shaped the design):
- Per-job endpoints: Greenhouse `GET /v1/boards/{board}/jobs/{id}` and Lever
  `GET /v0/postings/{board}/{id}` return 200 when open, 404 when closed. Ashby has no
  per-job endpoint: check membership in the board list.
- **All three platforms put a captcha on their application form** (Greenhouse and Ashby:
  invisible reCAPTCHA Enterprise; Lever: hCaptcha). We never evade or solve captchas, so on
  these sites a person clicks Submit (review mode). Auto mode only fires on captcha-free forms.
- Forms use custom dropdowns (`role=combobox`), hidden file inputs behind buttons, hidden
  validation inputs, essay questions, and (Ashby) no `<form>` element at all.

## 8. `store.py` v2

Schema version becomes `"2"`. Add a migration list: `MIGRATIONS = {1: [...statements...]}`
meaning "statements that take version 1 to version 2". Opening a v1 file runs them in one
transaction and sets the version to 2. A version higher than `SCHEMA_VERSION`, or missing,
still raises `SchemaVersionError`. New databases are created directly at v2.

New tables:
```sql
scores(job_id INTEGER PRIMARY KEY REFERENCES jobs(id), score INTEGER NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL)
form_snapshots(id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), snapshot_json TEXT NOT NULL,
               form_hash TEXT NOT NULL, captcha TEXT NOT NULL, at TEXT NOT NULL)
field_mappings(job_id INTEGER PRIMARY KEY REFERENCES jobs(id), mapping_json TEXT NOT NULL, at TEXT NOT NULL)
settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)
send_log(id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), mode TEXT NOT NULL,   -- review|auto
         started_at TEXT NOT NULL, verdict TEXT, finished_at TEXT, evidence TEXT)              -- verdict NULL while sending
```
New columns on `pending_questions` (migration uses `ALTER TABLE ... ADD COLUMN`):
`answer_key_hint TEXT`, `scope_hint TEXT NOT NULL DEFAULT 'global'`, `suggestion TEXT`.

New / changed methods:
```python
def save_scores(self, scores: list[tuple[int, int, str]]) -> int   # (job_id, score 1-5, reason)
    # one transaction; each job must exist and be in found|scored (else IllegalTransition / UnknownJob,
    # nothing saved); upsert the score row; transition found->scored or scored->scored (note "score N").
def get_score(self, job_id: int) -> dict | None                    # {score, reason, at}
def save_snapshot(self, job_id: int, snapshot: FormSnapshot) -> None
def latest_snapshot(self, job_id: int) -> FormSnapshot | None      # rebuilt into dataclasses
def save_mapping(self, job_id: int, mapping: dict[str, Any]) -> None   # JSON, replaces
def get_mapping(self, job_id: int) -> dict[str, Any] | None
def get_setting(self, key: str, default: str | None = None) -> str | None
def set_setting(self, key: str, value: str) -> None
def add_pending_question(self, job_id, field_label, question, *, answer_key_hint=None,
                         scope_hint="global", suggestion=None) -> int     # still idempotent
def answer_question(self, question_id: int, value: str, *, key: str | None = None,
                    scope: str | None = None) -> None
    # key defaults to answer_key_hint (ValueError if neither), scope to scope_hint. Rest as v0.1.
def accept_suggestion(self, question_id: int) -> None   # answer_question with the stored suggestion
                                                       # (ValueError if there is none)
def start_send(self, job_id: int, mode: str) -> int
    # ONE transaction: refuse (IllegalTransition) if the job has ANY send_log row whose verdict is
    # NULL, 'submitted' or 'unknown'; transition ready->sending (note f"{mode} send");
    # insert send_log row; return its id. mode must be review|auto (ValueError).
def finish_send(self, send_id: int, verdict: str, evidence: str | None) -> None
    # ONE transaction: set verdict/finished_at/evidence; transition sending->verdict.
    # Calling it twice raises ValueError.
def sends_since(self, since_iso: str) -> int        # send_log rows started at/after that time
def verified_review_sends(self, platform: str) -> int
    # send_log rows with mode='review' and verdict='submitted' for jobs whose source == platform
def has_send_record(self, job_id: int) -> bool      # any send_log row with verdict NULL/submitted/unknown
```
`job resolve` (unknown -> submitted/rejected) also updates that job's latest send_log verdict.

### Tests (tests/test_store.py, new IDs)
- S16 A v1 database file (create it with the v1 statements in the test) opens, migrates to v2,
  keeps its jobs/answers/history; pending_questions gets the new columns. Version 3 raises.
- S17 save_scores: found->scored with history; rescoring works; an unknown job or a `picked` job
  makes the whole batch fail with nothing saved.
- S18 snapshot and mapping round-trip exactly (FormSnapshot equality).
- S19 start_send only from ready; a second start_send for the same job raises even after the
  job is manually walked back to ready (the send_log record blocks it); finish_send moves state
  and cannot run twice; a rejected verdict does NOT block a later send (it never went through).
- S20 sends_since and verified_review_sends count correctly across platforms and modes.
- S21 answer_question with hints; accept_suggestion; sensitive suggestion refused on accept.

## 9. `profile.py`: the resume and the common questions

```python
class ProfileError(ValueError)
@dataclass(frozen=True)
class ResumeInfo: original: Path; text_path: Path; chars: int
def import_resume(src: Path, home: Path) -> ResumeInfo
def resume_text(home: Path) -> str                 # ProfileError if none imported
def resume_file(home: Path) -> Path                # the original, for upload; ProfileError if none
COMMON_KEYS: tuple[tuple[str, str], ...]          # (key, question) the user should answer up front
```
- Accepts `.pdf` (pypdf), `.docx` (stdlib `zipfile` + `xml.etree`: paragraphs from
  `word/document.xml`, one per line), `.txt`, `.md`. Anything else: ProfileError.
- Max 10 MB. Fewer than 200 non-space characters extracted: ProfileError
  "no text found: is this a scanned image? Export a text PDF or a .docx".
- Writes `<home>/profile/resume<.ext>` (copy of the original) and `<home>/profile/resume.txt`,
  folder 0700, files 0600. Re-import replaces both (remove an old original with another extension).
- `COMMON_KEYS` covers: first_name, last_name, email, phone, location, linkedin_url,
  github_url, website, work_authorization_us, needs_sponsorship, willing_to_relocate,
  notice_period, earliest_start_date, salary_expectation, gender, race_ethnicity,
  veteran_status, disability_status (each with a plain question; the four demographic ones
  say the user may answer "Decline to self-identify").
### Tests (tests/test_profile.py)
- P1 txt, md, docx (build a tiny docx in the test with zipfile), pdf (use the fixture
  `tests/fixtures/resume.pdf`, created by the lead) import; text matches; files 0600, folder 0700.
- P2 short/empty text -> ProfileError mentioning "scanned"; unknown extension; >10 MB.
- P3 re-import with a different extension removes the old original.
- P4 resume_text/resume_file before import raise ProfileError.

## 10. `plan.py` + `rank.py`: the search plan and local ranking

The AI writes the plan; the code validates and ranks. Plan file (JSON):
```json
{"version": 1,
 "nodes": [{"id": "role", "weight": 3, "phrases": ["software engineer", "backend engineer"]},
           {"id": "python", "weight": 2, "phrases": ["python", "django", "fastapi"]}],
 "demote": [{"phrase": "senior staff", "factor": 0.5}],
 "filters": {"locations": ["New York", "Remote"], "exclude_title": ["intern"],
             "max_age_days": 30}}
```
`plan.py`: `class PlanError(ValueError)`, `load_plan(path) -> Plan` and `parse_plan(data) -> Plan`
(frozen dataclasses). Rules: version 1; 1-30 nodes; node id `^[a-z0-9_]{1,40}$`, unique; weight
number 0 < w <= 10; 1-30 phrases per node, each 1-80 chars after strip, lowercased, deduplicated;
demote factor 0 < f < 1; filters all optional; `max_age_days` int 1-365; unknown keys anywhere
raise. Messages name the path (`nodes[2].weight`).

`rank.py`:
```python
@dataclass(frozen=True)
class Ranked: job_id: int; score: float; matched: dict[str, str]   # node id -> best phrase
def rank(jobs: list[dict], plan: Plan, *, now: datetime, top: int = 50) -> list[Ranked]
```
- Input: job dicts from `Store.list_jobs` (only states found/scored are ranked; others ignored).
- Filters first: `locations` keeps a job if any entry is a case-insensitive substring of its
  location, or the entry is "remote" (any case) and `job["remote"]` is True; `exclude_title`
  drops jobs whose title contains any (case-insensitive, word boundary); `max_age_days` uses
  `posted_at`, falling back to `first_seen` when posted_at is missing (never keep undated jobs forever).
- Matching: case-insensitive, word-boundary regex per phrase (`re.escape`, `\b` on both ends).
- `idf(phrase) = ln((N + 1) / (df + 1)) + 1`, N = number of filtered jobs, df = jobs whose
  title+description contains the phrase. Rare phrases count more.
- Node score = weight x max over its phrases of idf x (2 if in title else 1 if in description
  else 0). Only the best phrase per node counts (repeating words doesn't help).
- Job score = sum of node scores x product of demote factors whose phrase appears in the title.
- Sorted by score desc, then job_id asc; zero scores dropped; first `top`.
### Tests (tests/test_plan.py, tests/test_rank.py)
- R1 valid plan loads; each rule has a failing example naming the path (parametrize).
- R2 a rare phrase outranks a common one; title match beats description match.
- R3 best-phrase-per-node: a job mentioning all three phrases of one node scores the same as one
  mentioning only the best of them.
- R4 demote halves the score; exclude_title drops; locations + remote filter; max_age_days with
  posted_at and with the first_seen fallback.
- R5 `matched` explains each node's best phrase; ties sort by job_id; `top` respected.

## 11. `liveness.py`: is the posting still open?

```python
def check(company: Company, external_id: str, client: JsonGetter) -> Liveness
```
- greenhouse: `get_json(https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{id})`;
  lever: `https://{api host}/v0/postings/{board}/{id}`; ashby: fetch the board
  (`sources.ashby.board_url`) and look for the id among listed jobs.
- `NotFound` -> "closed"; success -> "open"; other `FetchError` -> "unknown" (a flaky network
  must never close a job). `BlockedURL` propagates (bug). Board validated like the adapters;
  `external_id` must match `[A-Za-z0-9_-]{1,100}` (ValueError).
- Also in this task, `net.py`: default timeout 30 s, and `httpx.TimeoutException` counts as
  retryable once (same single retry budget as 429/503, wait 2 s).
### Tests (tests/test_liveness.py, test_net.py additions)
- V1 each platform: 200 -> open, 404 -> closed, 500 -> unknown (fake getter raising the net errors).
- V2 ashby: id present -> open; absent -> closed; unlisted (isListed false) -> closed.
- V3 bad external_id / bad board -> ValueError, no request made.
- N13 a timeout then 200 succeeds with one sleep(2); two timeouts raise FetchError.

## 12. `browser.py`: reading and filling forms (no sending)

Owns everything Playwright. The only module allowed to import playwright (extend T3 accordingly).
```python
class BrowserError(RuntimeError)
class Browser:                       # context manager
    def __init__(self, profile_dir: Path, *, headless: bool = False,
                 nav_guard: Callable[[str], None] = default_nav_guard) -> None
    def open(self, url: str) -> None                 # nav_guard(url) first; wait for network idle (max 30 s)
    def snapshot(self) -> FormSnapshot
    def fill(self, field: FormField, value: str) -> FillOutcome
    def upload(self, field: FormField, path: Path) -> FillOutcome
    def wait_for_user_submit(self, timeout_s: float) -> bool   # review mode, see below
    def verify(self) -> tuple[Verdict, str]          # (verdict, page text excerpt) after a send
    def save_evidence(self, dest_without_ext: Path) -> str   # writes .png and .txt (0600); returns png path
    def _click_submit(self) -> None                  # private: ONLY gate.submit may call it
```
- `default_nav_guard(url)` = `check_url(url, APPLY_HOSTS)`. Tests inject a guard allowing
  `http://127.0.0.1:<port>`. A route on the context aborts any **main-frame document**
  navigation whose URL fails the guard (sub-resources such as scripts and captcha frames load
  normally: the page needs them, and they're the site's doing, not ours).
- `launch_persistent_context(profile_dir, channel="chrome", headless=headless)`; profile dir 0700.
- **snapshot** (one `page.evaluate` script, kept in a module constant `_SNAPSHOT_JS`):
  - Scope: the `<form>` containing the most controls, else the whole document (Ashby).
  - Skip: `type=hidden`, `type=submit/button/reset/image`, captcha response textareas
    (name or id containing `recaptcha` / `h-captcha` / `cf-turnstile`), and controls that are not
    rendered (no client rects / `display:none` / `visibility:hidden`), **except file inputs**
    (often hidden behind a button: keep them).
  - Label, first match wins: `label[for=id]`, wrapping `<label>`, `aria-labelledby` text,
    `aria-label`, nearest preceding label/legend within the same field container
    (`closest('div,fieldset,li')`). Clean: collapse whitespace, strip trailing `*`, `✱`, `(required)`.
  - Required: `required` attr, `aria-required="true"`, or the raw label ended with `*`/`✱`.
  - Kind: input text/email/tel/url/number/date/search -> "text" (search only if it has a label);
    `role=combobox` (on the input or its wrapper) -> "combobox" (wins over text); textarea;
    select; radios grouped by name (options = each radio's label); checkboxes grouped by name
    (one checkbox: options = (label,), multiple False; several: options = labels, multiple True);
    file. Anything else interactive with a label -> "unknown".
  - Key: radio/checkbox groups use `name:<name>`; other controls use `id:<id>` if they have an
    id, else `name:<name>`, else `label:<label>`. Duplicate keys get `#2`, `#3` suffixes in
    document order.
  - Group label (radio/checkbox groups with several boxes, and `unknown` button groups), first
    match wins: the enclosing `fieldset > legend`; the `aria-labelledby`/`aria-label` of an
    enclosing `[role=group]`/`[role=radiogroup]`; the first element whose class contains
    "label" in the nearest container that holds the whole group. A single checkbox uses its
    own label. Option labels are each control's own label.
  - Also skip controls with `aria-hidden="true"` or a zero-width-and-height box (hidden
    validation inputs), again except file inputs.
  - Combobox options: texts of `[role=option]` inside the element named by `aria-controls`, if
    present in the DOM (even hidden); else `()`.
  - A `[role=group]` or `[role=radiogroup]` holding buttons and no inputs is one `unknown` field;
    options = the button texts; key `label:<group label>`.
  - The expected snapshot of every practice form is in `tests/forms/EXPECTED.json` (lead-owned).
    B1 must compare against it exactly.
  - captcha: "visible" if a captcha iframe (`src` matching recaptcha|hcaptcha|turnstile) is
    rendered at >= 60x60 px and not `size=invisible`; else "invisible" if any captcha iframe,
    `.g-recaptcha`, `.h-captcha`, `.cf-turnstile` or `[data-sitekey]` exists; else "none".
  - login_wall: any rendered `input[type=password]`. code_prompt: input with
    `autocomplete=one-time-code` or label matching `verification code|one-time code|security code`.
  - submit: candidates are `button[type=submit]`, `input[type=submit]`, or buttons whose text
    matches `^(submit|apply|send)( application)?$` (case-insensitive). `submit_found` = exactly one.
  - form_hash: sha256 hex of `json.dumps([[k, kind, label, required, list(options)] ...], sort_keys)`.
- **fill** (every kind reads the page back afterwards; `ok` only if the read-back matches):
  - text/textarea: `fill(value)`; read `input_value()`; equal after whitespace normalisation.
  - select: `select_option(label=value)`; read the selected option's text.
  - radio: check the radio whose label equals value (case/space-insensitive); read checked state.
  - checkbox: value is `"yes"`/`"no"` for a single box, or labels joined with `" | "` for a
    group; set exactly those; read all checked states.
  - combobox: click it, type value, wait up to 5 s for a visible `[role=option]` whose text equals
    value (case/space-insensitive; if none equals, exactly one that starts with it), click it;
    read back the widget's displayed text (it must contain value). Otherwise ok=False with reason.
  - unknown: never filled; ok=False, reason "fill this one yourself".
  - Never press Enter, never click anything except the field itself and a matching option.
- **upload**: `set_input_files(path)`; read back `el.files[0].name` == path.name.
- **wait_for_user_submit**: before showing the page to the user, an init script registers
  capture-phase listeners for `submit` on every form and `click` on the identified submit
  button that call an exposed binding. Returns True as soon as the binding fires (the caller
  then records "sending"), False on timeout or when the user closes the window.
- **verify**: wait up to 20 s for the page to settle. "submitted" if the URL matches
  `confirmation|thank|success|submitted` or visible text matches
  `thank you for (applying|your (application|interest))|application (has been )?(submitted|received)`;
  "rejected" if a form is still shown with `[aria-invalid=true]` fields or an error message
  matching `required|please (fix|correct|complete)|invalid`; else "unknown".
### Tests (tests/test_browser.py): headless Chrome against local practice forms
The lead adds `tests/forms/`: `greenhouse_like.html`, `lever_like.html`, `ashby_like.html`
(trimmed copies of the real structures: custom combobox, hidden file input, hidden validation
input, radio groups, checkbox group, essay textarea, invisible-captcha marker), plus
`thanks.html`, `login.html`, `visible_captcha.html`. A session-scoped fixture serves the folder on
`http://127.0.0.1:<free port>` from a background thread (`http.server`, `functools.partial` dir).
Mark these tests `@pytest.mark.browser` (register the marker in conftest by the lead) and skip
them if Chrome is missing. Network blocker: these tests need loopback sockets, so the lead's
conftest allows 127.0.0.1 only.
- B1 snapshot of each practice form lists exactly the expected fields (key, kind, label,
  required, options): write the expected lists out in the test.
- B2 captcha / login_wall / code_prompt / submit_found detected on the right pages.
- B3 form_hash is stable across two loads and changes when a field is added (inject via JS).
- B4 fill every kind and read back; combobox picks the right option; unknown refuses.
- B5 upload sets the file name.
- B6 nav_guard: open() of a blocked URL raises BlockedURL; a link click on the page to a
  non-allowed host is aborted (main frame stays on the form).
- B7 wait_for_user_submit returns True when the test clicks submit, False on timeout.
- B8 verify: thanks page -> submitted; form with aria-invalid -> rejected; plain page -> unknown.
- B9 there is no public method that clicks submit (inspect the class: only `_click_submit`).

## 13. `gate.py` + `apply.py`: the flow and the seven checks

`gate.py`:
```python
@dataclass(frozen=True)
class Check: name: str; ok: bool; detail: str; on_fail: str   # on_fail: review|blocked|needs_info|needs_human|wait|prepare_again
@dataclass(frozen=True)
class GateResult: checks: tuple[Check, ...]   # property passed: all ok
def evaluate(store, job_id, *, companies: list[Company], live: FormSnapshot,
             outcomes: list[FillOutcome], now: datetime) -> GateResult
def submit(browser: Browser, store: Store, job_id: int, result: GateResult) -> int
    # refuses (GateClosed) unless result.passed; start_send(job_id, "auto") BEFORE clicking;
    # then browser._click_submit(); returns the send id. The ONLY caller of _click_submit.
class GateClosed(RuntimeError)
```
The seven checks, in order (all are evaluated, so the user sees every failure at once):
1. `auto_mode_on`: setting `auto_mode == "on"` -> else review.
2. `trusted_and_proven`: the job's company name is in `companies` (the loaded companies.yaml) and `verified_review_sends(platform) >= 5`
   -> else review.
3. `never_sent`: `has_send_record(job_id)` is False -> else blocked.
4. `answers_complete`: no unanswered pending questions for the job, and every outcome ok -> else needs_info.
5. `no_human_check`: `live.captcha == "none"`, not login_wall, not code_prompt -> else needs_human
   (for an invisible captcha the detail says "the site checks for a person: review mode").
6. `within_limits`: score >= setting `auto_min_score` (default 4) and
   `sends_since(start of today UTC) < ` setting `daily_cap` (default 10) -> else wait.
7. `form_unchanged`: `live.form_hash == latest_snapshot.form_hash` -> else prepare_again.

`apply.py` (orchestration; all user-visible steps return data, no printing):
```python
def prepare(store, home, company, job_id, client, browser_factory) -> PrepareResult
    # job must be picked|needs_info|needs_human|ready -> transition to preparing (skip if already);
    # liveness.check: closed -> transition closed, return; unknown -> continue with a warning;
    # open the apply_url headless, snapshot, save_snapshot; login_wall -> needs_human
    # ("v1 handles no-account forms only"); return the fields for the AI to map.
def apply_mapping(store, job_id, mapping: dict) -> MapResult
    # validate (below), save_mapping, create pending questions for answer keys with no saved
    # value; any created -> needs_info; else stays preparing ("ready to fill").
def fill(store, home, job_id, browser) -> FillResult
    # job must be preparing; open apply_url (visible); live snapshot; hash differs -> stay
    # preparing, return "form changed, run prepare again"; fill every mapped field from saved
    # answers (resolution job > company > global) and files from profile; any ok=False on a
    # required field, or captcha "visible"/code_prompt -> needs_human (list of fields for the
    # user); otherwise -> ready. Returns outcomes and the live snapshot.
def send_review(store, job_id, browser, timeout_s, evidence_dir) -> SendResult
    # job must be ready; wait_for_user_submit; on True: start_send(review) immediately, then
    # verify, save_evidence, finish_send. On False: nothing recorded, job stays ready.
def send_auto(store, job_id, browser, gate_result, evidence_dir) -> SendResult
    # gate.submit (records sending first), verify, save_evidence, finish_send.
```
Mapping format (written by the AI, validated by `apply_mapping`):
```json
{"fields": {
  "id:first_name": {"answer": "first_name"},
  "id:resume":     {"file": "resume"},
  "id:why_us":     {"answer": "why_anthropic", "scope": "job",
                    "question": "Why Anthropic?", "draft": "I want to ..."},
  "id:sponsor":    {"answer": "needs_sponsorship", "option": "No"},
  "id:newsletter": {"skip": true}}}
```
Rules: every key must exist in the latest snapshot; every required field must be mapped and
not skipped; exactly one of answer/file/skip; `file` is `resume` (only value in v0.3);
`option` only for select/radio/combobox/checkbox and must be one of the field's options
(case/space-insensitive) when options are known; `scope` global|company|job (default global);
`draft` passes the sensitive check; unknown-kind required fields are allowed in the mapping
but always end in needs_human (the user fills them). Value used when filling: `option` if
given, else the saved answer.
### Tests (tests/test_gate.py, tests/test_apply.py)
- G1..G7 each check fails alone with the right `on_fail` (parametrize with a fixture that
  makes all seven pass, then breaks one).
- G8 `submit` with a failing result raises GateClosed and never calls `_click_submit`
  (fake browser records calls); with a passing one, `start_send` happens BEFORE the click
  (fake browser checks the store state is `sending` at click time).
- G9 daily cap: 10 sends today -> check 6 fails; yesterday's don't count.
- AP1 prepare: closed posting -> closed; login wall -> needs_human; normal -> preparing + snapshot.
- AP2 mapping validation: every rule above has a failing example with a clear message.
- AP3 mapping with a missing answer creates a pending question with hint and draft, job
  needs_info; answering it (accept_suggestion) moves the job to preparing.
- AP4 fill: changed form -> stays preparing; failed required field -> needs_human; all ok -> ready.
- AP5 send_review: user submits -> sending recorded before verify, verdict saved, evidence saved;
  timeout -> nothing recorded, still ready.
- AP6 end-to-end with the real Browser on the greenhouse-like practice form (marked browser):
  prepare -> map -> answers -> fill -> ready -> auto (practice form has no captcha variant
  `greenhouse_like_nocaptcha.html`) -> submitted, evidence files exist.

## 14. CLI additions and the skill

```
jobhunt profile import FILE
jobhunt profile show                       # chars, path, which COMMON_KEYS are still missing
jobhunt plan set FILE | plan show
jobhunt search rank [--top N]              # uses the saved plan; prints score + matched phrases
jobhunt score save FILE                    # {"scores": [{"job_id": 1, "score": 4, "reason": "..."}]} max 50
jobhunt job check ID                       # liveness; closes a closed job
jobhunt apply prepare ID                   # prints the fields (JSON for the AI)
jobhunt apply map ID FILE
jobhunt apply fill ID [--timeout MIN]      # fill, then REVIEW: you click Submit in the window
jobhunt apply auto ID                      # fill, then the gate; prints every check
jobhunt auto status | auto on | auto off   # 'on' needs an interactive terminal and a typed phrase
jobhunt answers answer QID VALUE [--key K] [--scope S]  |  answers accept QID
jobhunt resume master-propose FILE | master-accept | master-show   # section 16
jobhunt resume tailor ID FILE | review ID | approve ID | drop ID | list
jobhunt discover sponsors FILE | boards | show                # section 17
jobhunt companies add NAME PLATFORM BOARD --careers-page URL
jobhunt profile auth-set TYPE [--ends DATE] | auth-show           # section 18
```
- `plan set` validates then copies to `<home>/plan.json`. `score save` validates (1-5 ints,
  reason 10-500 chars, max 50 entries) then `save_scores`.
- `auto on` refuses unless `sys.stdin.isatty()`; asks the user to type exactly
  `I understand auto mode sends applications without me` and stores `auto_mode=on`.
  (An agent's shell is not a TTY; this is a speed bump, not a wall. The skill tells agents never to try.)
- `apply fill` waits for the user (default 30 min), then prints the verdict.
- The skill: `src/jobhunt/skill/SKILL.md` (the workflow and the rules for the agent) and
  `src/jobhunt/skill/sites/{greenhouse,lever,ashby}.md` (what each form looks like, known widgets).

## 15. Onboarding through a coding agent (`onboard.py`, `agents.py`)

```
jobhunt onboard                            # read-only report: steps, done, next
jobhunt companies keep-starter             # the example list is the list the user wants
jobhunt skill install AGENT [--guard]      # claude codex cursor gemini antigravity copilot opencode
jobhunt skill show [PAGE]                  # the playbook, for agents without a skills folder
```
- Progress is derived from real data, never from a saved "current step".
- `onboard` creates nothing and always exits 0 for a readable setup.
- Steps in order: skill*, home, resume, companies, plan, jobs, scores, answers, chrome*
  (* optional: never blocks `complete`). Matches come before the application questions.
- The unchanged example company list is not done until the user keeps it explicitly.
- Required answers: first_name, last_name, email, phone, location, work_authorization_us,
  needs_sponsorship, each non-blank. Other common keys never block.
- The skill ships inside the package (`jobhunt/skill/`). Install writes a marker file and
  refuses a folder (or symlink) without it. Running it again updates.
- `--guard` (claude only, after the user agrees) appends deny rules to
  `~/.claude/settings.json`: never removes or rewrites other settings, keeps a backup,
  leaves a file it cannot parse untouched.
- `AGENTS.md` (imported by `CLAUDE.md` and `GEMINI.md`) is the entry point before the
  command is installed. `skill/onboarding.md` is the conversation guide.

### Tests (tests/test_onboard.py O*, tests/test_agents.py G*)


## 16. Master resume and tailored resumes (`master.py`)

Why: one resume for every job wastes the user's real strengths. The AI may tailor a resume
to each job, but only from facts the user has already approved. The CLI checks what it can
(numbers, names, tools); the user's approval covers meaning.

### 16.1 The master resume
The master is the single source of truth, stored as `<home>/profile/master.json` (0600).
```
{"version": 1,
 "name": "Ada Example", "contact": "Boston, MA | ada@example.com",   # contact optional
 "summary": "optional, at most 600 characters",
 "skills": ["Python", "FastAPI"],
 "sections": [{"id": "experience", "title": "Experience",
   "entries": [{"id": "e1", "heading": "Backend Developer, Acme", "subheading": "optional",
                "dates": "2024-2025",
                "bullets": [{"id": "e1b1", "text": "Built an invoice API in FastAPI used by 40 clients."}]}]}]}
```
- Ids are `[a-z0-9_]{1,40}` and unique across the whole file. Unknown keys are refused.
  Limits: 12 sections, 30 entries per section, 12 bullets per entry, 80 skills; a bullet is 10
  to 400 characters. Every error names its path, for example `sections[0].entries[1].id`.
- **Grounding.** Every number and every capitalised name or tool in the master (and every skill)
  must appear in the imported resume text. The AI cannot invent a fact while parsing.
- **Updating.** The user imports a new resume (`profile import`), the AI parses it, and
  `resume master-propose FILE` validates it, runs the grounding check against the NEW text,
  saves it as `master.pending.json` and prints a diff by id: added, removed and changed
  entries and bullets. The AI should keep the old ids for things that did not change.
  Nothing replaces the master until `resume master-accept`, which first copies the old master
  to `<home>/profile/master-history/master-<UTC time>.json`. The user says yes to the diff first.

### 16.2 A tailored resume (one per job)
The AI writes a variant file for one job. `resume tailor ID FILE` validates it:
```
{"version": 1, "job_id": 64, "summary": "optional",
 "skills": ["Python"],                       # a subset of the master skills, in the order wanted
 "sections": [{"id": "experience", "entries": [{"id": "e1", "bullets": [
     {"from": ["e1b1"]},                                                  # kept word for word
     {"from": ["e1b2", "e1b3"], "text": "Reworded line using only those facts."}]}]}]}
```
- Section, entry and bullet ids must exist in the master; a bullet's `from` ids must belong to
  that same entry. Headings and dates always come from the master and cannot be changed.
- Without `text`, the bullet must have exactly one `from` id and is copied verbatim.
- With `text` (a rewording, 10 to 400 characters): every number and every capitalised word
  (not the first word of a sentence) in it must appear in the cited bullets or the entry's
  own heading or subheading. The skills list does not count: a bullet may not claim a tool
  that the bullets it cites do not mention. A `summary` may use anything in the master.
  Spelled-out numbers and meaning cannot be checked by code: that is what the user's review
  is for. The review always lists every reworded line as before and after.
- At most 40 bullets and 15 skills. Omitting sections, entries and bullets is allowed; the
  review warns about omitted sections.
- The variant is saved to `<home>/profile/variants/<job_id>/variant.json` as `pending`.
  `resume review ID` prints the review. `resume approve ID` (only after the user says yes)
  renders a one-column, plain-text PDF through Chrome (`Browser.render_pdf`, no network) named
  `<Name>_Resume.pdf` in the same folder, and records `approved` with a hash of the variant.
  `resume drop ID` removes it. `resume list` shows every variant and its status.

### 16.3 Using it when applying
`resume_for_job(home, job_id)` picks the file `apply fill` uploads:
- no variant: the master's original file (as before);
- a pending variant, or an approved one whose hash or PDF no longer matches: `ApplyError`
  ("tailored resume for job N is not approved: run `resume review N`"). Never fall back
  silently.
- an approved variant: its PDF. The `ready` history note names the file that was uploaded.

### 16.4 Planned next (not built in this change)
- A third allowlist, `REFERENCE_HOSTS`, for read-only public data (government sponsor-history
  files). Rules: GET only, same HTTPS and exact-host checks, never used to open a form or send
  personal data, a bounded size cap, a safe parser. Each host needs a reason and a test, and
  `test_no_phone_home` must accept it.
- More job platforms, one at a time, each only if it has a public read API, needs no account to
  apply, and has fixtures and tests. Never "any careers page".
- Profile fields for work-authorization type and end date, E-Verify and sponsorship signals in
  scoring, and employer discovery from sponsor data. The user confirms every employer.

### Tests (tests/test_master.py, tests/test_cli.py additions, one browser test)
- M1 a valid master parses; each rule above has a failing case that names its path.
- M2 grounding: an invented number, tool or skill is refused; a real one passes.
- M3 propose, diff, accept: pending saved, master replaced only on accept, old copy kept.
- M4 variant rules: unknown id, foreign bullet, changed heading, missing `text` with two ids,
  an invented number or tool in a rewording are all refused; a faithful rewording passes.
- M5 states: pending, approved, edited after approval, dropped; `resume_for_job` and
  `apply fill` refuse a pending or stale variant and use the approved PDF.
- M6 (browser) the rendered PDF opens and its extracted text contains the chosen bullets and
  none of the omitted ones. Files are 0600, folders 0700.

## 17. Company discovery from sponsor data (`discover.py`)

Why: a user may not know which employers are worth applying to. Government sponsor records
show who has really filed visa paperwork, and for which jobs. Discovery turns that into
candidate employers that have a board jobhunt can read. **The user confirms every employer;
nothing is added to `companies.yaml` automatically.**

### 17.1 Reading a sponsor file (local file, no network)
- `discover sponsors FILE [--title PHRASE]... [--state XX]... [--top N]` reads a file the user
  downloaded themselves. `.csv` uses the stdlib `csv` module. `.xlsx` uses `openpyxl` in
  read-only mode (a new dependency, approved by the lead: the Labor Department files are Excel).
  Limits: 500 MB file, 3,000,000 rows. Anything else: error.
- Header names are matched loosely (case, spaces and underscores ignored) against known aliases
  for: employer (required), job title, SOC title, case status, wage level (I-IV), worksite
  state, decision date, visa class, and USCIS approval counts (initial + continuing).
  If the employer column is missing the error lists the headers it did find.
  The Labor Department names (`EMPLOYER_NAME`, `JOB_TITLE`, `SOC_TITLE`, `CASE_STATUS`
  = Certified / Certified-Withdrawn / Denied / Withdrawn, `VISA_CLASS`, `WORKSITE_STATE`,
  `PW_WAGE_LEVEL` = I-IV or N/A, `DECISION_DATE`) were checked against DOL's FY2024 Q1 record
  layout. The USCIS Employer Data Hub names were NOT verified against a real file.
- **What a row is:** a DOL row is a Labor Condition Application (LCA), a filing the employer
  makes before the visa petition. It is evidence an employer hires foreign workers for that
  job, not an approved visa and not a promise. A row counts as one filing even if it asks for
  several workers (`TOTAL_WORKER_POSITIONS` is not used).
- Rows are skipped when a visa class is present and is not exactly `H-1B`, or a case status is
  present and is not exactly `Certified`.
- Employer names are merged by a key: lowercase, punctuation removed, trailing legal words
  (inc, incorporated, llc, pllc, corp, corporation, ltd, limited, co, company, lp, llp, plc, pbc) dropped.
- A row "matches" when any `--title` phrase is in its job title or SOC title (case-insensitive);
  with no phrases every row matches. A `--state` filter keeps only those worksite states.
- Per employer: filings, matched filings, share of matched filings at wage level III or IV,
  latest decision date, states, three most common matching titles.
  `score = matched_filings * (1 + share_of_high_wage_levels / 2)`. It is a sort order, not a prediction.
- The top 300 by score are saved to `<home>/discover/sponsors.json` (0600, folder 0700).
  Nothing else from the file is kept.

### 17.2 Finding boards (allowlisted hosts only)
- `discover boards [--limit N]` (default 30) takes the top N saved sponsors that are not already
  in `companies.yaml`. For each it tries up to two board names (the key joined, and the key
  hyphenated) on each platform, using the existing adapters and `SafeClient`. No new host.
- A 404 means "no board". Any other failure is counted and shown, not hidden. A board with no
  open jobs is not a hit. Pauses between requests (`PAUSE`).
- A hit is saved with evidence to `<home>/discover/candidates.json`: platform, board, open jobs,
  how many match the title phrases, up to five matching titles, one job link, and the sponsor
  facts above. `discover show` prints them.
- A matching name is **not proof** it is the same company. The output says so.

### 17.3 Adding an employer
- `companies add NAME PLATFORM BOARD --careers-page URL [--region eu]` appends one entry to
  `companies.yaml` after the same validation as loading the file (valid board name, https page,
  no duplicate name or board). The file is checked after the change; on any error it is left
  as it was. The caller must have the user's yes and the employer's own careers page, which
  should link to that board.

### Tests (tests/test_discover.py, tests/test_companies.py additions)
- D1 CSV and xlsx files read; aliases, filters, merged employer names, wage-level share, score order.
- D2 a file with no employer column fails and lists the headers it found; size and row limits.
- D3 board guesses; a probe finds a board, ignores 404s, counts other errors, skips empty boards,
  skips employers already listed; only allowlisted URLs are requested.
- D4 `companies add` appends, refuses duplicates and bad input, and leaves the file untouched on failure.
- D5 CLI flow through `main([...])`; results are files with private modes.

## 18. Pay, sponsorship and work authorization (`signals.py`, `rank.py`, `store.py` v3)

Why: for someone who needs a visa, "a good job" means pay that is high enough AND an employer
who can sponsor. Both are in the posting text, so the tool reads them itself and the AI
confirms or corrects them. Everything here is a reading of text, shown with its evidence, and
can be wrong. It narrows the list; it never decides anything legal.

### 18.1 Reading a posting (`signals.py`, pure functions)
```python
def extract_pay(text: str) -> Pay | None      # Pay(low, high, ranges, excerpt): yearly USD
def extract_sponsorship(text: str) -> Sponsorship   # Sponsorship(verdict, evidence)
```
- **Pay.** Only an explicit dollar range counts (`$120,000 - $150,000`, `$120K-$150K`, `$60 to $80
  per hour`). Hourly is multiplied by 2080. A range counts only if a pay word (salary,
  compensation, pay, base, range, annual, wage, OTE) is within 150 characters before it, or a
  unit (USD, per year, /year, annually, per hour, hourly) within 40 characters after it, and
  no bonus/equity/stock/funding/revenue/valuation/signing word is within 40 characters before.
  Not USD (CAD, EUR, GBP, AUD, MXN, INR, or a letter before the `$`), amounts followed by
  M/B/million/billion, and yearly values outside 20,000 to 2,000,000 are ignored. With several
  ranges the widest is used and `ranges` says how many.
- **Sponsorship.** Sentences are classified one by one. A sentence counts only if it also has
  a visa word (visa, sponsorship, immigration, H-1B, work authorization, work permit, green
  card, authorized to work). "Sponsor" alone (as in sponsoring an event) does not count.
  A refusal ("unable to sponsor", "do not sponsor", "without sponsorship", "no visa
  sponsorship", "must not require sponsorship") is checked first and wins inside its sentence.
  verdict: `yes` (only offers), `no` (only refusals), `mixed` (both appear: a hedge such as
  "we sponsor, but not for every role"), `unknown` (nothing). `evidence` is the sentence(s),
  at most 240 characters each.

### 18.2 Facts the AI confirms (`store.py` schema 3)
- New table `job_facts(job_id PRIMARY KEY REFERENCES jobs(id), pay_low, pay_high, sponsorship,
  at)` (migration 2 to 3; nothing existing changes). `save_job_facts`, `get_job_facts`,
  `all_job_facts`.
- The score file may carry, per entry, optional `pay_low` and `pay_high` (whole yearly USD,
  20,000 to 2,000,000, low at most high, both or neither) and `sponsorship` (`yes`, `no`,
  `mixed`, `unknown`). Other unknown keys are still refused. The AI states only what the
  posting says and quotes it in `reason`.
- **Effective facts** for a job: for each field, the saved fact if there is one, else the reading
  of the posting text. `job show` prints them with where they came from (posting or AI).

### 18.3 The `value` part of the plan
```
"value": {"min_pay": 120000, "target_pay": 180000, "sponsorship": "prefer_yes"}
```
All optional. `target_pay` needs `min_pay` and must be higher. `sponsorship` is one of
`ignore`, `exclude_no`, `prefer_yes`, `only_yes`.
- Pay: known pay with `pay_high` below `min_pay` drops the job. Otherwise, with `target_pay`,
  the score is multiplied by `1 + 0.5 * clamp((midpoint - min_pay) / (target_pay - min_pay), 0, 1)`
  (1.0 at the minimum, 1.5 at the target). Unknown pay changes nothing and is shown as `?`.
- Sponsorship: `exclude_no` drops `no`. `prefer_yes` drops `no` and multiplies `yes` by 1.25.
  `only_yes` keeps only `yes`. `ignore` does nothing.
- **Default.** If the plan has no `sponsorship` and the person needs sponsorship (the saved
  answer `needs_sponsorship` is yes, or their work authorization type is a visa type), the
  mode is `exclude_no`, and `search rank` says so. An explicit plan value always wins.
- `search rank` applies this to ALL matching jobs before taking the top N, adds PAY and
  SPONSOR columns, and reports how many jobs each rule dropped.

### 18.4 Work authorization (`profile auth`)
- `profile auth-set TYPE [--ends YYYY-MM-DD]` with TYPE one of `citizen`, `permanent_resident`,
  `f1_opt`, `f1_stem_opt`, `h1b`, `other_visa`. Citizens and permanent residents take no end
  date. It is saved in settings (`auth_type`, `auth_end`). `profile auth-show` prints the type,
  the end date and the days left (time is injected), warns at 90 days or fewer, and when the
  date has passed. For OPT types it reminds the person that time without a job counts against
  them and to ask their school's international office (DSO); for `f1_stem_opt` it reminds that
  the employer must be enrolled in E-Verify. `search rank` prints the same one-line status.
- This is the person's own statement, never checked, and never a legal conclusion.

### Tests (tests/test_signals.py, test_plan.py, test_rank.py, test_store.py, test_cli.py additions)
- V1 pay: ranges in several formats; hourly; k suffix; ignored cases (bonus, funding, other
  currency, millions, no context).
- V2 sponsorship: yes, no, mixed (the real Anthropic sentence pair), unknown, the "sponsor an
  event" trap, "do not require sponsorship".
- V3 store: migration from schema 2 keeps data; facts saved, replaced and read back.
- V4 score file: new fields validated, old files still work.
- V5 plan `value` validation; rank: drops, multipliers, defaults, ties, unknowns unchanged.
- V6 CLI flow: `profile auth`, `score save` with facts, `search rank` columns and drop report.


## 19. Employer sponsor history (`discover.py`, `rank.py`)

Why: posting text is often silent or hedged about sponsorship. The government record of
filings is better evidence about the *employer*. It still is not a promise about *this job*.

### 19.1 What is saved
- `discover sponsors FILE` also saves `<home>/discover/history.json` (0600): for EVERY employer
  in the file (before the `--title` and `--state` filters), `{name, filings, high_wage_share,
  last_date}` keyed by `employer_key(name)`. `filings` counts all certified rows; the share is
  wage level III or IV over all of them. Nothing else is kept. If there are more than 400,000
  employers only the 400,000 with the most filings are kept, and the file says so.
- `history.json` has `source` (the file name) so the person knows which year it came from.

### 19.2 Using it
- A job's employer is looked up by `employer_key(job.company)`, **exact key match only**.
  No record means "no record", never "does not sponsor": the name may differ, or the file may
  be a different year. It is shown as `none`.
- `search rank` and `job show` show it: `HISTORY` is `N filings, last YYYY-MM` or `none`.
  Strong history means 10 or more filings.
- Rank effect, only when the sponsorship mode is `exclude_no`, `prefer_yes` or `only_yes`
  (the person needs sponsorship): strong history multiplies the score by 1.15 and is noted.
  Under `only_yes`, a job whose verdict is `mixed` or `unknown` is also kept when the employer
  has strong history; a verdict of `no` is still dropped. Weak or no history never lowers a score.
- A missing or unreadable `history.json` is not an error: rank works, and says once that
  history is not loaded and how to load it.

### Tests (tests/test_discover.py, test_rank.py, test_cli.py additions)
- H1 history keeps employers the title filter hides; merged names; share and last date.
- H2 file is private; the cap keeps the largest employers; missing file reads as empty.
- H3 rank: strong history boost only in the three modes; `only_yes` keeps strong-history
  `mixed`/`unknown` but not `no`; no record changes nothing.
- H4 CLI: `discover sponsors` writes history; `search rank` and `job show` show the column.
