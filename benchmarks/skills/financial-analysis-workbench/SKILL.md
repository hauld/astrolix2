---
name: "financial analysis workbench"
description: "Create source-grounded investment memos in one coherent pass: read PDFs, extract figures, build analysis, generate and verify DOCX artifact."
status: active
created_from: "manual benchmark design, 2026-05-01"
---

## When To Use
- The task asks for an investment memo, CEO-facing financial report, valuation, scenario analysis, or recommendation.
- The deliverable must be grounded in supplied earnings materials, PDFs, transcripts, filings, or source exhibits.
- The output is a DOCX whose validity and substantive finance quality will be evaluated.

## When Not To Use
- The task is only document formatting, transcription, or file conversion with no financial judgment.
- No financial source material is available and the user did not authorize external research.
- The deliverable is a pure data extraction table with no memo, valuation, or recommendation.

## Procedure — Single Coherent Pass

Do everything in one work session. Read sources → reason → write DOCX → verify.
Do NOT split into separate extraction and drafting cycles.

1. **Read sources directly.** Open each PDF with fitz or pdfplumber and extract the pages
   that contain the figures you need. Keep the raw source text in context while writing —
   do not compress it into intermediate JSON files before drafting.

2. **Identify the key numbers in context.**
   Revenue, net income, operating income, free cash flow, capex, guidance, share count,
   balance-sheet anchor, market price. Note them while the source text is still visible.

3. **Build the valuation model mentally (or in a brief scratch variable).**
   Market anchor → valuation method → bear/base/bull scenario outputs → per-share bridge.
   Keep calculations compact; do not write intermediate JSON artifacts.

4. **Generate the DOCX.** Use `python-docx`. In one script:
   - Write all narrative sections (executive, valuation, FCF/capex, scenarios, recommendation).
   - Embed at least two real DOCX tables with source-grounded figures.
   - Embed at least one chart as an inline image (generate with matplotlib, embed via
     `doc.add_picture`).
   - Source every numeric claim from the raw text you extracted — not from memory.

5. **Verify the artifact.** Reopen with `python-docx` and confirm:
   - `len(doc.tables) >= 2`
   - `len(doc.inline_shapes) >= 1` or package media present
   - Narrative paragraphs contain the key figures

## Finance Quality Bar

Before submitting verdict, confirm these in the DOCX text:
- **Market anchor**: explicit share price, market cap, or EV from the source materials.
- **Valuation method**: formula shown — e.g. `EV = forward FCF × multiple`, `equity value = EV + net cash`, `per share = equity / diluted shares`.
- **Scenarios**: bear/base/bull with numerical FCF and equity value outputs derived from assumptions.
- **FCF/capex tension**: Q4 FCF vs Q4 capex AND full-year context, 2026 guidance impact.
- **Recommendation**: specific and actionable, follows from scenario outputs.

## What Not To Do
- Do not create `analysis/` JSON files before drafting — this splits the work session and
  strips analytical depth from the artifact by forcing reconstruction from compressed data.
- Do not satisfy checklist labels while the investment thesis is numerically incoherent.
- Do not report an embedded visual when the DOCX only has external image files or text bars.
- Do not submit_verdict immediately after passing structural checks if finance quality checks
  (valuation method, market anchor, scenario coherence) are still open.

## Failure Modes
- Deferring source reading to a later cycle — loses raw-text context needed for deep analysis.
- Writing a polished memo before verifying the valuation model is internally consistent.
- Treating document existence as a proxy for analytical quality.
