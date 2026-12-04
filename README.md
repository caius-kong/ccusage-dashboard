<div align="center">

# ccusage-dashboard

**A tiny local dashboard for [ccusage](https://github.com/ccusage/ccusage) — what you spent, and what your agents actually load.**

> ⚠️ **This is not a re-implementation.** Every number you see comes straight from
> `ccusage ... --json`. No own pricing tables, no re-parsing of session logs for costs —
> the dashboard is a thin view over ccusage's own accurate cost engine. If `ccusage`
> says it, this dashboard shows it.
>
> The only exception is **local session-file reads for display labels and skill
> counts**: ccusage's session report carries no workdir, branch or title — its whole
> payload is `period / agent / tokens / cost / modelsUsed / modelBreakdowns /
> metadata` — so the dashboard reads each agent's own local session file (pi, claude,
> codex) to label a row: its workdir, its checked-out branch, and a one-line preview
> of its first prompt. The same stores are read for the **Skills** panel, because
> ccusage reports no skill data at all. Both are purely display — every cost/token
> number still comes 100% from ccusage.

</div>

---

## What is this?

[ccusage](https://github.com/ccusage/ccusage) is a powerful CLI that analyzes coding-agent
token usage & cost from local data — accurate, but terminal-only and hard to *watch*.

**ccusage-dashboard puts a live web UI on top of it**: today / this week / this month /
custom-range cost grouped by model, a 30-day cost trend, a monthly budget alert
(double-click the budget pill to change the cap), and a **Skills** panel showing which
agent skills were called over the last 30 days — including the ones that were never called
at all, which is the pruning list.
It auto-refreshes while you work, so you can *see* spend happen instead of running reports.

Only the view you're looking at is polled: **Today** (the default) refreshes every 60s;
**Week / Month / Custom Range** refresh every 10 minutes. Leaving the dashboard on Today
never re-scans the longer periods in the background. The **Skills** panel is the one report
ccusage cannot answer, so it is computed from the local session stores and cached for an
hour server-side — a scan costs ~2s of CPU and reads the window's session logs, which is why
it is not polled every minute and never recomputed per page load.

Because it shells out to `ccusage` for every cost and token number, **cost estimates are always identical
to what ccusage itself reports** — the source you already trust.

## One-command install & start

```bash
npx @caius_kong/ccusage-dashboard
```

That's it. npx downloads the package, uses the `ccusage` already on your machine
(or fetches the latest via `npx`), starts a local server on `http://127.0.0.1:8799`,
and prints the dashboard URL for you to open.

> Requirements: **Node.js** (for the launcher) and **Python 3.8+** (for the server).
> On macOS: `brew install python3`. No other installs, no build step, no config.

### CLI options

```bash
npx @caius_kong/ccusage-dashboard --port 9000     # change port
npx @caius_kong/ccusage-dashboard --budget 500    # monthly budget cap (default $300; also editable in the page)
npx @caius_kong/ccusage-dashboard --no-warm       # skip background warm-up
npx @caius_kong/ccusage-dashboard --foreground   # run attached to this terminal (Ctrl+C stops it)
npx @caius_kong/ccusage-dashboard --stop          # stop the background instance
npx @caius_kong/ccusage-dashboard --no-update-check  # disable the npm update hint entirely
```

Once started, the launcher prints the dashboard URL — open it in your browser
(no browser is auto-launched).

By default the dashboard runs **in the background**: after printing its URL the
launcher exits and the server keeps running, so you can close the terminal. Use
`--stop` to shut it down; running it again reuses the already-running instance.
`--foreground` keeps it attached to the terminal instead (Ctrl+C to stop).

## What it shows

| | |
|---|---|
| **Today / This Week / This Month / Custom Range** | totals + tokens + cache breakdown + **cache hit rate** |
| **By model** | per-model cost, % of total, in/out/cache-read/cache-write tokens |
| **30-day trend** | daily cost bar chart (hover for values, weekends marked) |
| **Sessions** | per-session rows sorted by cost, in three lines: **the label** (`git branch ?? workdir name ?? time`), the fixed fields (local time, session id, agent, driving model, tokens/cache), and — when the session file has one — a grey one-line preview of its first prompt. Shares the top time-filter tabs (today/week/month/custom) |
| **Budget alert** | monthly cap (default $300) — green <80%, yellow <100%, red ≥100%. Double-click the pill (or the cap in the bar) to edit it; set 0 to turn the alert off |
| **Skills** | skill call statistics for the last 30 days, one row per installed skill: **which harness called it** (pi / claude / codex, with per-harness counts), **how many calls in total**, and **when it was last called**. Skills that were never called are listed too, as `0 calls` — that is the pruning list. The header pill counts the rows, and the line under the title states the window (last 30 days), that the numbers are call counts, how many session files they came from, and the scan cadence; the footer hint states the view's and the skills cadence. One flat list, filtered by a tab per harness (`pi`, `codex`, `claude code` — ranked by that harness's own count, dimmed when it has no calls in the window) or by `never called` for the pruning tail. `disable-model-invocation: true` skills are marked `model-off` (they never enter the system prompt and can only be run by hand); hover a row for its file path and its system-prompt metadata cost (`name` + `description` chars). Only installed skills get a row: the inventory covers `~/.pi/agent/skills`, `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, package-bundled skills (`npm`/`git` plugins), and the `.pi/skills` + `.agents/skills` of every repo the session logs mention, honouring each root's `.ignore`/`.gitignore`. A name that appears in the logs but is not installed — an eval snapshot copied under `/tmp` or into a `*-workspace/` tree, a repo outside those roots, or prose quoting the injection format — is not reported, and neither is a working directory under `/tmp`, `/var/folders` or `*/evals/*`. A **call** is one time the skill's instructions entered the context: a harness-injected skill block, or the model reading its `SKILL.md` — records seconds apart in the same turn count once (invocations under two minutes apart collapse), and codex loads done through shell `cat` are not visible. Read from the agents' local session files — ccusage reports no skill data. Refreshed hourly, not with the view tick |

A cap edited in the page is saved to `$XDG_CONFIG_HOME/ccusage-dashboard/config.json`
(or `~/.config/ccusage-dashboard/config.json`) and restored on the next launch.
`--budget` / `CCUSAGE_BUDGET` still win for the run they are passed to.

All costs in USD. **Cache hit rate** is the standard input-side metric:
`cacheReadTokens / (cacheReadTokens + non-cached inputTokens)`. Auto-refresh every 60s on the
default Today view (10 min for the other views; budget + trend 10 min; skills hourly).

## Update check (opt-out, purely manual)

This dashboard is otherwise fully offline. The only way it touches the network
is when **you click the "⇪ check update" button** in the header: the server then
makes one quick request to the npm registry and pops up the result — up to date,
update available (with the exact `npx @caius_kong/ccusage-dashboard@latest`
command to run yourself in a terminal), or unreachable. Nothing is checked
automatically, ever. Disable even this with `--no-update-check` or
`CCUSAGE_NO_UPDATE_CHECK=1`.

## How it works

```
Browser (index.html)
   │  fetch /api/...  (polls only the ACTIVE view: today 60s, week/month/range 10min)
   ▼
server.py  (Python stdlib, zero deps)
   │  spawns:  ccusage daily/monthly/weekly/session ... --json --offline
   ▼
ccusage   (your installed version — the real cost engine)
```

- `lib/server.py` — Python stdlib HTTP server. Resolves ccusage the same way you run
  it (PATH → `npx ccusage`), so it always uses the system's version. Warms the reports the
  first page load needs, then serves cached JSON: same-key requests coalesce onto one run
  (single-flight), and a small semaphore keeps different keys from stacking full-history
  scans on top of each other.
- `lib/index.html` — single-file dashboard. No build step, no CDN.
- `bin/ccusage-ui.js` — Node launcher (finds python3, starts server, prints URL).

## Troubleshooting

### `ccusage exited with status 1: ccusage native binary is not available for <platform>-<arch>`

ccusage (>= 20) ships its real binary as a platform-specific **optional dependency**
(`@ccusage/ccusage-darwin-arm64`, `@ccusage/ccusage-linux-x64`, …). npm treats a failed
optional install as non-fatal: it drops the package from `package-lock.json` and then keeps
the install marked as satisfied, so the breakage is silent at install time and **sticky**
afterwards — re-running `npx ccusage` does not repair it. This is upstream npm/ccusage
behaviour, not something the dashboard can fix for you.

Fix — install ccusage globally; the dashboard prefers a `ccusage` on `PATH` over
`npx`, so it picks the new copy up on the next poll (no restart needed):

```bash
npm i -g ccusage@latest --force
ccusage --version    # must print a version, not the native-binary error
```

If you would rather keep using `npx` with nothing installed globally, drop the poisoned
npx cache instead — every `npx`-run tool will simply re-download once:

```bash
rm -rf ~/.npm/_npx
npx ccusage --version    # reinstalls ccusage with its native package
```

## Local development

Port **8799 is the published copy**: `npx @caius_kong/ccusage-dashboard` installs the package
under `~/.npm/_npx/…` and serves *that* `lib/`, so editing this repo changes nothing on
`http://127.0.0.1:8799` until a new version is released and redeployed. Work on a different
port, which serves the files in this checkout:

```bash
python3 lib/server.py --port 8899   # repo server + repo lib/index.html
node bin/ccusage-ui.js --port 8899  # same, through the launcher
```

The launcher defaults to 8799 too, and it replaces an older server on that port — so always
pass `--port 8899` while developing, or you will quietly put this checkout's files on 8799 and
lose the "published copy" distinction.

Order of proof: run the tests (`python3 -m unittest discover -s tests`), accept the change on
the dev port, then release (Actions → Publish to npm), then redeploy and accept on 8799.

## Releasing a new version

Releases are done entirely from the GitHub Actions tab (no local commands, full audit log):

1. Push your code changes to `main` as usual.
2. Go to **Actions → Publish to npm → Run workflow**.
3. Leave **Version** empty to auto-bump a patch, or type a semver (e.g. `1.2.3`).
4. The workflow bumps `package.json`, tags `v*`, pushes back to `main`, and publishes to npm.

You can also trigger it with the CLI:
```bash
gh workflow run "Publish to npm"   # bumps patch
```

## License

MIT © Caius Kong
