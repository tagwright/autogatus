"""The release check reads LAST-RUN's results, not only its sha.

The harness writes LAST-RUN even when a scenario failed, so a failed run's file
must be refused, and each refusal must name the scenario that did not pass.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "test" / "integration" / "check_last_run.py"
sys.path.insert(0, str(SCRIPT.parent))

import check_last_run  # noqa: E402

HEAD = "sha: 2b0ee2e346468d0dcef1c18162771fcfb323f241\ndate: 2026-10-07\n\n"


def _file(*lines: str) -> str:
    return HEAD + "operator_run:\n" + "".join(f"  {ln}\n" for ln in lines)


def _run(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    f = tmp_path / "LAST-RUN"
    f.write_text(text)
    return subprocess.run([sys.executable, str(SCRIPT), str(f)], capture_output=True, text=True)


def test_release_check_accepts_a_full_pass(tmp_path):
    r = _run(tmp_path, _file("H1: pass  # a", "H2: pass  # b", "H3: pass"))
    assert r.returncode == 0
    assert r.stdout == ""


def test_release_check_refuses_a_fail_and_names_it_and_the_unrun(tmp_path):
    r = _run(tmp_path, _file("H1: pass  # a", "H2: FAIL  # b", "H3: not run  # c"))
    assert r.returncode == 1
    assert "::error::scenario H2 reads 'FAIL'" in r.stdout
    assert "::error::scenario H3 reads 'not run'" in r.stdout
    assert "H1" not in r.stdout


def test_release_check_refuses_a_not_run_alone(tmp_path):
    r = _run(tmp_path, _file("H1: pass", "H2: not run  # b"))
    assert r.returncode == 1
    assert "scenario H2 reads 'not run'" in r.stdout


def test_release_check_refuses_an_empty_section(tmp_path):
    r = _run(tmp_path, HEAD + "operator_run:\n")
    assert r.returncode == 1
    assert "::error::" in r.stdout
    assert "no scenario lines" in r.stdout


def test_release_check_refuses_a_file_with_no_section(tmp_path):
    r = _run(tmp_path, HEAD)
    assert r.returncode == 1
    assert "no scenario lines" in r.stdout


def test_release_check_ignores_lines_outside_the_section():
    text = "gatus: x\n  H9: FAIL\n\noperator_run:\n  H1: pass\nother:\n  H2: FAIL\n"
    assert check_last_run.check(text) == []


@pytest.mark.parametrize("value", ["passed", "PASS", "pass?"])
def test_release_check_accepts_only_the_exact_word_pass(value):
    errs = check_last_run.check(_file(f"H1: {value}"))
    assert len(errs) == 1 and "scenario H1" in errs[0]


def test_release_check_accepts_the_committed_last_run_shape():
    text = (ROOT / "test" / "integration" / "LAST-RUN").read_text()
    assert check_last_run.check(text) == []
