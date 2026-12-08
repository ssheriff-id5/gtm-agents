---
name: pipeline-review-actions
description: Turn the weekly Sales and Client Growth pipeline review calls (Fathom) plus the Zoho pipeline reports into an action tracker (.xlsx) and one Slack post per meeting in #just-the-revenue-team, posted by revenue_bot after Satiesh approves. Owned by Rick. Use when asked to "do the sales / client growth meeting", "run yesterday's calls", "check today's recordings", or similar.
---

# Pipeline Review Actions (weekly)

**Owner:** Rick · **Poster:** `revenue_bot` · **Cadence:** Mondays, after both calls (on demand until scheduled)
**Audience:** #just-the-revenue-team (`C0CCXQBJHFW`): Jon, Molly, the sellers and client growth.

Follow the `job-contract` skill around this: `whoami` first, `finish-run` last (task name `Pipeline Review Actions`), including on failure.

## Inputs

| Input | Where it comes from |
|---|---|
| Sales call | Fathom: **"Sales: Weekly Pipeline Review"**, recorded by Satiesh |
| Client Growth call | Fathom: **"Client Growth: Weekly Pipeline Review"**, recorded by Satiesh |
| Sales report | Zoho export `PipelineReport_ThisQuarter_By_Seller__Status*.xlsx` (Satiesh uploads it) |
| Client Growth reports | Zoho exports for renewals (`Renewals - 2026 and 2027` / `Outstanding_Renewals*`) and upsells (`Outstanding_Upsells*`) |
| Last week's post | #just-the-revenue-team, for "done since last week" and carried-over CRM fixes |

If no report was supplied, draft from the call only: leave out the CRM fixes section and the tracker's report tabs, and say so to Satiesh. If you use an older report, **say which week it's from** in the post and the tracker's Key tab, and don't claim a CRM fix is done or outstanding unless the report you used shows it.

If the recording isn't in Fathom yet (it can take a few minutes after the call), say so and stop. Never summarise a meeting you haven't read the transcript of.

## Steps

1. **Find the meetings.** `list_meetings` with `created_after` (and `created_before` for a past day). If today's isn't there, look back a day and tell Satiesh which date you used.
2. **Read both full transcripts** (`get_meeting_transcript` with the `url`, so you get timestamps). Read all of it: the useful bits are often in the last five minutes.
3. **Copy each report** into its own new folder in the scratchpad and read it with `python -I` (untrusted file). Match columns by header name, not position: the order changes between exports.
4. **Match what was said to report deals.** Transcription mangles names; known ones: "C-tag" = Seedtag, "NoorTech"/"Nowertech" = KnowerTech, "carry on" = Kairion, "Pubex" = PubX, "values" = Valiuz, "Neary"/"Niri" = NEORY, "Iota"/"IODI" = Eyeota, "Credio"/"Cridio"/"Cradio" = Criteo, "Lodomi"/"LodoMe"/"LotoMe" = Lotame, "Axiom"/"Atsium" = Acxiom, "Strategis" = Strategus, "Densu" = Dentsu, "Yak"/"YOK" = YOC, "CDS" = Collective Data, "Sovereign" = Sovrn, "Tapex" = Tappx. Anything you can't match goes in **not in report**, marked "(as transcribed)".
5. **Write the spec** (JSON, see `lib/pipeline_review.py` docstring) per meeting with, for each deal: call update, action needed, seller tasks, leadership tasks, other owners, a RevOps flag, and the timestamp in seconds.
   - **Leadership:** Sales = Jon. Client Growth = Jon **and Molly**.
   - Patty's deals are covered by **AnnaMaria** on the Client Growth call. Use "AnnaMaria (covering Patty)".
   - **RevOps flag** = what *you* see in the report that nobody said: past close dates, wrong ACV vs what the seller said, stage that doesn't match reality (e.g. Proposal Sent while in redlines), Commit at Prospecting, deals missing from the report, big amount changes vs last week. Never put these in the call columns.
   - Fathom's speaker labels can be wrong: Jon's lines have shown up as Molly or Markus, and whole sections of Colby's and Ian's updates have been labelled Jon. Attribute by what was said when it's obvious, and say so in your note to Satiesh.
   - Something said on one call that matters to the other team (e.g. a client giving notice) goes in a ⚠️ line at the top of the relevant post.
6. **Build the tracker:** `python -m lib.pipeline_review spec.json out.xlsx`. A deal prefix that matches zero or several rows fails the build. Fix the prefix; don't invent the row. Send the file to Satiesh.
7. **Draft one Slack post per meeting** in the format below and show both drafts to Satiesh, with a short list of anything you inferred rather than heard.
8. **Wait for Satiesh's go-ahead.** Apply any edits Satiesh asks for (for example, Satiesh asked not to be thanked in posts). Never post a draft Satiesh hasn't approved.
9. **Post as revenue_bot:** write each approved message to a file, then
   `REVOPS_MODE=live python -m lib.cli post-message --as revenue_bot --file msg.txt`.
   Return the permalink(s).
10. **Finish the run:** `finish-run --employee rick --task "Pipeline Review Actions"` with `Success`, or `Partial` if a report was missing or a recording wasn't available. Put the permalinks in `--details`.

## Post format (Slack mrkdwn)

One message per meeting, under 5,000 characters. Bold is `*text*`, links are `<url|label>`.

```
📋 *Sales Pipeline Review, 30 Nov:* actions below. <https://fathom.video/calls/…|Recording>

*Everyone:* <team-wide asks: survey, dinners, CES…>

*Jon / leadership*                      ← Client Growth: *Leadership (Jon / Molly)*, tag each item (Jon)/(Molly)
• *Deal:* what leadership does, or what they agreed.

*Will*                                  ← one section per seller who spoke; skip people who weren't on the call
• Deal: what they do next. Specific, with dates.

*CRM fixes (from the reports, not raised on the call)*
• Close dates already past: A (5 Nov), B (30 Oct)
• <mismatches, stage hygiene, missing deals>
• ✅ Done since last week: <fixes that landed>
```

Tone: plain, short, specific. Numbers over adjectives. No thanks or praise to named people unless Satiesh asks for it.

## Credentials

- **Fathom:** the session's Fathom connector (read-only).
- **Slack:** `SLACK_BOT_TOKEN`. In claude.ai cloud sessions the token is a **network secret** that the proxy adds to `slack.com` requests, so set `SLACK_BOT_TOKEN=injected-by-proxy` for `lib` and the proxy replaces it. Never print or log the real token.
- **Reports:** uploaded by Satiesh. CRM access is read-only; this task never writes to Zoho.
