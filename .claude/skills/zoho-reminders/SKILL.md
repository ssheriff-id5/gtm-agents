---
name: zoho-reminders
description: Stevey's Tue + Fri routine. DMs each deal owner the Zoho deals with gaps (close date passed, no ACV, no Ironclad ID), writes the fixes they reply with back to Zoho, and DMs Honza a roll-up. Use for scheduled or ad-hoc Zoho reminder runs.
---

# Zoho reminders (Stevey, Tue + Fri)

**Audience:** deal owners (one DM each) and Honza (roll-up DM). The run is also logged in the Work Log and posted in `#revops-ai-team`.
**Replaces:** the weekly Zoho check that was reviewed by hand.

## Run it
```bash
python -m lib.cli zoho-reminders --employee stevey            # needs ZOHO_* creds
python -m lib.cli zoho-reminders --sample --today 2026-11-24  # dry-run on sample deals, no creds needed
```
The whole job contract happens inside this one command: read Zoho → apply replies → DM owners → roll-up to Honza → `finish-run`. It's deterministic code, not prompt judgement, because it writes to the CRM. If you run it by hand, don't call `finish-run` again afterwards. If it exits non-zero, print its errors as your final output.

## What counts as a gap (`config/zoho.yaml` → `reminders.checks`)
| Gap | Applies to | Rule |
|---|---|---|
| Close date passed | Open deals | `Closing_Date` before today, or empty. Past 90 days, the DM asks "still live, or lost?" |
| No ACV | Open deals and Closed Won in the last 90 days | `ACV_USD` empty or 0. Free partner types are exempt |
| No Ironclad ID | Agreement Finalized, and Closed Won in the last 90 days | `Ironclad_Contract_ID` empty. If an Ironclad link shows an ID, the DM shows it for the owner to confirm. It is never copied over automatically |

Deals whose owner is inactive in Zoho aren't DM'd. They're listed in Honza's roll-up as needing a new owner.

## The owner DM
One message per owner, highest ACV first, capped at 20 lines and numbered. The number → deal ID map is stored in the Slack message's metadata, so the next run knows what "3" meant without any other state.

## Replies → Zoho
On the next run, Stevey reads each owner's replies to their last reminder, in the thread or straight in the DM:
- `3 close 2026-12-15` or `3 close 15 Dec` → `Closing_Date`
- `5 acv 48000` / `48k` / `$1.2m` → `ACV_USD`
- `7 ironclad IC-301` → `Ironclad_Contract_ID`

**Safety rules (in code):**
- Write-back is off until `reminders.writeback.enabled: true`. While it's off, parsed replies are listed for Honza and left unprocessed, so they get applied once it's switched on.
- Only the owner's own replies in their own DM count, and only for deals they still own in Zoho (re-checked before every write).
- Values are never guessed. Numeric dates like 03/04 (US vs EU), past dates, odd amounts and malformed IDs are rejected. The owner gets the format back in the thread, and the reply is listed for Honza.
- Every write adds a Zoho note: old → new value, who provided it, the date, and "written by Stevey". That is the sourcing-integrity marker for human-provided values.
- Processed replies get a ✅ (or ⚠️) reaction from the bot and are never re-applied.

## Result
`Success` when every owner with gaps was DM'd and nothing errored. `Partial` when an owner couldn't be found in Slack or any step errored. `Failed` when Zoho couldn't be read (no reminders go out). Owner reminders are the deliverable, so no Notion Input Requests are created per deal.
