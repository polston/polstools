# Multi-agent ensembles, personas, and code review

## 30-second bottom line

Passing summaries between copies of the same model cannot create new
information — every handoff can only preserve or lose context. Multi-agent
setups earn their extra cost only when they solve a concrete single-pass
bottleneck: isolated context windows, independent parallel samples plus one
skeptical verifier, external evidence from tests or static analysis, or parallel
breadth-first search worth ~15x standard chat tokens (~4x a single-agent loop)
— not when you bolt job-title personas onto identical models or let clones chat
in debate loops.

## Where the line sits: useful vs. wasted cost

| Pattern | Verdict | Why |
|---|---|---|
| Blinded parallel sampling of one strong model + single verifier | **Useful** | Cuts single-draw variance without diluting proposal quality or multiplying handoffs |
| Fixed localize -> patch -> check pipeline or centralized verifier | **Useful** | Contains error compounding compared to open-ended multi-agent loops |
| Context isolation for parallel breadth-first search | **Useful (costly)** | Prevents noisy search output from crowding out synthesis, at ~4x single-agent / ~15x chat tokens |
| Adding external ground truth (execution traces, static analysis, callers) | **Useful** | Injects new information instead of recycling one model's priors |
| Sequential planning or high-baseline (>~45%) tasks | **Hurts** | Coordination overhead and handoff errors cut accuracy (-39% to -70%) once a single pass already works |
| Job-title personas ("security expert", "senior architect") | **Avoid** | Fails to lift accuracy on objective tasks and adds noise over plain instructions |
| Free-form multi-round clone debates | **Avoid** | Sycophancy and echo chambers usually lose to a single agent or simple voting at equal token cost |
| Mixing weaker models into an ensemble to add "diversity" | **Avoid** | Lower-tier proposers drag down pool quality below sampling the best model alone |
| Comparing multi-call ensembles against 1-call baselines | **Evaluation bug** | Mistakes spending more tokens or using a stronger model tier for an architectural gain |

## What the skeptical evidence shows

1. **Role-play personas do not lift objective accuracy.**
   Zheng, Pei, Logeswaran, Lee, and Jurgens (**Peer-reviewed**, EMNLP 2024
   Findings) tested 162 roles across 4 LLM families on 2,410 factual questions.
   Expert and interpersonal personas produced no systematic accuracy gain over
   no-persona baselines, and automatic persona selection performed no better
   than random guessing.

2. **Naive multi-agent debate loses to single-agent prompts or simple voting.**
   Wang et al. (**Peer-reviewed**, ACL 2024) found a single model with strong
   prompts and few-shot examples matched multi-agent discussion; discussion
   helped only in zero-shot prompts lacking examples. Smit et al.
   (**Peer-reviewed**, ICML 2024) found out-of-the-box debate did not reliably
   beat self-consistency or simple ensembling (tuned agreement targets beat
   non-debate baselines in some runs, but were fragile and costly). Estornell
   and Liu (**Peer-reviewed**, NeurIPS 2024) proved similar models converge on
   shared misconceptions unless explicit quality-pruning or refutation is
   forced. Wynn, Satija, and Hadfield (**Peer-reviewed**, ICML 2025 MAS
   Workshop) showed debate accuracy can drop over rounds — even when stronger
   models outnumber weaker ones, and even when explicit correctness-payoff
   prompts are added.

3. **Repeating one strong model beats mixing weaker ones.**
   Li, Lin, Xia, and Jin (**Peer-reviewed**, TMLR 2026, `Self-MoA`) tested
   Mixture-of-Agents (`MoA`) diversity. Sampling the single strongest model
   multiple times plus one aggregator beat mixed-model ensembles by `+6.6%` on
   instruction-following (`AlpacaEval 2.0`) and `+3.8%` average across
   general knowledge, code reasoning, and math (`MMLU-redux`, `CRUX`, `MATH`),
   because mixing lower-performing models pulled proposer quality down.

