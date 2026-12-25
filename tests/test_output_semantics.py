"""Trusted mini emitters exercise the exact sandbox script. No recorded code runs here."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ctxroute.domain import Observation
from ctxroute.orchestrator.output_validation import ProbeValidationError
from ctxroute.orchestrator.task_output import OutputProbe, TaskOutput

ISSUE = """Use ccode(expr) for the final output.
Actual output:
    cache[0] = source[0];
    cache[1] = source[1];
    out[0] = cache[0];
    out[1] = cache[1];
The temporary arrays are just copies of the inputs.
"""
SETUP = """\
def ccode(expr, assign_to):
    return 'cache[0] = source[0];\\ncache[1] = source[1];\\nout[0] = 4;\\nout[1] = 9;'
def parse(text):
    return [int(line.split('=')[1].strip(';')) for line in text.splitlines()
            if line.startswith('out[')]
inputs = [2, 3]
expected = [v * v for v in inputs]
"""
SPEC = dict(
    quote="just copies of the inputs",
    output="Generated final assignments",
    defect="The output makes redundant copies of the inputs.",
    expected_result="Each output must equal the square of the corresponding input.",
    setup=SETUP,
    observe="ccode(inputs, assign_to='out')",
    expect="parse(actual) == expected and 'cache[' not in actual",
)


def execute_fixture(folder: Path, spec: OutputProbe) -> Observation:
    program = spec.command(ISSUE).split("\n", 1)[1].rsplit("\n", 1)[0]
    proc = subprocess.run(
        [sys.executable, "-I", "-"],
        input=program,
        capture_output=True,
        text=True,
        cwd=folder,
        timeout=5,
        check=False,
    )
    return Observation(proc.stdout + proc.stderr, proc.returncode)


def test_correction_keeps_valid_fields_and_replaces_the_contradictory_goal() -> None:
    session = TaskOutput(ISSUE)
    initial = dict(
        SPEC,
        tool="verify_output",
        quote_lines=[7, 7],
        defect="The emitter is using flat indexing instead of 2D arrays.",
        expected_result="Emit cache[0][0] = source[0][0];",
        output="Assignments for temporary variables",
        expect="'cache[0][0] = source[0][0];' in actual and parse(actual) == expected",
    )
    del initial["quote"]
    with pytest.raises(ProbeValidationError) as bad:
        session.proposal(json.dumps(initial), False)
    assert set(bad.value.issues) == {"goal", "defect", "expected_result", "output"}
    assert set(bad.value.accepted) == {"quote", "setup", "observe"}
    assert not session.probe and not session.evidence
    correction = {k: SPEC[k] for k in ("defect", "expected_result", "output", "expect")}
    assert session.proposal(json.dumps(dict(correction, tool="verify_output")), False, step=2)
    assert session.probe and session.probe.quote == ISSUE.splitlines()[6]
    assert session.probe.defect == SPEC["defect"]


def test_metadata_only_correction_can_reuse_valid_code() -> None:
    session = TaskOutput(ISSUE)
    with pytest.raises(ProbeValidationError) as rejection:
        session.proposal(
            json.dumps(dict(SPEC, tool="verify_output", defect="Wrong flat indexing.")), False
        )
    assert set(rejection.value.issues) == {"defect"}
    assert session.proposal(
        json.dumps(dict(tool="verify_output", defect=SPEC["defect"])), False, step=2
    )


def test_negative_controls_and_explicit_layout_tasks_are_not_reversed() -> None:
    negative = dict(
        SPEC, expect="parse(actual)==expected and 'cache[0] = source[0];' not in actual"
    )
    OutputProbe.parse(negative, ISSUE)
    layout = ISSUE.replace("just copies of the inputs", "required. Please use 2D indexing")
    OutputProbe.parse(
        dict(
            negative,
            quote="Please use 2D indexing",
            defect="flat indexing",
            expected_result="Use two-dimensional indexing",
            expect="parse(actual)==expected and 'cache[0][0] = source[0][0];' in actual",
        ),
        layout,
    )


def test_scalar_only_assignment_parser_is_rejected_with_other_errors() -> None:
    parser = """def collect(code):
    values = {}
    for line in code.splitlines():
        lhs, rhs = line.split('=')
        if lhs == 'out':
            values['out'] = int(rhs)
    return values.get('out')
