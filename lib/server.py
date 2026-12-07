#!/usr/bin/env python3
"""
ccusage-ui — a tiny zero-dependency local dashboard for ccusage.

It shells out to ccusage's JSON reports and renders:
  - today / this week / this month / custom range, grouped by model
  - a 30-day cost trend chart
  - a monthly budget alert (default cap: $300, editable from the page)

Because all numbers come from ccusage itself, the figures always match what
`ccusage` reports (the source you already trust). No pricing table to maintain,
no third-party packages — only the Python standard library. The sole optional
This dashboard is fully offline except one manual check: clicking the
"⇪ check update" button in the header makes a single request to the npm
registry and shows the result in a popup (up to date / update available
with the `npx @caius_kong/ccusage-dashboard@latest` command to run yourself /
unreachable). Nothing is ever checked automatically.

Usage:
    python3 server.py [--port 8799] [--budget 300]
"""
from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

# Cache: args-key -> (expires_at, data)
_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()
# key -> Event set when the in-flight run for that key finishes (single-flight)
_inflight: dict[str, threading.Event] = {}

# Every report scans the full local session history, so N concurrent runs burn N
# cores to compute an answer. Same-key requests coalesce onto a single run (see
# run_ccusage); this gate additionally keeps DIFFERENT keys from stacking. It is
# deliberately small rather than 1: with per-endpoint TTLs (below) a steady-state
# tick has at most one miss, so the gate is only touched when warm-up or a slow
# endpoint's expiry collides with the default view's refresh. 2 bounds that
# collision without letting it re-stack into the multi-core spikes this repo had.
_MAX_CONCURRENT_RUNS = 2
_run_gate = threading.Semaphore(_MAX_CONCURRENT_RUNS)


def resolve_ccusage() -> list[str]:
    """Resolve the ccusage CLI the system itself uses, and only that.

    Hard constraint: every number comes from the ccusage CLI, and it must be
    the same one the user runs (`npx ccusage ...`). So we look for, in order,
    an explicit --ccusage-path, a `ccusage` on PATH, then `npx --yes ccusage`.
    No cache-scanning and no version-picking: the version is whatever the
    system resolves, never a stale copy we chose ourselves.
    """
    explicit = _CCUSAGE_PATH_OVERRIDE
    if explicit:
        return [explicit]
    p = shutil.which("ccusage")
    if p:
        return [p]
    return ["npx", "--yes", "ccusage"]


_CCUSAGE_PATH_OVERRIDE: str | None = None

BUDGET = 300.0  # monthly cap in USD (override via --budget, CCUSAGE_BUDGET, or the page)


# --- the budget is the one setting the dashboard owns -----------------------
#
# Every cost/token number still comes from ccusage, but the cap itself is ours,
# and the page can edit it. An in-memory value would silently revert on the next
# launch (the launcher replaces the daemon on upgrade), so a page edit is saved
# to the user config dir and loaded at startup. Precedence, most specific first:
# --budget > CCUSAGE_BUDGET > saved value > 300. A UI edit always saves, so a cap
# set on the page survives even when that launch was started with a flag (the
# flag still wins for THAT run — it is the more explicit instruction).
def _config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "ccusage-dashboard" / "config.json"


def validate_budget(raw) -> float:
    """Coerce one user-supplied budget to a sane USD number, or raise ValueError.

    0 is allowed and means "no cap": the UI then hides the alert instead of
    dividing by zero. Bools are rejected on purpose — True would coerce to 1.
    """
    if raw is None or isinstance(raw, bool):
        raise ValueError("budget must be a number")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("budget must be a number") from None
    if not math.isfinite(value) or value < 0 or value > 1_000_000:
        raise ValueError("budget must be between 0 and 1,000,000 USD")
    return round(value, 2)


def load_saved_budget(path: Path | None = None) -> float | None:
    """The saved cap, or None when there is no usable saved value.

    A missing/corrupt/out-of-range file is not an error: the dashboard still has
    to start, so the caller falls back to the next source in the precedence.
    """
    try:
        payload = json.loads((path or _config_path()).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        return validate_budget(payload.get("budget"))
    except (OSError, ValueError):
        return None


def save_budget(value: float, path: Path | None = None) -> Path:
    """Write the cap atomically, so a crash mid-write cannot leave half a file."""
    target = path or _config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"budget": value}), encoding="utf-8")
    tmp.replace(target)
    return target


# Refresh cadence is driven by the browser (lib/index.html), which polls the
# ACTIVE view only. Only the default Today view needs re-scanning every minute;
# the heavier reports cost ~12-16 CPU-seconds each and are rarely watched, so
# they re-scan a tenth as often. Inactive views are never polled at all.
#
# A value here is the refresh PERIOD, not a length of time an entry is kept.
# run_ccusage expires entries slightly before their period elapses, so each new
# period triggers exactly one fresh scan regardless of how long a scan takes.
_REFRESH_INTERVAL = 60   # browser poll interval; must match lib/index.html
_SLOW_INTERVAL = 600     # cadence for the non-default views
_SKILLS_INTERVAL = 3600  # skill scan: hourly, and it must match lib/index.html
TTL = {
    "/api/today": _REFRESH_INTERVAL,   # default view: re-scanned every minute
    "/api/week": _SLOW_INTERVAL,
    "/api/month": _SLOW_INTERVAL,
    "/api/range": _SLOW_INTERVAL,
    "/api/trend": _SLOW_INTERVAL,
    "/api/sessions": _SLOW_INTERVAL,   # the today view overrides this (see sessions())
    "/api/skills": _SKILLS_INTERVAL,  # local session-store scan, not a ccusage run
}

# A transient failure is remembered only briefly: long enough that concurrent
# waiters share it instead of each retrying, short enough that the endpoint
# recovers quickly rather than staying whole a full period.
_ERROR_TTL = 30

# Entries expire this many seconds before their period ends, so the next poll of
# the same cadence always triggers a fresh scan. Measured from the REQUEST, so it
# does not care when the scan started. The entry stays valid for
# `period - _EXPIRY_MARGIN` seconds, which must exceed the total time until a
# scan's data exists (queueing delay + runtime) or the entry would expire on
# write — keep the margin small and the period comfortably above one scan.
_EXPIRY_MARGIN = 5

# ccusage >= 20 ships its real binary as a platform-specific OPTIONAL dependency.
# npm treats a failed optional install as non-fatal: it drops the package from
# package-lock.json and then keeps the "satisfied" install forever, so the
# breakage is silent at install time and sticky afterwards (re-running npx never
# repairs it). That is upstream behaviour we cannot fix here, so the only thing
# left to us is the message: name the one command that does resolve it.
_NATIVE_MISSING_RE = re.compile(r"native binary is not available for [\w-]+")
_NATIVE_MISSING_HINT = (
    " — npm installs ccusage's native package as an optional dependency and silently"
    " drops it when that install fails (upstream issue, not the dashboard's)."
    " Fix: npm i -g ccusage@latest --force — the dashboard then uses the ccusage on"
    " PATH, no restart needed. See README → Troubleshooting."
)

