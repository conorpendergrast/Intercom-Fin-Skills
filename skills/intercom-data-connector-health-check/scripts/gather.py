#!/usr/bin/env python3
"""One-step data gathering for a Fin data-connector health audit.

    python3 gather.py <app_id> [--hours 24] [--watch 123,456] [--state-dir DIR] [--out DIR]

Read-only. Everything comes from the Intercom CLI (public REST API 2.18):
`data-connectors list`, `data-connectors list-execution-results` and
`conversations get`. Nothing is written to Intercom.

Writes into <state-dir>/runs/<today>/ (refuses to overwrite an existing run; pass --out):
  inventory-<N>h.psv   every connector: state, usage, derived status, execs, success rate, latency
  failures.json        every failed execution in the window, all connectors, with bodies
  executions/<id>.json raw execution log with request/response bodies, per watch connector
  payload-digest.md    per-conversation digest of watch-connector payloads
  convs/<id>.json      raw transcript for each conversation a watch connector fired in
  txt/<id>.txt         the same, compacted to one line per part
  gather-summary.md    what was pulled, the window, and what this step does not cover

The state dir defaults to ~/.intercom-connector-health (outside this repo, on purpose).
Watch connectors default to the IDs in the "Watch items" table of <state-dir>/<app_id>.md.
Digest fields per connector come from <state-dir>/<app_id>.gather.json (optional; see
references/cli-first-gathering.md). Needs the Intercom CLI, signed in to the workspace.
"""
import argparse, collections, concurrent.futures as cf, datetime as dt, html, json, os, re, subprocess, sys, time

HERE = os.path.expanduser("~/.intercom-connector-health")
POOL = 6
NOISE = {"default_assignment", "conversation_attribute_updated_by_admin"}


def cli(app, *args, retries=2):
    cmd = ["intercom", "--workspace", app, *args, "--json"]
    for attempt in range(retries + 1):
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode == 0:
            return json.loads(p.stdout)
        if attempt == retries:
            raise RuntimeError(f"{' '.join(cmd)} failed ({p.returncode}): {p.stderr.strip()[:300]}")
        time.sleep(2 * (attempt + 1))


def rows(d):
    return d if isinstance(d, list) else d.get("data", [])


def executions(app, cid, start, end, bodies):
    args = ["data-connectors", "list-execution-results", str(cid), "--start-ts", str(start),
            "--end-ts", str(end), "--paginate"]
    if bodies:
        args += ["--include-bodies", "true"]
    return rows(cli(app, *args))


def pct(vals, q):
    if not vals:
        return ""
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def derived_status(n, sr):
    # Derived from the execution log. Intercom's own label also weighs latency, so the UI
    # can say "degraded" at 100% success on a slow low-volume connector; see gather-summary.md.
    if n == 0:
        return "-"
    return "healthy" if sr == 1 else "degraded" if sr >= 0.9 else "unhealthy"


