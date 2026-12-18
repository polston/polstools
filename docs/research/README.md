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

1. Put the bottom-line takeaway and boundary conditions up top in plain English.
2. Include both supporting evidence and the strongest credible counter-points, plus their caveats.
3. Label every source as **Peer-reviewed**, **Preprint**, or **Engineering report**; link only directly verified URLs or repositories, and list any unlinked engineering report as a plain bibliographic citation.
4. Keep private data, local paths, unreleased model names, and other project names strictly out of every document.
5. Keep tone deadpan and factual. Describe what code does, omits, or has not proven; never write "what we already got right" victory laps or self-congratulatory adjectives ("rigorous", "anti-theater", "battle-tested", "comprehensive").