# --- optional self-update check (purely user-triggered) ----------------------
# The dashboard is otherwise fully offline: it makes a network request ONLY when
# the user clicks the "check update" button in the UI. A short debounce stops
# rapid re-clicks from hammering the registry. Disable entirely with
# --no-update-check / CCUSAGE_NO_UPDATE_CHECK=1.
PACKAGE_NAME = "@caius_kong/ccusage-dashboard"
UPDATE_CHECKS = os.environ.get("CCUSAGE_NO_UPDATE_CHECK", "").lower() not in ("1", "true", "yes")
UPDATE_REGISTRY = os.environ.get("CCUSAGE_REGISTRY", "https://registry.npmjs.org")
CHECK_DEBOUNCE = 10  # seconds; ignore bursts of clicks

_update_lock = threading.Lock()
_last_check = None  # (timestamp, result dict) — debounce + last outcome


def run_ccusage(args: list[str], ttl: float) -> dict:
    """Run ccusage and cache the JSON report under its argv for one `ttl` window.

    ``ttl`` here is a refresh PERIOD (the cadence the browser polls this report
    at), and the entry is made to expire just before that period elapses — see
    _EXPIRY_MARGIN. Expiry is measured from the REQUEST time (the tick), not from
    when the scan happened to start, so queueing behind other scans cannot push
    an entry past the next tick and silently double the cadence.

    Two failure modes this avoids:

    * Stamping the pre-run clock gave an entry a lifetime of `ttl - runtime`,
      i.e. negative when a run outlasted its period, so the cache never hit and
      every poll re-executed ccusage.
    * Anchoring to the wall clock ("end of the current minute") expires an entry
      on write whenever a run starts near a boundary.

    Post-condition for any run shorter than `ttl - _EXPIRY_MARGIN`: the entry is
    valid now, and stale by the next poll of the same cadence.

    Requests for the same key are coalesced (single-flight): the first caller
    runs ccusage and the rest wait for its result, so N concurrent misses spawn
    1 subprocess. A global semaphore additionally caps concurrent ccusage
    processes at _MAX_CONCURRENT_RUNS across all keys, so warm-up and browser
    polls cannot stack heavy scans on top of each other.
    """
    key = " ".join(args)
    while True:
        now = time.time()
        with _lock:
            hit = _cache.get(key)
            if hit and hit[0] > now:
                return hit[1]  # type: ignore[return-value]
            waiter = _inflight.get(key)
            if waiter is None:
                waiter = threading.Event()
                _inflight[key] = waiter
                requested_at = now
                break
        waiter.wait()  # someone else is already running this exact key
    try:
        with _run_gate:
            try:
                proc = subprocess.run(
                    resolve_ccusage() + args,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if proc.returncode != 0:
                    detail = proc.stderr.strip() or proc.stdout.strip() or "no output"
                    if _NATIVE_MISSING_RE.search(detail):
                        detail += _NATIVE_MISSING_HINT
                    data = {"error": f"ccusage exited with status {proc.returncode}: {detail}"}
                else:
                    data = json.loads(proc.stdout)
            except Exception as exc:  # noqa: BLE001
                data = {"error": f"{exc}"}
        is_error = isinstance(data, dict) and bool(data.get("error"))
        window = _ERROR_TTL if is_error else ttl
        # Expire just before this period ends, measured from the REQUEST, so the
        # next poll of this cadence always finds it stale even if the scan was
        # queued behind others. Never let the margin swallow a short window.
        margin = min(_EXPIRY_MARGIN, window / 4)
        expires_at = requested_at + window - margin
        with _lock:
            _cache[key] = (expires_at, data)
        return data
    finally:
        with _lock:
            done = _inflight.pop(key, None)
        if done is not None:
            done.set()


def _read_current_version() -> str | None:
    """Version of the running package. Finds the nearest package.json whose name
    is ours (installed layout: <pkg>/package.json next to lib/; dev: repo root)."""
    try:
        for parent in APP_DIR.parents:
            pj = parent / "package.json"
            if pj.is_file():
                meta = json.loads(pj.read_text(encoding="utf-8"))
                if meta.get("name") == PACKAGE_NAME and meta.get("version"):
                    return str(meta["version"])
    except Exception:
        return None
    return None


# Snapshot taken once, at import: this process is running THOSE files. npm can
# reify the installed package.json to a newer version underneath a live process
# (see the launcher's upgrade path), and re-reading the disk would then report a
# version whose code is not what is actually serving requests.
_RUNNING_VERSION = _read_current_version()


def _num(s: str) -> int:
    m = re.match(r"\d+", s)
    return int(m.group()) if m else 0


def compare_versions(a: str, b: str) -> int:
    """Minimal numeric semver compare for simple x.y.z tags (no deps)."""
    pa = [_num(x) for x in re.sub(r"^v", "", a).split("-")[0].split(".")]
    pb = [_num(x) for x in re.sub(r"^v", "", b).split("-")[0].split(".")]
    for i in range(max(len(pa), len(pb))):
        x = pa[i] if i < len(pa) else 0
        y = pb[i] if i < len(pb) else 0
        if x != y:
            return -1 if x < y else 1
    return 0


def _fetch_latest_version() -> str:
    """One GET to the npm registry's <latest> dist-tag endpoint."""
    pkg = PACKAGE_NAME.replace("/", "%2F")
    url = f"{UPDATE_REGISTRY.rstrip('/')}/{pkg}/latest"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"ccusage-dashboard/{_RUNNING_VERSION or 'unknown'}",
        },
    )
    with urllib.request.urlopen(req, timeout=4) as resp:
        return str(json.loads(resp.read().decode("utf-8"))["version"])


def check_now() -> dict:
    """One synchronous registry lookup, triggered by the user's click. Debounced
    briefly so double-clicks don't hit the registry twice; never runs on its own."""
    global _last_check
    if not UPDATE_CHECKS:
        return {"disabled": True, "outdated": False}
    now = time.time()
    with _update_lock:
        if _last_check and now - _last_check[0] < CHECK_DEBOUNCE:
            return _last_check[1]
    current = _RUNNING_VERSION
    try:
        latest = _fetch_latest_version()
        result = {
            "current": current,
            "latest": latest,
            "outdated": bool(current) and bool(latest) and compare_versions(latest, current) > 0,
        }
    except Exception:
        result = {"current": current, "latest": None, "outdated": False, "error": "unreachable"}
    with _update_lock:
        _last_check = (time.time(), result)
    return result


def pick_all_row(rows: list[dict]) -> dict:
    return next((r for r in rows if r.get("agent") == "all"), None) or (rows[0] if rows else {})


def summarize(row: dict) -> dict:
    models = sorted(row.get("modelBreakdowns", []), key=lambda m: -m.get("cost", 0))
    total_from_models = sum(m.get("cost", 0) for m in models)
    return {
        "period": row.get("period") or row.get("date"),
        "totalCost": round(row.get("totalCost", total_from_models) or 0, 4),
        "inputTokens": row.get("inputTokens", 0),
        "outputTokens": row.get("outputTokens", 0),
        "cacheReadTokens": row.get("cacheReadTokens", 0),
        "cacheCreationTokens": row.get("cacheCreationTokens", 0),
        "models": [
            {
                "name": m.get("modelName") or m.get("name") or "?",
                "cost": round(m.get("cost", 0), 4),
                "inputTokens": m.get("inputTokens", 0),
                "outputTokens": m.get("outputTokens", 0),
                "cacheReadTokens": m.get("cacheReadTokens", 0),
                "cacheCreationTokens": m.get("cacheCreationTokens", 0),
            }
            for m in models
        ],
    }


