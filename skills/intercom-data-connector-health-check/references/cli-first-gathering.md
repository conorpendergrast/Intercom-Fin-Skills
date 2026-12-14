# Gathering the data from the CLI

The Intercom CLI reads everything the audit needs from the public REST API,
so the data-gathering half of a run is one command rather than a browser
session. Checked on CLI 0.18.1 (REST API 2.18); if a command below is missing,
update the CLI, or fall back to `endpoints-and-technique.md`.

## The one step

```
python3 scripts/gather.py <app_id>
```

It is read-only: it lists and reads, and never writes to Intercom. It always
passes `--workspace <app_id>`, so it can't pull from whichever workspace the
CLI happens to default to. Output goes to
`~/.intercom-connector-health/runs/<today>/` (change with `--state-dir` or
`--out`), and it refuses to write into a folder that already has files, so an
earlier run is never overwritten.

| File | What it holds |
|---|---|
| `inventory-<N>h.psv` | Every connector: state, usage, derived status, executions, success rate, failures, distinct conversations, p50 and p99 execution time |
| `failures.json` | Every failed execution in the window, across all connectors, with request and response bodies |
| `executions/<id>.json` | The full execution log, bodies included, for each watch connector |
| `payload-digest.md` | One line per watch-connector call, grouped by conversation |
| `convs/<id>.json`, `txt/<id>.txt` | The raw transcript, and a one-line-per-part version, for every conversation a watch connector fired in |
| `gather-summary.md` | The window, the counts, anything that failed to read, and what the step doesn't cover |

Watch connectors come from the "Watch items" table in your state file, or
from `--watch 123,456`. `--hours` sets the window (default 24).

## The commands underneath

- `intercom data-connectors list --paginate --json` — every connector with
  `state` and `direct_fin_usage` (true means Fin can call it directly).
- `intercom data-connectors list-execution-results <id> --start-ts <unix>
  --end-ts <unix> --paginate --json` — the execution log. **Without the
  timestamps it returns only the last hour**, which looks like a quiet
  connector. Each row has `success`, `http_status`, `execution_time_ms`,
  `conversation_id` and `created_at`.
- Add `--include-bodies true` for `request_body`, `raw_response_body` (what
  the API sent) and `response_body` (what Fin received after any
  transformation). Pull bodies only for the connectors you're auditing; the
  rest only need counts.
- `intercom conversations get <id> --json` — the transcript.

Run the per-connector calls a few at a time (the script uses six). Serially,
a large workspace takes minutes rather than seconds.

## Choosing what the digest shows

A digest is only useful if it carries the fields the customer's question
turns on, and those are different for every connector. Left to a generic
summary, the digest will show the obvious top-level values and skip the
nested one that matters — typically a field inside an array of per-channel
or per-item objects. **Open one raw body, find the fields Fin's answer should
be built from, and list them**, in `<state-dir>/<app_id>.gather.json`:

```json
{
  "digest": {
    "123456": {
      "label": "ORD",
      "legend": "total = order total, lines = items as sku:qty:price.",
      "request": ["order_id"],
      "fields": [
        {"as": "status", "path": "status"},
        {"as": "total", "path": "data.total"}
      ],
      "each": [
        {"as": "lines", "path": "data.line_items", "fmt": "{sku}:{quantity}:{unit_price}"}
      ]
    }
  }
}
```

`fields` are single values by dotted path. `each` walks an array and formats
every item, so nothing inside a list is summarised away. `request` shows
which identifier was queried. A watch connector with no entry gets its body
truncated instead, which is a prompt to write one.

When the body Fin received digests differently from the raw one, the digest
prints both. That is the quickest way to spot a transformation or a redacted
field removing the value Fin needed.

The config names your connectors and their fields, so it belongs with your
state file, not in this repo.

## What this step doesn't cover

- **Intercom's own health label.** The script derives status from success
  rate (all succeeded = healthy, 90% or more = degraded, below = unhealthy).
  Intercom's label also weighs latency, so a slow, low-volume connector that
  the UI calls "degraded" shows here as healthy with a high p99. The script's
  execution times are also not the UI's latency percentiles; don't compare
  them. If the UI's label matters, read it with the browser route.
- **Some draft connectors.** The public API can list fewer drafts than the
  UI. Drafts never fire, so health is unaffected.
- **A past window.** It pulls the last N hours from the moment it runs.
- **The audit itself.** This replaces the fetching, not the reading:
  steps 2 to 5 of the skill still apply to what it gathered.
