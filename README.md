# Foresight

English · [中文说明](README.zh-CN.md)

Foresight is a private forecasting agent. It follows events, asks which uncertainties merit research, reads source material and records competing hypotheses. Domain models produce probabilities. A separate verifier checks official evidence against frozen rules. The ledger records each issue, revision, refusal and result.

**A forecast is a commitment at a point in time.** The system seals independent predictions before requesting any applicable market quote. Historical replay, legacy results, operational checks and strategy simulations have distinct purposes. The interface reports sample sizes and abstentions. It cannot establish a forecasting advantage before prospective observations meet the registered conditions.

## Using an installed checkout

Open PowerShell in the checkout, or use `open_foresight.bat` and `open_dashboard.bat`. The dashboard launcher discovers the private loopback port.

```powershell
.\foresight.ps1
.\foresight.ps1 -p 'Which events are worth watching this week?' --json
.\foresight.ps1 -p 'What evidence supports the unemployment forecast?'
.\foresight.ps1 -p 'How well have the forecasts compared with the market?'
.\open_dashboard.bat
```

The local interface is Chinese-first. Use `/quit` to leave the TUI. Read-only questions and counterfactuals do not rewrite history. A write requires confirmation in the TUI or a specific single-request `--allow predict`, `--allow discover` or `--allow research` grant. The project wrapper loads only the authorized tools and a local model profile. A global pi binary can have different permissions and providers.

If another private host runs the scheduler, you can [query its ledger from your own terminal](docs/pi-install-v2.md#从个人电脑读取常在线主机). Start an authenticated SSH tunnel, verify the ledger ID on that host and pass `--reader PORT/ID`. Inference stays on the client. This session cannot write to the host or fall back to a local database.

## New installation

For a Windows x64 terminal, install Python 3.12 or 3.13, uv, Node.js 22.19+ and npm. The following commands build the project fork in a new, separate directory, download about 2.8 GB of model and CPU runtime files and initialize an empty SQLite ledger.

```powershell
python -I -X utf8 scripts/setup_pi.py --install 'D:\Apps\Foresight' --download-model
python -I -X utf8 scripts/setup_pi.py --check 'D:\Apps\Foresight'
& 'D:\Apps\Foresight\foresight.ps1'
```

For the Windows resident host, add `--with-host` to the installation command. It leaves database selection to the owner so PostgreSQL can be initialized before the first cycle. See [installation and offline setup](docs/pi-install-v2.md) and the [operator guide](docs/operations-guide.md). A new installation does not import a live database or launch services.

### Engine only

```powershell
uv sync --frozen
$lab = '.\.venv\Scripts\foresight-lab.exe'
& $lab --home 'data/example' init
& $lab --home 'data/example' check
& $lab --home 'data/example' report --cohort benchmark --horizon 7d
& $lab demo
```

An explicit `--home` isolates the target from an inherited PostgreSQL URL. Omit the option to use a configured server. Live sources require network access and some require credentials such as `FRED_API_KEY`. Interactive inference requires the authenticated local runtime. Remote paid research requires separate explicit configuration. Unknown charges remain reserved until reconciled.

### Audit and recovery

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
& $lab report --cohort benchmark --horizon first
& $lab report --cohort benchmark --horizon 7d --reference market
& $lab backup
& $lab export
.venv/Scripts/python.exe -I -X utf8 scripts/verify_recovery.py
```

A degraded health report exits nonzero. The recovery drill restores a backup into a separate target, verifies frozen inputs, and checks the payment lock. Always store a verified backup and its independent checksum before changing an installation. Never commit `.env`, the private runtime directory, backups or a live ledger.

Use `checkpoints` to see which pending questions already have a timely, blind forecast and a matching baseline. The command reports the last eligible version at a fixed lead without attributing a score to an unresolved event. `connections` shows the evidence behind active relationships. `triage` groups review items by question and prioritizes unresolved disputes.

Use [feasibility](docs/feasibility-v2.md) to distinguish scored pairs, pending events, early disclosure risks, and the sample sizes implied by the registered test. The conditional examples do not estimate future performance. [Owner controls](docs/operations-guide.md#旧档核查进度和每月人工时间) record which legacy case versions you have reviewed and optionally track self-reported monthly maintenance time. These entries cannot change a label or score.

## Engineering and evaluation

- [Delivery report](docs/delivery-v2.md) and [architecture](docs/architecture-v2.md)
- [Windows runtime](docs/runtime-v2.md), [private Linux host](docs/linux-v2.md), [recovery](docs/recovery-v2.md) and [metering](docs/metering-v2.md)
- [Engines](docs/models-v2.md), [event discovery](docs/radar-v2.md), [hypotheses](docs/hypotheses-v2.md) and [verification](docs/resolution-v2.md)
- [Preregistered evaluations](docs/science-v2.md), [independent review](docs/science-review.md) and [legacy audit](docs/legacy-v2.md)
- [Rolling replay](docs/replay-v2.md), [additional series](docs/additional-replay-v2.md) and [ForecastBench](docs/forecastbench-v2.md)

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest -o addopts="" -q -ra
.venv/Scripts/ruff.exe check src scripts tests
node shell/pi/node_modules/typescript/bin/tsc -p .foresight/extensions/tsconfig.json --pretty false
node scripts/test_xss_helpers.js
```

These tests exercise software contracts, including several simulations. Integration coverage requires a built local pi fork. This code is distributed under the MIT license. The upstream pi notice remains in [shell/pi/LICENSE](shell/pi/LICENSE). Models, third-party binaries and source data retain their respective licenses.
