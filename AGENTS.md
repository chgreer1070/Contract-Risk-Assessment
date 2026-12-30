# AGENTS.md — guide for AI coding agents

Read this before changing code. It reflects the repository as it is now; if you
change how something is built, tested, or run, update this file in the same PR.

## What this repository is

An AI contract-risk assessment tool with two halves:

- **Model / notebook half (GPU, Colab):** `Contract_Risk_Assessment.ipynb` runs a
  LangGraph pipeline (clause extraction → risk assessment → recommended actions)
  plus a Streamlit UI; `Finetuned_Model_for_Legal_Chatbot.ipynb` fine-tunes the
  chatbot. These need a GPU and model weights and are **out of scope for the CPU
  test loop** (lint excludes `*.ipynb`).
- **Dashboard half (CPU, pure Python + static HTML):** `generate_dashboard.py`
  parses the pipeline's markdown output, scores and enriches risks (ISO 31000
  matrix, playbooks, reasoning, citations, deterministic confidence + human-review
  flags), and injects JSON into `contract_visualization.html` (Chart.js, no build
  step). The `calibration/` package evaluates/corrects confidence trustworthiness.
- **Local-model half (your GPU, no Colab):** `local_llm/` calls an
  OpenAI-compatible server already running on the same machine (LM Studio
  default `http://127.0.0.1:1234/v1`, or Ollama) using only the Python standard
  library, then hands structured output to `generate_dashboard_html`. See
  `docs/local_llm.md`. This is the AMD / Evo X3 path; it does not use CUDA.

Important coupling: the notebook `wget`s `generate_dashboard.py`,
`contract_visualization.html`, and `playbooks/` **standalone** from GitHub `main`.
Therefore `generate_dashboard.py` must stay importable on its own — never make it
import `calibration/` or `tests/`.

## Layout

| path | purpose |
|---|---|
| `generate_dashboard.py` | the Python bridge (parsers, scoring, playbooks, confidence, HTML injection) |
| `contract_visualization.html` | dashboard template; embeds a `contract-data` JSON island + a CSP with a hashed inline script |
| `playbooks/` | JSON negotiation playbooks (`default`, contract-type variants) |
| `calibration/` | confidence-calibration harness (metrics, calibrator, dataset, `evaluate` + `export_labels` CLIs) |
| `local_llm/` | local LM Studio / Ollama client + `python -m local_llm {ping,analyze}` |
| `golden/` | answer-key regression fixtures |
| `tests/` | pytest suite (parsers, scoring, playbooks, confidence, calibration, CSP hash, a11y markup) |
| `docs/` | architecture + calibration design docs |
| `.claude/skills/run-contract-risk-assessment/` | Playwright `smoke.mjs` (render + assertions) and `a11y.mjs` (axe-core WCAG scan) |
| `.github/workflows/ci.yml` | CI: ruff, mypy, pytest + coverage gate, smoke, a11y |

## Setup

```bash
pip install -r requirements-dev.txt     # pytest, pytest-cov, ruff, mypy
npm install                             # playwright, chart.js, @axe-core/playwright
npx playwright install chromium         # browser for smoke + a11y
```

`requirements.txt` is the GPU/Colab runtime stack; you do **not** need it for the
CPU loop.

## Verify (run all of these before you call a change done)

```bash
ruff check .                                                     # lint
mypy generate_dashboard.py calibration local_llm                 # types
pytest --cov=generate_dashboard --cov=local_llm --cov=calibration --cov-report=term-missing --cov-fail-under=95
node .claude/skills/run-contract-risk-assessment/smoke.mjs       # renders + asserts the dashboard
node .claude/skills/run-contract-risk-assessment/a11y.mjs        # 0 serious/critical axe violations
```

These are exactly the CI jobs. Everything runs on CPU with no network or model.

## Conventions that bite

- **CSP hash:** any edit to the inline `<script>` in `contract_visualization.html`
  changes its SHA-384. Recompute it and update the `Content-Security-Policy` meta
  tag; `tests/test_csp_hash.py` fails otherwise.
- **Escaping:** all data rendered into HTML goes through `esc()` / `escAttr()`;
  JSON is embedded via the data island, never string-concatenated into JS.
- **Sample data in the HTML:** the template ships with an embedded demo dataset.
  If you add fields the UI reads, regenerate that island by running the demo data
  through `generate_dashboard_html` so the static page still renders them.
- **Determinism:** scoring and confidence are pure functions of the input; do not
  add randomness or network calls. New behaviour needs tests in `tests/`.
- **Score audit:** normal scoring (`generate_dashboard_html`, including the
  local CLI and the notebook `pdf_path`) appends one immutable score record per
  scored risk. The log is a `.score-audit.jsonl` file next to the dashboard
  (CLI) or next to the contract (notebook). Do not embed the log in the
  dashboard HTML; the page security hash stays unchanged. The header does show
  the three reproducibility values that log already stores (playbook version,
  scorer version, and golden-set manifest hash, including `unavailable`). That
  line is escaped static HTML in `#reproStamp`. Do not add it by editing the
  hashed inline script or the style block. Each record stores risk id,
  clause reference, likelihood, severity, score, playbook version, scorer
  version, golden-case manifest hash, input file SHA-256, timestamp, and the
  matrix rule. A missing `golden/cases` directory stores the manifest as
  `unavailable` (the notebook download does not include that folder). A later
  human override (`write_human_override`) appends its own record and must keep
  the same contract hash, clause reference, manifest, and version fields. The
  override stores the reviewer, the old band, the new band, a non-empty
  rationale, a timestamp, and the original score record id. A missing
  rationale, an unknown original record id, an unchanged band, or a different
  contract or clause is rejected and the history file is left unchanged. An
  override line saved before those fields existed can still be read. It is not
  rewritten and it is not filled in with a guessed reviewer or reason. The
  first record is never rewritten.
  Two builds that share one log take an interprocess lock for the reload, the
  checks, and the append, so record ids are not reused. Local analysis stores
  the SHA-256 of the contract bytes it read before the model calls.
  Proof fixture: `golden/fixtures/acme_widget_supply_audit.json`.
