# WTJ Instagram collections

This repository maintains two saved Instagram collections on the configured
Instagram account. It has its own GitHub Actions workflow and no Spotify code or
credentials. It does not modify the YouTubers collection.

| Collection | Sources |
| --- | --- |
| WTJ and Fam 💙 (`3648173652018010`) | `aliazaita`, `yoniekoto`, `yonisarchives`, `whatsthejuicepod`, `irisradoizaita`, `brendatienluu`, `thecarolinalifestyle` |
| WTJ 🧃💙 (`1978231660259865`) | The same six sources **without** `thecarolinalifestyle` |

The job scans available posts and Reels, deduplicates posts within each
collection, and plans the oldest missing posts first. Instagram displays newly
saved items at the top, so this produces newest-to-oldest order. A post shown
on both Carolina's profile and a permitted WTJ profile is included in WTJ
because it is also present on an allowed source. Stories are not included.

The job does not unsave anything. If existing saves are out of order, or an
older missing post cannot be added without placing it above newer saves, the
job stops and reports the conflict; it never clears either collection. Both
collection heads are checked before writes and after each addition, with a
small retry for delayed updates, and both full collections are checked after
the batch. A saved post may still have succeeded if the verification fails;
inspect both collections before retrying. Instagram may omit unavailable
posts, so even a completed scan cannot prove inaccessible content was
included. Before a live batch, a persistent mismatch between a collection's
reported count and its visible items stops the run for review. All source
pages are scanned again before each batch: a partially
filled collection is not evidence that the historical backfill is complete.

The default mode preserves complete chronological ordering. The optional
`--skip-older` leaves some posts unsaved, `--allow-older` can put old posts
above newer ones, and `--relax-order` accepts an already unordered collection.
None of these options is used in the scheduled workflow.

## GitHub Actions setup

In **Settings → Secrets and variables → Actions**, configure repository
secrets `IG_USERNAME` (the account name) and `IG_PASSWORD`, or `IG_USERNAME`
and `IG_SESSION` (JSON settings saved by a successful `instagrapi` login, or a
session ID). A configured session is checked without a fresh password login;
if verification fails, the job stops instead of automatically trying the
password. Never put a
password, session, or cookie in chat, source code, logs, or an artifact.
Secrets from other repositories cannot be read or copied by GitHub Actions.

The Instagram client is unofficial. Password login from GitHub can be rejected
or require account verification, even when a password is correct. In that
case, an `IG_SESSION` created on a trusted device may help; a session can also
expire. A challenge or error stops the job rather than retrying indefinitely.

1. Open **Actions → WTJ Instagram collections → Run workflow** and leave
   **apply** unchecked. Check that all seven sources and both target
   collections were read and that the pending counts look reasonable.
2. Run it with **apply** checked and limit `1`, then inspect Instagram. Test a
   post in each collection, including a post shared by both, and confirm both
   remain saved in the desired order.
3. Once the preview and live checks pass, add repository Actions variable
   `WTJ_INSTAGRAM_ENABLED` with value `true`. This enables scheduled live
   runs at approximately 9:11 a.m. and 9:11 p.m. Calgary time daily (exactly 6
   hours after `youtubers-auto-saver` at 3:11 a.m. / 3:11 p.m.).
   Historical creator and collection catalogs are persisted in GitHub Actions
   cache (`.cache/ig_sync_cache.json`) with endpoint-aware pacing and periodic
   breathers so the initial catalog build completes cleanly without hitting
   Instagram HTTP 429 limits (and if Instagram ever throttles a request, scan
   progress is checkpointed and an automatic 6-hour cooldown is set), then
   refreshing in 1 page per source on steady-state runs.
   Each scheduled run adds at most 60 posts total across both collections
   (120/day across the two scheduled runs). Historical
   catch-up may take many runs. Set the variable to `false` to pause scheduled
   writes; manually dispatched runs remain available.

Scheduling depends on GitHub, and account-level Actions capacity is shared
between repositories. A separate repository keeps code and credentials
independent; it cannot eliminate all service-level delays or Instagram limits.

## Local tests

```text
python -m unittest discover -s tests -v
```

Offline tests verify the source lists, exclusions, pagination, ordering,
deduplication, resume behavior, safe session handling, and safety checks.
They do not prove a live Instagram login or save succeeds.
