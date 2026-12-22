# ACE Studio — Support collector

This Cloudflare Worker accepts the **redacted, previewable** support payload produced by ACE Studio and forwards it to Telegram. The distributed app carries no shared bearer secret.

## Secrets

Set only server-side Telegram credentials:

```bash
wrangler secret put TG_TOKEN
wrangler secret put TG_CHAT
```

Then deploy:

```bash
cd support-worker
wrangler deploy
```

The Worker performs a small best-effort per-IP/per-isolate rate limit and payload-size validation. For public production use, add a Cloudflare account-level rate-limit/WAF rule as the authoritative abuse-control layer.

ACE Studio's `/api/support/preview` endpoint shows the exact redacted payload before submission. Logs are included only when the user opts in.
