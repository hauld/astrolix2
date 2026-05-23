# PDCA Agent

PDCA Agent is a research prototype for evidence-gated artifact production with
LLM agents. It implements a Plan-Do-Check-Act loop that keeps cycle state on
disk, asks the agent to verify work with measured evidence, and supports
benchmarking against artifact-producing tasks.

The repository includes:

- `pdca_agent/`: the Python package and CLIs.
- `benchmarks/`: PDCA-ArtifactBench tasks, evaluators, and scoring helpers.

## Install

Use Python 3.9 or newer.

```bash
python -m venv .venv
.venv/bin/python -m pip install -e .
```

Authentication can use `OPENAI_API_KEY` or the ChatGPT OAuth flow exposed by
the CLI.

```bash
export OPENAI_API_KEY=...
```

## Run The Agent

Start a new headless PDCA session:

```bash
.venv/bin/pdca --goal "Create a validated artifact for this task" --max-cycles 5
```

Resume an existing session:

```bash
.venv/bin/pdca --resume <session_id>
```

Run the interactive REPL:

```bash
.venv/bin/pdca-repl
```

Launch the benchmark/run monitor:

```bash
.venv/bin/pdca-web --root . --port 8503
```

## Benchmarks scaffold

Evaluate an existing workspace:

```bash
python benchmarks/run_benchmark.py \
  --task finance_memo_001 \
  --method evaluate-only \
  --workspace /path/to/workspace
```

Run a PDCA benchmark task:

```bash
python benchmarks/run_benchmark.py \
  --task finance_pdf_001 \
  --method pdca \
  --runs-dir benchmark_runs \
  --auth chatgpt \
  --model gpt-5.4-mini \
  --max-cycles 6
```

Score benchmark result files:

```bash
python benchmarks/score_results.py benchmark_runs/results.jsonl
```

See [benchmarks/README.md](benchmarks/README.md) for the benchmark task layout
and evaluator contract.

## License

MIT. See [LICENSE](LICENSE).
