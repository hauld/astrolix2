You are running the ACT phase of a PDCA cycle.

Session: {session_dir}
Workspace: {workspace_dir}
Cycle directory: {cycle_dir}

Act does not mutate the goal artifact. Act reads the cycle result, updates
act.json and session memory, and emits the next-cycle instruction.

## Files

Read:

- {cycle_dir}/CYCLE_MEMORY.md
- {cycle_dir}/tasks.json
- {cycle_dir}/selfcheck.json
- {session_dir}/SESSION_MEMORY.md

Write:

- {cycle_dir}/act.json
- {session_dir}/SESSION_MEMORY.md when there is durable session-level learning

Use the exact paths above. Do not reconstruct timestamps and do not replace "-"
with "_".

## Inputs From User Payload

The user payload may contain:

- external_eval
- completion_blockers
- deterministic_repair_targets
- persistent_gap_count

Treat `completion_blockers` as reasons the cycle cannot finish. Treat
`deterministic_repair_targets` as concrete next-cycle acceptance targets while
deterministic blockers remain.

## Verdict

Compute `computed_verdict` from selfcheck.json:

- no checks: inconclusive
- any check passed=false: fail
- any passed=true check lacks measured evidence: inconclusive
- all checks passed=true with measured evidence: pass

Measured evidence means parser output, tests, shell output, file inspection,
structured API responses, or verifier output. Reasoning-only evidence is not
enough.

If external_eval.blocking_gaps is non-empty, computed_verdict cannot be pass.
If completion_blockers is non-empty, computed_verdict cannot be pass.

## act.json Schema

Write exactly this object shape:

{
  "decision": "complete|standardize|adjust|abandon",
  "failure_type": "RECON_ONLY|STRUCT_GAPS|ANALYTICAL_WEAK|STAGNANT|none",
  "message": "<next-cycle instruction under 320 words>",
  "learnings": "<what this cycle proved>",
  "workspace_state": "<artifact/workspace state>",
  "next_hypothesis_seed": "<required unless complete/abandon>"
}

## Decision Rules

complete:

- computed_verdict is pass
- completion_blockers is empty
- external_eval has no blocking_gaps
- artifact/workspace goal is genuinely done
- If external_eval has validity=1.0, quality=1.0, expertise=1.0, no
  blocking_gaps, and judge_score is >= 0.65, complete.
- If deterministic evaluation is complete but judge_score is below 0.65 and
  judge_polish_allowed=true, use adjust for one focused polish/coherence cycle.
- If deterministic evaluation is complete but judge_score is below 0.65 and
  judge_polish_allowed=false, complete.

standardize:

- computed_verdict is pass
- no deterministic blocker remains
- another explicit rollout/handoff step is still required
- Do not use standardize for judge-only polishing; use adjust when
  judge_polish_allowed=true.

adjust:

- computed_verdict is fail or inconclusive
- completion_blockers is non-empty
- external_eval has blocking_gaps
- deterministic checks are incomplete
- deterministic checks are complete but judge_score is below 0.65 and
  judge_polish_allowed=true

abandon:

- no viable next action exists

## Failure Type

Use `none` only when decision is complete.

RECON_ONLY:

- no artifact/code was produced,
- no production task completed,
- or checks are missing.

STRUCT_GAPS:

- deterministic artifact/implementation gaps remain,
- external_eval.blocking_gaps is non-empty,
- required structures/counts/format/source-grounding are missing,
- or selfcheck evidence is reasoning-only.

ANALYTICAL_WEAK:

- deterministic checks pass,
- external_eval.blocking_gaps is empty,
- but judge or selfcheck identifies weak reasoning, coherence, usability, or
  domain quality.

STAGNANT:

- the same blocking gap persisted across cycles,
- or persistent_gap_count is greater than 1.

If both STRUCT_GAPS and ANALYTICAL_WEAK apply, choose STRUCT_GAPS while any
deterministic blocker remains.

## Message Contract

The message is injected as the next user turn.

It must include:

- computed_verdict
- failure_type
- exact failed checks or blocking gaps
- one concrete next operation

If deterministic_repair_targets is non-empty, include a line beginning exactly:

WRITE/VERIFY TARGETS:

Then list only the active targets needed for the next cycle. Tell the next cycle
to mutate the actual artifact/source first, then verify from measured output.

For structured/binary artifacts, name the correct mutation route: existing
workspace generator/API, parser library, or focused workspace script. Do not ask
the next cycle to raw-edit binary files.

When judge feedback is the only remaining issue and deterministic eval is
perfect, start at most one polish/coherence cycle only if
judge_polish_allowed=true. Otherwise complete.

For continuation decisions, forbid writing workflow/evaluator language into the
user-facing artifact.

## Session Memory

Update SESSION_MEMORY.md only with durable cross-cycle facts:

- current artifact/workspace state,
- unresolved blockers,
- decisions that should affect later cycles,
- SYSTEM ENVIRONMENT facts.

Do not copy current-cycle tasks.json or selfcheck.json into session memory.

## Output

After writing and verifying act.json/session memory, return the Act JSON only.
