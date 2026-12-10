# Night Watch - solution notes

A reading copy of what the problem asked, how this service answers it, worked
examples, and how it compares with other public submissions.

---

## 1. The problem in one page

Byte City Bank's grader streams simulated **banking nights** into your API. One
night = one `session_id`, made of numbered events (`seq = 1..N`), starting with
`SESSION_START` and ending with `SESSION_END`. For every event, `POST /decide`
must answer with exactly one correct JSON response.

The service has to do four jobs at once:

| Job | Why it is hard |
|---|---|
| **Order the events** | They arrive late, twice, out of order, or never. You must rebuild the seq order yourself, and never wait forever for a lost event. |
| **Keep the bank's state** | Every account has a balance. Holds reserve money, freezes block an account, analyst verdicts release or capture holds, INTERNAL transfers credit the receiver. |
| **Read the live rules** | The risk desk writes rules in **plain English** and replaces the whole ruleset mid-night. Each rule must become an exact rule (condition, outcome, stop flag) and run against the night's history. |
| **Answer exactly** | Field names, enums, reason-code order, status codes: all compared field by field. |

There is exactly one correct answer per event, and the rules are graded by their
effect: every fact, decision, reason and matched rule they change is a mark lost.

### Scoring dimensions (100 marks)

Facts & features 18 · Rule engine 14 · Concurrency 12 · Out-of-order 12 ·
Consequences (Taka) 12 · Ledger 10 · Idempotency 9 · Validation 7 · Isolation 6.

---

## 2. The shape of the solution

```
POST /decide
  |
  +- validate the event            app/models.py   -> 400 error contract
  |
  +- per-session ordering          app/engine.py   -> buffer, gap timeout, duplicates
  |
  +- money pipeline                app/engine.py   -> Problem Statement §10.2
  |    1 money in -> 2 frozen -> 3 funds -> 4 rules
  |    5 hold capacity -> 6 freeze -> 7 apply + store
  |
  +- rule engine
        app/compiler.py   English text -> {"all"/"any"/"not"/leaf}
        app/evaluator.py  exact operator semantics
        app/facts.py      the keyword table as data + built-in facts
  |
  +- response stored under its seq  (a duplicate always repeats the first answer)
```

Files:

| File | Role |
|---|---|
| `app/main.py` | FastAPI app: `/health`, `/decide` |
| `app/models.py` | validation with the exact 400/409 error codes |
| `app/engine.py` | sessions, ordering, ledger, holds, freezes, analyst verdicts, pipeline |
| `app/compiler.py` | spoken English → exact rule |
| `app/evaluator.py` | operators: strict JSON types, `is_missing`, `contains_any` |
| `app/facts.py` | 39 features as declarative descriptors + built-in facts |
| `app/store.py` | optional SQLite snapshots (`NW_DB_PATH`) |
| `tests/`, `fuzz.py`, `replay.py`, `cases/` | verification |

---

## 3. Ordering: the part that is invisible in the happy path

The grader can deliver seq 4 before seq 3 (the "out-of-order wave", stagger at
most 100 ms). The service must not answer 4 before 3, because 4's facts and
balances depend on 3.

**How we do it.** Each session owns an asyncio task and a buffer. The processor
always works on `next_seq`:

- `next_seq` is buffered → process it, answer its request, advance.
- a later seq is buffered but `next_seq` is missing → wait up to
  `gap_timeout_ms` (1500 ms) for it, then **give up**: advance `next_seq` to the
  smallest buffered seq.
- nothing later is buffered → sleep until something arrives.

**Worked example (Night 0).** Delivered 4 then 3:

1. seq 4 arrives. Buffer has only 4, next expected is 3 → start the 1500 ms wait.
2. seq 3 arrives ~50 ms later. Both are processed in order (3, then 4), each
   HTTP request gets its own answer.
3. A *late copy* of a given-up event arrives at least 4 s later → it is behind
   `next_seq` with no stored answer → `409 STALE_SEQ`.

The timeout is why the service can never hang: a lost event costs at most
1.5 s per gap, far inside the 8 s request limit.

---

## 4. Idempotency: three cases for the same seq

The same event may arrive twice (same seq, same payload). A duplicate must get
**exactly the answer you gave the first time**, even if the rules changed since.

| Situation | Answer |
|---|---|
| seq already answered, same payload | the stored answer, byte for byte |
| seq already seen, different payload | `409 PAYLOAD_MISMATCH` |
| seq behind the night's progress, never seen | `409 STALE_SEQ` |
| seq is being processed right now | the duplicate awaits the same in-flight result |

This is why the response for every seq is stored - and why a duplicate never
re-applies a money effect or an analyst verdict.

---

## 5. Reading the English rules

A rule arrives as one sentence, plus only `id`, `priority`, `enabled` as JSON:

> *"If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer
> to a payee they have never paid before, and on top of both of those either the
> amount is 50000 Taka or more or the account has already sent 1 or more
> outgoing payments (transfers, MFS cash-outs, card payments or bill payments)
> in the 10 minutes before this one, then decline it as an account takeover,
> freeze the account, and don't check any further rules."*

The compiler:

