"""Replay a recorded action prefix through Engine, without running a shell or a provider.

Only for diagnostic traces ending before any submission or automatic job. Stop at the
first newly blocked action. A diff identifier stands in for each distinct nonempty
patch, preserving equality and emptiness only. Never use this to judge a patch.
"""

import argparse
import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ctxroute.config import ArmConfig
from ctxroute.domain import ModelRequest, ModelResponse, Observation, Task
from ctxroute.models.base import ModelFailure
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.writer import RunWriter


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RecordedModel(ScriptedModel):
    ended = False

    def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            return super().complete(request)
        except StopIteration:
            self.ended = True
            raise ModelFailure("End of recorded prefix") from None


class RecordedSandbox(FakeSandbox):
    """Supply only the matching historical result, never execute a recorded command."""

    def __init__(self, rows: list[dict[str, Any]], outputs: dict[str, str], *, preview: bool):
        super().__init__()
        self.rows = iter(row for row in rows if row["executed"])
        self.outputs = outputs
        self.preview = preview
        self.captured: str | None = None

    def execute(self, handle: str, command: str, timeout: float) -> Observation:
        row = next(self.rows, None)
        if row is None and self.preview and self.captured is None and handle in self.active:
            self.captured = digest(command.encode())
            return Observation("Offline preview only. No recorded observation.", 1)
        if not row or handle not in self.active or row["command"] != command:
            raise ValueError("Replay diverged from recorded commands")
        self.commands.append(command)
        self.patch_text = row["patch_sha256_after"] if row["patch_present_after"] else ""
        return Observation(self.outputs[row["artifact_id"]], row["exit_code"])


