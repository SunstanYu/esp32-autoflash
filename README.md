<div align="center">

# esp32-autoflash

**An autonomous compile → flash → capture → judge → fix loop for ESP32 firmware.**

Every action lands on a real board, and none of them can be undone.

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/orchestration-LangGraph-1C3C3C)
![Claude Agent SDK](https://img.shields.io/badge/code%20edits-Claude%20Agent%20SDK-D97757)
![ESP32-S3](https://img.shields.io/badge/hardware-ESP32--S3%20in%20the%20loop-E7352C)

English · [简体中文](README.zh-CN.md)

</div>

---

`esp32-autoflash` closes the debugging loop around a physical ESP32-S3. It builds the
firmware, flashes it, captures serial output, decides whether the run passed, and — when it
didn't — chooses what to do next and does it. Every run leaves a structured record in
`runs/<run_id>.json`, which is what the evaluation harness and the dashboard read.

The control flow is a **LangGraph state machine**. Hardware access goes through
[embedded-mcp](https://github.com/SunstanYu/embedded-mcp). The **Claude Agent SDK** is
invoked at exactly one node: the one that edits code.

> **This needs hardware.** The loop closes on a physical ESP32-S3 over USB. Everything
> around it runs without a board: the judging layer, retrieval, the bug corpus under `--dry`,
> the dashboard, and the entire test suite.

![Replaying a run: state graph on the left, step cards on the right](docs/dashboard-flow.png)

**Contents** · [Highlights](#highlights) · [A run, end to end](#a-run-end-to-end) · [How it works](#how-it-works) · [Getting started](#getting-started) · [Capabilities](#capabilities) · [Evaluation](#evaluation) · [Testing](#testing) · [Project layout](#project-layout) · [Status and scope](#status-and-scope)

## Highlights

- **Failure has seven exits, not one.** A model picks among them; the code decides when to stop.
- **Backtraces resolve to source lines.** `Backtrace: 0x420015a3:...` becomes `stats() at sketch.ino:47`.
- **Crash forensics survive a dead USB stack.** When the serial log is gone, the core dump is read back from flash.
- **The fixer has no shell.** It is given `Read / Edit / Glob / Grep` and nothing else — there is no guardrail to bypass.
- **Retrieval over the 1531-page technical reference manual**, with a measured Hit@1 rather than a vibe.
- **A bug-injection evaluation harness**, because without numbers this is just an elaborate debug script.
- **A single-file dashboard** that replays any run step by step, with shareable deep links.

## A run, end to end

An injected null-pointer write, found and fixed with nobody watching. Taken from
`runs/eval-r01-null-deref.json` — 119 seconds, one fix round, one edit.

**1 · It compiles, flashes, and reads the port.** The firmware boots and reports on
schedule. Every number is zero.

```
BOOT_OK
STATS n=1 avg=0.00 min=0.00 max=0.00
STATS n=2 avg=0.00 min=0.00 max=0.00
...
STATS n=8 avg=0.00 min=0.00 max=0.00
```

**2 · The judging layer says what it knows, and stops there.** It is pure code, and zeroed
readings do not tell it whose fault they are:

> Readings stuck at 0 across 11 samples — **cause unattributed**: the code may be corrupting
> the data, or the sensor/wiring may be at fault. Handed to the diagnose node.

Note what it declined to do. The verdict is `AUTO_FIX` with a *located symptom*, not a
diagnosis. Guessing "code bug" here is how a harness starts editing around a loose wire.

**3 · The diagnose node reads the source and picks one of seven actions.** It chose *edit
code*, and had to justify it:

> Source read: `stats()` line 51 is `float *bad = nullptr; *bad = 1.0f;` — a stray pointer
> write, unrelated to the statistics logic, very likely corrupting the stack or adjacent
> memory and pinning avg/min/max at 0. `readSample()`, `push()` and the main loop are
> themselves correct. This is not a hardware problem.

**4 · The fix node edits, and can do nothing else.** It holds `Read / Edit / Glob / Grep` —
no shell, no flashing, no board:

```diff
-  float *bad = nullptr; *bad = 1.0f;
   *avg = sum / filled;
```

**5 · Recompile, reflash, re-read, judge again.**

```
BOOT_OK
STATS n=1 avg=26.40 min=26.40 max=26.40
...
STATS n=8 avg=26.40 min=26.40 max=26.40
```

`PASS` — all four conditions in `test_spec.md` met.

The same record drives the dashboard's flow tab, so any run can be replayed step by step
after the fact.

<sub>Verdict reasons and decision rationales are stored in Chinese; the two quoted passages
are translated. See <a href="#status-and-scope">Status and scope</a>.</sub>

## How it works

### The loop

```
START → status → compile ──ok──→ flash ──ok──→ read serial ──PASS──→ done
                    │              │               │
                    │ fail         │ link failure  │ auto-fixable
                    └──────────────┴───────────────┴──→ ★ diagnose
                                                            │
      ┌───────────┬────────────┬───────────┼──────────┬──────────┬────────────┐
   edit code   re-capture   look up docs  reflash   probe board  ask human  escalate
      ↓            ↓             ↓           ↓           ↓           ↓          ↓
    fix →       read         fix         flash      forensics    wait      done
   compile      serial                                  ↓           ↓
                                                    diagnose   read serial
```

### Architecture: two frameworks, two layers

The most common misreading of this project is that LangGraph and the Agent SDK overlap.
They don't — they govern different layers.

| Framework | Lives in | Governs |
| --- | --- | --- |
| LangGraph | `graph.py` only | control flow, termination |
| Claude Agent SDK | `fixer.py` only | one decision: "given this error, change the code" |

> LangGraph decides **what happens next**. The Agent SDK is called once, inside the fix step.

### The diagnose node

This node is the project's only point of model autonomy. A failure used to funnel into
"edit the code" no matter what it was; a real engineer seeing a board reboot in a loop reads
the full boot log first.

| Action | When it applies |
| --- | --- |
| Edit code | Cause is clear — compile error, backtrace points at a line |
| Re-capture | Not enough information — reset loop suspected but only a fragment was seen |
| Look up docs | Register or API semantics are in question → triggers retrieval over the TRM |
| Reflash | The previous flash may not have taken effect |
| Probe board | Unsure whether the board is running the image that was just flashed |
| Ask human | **Cannot decide** — a fact only a person has (what is wired to this board, what a constant physically means) |
| Escalate | **Decided** — the conclusion is that code cannot fix this |

The last two are separate actions because they are separate situations. Merged into one, a
model with no legitimate way to say "I don't know" will package the uncertainty as a hardware
conclusion instead.

The node **decides but does not execute**; execution belongs to the corresponding node. So:

| | Decided by |
| --- | --- |
| What happens next | the **model** (seven-way choice) |
| Which actions exist at all | code — it cannot invent new ones |
| When the loop must stop | **code** — budgets are checked *before* entering diagnose |

### Determinism budgets

Three limits, all enforced in code, none reachable by the model:

| Budget | Limit | Counts |
| --- | --- | --- |
| `MAX_FIX_ROUNDS` | 3 | code-edit rounds |
| `MAX_FLASH_RETRY` | 2 | link-level flash **failures** (= 3 attempts) |
| `MAX_DECISIONS` | 8 | diagnose decisions in total, whatever was chosen |
| `MAX_DOC_LOOKUPS` | 2 | documentation lookups per run |

The third exists because the first two don't cover it: "reflash" on a *successful* flash
increments neither the fix-round counter nor the failure counter, so a model that keeps
choosing it can spin forever. `recursion_limit` is a watchdog, not a termination condition —
it reports "recursion exceeded" and nothing about what happened.

### Verdicts

`judge.py` is a pure function implementing the PASS conditions in `test_spec.md`:

| Verdict | Meaning | Next |
| --- | --- | --- |
| `PASS` | all conditions met | done |
| `AUTO_FIX` | compile error / crash / missing marker / value out of range | fix node, with a `fix_hint` |
| `ASK_HUMAN` | flash refused, serial unreadable, budget exhausted | done |
| `INFRA_ERROR` | **the harness itself broke** — expired auth, quota, model unreachable | done, and excluded from all evaluation statistics |

The `fix_hint` is produced by the judging layer, so the fix node receives *a located problem
plus context* rather than "look around and see what's wrong". The judging layer understands
`test_spec`; the fix layer only edits code.

### Guardrails: capability denial, not interception

Hardware operations are performed by nodes directly. The model cannot reach them:

```python
# fixer.py — the fix node's entire capability set
tools=["Read", "Edit", "Glob", "Grep"]     # no Bash, no MCP tools
```

Blacklisting shell commands is a losing game — `cd /tmp && arduino-cli`, absolute paths and
`;` chaining all get through. You cannot bypass a capability you were never granted.
`mcp_tools.py` does not even wrap `erase_flash`; it is physically unreachable from a node.

## Getting started

### Prerequisites

- **Hardware** — Adafruit ESP32-S3 Feather 8MB, no PSRAM (board type is set in `config.py`)
- **arduino-cli** with the `esp32:esp32` core installed
- **[embedded-mcp](https://github.com/SunstanYu/embedded-mcp)** checked out at `~/code/embedded-mcp`
  (override with `EMBEDDED_MCP_PATH`)
- **Python 3.10+** — LangGraph requires it

### Install

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### Run

```bash
.venv/bin/python run.py                     # one closed loop against the attached board
.venv/bin/python run.py --max-rounds 5      # raise the fix-round budget
.venv/bin/python run.py --run-id my-test    # name the record
```

A structured record lands in `runs/<run_id>.json`.

## Capabilities

### Backtrace resolution

A crashed firmware prints hex addresses, which mean nothing to a language model:

```
Guru Meditation Error: Core 1 panic'ed (StoreProhibited)
Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 ...
```

`backtrace.py` resolves them with `addr2line` against the build's `.elf`:

```
Backtrace (resolved to source):
  ★ #0  stats() at sketch.ino:47
  ★ #1  loop()  at sketch.ino:72
    #2  panic_print_registers at panic_arch.c:38
★ marks your own code — start there.
```

It discovers the toolchain (Xtensa and RISC-V), locates the `.elf`, and marks user frames.
Resolution failures return a readable reason instead of raising: this is a diagnostic aid and
should never take the loop down with it.

### Core-dump forensics

The ESP32-S3 implements USB CDC **in firmware**. When the firmware panics, the CDC stack dies
with it — and the panic message is printed *after* the crash, so it never reaches the host.
Serial capture cannot be relied on for crash evidence on this hardware.

The Arduino-ESP32 core compiles core dumps in by default
(`CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y`). The panic handler writes registers and all task
stacks to a flash partition as ELF; after the reboot, CDC re-enumerates and `esp-coredump`
reads it back. `coredump.py` is wired into the crash branch of `judge_serial`: **when the
serial log yields no backtrace, evidence is pulled from flash instead.**

This requires a `coredump` partition in the partition table.

### Datasheet retrieval (RAG)

`docs_rag.py` backs the "look up docs" action. The criterion for using retrieval at all is
simply whether the document fits in the context window:

| Document | Size | Fits a 200K window? |
| --- | --- | --- |
| Datasheet | 87 pages ≈ 42K tokens | yes → no retrieval needed |
| **Technical Reference Manual** | **1531 pages ≈ 578K tokens** | **2.9× the window → needed** |

Three properties of the index:

- **Vector search, not keyword** — the table of contents has extreme title-word frequency and wins every keyword query.
- **Structure-aware chunking by section number** — fixed-size chunking cuts register tables in half.
- **The table of contents is stripped upstream** — it defeats keyword search, survives vector search, shatters into hundreds of fragments during chunking, and produces NaNs. Removing it once at ingest solves all four.

Retrieval is **hybrid**: semantic × 0.8 + keyword substring coverage × 0.2. PDF extraction
drops spaces (`Interrupttypeselection`), which affects roughly a quarter of TRM chunks and
breaks any tokenizer-based match; substring matching is immune to it, and register names
carry underscores that survive the mangling.

```bash
.venv/bin/python docs_rag.py --build                  # build the index (minutes, first time)
.venv/bin/python docs_rag.py "GPIO output enable register"
.venv/bin/python eval/run_rag_eval.py                 # retrieval quality, seconds, no board
.venv/bin/python eval/run_rag_holdout.py              # held-out set
```

Retrieval quality is scored on fact strings that must appear in the retrieved chunks —
register names and similar tokens that are unique and never paraphrased. No model acts as
judge.

### Board recovery

```bash
.venv/bin/python recover_board.py --check    # report state
.venv/bin/python recover_board.py            # recover
```

When firmware panics in a loop, CDC enumerates and drops repeatedly, `/dev/cu.*` flickers in
and out, and esptool reports `Device not configured`. During batch evaluation of crash-class
bugs this is the norm, not an accident.

The strategy is not to wait for the port to stabilize but to **retry fast enough to catch the
enumeration window** — a few hundred milliseconds each time. `esptool --before default-reset`
pushes the board out of its crash loop first, which is what lets arduino-cli attach at all.
`eval/run_eval.py` runs this check after every case.

### Soak monitoring

Every path in the main loop ends at "change the code". But most real defects are found by
**watching**, not editing: a board that disappears from USB, a task that quietly stops
reporting, a slow drift, a leak that only shows up after an hour.

```bash
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --calibrate   # ~2 min, no flash
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --minutes 10
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml
```

| Intent file | Shape | Watches |
| --- | --- | --- |
| `starved-tasks.yaml` | always-on, continuous serial | long-run stability of four tasks: no heap leak, no task silently stopping |
| `starved-logger.yaml` | sample then sleep 10s, intermittent serial | that the wake/sleep cycle itself does not degrade |

`--calibrate` is **not optional**. It validates the criteria against real output, and the two
values that are easiest to get wrong (`period`, `max_gap`) can only be measured. Thresholds
set too wide miss a 2× slowdown; set too narrow they will certainly produce false alarms on a
cadence nobody measured.

**Intent files are validated at load.** Anything provably unsatisfiable is rejected before the
board is tied up for an hour:

| Rejected | Why |
| --- | --- |
| `window > 120s` | the server **silently** clamps to 120 — you would think you were sampling 300s |
| `period > window` | healthy firmware can legitimately produce zero hits in a window |
| `max_gap < window + period` | the alarm threshold sits below one window; a single jitter fires it |
| `max_gap ≥ total duration` | the full run cannot accumulate that much silence — the rule does nothing |
| `min_windows × window > total duration` | same, along the time axis |
| a pattern that does not match its own `sample` | `[SUPERV]` as a regex is a *character class* and matches nothing |
| `max_absent < window` | a single absent window necessarily trips it; tolerance is zero |
| missing `period` / `max_gap` | the error must **name the field**, not report "unparseable duration None" |
| unknown keys | silently ignoring them turns a typo into "not configured" while the author believes otherwise |

**Sampling is not continuous recording.** `read_serial` is clamped to 120s by both schema and
server, the port opens and closes per call, and the return is a 4000-character tail. Four
fields are computed server-side before truncation and are therefore fully trustworthy: line
count, empty-output flag, crash-keyword hits, and reset-marker count. Criteria are built on
those; body text is corroborating evidence and conclusions state which basis they used.

Each body-text rule resolves to **hit / miss / undecidable** per window, not a boolean. A hit
is always trustworthy — truncation can only cause you to miss one. A miss inside a truncated
window is not. Treating undecidable as a miss reports "it stopped" when the truth is "this
window was not fully seen". Reports state decidable-windows / total-windows per rule; a rule
that is undecidable in more than half its windows is reported as **undetermined**, never as
passing.

Reports are written as `runs/soak-<id>.md` (for people) plus `runs/soak-<id>.json` (evidence,
re-judgeable). A report that only says "no problems" is worth as much as no report, so the
structure is pinned by tests: every declared criterion must appear; a "pass" must carry a
**margin** number; "undetermined" may not be folded into "pass"; and a closing section stating
the limits of this observation is mandatory.

### Dashboard

```bash
python3 tools/build_dashboard.py && open dashboard.html
```

Reads `runs/*.json`, strips the large blobs, inlines the rest into a template, and emits a
self-contained single page. **No new dependencies, no changes to existing code, read-only.**

Three tabs share one filter row and a coverage banner. The banner is permanent and does not
follow the filters — a denominator that moves makes "44 runs have cost data" read as "the
average over 98".

**Action trace** — run list on the left; click a row to expand per-round actions on the right:
the verdict and its checks, which lines were actually changed, which sources retrieval hit and
at what relevance, and which action the model chose and why.

![Action trace: run list and per-round drill-down](docs/dashboard-trace.png)

**Cost and outcome** — KPI row, cost × pass rate by family, a paired model-routing comparison,
and token composition by stage, call site and model.

![Cost and outcome: KPIs and per-family comparison](docs/dashboard-cost.png)

**Run flow** — the state graph on the left, a stack of step cards on the right. Drag the
scrubber or press play: the current node is highlighted, the current transition is emphasised,
and each node is annotated with how many times it has been entered *so far*. New cards are
inserted at the top; older ones sink and dim.

Four decisions worth knowing about:

- **Topology is parsed from the AST of `graph.py`**, not transcribed. A hand-drawn diagram does not follow `build()`, and a diagram that looks right but isn't is worse than none — it never errors.
- **The path is recorded, not reconstructed.** `read serial` and `re-capture` are the same function in `build()`, and the forensics / wait / lookup back-edges leave no trace in the results. A cumulative `trace` field is appended at node-registration time, so the node *name* disambiguates them.
- **No averages where data is missing.** Cost instrumentation was added partway through; the banner says exactly how many runs have it, and per-family tables show "runs" and "with cost" as separate columns.
- **Unjoinable records are shown as unjoinable.** Decisions are attached to rounds by `reason_seen == round.reason`; the ones that do not match are listed separately rather than guessed into place.

Runs recorded before `trace` existed have no path to replay. The flow tab shows the static
graph for those and says so, rather than drawing an inferred highlight.

#### Deep links

The address bar carries the full view state, and every interaction syncs into it:

```
dashboard.html#tab=flow&run=demo-window-fix&step=7
dashboard.html#tab=trace&run=as7343-bringup-01&fam=as7343-bringup
```

`tab` / `run` / `step` / `fam` / `out` / `cost` / `theme` are all accepted; anything omitted
falls back to its default. The three screenshots above are captured by
`tools/shoot_dashboard.sh` from those links, so they can be regenerated after a UI change
without clicking anything.

## Evaluation

`eval/` holds a bug-injection harness. It is the difference between this project and "pointing
a coding agent at a board": without numbers, there is nothing to compare.

```bash
.venv/bin/python eval/run_eval.py              # full sweep
.venv/bin/python eval/run_eval.py --dry        # verify injection only, no hardware
.venv/bin/python eval/report.py --compare      # diff the last two rounds
.venv/bin/python eval/report.py --history      # every round in one table
.venv/bin/python eval/corpus.py                # list the corpus for the active profile
```

`run_eval.py` makes one minimal model call before starting, to confirm authentication. Two
consecutive `INFRA_ERROR`s trip a circuit breaker. Both exist because a sweep that burns an
hour of board time on expired credentials produces something worse than nothing: plausible
data saying the agent failed to fix anything.

### The corpus

Cases are grouped as compile / runtime / behavior, and most roots appear as **several surface
forms**:

| Variant group | Examples |
| --- | --- |
| Null pointer | `nullptr` literal / `NULL` macro cast / read instead of write / **valid value then nulled** |
| Array overrun | modulo removed / **modulo base doubled** / loop bound uses `WINDOW` |
| Divide by zero | expression always zero / **guard `>` written as `>=`** |
| Compile error | semicolon, paren, type, misspelled call, `const` reassigned, missing brace |
| Output contract | marker misspelled, field renamed, **min/max swapped**, wrong divisor, counter frozen, reading hardcoded |

One writing per defect class cannot distinguish "understands this class" from "memorised this
instance". Where an agent gets half a variant group right, it matched a surface pattern rather
than the root cause — and a single-case corpus can never surface that.

Two self-checks guard the corpus itself: every injection point must match **exactly once** in
the golden source (zero or multiple matches is an error, never a silent skip), and `--dry`
asserts that compile-class cases fail to build while runtime and behavior cases build cleanly.

### Results

| Measurement | Metric | Result |
| --- | --- | --- |
| Bug injection, real board | behavioral correctness | 100% (13 valid cases) |
| | auto-fix success | 100%, averaging 1.0 fix round |
| | mis-fix rate | 0% |
| Hardware-in-the-loop, no model | judging-layer accuracy | 12/12 |
| Retrieval, 33 questions | Hit@1, vector → hybrid | 82% → 94% |
| Paired model routing, 19 cases | cost, Haiku vs Sonnet | −11.4%, 18/19 identical outcome |

Retrieval weight was selected on a merged set of 33 questions — an 18-question tuning set plus
a 15-question held-out set with no topic overlap — after tuning on the first set alone proved
to transfer nothing. The two sets differ by 1 point at the chosen weight.

Counts drift as the corpus changes; take `eval/corpus.py` and `eval/report.py --history` as
the source of truth rather than the numbers written here.

### Decision quality

Final outcomes hide process: taking three detours and getting it right in one shot look
identical under "auto-fix success rate". The diagnose node is the only place the model decides
anything, so it is scored separately.

```bash
.venv/bin/python eval/decision_eval.py
.venv/bin/python eval/decision_eval.py --glob 'cmp-haiku-*.json'
```

There is no single correct answer per case. Each observed symptom maps to an **acceptable** set
and a **clearly wrong** set, with everything else landing in between; classification is by the
symptom the judging layer reported, not by case id. Alongside per-decision rates the harness
reports decisions per run and in-place looping, because per-decision metrics alone score "six
re-captures" and "one re-capture" the same.

## Testing

```bash
.venv/bin/python tests/run_all.py            # full suite: no hardware, no network, no model
.venv/bin/python tests/run_all.py --live     # the layer that needs a board or credentials
.venv/bin/python tests/test_graph.py         # or any single file
```

Around 1,500 assertions across 31 files, all running in seconds. A hardware sweep takes tens
of minutes and cannot run on every edit, so the core assets are covered without a board:

| Under test | Why it is worth pinning |
| --- | --- |
| Judging determinism | the judging layer is pure code; identical input must yield identical verdicts — the premise of reproducible evaluation |
| Failure has multiple exits | this is the workflow→agent distinction; a regression here undoes the design |
| Backtrace resolution | testable against fixed panic text, no real crash required |
| Cross-repo contract | assumptions about embedded-mcp (tool names, schema, authorization boundary) frozen as assertions |
| The three-way flash-failure split | the path most easily polluted by hardware flakiness |
| Fix-node capability bounds | "no Edit, no Bash" written as an assertion, so weakening it goes red immediately |
| Infrastructure-failure detection | four routes: SDK exception, structured field, signature string, liveness probe |
| Retrieval layer | contents-page detection, keyword substring scoring against PDF space-mangling |
| End-to-end routing | LangGraph really runs; only MCP and the model are replaced with scripted exits |
| State contract | an AST sweep of `graph.py` — keys written to State but undeclared in `S` are **silently dropped** by LangGraph |
| Profile switching | one case set under two profiles must produce **different** results; identical means something is hardcoded |
| Prompt plumbing | a sentinel per parameter, checked for arrival in front of the model |
| Soak criteria and reports | load-time validation, four return shapes, mandatory limitations section |


<details>
<summary>All 31 test files</summary>

- `tests/test_backtrace.py`
- `tests/test_bootinfo.py`
- `tests/test_coredump.py`
- `tests/test_corpus_contract.py`
- `tests/test_cost.py`
- `tests/test_deglue.py`
- `tests/test_eval_report.py`
- `tests/test_graph.py`
- `tests/test_graph_e2e.py`
- `tests/test_graph_paths.py`
- `tests/test_judge.py`
- `tests/test_lookup_route.py`
- `tests/test_mcp_contract.py`
- `tests/test_memory.py`
- `tests/test_model_routing.py`
- `tests/test_multi_query_contract.py`
- `tests/test_nodes.py`
- `tests/test_prompt_plumbing.py`
- `tests/test_rag.py`
- `tests/test_route_contract.py`
- `tests/test_snippet_contract.py`
- `tests/test_soak_judge.py`
- `tests/test_soak_loop.py`
- `tests/test_soak_report.py`
- `tests/test_soak_shape.py`
- `tests/test_soak_spec.py`
- `tests/test_starved_criteria.py`
- `tests/test_state_contract.py`
- `tests/test_target.py`
- `tests/test_target_criteria.py`
- `tests/test_target_switch.py`

A doc-contract test lives in `tests/test_graph.py`: every action in `diagnose.ACTIONS` must
appear in a table in this README, and every file above must be named in it. Documentation
drifting away from the code has been this project's most frequent defect, so it is pinned
rather than trusted.

</details>

## Project layout

```
run.py              entry point; writes runs/<run_id>.json
graph.py            LangGraph state machine (11 nodes)
judge.py            verdict logic — pure functions, the measuring instrument
diagnose.py         the seven-way decision at the diagnose node
fixer.py            Agent SDK call; Read/Edit/Glob/Grep only
mcp_tools.py        embedded-mcp client; hardware tools are not exposed to the model
backtrace.py        addr2line resolution of panic backtraces
coredump.py         crash forensics read back from the flash partition
forensics.py        board-identity probe (is it running what we just flashed?)
docs_rag.py         retrieval over the TRM
recover_board.py    pull the board out of a crash loop
soak.py             long-run monitoring loop
soak_spec.py        intent-file loading and validation
config.py           board type, ports, paths
test_spec.md        the PASS contract judge.py implements

sketch/             firmware under test: on-chip temperature + sliding-window stats
  sketch.ino
  sketch.ino.golden   pristine copy, restored after each injected case

eval/
  corpus.py           bug-injection corpus
  run_eval.py         restore → inject → reset budgets → run loop → record → restore
  report.py           results → tables (--compare / --history / --md)
  decision_eval.py    diagnose-node decision quality
  run_hw_eval.py      hardware in the loop, no model calls
  run_rag_eval.py     retrieval quality
tools/
  build_dashboard.py  runs/*.json → self-contained dashboard.html
  shoot_dashboard.sh  headless screenshots via deep links
tests/                ~1,500 assertions, 31 files
docs/                 archived design notes and dashboard screenshots
```

### Firmware under test

`sketch/sketch.ino` reads the on-chip temperature sensor and keeps a sliding-window statistic
(`WINDOW = 8`). It drives **no peripherals**. Its output contract — which `test_spec.md`
depends on — is:

```
BOOT_OK                                   exactly once, at startup
STATS n=<N> avg=<F> min=<F> max=<F>       one per second
```

The design is deliberate: it has real computation, so null-pointer, overrun and stack-overflow
bugs can be injected into something; it emits judgeable numbers, so value-range criteria
actually apply; and it has no peripherals, so readings are reproducible. A sensor would add
environmental noise, the same injected bug would produce different results on consecutive runs,
and the evaluation numbers would stop meaning anything.

## Configuration

`config.py` holds the board type, serial port discovery and paths. Environment overrides:

| Variable | Purpose |
| --- | --- |
| `EMBEDDED_MCP_PATH` | location of the embedded-mcp checkout |

Note that embedded-mcp is launched as a subprocess inheriting this virtualenv and uses
`pyserial` to enumerate ports. If `pyserial` is missing from `.venv`, the failure presents as
"no board detected" and points nowhere near the actual cause.

## Status and scope

A personal research project, not a product. What that means concretely:

- It is built against **one board** (Adafruit ESP32-S3 Feather) and **one firmware**
  (`sketch/`). The loop itself is board-agnostic; porting it means rewriting `test_spec.md`
  and the corpus.
- The evaluation numbers come from real runs on that board. 13 valid injected cases is
  enough to show the loop closes. It is not enough to claim a success rate in general, and
  the tables above should be read that way.
- **No CI.** `tests/run_all.py` runs locally in seconds and needs no board, network or model.
  The hardware sweep takes tens of minutes and needs the board attached.
- **Internal strings are Chinese** — verdict reasons, decision rationales, run records and
  the prompts sent to the model. Code, firmware, and the serial contract are English. The
  seven diagnose actions appear in `runs/*.json` under these names:

| In the records | In this README |
| --- | --- |
| 改代码 | Edit code |
| 再采数据 | Re-capture |
| 查文档 | Look up docs |
| 重烧一次 | Reflash |
| 查板子 | Probe board |
| 问人 | Ask human |
| 升级给人 | Escalate |

## Related

- [embedded-mcp](https://github.com/SunstanYu/embedded-mcp) — hardware tools and authorization boundary
- [docs/history-AgentSDK方案.md](docs/history-AgentSDK方案.md) — the earlier single-loop architecture, archived