def aggregate_range(data: dict, from_date: str, to_date: str) -> dict:
    """Merge per-day rows (daily range report) into one period summary."""
    rows = data.get("daily", []) or []
    agg: dict[str, dict] = {}
    total_cost = 0.0
    keys = ("cost", "inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens")
    for r in rows:
        if r.get("agent") != "all":
            continue
        total_cost += r.get("totalCost", 0) or 0
        for m in r.get("modelBreakdowns", []):
            name = m.get("modelName") or "?"
            t = agg.setdefault(name, {"name": name, **{k: 0 for k in keys}})
            for k in keys:
                t[k] += m.get(k, 0) or 0
    row = pick_all_row(rows)
    models = sorted(agg.values(), key=lambda m: -m["cost"])
    return {
        "period": f"{from_date} → {to_date}",
        "totalCost": round(total_cost, 4),
        "inputTokens": sum(r.get("inputTokens", 0) for r in rows if r.get("agent") == "all"),
        "outputTokens": sum(r.get("outputTokens", 0) for r in rows if r.get("agent") == "all"),
        "cacheReadTokens": sum(r.get("cacheReadTokens", 0) for r in rows if r.get("agent") == "all"),
        "cacheCreationTokens": sum(r.get("cacheCreationTokens", 0) for r in rows if r.get("agent") == "all"),
        "models": models,
        "dayCount": len([r for r in rows if r.get("agent") == "all"]),
    }


def trend(days: int = 30) -> dict:
    end = date.today()
    start = end - timedelta(days=days - 1)
    data = run_ccusage(
        ["daily", "--since", start.isoformat(), "--until", end.isoformat(), "--json", "--offline"],
        TTL["/api/trend"],
    )
    rows = data.get("daily", []) or []
    by_period = {r.get("period"): (r.get("totalCost", 0) or 0) for r in rows if r.get("agent") == "all"}
    out, d = [], start
    while d <= end:
        iso = d.isoformat()
        out.append({"period": iso, "totalCost": round(by_period.get(iso, 0.0), 4)})
        d += timedelta(days=1)
    return {"start": start.isoformat(), "end": end.isoformat(), "days": out}


def sessions(since_days: int = 30, period: str = "", from_date: str = "", to_date: str = "") -> dict:
    """Return ccusage's session report, each row labelled from its own session file.

    Every numeric cost/token field comes 100% from ccusage. The label data (title,
    branch, prompt) is read from the agent's local session store because ccusage's
    session report carries no workdir/branch/title at all; see _local_meta.

    Filtering: pass `period` in ("today" | "week" | "month") OR an explicit
    date range via `from_date`/`to_date` (YYYY-MM-DD). `since_days` is kept for
    backward compatibility with the old 7d/30d/90d/all selector.

    The window is passed to ccusage as --since/--until so it filters by usage
    EVENT date (entry.date) before summarising, exactly like the CLI session
    report. Filtering rows ourselves by lastActivity would keep a whole session's
    lifetime cost even when only a few events fall in the window, inflating the
    total (observed: today $229 vs ccusage's true $0.09).
    """
    today = date.today()
    lo = hi = None
    if from_date and to_date:
        try:
            lo = date.fromisoformat(from_date)
            hi = date.fromisoformat(to_date)
        except ValueError:
            lo = hi = None
    elif period == "today":
        lo = hi = today
    elif period == "week":
        lo = today - timedelta(days=6)
        hi = today
    elif period == "month":
        lo = today.replace(day=1)
        hi = today
    elif period == "custom":
        pass  # fall through to since_days below (legacy)
    if lo is None:
        lo = today - timedelta(days=since_days)
        hi = today

    ccusage_args = ["session", "--json", "--offline"]
    if lo and hi:
        ccusage_args += ["--since", lo.isoformat(), "--until", hi.isoformat()]
    # The sessions panel follows the active view, so its cache lifetime must
    # match that view's cadence: the today view is polled every minute, the
    # others every _SLOW_INTERVAL. Using the slow TTL for a today window would
    # keep the panel a minute stale behind its own refresh.
    sessions_ttl = TTL["/api/today"] if period == "today" else TTL["/api/sessions"]
    data = run_ccusage(ccusage_args, sessions_ttl)
    rows = data.get("session") or []

    out = []
    for r in rows:
        meta = r.get("metadata") or {}
        sid = r.get("period")
        last_activity = meta.get("lastActivity") or ""
        project_raw = meta.get("projectPath") or ""
        agent_name = r.get("agent", "?")
        short_id, copy_id = _session_ids(agent_name, sid)
        meta = _local_meta(agent_name, copy_id, project_raw)
        cwd = meta["cwd"]
        dir_name = ""
        if cwd:
            cwd_base = cwd.rstrip("/").split("/")[-1]
            if cwd_base:
                dir_name = cwd_base
        if not cwd:
            # ccusage's own projectPath (pi only, and lossy) is the last resort.
            cwd = _decode_cwd(project_raw)
            dir_name = _basename(project_raw)
        title, title_kind = _title(meta, dir_name)
        models = sorted(
            (
                {"name": b.get("modelName") or "?", "cost": round(b.get("cost", 0) or 0, 4)}
                for b in (r.get("modelBreakdowns") or [])
            ),
            key=lambda m: m["cost"],
            reverse=True,
        )
        out.append(
            {
                "id": sid or "",
                "shortId": short_id,
                "copyId": copy_id,
                "title": title,
                "titleKind": title_kind,
                "prompt": meta["prompt"],
                "branch": meta["branch"],
                "nick": meta["nick"],
                "role": meta["role"],
                "agent": agent_name,
                "cost": round(r.get("totalCost", 0) or 0, 4),
                "inputTokens": r.get("inputTokens", 0),
                "outputTokens": r.get("outputTokens", 0),
                "cacheReadTokens": r.get("cacheReadTokens", 0),
                "cacheCreationTokens": r.get("cacheCreationTokens", 0),
                "lastActivity": last_activity,
                "models": models,
                "cwd": cwd,
                "projectKey": project_raw,
            }
        )
    out.sort(key=lambda s: s["cost"], reverse=True)
    total_cost = round(sum(s["cost"] for s in out), 4)
    return {"total": len(out), "totalCost": total_cost, "sessions": out}


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CODEX_ROLLOUT_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")


def _session_ids(agent: str, period: str):
    """(short display id, full id to copy) for a session row, or ("", "").

    codex's `period` is a date path ("2026/11/20/rollout-<ts>-<uuid>"), so its
    first characters are a date, not an id; the uuid tail is the id that
    `codex resume` accepts. A period that is no id at all (ccusage emits
    "session" when it cannot attribute one) has nothing worth showing or copying.
    """
    sid = period or ""
    if agent == "codex":
        m = _CODEX_ROLLOUT_RE.match(sid.split("/")[-1])
        if m:
            uuid = m.group(1)
            return uuid[:8], uuid
        return "", ""
    if _UUID_RE.match(sid):
        return sid[:8], sid
    return "", ""