"""
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(
            dict(
                SPEC,
                setup=SETUP + parser,
                expect="collect(actual) == expected and 'cache[1] = source[1];' in actual",
            ),
            ISSUE,
        )
    assert {"parser", "goal"} <= bad.value.issues.keys()
    assert "setup" not in bad.value.accepted and "expect" not in bad.value.accepted


@pytest.mark.parametrize(
    "bad", ["None", "[]", "[4,None]", "[4]", "['4','9']", "[True, True]", "[[4],[9]]"]
)
def test_missing_or_incompatible_results_never_count_as_a_failure(tmp_path: Path, bad: str) -> None:
    # An input-dependent fallback can only be ruled out at runtime.
    setup = SETUP + f"def broken(text):\n    if text: return {bad}\n    return [0,0]\n"
    probe = OutputProbe.parse(dict(SPEC, setup=setup, expect="broken(actual)==expected"), ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs) == "not_run" and "ValueError" in obs.output
    assert ":COMPARED" not in obs.output and ":FAIL" not in obs.output


def test_no_baseline_on_short_circuit_or_unwitnessed_failure(tmp_path: Path) -> None:
    session = TaskOutput(ISSUE)
    bad = dict(
        SPEC, tool="verify_output", expect="'cache[' not in actual and parse(actual)==expected"
    )
    assert session.proposal(json.dumps(bad), False) and session.probe
    obs = execute_fixture(tmp_path, session.probe)
    assert "No result comparison" in obs.output
    assert (
        session.probe.outcome(Observation("CTXROUTE_" + session.probe.fingerprint + ":FAIL", 1))
        == "not_run"
    )
    session.observe("baseline", "", "", obs, 1)
    assert session.baseline_step is None and session.evidence[0]["outcome"] == "not_run"
    assert not session.evidence[0]["result_compared"]
    corrected = {k: SPEC[k] for k in ("setup", "observe", "expect")}
    assert session.proposal(json.dumps(dict(corrected, tool="verify_output")), False, step=2)
    assert session.probe
    session.observe("baseline", "", "", execute_fixture(tmp_path, session.probe), 2)
    assert session.baseline_step == 2 and session.evidence[-1]["result_compared"]


@pytest.mark.parametrize(("last", "outcome"), [(9, "passed"), (10, "failed")])
def test_complete_calculation_can_pass_or_fail(tmp_path: Path, last: int, outcome: str) -> None:
    setup = SETUP.replace("cache[0] = source[0];\\ncache[1] = source[1];\\n", "").replace(
        "= 9;", f"= {last};"
    )
    probe = OutputProbe.parse(dict(SPEC, setup=setup), ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs) == outcome and ":COMPARED" in obs.output


def test_comparator_calls_receive_each_operand_once(tmp_path: Path) -> None:
    # Isolate operand evaluation from the separate whole-input copy check.
    setup = (
        SETUP.replace(" = source[", " = 2 * source[")
        + """
calls = []
def once(text):
    calls.append(1)
    return parse(text)
def allclose(a,b,tol):
    return a == b and tol == 0 and len(calls) == 1