def replay(
    folder: Path,
    through: int,
    *,
    detect_cycles: bool,
    expect_block: str | None = None,
    expect_issues: list[str] | None = None,
    expect_ready: bool = False,
) -> dict[str, Any]:
    archive = folder.parent.parent
    index = json.loads((archive / "EVIDENCE.json").read_bytes())
    for name in ("task.json", "config.json", "traces.jsonl"):
        path = folder / name
        local = str(path.relative_to(archive))
        # Older evidence indexes stored repository-relative paths and, in some
        # archives, a nested hash and byte count per file.
        key = str(Path("results/analysis") / archive.name / local)
        if "artifacts" in index:
            expected = index["artifacts"][key]["sha256"]
        elif "files" in index:
            expected = index["files"][key]
        else:
            expected = index[local]
        if digest(path.read_bytes()) != expected:
            raise ValueError(f"Recorded {name} checksum mismatch")
    task = Task(**json.loads((folder / "task.json").read_bytes()))
    cfg = ArmConfig.load(folder / "config.json")
    rows = [json.loads(line) for line in (folder / "traces.jsonl").read_text().splitlines()]
    if not 1 <= through <= len(rows):
        raise ValueError("Choose an existing action as the last replay step")
    outputs: dict[str, str] = {}
    for n, row in enumerate(rows, 1):
        if n == len(rows) and n > through and row["tool"] == "submit":
            continue
        if row["step"] != n or row["tool"] not in ("bash", None) or "model_response" not in row:
            raise ValueError("Expected a contiguous diagnostic action trace")
        if not row["executed"]:
            continue
        artifact, patch = row["artifact_id"], row["patch_sha256_after"]
        if not all(re.fullmatch("[0-9a-f]{64}", key) for key in (artifact, patch)):
            raise ValueError("Missing command or patch evidence")
        raw = (folder / "artifacts" / f"{artifact}.txt").read_bytes()
        if digest(raw) != artifact or row["patch_present_after"] != (patch != digest(b"")):
            raise ValueError("Inconsistent historical observation")
        outputs[artifact] = raw.decode()

    # Keep the original step budget. Exhaust the tape at the first intervention
    # rather than treating later history as a response to new guidance.
    if detect_cycles:
        cfg = replace(cfg, progress=replace(cfg.progress, detect_edit_cycles=True))
    prefix = rows[:through]
    model = RecordedModel([r["model_response"] for r in prefix])
    if expect_ready and (
        expect_block or prefix[-1]["executed"] or not prefix[-1].get("output_issues")
    ):
        raise ValueError("Preview requires a final rejected assertion without --expect-block")
    sandbox = RecordedSandbox(prefix, outputs, preview=expect_ready)
    with TemporaryDirectory() as tmp:
        writer = RunWriter(Path(tmp), "replay", {"kind": "offline_prefix_only"})
        result = Engine(cfg, model, sandbox, writer, model_attempts=1).run(task, rows[0]["seed"])
        events = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    expected_end = "model_failure" if model.ended else "stagnation"
    if not model.ended and (
        prefix[-1].get("error_type") == "format_error" or expect_block == "output_assertion"
    ):
        expected_end = "format_failure"
    if (
        result.state.termination not in (expected_end, "step_limit")
        or sandbox.active
        or result.state.accounted_cost != 0
    ):
        raise ValueError(f"Unexpected replay termination: {result.state.termination}")
    for old, new in zip(prefix, events, strict=True):
        if old["step"] != new["step"] or old["model_response"] != new["model_response"]:
            raise ValueError("Action order changed")
        if old["step"] == through and expect_ready:
            if (
                new.get("output_phase") != "baseline"
                or not new.get("command")
                or digest(new["command"].encode()) != sandbox.captured
                or new["output_evidence"]["outcome"] != "not_run"
                or new["task_output"]["baseline_step"] is not None
            ):
                raise ValueError("Expected a new unexecuted baseline proposal")
            continue
        if old["step"] == through and expect_block:
            if expect_block == "output_assertion":
                # A newly rejected proposal never creates a command. Match
                # the original response above and require a diagnostic instead.
                if not (
                    old["executed"]
                    and old.get("output_phase") == "baseline"
                    and new.get("output_issues")
                    and new.get("command") is None
                    and new.get("exit_code") is None
                ):
                    raise ValueError(f"Expected a rejected baseline at step {through}")
                continue
            if (
                not old["executed"]
                or new["executed"]
                or new["error_type"] != expect_block
                or new.get("exit_code") is not None
                or old["command"] != new.get("command")
            ):
                raise ValueError(f"Expected {expect_block} before execution of action {through}")
            continue
        for key in ("executed", "command", "exit_code", "artifact_id", "error_type"):
            if old.get(key) != new.get(key):
                raise ValueError(f"Earlier divergence at step {old['step']} in {key}")
        if old["executed"]:
            token = old["patch_sha256_after"] if old["patch_present_after"] else ""
            if digest(token.encode()) != new["patch_sha256_after"]:
                raise ValueError("Diff identity mismatch")

    # The recorded continuation is fixed. Check what the Engine sent to
    # the next action request, without attributing that response to our prompt.
    requests = [r for r in model.requests if r.purpose == "action"]
    rejections: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        issues = event.get("output_issues")
        if not issues:
            continue
        if (
            event["executed"]
            or event["error_type"] != "format_error"
            or event.get("validation_kind") != "output_assertion"
        ):
            raise ValueError("An invalid assertion reached execution")
        delivered = None
        if index + 1 < len(events):
            prompt = requests[index + 1].messages[-1]["content"]
            _, header, tail = prompt.rpartition("\nNEXT ACTION ")
            guidance = tail.partition("\n")[2]
            if guidance.startswith("{"):
                guidance = json.loads(guidance)["guidance"]
            delivered = bool(header) and all(
                f"[{key}] {message}" in guidance for key, message in issues.items()
            )
            if not delivered:
                raise ValueError("Incomplete assertion feedback in the next request")
        draft = event["task_output"]
        if "quote" in draft["reused_fields"]:
            prior = json.loads(event["progress"]["task_output"])
            if any(prior[k] != draft[k] for k in ("quote", "quote_lines")):
                raise ValueError("An accepted citation was changed during correction")
        rejections.append(
            {
                "step": event["step"],
                "code_sha256": draft["code_sha256"],
                "duplicate_of_step": draft["duplicate_of_step"],
                "retained_fields": draft["retained_fields"],
                "reused_fields": draft["reused_fields"],
                "ignored_replacements": draft["ignored_replacements"],
                "quote_sha256": digest(draft["quote"].encode()) if draft["quote"] else None,
                "raw_proposal_sha256": digest(event["model_response"].encode()),
                "recorded_error": prefix[index].get("validation_error"),
                "validation_kind": event["validation_kind"],
                "issues": issues,
                "format_failures": event["format_failures"],
                "correction_progress": event["correction_progress"],
                "delivered_to_next_request": delivered,
            }
        )
    if expect_issues is not None:
        actual = [set(rejection["issues"]) for rejection in rejections]
        if actual != [set(group.split(",")) for group in expect_issues]:
            raise ValueError(f"Unexpected assertion defects: {actual}")

    last = events[-1]
    preview = None
    if expect_ready:
        draft = last["task_output"]
        preview = {
            "command_sha256": sandbox.captured,
            "raw_proposal_sha256": digest(last["model_response"].encode()),
            "outcome": "not_run",
            "expect_normalized": draft["expect_normalized"],
            "copy_widths": draft["copy_widths"],
            "name_guards_replaced": draft["name_guards_replaced"],
            "reused_fields": draft["reused_fields"],
            "format_failures": last["format_failures"],
            "correction_progress": last["correction_progress"],
        }
    return {
        "replay_termination": result.state.termination,
        "assertion_rejections": rejections,
        "kind": "fixed_actions_with_diff_identity_only",
        "trace_sha256": digest((folder / "traces.jsonl").read_bytes()),
        "recorded_actions": len(rows),
        "recorded_outputs_verified": sum(r.get("executed") is True for r in rows),
        "through": through,
        "matched_observations": len(sandbox.commands),
        "detect_edit_cycles": getattr(cfg.progress, "detect_edit_cycles", False),
        "edit_cycle_steps": last.get("edit_cycle_steps"),
        "assertion_checkpoint": last.get("task_output", {}).get("assertion_checkpoint"),
        "task_output_verification": cfg.progress.task_output_verification,
        "old_priorities": [r["progress"]["next_priority"] for r in prefix],
        "new_priorities": [r["progress"]["next_priority"] for r in events],
        "last_guidance": last["progress"]["next_action"],
        "proposal_preview": preview,
        "last_error": None if expect_ready else last["error_type"],
        "last_executed": last["executed"] and not expect_ready,
        "external_requests": 0,
        "fee_usd": str(result.state.accounted_cost),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--through", type=int, required=True)
    parser.add_argument("--detect-cycles", action="store_true")
    parser.add_argument(
        "--expect-ready",
        action="store_true",
        help="Preview a formerly rejected final probe without executing or grading it",
    )
    parser.add_argument(
        "--expect-block",
        choices=["output_assertion_required", "repeated_action_blocked", "output_assertion"],
    )
    parser.add_argument(
        "--expect-issues",
        action="append",
        metavar="CODE,CODE",
        help="Expected defects for one rejected output proposal, repeat in rejection order",
    )
    args = parser.parse_args()
    result = replay(
        args.run,
        args.through,
        detect_cycles=args.detect_cycles,
        expect_block=args.expect_block,
        expect_issues=args.expect_issues,
        expect_ready=args.expect_ready,
    )
    print(json.dumps(result, indent=2))
