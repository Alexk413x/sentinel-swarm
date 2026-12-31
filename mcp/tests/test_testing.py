from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from swarm_ledger.testing import SUMMARY_CHARS, _parse_counts, run_tests, summarize_output

_PYTHON = f'"{sys.executable}"' if " " in sys.executable else sys.executable


def _python_command(script: str) -> str:
    return f'{_PYTHON} -c "{script}"'


def test_run_tests_ok_on_a_clean_pytest_style_pass(tmp_path: Path) -> None:
    command = _python_command("print('5 passed in 0.12s'); raise SystemExit(0)")
    result = run_tests(command, None, tmp_path)
    assert result.exit_code == 0
    assert result.passed == 5
    assert result.failed == 0
    assert result.skipped == 0
    assert result.errors == 0
    assert result.ok is True
    assert result.reason is None
    assert result.duration_ms >= 0


def test_run_tests_reports_failures_via_pytest_style_summary(tmp_path: Path) -> None:
    command = _python_command("print('1 failed, 2 passed in 0.05s'); raise SystemExit(1)")
    result = run_tests(command, None, tmp_path)
    assert result.exit_code == 1
    assert result.passed == 2
    assert result.failed == 1
    assert result.ok is False
    assert result.reason == "exit code 1"


def test_run_tests_reports_errors_via_pytest_style_summary(tmp_path: Path) -> None:
    command = _python_command("print('1 error in 0.01s'); raise SystemExit(2)")
    result = run_tests(command, None, tmp_path)
    assert result.exit_code == 2
    assert result.errors == 1
    assert result.ok is False
    assert result.reason == "exit code 2"


def test_run_tests_skipped_tests_fail_ok_with_a_skipped_reason(tmp_path: Path) -> None:
    command = _python_command("print('3 passed, 1 skipped in 0.10s'); raise SystemExit(0)")
    result = run_tests(command, None, tmp_path)
    assert result.exit_code == 0
    assert result.passed == 3
    assert result.skipped == 1
    assert result.ok is False
    assert result.reason == "1 skipped"


def test_run_tests_no_tests_ran_is_reported_by_name(tmp_path: Path) -> None:
    command = _python_command("print('no tests ran in 0.00s'); raise SystemExit(5)")
    result = run_tests(command, None, tmp_path)
    assert result.passed == 0
    assert result.ok is False
    assert result.reason == "no tests ran"


def test_run_tests_generic_fallback_when_exit_zero_and_nothing_parses(tmp_path: Path) -> None:
    command = _python_command("print('done'); raise SystemExit(0)")
    result = run_tests(command, None, tmp_path)
    assert result.exit_code == 0
    assert result.passed == 0
    assert result.failed == 0
    assert result.ok is False
    assert result.reason == "no tests ran"


def test_run_tests_parses_jest_vitest_style_summary(tmp_path: Path) -> None:
    command = _python_command(
        "print('Tests: 3 passed, 1 failed, 2 skipped, 6 total'); raise SystemExit(1)"
    )
    result = run_tests(command, None, tmp_path)
    assert result.passed == 3
    assert result.failed == 1
    assert result.skipped == 2
    assert result.ok is False
    assert result.reason == "exit code 1"


def test_run_tests_parses_go_style_ok_lines_as_a_pass(tmp_path: Path) -> None:
    command = _python_command("print('ok  \\tpkg/foo\\t0.005s'); raise SystemExit(0)")
    result = run_tests(command, None, tmp_path)
    assert result.passed == 1
    assert result.failed == 0
    assert result.skipped == 0
    assert result.ok is True
    assert result.reason is None


def test_run_tests_parses_go_style_fail_and_skip_lines(tmp_path: Path) -> None:
    command = _python_command(
        "print('ok  \\tpkg/foo\\t0.005s'); "
        "print('FAIL\\tpkg/bar\\t0.010s'); "
        "print('--- SKIP: TestBaz (0.00s)'); "
        "raise SystemExit(1)"
    )
    result = run_tests(command, None, tmp_path)
    assert result.passed == 1
    assert result.failed == 1
    assert result.skipped == 1
    assert result.ok is False
    assert result.reason == "exit code 1"


def test_run_tests_times_out(tmp_path: Path) -> None:
    command = _python_command("import time; time.sleep(2)")
    result = run_tests(command, None, tmp_path, timeout_s=1)
    assert result.exit_code == -1
    assert result.ok is False
    assert result.reason == "timed out"
    assert result.duration_ms < 3000


def test_run_tests_substitutes_target_placeholder(tmp_path: Path) -> None:
    command_template = (
        _python_command("import sys; print(sys.argv[1]); print('1 passed')") + " {target}"
    )
    result = run_tests(command_template, "tests/test_foo.py", tmp_path)
    assert "tests/test_foo.py" in result.command
    assert "tests/test_foo.py" in result.output
    assert result.passed == 1
    assert result.ok is True


def test_run_tests_quotes_a_target_containing_a_space(tmp_path: Path) -> None:
    command_template = (
        _python_command("import sys; print(sys.argv[1]); print('1 passed')") + " {target}"
    )
    result = run_tests(command_template, "my target.py", tmp_path)
    quoted = '"my target.py"' if os.name == "nt" else "'my target.py'"
    assert quoted in result.command
    assert "my target.py" in result.output
    assert result.ok is True


