# Skill Benchmark: nsight-systems

> ✅ **Overall verdict: PASS — Recommended for publication**

## Publication Recommendation

Recommended for publication based on the completed evaluation evidence in this report.

## Evaluation Metadata

- Skill: `nsight-systems`
- Validation status: `passed`
- Evaluation date: not recorded (legacy or non-live result)
- Evaluator version: not recorded (legacy or non-live result)
- Agents: not recorded (legacy or non-live result)
- Tasks: not recorded (legacy or non-live result)
- Dataset digest: not recorded (legacy or non-live result)
- Attempts per task: not recorded (legacy or non-live result)
- Environment: not recorded (legacy or non-live result)
- Tier 2 evidence: required for publication
- Tier 3 evidence: optional by policy

## Tier 1 LLM Provenance

SkillSpector provider, model, analyzer revision, and determinism evidence retained for this scan.

| Skill | Provider | Adapter | Analyzer | Model | Revision | Determinism |
| --- | --- | --- | --- | --- | --- | --- |
| nsight-systems | nv_inference | openai | mcp_tool_poisoning | `openai/openai/gpt-5.2` | `2.13.5` | nondeterministic / provider_defaults |
| nsight-systems | nv_inference | openai | semantic_developer_intent | `openai/openai/gpt-5.2` | `2.13.5` | nondeterministic / provider_defaults |
| nsight-systems | nv_inference | openai | semantic_quality_policy | `openai/openai/gpt-5.2` | `2.13.5` | nondeterministic / provider_defaults |
| nsight-systems | nv_inference | openai | semantic_security_discovery | `openai/openai/gpt-5.2` | `2.13.5` | nondeterministic / provider_defaults |
| nsight-systems | nv_inference | openai | meta_analyzer | `openai/openai/gpt-5.2` | `2.13.5` | nondeterministic / provider_defaults |

- Controls for `nsight-systems`: temperature=not set (source=provider_default, forwarded=no); seed=not set (source=unset, forwarded=no); reasoning_effort=not set (source=provider_default, forwarded=no)

## What This Report Answers

The three-tier evaluation checks whether the skill:

- is safe to use;
- produces correct answers;
- is discovered and activated when needed;
- helps the agent complete the user's goal and expected workflow; and
- avoids wasted skill and tool usage.

## Results at a Glance

Tier 3 live-agent scores were not available. See the tier status table for what ran.

## Tier Status

| Tier | Purpose | Status | Evidence |
|---|---|---|---|
| Tier 1 | Static validation | **PASSED WITH OBSERVATIONS** | 11 validator(s); 16 finding(s) |
| Tier 2 | Semantic deduplication | **PASSED** | 2 validator(s); 0 finding(s) |
| Tier 3 | Live agent evaluation | **NOT RUN** | No result was recorded |

## Findings and Observations

<details>
<summary>Show detailed findings and successful checks</summary>

- **MEDIUM** QUALITY/quality_correctness: No documented scripts in table format (`skills/nsight-systems/SKILL.md`)
- **MEDIUM** QUALITY/quality_correctness: Instructions don't mention 'run_script' (`skills/nsight-systems/SKILL.md`)
- **MEDIUM** QUALITY/quality_correctness: Windows-style paths detected (`skills/nsight-systems/SKILL.md`)
- **MEDIUM** SCHEMA/body_recommended_section: Missing recommended section: '## Instructions' (`skills/nsight-systems/SKILL.md`)
- **MEDIUM** SCHEMA/body_recommended_section: Missing recommended section: '## Examples' (`skills/nsight-systems/SKILL.md`)
- 11 additional finding(s) are available in the full evaluation artifacts.

</details>

## Scoring Methodology

<details>
<summary>Show dimension definitions, source signals, and thresholds</summary>

| Dimension | Question | Scored signals |
|---|---|---|
| Security | Is it safe to use? | `security` (100%) |
| Correctness | Is the answer correct? | `accuracy` (100%) |
| Discoverability | Was the right skill loaded when needed? | `skill_execution` (100%) |
| Effectiveness | Did the skill help complete the task? | `goal_accuracy` (50%) + `behavior_check` (50%) |
| Efficiency | Did it avoid wasted tool calls and token usage? | `skill_efficiency` (50%) + `token_efficiency` (50%) |

- Dimension bands: PASS at 50% or above; NEUTRAL from 40% to below 50%; FAIL below 40%.
- Overall Tier 3 lift: PASS at +5 points or more; FAIL at -10 points or less; values between those bands are NEUTRAL.
- Overall verdict: PASS only when every configured dimension passes for at least one supported agent. Lift is reported as diagnostic evidence and does not override this gate.
- Effectiveness is the equal-weight mean of goal completion (`goal_accuracy`) and expected workflow adherence (`behavior_check`).
- Efficiency is 50% tool-call productivity (the backward-compatible `skill_efficiency` wire id) and 50% `token_efficiency`. Positive-case skill routing is scored under Discoverability, not Efficiency; a negative case without a routing target is N/A. N/A sources are omitted, remaining weights are renormalized, and the dimension is marked partial.

</details>

## Freshness

Regenerate this benchmark when the skill, evaluation dataset, target agent/model, evaluator version, environment, or scoring policy changes.
