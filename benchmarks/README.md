# PDCA-ArtifactBench

PDCA-ArtifactBench is a small, extensible benchmark scaffold for evidence-gated
artifact production. It is intended to evaluate whether an agent can produce a
valid artifact, satisfy goal-specific quality checks, and meet domain expertise
criteria without declaring false success.

## Task Layout

Each task lives under `benchmarks/tasks/<task_id>/`:

```text
task.json          # task metadata and scoring contract
goal.md            # prompt/goal given to the agent
inputs/            # source files copied into each run workspace
evaluate.py        # deterministic evaluator, writes JSON to stdout
```

The evaluator receives one argument: the workspace path. It should emit:

```json
{
  "task_id": "finance_memo_001",
  "validity": 1.0,
  "quality": 0.75,
  "expertise": 0.5,
  "overall": 0.68,
  "checks": {"valid_artifact": true},
  "blocking_gaps": ["missing embedded visual"]
}
```

## Run

Evaluate an existing workspace:

```bash
python benchmarks/run_benchmark.py --task finance_memo_001 --method evaluate-only --workspace /path/to/workspace
```

Run PDCA on a task:

```bash
python benchmarks/run_benchmark.py \
  --task finance_memo_001 \
  --method pdca \
  --runs-dir benchmark_runs \
  --auth chatgpt \
  --model gpt-5.4-mini \
  --max-cycles 6
```

```bash
python benchmarks/run_benchmark.py \
  --task finance_pdf_001 \
  --method pdca \
  --runs-dir benchmark_runs_0502_1436 \
  --auth chatgpt \
  --model gpt-5.4-mini \
  --max-cycles 6
```

Score result files:

```bash
python benchmarks/score_results.py benchmark_runs/results.jsonl
```

## Monitor Runs

Use `pdca-web` to inspect PDCA benchmark runs in a browser. The monitor is
read-only: it scans `benchmark_runs*` directories, follows each workspace's
`.pdca/<session>/` trace, and shows message flow, tool calls/results, cycle
memory, system and steering prompts, Act decisions, external evaluations, usage
records, and workspace files.

Install the package with the Streamlit UI:

```bash
python -m pip install -e .
```

Launch the monitor from the repo root:

```bash
pdca-web --root . --port 8503
```

If you are using a project virtualenv:

```bash
.venv/bin/pdca-web --root /astrolix --port 8503
```

Then open:

```text
http://localhost:8503
```

## Methods To Compare

The scaffold currently runs the implemented PDCA agent directly. For the paper,
use the same task/evaluator contract to compare:

- `single_loop`: one tool-using session without PDCA artifacts.
- `pdca_no_act`: PDCA inner loop only, no separate Act.
- `pdca`: current PDCA loop.
- `pdca_quality`: PDCA with quality gates.
- `pdca_quality_expertise`: PDCA with quality and expertise gates.
- `pdca_quality_expertise_skills`: gated PDCA with active promoted skills.

The key metric is false success:

```text
agent_complete == true and external overall < threshold
```
