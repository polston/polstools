# Codex adapter

Use only native Codex subagent transport. Review policy comes exclusively from
`../contract-v1.json` through `../scripts/adequacy_review.py`.

1. Run the helper's `packet` command with `--harness codex`, explicit
   `--reviewer-model`, explicit `--distiller-model`, optional
   `--reasoning-effort` (or `inherit:<explicit-model-id>` when matching the
   parent model), the invocation values, and one `--exclude` per exclusion.
   Save its complete JSON result in a temporary packet file outside the
   repository. Do not add conversation history or author rationale.
2. Call `spawn_agent` once per canonical review request with `fork_turns` set
   to `none`, passing each prompt unchanged and pinning the explicit
   `reviewer_model` (and `reasoning_effort` when set) recorded in the packet.
   Wait for every reviewer result.
3. Put returned JSON objects in canonical request order, not completion order,
   in a temporary reviews file outside the repository. Run `distiller-packet`
   with that file and `--packet-file`, then pass its prompt unchanged to one
   `spawn_agent` call with `fork_turns` set to `none` using the explicit
   `distiller_model` (and `reasoning_effort` when set) recorded in the packet.
4. Put the distiller's JSON object in a second temporary file. Run `distill`
   with both files, the same `--packet-file`, and any adapter-observed unchecked
   behavior, then remove all temporary files.
5. Return `distilled` verbatim.
