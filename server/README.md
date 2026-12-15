# opcode-limits-sync (Vercel + Upstash Redis)

Tiny sync backend for OpenCode Limits Meter. Plain Node.js Vercel Functions,
no npm dependencies.

- `GET /api/health` — public `{ "ok": true }` probe.
- `GET /api/sync` — returns `{ devices: { <device_id>: <payload> } }` (Bearer `SYNC_TOKEN`).
- `POST /api/sync` — body `{ "device": "...", "name": "...", "day_start_hour": 5, "days": { "YYYY-MM-DD": 1.46 } }`.
  Upserts only this device's field in one Redis hash and returns all devices.
  The server keeps at most the 10 latest calendar days per device; today's
  value is overwritten in place by each round.

Environment variables:

- `SYNC_TOKEN` — shared bearer token.
- `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` or `KV_REST_API_URL` / `KV_REST_API_TOKEN`
  (set automatically by `vercel install upstash/upstash-kv`).

Deploy from this directory:

```bash
vercel link --yes --project daylight-opencode-limits-sync --scope daylight16
vercel env add SYNC_TOKEN production --value '<token>' --yes
vercel install upstash/upstash-kv --name opencode-limits-kv   # first accept Marketplace terms in browser
vercel deploy --prod --yes
```

Storage usage: one Redis hash `oc-limits:devices`, two devices × ~1 KB.
Each device syncs at most once per 10 minutes (`sync_interval_sec`, minimum 600),
which is ~35k Upstash commands/month for two devices (free tier: 500k).