4. **Equal-token budgets erase most multi-agent gains.**
   Tran and Kiela (**Preprint**, 2026, `arXiv:2604.02460`) used the Data
   Processing Inequality and evaluated sequential, subtask-parallel,
   parallel-role, debate, and ensemble topologies on multi-hop QA (`FRAMES`,
   `MuSiQue`) across Qwen3, DeepSeek-R1-Distill-Llama, and Gemini 2.5. With
   thinking tokens held equal, single agents matched or beat multi-agent
   systems unless long/noisy inputs broke a single context window. Jwalapuram
   et al. (**Peer-reviewed**, NeurIPS 2026) evaluated six automated
   orchestration frameworks across research, science QA, and coding
   benchmarks (`BrowseComp-Plus`, `GPQA-Diamond`, `SWE-bench Lite`): automated
   multi-agent systems cost up to 10x more while losing to Chain-of-Thought
   with Self-Consistency (majority vote over multiple single-agent samples),
   whereas carefully hand-designed workflows still won on decomposable
   multi-hop financial reasoning (`SMFR`).

5. **Multi-agent traces fail often and gains saturate early.**
   Cemri, Pan, Zaharia, Gonzalez, and Stoica (**Peer-reviewed**, NeurIPS 2025,
   `MAST`) annotated 1,600+ traces across 7 multi-agent frameworks and found
   41% to 86.7% failure rates driven by role disobedience, lost context across
   handoffs, and premature or rubber-stamp verification. Kim, Liu et al.
   (**Preprint**, 2025, Google Research / DeepMind / MIT) reported that
   multi-agent gains saturated or turned negative once single-agent accuracy
   exceeded roughly 45%, dropped `-39%` to `-70%` on sequential planning tasks,
   and amplified errors `~17.2x` without centralized verification versus `~4.4x`
   with it.

6. **Role-split specialist code verifiers appear redundant.**
   Rajan (**Preprint**, 2025, `arXiv:2511.16708`) split patch verification
   into four specialist roles (`correctness`, `security`, `performance`,
   `style`) on `HumanEvalFix` (164 pairs), `SWE-bench Verified` (300 patches),
   and 150 merged human fixes. Specialist verdicts added almost no independent
   signal (`0.030` bits vs. `0.268` expected if independent) beyond a single
   correctness judge, and averaging repeated runs of one judge outperformed the
   specialist council at lower cost. Li, Dam, and Ahmed (**Preprint**, 2026,
   `arXiv:2611.23283`) similarly reported a structured single agent matched or
   beat specialized multi-agent code review.
   - *Scope caveat:* Rajan tested binary patch pass/fail classification against executable test suites, not multi-file design or operational reviews lacking a test oracle.

## Strongest counter-points (and their caveats)

1. **Breaking tunnel vision on hard checks.**
   Du et al. (**Peer-reviewed**, ICML 2024) and Liang et al. (**Peer-reviewed**,
   EMNLP 2024) showed debate reduces hallucinations and breaks single-pass
   confirmation bias (where solo reflection doubles down on an early mistake).
   - *Caveat:* Neither study held total thinking tokens equal against parallel single-agent sampling; later equal-compute studies indicate extra sampling drove much of the gain.

2. **Accuracy-per-token gains at high compute budgets.**
   Wang et al. (**Peer-reviewed**, ICLR 2025 Spotlight) introduced layered
   proposer -> aggregator Mixture-of-Agents (`MoA`). Wunderlich, Kaesberg,
   Wahle, Ruas, and Gipp (**Peer-reviewed**, ACL 2026 SRW) tested 34 scaling
   setups on hard reasoning benchmarks (`MMLU-Pro`, `BBH`) and found debate
   (`+1.3` pts) and `MoA` (`+2.7` pts) beat self-consistency at matched high
   budgets when parallel proposers outnumbered sequential aggregation rounds.
   - *Caveat:* `Self-MoA` (TMLR 2026) found sampling one top model outperforms mixing weaker models inside that same pattern.

