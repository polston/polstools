# Research notes

Plain-English summaries of external papers and engineering reports that inform
how `polstools` designs reviews, agent workflows, and evaluations. Each note
records what actually held up under fair baselines and where the pattern stops
working, so future contributors do not have to re-run the same literature
debates.

## Index

| Topic | Summary | Last verified |
|---|---|---|
| [Multi-agent ensembles, personas, and code review](multi-agent-and-code-review.md) | When parallel agents, debate, personas, and extra verification evidence help vs. waste tokens | 2026-12-18 |

## Authoring rules

1. Organize neutrally by question or claim — keep what works, where it breaks down, and scope caveats together under each topic rather than splitting one topic into separate "for" and "against" sections.
2. Lead each topic with a one-to-two-sentence plain-English takeaway before listing studies; never bury claims behind author roll calls.
3. Put one study per short bullet and link verified URLs inline right where cited (never pack multiple papers into one paragraph or strand links only at the bottom).
4. Reserve backticks strictly for actual code, commands, or filenames — never wrap numbers, percentages, benchmark names, or plain words in inline code.
5. Tag non-peer-reviewed sources plainly ("preprint" or "engineering report"), link only directly verified URLs, and cite unlinked reports as plain text.
6. Keep private data, local paths, unreleased model names, and other project names strictly out of every note, and keep tone deadpan and factual without promotional adjectives.
