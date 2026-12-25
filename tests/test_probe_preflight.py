"""Static probe validation and duplicate handling. No recorded model code is executed."""

import json
from typing import Any

import pytest

from ctxroute.domain import Observation
from ctxroute.orchestrator.output_validation import ProbeValidationError
from ctxroute.orchestrator.task_output import OutputProbe, TaskOutput

TASK = "Generate ccode(x) without copies and preserve the numerical result."
SETUP = """\
from demo import ccode
x = 4
expected = 2*x
def compute(text):
    return int(text.split('=')[1])
"""
SPEC = {
    "quote": "without copies",
    "output": "Final assignment",
    "defect": "Unwanted copies in generated code.",
    "expected_result": "The output must equal twice x.",
    "setup": SETUP,
    "observe": "ccode(x)",
    "expect": "'copy' not in actual and compute(actual) == expected",
}


def action(**data: Any) -> str:
    return json.dumps({"tool": "verify_output", **data})


def test_all_undefined_names_are_reported_together_and_can_be_fixed() -> None:
    draft = TaskOutput(TASK)
    bad = dict(
        SPEC,
        setup=SETUP + "def render(v): return ccode(missing(v))\n",
        observe="render(input_value)",
        expect="absent(actual) and compute(actual) == answer",
    )
    with pytest.raises(ProbeValidationError) as rejection:
        draft.proposal(action(**bad), False)
    assert set(rejection.value.issues) == {"undefined"}
    diagnostic = rejection.value.issues["undefined"]
    for name in ("missing", "input_value", "absent", "answer"):
        assert name in diagnostic
    assert not draft.evidence and not draft.probe
    assert set(draft.retained) == {"quote", "output", "defect", "expected_result"}
    assert draft.proposal(
        action(setup=SETUP, observe=SPEC["observe"], expect=SPEC["expect"]), False
    )


def test_missing_helper_and_reference_cannot_reach_a_command() -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(
            dict(SPEC, expect="defect_absent(actual) and compute(actual) == ref"), TASK
        )
    assert "defect_absent, ref" in bad.value.issues["undefined"]
    assert "expect" not in bad.value.accepted


def test_python_scopes_and_builtins_are_respected() -> None:
    setup = """\
import math as m
from demo import ccode
def render(v):
    from demo import normalize as norm
    def f(k):
        return norm(k)+offset
    return ccode(f(v))
offset = 0
rows = [m.ceil(i) for i in range(3)]
expected = tuple(rows)
def compute(text):
    result = []
    for item in text:
        result.append(int(item))
    return tuple(result)
"""
    OutputProbe.parse(
        dict(
            SPEC,
            setup=setup,
            observe="[render(v) for v in rows]",
            expect=(
                "all(int(item) == expected[i] for i, item in enumerate(actual)) "
                "and compute(actual) == expected"
            ),
        ),
        TASK,
    )


