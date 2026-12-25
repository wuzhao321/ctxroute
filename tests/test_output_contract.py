"""Distinguish public failure reports from the positive behavior a repair needs to preserve."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from ctxroute.config import ProgressConfig
from ctxroute.domain import Observation
from ctxroute.orchestrator.output_validation import ProbeValidationError
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.orchestrator.task_output import OutputProbe, TaskOutput

BAD = "tmp = x;\nout = tmp;"
TASK = (
    "ccode(x) should double x without a temporary.\r\n"
    "This gives the following output:\r\n```c\r\n"
    "tmp = x;\r\nout = tmp;\r\n```\r\n"
    "Expected output:\r\n```c\r\nout = 8;\r\n```"
)
BASE = (
    "def ccode(x): return 'out = %d;' % (2*x)\n"
    "def compute(text): return int(text.split('=')[1].strip(';'))\n"
    "x = 4\nexpected = 2*x\n"
)
WRAPPER = "def emit(t): return ccode(t)\ndef render(data): return emit(data)"
SPEC = dict(
    quote="tmp = x;",
    output="The C assignment to out",
    defect="Generated code introduces a redundant copy of x.",
    expected_result="out must contain twice x for the supplied input.",
    setup=BASE + WRAPPER,
    observe="render(x)",
    expect="'tmp' not in actual and compute(actual) == expected",
)


def proposal(data: dict[str, Any]) -> str:
    return json.dumps({"tool": "verify_output", **data})


def verify_local(tmp_path: Path, spec: OutputProbe) -> str:
    # Only fixed, trusted fixtures from this test module. Never execute recorded proposals.
    script = spec.command(TASK).split("\n", 1)[1].rsplit("\n", 1)[0]
    result = subprocess.run(
        [sys.executable, "-I", "-"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        timeout=5,
    )
    return spec.outcome(Observation(result.stdout + result.stderr, result.returncode))


@pytest.mark.parametrize("field", ["defect", "expected_result"])
def test_public_contract_requires_two_explicit_descriptions(field: str) -> None:
    missing = SPEC.copy()
    del missing[field]
    for data in [missing, {**SPEC, field: "  "}]:
        with pytest.raises(ProbeValidationError) as caught:
            OutputProbe.parse(data, TASK)
        assert set(caught.value.issues) == {field}
    spec = OutputProbe.parse(SPEC, TASK)
    modified = OutputProbe.parse({**SPEC, field: SPEC[field] + " Use x=4."}, TASK)
    assert spec.fingerprint != modified.fingerprint


@pytest.mark.parametrize("value", [SPEC["defect"], BAD, "expected final result"])
def test_repeated_symptom_or_placeholder_is_not_a_postcondition(value: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(dict(SPEC, expected_result=value), TASK)
    assert set(bad.value.issues) == {"expected_result"}


@pytest.mark.parametrize(
    "predicate",
    [
        "actual == transcript",
        "compute(actual) == transcript",
        "transcript == actual",
        f"actual == {BAD!r}",
    ],
)
def test_observed_text_is_not_an_independent_reference(predicate: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(
            dict(SPEC, setup=SPEC["setup"] + f"\ntranscript={BAD!r}", expect=predicate), TASK
        )
    assert "reported_output" in bad.value.issues
    assert not set(bad.value.issues).intersection({"quote", "producer"})
    assert ("setup" in bad.value.accepted) == ("transcript" not in predicate)
    assert ("expect" in bad.value.accepted) == (predicate == "compute(actual) == transcript")


@pytest.mark.parametrize("reference", ["transcript", repr(BAD)])
def test_copied_reference_in_a_check_helper_only_invalidates_setup(reference: str) -> None:
    setup = (
        SPEC["setup"] + f"\ntranscript = {BAD!r}\ndef ok(text): return compute(text) == {reference}"
    )
    check = TaskOutput(TASK)
    with pytest.raises(ProbeValidationError) as bad:
        check.proposal(proposal(dict(SPEC, setup=setup, expect="ok(actual)")), False)
    assert set(bad.value.issues) == {"reported_output"}
    assert set(bad.value.accepted) == set(SPEC) - {"setup"}
    corrected = SPEC["setup"] + "\ndef ok(text): return compute(text) == expected"
    assert check.proposal(proposal({"setup": corrected}), False)
    assert check.probe and check.probe.expect == "ok(actual)"


def test_negative_control_and_explicit_expected_examples_remain_usable() -> None:
    data = dict(
        SPEC,
        setup=SPEC["setup"] + f"\nbad={BAD!r}",
        expect="not (actual == bad) and compute(actual) == expected",
    )
    OutputProbe.parse(data, TASK)
    text_issue = "format_value(x) returns text.\nExpected output:\n```\ngood\n```"
    direct = dict(
        SPEC,
        quote="returns text",
        setup="from example import format_value\nx = 4",
        observe="format_value(x)",
        expect="actual == 'good'",
    )
    OutputProbe.parse(direct, text_issue)


def test_a_statement_block_reports_the_unused_reference_together_with_other_defects() -> None:
    invalid = dict(
        SPEC,
        setup=BASE + "seen = ccode(x)",
        observe="seen",
        expect="expected = 2*x\nassert 'tmp' in actual\nTrue",
    )
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse(invalid, TASK)
    problems = error.value.issues
    assert set(problems) == {"producer", "result", "setup", "expect"}
    assert "never read" in problems["result"] and "into setup" in problems["expect"]
    assert "setup" not in error.value.accepted


@pytest.mark.parametrize(
    "helper",
    [
        "def render(t): return str(t)",
        "def render(t): return 'ccode(t)'",
        "def render(t): return render(t)",
        "def render(t):\n    def unused(): return ccode(t)\n    return str(t)",
    ],
)
def test_unreachable_helper_calls_do_not_qualify(helper: str) -> None:
    setup = BASE + "def ignored(t): return ccode(t)\n" + helper
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse(dict(SPEC, setup=setup), TASK)
    assert set(error.value.issues) == {"producer"}


@pytest.mark.parametrize(
    ("wrapper", "outcome"),
    [
        (WRAPPER, "passed"),
        ("def render(t): return ccode(t+1)", "failed"),
        ("def render(t): return ccode(t) if t < 0 else 'out = 8;'", "not_run"),
        ("def render(t):\n    ccode(t)\n    return ''", "not_run"),
        ("def render(t):\n    return 'out = 8;'\n    return ccode(t)", "not_run"),
    ],
)
def test_reachable_producer_must_actually_run_during_observation(
    tmp_path: Path, wrapper: str, outcome: str
) -> None:
    spec = OutputProbe.parse(dict(SPEC, setup=BASE + wrapper), TASK)
    assert verify_local(tmp_path, spec) == outcome


def test_only_missing_fields_are_requested_and_complete_merge_is_revalidated() -> None:
    check = TaskOutput(TASK)
    tracker = ProgressTracker(ProgressConfig(task_output_verification=True))
    initial: dict[str, Any] = dict(SPEC, expect="True")
    initial.pop("quote")
    initial["quote_lines"] = [4, 4]
    with pytest.raises(ProbeValidationError):
        check.proposal(proposal(initial), False)
    status = check.status()
    assert status["quote"] == SPEC["quote"] and status["quote_lines"] == [4, 4]
    assert not check.probe and not check.evidence
    guidance = check.guidance(tracker)
    assert guidance and guidance[0] == "correct_output_assertion"
    schema, _ = json.JSONDecoder().raw_decode(guidance[1].split("Use ", 1)[1])
    assert set(schema) == {"tool", "expect"}
    # Changing a dependency invalidates the formerly accepted helper call.
    with pytest.raises(ProbeValidationError) as failed:
        check.proposal(proposal({"setup": BASE, "expect": SPEC["expect"]}), False)
    assert "producer" in failed.value.issues
    assert check.probe is None and not check.evidence
    check.proposal(proposal({"observe": "ccode(x)", "quote": "made up", "output": "wrong"}), False)
    assert check.probe == OutputProbe.parse(dict(SPEC, setup=BASE, observe="ccode(x)"), TASK)
    assert check.status()["quote_lines"] == [4, 4]
    assert set(check.status()["ignored_replacements"]) == {"quote", "output"}
    assert not check.issues


def test_bad_citation_cannot_poison_a_new_draft_or_another_task() -> None:
    check = TaskOutput(TASK)
    with pytest.raises(ProbeValidationError):
        check.proposal(proposal(dict(SPEC, quote="missing")), False)
    assert not check.status()["quote"]
    correction = proposal({"quote_lines": [4, 4]})
    assert check.proposal(correction, False)
    assert check.probe and asdict(check.probe) == SPEC
    with pytest.raises(ProbeValidationError) as error:
        TaskOutput(TASK).proposal(correction, False)
    assert {"setup", "observe", "expect", "defect", "expected_result"} <= error.value.issues.keys()


def test_full_retry_keeps_accepted_evidence_and_rejects_the_reported_output() -> None:
    check = TaskOutput(TASK)
    original = dict(
        tool="verify_output",
        quote=SPEC["quote"],
        output=SPEC["output"],
        setup=BASE + "observed = ccode(x)",
        observe="observed",
        expect="expected = 2*x\nassert 'tmp' in actual\nTrue",
    )
    with pytest.raises(ProbeValidationError) as first:
        check.proposal(proposal(original), False)
    assert set(first.value.issues) == {
        "defect",
        "expected_result",
        "producer",
        "setup",
        "expect",
        "result",
    }
    assert set(first.value.accepted) == {"quote", "output"}
    full_retry = dict(
        tool="verify_output",
        quote="a changed quotation",
        output="expected final result",
        setup=SPEC["setup"] + f"\nexpected = {BAD!r}",
        observe="render(x)",
        expect="actual == expected",
    )
    with pytest.raises(ProbeValidationError) as second:
        check.proposal(proposal(full_retry), False, step=2)
    assert set(second.value.issues) == {"defect", "expected_result", "reported_output", "result"}
    status = check.status()
    assert status["quote"] == SPEC["quote"] and status["output"] == SPEC["output"]
    assert (
        set(status["reused_fields"]) == set(status["ignored_replacements"]) == {"quote", "output"}
    )
    assert "observe" in status["retained_fields"]
    assert not check.probe and not check.evidence and not check.baseline_step


@pytest.mark.parametrize(
    "body",
    [
        "return text == expected",
        "return len(text) == 8",
        "value = text\n    return value == expected",
        "n = compute(text)\n    return 1 == 1",
    ],
)
def test_helper_cannot_disguise_text_equality_or_an_unrelated_comparison(body: str) -> None:
    data = dict(
        SPEC, setup=SPEC["setup"] + "\ndef correct(text):\n    " + body, expect="correct(actual)"
    )
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(data, TASK)
    assert "result" in bad.value.issues


def test_helper_must_run_its_comparison_before_it_can_pass(tmp_path: Path) -> None:
    data = dict(
        SPEC,
        setup=SPEC["setup"]
        + "\ndef correct(text):\n    if text: return True\n    return compute(text) == expected",
        expect="correct(actual)",
    )
    spec = OutputProbe.parse(data, TASK)
    assert verify_local(tmp_path, spec) == "not_run"