- **Accessibility:** interactive elements need labels/roles/keyboard support;
  status changes should use the existing `aria-live` `announce()`.
- **Playbooks** are data, not code: add clause types in `playbooks/*.json` and
  cover them with a golden case. Manufacturing MSAs use
  `playbooks/manufacturing.json` (`--contract-type manufacturing`, or auto-detect
  from the opening text on the local CLI).
- **Inventory recovery (CRA-02):** manufacturing dashboards only. The
  `inventoryRecovery` object on `playbooks/manufacturing.json` drives a
  deterministic sentence screen in `build_contract_data` (excess/obsolete, NCNR,
  inventory at exit). `generate_dashboard_html` injects a static escaped panel
  titled "Inventory recovery — manufacturer view" above the stats bar. It does
  not change scores, bands, the 3x3 matrix, or the score-audit schema (still one
  audit record per scored risk). CSP meta and the hashed inline script stay
  byte-identical. Non-manufacturing dashboards get no panel. Golden fixtures:
  `cra02_inventory_exposure`, `cra02_inventory_protected`,
  `cra02_inventory_missing`, `cra02_inventory_mixed`.
- **Demand commitments (CRA-03):** manufacturing dashboards only. The
  `demandCommitments` object on `playbooks/manufacturing.json` drives a
  deterministic sentence screen for forecast commitments, long-lead components,
  and rescheduling/order cancellation. It reuses CRA-02 source selection and
  sentence splitting; curly apostrophes are normalized for matching only.
  `generate_dashboard_html` injects a static escaped panel titled "Forecast and
  order commitments — manufacturer view" (`#demandCommitmentsPanel`) immediately
  after the inventory panel and above the stats bar. Each manufacturer panel
  checks its own playbook object independently. Does not change scores, bands,
  CRA-02, CSP, the hashed inline script, or audit record counts. Golden
  fixtures: `cra03_demand_exposure`, `cra03_demand_protected`,
  `cra03_demand_missing`, `cra03_demand_mixed`.
- **Pricing, tariffs and payment (CRA-04):** manufacturing dashboards only. The
  `pricingPayment` object on `playbooks/manufacturing.json` (version
  `2026-12-28-cra04`) drives a deterministic sentence screen for component and
  material cost changes, tariffs and duties, and payment timing. It reuses
  CRA-03 source selection and sentence splitting; curly apostrophes are
  normalized for matching only. `generate_dashboard_html` injects a static
  escaped panel titled "Pricing, tariffs and payment — manufacturer view"
  (`#pricingPaymentPanel`) immediately after the demand panel and above the
  stats bar. Each manufacturer panel (`inventoryRecovery`, `demandCommitments`,
  `pricingPayment`) checks its own playbook object independently. The panel
  reuses the CRA-03 `demand-commitments-*` CSS classes so the template
  `<style>` block, CSP meta, and hashed inline script stay byte-identical to
  the CRA-03 baseline. Does not change scores, bands, CRA-02, CRA-03, CSP, the
  hashed inline script, or audit record counts. Golden fixtures:
  `cra04_pricing_exposure`, `cra04_pricing_protected`, `cra04_pricing_missing`,
  `cra04_pricing_mixed`. The axe-core CI script scans the default template,
  `cra03_demand_exposure`, and `cra04_pricing_exposure`.
- **CRA-04 commitments need positive proof (`cra04-eligibility-1`):** `_pp_prove`
  is the only route to a "Customer commitment" label. It must parse a binding
  duty, the covered costs and a recovery that is not partial, using a closed
  vocabulary; an unknown word leaves the sentence at "Needs review". The rest of
  the supplied text is then checked, and a sentence that puts the same cost on
  Manufacturer is quoted and withholds the commitment. The older phrase screens
  can only veto. To support new wording, extend the grammar and add a paired
  case that must stay "Needs review"; do not add another denial phrase. Each
  topic carries `eligibility` records (scope, basis, extent, reasons) and the
  panel states them. `tests/pricing_eligibility_oracle.json` is frozen: change
  an expected result only with a documented reason. Wording with no "all" or
  "100%" still counts and the panel says so (`_PP_ACCEPT_UNSTATED_EXTENT`).
- **Calibration:** `generate_dashboard.py` applies a calibrator only if
  `calibration/calibrator.json` (or `$CONTRACT_RISK_CALIBRATOR`) exists. Never
  commit a calibrator fitted on the synthetic seed dataset.
- **Local LLM:** `local_llm/` must not be imported by `generate_dashboard.py`
  (the notebook still fetches that file standalone). Tests for `local_llm` use a
  stdlib HTTP stand-in — never call a real model in CI.

## Git workflow

Small, single-purpose branches (`cursor/<name>-...`), a clear commit per logical
change, PR to `main`, merge only when the five checks above are green. Do not
amend or force-push shared branches.

## Cursor Cloud specific instructions

- The environment has Python 3.12, Node 22, and Chromium already installed;
  run `npm install` and `npx playwright install chromium` if `node_modules` or
  the browser is missing (a Playwright upgrade can invalidate the browser).
- The smoke and a11y scripts start their own local HTTP server (they serve
  Chart.js from `node_modules` instead of the CDN), so no dev server is needed.
- For UI changes, verify in the browser and capture screenshots/video as
  evidence; run the a11y scan after any markup change.
- Run the Python suite from the repo root so `tests/` can import
  `generate_dashboard` and `calibration`.