def test_run_tests_caps_output_at_twenty_thousand_characters(tmp_path: Path) -> None:
    command = _python_command("print('x' * 25000); print('1 passed')")
    result = run_tests(command, None, tmp_path)
    assert len(result.output) <= 20000
    assert result.output.rstrip().endswith("1 passed")
    assert result.ok is True


def test_run_tests_drops_the_placeholder_when_no_target_is_given(tmp_path: Path) -> None:
    command_template = _python_command("import sys; print(sys.argv[1:]); print('1 passed')")
    result = run_tests(command_template + " {target}", None, tmp_path)
    assert "{target}" not in result.command
    assert result.ok is True


_PYTEST_FAILURE = (
    "============================= test session starts =============================\n"
    + "collected 3 items\n\n"
    + "tests/test_a.py .FF\n\n"
    + "================================== FAILURES ===================================\n"
    + "_________________________________ test_one __________________________________\n\n"
    + "    def test_one():\n>       assert add(1, 1) == 3\nE       assert 2 == 3\n"
    + ("tests/test_a.py:5: AssertionError\n" * 400)
    + "_________________________________ test_two __________________________________\n\n"
    + "    def test_two():\n>       assert False\nE       assert False\n\n"
    + "=========================== short test summary info ===========================\n"
    + "FAILED tests/test_a.py::test_one - assert 2 == 3\n"
    + "FAILED tests/test_a.py::test_two - assert False\n"
    + "========================= 2 failed, 1 passed in 0.10s =========================\n"
)


def test_summarize_output_keeps_the_first_traceback_and_the_short_summary() -> None:
    summary = summarize_output(_PYTEST_FAILURE, ok=False)

    assert len(summary) <= SUMMARY_CHARS
    assert "test_one" in summary
    assert "assert 2 == 3" in summary
    assert "def test_two" not in summary
    assert "FAILED tests/test_a.py::test_two - assert False" in summary
    assert summary.rstrip().endswith("2 failed, 1 passed in 0.10s =========================")


def test_summarize_output_keeps_the_tail_of_a_pass_or_an_unknown_format() -> None:
    passing = "." * 5000 + "\n5 passed in 0.12s\n"
    assert summarize_output(passing, ok=True).endswith("5 passed in 0.12s\n")
    assert len(summarize_output(passing, ok=True)) <= 500

    other = "x" * 10000 + "\nFAIL\tpkg 0.1s\n"
    assert summarize_output(other, ok=False) == other[-SUMMARY_CHARS:]


def test_a_logged_line_with_counts_does_not_fail_a_green_run() -> None:
    output = (
        "1 failed attempt, retrying\n2 skipped files in the cache\n"
        "============ 5 passed in 0.12s ============\n"
    )
    counts = _parse_counts(output)
    assert (counts.passed, counts.failed, counts.skipped, counts.errors) == (5, 0, 0, 0)


def test_the_runners_summary_line_is_the_verdict_for_jest_and_vitest() -> None:
    jest = "Test Suites: 1 failed, 2 passed, 3 total\nTests:       1 failed, 5 passed, 6 total\n"
    jest_counts = _parse_counts(jest)
    assert (jest_counts.passed, jest_counts.failed) == (5, 1)
    vitest = " Test Files  1 failed | 2 passed (3)\n      Tests  3 failed | 12 passed (15)\n"
    vitest_counts = _parse_counts(vitest)
    assert (vitest_counts.passed, vitest_counts.failed) == (12, 3)


def test_output_with_no_recognised_summary_line_is_still_scanned() -> None:
    counts = _parse_counts("collected\nran 3 passed checks and 1 failed one\n")
    assert (counts.passed, counts.failed) == (3, 1)


def test_every_suite_summary_line_counts() -> None:
    output = (
        "============ 2 failed, 10 passed, 1 skipped in 1.00s ============\n"
        "============ 131 passed, 1 error in 2.00s ============\n"
    )
    counts = _parse_counts(output)
    assert (counts.passed, counts.failed, counts.skipped, counts.errors) == (141, 2, 1, 1)


def test_a_skip_in_an_earlier_suite_fails_a_run_that_exits_0(tmp_path: Path) -> None:
    suites = tmp_path / "suites.py"
    suites.write_text(
        "print('===== 10 passed, 1 skipped in 1.00s =====')\n"
        "print('===== 131 passed in 2.00s =====')\n"
    )
    result = run_tests(f'"{sys.executable}" "{suites}" {{target}}', "x", tmp_path)

    assert (result.passed, result.skipped, result.ok, result.reason) == (141, 1, False, "1 skipped")


@pytest.mark.parametrize("extra", ["2 rerun", "1 reruns", "3 subtests passed"])
def test_a_summary_line_with_plugin_counts_is_still_a_summary_line(extra: str) -> None:
    output = (
        f"===== 10 passed, 1 skipped, {extra} in 1.00s =====\n===== 131 passed in 2.00s =====\n"
    )
    counts = _parse_counts(output)
    assert (counts.passed, counts.skipped) == (141, 1)


@pytest.mark.parametrize(
    ("summary", "reason"),
    [("1 failed, 2 passed", "1 failed"), ("2 passed, 1 error", "1 errors")],
)
def test_the_refusal_names_the_count_when_the_exit_code_is_0(
    tmp_path: Path, summary: str, reason: str
) -> None:
    suite = tmp_path / "suite.py"
    suite.write_text(f"print('===== {summary} in 1.00s =====')\n")
    result = run_tests(f'"{sys.executable}" "{suite}" {{target}}', "x", tmp_path)

    assert (result.ok, result.reason) == (False, reason)
