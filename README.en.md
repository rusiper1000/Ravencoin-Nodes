# Raven Network Nodes

Live site: https://rusiper1000.github.io/Ravencoin-Nodes/ (Korean / English toggle on the page)

A self-measured status page for the Ravencoin network. It does not rely on ravennodes.com or any third-party node list: its own crawler speaks the Ravencoin P2P protocol directly, and a full node run by the operator provides the chain checks. Every figure is published together with its limits.

## What it shows

| Section | What it is | Basis |
|---|---|---|
| Node distribution | Reachable nodes by country, ISP and client version, plus a world map | The project's own P2P crawl (`getaddr` + connect) |
| Network health | How many of those nodes are at the chain tip | Heights reported in the P2P handshake |
| Patch status | Share of observed nodes on v4.8.0 or newer | The user-agent string each node reports about itself |
| Chain integrity | Height, sync, two checkpoint hashes around the August 2026 KAWPOW incident, invalid or forked branches | One operator-run v4.8.0 full node (single vantage point) |
| Mining concentration | Share of the last 1,440 blocks by coinbase payout address | The same full node reading the blocks |
| Trends | Daily node count and per-country changes | The project's own history files |

## Limits, stated plainly

- **Node counts are reachable nodes found by the crawler**, not the true total number of nodes. They move up and down within a day.
- **Patch status uses self-reported user-agent strings**, which operators can change. Individual nodes are never labelled "vulnerable"; only aggregates are shown.
- **Chain integrity is what one full node sees.** It does not vouch for the rest of the network. The two checkpoint hashes (blocks 4,487,775 and 4,487,776) come from the operator's node; on 2026-12-24 the operator compared both by hand with one external explorer (cryptoscope.io) and they matched. That was a manual check against a single explorer.
- **Mining concentration is by payout address**, so it is a lower bound if one operator uses several addresses. A pool's share of blocks is not the same as control of hash power: miners can leave a pool at any time. Pool names are shown only when the operator has verified them.
- When a measurement fails, the page shows "unavailable" together with the last good value. It never shows zero.

## Data for exchanges, miners and developers

All files are public under `docs/data/` and need no key.

- `data/status.json` — about 1.5 KB: node count, patch rate, chain integrity, mining concentration. No node IPs and no payout addresses. `schema_version` is raised whenever a field changes; `limits` lists the caveats; `generated_at` and each section's `as_of` show freshness; `ok: false` means the latest run failed and the last successful values are shown.
- `data/latest.json` — the full result of the latest run, including the per-node list.
- `data/history.json`, `data/node_history.json`, `data/patch_history.json`, `data/mining_history.json` — history.

Example fields in `status.json`:

```jsonc
{"schema_version": 1, "generated_at": "…",
 "nodes":  {"reachable": 85, "countries": 18},
 "patch":  {"observed": 85, "patched": 68, "patched_pct": 80.0},
 "chain":  {"ok": true, "height": 4682421, "synced": true, "checkpoints_match": true},
 "mining": {"ok": true, "window_blocks": 1440, "top1_share_pct": 55.56, "nakamoto_coefficient_by_address": 1}}
```

## How it runs

A GitHub Actions workflow runs `crawler.py` on a self-hosted runner every few hours and commits the JSON files under `docs/data/`. GitHub Pages (and Vercel) serve the static site from `docs/`. The chain and mining checks are optional and use read-only RPC calls to a local full node; no RPC credentials are stored in the repository. Setup details are in the Korean [README.md](README.md) (sections 3, 4 and 10).

## License and credits

- Code: [MIT License](LICENSE), © 2026 타락천사 (rusiper1000).
- Written with the help of an AI assistant (Anthropic Claude).
- Outside the MIT license, under their own terms: the world map (Al MacDonald, Wikimedia Commons, edited by Fritz Lekschas — CC BY-SA 3.0), the Ravencoin logo (community assets), flag-icons, ip-api.com and GoatCounter.
