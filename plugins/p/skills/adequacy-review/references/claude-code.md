# Claude Code adapter

Use only native Claude Code Agent transport. Review policy comes exclusively
from `../contract-v1.json` through `../scripts/adequacy_review.py`.

1. Run the helper's `packet` command with `--harness claude-code`, explicit
   `--reviewer-model`, explicit `--distiller-model`, optional
   `--reasoning-effort` (or `inherit:<explicit-model-id>` when matching the
   parent model), the invocation values, and one `--exclude` per exclusion.
   Save its complete JSON result in a temporary packet file outside the
   repository. Do not add conversation history or author rationale.
2. In one parallel Agent request, spawn one read-only cold reviewer for every
   canonical review request using the explicit `reviewer_model` recorded in the
   packet, pass each prompt unchanged, and wait for every reviewer result.
3. Put returned JSON objects in canonical request order, not completion order,
   in a temporary reviews file outside the repository. Run `distiller-packet`
   with that file and `--packet-file`, then pass its prompt unchanged to one
   read-only native Agent using the explicit `distiller_model` recorded in the
   packet.
4. Put the distiller's JSON object in a second temporary file. Run `distill`
   with both files, the same `--packet-file`, and any adapter-observed unchecked
   behavior, then remove all temporary files.
5. Return `distilled` verbatim.