3. **Context isolation and task decomposition on parallel search.**
   Anthropic Engineering (**Engineering report**, June 2025) reported a Claude
   Opus 4 lead agent with parallel Claude Sonnet 4 workers beat single-agent
   Opus 4 by `90.2%` (**relative**) on breadth-first research by keeping noisy
   search trajectories inside worker windows. Kim et al. (**Preprint**, 2025)
   found up to `+80.8%` (**relative**) improvement on decomposable financial
   reasoning (`Finance-Agent`) using centralized task decomposition.
   - *Caveat:* Anthropic noted the multi-agent system used ~15x chat tokens (vs. ~4x for a single-agent loop) and that raw token volume explained ~80% of variance on `BrowseComp`.

4. **Simple fixed pipelines beat open-ended agent swarms.**
   Xia, Deng, Dunn, and Zhang (**Peer-reviewed**, FSE 2025) showed a fixed
   localize -> patch -> test-validate pipeline matched or beat autonomous
   software-engineering agents at a fraction of the cost.

5. **Real gains in code review come from external evidence.**
   `c-CRAB` (**Preprint**, 2026, `arXiv:2603.23448`) graded review feedback by
   whether downstream patches passed synthesized failing tests and found
   existing review tools solved ~40% of tasks. Jaoua, Sghaier, and Sahraoui
   (**Peer-reviewed**, MSR 2025) combined static-analysis alerts with LLMs, and
   Zhang et al. (`LAURA`, **Peer-reviewed**, ASE 2025) retrieved historical
   review-comment exemplars alongside surrounding code context.

## How this maps to polstools (`adequacy-review`)

- **What already aligns:** [adequacy-review](../../plugins/p/skills/adequacy-review/README.md) ([SKILL.md](../../plugins/p/skills/adequacy-review/SKILL.md)) and [Architecture Decision Record 0004](../adr/0004-portable-blinded-adequacy-review.md) avoid conversational clone debate, avoid job-title role play, sample cold reviewers independently in parallel, and pass outputs to one centralized skeptical verifier. At the default 4 reviewers, it uses two concrete technical checklists (`Core` spec/boundaries vs. `Operational` state/portability/fail-open) rather than persona labels — *honest caveat:* existing benchmarks tested the full bundle rather than isolating split checklists against 4 identical Core reviewers, and model defaults still vary by harness adapter.
- **Unbuilt levers worth benchmarking:** (1) pre-attaching 1-hop callers/tests into reviewer packets instead of relying only on self-directed reads, (2) optional high-severity static-analyzer hints (without style noise), and (3) strictly opt-in automated sandbox test execution during verification (keeping the deterministic helper non-executing on the host per Architecture Decision Record 0004).

## Verified citations

