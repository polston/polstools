"""Command-line interface for checkpoint replay comparisons (`bin/retro-eval-replay`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .checkpoint_replay import (
    PLUGIN_ROOT,
    aggregate_replay,
    blind_outputs,
    build_score_packets,
    build_synthetic_pre_goal_demo,
    build_synthetic_pre_plan_demo,
    discover_skill_revisions,
    extract_checkpoint_from_transcript,
    parse_alternative_spec,
    prepare_replay,
    reconstruct_replay,
    summarize_replay_suite,
)


def _cmd_extract(args) -> int:
    ctx_files = []
    for raw in args.context_file or []:
        p = Path(raw).resolve()
        ctx_files.append({"name": p.name, "path": str(p)})
    cp = extract_checkpoint_from_transcript(
        args.transcript,
        output_path=args.output,
        source=args.source,
        before_turn=args.before_turn,
        stage=args.stage,
        workspace_revision=args.workspace_revision,
        available_tools=list(args.tool or []),
        constraints=list(args.constraint or []),
        context_files=ctx_files,
        checkpoint_id=args.checkpoint_id,
    )
    print(
        json.dumps(
            {
                "checkpoint_file": str(Path(args.output).resolve()),
                "checkpoint_id": cp["checkpoint_id"],
                "checkpoint_sha256": cp["checkpoint_sha256"],
                "source_harness": cp["source_harness"],
                "cutoff_turn_index": cp["cutoff_turn_index"],
                "excluded_later_turns": cp["excluded_later_turns"],
                "data_classification": cp["data_classification"],
            },
            indent=2,
        )
    )
    return 0


def _cmd_demo(args) -> int:
    stage = getattr(args, "stage", "goal") or "goal"
    if stage == "plan":
        cp = build_synthetic_pre_plan_demo(output_path=args.output)
    else:
        cp = build_synthetic_pre_goal_demo(output_path=args.output)
    out = {
        "checkpoint_id": cp["checkpoint_id"],
        "checkpoint_sha256": cp["checkpoint_sha256"],
        "stage": cp["stage"],
        "data_classification": cp["data_classification"],
        "criteria": [c["id"] for c in cp["evaluation_criteria"]],
    }
    if args.output is not None:
        out["checkpoint_file"] = str(Path(args.output).resolve())
    print(json.dumps(out, indent=2))
    return 0


def _cmd_list_revisions(args) -> int:
    repo = args.repo_root.resolve() if args.repo_root else PLUGIN_ROOT.parents[1]
    revs = discover_skill_revisions(repo, args.skill, limit=args.limit)
    print(json.dumps({"skill": args.skill, "count": len(revs), "revisions": revs}, indent=2))
    return 0


def _cmd_prepare(args) -> int:
    alts = [parse_alternative_spec(raw) for raw in args.alternative] if args.alternative else None
    result = prepare_replay(
        checkpoint_path=args.checkpoint,
        work_dir=args.work_dir,
        skill_name=args.skill,
        alternatives=alts,
        trials=args.trials,
        harness=args.harness,
        model=args.model,
        plugin_root=args.plugin_root,
        repo_root=args.repo_root,
        workflow_mode=args.workflow_mode,
        run_id=args.run_id,
        materialize_workspace=args.materialize_workspace,
    )
    print(json.dumps(result, indent=2))
    return 0


def _cmd_reconstruct(args) -> int:
    result = reconstruct_replay(
        run_spec_path=args.run_spec,
        work_dir=args.work_dir,
        plugin_root=args.plugin_root,
        repo_root=args.repo_root,
        checkpoint_override=args.checkpoint,
        run_id=args.run_id,
    )
    print(json.dumps(result, indent=2))
    return 0


def _cmd_blind(args) -> int:
    rc, payload = blind_outputs(
        run_dir=args.run_dir,
        seed=args.seed,
        strip_leaks=args.strip_leaks,
    )
    print(json.dumps(payload, indent=2))
    return rc


def _cmd_score_packets(args) -> int:
    result = build_score_packets(
        run_dir=args.run_dir,
        judges=args.judges,
        inline=args.inline,
        seed=args.seed,
    )
    print(json.dumps(result, indent=2))
    return 0


def _cmd_aggregate(args) -> int:
    report = aggregate_replay(
        run_dir=args.run_dir,
        responses_file=args.responses_file,
    )
    print(json.dumps(report, indent=2))
    return 0


def _cmd_summarize_suite(args) -> int:
    receipt = summarize_replay_suite(
        report_paths=list(args.report or []),
        baseline_id=args.baseline_id,
        candidate_id=args.candidate_id,
        output_path=args.output,
    )
    print(json.dumps(receipt, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="retro-eval-replay",
        description="Replay frozen session checkpoints across prompts, harnesses, and Git skill revisions.",
        formatter_class=fmt,
        epilog=(
            "Typical workflow:\n"
            "  1. demo-checkpoint --output <tmp>/cp.json   (or extract-checkpoint --transcript <file> --output <tmp>/cp.json)\n"
            "  2. prepare --checkpoint <tmp>/cp.json --work-dir <tmp>/runs --skill writing-goals \\\n"
            "       --alternative default --alternative installed --alternative git:1.23.3 --trials 2\n"
            "  3. Run each packet in worker-packets.json via isolated subagents\n"
            "  4. blind --run-dir <run-dir> && score-packets --run-dir <run-dir> --judges 2\n"
            "  5. Run each judge prompt in judge-packets.json via cold blinded subagents\n"
            "  6. aggregate --run-dir <run-dir> --responses-file <run-dir>/responses.json\n"
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract-checkpoint", help="Freeze a pre-decision checkpoint from a local transcript.")
    p_ext.add_argument("--transcript", type=Path, required=True, help="Local Claude, Codex, or Antigravity JSONL transcript.")
    p_ext.add_argument("--output", type=Path, required=True, help="External output path (must be outside every Git repo).")
    p_ext.add_argument("--source", default="auto", choices=("auto", "claude", "codex", "antigravity"))
    p_ext.add_argument("--before-turn", type=int, help="1-based turn index to cut strictly before (default: auto before first draft).")
    p_ext.add_argument("--stage", default="goal", help="Target stage name (default: goal).")
    p_ext.add_argument("--workspace-revision", help="Optional Git commit SHA freezing workspace state.")
    p_ext.add_argument("--tool", action="append", default=[], help="Available tool name (repeatable).")
    p_ext.add_argument("--constraint", action="append", default=[], help="Constraint active at checkpoint (repeatable).")
    p_ext.add_argument("--context-file", action="append", default=[], help="Context file active at checkpoint (repeatable).")
    p_ext.add_argument("--checkpoint-id", help="Optional stable checkpoint identifier.")

    p_demo = sub.add_parser("demo-checkpoint", help="Write a built-in public synthetic demo checkpoint.")
    p_demo.add_argument("--stage", choices=("goal", "plan"), default="goal", help="Demo checkpoint stage (default: goal).")
    p_demo.add_argument("--output", type=Path, help="Output JSON path for the synthetic checkpoint.")

    p_rev = sub.add_parser("list-revisions", help="Discover historical Git revisions of a skill.")
    p_rev.add_argument("--skill", required=True, help="Skill directory name under plugins/p/skills/.")
    p_rev.add_argument("--repo-root", type=Path, help="Git repository root (default: plugin checkout).")
    p_rev.add_argument("--limit", type=int, default=25, help="Maximum commits to list (default: 25).")

    p_prep = sub.add_parser("prepare", help="Materialize alternatives and emit run-spec.json + worker-packets.json.")
    p_prep.add_argument("--checkpoint", type=Path, required=True, help="Frozen checkpoint JSON file.")
    p_prep.add_argument("--work-dir", type=Path, required=True, help="External work directory outside every Git repo.")
    p_prep.add_argument("--skill", required=True, help="Target skill name (e.g. writing-goals, writing-plans).")
    p_prep.add_argument(
        "--alternative",
        action="append",
        default=[],
        help="Repeatable alternative spec: default, installed, git:<ref>[@alias], path:<dir>[@alias], or id=...,kind=...,harness=...,model=...",
    )
    p_prep.add_argument("--trials", type=int, default=1, help="Repeated trials per alternative (1-20, default: 1).")
    p_prep.add_argument("--harness", default="antigravity", help="Default harness identifier for alternatives.")
    p_prep.add_argument("--model", default="inherit", help="Default model label recorded in provenance.")
    p_prep.add_argument("--plugin-root", type=Path, help="Installed plugin root (default: active plugin).")
    p_prep.add_argument("--repo-root", type=Path, help="Git repo root for git:<ref> materialization and drift check.")
    p_prep.add_argument(
        "--workflow-mode",
        choices=("isolated_stage", "end_to_end_chain"),
        default="isolated_stage",
        help="isolated_stage feeds identical context to all alternatives; end_to_end_chain carries each alternative's plan forward.",
    )
    p_prep.add_argument("--run-id", help="Optional explicit run directory name.")
    p_prep.add_argument("--materialize-workspace", action="store_true", help="Extract frozen workspace_revision via git archive.")

    p_rec = sub.add_parser("reconstruct", help="Reconstruct inputs and alternatives from a saved run-spec.json.")
    p_rec.add_argument("--run-spec", type=Path, required=True, help="Saved run-spec.json to reconstruct.")
    p_rec.add_argument("--work-dir", type=Path, required=True, help="External work directory outside every Git repo.")
    p_rec.add_argument("--plugin-root", type=Path, help="Installed plugin root.")
    p_rec.add_argument("--repo-root", type=Path, help="Git repo root for git:<ref> alternatives.")
    p_rec.add_argument("--checkpoint", type=Path, help="Local checkpoint JSON when run-spec omits private checkpoint content.")
    p_rec.add_argument("--run-id", help="Optional explicit rerun directory name.")

    p_bl = sub.add_parser("blind", help="Scan blinding leaks, randomize all N x K outputs, and seal key.")
    p_bl.add_argument("--run-dir", type=Path, required=True, help="Replay run directory created by prepare.")
    p_bl.add_argument("--seed", type=int, help="Optional deterministic RNG seed (testing only).")
    p_bl.add_argument("--strip-leaks", action="store_true", help="Redact blinding leaks instead of failing with exit 1.")

    p_sp = sub.add_parser("score-packets", help="Generate cold blinded per-criterion judge packets.")
    p_sp.add_argument("--run-dir", type=Path, required=True, help="Replay run directory containing sealed-key.json.")
    p_sp.add_argument("--judges", type=int, default=2, help="Number of cold blinded judges (1-5, default: 2).")
    p_sp.add_argument("--inline", action="store_true", help="Inline brief, context, and anonymized candidates in prompt.")
    p_sp.add_argument("--seed", type=int, help="Optional deterministic presentation-order RNG seed.")

    p_agg = sub.add_parser("aggregate", help="Unblind judge responses, run deterministic checks, and write report.")
    p_agg.add_argument("--run-dir", type=Path, required=True, help="Replay run directory.")
    p_agg.add_argument("--responses-file", type=Path, help="Optional JSON array of judge responses in request order.")

    p_suite = sub.add_parser("summarize-suite", help="Summarize multiple distinct checkpoint replay reports into a tamper-checked eval receipt.")
    p_suite.add_argument("--report", action="append", type=Path, required=True, help="Repeatable replay report.json path (distinct checkpoints).")
    p_suite.add_argument("--baseline-id", required=True, help="Baseline alternative_id present in every report.")
    p_suite.add_argument("--candidate-id", required=True, help="Candidate alternative_id present in every report.")
    p_suite.add_argument("--output", type=Path, help="Optional external output path (must be outside every Git repo).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "extract-checkpoint": _cmd_extract,
        "demo-checkpoint": _cmd_demo,
        "list-revisions": _cmd_list_revisions,
        "prepare": _cmd_prepare,
        "reconstruct": _cmd_reconstruct,
        "blind": _cmd_blind,
        "score-packets": _cmd_score_packets,
        "aggregate": _cmd_aggregate,
        "summarize-suite": _cmd_summarize_suite,
    }
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