# --- Local session stores: the only source of row LABELS ---
#
# ccusage's session report carries no workdir, branch or title. Its entire payload
# (verified over the full history, every agent) is:
#   period, agent, tokens/cost, modelsUsed, modelBreakdowns, metadata.lastActivity,
#   metadata.projectPath (pi only), metadata.reasoningOutputTokens (codex only).
# So a row's label is read from the agent's own session file: the workdir, the
# checked-out branch, and the first real user prompt. This is a DISPLAY label only
# — every numeric value on the row still comes 100% from ccusage.

# A branch checked out in the main worktree names no task; fall through to the dir.
_DEFAULT_BRANCHES = {"main", "master", "develop", "trunk", "head"}

# Harness text that precedes the user's actual ask inside a session file.
_NOISE_PREFIX = (
    "<environment_context>",
    "<skills_instructions>",
    "<multi_agent_role>",
    "<multi_agent_mode>",
    "<user_instructions>",
    "# AGENTS.md instructions",
    "# CLAUDE.md instructions",
    "Caveat: The messages below",
    "[Request interrupted",
    "This session is being continued",
)
_INSTR_BLOCK_RE = re.compile(
    r"^#\s+\w+\.md instructions\s*<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*", re.S
)
# Tags may carry attributes: <skill name="…" location="…">…</skill>
_XML_BLOCK_RE = re.compile(r"^<([a-z][\w-]*)(?:\s[^>]*)?>.*?</\1>\s*", re.S)

_META_CACHE = {}  # "agent\x1fsession" -> meta dict (successful reads only)


def _iter_head(path, limit=500):
    """Yield parsed records from the head of a session file."""
    try:
        with open(path, encoding="utf-8") as fh:
            for _ in range(limit):
                line = fh.readline()
                if not line:
                    return
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    continue
    except OSError:
        return


def _block_text(content) -> str:
    """Flatten a message body. Codex/claude use input_text/output_text, not text."""
    if isinstance(content, str):
        return content
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict) and b.get("text"):
                out.append(b["text"])
    return "\n".join(out)


def _prompt_text(content):
    """The user's actual ask, with harness preambles stripped; None if there is none."""
    text = _block_text(content).strip()
    for _ in range(6):
        before = text
        text = _INSTR_BLOCK_RE.sub("", text, count=1)
        text = _XML_BLOCK_RE.sub("", text, count=1)
        text = text.strip()
        if text == before:
            break
    text = " ".join(text.split()).strip(" -#>|")
    if len(text) < 10 or any(text.startswith(n) for n in _NOISE_PREFIX):
        return None
    return text


def _read_session(agent, path) -> dict:
    """workdir + branch + sub-agent identity + first prompt, in one pass."""
    meta = {"cwd": "", "branch": "", "nick": "", "role": "", "prompt": ""}
    for rec in _iter_head(path):
        if agent == "codex":
            if rec.get("type") == "session_meta":
                pl = rec.get("payload") or {}
                meta["cwd"] = meta["cwd"] or (pl.get("cwd") or "").strip().rstrip("/")
                meta["nick"] = meta["nick"] or (pl.get("agent_nickname") or "")
                meta["role"] = meta["role"] or (pl.get("agent_role") or "")
                git = pl.get("git") or {}
                meta["branch"] = meta["branch"] or (git.get("branch") or "")
            elif rec.get("type") == "response_item":
                pl = rec.get("payload") or {}
                if pl.get("type") == "message" and pl.get("role") == "user" and not meta["prompt"]:
                    meta["prompt"] = _prompt_text(pl.get("content")) or ""
        elif agent == "claude":
            meta["cwd"] = meta["cwd"] or (rec.get("cwd") or "").strip().rstrip("/")
            meta["branch"] = meta["branch"] or (rec.get("gitBranch") or "")
            if rec.get("type") == "user" and not rec.get("isMeta") and not meta["prompt"]:
                msg = rec.get("message") or {}
                if msg.get("role") == "user":
                    meta["prompt"] = _prompt_text(msg.get("content")) or ""
        elif agent == "pi":
            if rec.get("type") == "session":
                meta["cwd"] = meta["cwd"] or (rec.get("cwd") or "").strip().rstrip("/")
            if rec.get("type") == "message" and not meta["prompt"]:
                msg = rec.get("message") or {}
                if msg.get("role") == "user":
                    meta["prompt"] = _prompt_text(msg.get("content")) or ""
        if meta["cwd"] and meta["prompt"]:
            break
    return meta


def _session_file(agent, sid, project_key):
    """Locate an agent's session file by id (pi keys its dir by project, not id)."""
    home = Path.home()
    if agent == "pi":
        if not project_key or not sid:
            return None
        d = home / ".pi" / "agent" / "sessions" / project_key
        hits = sorted(d.glob(f"*_{sid}.jsonl")) if d.is_dir() else []
        return hits[0] if hits else None
    if not sid:
        return None
    if agent == "claude":
        proj = home / ".claude" / "projects"
        if proj.is_dir():
            for sub in proj.iterdir():
                if sub.is_dir():
                    hits = list(sub.glob(f"{sid}*.jsonl"))
                    if hits:
                        return hits[0]
        return None
    if agent == "codex":
        root = home / ".codex" / "sessions"
        hits = list(root.glob(f"*/*/*/rollout-*{sid}*.jsonl")) if root.is_dir() else []
        return hits[0] if hits else None
    return None


def _meta_key(agent, sid, project_key="") -> str:
    """Cache key: a pi project holds many sessions, so the id must be in the key."""
    return agent + "\x1f" + sid + "\x1f" + project_key


def _local_meta(agent, sid, project_key="") -> dict:
    """Label data for one session, cached once its prompt is known.

    Caching only complete reads keeps a live session from being pinned with no
    prompt for the life of the process; an incomplete read costs one file head.
    """
    key = _meta_key(agent, sid, project_key)
    hit = _META_CACHE.get(key)
    if hit is not None:
        return hit
    path = _session_file(agent, sid, project_key)
    meta = _read_session(agent, path) if path else {"cwd": "", "branch": "", "nick": "", "role": "", "prompt": ""}
    if meta["prompt"]:
        _META_CACHE[key] = meta
    return meta


def _title(meta: dict, dir_name: str):
    """label1 ?? label2 ?? "" — the strongest identifying label available.

    A non-default branch names the task ("fix/teams-reply-plan-blocks"); the
    workdir name is next; with neither, the row falls back to its own timestamp.
    """
    branch = (meta.get("branch") or "").strip()
    if branch and branch.lower() not in _DEFAULT_BRANCHES:
        return branch, "branch"
    if dir_name:
        return dir_name, "workdir"
    return "", "time"


def _decode_cwd(raw: str) -> str:
    """Best-effort decode of ccusage's projectPath into a readable path.

    pi's projectPath is a Claude-Code-style encoded dir name where '/' became '-',
    and literal '-' inside a dir name is NOT distinguishable from the separator
    (encoding is lossy). So this is approximate: 'fund-tracker' may come back as
    'fund/tracker'. The authoritative string is the raw projectPath itself.
    Example: '--Users-caius-kong-Documents-...-AutoTrans--' -> /Users/caius_kong/.../AutoTrans
    """
    if not raw:
        return ""
    parts = [p for p in raw.replace("-", "/").split("/") if p]
    if not parts:
        return ""
    return "/" + "/".join(parts)


