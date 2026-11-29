# Doc map

doc-sync reads this file. Keep it under 60 lines. Owning-record policy: the docs map and "Each rule has one home" in `AGENTS.md`; link instead of copying.

## Owning records

| Fact | Owner |
| --- | --- |
| Schedules, timeouts, secrets, triggers, dispatch inputs, Worker-timed evening chain | `docs/workflows.md` |
| Workflow steps, commit/publish path, concurrency, caching, validators | `docs/architecture.md` |
| Collector to deanfi-data path, sources, `shared/` modules | `docs/collectors.md` |
| Domain terms (Market Pulse Input, catalyst, freshness) | `docs/context.md` |
| Intraday handoff chain and disable switch | `scheduler/README.md` |
| Dataset methodology and output fields | `<collector>/README.md` |

## Code to docs

| Code path | Docs |
| --- | --- |
| `.github/workflows/*.yml` | `docs/workflows.md`, `docs/architecture.md`; schedule text also in `shared/update_schedules.py` (`_README` strings), `README.md`, `optionswhales/README.md`, `stockwhales/README.md` |
| `shared/*.py` | `docs/collectors.md` |
| `dailynews/**` | `docs/workflows.md` (Evening chain), `docs/context.md` |
| `scripts/*.py` | `docs/architecture.md`, `docs/workflows.md` |
| `scheduler/**` | `scheduler/README.md` |

## Line caps

- `AGENTS.md`: 200
