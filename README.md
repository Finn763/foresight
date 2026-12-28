<p align="center">
  <h1 align="center">Foresight</h1>
</p>

<p align="center"><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

Foresight is a private forecasting agent for events that can be checked later. It discovers candidate questions, gathers permitted evidence, records competing hypotheses, freezes probability forecasts, and resolves outcomes through an independent official-source verifier.

A forecast is a time-stamped commitment. The ledger keeps the rule, evidence receipt, model call, forecast, revision, refusal, resolution and score together. Historical replay, legacy audits and strategy experiments remain separate from prospective evaluation.

<p align="center">
  <a href="docs/diagrams/runtime-architecture.html">
    <img src="docs/diagrams/runtime-architecture.svg" alt="Foresight private runtime architecture" />
  </a>
</p>

<p align="center"><a href="docs/diagrams/runtime-architecture.html">Open the generated runtime diagram</a> · <a href="docs/diagrams/forecasting-loop.html">Open the forecasting loop</a></p>

[![Release](https://img.shields.io/github/v/release/Finn763/foresight?display_name=tag&style=flat-square)](https://github.com/Finn763/foresight/releases) [![License](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE) [![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)

## Choose your setup

### Existing configured checkout · DeepSeek-driven interaction

Open PowerShell at the project root.

```powershell
uv sync --frozen
Copy-Item .env.example .env
notepad .env
.\foresight.ps1
```

Set `DEEPSEEK_API_KEY` in the private `.env` file. The example selects `deepseek` and `deepseek-flash`, enables the controlled search path, and leaves the daily and monthly budget defaults at 2 CNY and 20 CNY. The project wrapper creates a temporary pi profile and passes the key through the process environment. The key remains on the private machine.

Start the private dashboard in another terminal when needed.

```powershell
.\open_dashboard.bat
```

Try a read-only question.

```powershell
.\foresight.ps1 -p 'Which events are worth watching this week?' --json
.\foresight.ps1 -p 'What evidence supports the unemployment forecast?'
.\foresight.ps1 -p 'How well have the forecasts compared with the market?'
```

Use `/quit` inside the interactive terminal. Read-only questions and scenario calculations do not rewrite the ledger. A write requires a TUI confirmation or a single-request grant such as `--allow predict`, `--allow discover` or `--allow research`.

### Pluggable model providers

Foresight keeps the ledger, research workflow, independent verification and scoring separate from the model vendor. This checkout uses DeepSeek Flash through the configured provider adapter. Another model provider is added at that boundary with its endpoint, model identity, credentials, structured-output behavior, tool behavior, usage accounting and tests.

The packaged local runtime is an optional reference provider for offline work and isolated installations. It is an installation choice and does not define the forecasting architecture. The project wrapper never silently changes providers when a selected provider fails.

```powershell
python -I -X utf8 scripts/setup_pi.py --install 'D:\Apps\Foresight' --download-model
python -I -X utf8 scripts/setup_pi.py --check 'D:\Apps\Foresight'
& 'D:\Apps\Foresight\foresight.ps1'
```

The installation creates a separate checkout and an empty SQLite ledger. It does not import a live database or start services. The model and CPU runtime files use about 2.8 GB before additional database and log space.

### Windows resident host

For a long-running private host, add `--with-host` during installation and follow the [installation guide](docs/pi-install-v2.md) before starting the resident PostgreSQL instance. The [operator guide](docs/operations-guide.md) covers scheduled cycles, budget checks, alerts, backups and recovery.

## How autonomous operation works

Foresight can run the following loop without a person choosing every question.

<p align="center">
  <a href="docs/diagrams/forecasting-loop.html">
    <img src="docs/diagrams/forecasting-loop.svg" alt="Foresight autonomous forecasting loop" />
  </a>
</p>

1. The resident host wakes a leased task and looks for candidate events.
2. Discovery checks the subject, verification rule, timing, source availability and budget. A candidate can be skipped with a recorded reason.
3. The research agent reads permitted material, uses the configured DeepSeek model or local profile, checks counter-evidence and records competing hypotheses.
4. A database transaction freezes the registered rule, forecast, input list and model receipt before any applicable market quote.
5. The independent verifier reads the eligible official observation and applies the frozen rule.
6. Eligible resolved questions enter scoring, comparison and the daily brief. Missing or conflicting proof stays unresolved and produces a wait or alert state.

Autonomy has explicit boundaries. The agent can discover, research, forecast, verify and report within the registered adapters, budgets, time rules and tool permissions. It does not receive shell access, truth-editing access, score-editing access or unrestricted external action tools.

## Provider and data boundaries

| Boundary | What it does | What happens when it is unavailable |
|---|---|---|
| DeepSeek `deepseek-flash` | Drives the configured interaction and research calls through the project wrapper | The request fails safely, records the failure and respects the budget lock |
| Configured model provider | Supplies the selected model through the project adapter and records model identity and usage | Foresight reports the provider failure and does not silently switch providers |
| Official sources | Supply calendars, APIs, filings and other resolution evidence | The affected question waits, and health can become `degraded` |
| PostgreSQL ledger | Stores leases, rules, evidence, freezes, resolutions, scores, alerts and expenses | The host stops the affected write path instead of continuing against an empty database |
| DuckDB / Parquet snapshots | Separate long-running analysis and exports from online writes | Analysis is unavailable while the online ledger remains distinct |

The dashboard listens on the configured private loopback interface. This repository targets a single private owner. It has no cross-site disaster recovery claim or multi-tenant isolation claim.

## Commands for inspection and recovery

```powershell
$lab = '.\.venv\Scripts\foresight-lab.exe'
& $lab health
& $lab check
& $lab audit
& $lab research-check
& $lab checkpoints --horizon 7d
& $lab feasibility
& $lab delivery
& $lab connections
& $lab triage
& $lab maintenance
& $lab challengers
& $lab reviews
& $lab backup
& $lab export
```

A degraded health report returns a non-zero exit code and names the affected source or service. A recovery drill restores a verified backup into a separate target and checks the payment lock.

```powershell
.venv/Scripts/python.exe -I -X utf8 scripts/verify_recovery.py
```

Never commit `.env`, a private runtime directory, backups, a live ledger, model files, or production logs.

## Engineering and evaluation

- [Delivery report](docs/delivery-v2.md) records the current deployment, checks and remaining validation horizon.
- [System architecture](docs/architecture-v2.md) describes the ledger, evidence and permission boundaries.
- [Windows runtime](docs/runtime-v2.md), [private Linux host](docs/linux-v2.md) and [recovery](docs/recovery-v2.md) cover operations.
- [Models](docs/models-v2.md), [event discovery](docs/radar-v2.md), [hypotheses](docs/hypotheses-v2.md) and [resolution](docs/resolution-v2.md) describe the research path.
- [Evaluation protocol](docs/science-v2.md), [feasibility](docs/feasibility-v2.md), [independent review](docs/science-review.md) and [legacy audit](docs/legacy-v2.md) define what can count as evidence.
- [Rolling replay](docs/replay-v2.md), [additional replay](docs/additional-replay-v2.md) and [ForecastBench](docs/forecastbench-v2.md) remain descriptive or diagnostic until prospective conditions are met.
- [Generated diagram sources](docs/diagrams/runtime-architecture.architecture.json) and [forecasting-loop source](docs/diagrams/forecasting-loop.workflow.json) are validated Archify inputs. The generated standalone HTML and SVG files are kept beside them.

## Development checks

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest -o addopts="" -q -ra
.venv/Scripts/ruff.exe check src scripts tests
node shell/pi/node_modules/typescript/bin/tsc -p .foresight/extensions/tsconfig.json --pretty false
node scripts/test_xss_helpers.js
```

The test suite covers software contracts and simulations. Integration coverage requires a built local pi fork. Historical replay and conditional examples do not establish a prospective forecasting advantage before the registered sample and timing conditions are met.

This project is distributed under the MIT license. The upstream pi notice remains in [shell/pi/LICENSE](shell/pi/LICENSE). Models, third-party binaries and source data retain their respective licenses.
