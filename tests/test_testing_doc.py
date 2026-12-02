"""Citation gate-check for docs/TESTING.md and tests/README.md.

The testing doc is only worth reading if what it cites is real. This reads each
doc for citations and asserts every one resolves in the tree.

Grammar (the tagwright Testing Standard's, read for Python):

- A citation is a backtick span. Text in a fenced block is not a citation.
- A *path* is a span with no whitespace that ends in `.py`, `.sh` or `.yml`, or
  in `.md` when it holds a slash. It must exist, as an exact match or as a
  suffix of a file's path below the repo root (suffix on a `/` boundary).
- A *test* is `test_<name>`. It must be a function defined in a file under
  `tests/` or `test/`. A leading `*` makes it a prefix-glob, so `*_surfaces`
  matches any test whose name ends in `_surfaces`, and it must match one.
- `<path>::<test>` is both at once, and the test must be defined in that file.
  This is stricter than the Standard's grammar, which has no such form.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("docs/TESTING.md", "tests/README.md")

_SKIP_DIRS = {".git", "__pycache__", ".venv", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
_SPAN = re.compile(r"`([^`\n]+)`")
_FENCE = re.compile(r"^```.*?^```", re.S | re.M)
_PATH = re.compile(r"^\S+\.(py|sh|yml)$|^\S*/\S*\.md$")
_TEST = re.compile(r"^test_\w+$|^\*\w+$")


def _tree(root: Path) -> list[str]:
    out = []
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if p.is_file() and not (set(rel.parts) & _SKIP_DIRS):
            out.append(rel.as_posix())
    return out


def _defined_tests(root: Path) -> dict[str, set[str]]:
    """Function names defined in each Python file under tests/ and test/."""
    found: dict[str, set[str]] = {}
    for d in ("tests", "test"):
        for p in (root / d).rglob("*.py") if (root / d).is_dir() else []:
            try:
                tree = ast.parse(p.read_text())
            except SyntaxError:
                continue
            names = {
                n.name
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
            }
            found[p.relative_to(root).as_posix()] = names
    return found


def _suffix_match(span: str, files) -> list[str]:
    return [f for f in files if f == span or f.endswith("/" + span)]


def citations(text: str) -> list[str]:
    """Every backtick span outside a fenced block."""
    return [m.strip() for m in _SPAN.findall(_FENCE.sub("", text))]


def check_citations(text: str, root: Path = ROOT) -> list[str]:
    """One message per citation that does not resolve. Empty means all do."""
    files = _tree(root)
    defined = _defined_tests(root)
    problems = []
    for span in citations(text):
        if "::" in span:
            left, _, right = span.partition("::")
            if not (_PATH.match(left) and _TEST.match(right) and not right.startswith("*")):
                continue
            hits = _suffix_match(left, defined)
            if not _suffix_match(left, files):
                problems.append(f"path not found: {left}")
            elif not any(right in defined[h] for h in hits):
                problems.append(f"test not defined in that file: {span}")
        elif _PATH.match(span):
            if not _suffix_match(span, files):
                problems.append(f"path not found: {span}")
        elif _TEST.match(span):
            names = set().union(*defined.values()) if defined else set()
            if span.startswith("*"):
                ok = any(fnmatch.fnmatchcase(n, span) and n.startswith("test_") for n in names)
            else:
                ok = span in names
            if not ok:
                problems.append(f"test not found: {span}")
    return problems


def uncited_test_files(text: str, root: Path = ROOT) -> list[str]:
    """Test files under tests/ that the doc never cites, by path or by `file::test`."""
    cited = set()
    for span in citations(text):
        cited.add(span.partition("::")[0])
    missing = []
    for rel in sorted(_defined_tests(root)):
        if not Path(rel).name.startswith("test_") or not rel.startswith("tests/"):
            continue
        if not any(c == rel or rel.endswith("/" + c) for c in cited):
            missing.append(rel)
    return missing


# ---- the shipped docs ----


@pytest.mark.parametrize("doc", DOCS)
def test_shipped_docs_cite_only_real_things(doc):
    text = (ROOT / doc).read_text()
    assert check_citations(text) == []


def test_testing_doc_cites_something_of_each_kind():
    # Guard against a doc (or a grammar bug) that leaves the check nothing to do.
    spans = citations((ROOT / "docs/TESTING.md").read_text())
    assert sum(1 for s in spans if _TEST.match(s.partition("::")[2] or s)) >= 40
    assert sum(1 for s in spans if _PATH.match(s.partition("::")[0])) >= 20


def test_testing_doc_cites_every_test_file():
    assert uncited_test_files((ROOT / "docs/TESTING.md").read_text()) == []


def test_tests_readme_points_at_the_testing_doc():
    assert "docs/TESTING.md" in citations((ROOT / "tests/README.md").read_text())


# ---- the check itself, on a small tree, with the known violations ----


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "autogatus").mkdir()
    (tmp_path / "tests/test_a.py").write_text(
        "def test_alpha():\n    pass\n\nclass T:\n    def test_beta_surfaces(self):\n        pass\n"
    )
    (tmp_path / "tests/test_b.py").write_text(
        "# test_only_in_a_comment\nNAME = 'test_only_in_a_string'\ndef test_gamma():\n    pass\n"
    )
    (tmp_path / "autogatus/mod.py").write_text("")
    (tmp_path / "docs/NOTES.md").write_text("")
    return tmp_path


def test_check_passes_every_form_of_a_good_citation(tree):
    text = (
        "`tests/test_a.py` `test_a.py` `autogatus/mod.py` `docs/NOTES.md` "
        "`test_alpha` `test_beta_surfaces` `*_surfaces` `test_a.py::test_alpha` "
        "`tests/test_b.py::test_gamma`"
    )
    assert check_citations(text, tree) == []


@pytest.mark.parametrize(
    "bad, fragment",
    [
        ("`tests/test_missing.py`", "path not found"),
        ("`autogatus/nope.py`", "path not found"),
        ("`docs/MISSING.md`", "path not found"),
        ("`script.sh`", "path not found"),
        ("`compose.yml`", "path not found"),
        ("`test_absent`", "test not found"),
        ("`*_never_matches`", "test not found"),
        ("`test_only_in_a_comment`", "test not found"),
        ("`test_only_in_a_string`", "test not found"),
        ("`test_a.py::test_gamma`", "test not defined in that file"),
        ("`test_a.py::test_absent`", "test not defined in that file"),
        ("`test_nofile.py::test_alpha`", "path not found"),
        ("`ests/test_a.py`", "path not found"),
    ],
)
def test_check_goes_red_on_a_bad_citation(tree, bad, fragment):
    problems = check_citations(f"Fine: `test_alpha`. Bad: {bad}.", tree)
    assert len(problems) == 1
    assert fragment in problems[0]


def test_check_reads_a_bad_citation_in_a_table_row(tree):
    text = "| Level | Test |\n|---|---|\n| 1 | `test_absent` |\n"
    assert check_citations(text, tree) == ["test not found: test_absent"]


def test_check_ignores_what_is_not_a_citation(tree):
    text = (
        "`README.md` is a .md with no slash, `some words.py` has a space, `test_` is bare, "
        "`TEST_X` is not a test, and `health` is just a word.\n\n"
        "```\n`tests/test_missing.py` inside a fence\n```\n"
    )
    assert check_citations(text, tree) == []


def test_every_test_file_check_goes_red_on_an_uncited_file(tree):
    assert uncited_test_files("`tests/test_a.py`", tree) == ["tests/test_b.py"]
    assert uncited_test_files("`test_a.py::test_alpha` `tests/test_b.py`", tree) == []
