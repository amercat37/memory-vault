# model_tests/

Tools for **picking the best models for your hardware** — not regression tests.
They run candidate models against a fixed set of synthetic notes and score them,
so you can choose a `SANITIZE_MODEL` / `EMBEDDING_MODEL` before committing to one.
Results are cached to `*_results.json`; an already-tested model is skipped (delete
its entry to re-test).

## Benchmarks — need Ollama

| File | Measures | Output | Notes |
|---|---|---|---|
| `sanitize_test.py` | PII-detection quality across sanitize models | `sanitize_results.json` | Pulls each model in its list, runs the test notes, scores detections. Deletes only models it pulled itself this run (keeps your configured model and anything already installed). Reads the same `OLLAMA_NUM_CTX` / `OLLAMA_NUM_PREDICT` / `OLLAMA_TEMPERATURE` `.env` vars as the pipeline, so it mirrors production; with the default `OLLAMA_TEMPERATURE=0` runs are deterministic (reproducible scores). |
| `embedding_test.py` | Retrieval/semantic-search quality across embedding models | `embedding_results.json` | Same pull/guarded-delete behavior. Reads its inputs — the `embed_test_*` fixtures — from `my-vault` in CouchDB (read-only; **see the setup note below**), computes similarity in-memory, never writes to Qdrant. OpenAI is tested only if `OPENAI_API_KEY` is set (a few cents). |

> **`embedding_test.py` needs its fixtures in your vault first.** It reads the `embed_test_*`
> notes from `my-vault`, so copy `test_notes/embed_test_*.md` into your Obsidian `my-vault` and
> let LiveSync sync them before running it — otherwise it exits with *"No test notes found."*
> (`sanitize_test.py` is self-contained and needs no setup.)

Run:
```bash
docker exec memory-vault-tools python3 model_tests/sanitize_test.py     # PII-detection quality
docker exec memory-vault-tools python3 model_tests/embedding_test.py    # retrieval quality
```

## Grader guard — pure unit, safe, run anywhere

| File | Tests | Notes |
|---|---|---|
| `sanitize_scorer_test.py` | `score_result` / `_norm` from `sanitize_test.py` | Deterministic check that the benchmark's **scorer** is correct: it normalizes separators (so `(289) 441-7823` matches `2894417823`), correctly **fails** an under-detection (area-code-only ≠ a full phone number — guards bug #28), and flags false positives. No Ollama, no DB. |

This lives in `model_tests/` (not `automated_tests/`) because the functions it
tests are defined only inside `sanitize_test.py` — a test has to sit where its
subject does. It's a guard on the benchmark's grader, so keep it as long as
`sanitize_test.py` exists.

Run:
```bash
python3 model_tests/sanitize_scorer_test.py
```

## Fixtures & outputs (not tests)

| Path | What |
|---|---|
| `test_notes/*.md` | Synthetic, all-fabricated fixtures. The `embed_test_*` notes are `embedding_test.py`'s inputs — copy them into your `my-vault` so LiveSync syncs them to CouchDB (it reads them from there, not from disk). `sanitize_test.py` uses its own inline test cases and doesn't read this folder. |
| `sanitize_results.json`, `embedding_results.json` | Cached benchmark output. Delete an entry to re-test that model. |

---

See `../automated_tests/README.md` for the production-code test suites.
