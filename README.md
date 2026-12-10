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

## Key features

1. **Transaction validation** - detects missing, invalid or malformed data with the exact 400/409 error contract.
2. **Real-time fraud detection** - every event is evaluated against the live ruleset.
3. **Event ordering** - sequence-number buffering with a gap timeout; duplicates and stale events detected (409).
4. **Transaction history analysis** - features (counts, sums, minutes since, distinct values...) over the session history.
5. **Natural-language rule engine** - the desk's English rules become exact conditions, without an external AI API.
6. **Automated risk decisions** - APPROVE, HOLD or DECLINE per rule outcome and the pipeline.
7. **Account freeze protection** - a frozen account's later money-out events are declined (`ACCOUNT_FROZEN`); money coming in is still credited.
8. **Hold management** - a HOLD reserves funds until an analyst decides.
9. **Analyst verdicts** - FRAUD releases the reservation, LEGIT captures it (crediting the receiver for INTERNAL transfers).
10. **Ledger management** - per-account balances kept exact across approvals, holds, credits and verdicts.
11. **Duplicate handling** - a repeated seq returns the stored first answer, even after a rules update.
12. **Session isolation** - every night's history, accounts and holds are separate.
13. **Optional persistence** - SQLite snapshots (`NW_DB_PATH`) survive restarts.
14. **Automated testing and replay** - Night 0 replay, hand-checkable case, contract/compiler/engine tests and seeded fuzzers.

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
AI assistance: built with an AI coding agent (OpenCode / SubQ Savant).
No AI model is used at runtime.

## Assumptions and known limitations

- Rules are read with the conventions of Rule Language §1.7; unusual paraphrases
  outside those conventions fall back to a missing fact (never a crash).
- Feature history is all valid, non-duplicate events already processed, per session.
- State is in memory per session; set `NW_DB_PATH` (or keep one always-on
  instance) so a restart or a second instance cannot lose a night.
- `openapi.yaml` documents the two endpoints.
- One ruleset per session; duplicates always replay the stored first answer.