"""
    )
    probe = OutputProbe.parse(
        dict(SPEC, setup=setup, expect="allclose(once(actual), expected, tol=0)"), ISSUE
    )
    assert probe.outcome(execute_fixture(tmp_path, probe)) == "passed"


def test_one_element_cannot_verify_a_multi_assignment_result(tmp_path: Path) -> None:
    probe = OutputProbe.parse(dict(SPEC, expect="parse(actual)[0] == expected[0]"), ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs) == "not_run" and "Parse all final indices" in obs.output
    assert ":COMPARED" not in obs.output


def test_indexed_results_are_counted_across_individual_comparisons(tmp_path: Path) -> None:
    # A helper can compare elements individually if it actually reaches both of them.
    probe = OutputProbe.parse(
        dict(
            SPEC,
            expect="all(parse(actual)[i]==expected[i] for i in range(2)) and 'cache' not in actual",
        ),
        ISSUE,
    )
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs) == "failed" and ":COMPARED" in obs.output


def test_actual_transcript_must_not_be_required_even_for_non_generated_output() -> None:
    task = "export(rows) truncates a field.\nActual output:\ntruncated\nExpected output:\ncomplete"
    spec = dict(
        quote="truncates a field",
        output="Exported fields",
        defect="The value is truncated.",
        expected_result="Preserve the entire field.",
        setup="from example import export\nrows = ['complete']",
        observe="export(rows)",
        expect="'truncated' in actual and actual == 'complete'",
    )
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(spec, task)
    assert set(bad.value.issues) == {"reported_output"}
    OutputProbe.parse(dict(spec, expect="'truncated' not in actual and actual == 'complete'"), task)


def test_only_the_wrong_helper_is_rejected_and_negation_is_allowed() -> None:
    helper = "\ndef require(text): return 'cache[0][0] = source[0][0];' in text"
    spec = dict(SPEC, setup=SETUP + helper, expect="parse(actual)==expected and require(actual)")
    with pytest.raises(ProbeValidationError) as err:
        OutputProbe.parse(spec, ISSUE)
    assert "goal" in err.value.issues
    assert set(err.value.accepted) == set(spec) - {"setup"}
    OutputProbe.parse(dict(spec, expect="parse(actual)==expected and not require(actual)"), ISSUE)
    OutputProbe.parse(dict(spec, setup=SETUP + helper.replace(" in text", " not in text")), ISSUE)


@pytest.mark.parametrize("sep", ["; ", "\n", "\r\n"])
def test_inline_assignment_prefix_is_validated_and_deduplicated(sep: str) -> None:
    expect = sep.join(
        ("text = actual", "answer = parse(text)", "answer == expected and 'cache[' not in text")
    )
    session = TaskOutput(ISSUE)
    proposal = {**SPEC, "tool": "verify_output", "expect": expect}
    assert session.proposal(json.dumps(proposal), False)
    assert session.probe and session.status()["expect_normalized"]
    assert session.probe.expect == SPEC["expect"]
    assert session.status()["copy_widths"] == [2]
    assert session.status()["name_guards_replaced"] == 1
    session.observe("baseline", "", "", Observation("consumer error", 1), 1)
    with pytest.raises(ProbeValidationError) as bad:
        same = SPEC["expect"] + " and not 'cache[' in actual"
        session.proposal(json.dumps(dict(SPEC, expect=same, tool="verify_output")), False, step=2)
    assert set(bad.value.issues) == {"duplicate_probe"} and session.duplicate_of == 1


@pytest.mark.parametrize(
    "draft",
    [
        "actual = parse(actual); actual == expected",
        "expected = parse(actual); expected == inputs",
        "m = parse(actual); m == expected and m != inputs",
        "m = parse(actual); 'bad' not in actual and m == expected",
        "a, b = actual; parse(actual) == expected",
        "a = b = actual; parse(b) == expected",
        "a = actual; parse(actual) == expected",
        "a = actual; all(a == v for a, v in []) and parse(a) == expected",
        "a = actual; a = parse(a); a == expected",
        "f(); parse(actual) == expected",
        "assert parse(actual) == expected",
        "(m := parse(actual)) == expected",
    ],
)
def test_ambiguous_assignments_remain_format_errors(draft: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(dict(SPEC, expect=draft), ISSUE)
    assert "expect" in bad.value.issues and "expect" not in bad.value.accepted


@pytest.mark.parametrize(
    ("draft", "issue"),
    [
        ("m = missing(actual); m == expected", "undefined"),
        ("m = len(actual); m == 1", "result"),
        ("a = actual; parse(a) == expected and True", "constant_check"),
    ],
)
def test_inlined_code_gets_all_preflight_checks(draft: str, issue: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(dict(SPEC, expect=draft), ISSUE)
    assert issue in bad.value.issues


@pytest.mark.parametrize(
    ("body", "redundant"),
    [
        ("renamed[1]=other[1]; renamed [ 0 ] = other [0];", True),
        ("tmp[0][0]=in1[0][0]; tmp[0][1]=in1[0][1];", True),
        ("s = source[0]; moved[0] = s; moved[1] = source[1];", True),
        ("cache[1] = source[1];", False),
        ("cache[0]=source[1]; cache[1]=source[0];", False),
        ("cache[0]=source[0]*2; cache[1]=source[1]*2;", False),
        ("cache[0]=source[0]; cache[1]=source[1]; cache[1]=7;", False),
        ("cache[0]=source[0]; cache[1]=different[1];", False),
        ("cache = source[1]; another = source[0];", False),
        ("/* cache[0]=source[0]; cache[1]=source[1]; */", False),
    ],
)
def test_indexed_copy_check_is_independent_of_names(
    tmp_path: Path, body: str, redundant: bool
) -> None:
    setup = SETUP.replace(r"cache[0] = source[0];\ncache[1] = source[1];", body)
    draft = "t=actual; value=parse(t); value == expected and 'cache[' not in t"
    probe = OutputProbe.parse(dict(SPEC, setup=setup, expect=draft), ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs, ISSUE) == ("failed" if redundant else "passed")
    assert (":COPIES" if redundant else ":COPY_FREE") in obs.output
    assert ":COMPARED" in obs.output


def test_copy_witness_is_required_even_with_a_numeric_only_proposal(tmp_path: Path) -> None:
    probe = OutputProbe.parse(dict(SPEC, expect="parse(actual)==expected"), ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs, ISSUE) == "failed" and "('cache', 'source', 2)" in obs.output
    marker = "CTXROUTE_" + probe.fingerprint
    missing = Observation(f"{marker}:COMPARED\n{marker}:PASS", 0)
    assert probe.outcome(missing, ISSUE) == probe.outcome(missing) == "not_run"
    assert probe.command() == probe.command(ISSUE)
    assert probe.outcome(Observation(f"{marker}:COPIES\n" + missing.output, 0), ISSUE) == "not_run"


def test_copy_guard_does_not_erase_other_conditions_or_apply_to_layout_issues(
    tmp_path: Path,
) -> None:
    setup = SETUP.replace(" = source[", " = 2 * source[")
    spec = dict(SPEC, setup=setup, expect=SPEC["expect"] + " and 'out[' not in actual")
    probe = OutputProbe.parse(spec, ISSUE)
    obs = execute_fixture(tmp_path, probe)
    assert probe.outcome(obs, ISSUE) == "failed" and ":COPY_FREE" in obs.output
    layout = ISSUE.replace("just copies of the inputs", "required")
    generic = OutputProbe.parse(dict(SPEC, quote="required"), layout)
    assert "_ctx_copies" not in generic.command(layout) and "'cache['" in generic.command(layout)
