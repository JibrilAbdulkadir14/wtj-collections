# WTJ Instagram collections

This private repository maintains two saved Instagram collections belonging to
`jibr.il_`. It has its own GitHub Actions workflow and no Spotify code or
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
job stops and reports the conflict. It checks both collections after every
addition and stops if either collection changes unexpectedly. Instagram may
omit unavailable posts; a completed scan cannot prove inaccessible content was
included. A partial run is followed by a new scan before any later writes.

## GitHub Actions setup

In **Settings → Secrets and variables → Actions**, configure repository
secrets `IG_USERNAME` (the account name) and `IG_PASSWORD`, or `IG_USERNAME`
and `IG_SESSION` (JSON settings saved by a successful `instagrapi` login).
An optional `IG_PASSWORD` is used to renew an expired session. Never put a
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
   runs at approximately 12:17 a.m., 6:17 a.m., 12:17 p.m., and 6:17 p.m.
   Calgary time daily.
   Each run adds at most 20 posts total across both collections. Historical
   catch-up may take many runs. Set the variable to `false` to pause scheduled
   writes; manually dispatched runs remain available.

Scheduling depends on GitHub, and account-level Actions capacity is shared
between repositories. A separate repository keeps code and credentials
independent; it cannot eliminate all service-level delays or Instagram limits.

## Local tests

```text
python -m unittest discover -s tests -v
```

Offline tests verify the source lists, exclusions, ordering, deduplication,
resume behavior, and safety checks. They do not prove a live Instagram login
or save succeeds.