def _basename(raw: str) -> str:
    """Last path segment of projectPath as a readable dir name.

    Works even for encoded paths (the trailing segment is unaffected by the
    dash encoding except when the real dir name itself contains '-'s).
    """
    if not raw:
        return ""
    cleaned = raw.strip("/-\\")
    if not cleaned:
        return ""
    parts = cleaned.replace("-", "/").split("/")
    last = parts[-1] if parts else cleaned
    # If the real dir name itself got dash-encoded (e.g. 'my-proj' -> 'my_proj'),
    # we can't perfectly recover it; fall back to a reasonable label.
    return last or cleaned


# --- Skill usage: the 30-day frequency panel ---
#
# ccusage reports tokens and cost, never which skills an agent loaded, so this
# panel is a DISPLAY-ONLY read of the agents' own session stores (the same
# exception the Sessions row labels already make).
#
# A call is one time a skill's instructions entered the context, attributed to the
# harness that did it:
#   load : the harness injection block in a user message — `<skill name="X"
#          location="...">` (pi), `<skill>\n<name>X</name>` (codex), or claude's
#          `Base directory for this skill: <dir>` preamble. This is what a typed
#          skill command produces (pi `/skill:X`, codex `$name`, claude `/name`).
#   read : the model opening `<name>/SKILL.md` (pi's normal load path), or a
#          read/Read/Skill tool call naming the skill.
# A typed `/skill:X` is NOT counted on its own: what puts instructions in the
# context is the injection block it produces, and pi records the command and that
# block as two separate user messages — counting both would double every
# command-driven call. A command that resolved to nothing loaded nothing either.
# Within one session file a skill counts once per _CALL_WINDOW: pi injects a
# skill and then reads the same SKILL.md seconds later as part of the same turn,
# and both records must not read as two calls. A different skill read in that turn
# (a preflight read) is still its own call, and a new invocation minutes later is
# counted again.
#
# Only user text and tool-call arguments are searched: assistant prose and file
# contents mention SKILL.md constantly (this repo's own code defines the
# injection block), and counting those yields thousands.
_SKILL_SOURCES = [
    ("pi", ".pi/agent/sessions"),
    ("claude", ".claude/projects"),
    ("codex", ".codex/sessions"),
]
HARNESSES = ("pi", "claude", "codex")
# Two injection shapes exist: pi writes `<skill name="X" location="...">`, codex
# writes a block `<skill>\n<name>X</name>\n<path>...</path>`.
# Two records of the same turn sit seconds apart; two real invocations do not.
_CALL_WINDOW = 120
# Byte pre-filters: a line must carry one of these to be worth parsing at all.
_SKILL_MARKERS = (b"SKILL.md", b"Base directory for this skill")
# A real pi injection always carries location="..."; prose quoting the format does not.
_RE_SKILL_LOAD = re.compile(r'<skill name="([^"\\]+)"\s+location=')
_RE_SKILL_BLOCK = re.compile(r"<skill>\s*<name>([^<\s]+)</name>")
_RE_SKILL_DIR = re.compile(r"Base directory for this skill:\s*(\S+)")
_RE_SKILL_FILE = re.compile(r"([A-Za-z0-9._-]+)/SKILL\.md$")

# Cached by window: the scan reads every session file in the window (hundreds of
# MB here), so it is cached for an hour and serialised — a second caller
# waits for the first scan and then hits the cache instead of rescanning.
#
# Why hourly and not the 60s default view: one scan measured on this machine is
# ~2.9s wall / ~2.1s CPU / ~108MB peak RSS against ~600MB of session logs. At
# 3600s that is ~0.06% of one core; at 60s it would be ~3.5% plus a 108MB spike
# every minute, for a number that changes at most a few times a day. Recomputing
# per page load is worse still (a reload would pay the full scan), and 24h would
# hide a skill you just used. So: cached per hour, warmed at boot.
_SKILLS_CACHE = {}  # days -> (expires_at, payload)
_skills_lock = threading.Lock()

# --- Installed skill inventory: the denominator of the usage panel ---
#
# The log scan can only report skills that were USED: a skill nobody has loaded
# is absent, not zero — and those are exactly the ones worth pruning. So the
# inventory supplies the other side of the join, walking the same roots the
# harness loads skills from: the two personal trees, package-bundled skills
# (npm plugins and git-installed plugins), and the project-level trees of the
# working directories the session logs mention (the only way the dashboard can
# know which repos are in play).
_SKILL_CONTAINERS = [
    ("pi", ".pi/agent/skills"),
    ("agents", ".agents/skills"),
    ("claude", ".claude/skills"),
    ("codex", ".codex/skills"),
    ("codex", ".codex/skills/.system"),
    ("npm", ".pi/agent/npm/node_modules/*/skills"),
    ("npm", ".pi/agent/npm/node_modules/*/*/skills"),
    ("git", ".pi/agent/git/*/*/*/skills"),
]
# Which harnesses load from which root. `~/.agents/skills` is the shared tree:
# codex records it verbatim in its injection block, and pi lists it too.
_SOURCE_HARNESSES = {
    "pi": ("pi",),
    "agents": ("pi", "codex"),
    "claude": ("claude",),
    "codex": ("codex",),
    "npm": ("pi",),
    "git": ("pi",),
    "project": ("pi",),
    "project-shared": ("pi", "codex"),
}
_PROJECT_CONTAINERS = (("project", ".pi/skills"), ("project-shared", ".agents/skills"))
# A cwd is skipped when it is a scratch tree: eval runs copy skills into /tmp and
# *-workspace/ snapshots, and those must not enter the inventory.
_EVAL_PATH_MARKERS = ("/tmp/", "/var/folders/", "/private/var/", "-workspace/", "/evals/")
_MAX_PROJECT_CWDS = 40  # bounds the inventory walk on a machine with many repos
_FRONTMATTER_LIMIT = 8192


def _skill_frontmatter(path) -> dict:
    """name / description / disable-model-invocation from a SKILL.md's frontmatter.

    A hand-rolled subset of YAML (no third-party parser allowed): `key: value`,
    quoted scalars, and the folded (`>`) / literal (`|`) block scalars that a fifth
    of the installed skills use for their description. Anything else is ignored
    rather than guessed at.
    """
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            head = fh.read(_FRONTMATTER_LIMIT)
    except OSError:
        return {}
    if not head.startswith("---"):
        return {}
    end = head.find("\n---", 3)
    if end == -1:
        return {}
    out, lines, i = {}, head[3:end].splitlines(), 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line[:1] in (" ", "\t") or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if value in ("|", "|-", "|+", ">", ">-", ">+") or not value:
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in (" ", "\t")):
                block.append(lines[i].strip())
                i += 1
            value = ("\n" if value.startswith("|") else " ").join(block).strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in ('"', "'"):
            quoted, value = value[0], value[1:-1]
            if quoted == '"':
                value = value.replace('\\"', '"').replace("\\\\", "\\")
        out[key] = value
    return out


def _ignore_patterns(root: Path) -> list[str]:
    """gitignore-style patterns from a skill root's .ignore / .gitignore.

    Only the subset that matters here: comments and negations are skipped and a
    trailing '/' marks a directory. A pattern matches a candidate's relative path
    or any single path segment.
    """
    pats = []
    for name in (".ignore", ".gitignore"):
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith(("#", "!")):
                pats.append(line.rstrip("/"))
    return pats


