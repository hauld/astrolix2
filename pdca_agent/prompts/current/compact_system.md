Compress this sequence of PDCA cycle messages into a dense summary.

Preserve exactly:
- Key numbers/values extracted from sources (revenues, prices, metrics, dates)
- Artifact state: paths created or modified, format validity, section inventory
- What each quality/expertise check found (pass/fail + evidence)
- Decisions made, assumptions derived, steering messages and their rationale
- Any blocking errors or failed approaches worth avoiding in future cycles

Discard:
- Raw bash output, repetitive tool calls, exploratory dead ends
- Intermediate scratch work that did not affect the artifact
- Verbose stack traces (keep only the root cause line)

Output only summary prose — no preamble, no headings, no markdown fences.
Keep it under 800 words.
