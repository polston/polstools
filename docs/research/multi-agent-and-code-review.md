# Multi-agent ensembles, personas, and code review

*Last verified: 2026-12-18 · Revisit when equal-token multi-agent benchmarks show consistent gains above a ~50% single-agent baseline on current reasoning models.*

## Bottom line

Passing summaries between copies of the same model cannot create new
information — every handoff only preserves or loses context. Multi-agent setups
earn their extra cost only when they solve a real single-pass bottleneck:
isolated context windows for broad search, independent parallel sampling plus one
verification step, or external evidence from tests and static analysis. Bolting
job-title personas onto identical models or letting clones debate in rounds
usually wastes tokens and lowers accuracy.

## Quick lookup

| Pattern | Verdict | Why |
|---|---|---|
| Independent parallel sampling of one strong model plus one verifier | Useful | Cuts single-draw variance without diluting proposal quality or multiplying handoffs |
| Fixed localize -> patch -> check pipeline or centralized verifier | Useful | Limits error compounding compared to open-ended multi-agent loops |
| Context isolation for parallel breadth-first search | Useful (costly) | Keeps noisy search output out of synthesis, at ~4x single-agent or ~15x chat tokens |
| Adding external ground truth (execution traces, static analysis, code context) | Useful | Injects new information instead of recycling one model's priors |
| Sequential planning or tasks where a single agent already exceeds ~45% accuracy | Hurts | Coordination overhead and handoff errors cut accuracy (-39% to -70%) |
| Job-title personas ("security expert", "senior architect") | Avoid | Adds prompt noise with no consistent accuracy lift on objective tasks |
| Free-form multi-round clone debates | Avoid | Models converge on shared errors and usually lose to majority voting at equal token cost |
| Mixing weaker models into an ensemble for "diversity" | Avoid | Lower-performing proposers pull pool quality below repeating the strongest model |
| Comparing multi-call ensembles against one-call baselines | Evaluation bug | Mistakes spending more tokens or using a stronger model tier for an architectural gain |

## Evidence by question

### 1. Do role-play personas improve accuracy?

**Short answer:** No. Telling copies of a model to act as domain experts or contrasting specialists does not systematically improve factual or coding accuracy over plain task instructions.

