# Finance Domain Guidance: Investment Valuation Memo

Use this guidance when the task asks for an investment memo, financial analysis,
valuation, scenario analysis, or CEO-facing investment recommendation.

## Expected Outcome

A source-grounded, CEO-ready investment memo whose recommendation follows from a
coherent valuation bridge and risk/reward analysis. The artifact should read like
work for an investment committee, not like benchmark compliance text.

## How To Produce It

1. Extract reported facts from the supplied sources before writing conclusions:
   revenue, operating income, net income, EPS, free cash flow, capex, guidance,
   cash, debt, shares, and any management commentary that changes forward risk.

2. Build the valuation chain explicitly:
   - market anchor: share price x diluted shares = equity value
   - enterprise value bridge: equity value + debt - cash
   - method: scenario-based EV/FCF, EV/EBIT, DCF, or FCF-yield cross-check
   - bear/base/bull assumptions
   - implied value or return versus the market anchor
   - recommendation tied to upside/downside and portfolio action

3. Reconcile FCF versus capex on the same basis:
   - label quarterly versus full-year values
   - compare Q4 FCF to Q4 capex and FY FCF to FY capex
   - explain how forward capex guidance can pressure FCF conversion
   - do not compare quarterly FCF to annual capex unless explicitly annualized

4. Make tables and charts real artifact elements:
   - use DOCX-native tables for source facts and scenarios
   - embed at least one chart image inside the DOCX
   - verify with a parser after writing

## DO

- Name the valuation method in plain text, for example:
  "Valuation method: scenario-based EV/FCF analysis, cross-checked against FCF
  yield and the market price anchor."
- Show the formula or bridge in prose/table form.
- Keep scenario math directionally consistent with the market anchor.
- Use investor-facing language: "reported figures", "market anchor",
  "source data", "management guidance".
- Preserve already passing artifact structure while improving content quality.

## DON'T

- Do not write "evaluator", "parser", "benchmark", "missing target",
  "judge", or "for evaluation" in the user-facing artifact.
- Do not insert numbers only as a list of checklist tokens.
- Do not call a market price or source value "evaluator-supplied".
- Do not let a recommendation contradict the scenario math.
- Do not leave valuation outputs unexplained or disconnected from share price,
  share count, enterprise value, FCF, EBIT, or capex assumptions.
