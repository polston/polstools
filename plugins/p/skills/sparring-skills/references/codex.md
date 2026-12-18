# Codex adapter

Use only native Codex subagent transport. Policy and schemas come exclusively
from `../contract-v1.json` through `../scripts/skill_spar.py`.

If the runtime exposes `close_agent`, call it on each worker and judge
immediately after collecting its output. If `close_agent` is unavailable,
proceed with dispatch and use `wait_agent` until every worker and judge
reports completion.

1. For a bare invocation, run `resolve-defaults` first to obtain the stage(s),
   skill directory, and external `--work-dir`. Run `init` with
   `--harness codex`, explicit `--worker-model` (and optional
   `--worker-reasoning-effort`, using `inherit:<explicit-model-id>` when
   matching the parent model), and an external `--work-dir` outside every Git
   repository to generate `worker-packets.json`.
2. Call `spawn_agent` twice in parallel with `fork_turns` set to `none` for
   `control_prompt` and `treatment_prompt` unchanged, pinning the explicit
   `worker_model` (and `worker_reasoning_effort` when set) recorded in
   `worker-packets.json`. Wait via `wait_agent` using a long timeout
   (`timeout_ms >= 60000`, avoiding short repeated polls) and never send
   mid-flight `send_message` nudges to running workers.
3. Run `anonymize`, then run `judge-packet` with explicit `--judge-model` (and
   optional `--judge-reasoning-effort`) on the round directory.
4. Call `spawn_agent` in parallel with `fork_turns` set to `none` once per request in
   `judge-packets.json`, passing each prompt unchanged and pinning the explicit
   `judge_model` (and `judge_reasoning_effort` when set) recorded in
   `judge-packets.json`. Wait via `wait_agent` (`timeout_ms >= 60000`, no
   mid-flight `send_message` nudges) and collect each judge's JSON output.
5. Save the returned JSON objects in canonical request order, run
   `unblind-score`, and optionally run `edit-gate` and `chain-advance`. Remove
   temporary directories and verify zero lingering active subagents for this
   run using `list_agents` when exposed or the final status of each spawned agent.