@pytest.mark.parametrize("expr", ["ccode(actual)", "ccode(missing)", "[ccode(v) for v in absent]"])
def test_observation_does_not_receive_actual_or_invent_inputs(expr: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(dict(SPEC, observe=expr), TASK)
    assert "observe" in bad.value.issues["undefined"]


@pytest.mark.parametrize(
    "body",
    [
        "def ok(text): return True",
        "ok = lambda text: True",
        "def ok(text): return not False",
        "def ok(text): return text == text",
        "def ok(text):\n    flag = True\n    return flag",
        "def ok(text): return True or 'copy' not in text",
    ],
)
def test_a_valid_numeric_check_does_not_excuse_a_constant_defect_guard(body: str) -> None:
    draft = TaskOutput(TASK)
    bad = dict(SPEC, setup=SETUP + body, expect="ok(actual) and compute(actual) == expected")
    with pytest.raises(ProbeValidationError) as error:
        draft.proposal(action(**bad), False)
    assert "constant_check" in error.value.issues
    assert "setup" not in draft.retained and "expect" in draft.retained
    assert draft.proposal(action(setup=SETUP + "def ok(text): return 'copy' not in text"), False)
    assert draft.probe and draft.probe.expect == bad["expect"]


@pytest.mark.parametrize("expr", ["expected", "42", "text", "len(text)", "x * 2"])
def test_consumer_must_derive_its_value_from_the_generated_output(expr: str) -> None:
    with pytest.raises(ProbeValidationError) as bad:
        OutputProbe.parse(
            dict(
                SPEC,
                setup=SETUP + f"def read(text): return {expr}",
                expect="read(actual) == expected",
            ),
            TASK,
        )
    assert "result" in bad.value.issues


def test_mapping_is_not_a_matrix_but_matching_mappings_are_valid() -> None:
    extra = """
from maths import Matrix
def evaluate(lines):
    env = {}
    for k, value in lines:
        env[k] = value
    return env
def read(text):
    values = evaluate(text)
    return values
"""
    spec = dict(
        SPEC,
        setup=SETUP + extra + "ref = Matrix(2, 2, [2, 3, 4, 5])\nexpected = ref",
        expect="read(actual) == expected",
    )
    with pytest.raises(ProbeValidationError, match="dictionary"):
        OutputProbe.parse(spec, TASK)
    OutputProbe.parse(dict(spec, setup=SETUP + extra + "expected = {'out': 8}"), TASK)


def test_temporary_substitutions_cannot_replace_the_reduced_outputs() -> None:
    source = (
        SETUP
        + """
from demo import cse
def emit(arg):
    temp, final = cse(arg)
    lines = [ccode(v) for k, v in temp]
    return lines
"""
    )
    incomplete = dict(SPEC, setup=source, observe="emit(x)")
    with pytest.raises(ProbeValidationError) as rejection:
        OutputProbe.parse(incomplete, TASK)
    assert set(rejection.value.issues) == {"final_output"}
    corrected = source.replace("return lines", "return lines + [ccode(v) for v in final]")
    OutputProbe.parse(dict(incomplete, setup=corrected), TASK)
    OutputProbe.parse(
        dict(SPEC, setup=source), TASK
    )  # Unused helpers do not change the observation.


def test_duplicate_static_errors_are_aggregated_and_metadata_only_fixes_are_allowed() -> None:
    draft = TaskOutput(TASK)
    with pytest.raises(ProbeValidationError):
        draft.proposal(action(**dict(SPEC, expect="missing(actual) == expected")), False, step=3)
    with pytest.raises(ProbeValidationError) as dup:
        draft.proposal(action(expect="(missing(actual) == expected) # note"), False, step=4)
    assert set(dup.value.issues) == {"duplicate_probe", "undefined"}
    assert draft.status()["duplicate_of_step"] == 3
    assert draft.proposal(action(expect=SPEC["expect"]), False, step=5)
    assert draft.status()["duplicate_of_step"] is None
    other = TaskOutput(TASK)
    with pytest.raises(ProbeValidationError):
        other.proposal(action(**dict(SPEC, quote="wrong")), False)
    assert other.proposal(action(quote=SPEC["quote"]), False, step=2)


def test_duplicate_runtime_error_is_not_executed_even_after_another_attempt() -> None:
    draft = TaskOutput(TASK)
    assert draft.proposal(action(**SPEC), False, step=1)
    original = draft.status()["code_sha256"]
    draft.observe("baseline", "", "", Observation("SyntaxError: invalid syntax", 1), 1)
    changed = dict(SPEC, setup=SETUP.replace("x = 4", "x = 5"))
    assert draft.proposal(action(**changed), False, step=2)
    assert draft.status()["code_sha256"] != original
    draft.observe("baseline", "", "", Observation("other error", 1), 2)
    same = dict(
        SPEC,
        setup="\n# comment\n" + SETUP.replace("2*x", "2 * x").replace("\n", "\r\n"),
        observe="(ccode(x))",
        expect=SPEC["expect"].replace("'", '"'),
        quote="new",
    )
    with pytest.raises(ProbeValidationError, match="SyntaxError") as error:
        draft.proposal(action(**same), False, step=3)
    assert set(error.value.issues) == {"duplicate_probe"}
    assert draft.status()["code_sha256"] == original and draft.status()["duplicate_of_step"] == 1
    assert draft.status()["quote"] == SPEC["quote"] and not draft.probe
    assert len(draft.evidence) == 2 and not draft.baseline_step
    modified = dict(SPEC, expect=SPEC["expect"].replace("'copy'", "'copy '"))
    assert draft.proposal(action(**modified), False, step=4)
    assert draft.status()["code_sha256"] != original
    assert TaskOutput(TASK).proposal(action(**SPEC), False)