def _is_ignored(rel: str, patterns) -> bool:
    if not patterns:
        return False
    parts = rel.split("/")
    for p in patterns:
        if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(parts[-1], p):
            return True
        if "/" not in p and any(fnmatch.fnmatch(part, p) for part in parts):
            return True
    return False


def project_skill_containers(cwds) -> list:
    """Project-level skill trees for the working directories seen in the logs."""
    out = []
    live = [c for c in cwds if c and not any(m in c + "/" for m in _EVAL_PATH_MARKERS)]
    for cwd in list(dict.fromkeys(live))[:_MAX_PROJECT_CWDS]:
        for source, rel in _PROJECT_CONTAINERS:
            # A repo path may contain glob metacharacters ([, *, ?); escape the cwd
            # half so such a repo still resolves instead of silently matching nothing.
            out.append((source, os.path.join(glob.escape(cwd), rel)))
    return out


def installed_skills(project_cwds=(), containers=None) -> dict:
    """name -> {name, path, source, cost, disabled, harnesses} for every installed skill.

    `harnesses` is every harness whose roots carry this name: the shared
    ~/.agents/skills tree belongs to pi and codex, so one skill can be owned by
    both, and the keep-pricier rule below only chooses which copy is displayed.

    `cost` is what this skill's metadata costs the system prompt every turn:
    len(name) + len(description), whitespace collapsed. `containers` is a
    [(source, path-or-glob)] list; tests pass a fixture instead of the real trees.
    """
    home = Path.home()
    pairs = (
        list(_SKILL_CONTAINERS) + project_skill_containers(project_cwds)
        if containers is None
        else list(containers)
    )
    found = {}
    for source, pattern in pairs:
        base = pattern if os.path.isabs(pattern) else str(home / pattern)
        for container in sorted(glob.glob(base)):
            root = Path(container)
            if not root.is_dir():
                continue
            patterns = _ignore_patterns(root)
            for skill_md in sorted(root.glob("*/SKILL.md")):
                rel = skill_md.parent.name
                if _is_ignored(rel, patterns):
                    continue
                fm = _skill_frontmatter(skill_md)
                name = str(fm.get("name") or rel).strip() or rel
                desc = " ".join(str(fm.get("description") or "").split())
                cost = len(name) + len(desc)
                harnesses = list(_SOURCE_HARNESSES.get(source, ("pi",)))
                prev = found.get(name)
                shown = {"source": source, "path": _short_path(skill_md, home)}
                copies = dict(prev["copies"]) if prev is not None else {}
                for harness in harnesses:
                    # first root wins per harness: the copy that harness actually reads
                    copies.setdefault(harness, dict(shown))
                if prev is not None:
                    for harness in harnesses:
                        if harness not in prev["harnesses"]:
                            prev["harnesses"].append(harness)
                    if prev["cost"] >= cost:
                        prev["copies"] = copies  # cheaper copy loses, its paths are kept
                        continue  # same skill installed twice: keep the pricier copy
                    harnesses = prev["harnesses"]  # the pricier copy wins, the union stays
                found[name] = {
                    "name": name,
                    "path": shown["path"],
                    "source": source,
                    "cost": cost,
                    "harnesses": harnesses,
                    "copies": copies,
                    "disabled": str(fm.get("disable-model-invocation", "")).strip().lower() == "true",
                }
    return found


def _short_path(path: Path, home: Path) -> str:
    """Path with the home directory abbreviated to '~' for display (prefix only:
    a sibling like /Users/me2 must not become '~2')."""
    text, prefix = str(path), str(home) + os.sep
    return "~" + text[len(str(home)):] if text.startswith(prefix) else text


def _session_cwd(agent: str, head_lines) -> str:
    """The working directory a session file records, or "" — for project skill roots."""
    for line in head_lines:
        if not line.strip() or len(line) > 2000:
            continue  # a system-prompt record can be hundreds of KB; never parse it
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue  # a valid-JSON scalar/array line must not abort the whole scan
        cwd = ""
        if agent == "codex":
            if rec.get("type") == "session_meta":
                cwd = (rec.get("payload") or {}).get("cwd") or ""
        else:
            cwd = rec.get("cwd") or ""  # pi: the session record; claude: every record
        if isinstance(cwd, str) and cwd.strip():
            return cwd.strip().rstrip("/")
    return ""