def watch_from_state(app):
    path = os.path.join(HERE, f"{app}.md")
    if not os.path.exists(path):
        return []
    text = open(path).read()
    m = re.search(r"^## Watch items.*?\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return re.findall(r"^\|\s*(\d+)\s*\|", m.group(1), re.M) if m else []


# ---------- payload digest ----------

def dig(obj, path):
    for key in path.split("."):
        if isinstance(obj, dict):
            obj = obj.get(key)
        else:
            return None
    return obj


def short(v, n=60):
    if v is None:
        return "null"
    if isinstance(v, list):
        return f"list[{len(v)}]" if v and isinstance(v[0], (dict, list)) else "[" + ",".join(map(str, v)) + "]"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return f"{round(v, 2):g}"
    s = str(v).replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


class Fmt(dict):
    def __missing__(self, k):
        return "?"


def digest(body, spec):
    """One-line digest of a parsed response body, driven by the connector's spec."""
    if not isinstance(body, (dict, list)):
        return short(body, 300)
    if not spec:
        return short(json.dumps(body, ensure_ascii=False), 400)
    out = []
    for f in spec.get("fields", []):
        out.append(f"{f['as']}={short(dig(body, f['path']), f.get('max', 60))}")
    for e in spec.get("each", []):
        items = dig(body, e["path"])
        if not isinstance(items, list):
            out.append(f"{e['as']}={short(items)}")
            continue
        cap = e.get("limit", 12)
        parts = [e["fmt"].format_map(Fmt({k: short(v, e.get("max", 24)) for k, v in it.items()}))
                 if isinstance(it, dict) else short(it) for it in items[:cap]]
        more = f" +{len(items) - cap} more" if len(items) > cap else ""
        out.append(f"{e['as']}[{len(items)}]: " + " ".join(parts) + more)
    return " ".join(out)


def parse(s):
    try:
        return json.loads(s) if isinstance(s, str) else s
    except Exception:
        return s


def write_digest(path, watch, logs, specs, names, start, end):
    by_conv = collections.OrderedDict()
    for cid in watch:
        for r in logs[cid]:
            by_conv.setdefault(r.get("conversation_id") or f"no-conversation ({r.get('source_type')})", []).append(r)
    L = [f"# Payload digest: execution-log response bodies",
         f"Window {iso(start)} to {iso(end)} UTC. Times are UTC (day T hh:mm). `raw` is what the API sent; "
         "a `fin-got` line appears only where the body Fin received digests differently.", ""]
    for cid in watch:
        spec = specs.get(cid, {})
        legend = spec.get("legend") or ("no digest spec, bodies shown truncated" if not spec else "")
        L.append(f"- **{spec.get('label', cid)}** = connector {cid} \"{names.get(cid, '?')}\", {len(logs[cid])} calls. {legend}")
    L.append("")
    for conv, rs in by_conv.items():
        L.append(f"## {conv}")
        prev = None
        for r in sorted(rs, key=lambda r: r["created_at"], reverse=True):
            cid = str(r["data_connector_id"])
            spec = specs.get(cid, {})
            t = r["created_at"][8:16].replace("T", "T")
            raw = digest(parse(r.get("raw_response_body")), spec)
            got = digest(parse(r.get("response_body")), spec)
            req = spec.get("request")
            reqs = " ".join(f"{k}={short(dig(parse(r.get('request_body')) or {}, k))}" for k in req) + " " if req else ""
            flag = "" if r.get("success") else f" **FAILED http {r.get('http_status')}**"
            line = f"{reqs}{raw}" + (f"\n  fin-got: {got}" if got != raw else "")
            key = (cid, line, flag)
            L.append(f"{spec.get('label', cid)} {t}{flag}: " + ("same as above" if key == prev else line))
            prev = key
    open(path, "w").write("\n".join(L) + "\n")
    return len(by_conv)


# ---------- transcripts ----------

def strip(body):
    if not body:
        return ""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()


def who(a):
    a = a or {}
    return f"{a.get('type', '?')}:{a.get('name') or a.get('id') or '?'}"


def stamp(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%m-%d %H:%M")


def compact(conv):
    rating = (conv.get("conversation_rating") or {}).get("rating")
    L = [f"CONVERSATION {conv['id']}  state={conv.get('state')}  rating={rating}"]
    src = conv.get("source") or {}
    L.append(f"[{stamp(conv['created_at'])}] source | {who(src.get('author'))} | {strip(src.get('body'))}")
    for p in (conv.get("conversation_parts") or {}).get("conversation_parts", []):
        if p.get("part_type") in NOISE and not p.get("body"):
            continue
        L.append(f"[{stamp(p['created_at'])}] {p.get('part_type')} | {who(p.get('author'))} | {strip(p.get('body'))}")
    return "\n".join(L) + "\n"


def fetch_conv(app, cid, out):
    try:
        conv = cli(app, "conversations", "get", str(cid))
        json.dump(conv, open(os.path.join(out, "convs", f"{cid}.json"), "w"))
        open(os.path.join(out, "txt", f"{cid}.txt"), "w").write(compact(conv))
        return cid, None
    except Exception as e:
        open(os.path.join(out, "convs", f"{cid}.err"), "w").write(str(e))
        return cid, str(e)


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("app_id")
    ap.add_argument("--hours", type=int, default=24, help="lookback window (default 24)")
    ap.add_argument("--watch", help="comma-separated connector IDs (default: Watch items table in <app_id>.md)")
    ap.add_argument("--state-dir", help="folder holding <app_id>.md and runs/ (default ~/.intercom-connector-health)")
    ap.add_argument("--out", help="output folder (default <state-dir>/runs/<today>/)")
    ap.add_argument("--no-transcripts", action="store_true", help="skip convs/ and txt/")
    a = ap.parse_args()
    global HERE
    if a.state_dir:
        HERE = os.path.abspath(os.path.expanduser(a.state_dir))
    app, t0 = a.app_id, time.time()
    end = int(t0)
    start = end - a.hours * 3600
    out = a.out or os.path.join(HERE, "runs", dt.date.today().isoformat())
    if os.path.exists(out) and os.listdir(out):
        sys.exit(f"{out} already has files. Pass --out <folder> to write somewhere else.")
    for d in ("", "executions", "convs", "txt"):
        os.makedirs(os.path.join(out, d), exist_ok=True)

    watch = a.watch.split(",") if a.watch else watch_from_state(app)
    cfg_path = os.path.join(HERE, f"{app}.gather.json")
    specs = json.load(open(cfg_path)).get("digest", {}) if os.path.exists(cfg_path) else {}

    conns = rows(cli(app, "data-connectors", "list", "--paginate"))
    names = {str(c["id"]): c["name"] for c in conns}
    missing = [w for w in watch if w not in names]
    print(f"{len(conns)} connectors; watch: {', '.join(watch) or 'none'}", file=sys.stderr)

    logs, errors = {}, {}

    def pull(c):
        cid = str(c["id"])
        try:
            return cid, executions(app, cid, start, end, bodies=cid in watch), None
        except Exception as e:
            return cid, [], str(e)

    with cf.ThreadPoolExecutor(POOL) as ex:
        for cid, rs, err in ex.map(pull, conns):
            logs[cid] = rs
            if err:
                errors[cid] = err

    # failed executions across every connector, with bodies (re-pulled only where there are any)
    failures = []
    for cid, rs in logs.items():
        if any(not r.get("success") for r in rs):
            full = rs if cid in watch else executions(app, cid, start, end, bodies=True)
            failures += [r for r in full if not r.get("success")]
    json.dump(failures, open(os.path.join(out, "failures.json"), "w"), indent=1)

    inv = ["id|name|state|usage|created|status|execs|sr|fails|convs|p50_ms|p99_ms"]
    stats = collections.Counter()
    for c in sorted(conns, key=lambda c: c["created_at"], reverse=True):
        cid = str(c["id"])
        rs = logs[cid]
        n = len(rs)
        fails = sum(1 for r in rs if not r.get("success"))
        sr = round((n - fails) / n, 3) if n else 0
        ms = [r["execution_time_ms"] for r in rs if isinstance(r.get("execution_time_ms"), (int, float))]
        status = "ERROR" if cid in errors else derived_status(n, sr)
        usage = "fin" if c.get("direct_fin_usage") else "wf"
        state = {"live": "L", "draft": "D"}.get(c["state"], c["state"])
        stats[status] += 1
        stats[f"{state}|{usage}"] += 1
        convs = len({r.get("conversation_id") for r in rs if r.get("conversation_id")})
        inv.append("|".join(map(str, [cid, c["name"].replace("|", "/"), state, usage, c["created_at"][2:10], status,
                                      n, f"{sr:g}", fails, convs, pct(ms, 0.5), pct(ms, 0.99)])))
    inv_name = f"inventory-{a.hours}h.psv"
    open(os.path.join(out, inv_name), "w").write("\n".join(inv) + "\n")

    for cid in watch:
        if cid in logs:
            json.dump(logs[cid], open(os.path.join(out, "executions", f"{cid}.json"), "w"), indent=1)
    live_watch = [w for w in watch if w in logs]
    nconv = write_digest(os.path.join(out, "payload-digest.md"), live_watch, logs, specs, names, start, end)

    conv_ids = sorted({r["conversation_id"] for w in live_watch for r in logs[w] if r.get("conversation_id")})
    conv_errs = {}
    if not a.no_transcripts:
        with cf.ThreadPoolExecutor(POOL) as ex:
            conv_errs = {c: e for c, e in ex.map(lambda c: fetch_conv(app, c, out), conv_ids) if e}

    S = [f"# Gather summary: {app}", "",
         f"- Window: {iso(start)} to {iso(end)} UTC ({a.hours}h). Took {time.time() - t0:.0f}s.",
         f"- Connectors: {len(conns)} via the public API ("
         + ", ".join(f"{stats[k]} {k}" for k in ("L|fin", "L|wf", "D|fin", "D|wf")) + ").",
         f"- Derived status: " + ", ".join(f"{v} {k}" for k, v in stats.items() if "|" not in k) + ".",
         f"- Failed executions in window: {len(failures)} (failures.json).",
         f"- Watch connectors: " + (", ".join(f"{w} ({len(logs[w])} calls)" for w in live_watch) or "none")
         + f"; {nconv} conversations in payload-digest.md.",
         f"- Transcripts: " + ("skipped" if a.no_transcripts else f"{len(conv_ids) - len(conv_errs)}/{len(conv_ids)} fetched"
                               + (f"; failed: {', '.join(conv_errs)}" if conv_errs else "")) + "."]
    if missing:
        S.append(f"- **Watch IDs not found in the connector list: {', '.join(missing)}**")
    if errors:
        S.append(f"- **Execution log could not be read for: {', '.join(errors)}** (marked ERROR in the inventory)")
    S += ["", "## Not covered by this step", "",
          "- `status` is derived from the execution log (100% success = healthy, 90%+ = degraded, below = unhealthy). "
          "Intercom's own health label also weighs latency and is only in the UI, so a connector the UI calls "
          "\"degraded\" on latency alone shows here as healthy with a high p99. Check the UI label in Chrome only if that matters.",
          "- The public API can list fewer draft connectors than the UI does. Drafts never fire, so health is unaffected.",
          "- `usage` is `fin` when the connector has direct Fin usage on, otherwise `wf`."]
    open(os.path.join(out, "gather-summary.md"), "w").write("\n".join(S) + "\n")
    print("\n".join(S[:9]), file=sys.stderr)
    print(out)


if __name__ == "__main__":
    main()