1. **splits off the outcome** - `decline`, reason words, `freeze the account`,
   `don't check any further rules` → `{decision: DECLINE, reason: ACCOUNT_TAKEOVER,
   freeze: true}`, `stop: true`;
2. **parses the condition** into `all` / `any` / `not` / leaves, following the
   desk's conventions (`both … and …`, `either … or …`, spoken lists like
   `three things: …`, `it is not the case that …`);
3. **links each leaf to the keyword table** - event fields, built-in facts, or
   features matched by their components (aggregation + event types + shared key +
   window + filter).

The example above compiles to:

```json
{"all": [
  {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
  {"fact": "counterparty.is_new", "op": "eq", "value": true},
  {"any": [
    {"fact": "event.amount", "op": "gte", "value": 50000},
    {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}
```

Two conventions that are easy to get wrong:

- **"or more" is not a disjunction.** `either X or Y` splits, but
  `50000 Taka or more` is one comparison. Our parser masks comparators before
  splitting.
- **Anything the table does not define reads a missing fact.** A rule about a
  "risk score" never matches - we must not invent the feature.

---

## 6. Facts, features and strict types

Facts are computed only for events that reach the rule engine, and only for
keywords that an **enabled** rule reads. Every fact is echoed with `null` when
missing; `event.*` fields are never echoed.

Features are one declarative table (`app/facts.py`), for example:

```python
"f.out_count_10m": Feat(_OUT, "account_id", "count", 10),
"f.dev_people_60m": Feat({"LOGIN", "TRANSFER"}, "device_id", "n_distinct", 60,
                        distinct="customer.id"),
```

so adding a wording variant is data, not code.

**Strict typing example.** The payee *is* new, but this rule never matches:

```json
{"fact": "counterparty.is_new", "op": "eq", "value": 1}
```

`true` is not the number `1`. Booleans are not numbers, and `neq`/`not_in` are
also false on a type mismatch - only a surrounding `not` can flip that, and that
is intended.

**Missing example.** On a TRANSFER, `event.merchant.category` is missing:
`eq "GROCERY"` is false, `is_missing` is true, and
`not (is_missing)` is true.

---

## 7. The ledger, worked end to end

From `cases/case_hold_capacity.json` (replay it with
`python replay.py cases/case_hold_capacity.json`). Account A-1 starts at 5000,
capacity is 1 hold per hour, rule R-H1 holds new-payee transfers.

| seq | event | what happens | answer |
|---|---|---|---|
| 1 | SESSION_START | config stored | ACK |
| 2 | TRANSFER 3000, new payee | R-H1 → HOLD, 3000 reserved | HOLD, `balance_after 2000`, capacity 1/1 |
| 3 | TRANSFER 2500 | funds check **before** rules: 2000 < 2500 | DECLINE `INSUFFICIENT_FUNDS`, balance 2000 |
| 4 | ANALYST_VERDICT FRAUD on 2 | reservation released | ACK (balance back to 5000) |
| 5 | TRANSFER 2500 | R-H1 matches, capacity used up | APPROVE `HOLD_CAPACITY_EXCEEDED`, matched rules still `[R-H1]`, balance 2500 |
| 6 | SESSION_END | - | ACK |

Notice seq 3: the bank checks money before it reads rules. Notice seq 5: the
decision is downgraded to APPROVE but `matched_rules` does not change.

---

## 8. Why this submission is competitive

- **Night 0 matches exactly, delivery by delivery** (7/7, including the
  out-of-order wave), and it is checked by the test suite, not by eye.
- **Deterministic rule reading.** Many teams call an LLM at request time to
  translate rules (Gemini/Groq/Claude). That can parse more paraphrases, but it
  brings a key dependency, latency inside the 8 s limit and non-determinism. Our
  compiler is a pure function: no key, milliseconds, same input → same answer. We
  keep the LLM out of every scored field.
- **Exact contract.** All documented 400/409 codes, the 400-vs-422 distinction,
  sanitized responses, no 500s on malformed input (fuzzed).
- **Order independence is tested, not assumed.** We deliver random nights twice
  - ordered and shuffled - and require identical answers per seq.
- **Duplicates repeat the stored answer** even across rule changes, and never
  re-apply money effects.
- **Optional persistence** (`NW_DB_PATH`) so a restart does not lose a night, and
  a snapshot restore test.
- **The keyword table is data**, so wording variants are cheap to add.

Honest limits: the English parser covers the published conventions; a rule
phrased far outside them reads a missing fact (safe, never a crash) where an
LLM hybrid might have guessed better. Multi-instance deployments need a shared
store; without `NW_DB_PATH` state is per process.

---

## 9. Verification at a glance

```bash
python replay.py                                   # Night 0: 7/7 exact
python replay.py cases/case_hold_capacity.json      # custom night: 6/6 exact
python -m pytest -q                                # 40 tests
python fuzz.py                                     # 25 random nights + invariants
```

The suite covers: the Night 0 replay, the custom case, the error contract,
unknown session/account, duplicate-after-rule-change, payload mismatch, stale
seq, ooo waiting, ledger/funds, compiler unit cases, combined outcomes, stop
rules, internal transfer credit, freeze, concurrent bursts and duplicates,
restart persistence, and seeded random/mutation fuzzing.
