# ADR-005: Platform-Specific Clip, Search, and Full-Video Download Boundaries

## Status
Accepted. YouTube support and the Twitch Edge Functions are no longer used by the app since ADR-009.

## Date
2026-12-05

## Context
Each supported platform has distinct technical, terms-of-service, and legal constraints:
- Kick's developer agreement (section 10.1) forbids using its website endpoints if registered under its API terms, and its official API lacks channel search/VOD listing.
- YouTube enforces rate-limit/bot challenges and legal rulings treat full-video downloading differently from stream clipping; Kick restricts full-broadcast downloads to channel owners.
- Twitch API secrets (`TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET`) cannot ship inside a desktop binary, and Supabase user JWTs are ECC-signed (incompatible with Supabase's legacy gateway JWT toggle).

## Decision
1. **Discovery (`discover.py`):** Search YouTube via `yt-dlp` (paced by `ytguard.py` at 3 req/s across processes, pausing 30 min / 2 h / 6 h on bot checks), Kick via public `kick.com` website endpoints over IPv4 (`bot.net_opts`), Twitch via Edge Function `twitch-search`, and TikTok/X by direct video URL only.
2. **Full-video Save helper (`savevideo.py`):** Allow TikTok, X, and Twitch finished videos only (one-time user responsibility prompt); explicitly refuse YouTube, Kick, and livestreams.
3. **Twitch Edge Functions (`supabase/functions/twitch-clips`, `twitch-search`):** Keep Verify JWT **OFF** at the gateway and enforce `authorize()` in function code (`/auth/v1/user` + `my_access()` standing check), failing closed on suspended, pending, or unauthenticated callers.
4. **Support Email Worker (`workers/support-email/worker.js`):** Enforce `resolveSender()` using the SMTP envelope sender (`message.from`) so spoofed MIME `From:` headers cannot impersonate users in the support inbox.

## Alternatives Considered
- **Ship Twitch client credentials in desktop app or enable gateway legacy JWT:** Rejected — leaks API secrets or rejects ECC user JWTs.
- **Allow YouTube/Kick full-video downloads or register Kick developer app:** Rejected for legal/ToS compliance risk.

## Consequences
- Twitch secrets never touch client machines, and suspended/unapproved accounts are blocked at the Edge Function perimeter.
- `workers/support-email/worker.js` and `supabase/functions/*` require manual deployment via Cloudflare/Supabase dashboards after edits.