def _entry_ts(value):
    """Epoch seconds for a session record's timestamp, or None when unreadable."""
    if isinstance(value, (int, float)) and value > 0:
        return value / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _iso(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else ""


def _skill_tool_names(blocks) -> list[str]:
    """Skills touched by the tool calls in one assistant message."""
    out = []
    if not isinstance(blocks, list):
        return out
    for b in blocks:
        if not isinstance(b, dict) or b.get("type") not in ("toolCall", "tool_use"):
            continue
        tool = str(b.get("name") or "").lower()
        args = b.get("arguments") or b.get("input") or {}
        if not isinstance(args, dict):
            continue
        if tool == "skill":  # claude's Skill tool names the skill directly
            name = str(args.get("skill") or args.get("command") or "").strip(" /")
            if name and "/" not in name:
                out.append(name)
            continue
        if tool != "read":
            continue
        target = args.get("path") or args.get("file_path") or ""
        if not isinstance(target, str) or not target.endswith("SKILL.md"):
            continue
        m = _RE_SKILL_FILE.search(target.rstrip())
        if m and m.group(1) not in (".", ".."):
            out.append(m.group(1))
    return out


def _skill_record(agent, rec):
    """(role, text, skills_touched) for one session record, or None.

    Each harness nests the same fields differently: pi wraps every record in
    {"type": "message", "message": {...}}, claude writes {"type": "user"|
    "assistant", "message": {...}}, codex writes {"type": "response_item",
    "payload": {...}} and reads files through the shell (no read tool call), so
    codex contributes injection blocks only.
    """
    if agent == "codex":
        if rec.get("type") != "response_item":
            return None
        pl = rec.get("payload")
        if not isinstance(pl, dict) or pl.get("type") != "message":
            return None
        role = pl.get("role") or ""
        return role, _block_text(pl.get("content")) if role == "user" else "", []
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    if rec.get("type") == "message":  # pi
        role = msg.get("role") or ""
    else:  # claude: the record type carries the role, tool results included
        role = msg.get("role") or rec.get("type") or ""
    blocks = msg.get("content")
    if role == "user":
        # Only real text blocks: a claude tool_result block carries "content",
        # not "text", so _block_text already skips it.
        return role, _block_text(blocks), []
    return role, "", _skill_tool_names(blocks)


def scan_skill_usage(days: int = 30, roots=None, now=None, containers=None) -> dict:
    """Per-skill call counts over the last `days` days, joined to the inventory.

    `roots` is a [(agent, path)] list (tests pass a fixture dir); paths may be
    absolute or relative to $HOME. A skill counts once per _CALL_WINDOW (120s),
    the observable proxy for a turn, however many records of that turn touch it. Every installed skill is reported even with no
    activity — that zero is the pruning signal — so `containers` (also
    fixture-able) supplies the inventory; [] turns it off.
    """
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    # Day buckets are UTC whole days, oldest first: the panel plots the shape of
    # the window, so it needs "how many on day N", not a timezone-correct date.
    day0 = int((now - (days - 1) * 86400) // 86400)
    home = Path.home()
    stats = {}  # name -> counters
    cwds = []  # session working dirs, for the project-level skill trees
    sessions_in_window = 0
    for agent, rel in _SKILL_SOURCES if roots is None else roots:
        root = Path(rel) if os.path.isabs(rel) else home / rel
        if not root.is_dir():
            continue
        for path in sorted(root.glob("**/*.jsonl")):
            try:
                if path.stat().st_mtime < cutoff:
                    continue
                raw = path.read_bytes()
            except OSError:
                continue
            sessions_in_window += 1
            lines = raw.split(b"\n")
            cwd = _session_cwd(agent, lines[:40])
            if cwd:
                cwds.append(cwd)
            if not any(marker in raw for marker in _SKILL_MARKERS):
                continue

            def touch(name, ts, manual):
                row = stats.get(name)
                if row is None:
                    row = stats[name] = {"calls": 0, "by": {}, "manual": {}, "last": 0}
                row["calls"] += 1
                row["by"][agent] = row["by"].get(agent, 0) + 1
                if manual:  # a /skill: command forced it; otherwise the model read it
                    row["manual"][agent] = row["manual"].get(agent, 0) + 1
                if ts and ts > row["last"]:
                    row["last"] = ts
                if ts:
                    # Per harness too: on a tab, the row's date must be that
                    # harness's last call, not the latest call by anyone.
                    row.setdefault("lastBy", {})
                    row["lastBy"][agent] = max(row["lastBy"].get(agent, 0), ts)
                if ts:
                    # Clamped, not skipped: the calls window can start mid-day, and a
                    # call in that partial first day still belongs to the oldest bar.
                    day = min(max(int(ts // 86400) - day0, 0), days - 1)
                    # Bucketed per harness: the panel is per tab, so a bar must never
                    # count a harness the row's own call count excludes.
                    bars = row.setdefault("series", {}).setdefault(agent, [0] * days)
                    bars[day] += 1

            recent = {}  # name -> ts of the call already counted in this window
            for line in lines:
                if not any(marker in line for marker in _SKILL_MARKERS):
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                parsed = _skill_record(agent, rec)
                if parsed is None:
                    continue
                role, text, touched = parsed
                ts = _entry_ts(rec.get("timestamp"))
                if ts is not None and ts < cutoff:
                    continue  # a session file can hold records older than its mtime
                def call(name, ts, manual=False):
                    prev = recent.get(name)
                    if ts is not None and prev is not None and ts - prev <= _CALL_WINDOW:
                        # Same turn: the injection and its read are one call. If the
                        # read was seen first and a typed command then loaded the same
                        # skill, the forced load is what explains it: promote the flag.
                        if manual:
                            row = stats.get(name)
                            if row is not None and not row["manual"].get(agent):
                                row["manual"][agent] = row["manual"].get(agent, 0) + 1
                        return
                    touch(name, ts, manual)
                    if ts is not None:
                        recent[name] = ts

                for name in dict.fromkeys(touched):
                    call(name, ts)  # a read or Skill tool call: the model loaded it itself
                if not text or role != "user":
                    continue  # assistant/developer prose must never count
                names = set(_RE_SKILL_LOAD.findall(text)) | set(_RE_SKILL_BLOCK.findall(text))
                # claude names the skill by its directory, not by a skill name.
                names.update(os.path.basename(d.rstrip("/")) for d in _RE_SKILL_DIR.findall(text))
                for name in names:
                    if name:
                        call(name, ts, manual=True)  # an injection block is a typed command's load

    inv = installed_skills(cwds, containers=containers)
    # A read names a skill by its directory, the inventory by its frontmatter
    # name; where the two differ (computer-use/ vs name: orca-computer-use) the
    # counts belong to the installed row, not to a second ghost row.
    alias = {}
    for name, info in inv.items():
        dir_name = os.path.basename(os.path.dirname(info["path"]))
        if dir_name == name:
            continue
        if alias.setdefault(dir_name, name) != name:
            alias[dir_name] = ""  # two roots share a dir name: do not guess
    for name in list(stats):
        target = alias.get(name)
        if name in inv or target is None:
            continue
        ghost = stats.pop(name)
        row = stats.setdefault(target, {"calls": 0, "by": {}, "manual": {}, "last": 0})
        row["calls"] += ghost["calls"]
        for harness, bars in (ghost.get("series") or {}).items():
            mine = row.setdefault("series", {}).setdefault(harness, [0] * days)
            row["series"][harness] = [a + b for a, b in zip(mine, bars)]
        for harness, count in ghost["by"].items():
            row["by"][harness] = row["by"].get(harness, 0) + count
        for harness, count in ghost["manual"].items():
            row["manual"][harness] = row["manual"].get(harness, 0) + count
        row["last"] = max(row["last"], ghost["last"])
        for harness, ts in (ghost.get("lastBy") or {}).items():
            row.setdefault("lastBy", {})
            row["lastBy"][harness] = max(row["lastBy"].get(harness, 0), ts)
    # What is left is a name that exists only as text in the logs: an eval
    # snapshot copied under /tmp, a repo outside the scanned roots, or prose
    # quoting the injection format. The panel reports installed skills, so these
    # are dropped rather than listed as a second, unactionable class of row.
    rows = {
        name: {
            "name": name,
            "calls": stats[name]["calls"],
            "byHarness": stats[name]["by"],
            "manual": stats[name]["manual"],
            "lastUsed": _iso(stats[name]["last"]),
            "lastUsedByHarness": {
                harness: _iso(ts) for harness, ts in (stats[name].get("lastBy") or {}).items()
            },
            "series": stats[name].get("series") or {},
        }
        for name in stats
        if name in inv
    }
    merged = []
    for name, info in inv.items():
        row = rows.pop(name, None) or {
            "name": name,
            "calls": 0,
            "byHarness": {},
            "manual": {},
            "lastUsed": "",
            "lastUsedByHarness": {},
            "series": {},
        }
        row.update(
            {"installed": True, "cost": info["cost"], "disabled": info["disabled"],
             "source": info["source"], "path": info["path"],
             "harnesses": list(info.get("harnesses") or []),
             "copies": dict(info.get("copies") or {})}
        )
        merged.append(row)
    # Calls first, then cost: the never-called tail is ordered by what it costs the
    # system prompt every turn, i.e. by what deleting it would buy back.
    merged.sort(key=lambda r: (-r["calls"], -r["cost"], r["name"]))
    unused = [r for r in merged if not r["calls"]]
    # What each harness has and what it actually used. A call is attributed to the
    # harness whose session made it, so a harness can call a skill another harness
    # owns; "called" therefore counts the intersection with what it has installed.
    per_harness = {name: {"installed": 0, "called": 0, "calls": 0, "manual": 0, "roots": {}}
                   for name in HARNESSES}
    for row in merged:
        for harness in row["harnesses"]:
            stats_h = per_harness.setdefault(
                harness, {"installed": 0, "called": 0, "calls": 0, "manual": 0, "roots": {}})
            stats_h["manual"] += row["manual"].get(harness, 0)
            stats_h["installed"] += 1
            # Which of this harness's own roots the skill comes from, so the chip
            # can explain "98" instead of leaving the reader to guess.
            root = (row["copies"].get(harness) or {}).get("source") or row["source"]
            stats_h["roots"][root] = stats_h["roots"].get(root, 0) + 1
            calls_h = row["byHarness"].get(harness, 0)
            stats_h["calls"] += calls_h
            if calls_h:
                stats_h["called"] += 1
    return {
        "days": days,
        "sessionsScanned": sessions_in_window,
        "total": len(merged),
        "installed": len(merged),
        "unused": len(unused),
        "promptCost": sum(r["cost"] for r in merged if not r["disabled"]),
        "unusedCost": sum(r["cost"] for r in unused if not r["disabled"]),
        "perHarness": per_harness,
        "skills": merged,
    }


def skills(days: int = 30) -> dict:
    """scan_skill_usage cached for one hourly period (single-flight via the lock)."""
    now = time.time()
    with _skills_lock:
        hit = _SKILLS_CACHE.get(days)
        if hit and hit[0] > now:
            return hit[1]
        data = scan_skill_usage(days)
        window = TTL["/api/skills"]
        _SKILLS_CACHE[days] = (now + window - min(_EXPIRY_MARGIN, window / 4), data)
        return data


class Handler(BaseHTTPRequestHandler):
    server_version = "ccusage-ui/0.2"

    def log_message(self, fmt, *args):  # quieter logs
        pass

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_POST(self):  # noqa: N802
        path, _, _ = self.path.partition("?")
        if path != "/api/budget":
            self._send(404, b"not found", "text/plain")
            return
        # Require a JSON body: a cross-origin HTML form cannot send this type
        # without a preflighted request, and this server answers no preflight,
        # so a random page the user has open cannot rewrite their budget.
        if "json" not in self.headers.get("Content-Type", "").lower():
            self._json({"error": "Content-Type must be application/json"}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > 4096:
                raise ValueError("bad body length")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("body must be a JSON object")
            value = validate_budget(payload.get("budget"))
        except ValueError as exc:
            self._json({"error": f"invalid budget: {exc}"}, 400)
            return
        global BUDGET
        try:
            saved_to = save_budget(value)
        except OSError as exc:
            self._json({"error": f"could not save the budget: {exc}"}, 500)
            return
        BUDGET = value
        self._json({"budget": BUDGET, "savedTo": str(saved_to)})

    def do_GET(self):  # noqa: N802
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)

        if path in ("/", "/index.html"):
            self._send(200, (APP_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._json({"ok": True, "version": _RUNNING_VERSION, "budget": BUDGET})
            return
        if path == "/api/update":
            self._json(check_now())
            return

        if path == "/api/today":
            data = run_ccusage(["daily", "--last", "1", "--json", "--offline"], TTL[path])
            rows_key, summary = "daily", summarize(pick_all_row(data.get("daily", [])))
        elif path == "/api/week":
            data = run_ccusage(["weekly", "--last", "1", "--json", "--offline"], TTL[path])
            summary = summarize(pick_all_row(data.get("weekly", [])))
        elif path == "/api/month":
            data = run_ccusage(["monthly", "--last", "1", "--json", "--offline"], TTL[path])
            summary = summarize(pick_all_row(data.get("monthly", [])))
            summary["budget"] = BUDGET
            summary["budgetUsedPct"] = round((summary["totalCost"] / BUDGET) * 100, 1) if BUDGET else 0
        elif path == "/api/range":
            frm, to = params.get("from", ""), params.get("to", "")
            if not frm or not to:
                self._json({"error": "from/to required (YYYY-MM-DD)"})
                return
            data = run_ccusage(["daily", "--since", frm, "--until", to, "--json", "--offline"], TTL[path])
            summary = aggregate_range(data, frm, to)
        elif path == "/api/trend":
            days = max(1, min(366, int(params.get("days", "30"))))
            self._json(trend(days))
            return
        elif path == "/api/sessions":
            period = params.get("period", "")
            frm, to = params.get("from", ""), params.get("to", "")
            days = max(1, min(366, int(params.get("days", "30"))))
            self._json(sessions(days, period, frm, to))
            return
        elif path == "/api/skills":
            days = max(1, min(366, int(params.get("days", "30"))))
            self._json(skills(days))
            return
        else:
            self._send(404, b"not found", "text/plain")
            return

        if isinstance(data, dict) and data.get("error"):
            self._json({"error": data["error"]})
            return
        self._json(summary)


def main() -> None:
    global BUDGET, _CCUSAGE_PATH_OVERRIDE, UPDATE_CHECKS
    parser = argparse.ArgumentParser(description="ccusage dashboard")
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--budget",
        type=float,
        default=None,
        help="monthly budget cap in USD (default 300, or the value last saved on the page)",
    )
    parser.add_argument("--ccusage-path", default=None, help="explicit path to a ccusage binary or src/cli.js")
    parser.add_argument("--no-warm", action="store_true", help="skip background warm-up (first requests may be slow)")
    parser.add_argument("--no-update-check", action="store_true", help="disable the npm version hint entirely")
    args = parser.parse_args()

    # Explicit launch flags are the most specific instruction; otherwise a cap
    # saved from the page (if any) outranks the built-in 300.
    if args.budget is not None:
        BUDGET = args.budget
    else:
        env_budget = os_env_budget()
        saved = load_saved_budget() if not env_budget else None
        BUDGET = float(env_budget) if env_budget else (saved if saved is not None else 300.0)
    _CCUSAGE_PATH_OVERRIDE = args.ccusage_path
    if args.no_update_check:
        UPDATE_CHECKS = False
    print(f"using ccusage → {' '.join(resolve_ccusage())}", flush=True)

    def warm():
        # Fire concurrently and let _run_gate bound how many actually run at once;
        # serializing here would make a cold start pay for all the scans
        # back-to-back for no benefit.
        #
        # Only reports the browser asks for on load are pre-warmed: the default
        # view (today), the always-visible panels (budget=month, 30-day trend,
        # skills) and the sessions list, which the first tick also requests. Pre-warming
        # sessions matters: otherwise it queues behind the other three cold scans,
        # and a queued run can finish too late to serve the next tick.
        # week/range are omitted on purpose — the UI only fetches them when the
        # user switches to that tab, so warming them would be a wasted
        # full-history scan at every boot.
        jobs = [
            lambda: run_ccusage(["daily", "--last", "1", "--json", "--offline"], TTL["/api/today"]),
            lambda: run_ccusage(["monthly", "--last", "1", "--json", "--offline"], TTL["/api/month"]),
            lambda: trend(30),
            lambda: sessions(period="today"),
            lambda: skills(30),   # local disk scan, no ccusage run
        ]
        threads = [threading.Thread(target=job) for job in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    # warm the caches in the background so the server is reachable immediately;
    # a page load arriving mid-warm-up joins the matching in-flight run (see
    # single-flight in run_ccusage) instead of starting a duplicate scan.
    if not args.no_warm:
        print("warming ccusage caches in background…", flush=True)
        threading.Thread(target=warm, daemon=True).start()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"ccusage-ui → {url}  (monthly budget ${BUDGET:g}, Ctrl+C to stop)", flush=True)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye", flush=True)


def os_env_budget() -> str:
    import os

    return os.environ.get("CCUSAGE_BUDGET", "")


if __name__ == "__main__":
    main()