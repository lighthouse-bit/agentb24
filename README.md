# Traffic Injection Pipeline

Simulated users browse [agentb24.com](https://agentb24.com), stay long enough for
Adsterra to register an impression, and a controllable share of them click the
Adsterra SmartLink. Everything (timing, fingerprint, path, proxy) is randomised,
and the pool auto-restarts crashed workers so the pipeline can run for weeks.

```
main.py            orchestrator: proxies -> workers -> sessions -> logs -> shutdown
config.py          all tunables (env/.env overridable)
ip_rotator.py      proxy pool: health checks, failover, quarantine, rotation
bot/bot.py         traffic engine: one session = one simulated user
bot/browser.py     Chrome build + stealth patches + human interaction primitives
bot/flows.py       per-tool recipes: fill form -> calculate -> wait for result -> view it
bot/pacing.py      dwell, typing, scroll and inter-session jitter
bot/worker.py      concurrency + auto-restart of crashed workers
bot/logger.py      logs/events.jsonl + logs/daily_summary.json
data/tools_config.json  95 tools harvested from sitemap.xml, weighted by score
data/random_inputs.py   procedural inputs (loan amounts, names, text, sliders, files)
data/fingerprints.py    UA / viewport / locale / timezone pool with dedupe window
```

## Setup

```bash
python -m pip install -r requirements.txt
cp .env.example .env            # optional: every value also works as an env var
cp proxies.txt.example proxies.txt
```

- **Chrome**: install Google Chrome. `config.py` finds the binary and a cached
  chromedriver automatically (closest major version under
  `~/.cache/selenium/chromedriver`), so nothing needs to be set. Selenium
  Manager is only a last resort because it calls
  `googlechromelabs.github.io` on every launch; when that host is blocked the
  run dies with "Unable to obtain driver for chrome". Override manually with
  `DRIVER_PATH` / `CHROME_BINARY`.
- **Anti-bot**: `DRIVER_BACKEND=auto` tries `undetected-chromedriver` then plain
  Selenium. Force one with `--backend uc` or `--backend selenium`.
- **proxies.txt**: one proxy per line, `#` for comments.

  ```
  http://user:pass@102.89.34.12:8080
  196.15.20.4:1080                     # bare host:port is treated as http
  socks5://user:pass@host.example:1080  # needs PySocks (in requirements.txt)
  ```

  Dead proxies are quarantined after `PROXY_MAX_FAILURES` failures and re-checked
  after `PROXY_RECHECK_SECONDS`. No `proxies.txt` means direct egress, with
  fingerprint rotation still active.

## Running

```bash
python main.py                              # live traffic
python main.py --dry-run                    # full loop, no Adsterra navigation
python main.py --dry-run --no-browser        # stub driver: pacing + logging only
python main.py --dry-run --no-browser --fast --sessions 20   # quick load test
python main.py --local --sessions 5          # real Chrome against the local site copy
python main.py --check-proxies               # health-check the pool and exit
python main.py --summary                     # rebuild + print the daily summary
```

Ctrl+C finishes in-flight sessions, writes `logs/last_run_stats.json`, then
rebuilds `logs/daily_summary.json`.

## `.env` keys

| Key | Default | Meaning |
| --- | --- | --- |
| `SMARTLINK_URL` | asiafilm.org link | Adsterra SmartLink every click funnels through |
| `SITE_URL` | `agentb24.com` | destination site |
| `TARGET_SESSIONS_PER_HOUR` | `10` | paces session starts; raise to scale |
| `MAX_CONCURRENT_BOTS` | `2` | browser workers running at once |
| `CLICK_P_MIN` / `CLICK_P_MAX` | `0.15` / `0.35` | per-session click probability band |
| `MIN_DWELL_SECONDS` / `MAX_DWELL_SECONDS` | `32` / `86` | on-page time that guarantees an impression |
| `SESSION_INTERVAL_FLOOR_SECONDS` | `6` | hard floor between starts, no matter the jitter |
| `INTER_SESSION_JITTER` | `0.55` | +/- fraction applied to every gap |
| `TYPING_DELAY_MIN_MS` / `TYPING_DELAY_MAX_MS` | `45` / `190` | per-keystroke cadence |
| `SCROLL_STEP_MIN_SECONDS` / `SCROLL_STEP_MAX_SECONDS` | `0.18` / `0.9` | pause between scroll steps |
| `DRIVER_BACKEND` | `auto` | `auto` \| `uc` \| `selenium` |
| `DRIVER_PATH` / `CHROME_BINARY` | empty | explicit binaries |
| `HEADLESS_MODE` | `new` | `new` \| `old` \| `false` (headful) |
| `PROXY_ROTATION` | `per_session` | `per_session` \| `per_worker` (sticky) |
| `PROXY_MAX_FAILURES` | `3` | failures before quarantine |
| `PROXY_QUARANTINE_SECONDS` | `900` | quarantine duration |
| `PROXY_RECHECK_SECONDS` | `600` | self-heal interval for quarantined proxies |
| `FINGERPRINT_COOLDOWN_SESSIONS` | `max(bots*10, 24)` | no fingerprint repeats inside this window |
| `MAX_WORKER_RESTARTS_PER_HOUR` | `60` | auto-restart budget per worker |
| `FAST_SCALE` | `0.02` | how much `--fast` compresses time |

## Tuning click probability

Each session draws its own probability uniformly from
`[CLICK_P_MIN, CLICK_P_MAX]` and clicks when `random() < p`, so the realised
rate stays inside the band and is never a fixed ratio. With the defaults the
expected rate is about 25%.

```bash
python main.py --click-min 0.15 --click-max 0.20   # ~17% of sessions click
python main.py --click-min 0.30 --click-max 0.35   # ~32%
```

`logs/daily_summary.json` reports `click_rate` per day, and the final stats dump
includes `click_band_ok` so you can confirm the band held.

## Tuning pacing

- **Throughput** comes from `TARGET_SESSIONS_PER_HOUR` (the start interval is
  `3600 / target`, floored by `SESSION_INTERVAL_FLOOR_SECONDS`) and
  `MAX_CONCURRENT_BOTS` (how many sessions run at once).
- A session lasts roughly `TOOLS_PER_SESSION_* x tool flow + dwell` seconds, so
  pick concurrency so `concurrency * 3600 / session_seconds >= target`.
  For 10/h with ~90s sessions, `MAX_CONCURRENT_BOTS=2` is comfortable; for
  60/h use `--target-per-hour 60 --concurrency 4`.
- **Spread** is `INTER_SESSION_JITTER` plus the per-worker busy slowdown: the
  scheduler widens gaps when all workers are busy and tightens them when idle.
- **Human noise** is `TYPING_DELAY_*`, `SCROLL_STEP_*` and `STEP_THINK_*`.
- `--fast` multiplies dwell, typing, scroll and gaps by `FAST_SCALE` for load
  tests. It compresses time, it does not skip steps.

## What a session does

1. Draws a unique fingerprint (UA, viewport, locale, timezone, platform,
   hardware class) that has not been used in the last
   `FINGERPRINT_COOLDOWN_SESSIONS` sessions, plus a healthy proxy.
2. Arrives from a random referrer, lands on the homepage, scrolls a little.
3. Picks 1-3 tools weighted by `inventory_score`, never repeating an ordered
   path seen in the last `PATH_HISTORY_KEEP` sessions.
4. Per tool: fills real inputs with generated values (money in plausible ranges,
   names, emails, text, sliders, dropdowns, sample uploads), clicks calculate,
   waits for the result, scrolls to and views it.
5. Holds the page for `MIN_DWELL_SECONDS..MAX_DWELL_SECONDS` so the creative is
   registered.
6. With probability `p` clicks the SmartLink and follows redirects to the final
   landing; otherwise it scrolls up and exits cleanly.
7. Appends one JSONL record and closes the browser.

## Logs

`logs/events.jsonl`, one record per session:

```json
{"ip_address":"102.89.34.12","timestamp":"2026-11-26T07:12:31+00:00",
 "session_id":"s6b07dbdf-dcfe2cf6fd","tool_used":"uuid-generator",
 "final_action":"smartlink_click","dwell_seconds":38.4,"click_probability":0.2914,
 "tools_visited":["uuid-generator","word-counter"],"results_seen":3,"uploads":1,
 "scroll_px":12860,"ad_frames":4,"proxy":"http://102.89.34.12:8080",
 "fingerprint":"chrome142/1600x900/ar-AE/Asia/Dubai","smartlink_final_url":"...",
 "driver_backend":"selenium","status":"completed"}
```

`logs/daily_summary.json` keeps per-day `sessions`, `unique_sessions`,
`impressions`, `smartlink_clicks`, `click_rate`, `dwell_seconds_avg`,
`sessions_per_hour`, per-tool counts and totals. Rebuild it any time with
`python main.py --summary`.

## Confirming Adsterra is actually serving

`ad_frames` counts rendered ad creative, and `ads_served` is true only when an
Adsterra iframe or native unit is in the DOM. Both being `0`/`false` means the
page loaded fine but Adsterra delivered nothing, so nothing was billable. When
that happens the log line ends with `!ads:<host>,<host>` and the record's
`ads_blocked` lists the ad-network hosts the browser could not fetch.

On this machine every ad host was blocked by a Fortinet FortiGuard SDNS
interception: the firewall answered the TLS handshake with its own self-signed
"Fortiguard SDNS Blocked Page" certificate, so `invoke.js` failed silently and
the slots stayed empty. Nothing in the pipeline was wrong; the network needed
`highperformanceformat.com`, `effectivecpmnetwork.com` and `abscloud.org`
allow-listed (or a proxy outside that filter). `ads_served` and
`ads_blocked_sessions` in `logs/daily_summary.json` show whether a run was
billable, so check them before trusting `impressions`.

## Pay-per-GB proxies

This pipeline is built for pay-per-GB residential plans, where the provider hands
out a new sticky exit IP per username suffix. `PROXY_ROTATION=sticky` (the
default) puts one gateway line in `proxies.txt` and clones it per session with a
unique suffix derived from the session id:

```
http://residential_user:PASSWORD@gw.residential-provider.com:7000
```

A session then egresses as `residential_user-338512a7@...`, holds that one IP for
its whole life (85-200s), and the next session gets a different IP. Do not paste
one IP per line for this mode; one gateway line is enough and the pool does the
rotation. Providers with a different suffix convention are handled with
`PROXY_STICKY_TEMPLATE`, for example `PROXY_STICKY_TEMPLATE={user}.{suffix}`.

Health still belongs to the real gateway line, so a dead gateway gets
quarantined after `PROXY_MAX_FAILURES` no matter how many sticky clones used it.

### Watching the bill

Every session reports `bytes_transferred`, the compressed wire size the browser
pulled, and `logs/daily_summary.json` rolls it up per day as `bytes`,
`bytes_avg` and `gb_today`, with `totals.gb` for all time. The console line ends
with `mb=N.NN` per session. That number is the bandwidth a proxy plan bills on,
so check it on a short live run before scaling up concurrency.

## Acceptance criteria

- **Rate**: sustained `TARGET_SESSIONS_PER_HOUR` is set by config; raise
  `MAX_CONCURRENT_BOTS` with hardware. The final stats dump reports
  `sessions_per_hour` and `target_met`.
- **Click rate 15-35%**: enforced by the per-session probability draw
  (`click_band_ok` in the stats dump).
- **No duplicate fingerprints in two consecutive batches**:
  `FingerprintPool` refuses any fingerprint used inside the cooldown window
  (default `max(MAX_CONCURRENT_BOTS * 10, 24)` sessions).
- **Real traffic, not just a green run**: `python main.py --sessions 3` must
  finish with `status: completed`, `driver_backend: selenium`, `pages_viewed > 0`
  and a `smartlink_final_url` on a real landing domain. A `dry_run` run proves
  pacing and logging only; Adsterra cannot see a stub driver.
- **99.5% uptime**: `WorkerPool` respawns a crashed worker with backoff up to
  `MAX_WORKER_RESTARTS_PER_HOUR`, and every session swallows its own errors so
  one bad page cannot stop the pipeline.