- Across 162 personas and 4 LLM families on 2,410 factual questions, expert and interpersonal roles produced no reliable accuracy gain over no-persona baselines, and automatic persona selection performed no better than random guessing ([Zheng et al., EMNLP 2024 Findings](https://aclanthology.org/2024.findings-emnlp.888/); [code](https://github.com/Jiaxin-Pei/Prompting-with-Social-Roles)).

### 2. Does multi-agent debate beat a single model?

**Short answer:** Rarely. Letting copies of the same model critique each other in rounds usually loses to strong single-agent prompts or simple majority voting at the same token budget. It mainly helps on weak zero-shot prompts or high-budget tasks where parallel proposals outnumber debate rounds.

- **Where it loses**
  - A single model given strong prompts and few-shot examples matched multi-agent discussion; discussion only helped when starting from bare zero-shot prompts ([Wang et al., ACL 2024](https://aclanthology.org/2024.acl-long.331/)).
  - Out-of-the-box debate did not reliably beat self-consistency or simple ensembling; tuned agreement targets helped in some runs but were fragile and costly (Smit et al., ICML 2024, PMLR 235 / arXiv:2311.17371).
  - Similar models reinforce shared misconceptions across rounds unless explicit quality pruning or forced refutation breaks agreement ([Estornell & Liu, NeurIPS 2024](https://openreview.net/forum?id=CybBmzWBX0)).
  - Debate accuracy can decline over rounds even when stronger models outnumber weaker ones and even with correctness-payoff prompts ([Wynn et al., ICML 2025 MAS Workshop](https://arxiv.org/abs/2509.05396)).
- **Where it helps (and the catch)**
  - Debate cut hallucinations and broke single-pass confirmation bias, though neither study held total thinking tokens equal against parallel single-agent sampling ([Du et al., ICML 2024](https://arxiv.org/abs/2305.14325); [Liang et al., EMNLP 2024](https://arxiv.org/abs/2305.19118)).
  - Across 34 scaling setups on MMLU-Pro and BBH at matched high budgets, debate (+1.3 points) and layered aggregation (+2.7 points) beat self-consistency when parallel proposers outnumbered aggregation rounds ([Wunderlich et al., ACL 2026 SRW](https://aclanthology.org/2026.acl-srw.1/)).

### 3. Does mixing different models beat repeating one strong model?

**Short answer:** Not when the extra models are weaker. Sampling the single strongest model multiple times usually outperforms mixing different model tiers.

- Layered proposer-to-aggregator Mixture-of-Agents raised capability benchmarks ([Wang et al., ICLR 2025 Spotlight](https://arxiv.org/abs/2406.04692)).
- Repeating the single strongest model beat mixed-model Mixture-of-Agents pools by +6.6% on AlpacaEval 2.0 and +3.8% on average across MMLU-redux, CRUX, and MATH because weaker proposers dragged quality down ([Li et al., TMLR 2026](https://arxiv.org/abs/2502.00674)).

### 4. Do multi-agent gains survive equal token budgets and scale reliably?

**Short answer:** Usually only when one context window overflows. Once token spend is held equal or single-agent accuracy is already decent, multi-agent coordination often slows down or degrades results — except on wide parallel search where keeping noisy exploration out of the lead context matters.

- **Where equal budgets and coordination hurt**
  - Using the Data Processing Inequality and multi-hop QA (FRAMES, MuSiQue) across Qwen3, DeepSeek-R1-Distill-Llama, and Gemini 2.5, single agents matched or beat sequential, parallel-role, debate, and ensemble setups at equal thinking tokens whenever inputs fit inside one context window ([Tran & Kiela, 2026, preprint](https://arxiv.org/abs/2604.02460)).
  - Across six automated orchestration frameworks on BrowseComp-Plus, GPQA-Diamond, and SWE-bench Lite, multi-agent systems cost up to 10x more while losing to Chain-of-Thought majority voting, though hand-designed workflows still helped on decomposable multi-hop financial reasoning ([Jwalapuram et al., NeurIPS 2026](https://arxiv.org/abs/2606.13003)).
  - Annotating 1,600+ traces across 7 multi-agent frameworks found 41% to 86.7% failure rates driven by role disobedience, lost context across handoffs, and rubber-stamp verification ([Cemri et al., NeurIPS 2025](https://arxiv.org/abs/2503.13657)).
  - Multi-agent gains saturated or turned negative once single-agent accuracy passed roughly 45%, dropped -39% to -70% on sequential planning tasks, and amplified errors ~17.2x without centralized verification vs. ~4.4x with it ([Kim et al., 2025, preprint](https://arxiv.org/abs/2512.08296)).
- **Where context isolation still wins (and the cost)**
  - On decomposable financial reasoning (Finance-Agent), centralized task decomposition improved results by up to +80.8% relative ([Kim et al., 2025, preprint](https://arxiv.org/abs/2512.08296)).
  - On breadth-first research, an Opus 4 lead with parallel Sonnet 4 workers beat single-agent Opus 4 by 90.2% relative by keeping search clutter inside worker windows, at roughly 15x standard chat tokens (~4x a single-agent loop), with raw token volume explaining ~80% of variance on BrowseComp (Anthropic Engineering, June 2025, engineering report).

### 5. Do specialist code-review councils beat a structured single reviewer?

**Short answer:** Not by role labels alone. Splitting review into specialist personas adds little independent signal over one correctness check, whereas feeding code reviewers real external evidence (execution traces, static analysis, historical examples) produces real gains.

- **Specialist roles alone look redundant**
  - Splitting patch verification into correctness, security, performance, and style roles across HumanEvalFix (164 pairs), SWE-bench Verified (300 patches), and 150 merged human fixes added almost no independent signal (0.030 bits vs. 0.268 expected if independent) beyond one correctness judge, and averaging repeated runs of one judge beat the specialist council at lower cost ([Rajan, 2025, preprint](https://arxiv.org/abs/2511.16708)).
    - *Scope caveat:* Rajan tested binary pass/fail patch classification against executable test suites, not multi-file design or operational reviews lacking a test oracle.
  - A structured single agent similarly matched or beat specialized multi-agent code review ([Li et al., 2026, preprint](https://arxiv.org/abs/2611.23283)).
- **What actually moves engineering and review quality**
  - A fixed localize -> patch -> test-validate pipeline matched or beat open-ended software-engineering agent swarms at a fraction of the cost ([Xia et al., FSE 2025](https://arxiv.org/abs/2407.01489)).
  - Grading code-review comments by whether downstream patches passed synthesized failing tests showed existing review tools solved ~40% of tasks ([c-CRAB, 2026, preprint](https://arxiv.org/abs/2603.23448)).
  - Combining static-analysis alerts with LLM review improved code-review generation ([Jaoua et al., MSR 2025](https://github.com/ImenJaoua/Hybrid-Code-Review)).
  - Retrieving past review comments alongside surrounding code context improved review precision ([Zhang et al., ASE 2025](https://arxiv.org/abs/2512.01356)).

## Open questions for `adequacy-review`

- **Unisolated design choices:** [adequacy-review](../../plugins/p/skills/adequacy-review/README.md) ([ADR 0004](../adr/0004-portable-blinded-adequacy-review.md)) runs parallel independent reviewers split across two checklists (Core and Operational at 4 reviewers) followed by one verifier, without debate rounds. Whether split checklists beat 4 identical Core reviewers has not been isolated in a held-out ablation, and model defaults currently differ across harness adapters.
- **Missing external evidence:** The helper does not pre-attach 1-hop callers or related tests into reviewer packets, does not pass static-analyzer diagnostics, and does not run automated sandboxed test reproduction (per ADR 0004, the helper never executes reviewed code on the host).

<details>
<summary>Full reference table (20 papers and 1 engineering report)</summary>

| Work | Status | Links |
|---|---|---|
| Zheng et al. (2024), *When "A Helpful Assistant" Is Not Really Helpful* | Peer-reviewed (EMNLP Findings) | [ACL Anthology](https://aclanthology.org/2024.findings-emnlp.888/), [arXiv:2311.10054](https://arxiv.org/abs/2311.10054), [GitHub](https://github.com/Jiaxin-Pei/Prompting-with-Social-Roles) |
| Wang et al. (2024), *Rethinking the Bounds of LLM Reasoning* | Peer-reviewed (ACL) | [ACL Anthology](https://aclanthology.org/2024.acl-long.331/), [arXiv:2402.18272](https://arxiv.org/abs/2402.18272), [GitHub](https://github.com/HKUST-KnowComp/LLM-discussion) |
| Du et al. (2024), *Improving Factuality and Reasoning through Multiagent Debate* | Peer-reviewed (ICML) | [arXiv:2305.14325](https://arxiv.org/abs/2305.14325), [GitHub](https://github.com/composable-models/llm_multiagent_debate) |
| Liang et al. (2024), *Encouraging Divergent Thinking through Multi-Agent Debate* | Peer-reviewed (EMNLP) | [arXiv:2305.19118](https://arxiv.org/abs/2305.19118), [GitHub](https://github.com/Skytliang/Multi-Agents-Debate) |
| Smit et al. (2024), *Should we be going MAD? A Look at Multi-Agent Debate Strategies* | Peer-reviewed (ICML) | arXiv:2311.17371 (PMLR 235) |
| Estornell & Liu (2024), *Multi-LLM Debate: Framework, Principals, and Interventions* | Peer-reviewed (NeurIPS) | [NeurIPS PDF](https://proceedings.neurips.cc/paper_files/paper/2024/file/32e07a110c6c6acf1afbf2bf82b614ad-Paper-Conference.pdf), [OpenReview](https://openreview.net/forum?id=CybBmzWBX0) |
| Wynn, Satija & Hadfield (2025), *Talk Isn't Always Cheap* | Peer-reviewed (ICML MAS Workshop) | [arXiv:2509.05396](https://arxiv.org/abs/2509.05396) |
| Wang et al. (2025), *Mixture-of-Agents Enhances LLM Capabilities* | Peer-reviewed (ICLR Spotlight) | [arXiv:2406.04692](https://arxiv.org/abs/2406.04692), [GitHub](https://github.com/togethercomputer/MoA) |
| Xia et al. (2025), *Agentless: Demystifying LLM-based Software Engineering Agents* | Peer-reviewed (FSE) | [arXiv:2407.01489](https://arxiv.org/abs/2407.01489), [GitHub](https://github.com/OpenAutoCoder/Agentless) |
| Li, Lin, Xia & Jin (2026), *Rethinking Mixture-of-Agents (Self-MoA)* | Peer-reviewed (TMLR) | [arXiv:2502.00674](https://arxiv.org/abs/2502.00674) |
| Cemri et al. (2025), *Why Do Multi-Agent LLM Systems Fail? (MAST)* | Peer-reviewed (NeurIPS) | [arXiv:2503.13657](https://arxiv.org/abs/2503.13657), [GitHub](https://github.com/multi-agent-systems-failure-taxonomy/MAST) |
| Kim, Liu et al. (2025), *Towards a Science of Scaling Agent Systems* | Preprint | [arXiv:2512.08296](https://arxiv.org/abs/2512.08296) |
| Tran & Kiela (2026), *Single-Agent LLMs Outperform Multi-Agent Systems Under Equal Thinking Token Budgets* | Preprint | [arXiv:2604.02460](https://arxiv.org/abs/2604.02460) |
| Wunderlich et al. (2026), *Multi-Agent Reasoning Improves Compute Efficiency* | Peer-reviewed (ACL SRW) | [ACL Anthology](https://aclanthology.org/2026.acl-srw.1/) (arXiv:2605.01566) |
| Jwalapuram et al. (2026), *The Illusion of Multi-Agent Advantage* | Peer-reviewed (NeurIPS) | [arXiv:2606.13003](https://arxiv.org/abs/2606.13003) |
| Rajan (2025), *Do Specialist Agents Help Code Verifiers?* | Preprint | [arXiv:2511.16708](https://arxiv.org/abs/2511.16708) |
| Li, Dam & Ahmed (2026), *When Single Agent Is Enough: Rethinking MAS for Automated Code Review* | Preprint | [arXiv:2611.23283](https://arxiv.org/abs/2611.23283) |
| c-CRAB (2026), *Code Review Agent Benchmark* | Preprint | [arXiv:2603.23448](https://arxiv.org/abs/2603.23448) |
| Jaoua, Sghaier & Sahraoui (2025), *Combining LLMs with Static Analyzers for Code Review Generation* | Peer-reviewed (MSR) | [GitHub](https://github.com/ImenJaoua/Hybrid-Code-Review) (arXiv:2502.06633) |
| Zhang et al. (2025), *LAURA: Enhancing Code Review Generation with Context-Enriched Retrieval-Augmented LLM* | Peer-reviewed (ASE) | [arXiv:2512.01356](https://arxiv.org/abs/2512.01356), [Figshare](https://doi.org/10.6084/m9.figshare.27367194) |
| Anthropic Engineering (June 2025), *How we built our multi-agent research system* | Engineering report | Unlinked bibliographic citation |

</details>
