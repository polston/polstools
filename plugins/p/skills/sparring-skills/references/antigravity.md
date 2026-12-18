# Antigravity adapter

Use only native Antigravity subagent transport. Policy and schemas come
exclusively from `../contract-v1.json` through `../scripts/skill_spar.py`.

1. For a bare invocation, run `resolve-defaults` first to obtain the stage(s),
   skill directory, and external `--work-dir`. Run `init` with
   `--harness antigravity`, explicit `--worker-model` (and optional
   `--worker-reasoning-effort`, using `inherit:<explicit-model-id>` when
   matching the parent model), and an external `--work-dir` outside every Git
   repository to generate `worker-packets.json`.
2. In parallel using fresh isolated `invoke_subagent` calls pinned to the
   explicit `worker_model` recorded in `worker-packets.json`, pass
   `control_prompt` and `treatment_prompt` unchanged. Wait for both outputs and
   retire both workers immediately after completion.
3. Run `anonymize`, then run `judge-packet` with explicit `--judge-model` (and
   optional `--judge-reasoning-effort`) without `--inline`. Judges read
   file-backed blinded paths, keeping prompts well under the `invoke_subagent`
   message size limit.
4. Spawn one fresh cold `invoke_subagent` call per request in
   `judge-packets.json` using the explicit `judge_model` recorded in
   `judge-packets.json`, passing each prompt unchanged, then retire the judges.
5. Save the returned JSON objects in canonical request order, run
   `unblind-score`, and optionally run `edit-gate` and `chain-advance`. Clean
   up temporary directories and verify zero active subagents remain.