| Work | Status | Links |
|---|---|---|
| Zheng et al. (2024), *When "A Helpful Assistant" Is Not Really Helpful* | Peer-reviewed (EMNLP Findings) | [ACL Anthology](https://aclanthology.org/2024.findings-emnlp.888/), [arXiv:2311.10054](https://arxiv.org/abs/2311.10054), [GitHub](https://github.com/Jiaxin-Pei/Prompting-with-Social-Roles) |
| Wang et al. (2024), *Rethinking the Bounds of LLM Reasoning* | Peer-reviewed (ACL) | [ACL Anthology](https://aclanthology.org/2024.acl-long.331/), [arXiv:2402.18272](https://arxiv.org/abs/2402.18272), [GitHub](https://github.com/HKUST-KnowComp/LLM-discussion) |
| Du et al. (2024), *Improving Factuality and Reasoning through Multiagent Debate* | Peer-reviewed (ICML) | [arXiv:2305.14325](https://arxiv.org/abs/2305.14325), [GitHub](https://github.com/composable-models/llm_multiagent_debate) |
| Liang et al. (2024), *Encouraging Divergent Thinking through Multi-Agent Debate* | Peer-reviewed (EMNLP) | [arXiv:2305.19118](https://arxiv.org/abs/2305.19118), [GitHub](https://github.com/Skytliang/Multi-Agents-Debate) |
| Smit et al. (2024), *Should we be going MAD? A Look at Multi-Agent Debate Strategies* | Peer-reviewed (ICML) | `arXiv:2311.17371` (`PMLR 235`) |
| Estornell & Liu (2024), *Multi-LLM Debate: Framework, Principals, and Interventions* | Peer-reviewed (NeurIPS) | [NeurIPS PDF](https://proceedings.neurips.cc/paper_files/paper/2024/file/32e07a110c6c6acf1afbf2bf82b614ad-Paper-Conference.pdf), [OpenReview](https://openreview.net/forum?id=CybBmzWBX0) |
| Wynn, Satija & Hadfield (2025), *Talk Isn't Always Cheap* | Peer-reviewed (ICML MAS Workshop) | [arXiv:2509.05396](https://arxiv.org/abs/2509.05396) |
| Wang et al. (2025), *Mixture-of-Agents Enhances LLM Capabilities* | Peer-reviewed (ICLR Spotlight) | [arXiv:2406.04692](https://arxiv.org/abs/2406.04692), [GitHub](https://github.com/togethercomputer/MoA) |
| Xia et al. (2025), *Agentless: Demystifying LLM-based Software Engineering Agents* | Peer-reviewed (FSE) | [arXiv:2407.01489](https://arxiv.org/abs/2407.01489), [GitHub](https://github.com/OpenAutoCoder/Agentless) |
| Li, Lin, Xia & Jin (2026), *Rethinking Mixture-of-Agents (`Self-MoA`)* | Peer-reviewed (TMLR) | [arXiv:2502.00674](https://arxiv.org/abs/2502.00674) |
| Cemri et al. (2025), *Why Do Multi-Agent LLM Systems Fail? (`MAST`)* | Peer-reviewed (NeurIPS) | [arXiv:2503.13657](https://arxiv.org/abs/2503.13657), [GitHub](https://github.com/multi-agent-systems-failure-taxonomy/MAST) |
| Kim, Liu et al. (2025), *Towards a Science of Scaling Agent Systems* | Preprint | [arXiv:2512.08296](https://arxiv.org/abs/2512.08296) |
| Tran & Kiela (2026), *Single-Agent LLMs Outperform Multi-Agent Systems Under Equal Thinking Token Budgets* | Preprint | [arXiv:2604.02460](https://arxiv.org/abs/2604.02460) |
| Wunderlich et al. (2026), *Multi-Agent Reasoning Improves Compute Efficiency* | Peer-reviewed (ACL SRW) | [ACL Anthology](https://aclanthology.org/2026.acl-srw.1/) (`arXiv:2605.01566`) |
| Jwalapuram et al. (2026), *The Illusion of Multi-Agent Advantage* | Peer-reviewed (NeurIPS) | [arXiv:2606.13003](https://arxiv.org/abs/2606.13003) |
| Rajan (2025), *Do Specialist Agents Help Code Verifiers?* | Preprint | [arXiv:2511.16708](https://arxiv.org/abs/2511.16708) |
| Li, Dam & Ahmed (2026), *When Single Agent Is Enough: Rethinking MAS for Automated Code Review* | Preprint | [arXiv:2611.23283](https://arxiv.org/abs/2611.23283) |
| `c-CRAB` (2026), *Code Review Agent Benchmark* | Preprint | [arXiv:2603.23448](https://arxiv.org/abs/2603.23448) |
| Jaoua, Sghaier & Sahraoui (2025), *Combining LLMs with Static Analyzers for Code Review Generation* | Peer-reviewed (MSR) | [GitHub](https://github.com/ImenJaoua/Hybrid-Code-Review) (`arXiv:2502.06633`) |
| Zhang et al. (2025), *LAURA: Enhancing Code Review Generation with Context-Enriched Retrieval-Augmented LLM* | Peer-reviewed (ASE) | [arXiv:2512.01356](https://arxiv.org/abs/2512.01356), [Figshare](https://doi.org/10.6084/m9.figshare.27367194) |

## Unlinked engineering report

- Anthropic Engineering (June 2025), *How we built our multi-agent research system*.
