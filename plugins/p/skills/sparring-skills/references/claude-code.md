# Claude Code adapter

Use only native Claude Code Agent transport. Policy and schemas come
exclusively from `../contract-v1.json` through `../scripts/skill_spar.py`.

1. For a bare invocation, run `resolve-defaults` first to obtain the stage(s),
   skill directory, and external `--work-dir`. Run `init` with
   `--harness claude-code`, explicit `--worker-model` (and optional
   `--worker-reasoning-effort`, using `inherit:<explicit-model-id>` when
   matching the parent model), and an external `--work-dir` outside every Git
   repository to generate `worker-packets.json`.
2. In one parallel Agent request, spawn two fresh cold read-only workers using
   `control_prompt` and `treatment_prompt` unchanged on the explicit
   `worker_model` recorded in `worker-packets.json`. Wait for both outputs.
3. Run `anonymize`, then run `judge-packet` with explicit `--judge-model` (and
   optional `--judge-reasoning-effort`) on the round directory.
4. In one parallel Agent request, spawn one fresh cold read-only judge per
   request in `judge-packets.json` using the explicit `judge_model` recorded
   in `judge-packets.json`, passing each prompt unchanged.
5. Write the returned JSON objects in canonical request order to a temporary
   responses file, run `unblind-score`, and optionally run `edit-gate` and
   `chain-advance`. Clean up temporary directories when finished.
