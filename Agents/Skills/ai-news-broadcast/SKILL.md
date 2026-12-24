---
name: ai-news-broadcast
description: Run an audio-first AI news feed with short voice bundles, rare urgent texts, and verified model, software, research and policy coverage.
---

# AI news briefing

Use this skill to scan for AI developments, write a short voice bulletin, or catch someone up without asking them to read a stream of links. The target is one useful listen. The standalone `../ai-news-editor.md` contains the decision rules for each run. This package does not schedule jobs, connect accounts, or send anything by itself.

## Set up the feed

1. Load the worker Markdown in your runner or hand it to an editor as the run brief. Add `reference/sources.csv` as the starting directory. Prefer public sources. Keep any optional source watchlists or sign-in details in a separate private configuration and use them only with permission.
2. Configure the dedicated news destination (for example, a WhatsApp feed), allowed output types, timezone, quiet hours, daytime scan cadence, oldest-pending review window, and deadline for routine audio. Keep the main conversation free of news unless the listener chooses it. Start in draft-only mode unless delivery is explicitly enabled.
3. Set the listener's priorities. Start with Apple Silicon inference, changes to software on a configurable watchlist, new local models and major fine-tunes, frontier lab releases, ML research, and AI, tech and data-center policy in the EU, Portugal and US. Use Reddit hot/top and model hub trending pages for leads, not proof. Small labs and useful open-source projects can earn a brief. A routine version bump or minor fine-tune without a relevant runtime, dataset, or use case usually doesn't.
4. Store timestamps and a private ledger outside this directory. Keep one record per event stage. Suggested fields: `event_key`, `event_at`, `source_url`, `first_eligible_at`, `route`, `state`, `last_checked_at`, `report_id`, `sent_at`, `correction_of`. Use states such as `pending`, `sent`, `unknown`, `dropped`. Keep a checkpoint per source. Use `reference/feedback.toml` as a template, not as proof of sending.

## Set a cadence that does not hoard

Separate the scan clock from the delivery clock. Check enough to detect changes on the source's own terms. On a permitted daytime run, look at fresh pending items first and send a useful short batch when ready. As a starting configuration, aim for two to four stories and review an eligible pending item by around two hours during active hours. This is a review limit, not a promise of a bulletin every two hours. A substantial, verified solo lead can go out earlier; a lone minor item does not have to go out at all. Allow an overnight queue to wait for morning if still useful. If releases are quiet, send nothing. Never hold meaningful ready news for six hours merely to make a bigger roundup.

## Format by channel

- **Voice bulletin:** Lead with the most important change, explain why it matters in practical terms, then use short briefs. Start around 45 to 120 seconds as an editing target, not a quota. Prefer the format "what changed, why it matters, what to watch or what isn't known." If audio is unavailable, hold or prepare a draft; don't default to a string of plain texts.
- **Urgent text:** Use sparingly for a verified high-interest event that matters now. Put the main point and consequence first. Finish with a divider and a short `Sources` section under that update. Use clean canonical links, not trackers, and don't scatter inline links through narration.
- **Catch-up:** Offer one coherent link-free script or voice note. Reconcile the requested catch-up window with delivered coverage so the recap is intentional, not accidental repetition. Keep dates and technical details that matter; skip the source syntax when writing for the ear.

## Take feedback without overfitting

A microphone means move that kind of story to audio; a cross means drop irrelevant items and generic changelog links; a thumbs-up is positive feedback on that item, not permission to text all similar stories; a speaking head means keep it to a minor mention. If a reaction is ambiguous, keep it item-specific. Apply clear new preferences over older defaults and keep examples anonymous. Don't use an emoji as consent to send, share, or change settings.

## Before using or sharing

Try a dry run with three cases: an old release resurfacing, a fresh weights drop with unverified local fit, and a routine feature update. Expect `skip` for the first, a factual audio lead or brief with a fit caveat for the second, and `audio_brief` or `skip` for the third. Verify the duplicate check and pretend one delivery failed: nothing should be marked sent. Review TTS playback before enabling voice delivery. Publish only the template and public example records, not runtime logs, transcripts, recipients, private links, credentials, or machine and account metadata.
