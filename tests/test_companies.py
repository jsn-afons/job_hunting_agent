"""Tests for companies.yaml loading. Spec IDs C1-C4 in docs/SPEC.md section 4."""

from __future__ import annotations

from importlib.resources import as_file, files
from pathlib import Path

import pytest

from jobhunt.companies import CompaniesError, add_company, load_companies
from jobhunt.models import Company

GOOD = """\
companies:
  - name: Anthropic
    platform: greenhouse
    board: anthropic
    careers_page: https://www.anthropic.com/careers
  - name: Example EU
    platform: lever
    board: example
    region: eu
    careers_page: https://example.com/jobs
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "companies.yaml"
    path.write_text(text)
    return path


def entry(**overrides: str | None) -> str:
    """One valid YAML entry as a file, with fields overridden (None removes the field)."""
    fields: dict[str, str | None] = {
        "name": "Acme",
        "platform": "greenhouse",
        "board": "acme",
        "careers_page": "https://acme.example/careers",
    }
    fields.update(overrides)
    lines = [f"    {k}: {v}" if v is not None else "" for k, v in fields.items()]
    body = "\n".join(line for line in lines if line)
    return "companies:\n  - " + body.lstrip() + "\n"


def test_c1_valid_file_loads_in_order(tmp_path: Path) -> None:
    companies = load_companies(write(tmp_path, GOOD))
    assert companies == [
        Company("Anthropic", "greenhouse", "anthropic", "https://www.anthropic.com/careers"),
        Company("Example EU", "lever", "example", "https://example.com/jobs", region="eu"),
    ]


def test_c5_packaged_template_loads() -> None:
    template = files("jobhunt") / "templates" / "companies.yaml"
    with as_file(template) as path:
        companies = load_companies(path)
    assert [(c.name, c.platform, c.board) for c in companies] == [
        ("Anthropic", "greenhouse", "anthropic"),
        ("Palantir", "lever", "palantir"),
        ("Ramp", "ashby", "ramp"),
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (entry(careers_page=None), "entry 1 (Acme): missing required field 'careers_page'"),
        (entry(name=None), "entry 1: missing required field 'name'"),
        (entry(board=None), "missing required field 'board'"),
        (entry(platform=None), "missing required field 'platform'"),
        (entry(boards="x"), "unknown field(s) boards"),
        (entry(platform="workday"), "platform 'workday' is not supported"),
        (entry(platform="ashby", region="eu"), "region 'eu' is only available for lever"),
        (entry(platform="lever", region="mars"), "region 'mars' must be one of"),
        (entry(board="'a/b'"), "board 'a/b' is not a valid board name"),
        (entry(board="'a?x=1'"), "is not a valid board name"),
        (entry(board="'../x'"), "is not a valid board name"),
        (entry(board="'-lead'"), "is not a valid board name"),
        (entry(board="'acme\\n'"), "is not a valid board name"),  # trailing newline
        (entry(board="'" + "a" * 101 + "'"), "is not a valid board name"),
        (entry(careers_page="http://acme.example/careers"), "careers_page"),
        (entry(careers_page="acme.example/careers"), "must be an https:// URL"),
        (entry(careers_page="'https://acme.example/a b'"), "must be an https:// URL"),
        (entry(careers_page="'https://'"), "must be an https:// URL"),
        (entry(name="''"), "field 'name' must be a non-empty string"),
        (
            entry() + entry().split("\n", 1)[1].replace("board: acme", "board: other"),
            "entry 2 (Acme): duplicate name 'Acme'",
        ),
        (
            entry() + entry().split("\n", 1)[1].replace("name: Acme", "name: Other"),
            "entry 2 (Other): duplicate board 'acme' on greenhouse",
        ),
        (
            entry()
            + entry()
            .split("\n", 1)[1]
            .replace("name: Acme", "name: ACME")
            .replace("board: acme", "board: other"),
            "entry 2 (ACME): duplicate name 'ACME'",
        ),
        (
            entry()
            + entry()
            .split("\n", 1)[1]
            .replace("name: Acme", "name: Other")
            .replace("board: acme", "board: ACME"),
            "entry 2 (Other): duplicate board 'ACME' on greenhouse",
        ),
        ("companies:\n  - just a string\n", "entry 1: must be a mapping"),
    ],
)
def test_c2_each_rule_fails_with_clear_message(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(
        CompaniesError, match=message.replace("(", r"\(").replace(")", r"\)")
    ) as exc:
        load_companies(write(tmp_path, text))
    assert "companies.yaml" in str(exc.value)


def test_c2_same_board_on_different_platforms_is_fine(tmp_path: Path) -> None:
    text = entry() + entry().split("\n", 1)[1].replace("name: Acme", "name: B").replace(
        "greenhouse", "ashby"
    )
    assert [c.platform for c in load_companies(write(tmp_path, text))] == ["greenhouse", "ashby"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# only a comment\n",
        "other: 1\n",
        "- a\n- b\n",
        "companies:\n",
        "companies: {a: 1}\n",
        "companies: just text\n",
        "companies: []\n",
    ],
)
def test_c3_empty_or_wrong_shape_raises(tmp_path: Path, text: str) -> None:
    with pytest.raises(CompaniesError):
        load_companies(write(tmp_path, text))


def test_c4_python_object_tag_is_refused(tmp_path: Path) -> None:
    text = "companies:\n  - !!python/object/apply:os.system ['echo pwned']\n"
    with pytest.raises(CompaniesError, match="not valid YAML"):
        load_companies(write(tmp_path, text))


def test_extra_invalid_yaml_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CompaniesError, match="not valid YAML"):
        load_companies(write(tmp_path, "companies: [unclosed\n"))
    with pytest.raises(CompaniesError, match="cannot read"):
        load_companies(tmp_path / "nope.yaml")


def test_extra_name_is_stripped_and_region_defaults_to_global(tmp_path: Path) -> None:
    (company,) = load_companies(write(tmp_path, entry(name="'  Acme  '")))
    assert company.name == "Acme"
    assert company.region == "global"


def test_extra_non_string_field_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CompaniesError, match="field 'board' must be a non-empty string"):
        load_companies(write(tmp_path, entry(board="123")))


# ---------------------------------------------------------------- D4: companies add (spec 17.3)

START = """# my list
companies:
  - name: Acme
    platform: greenhouse
    board: acme
    careers_page: https://acme.example/careers
