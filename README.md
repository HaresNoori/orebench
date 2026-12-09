# OreBench

**Find out whether an AI model can reason like a mining Competent Person.**

OreBench is an expert-written benchmark of mining geoscience and mining finance reasoning: resource statements, scoping-study flaws, contained metal, drill intercepts and project risk.

## Who it is for

- AI labs and evaluation teams that need a domain test beyond general science questions.
- Mining investors, lenders and advisers deciding how far to trust an AI tool on technical reports.
- Geologists and mining engineers who want to see how current models handle practitioner judgement.

## What you get

- A public sample of 30 expert-written items across 8 categories, each with a reference answer, a weighted rubric and numeric checks.
- Published scores for three frontier models, so you can compare your own model against them.
- A held-out item bank, available to evaluation teams on request.
- A test harness for Anthropic, OpenAI and Google models, with an optional Inspect backend.
- Tools that build a results table, check a run and write a reproducibility record.
- An offline dry run that needs no keys and no network.

## Proof

[`RESULTS.md`](RESULTS.md) publishes the v0.1 preliminary results on the 30-item public sample (single run per model):

| Model | Overall | Numeric pass |
|---|---|---|
| claude-opus-5-5 | 96.1% | 96/97 |
| claude-sonnet-5-5 | 95.4% | 96/97 |
| gpt-6.1-sol | 91.3% | 97/97 |

## Quick start

```bash
python -m pip install pytest      # the harness has no runtime dependencies
python -m pytest -q                # tests; pass without the private bank present
python -m mgeval --dry-run         # whole pipeline offline: no keys, no network
```

The dry run uses mock models, so its scores are not model results. Live runs, Inspect and the repository layout are in [`docs/USAGE.md`](docs/USAGE.md).

## Work with us

MinEx Associates (https://minex.org) or Hares Noori, Mining Specialist (https://haresnoori.github.io).

## Licence

Code: MIT (see [`LICENSE`](LICENSE)). Public benchmark items and taxonomy: CC BY 4.0 (see [`LICENSE-DATA.md`](LICENSE-DATA.md)); attribute as "OreBench, Hares Noori (2026)". The held-out bank is not distributed.
