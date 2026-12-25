"""Offline diagnostic replays must fail closed on mismatches and untrusted outputs."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_historical_command_is_never_run_and_block_is_checked(tmp_path: Path) -> None:
    folder = tmp_path / "runs" / "case"
    artifacts = folder / "artifacts"
    artifacts.mkdir(parents=True)
    (folder / "config.json").write_bytes(
        (ROOT / "configs/variants/A2-end-to-end.yaml").read_bytes()
    )
    task = dict(instance_id="case", repo="example", base_commit="base", problem_statement="f(x)")
    (folder / "task.json").write_text(json.dumps(task))
    artifact = hashlib.sha256(b"public result").hexdigest()
    output = artifacts / f"{artifact}.txt"
    output.write_bytes(b"public result")
    commands = ["python -c 'print(f(x))'", "echo unexpected > marker"]
    rows = [
        {
            "step": step,
            "seed": 1,
            "executed": True,
            "tool": "bash",
            "command": command,
            "model_response": json.dumps(dict(tool="bash", command=command)),
            "progress": {"next_priority": "identify_output"},
            "artifact_id": artifact,
            "exit_code": 0,
            "patch_sha256_after": hashlib.sha256(b"").hexdigest(),
            "patch_present_after": False,
        }
        for step, command in enumerate(commands, 1)
    ]
    (folder / "traces.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    manifest = {
        str(f.relative_to(tmp_path)): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in folder.iterdir()
        if f.is_file()
    }
    (tmp_path / "EVIDENCE.json").write_text(json.dumps(manifest))
    args = [
        sys.executable,
        str(ROOT / "scripts/replay_validation.py"),
        str(folder),
        "--through",
        "2",
        "--expect-block",
    ]

    def run(expected: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*args, expected], cwd=tmp_path, capture_output=True, text=True)

    success = run("output_assertion_required")
    assert success.returncode == 0, success.stderr
    assert json.loads(success.stdout)["matched_observations"] == 1
    wrong_block = run("repeated_action_blocked")
    assert wrong_block.returncode and "Expected repeated_action_blocked" in wrong_block.stderr
    output.write_bytes(b"tampered")
    corrupted = run("output_assertion_required")
    assert corrupted.returncode and "Inconsistent historical observation" in corrupted.stderr
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("executed", [False, True])
def test_recorded_rejections_replay_all_issues_and_check_delivery(
    tmp_path: Path, executed: bool
) -> None:
    folder = tmp_path / "runs" / "rejections"
    folder.mkdir(parents=True)
    (folder / "config.json").write_bytes(
        (ROOT / "configs/variants/A2-end-to-end.yaml").read_bytes()
    )
    task = dict(
        instance_id="case",
        repo="example",
        base_commit="base",
        problem_statement="ccode(x)\r\nReturn the final assignment.",
    )
    (folder / "task.json").write_text(json.dumps(task))
    proposals = [
        json.dumps(
            dict(
                tool="verify_output",
                quote=quote,
                output="Output assignment",
                defect="Temporary copies are emitted.",
                expected_result="Reading the assignment must give x.",
                setup="open('marker', 'w')",
                observe="substitutions",
                expect="not copies",
            )
        )
        for quote in ("Return final assignment.", "ccode(x)\nReturn the final assignment.")
    ]
    rows = [
        dict(
            step=i,
            seed=1,
            executed=False,
            tool=None,
            error_type="format_error",
            validation_error="Quote the original issue verbatim",
            model_response=raw,
            progress={"next_priority": "identify_output"},
        )
        for i, raw in enumerate(proposals, 1)
    ]
    if executed:
        artifact = hashlib.sha256(b"NameError").hexdigest()
        (folder / "artifacts").mkdir()
        (folder / "artifacts" / f"{artifact}.txt").write_bytes(b"NameError")
        rows[-1].update(
            executed=True,
            output_phase="baseline",
            tool="bash",
            command="touch marker",
            exit_code=1,
            artifact_id=artifact,
            error_type="tool_error",
            patch_sha256_after=hashlib.sha256(b"").hexdigest(),
            patch_present_after=False,
        )
    (folder / "traces.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    manifest = {
        str(f.relative_to(tmp_path)): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in folder.iterdir()
        if f.is_file()
    }
    (tmp_path / "EVIDENCE.json").write_text(json.dumps(manifest))
    args = [
        sys.executable,
        str(ROOT / "scripts/replay_validation.py"),
        str(folder),
        "--through",
        "2",
        "--expect-issues",
        "quote,producer,actual,result,undefined",
        "--expect-issues",
        "producer,actual,result,undefined,duplicate_probe",
    ]
    if executed:
        args[3:3] = ["--expect-block", "output_assertion"]
    run = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, check=True)
    replay = json.loads(run.stdout)
    assert replay["replay_termination"] == "format_failure"
    assert replay["new_priorities"] == ["identify_output", "correct_output_assertion"]
    assert replay["matched_observations"] == replay["external_requests"] == 0
    assert replay["fee_usd"] == "0"
    first, second = replay["assertion_rejections"]
    assert second["duplicate_of_step"] == 1
    assert first["code_sha256"] == second["code_sha256"]
    assert first["delivered_to_next_request"] and second["delivered_to_next_request"] is None
    assert first["raw_proposal_sha256"] == hashlib.sha256(proposals[0].encode()).hexdigest()
    wrong = subprocess.run([*args[:-1], "quote"], cwd=tmp_path, capture_output=True, text=True)
    assert wrong.returncode and "Unexpected assertion defects" in wrong.stderr
    assert not (tmp_path / "marker").exists()


def test_recovered_probe_preview_never_executes_or_invents_an_observation(tmp_path: Path) -> None:
    folder = tmp_path / "runs" / "preview"
    folder.mkdir(parents=True)
    (folder / "config.json").write_bytes(
        (ROOT / "configs/variants/A2-end-to-end.yaml").read_bytes()
    )
    issue = "export(x) loses the last column"
    task = dict(instance_id="case", repo="example", base_commit="base", problem_statement=issue)
    (folder / "task.json").write_text(json.dumps(task))
    raw = json.dumps(
        dict(
            tool="verify_output",
            quote=issue,
            output="The exported row",
            defect="One column is lost",
            expected_result="The row preserves both values",
            setup="open('marker', 'w')\nfrom example import export\nrow = [1,2]",
            observe="export(row)",
            expect="data = actual; data == row",
        )
    )
    row = dict(
        step=1,
        seed=1,
        executed=False,
        tool=None,
        error_type="format_error",
        output_issues={"expect": "One expression only"},
        model_response=raw,
        progress={"next_priority": "identify_output"},
    )
    (folder / "traces.jsonl").write_text(json.dumps(row) + "\n")
    manifest = {
        str(f.relative_to(tmp_path)): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in folder.iterdir()
    }
    (tmp_path / "EVIDENCE.json").write_text(json.dumps(manifest))
    args = [
        sys.executable,
        str(ROOT / "scripts/replay_validation.py"),
        str(folder),
        "--through",
        "1",
    ]
    run = subprocess.run(
        [*args, "--expect-ready"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    report = json.loads(run.stdout)
    preview = report["proposal_preview"]
    assert preview["expect_normalized"] and preview["outcome"] == "not_run"
    assert preview["raw_proposal_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert report["matched_observations"] == 0 and not report["last_executed"]
    assert report["external_requests"] == 0 and report["fee_usd"] == "0"
    strict = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True)
    assert strict.returncode and not (tmp_path / "marker").exists()