"""


def listed(tmp_path: Path) -> Path:
    path = tmp_path / "companies.yaml"
    path.write_text(START, encoding="utf-8")
    path.chmod(0o640)
    return path


def test_d4_add_appends_validates_and_keeps_comments_and_mode(tmp_path: Path) -> None:
    path = listed(tmp_path)
    added = add_company(path, "New Co", "lever", "newco", "https://newco.example/careers")
    assert (added.name, added.platform, added.board) == ("New Co", "lever", "newco")
    assert [c.name for c in load_companies(path)] == ["Acme", "New Co"]
    assert path.read_text().startswith("# my list")  # comments survive
    assert path.stat().st_mode & 0o777 == 0o640
    assert not (tmp_path / ".companies.yaml.new").exists()


def test_d4_add_an_eu_lever_board(tmp_path: Path) -> None:
    path = listed(tmp_path)
    assert add_company(path, "Euro", "lever", "euro", "https://euro.example/", "eu").region == "eu"


def test_d4_odd_characters_in_a_name_are_safe(tmp_path: Path) -> None:
    path = listed(tmp_path)
    add_company(path, 'Smith: "The & Co" #1', "ashby", "smith", "https://smith.example/jobs")
    assert load_companies(path)[-1].name == 'Smith: "The & Co" #1'


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("acme", "lever", "other", "https://x.example/"), "duplicate name"),
        (("Other", "greenhouse", "ACME", "https://x.example/"), "duplicate board"),
        (("Other", "lever", "bad/board", "https://x.example/"), "valid board"),
        (("Other", "lever", "ok", "http://x.example/"), "https"),
        (("Other", "workday", "ok", "https://x.example/"), "not supported"),
        (("   ", "lever", "ok", "https://x.example/"), "non-empty"),
    ],
)
def test_d4_a_bad_entry_is_refused_and_the_file_is_untouched(
    tmp_path: Path, args: tuple[str, ...], message: str
) -> None:
    path = listed(tmp_path)
    with pytest.raises(CompaniesError, match=message) as exc:
        add_company(path, *args)
    assert path.read_text() == START
    assert ".new" not in str(exc.value)  # the message names the real file
    assert not (tmp_path / ".companies.yaml.new").exists()


def test_d4_eu_region_is_only_for_lever(tmp_path: Path) -> None:
    path = listed(tmp_path)
    with pytest.raises(CompaniesError, match="only available for lever"):
        add_company(path, "Euro", "ashby", "euro", "https://euro.example/", "eu")
    assert path.read_text() == START


def test_d4_a_file_where_the_list_is_not_last_is_refused_not_corrupted(tmp_path: Path) -> None:
    path = tmp_path / "companies.yaml"
    text = START + "notes:\n  owner: me\n"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CompaniesError):
        add_company(path, "New Co", "lever", "newco", "https://newco.example/")
    assert path.read_text() == text


def test_d4_a_missing_file_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(CompaniesError, match="cannot read"):
        add_company(tmp_path / "none.yaml", "X Co", "lever", "xco", "https://x.example/")
