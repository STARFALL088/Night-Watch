# Night Watch - ByteCity AI Hackathon (RUET CSE Fest 2K27, Mission 01)

Real-time fraud rule engine for Byte City Bank. The grader streams simulated
banking nights into `POST /decide`; the service orders the events, keeps the
bank's state (balances, holds, freezes), compiles the risk desk's spoken-English
rules into exact rules and evaluates them, synchronously.

## Endpoints

- `GET /health` -> `{"status":"ok"}`
- `POST /decide` -> one event JSON in, one response JSON out (see Problem Statement §7-8)

## Run

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Docker:

```bash
docker build -t night-watch .
docker run -p 8000:8000 night-watch
```

Optional environment variable: `NW_DB_PATH` (for example `/data/nightwatch.db`)
enables SQLite snapshot persistence so a restart does not lose a night. Leave it
unset on serverless hosts; no external services are required either way.

## Test

```bash
python replay.py        # replays the official Night 0 file, delivery by delivery
python -m pytest -q     # Night 0 replay + API contract tests
```

Night 0 (including its out-of-order wave) matches all 7 deliveries exactly, and
`cases/case_hold_capacity.json` is a second hand-checkable night (hold capacity,
funds check, analyst FRAUD release). CI runs both on every push
(`.github/workflows/ci.yml`).

## How it works

```
POST /decide
  -> validate (400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE,
               UNKNOWN_SESSION, UNKNOWN_ACCOUNT)
  -> per-session ordering (seq buffers, gap timeout, duplicates, STALE_SEQ / PAYLOAD_MISMATCH)
  -> money pipeline (Problem Statement §10.2):
       money in -> frozen -> funds -> rule engine -> hold capacity -> freeze -> apply
  -> response stored under its seq (a duplicate always repeats the first answer)
```

- `app/models.py` - request validation with the exact error contract.
- `app/engine.py` - sessions, ordering, ledger, holds, freezes, analyst verdicts, pipeline.
- `app/compiler.py` - English rule text -> exact condition tree (all/any/not/leaf).
- `app/evaluator.py` - exact operator semantics (strict JSON types, `is_missing`, `contains_any`).
- `app/store.py` - optional SQLite snapshot store (`NW_DB_PATH`).
- `app/facts.py` - the keyword table as data: every feature's aggregation, source
  event types, shared key, window, filter and "current event counts" flag, plus the
  built-in facts.

## AI approach and models

The rule compiler is a symbolic natural-language parser built for this problem:
it recognises the desk's published wording conventions (Rule Language §1.7) and
links phrases to the keyword table. **No external LLM is used at runtime** - no
API key, no network dependency, deterministic and fast (< 10 ms per event).
MODELS: none (no ML model is loaded; the language handling is deterministic).

## Assumptions and known limitations

- Rules are read with the conventions of Rule Language §1.7; unusual paraphrases
  outside those conventions fall back to a missing fact (never a crash).
- Feature history is all valid, non-duplicate events already processed, per session.
- State is in memory per session; set `NW_DB_PATH` (or keep one always-on
  instance) so a restart or a second instance cannot lose a night.
- `openapi.yaml` documents the two endpoints.
- One ruleset per session; duplicates always replay the stored first answer.
