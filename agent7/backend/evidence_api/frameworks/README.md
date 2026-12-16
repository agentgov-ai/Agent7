# Framework source registry and requirement assessment

Retrieves published framework requirements from their publishers, keeps them
versioned, maps them to technical controls, and evaluates those controls
against a system's own evidence. Nothing here asserts compliance; it asserts
what the evidence does and does not show.

## The rule everything else follows

**Missing evidence is never a pass.** A collector that finds nothing yields
`insufficient_evidence`; a requirement with no mapping yields `not_assessed`;
a framework whose source could not be retrieved yields `not_assessed`; a
legal provision whose applicability facts were never declared yields
`not_assessed`, *not* `not_applicable`. None of these roll up into a green
framework summary.

## Configured sources

| Framework | Publisher | Adapter | Version strategy |
|---|---|---|---|
| OWASP Top 10 for LLM Applications | OWASP GenAI Security Project | `git_markdown` | newest published release directory, pinned to a commit SHA |
| NIST AI RMF 1.0 | NIST | `nist_playbook` | pinned to 1.0; Playbook export carries ETag/Last-Modified |
| EU AI Act (Reg. 2024/1689) | Official Journal of the EU | `eurlex` | newest dated consolidated CELEX, discovered from the base act page |
| Commission AI Act guidance | European Commission | `legal_html` | monitored for change only — **never** imported as requirements |

Exact URLs live in `agent7/control-library/framework-sources.yaml`. Every host there
must also appear in the egress allowlist in `http.py`; a test enforces that
the two cannot drift apart.

## Layout

```
frameworks/
  http.py              hardened retrieval: allowlist, SSRF, size caps,
                       conditional requests, bot-challenge detection
  model.py             FrameworkSource / SourceSnapshot / Requirement / change
  registry.py          discover, sync, cache, diff, staleness, fallback
  diff.py              added / changed / renumbered / removed / unchanged
  store.py             sources, snapshots, requirements, changes, runs, locks
  adapters/            one per publication shape

assess/
  collectors.py        DB queries; says plainly when it finds nothing
  evaluators.py        generic parameterised checks
  mappings.py          Agent7's interpretation, versioned, kept separate
  engine.py            requirement -> applicability -> control -> status
  findings.py          failures -> deduplicated findings, with lifecycle

scheduler.py           background checking and reassessment
assessment_runner.py   the one path API, scheduler and CLI all assess through
```

## Why source content and mappings are separate files

`framework-sources.yaml` and the snapshots hold the **publisher's** words.
`agent7/control-library/framework-mappings/` holds **ours**. Keeping them apart
means a re-sync can never silently rewrite our interpretation, and our
interpretation can never be presented as official wording. A mapping marked
`review_status: pending_review` is used, but every result it produces carries
a limitation saying a human has not confirmed it.

## Versions and change detection

A snapshot is identified by the hash of its content, so re-syncing unchanged
content is a no-op and changed content becomes a new version **alongside** the
old one. Historical assessments cite a `snapshot_id` and keep resolving to the
exact wording they were run against; superseded snapshots are marked, never
deleted.

The differ distinguishes a **renumbering** from an add-plus-remove, because
publishers move entries. OWASP 2026 moved Excessive Agency from `LLM06:2025`
to `LLM03:2026`; matching on identifier alone would have left a mapping keyed
on `LLM06` quietly pointing at Unbounded Consumption. Renumberings and
rewordings are flagged `review_required` until a person re-confirms them.

Hashes normalize line endings, and `.gitattributes` pins the snapshots to
`-text`; without both, checking the repository out on Windows under
`core.autocrlf` would present an unchanged publication as a new version.

## Scheduling

Two separate operations:

- **Source synchronisation** asks publishers whether anything changed.
- **Reassessment** evaluates requirements against evidence.

They are separate because a publisher being unreachable must never stop a
system from being reassessed against requirements we already hold.

A daemon thread runs inside the API process; the CLI does the same work for
deployments that prefer cron. Startup never reaches the network, so readiness
never depends on a third party. A database lock stops two workers checking the
same source at once.

| Variable | Default | Effect |
|---|---|---|
| `AGENT7_SCHEDULER_ENABLED` | `true` | master switch for all background work |
| `AGENT7_SCHEDULER_TICK_SECONDS` | `3600` | how often the loop looks for due work |
| `AGENT7_FRAMEWORK_CHECK_INTERVAL_SECONDS` | `86400` | default gap between checks of one source |
| `AGENT7_ASSESS_INTERVAL_SECONDS` | `86400` | gap between periodic reassessments |
| `AGENT7_SYNC_ON_STARTUP` | `false` | check publishers during the first tick |
| `AGENT7_SCHEDULER_INITIAL_DELAY` | `30` | delay before the first tick |
| `AGENT7_SCHEDULER_ALLOW_NETWORK` | `true` | set false for air-gapped deployments |
| `AGENT7_FRAMEWORK_STALE_DAYS` | `90` | snapshot age that reports stale |

Per-source intervals override the default via `check_interval_seconds`.

## Commands

```bash
python operations/scripts/sync_framework_sources.py status            # versions and health
python operations/scripts/sync_framework_sources.py sync              # check now
python operations/scripts/sync_framework_sources.py sync --offline    # vendored only
python operations/scripts/sync_framework_sources.py sync --force      # ignore ETag/interval
python operations/scripts/sync_framework_sources.py tick              # one scheduler pass
python operations/scripts/sync_framework_sources.py changes           # what publishers moved
python operations/scripts/sync_framework_sources.py runs              # sync attempt history
python operations/scripts/sync_framework_sources.py assess --system X # reassess one system
python operations/scripts/sync_framework_sources.py vendor --source X # adopt current text
```

API equivalents: `GET /frameworks/sources`, `POST /frameworks/sync`,
`POST /frameworks/sources/{id}/sync`, `GET /frameworks/changes`,
`GET /frameworks/sync-runs`, `GET /frameworks/scheduler`,
`POST /frameworks/scheduler/tick`.

## Security posture

Retrieved content is untrusted data and is never treated as instructions.
`http.py` enforces HTTPS-only, a host allowlist re-checked on every redirect,
DNS resolution refused into private/loopback/link-local space, streamed size
caps, content-type validation, bounded retries with backoff, and detection of
bot-protection interstitials. A challenge page is reported as such and the
last good snapshot is kept — Agent7 does not attempt to solve or evade one.

## Adding a framework

1. Add an entry to `agent7/control-library/framework-sources.yaml` naming the
   publisher, canonical and fetch URLs, authority type, licence and adapter.
2. Add its host to `DEFAULT_ALLOWED_HOSTS` in `http.py`.
3. Sync it, and confirm the requirement IDs match the publisher's.
4. Add `agent7/control-library/framework-mappings/<name>.yaml` saying which control
   addresses which requirement, under what applicability conditions, with
   which evaluator and which evidence — plus `evidence_gap` for whatever the
   check cannot establish.
5. Leave requirements you cannot test mechanically unmapped. They report
   `not_assessed`, which is the honest answer.

## Adding an evaluator

Add a function to `assess/evaluators.py` and register it in `EVALUATORS`. It
takes `(bundle, facts, params)` and returns an `Outcome`. The contract:

- call `bundle.require([...])` and return `_insufficient(...)` when a
  collector found nothing;
- never pass because a capability, framework or ACAP merely exists;
- populate `evidence_refs` and `failures` with real row identifiers, so a
  finding can point at them;
- state in `limitations` what the result does not establish.
