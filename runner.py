"""Conservative sync for two Instagram collections with rate-limit protection.

Instagram does not expose this operation in its official professional API.
This adapter uses the separately installed, unofficial instagrapi library.
"""

import argparse
import json
import logging
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from engine import Post, SafetyStop, apply_plans, make_plan, verify_collection


COMMON_SOURCES = (
    "aliazaita",
    "yoniekoto",
    "yonisarchives",
    "whatsthejuicepod",
    "irisradoizaita",
    "brendatienluu",
)
SOURCES = COMMON_SOURCES + ("thecarolinalifestyle",)
EXPECTED_ACCOUNT = "jibr.il_"
MAX_PAGES = 500
CUTOFF_BUFFER = timedelta(days=3)


@dataclass(frozen=True)
class CollectionSpec:
    collection_id: str
    name: str
    sources: tuple[str, ...]


COLLECTIONS = {
    "fam": CollectionSpec("3648173652018010", "WTJ and Fam 💙", SOURCES),
    "wtj": CollectionSpec("1978231660259865", "WTJ 🧃💙", COMMON_SOURCES),
}


def redact(message: str) -> str:
    """Strip secrets or session tokens from any log/error output."""
    text = str(message or "")
    for env_key in ("IG_PASSWORD", "IG_SESSION"):
        secret = os.environ.get(env_key, "").strip()
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    return text[:300]


def build_plans(
    source_posts,
    existing,
    *,
    check_existing_order: bool = True,
    order_mode: str = "strict",
):
    """Validate the complete scan and build an independent plan for each target."""
    if set(source_posts) != set(SOURCES) or set(existing) != set(COLLECTIONS):
        raise SafetyStop("The source or collection scan is incomplete; no posts were added.")
    plans = {}
    for key, spec in COLLECTIONS.items():
        source = (post for username in spec.sources for post in source_posts[username])
        plans[key] = make_plan(
            source,
            existing[key],
            check_existing_order=check_existing_order,
            order_mode=order_mode,
        )
    return plans


class InstagramReader:
    def __init__(self, client, extractor=None):
        self.client = client
        self.extractor = extractor
        self._collections_cache: Optional[dict[str, dict]] = None
        self._user_id_cache: dict[str, str] = {}

    def request(self, endpoint, **kwargs):
        time.sleep(random.uniform(2.0, 4.5))
        result = self.client.private_request(endpoint, **kwargs)
        if not isinstance(result, dict) or result.get("status", "ok") != "ok":
            raise SafetyStop(f"Instagram did not return a successful response for {endpoint}.")
        return result

    def pages(self, read_page):
        cursor = ""
        seen = set()
        for _ in range(MAX_PAGES):
            data, next_cursor, more = read_page(cursor)
            if not isinstance(data, list):
                raise SafetyStop("Instagram returned an incomplete page.")
            yield data
            if more is False or not more:
                return
            if not next_cursor:
                return
            if not data or next_cursor in seen:
                raise SafetyStop("Instagram pagination did not make progress.")
            seen.add(next_cursor)
            cursor = str(next_cursor)
        raise SafetyStop("The page limit was reached before the scan completed.")

    @staticmethod
    def is_pinned(raw) -> bool:
        if not isinstance(raw, dict):
            return False
        media = raw.get("media") if isinstance(raw.get("media"), dict) else raw
        if not isinstance(media, dict):
            return False
        return bool(
            media.get("timeline_pinned_user_ids")
            or media.get("clips_tab_pinned_user_ids")
            or media.get("is_pinned")
        )

    def post(self, raw):
        try:
            if self.extractor is not None:
                media = self.extractor(raw.get("media", raw))
                return Post(str(media.pk), media.taken_at)
            if not isinstance(raw, dict):
                raise ValueError("Malformed media entry")
            media = raw.get("media") if isinstance(raw.get("media"), dict) else raw
            pk = media.get("pk") or media.get("id")
            if isinstance(pk, str) and "_" in pk:
                pk = pk.split("_", 1)[0]
            taken_at_raw = media.get("taken_at")
            if pk is None or taken_at_raw is None:
                raise ValueError("Missing pk or taken_at")
            if isinstance(taken_at_raw, datetime):
                dt = (
                    taken_at_raw
                    if taken_at_raw.tzinfo
                    else taken_at_raw.replace(tzinfo=timezone.utc)
                )
            else:
                dt = datetime.fromtimestamp(int(taken_at_raw), tz=timezone.utc)
            return Post(str(pk), dt)
        except SafetyStop:
            raise
        except Exception as exc:
            raise SafetyStop("Instagram returned a post without a usable ID or timestamp.") from exc

    def collections(self):
        def get_page(cursor):
            params = {
                "collection_types": '["ALL_MEDIA_AUTO_COLLECTION","PRODUCT_AUTO_COLLECTION","MEDIA"]',
            }
            if cursor:
                params["max_id"] = cursor
            data = self.request("collections/list/", params=params)
            return (
                data.get("items") or [],
                data.get("next_max_id") or data.get("max_id"),
                bool(data.get("more_available")),
            )

        return [item for page in self.pages(get_page) for item in page]

    def verify_collections_exist(self) -> dict[str, dict]:
        if self._collections_cache is not None:
            return self._collections_cache
        all_items = self.collections()
        by_id = {
            str(item.get("collection_id")): item
            for item in all_items
            if isinstance(item, dict)
        }
        for spec in COLLECTIONS.values():
            meta = by_id.get(spec.collection_id)
            if not meta or meta.get("collection_name") != spec.name:
                raise SafetyStop(
                    f"Expected Instagram collection '{spec.name}' ({spec.collection_id}) "
                    "could not be verified."
                )
        self._collections_cache = by_id
        return by_id

    def collection_page(self, key, cursor=""):
        params = {"include_igtv_preview": "false"}
        if cursor:
            params["max_id"] = cursor
        data = self.request(f"feed/collection/{COLLECTIONS[key].collection_id}/", params=params)
        return (
            data.get("items") or [],
            data.get("next_max_id") or data.get("max_id"),
            bool(data.get("more_available")),
        )

    def collection(self, key, *, check_order: bool = True):
        meta_map = self.verify_collections_exist()
        spec = COLLECTIONS[key]
        reported_count = meta_map[spec.collection_id].get("collection_media_count")
        posts = [
            self.post(item)
            for page in self.pages(lambda cursor: self.collection_page(key, cursor))
            for item in page
        ]
        if isinstance(reported_count, int) and reported_count != len(posts):
            print(
                f"Note for {spec.name}: Instagram header reports {reported_count}, "
                f"loaded {len(posts)} active items (archived/deleted posts are hidden)."
            )
        verify_collection(posts, check_order=check_order)
        return posts

    def verify_saved_on_first_page(self, key: str, expected_recent_pks: list[str]) -> None:
        if not expected_recent_pks:
            return
        time.sleep(4.0)
        raw, _, _ = self.collection_page(key)
        head_pks = {self.post(item).pk for item in raw}
        if len(expected_recent_pks) <= len(head_pks):
            missing = [pk for pk in expected_recent_pks if pk not in head_pks]
            if missing:
                time.sleep(5.0)
                raw, _, _ = self.collection_page(key)
                head_pks = {self.post(item).pk for item in raw}
                missing = [pk for pk in expected_recent_pks if pk not in head_pks]
                if missing:
                    raise SafetyStop(
                        f"Saved post(s) {missing} did not appear on page 1 of '{COLLECTIONS[key].name}'."
                    )

    def resolve_user_id(self, username: str) -> str:
        if username in self._user_id_cache:
            return self._user_id_cache[username]
        data = self.request(f"users/{username}/usernameinfo/")
        user = data.get("user")
        user_id = user.get("pk") if isinstance(user, dict) else None
        if not user_id:
            raise SafetyStop(f"Source account @{username} could not be verified.")
        self._user_id_cache[username] = str(user_id)
        return str(user_id)

    def _collect_with_cutoff(self, read_page, cutoff: Optional[datetime]) -> list[Post]:
        collected: list[Post] = []
        for page in self.pages(read_page):
            unpinned_dates: list[datetime] = []
            for raw in page:
                post = self.post(raw)
                collected.append(post)
                if not self.is_pinned(raw):
                    unpinned_dates.append(post.taken_at)
            if cutoff is not None and unpinned_dates and all(dt < cutoff for dt in unpinned_dates):
                break
        return collected

    def user_posts(self, username, cutoff: Optional[datetime] = None):
        user_id = self.resolve_user_id(username)

        def feed(cursor):
            params = {"count": 33, "ranked_content": "true"}
            if getattr(self.client, "rank_token", None):
                params["rank_token"] = self.client.rank_token
            if cursor:
                params["max_id"] = cursor
            data = self.request(f"feed/user/{user_id}/", params=params)
            return data.get("items") or [], data.get("next_max_id"), bool(data.get("more_available"))

        def reels(cursor):
            payload = {
                "target_user_id": int(user_id),
                "page_size": 50,
                "include_feed_video": "true",
            }
            if cursor:
                payload["max_id"] = cursor
            data = self.request("clips/user/", data=payload)
            paging = data.get("paging_info") or {}
            if not isinstance(paging, dict):
                raise SafetyStop("Instagram did not provide Reels pagination information.")
            return data.get("items") or [], paging.get("max_id"), bool(paging.get("more_available"))

        feed_posts = self._collect_with_cutoff(feed, cutoff)
        reel_posts = self._collect_with_cutoff(reels, cutoff)
        if not feed_posts and not reel_posts:
            raise SafetyStop(f"Source account @{username} returned no posts or Reels; scan is unverified.")

        deduped: dict[str, Post] = {}
        for post in feed_posts + reel_posts:
            deduped[post.pk] = post

        print(
            f"Scanned @{username}: {len(feed_posts)} feed items and {len(reel_posts)} Reels "
            f"({len(deduped)} unique)."
        )
        return list(deduped.values())

    def save(self, key, post):
        time.sleep(random.uniform(8.0, 15.0))
        return (
            self.client.media_save(post.pk, collection_pk=int(COLLECTIONS[key].collection_id))
            is True
        )


def create_client():
    # Credentials come only from Actions secrets / environment variables.
    username = os.environ.get("IG_USERNAME", "").strip()
    password = os.environ.get("IG_PASSWORD", "")
    session = os.environ.get("IG_SESSION", "").strip()
    if username.lower() != EXPECTED_ACCOUNT:
        raise SafetyStop("IG_USERNAME must be the expected Instagram account.")
    if not session and not password:
        raise SafetyStop("Configure IG_SESSION or IG_PASSWORD as an Actions secret.")

    from instagrapi import Client

    client = Client()
    client.delay_range = [1, 3]

    def no_prompt(*_args, **_kwargs):
        raise SafetyStop(
            "Instagram requires interactive verification; export a fresh IG_SESSION on your home PC."
        )

    client.challenge_code_handler = no_prompt
    if hasattr(client, "two_factor_code_handler"):
        client.two_factor_code_handler = no_prompt

    current = None
    if session:
        if session.startswith("{"):
            try:
                settings = json.loads(session)
                if not isinstance(settings, dict):
                    raise ValueError("Invalid session")
            except (TypeError, ValueError) as exc:
                raise SafetyStop("IG_SESSION is not a valid settings JSON object.") from exc
            settings["tls_verify"] = True
            client.set_settings(settings)
            try:
                current = client.account_info()
            except Exception as exc:
                if not password:
                    raise SafetyStop(
                        f"Saved IG_SESSION is expired or blocked on this IP ({type(exc).__name__}); "
                        "export a fresh IG_SESSION locally."
                    ) from exc
        else:
            client.login_by_sessionid(session)
            current = client.account_info()

    if current is None:
        if not password:
            raise SafetyStop("Could not authenticate with IG_SESSION and IG_PASSWORD is not set.")
        client.login(username, password)
        current = client.account_info()

    if str(getattr(current, "username", "")).lower() != EXPECTED_ACCOUNT:
        raise SafetyStop("The Instagram session belongs to a different account.")
    return InstagramReader(client)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Preview or safely add posts and Reels to both WTJ collections"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="add a limited batch; default is read-only",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="maximum total additions across both collections per run (1-20)",
    )
    order_group = parser.add_mutually_exclusive_group()
    order_group.add_argument(
        "--skip-older",
        action="store_true",
        help="skip unsaved posts older than the collection head (prevents unarchived posts from blocking sync)",
    )
    order_group.add_argument(
        "--allow-older",
        action="store_true",
        help="allow saving missing historical posts even if newer posts already exist in the collection",
    )
    parser.add_argument(
        "--relax-order",
        action="store_true",
        help="do not stop if existing collection items are not strictly newest-first",
    )
    parser.add_argument(
        "--full-scan",
        action="store_true",
        help="scan all historical pages even when collections already have posts",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 20:
        raise SafetyStop("The per-run limit must be between 1 and 20 posts.")

    order_mode = "strict"
    if args.skip_older:
        order_mode = "skip-older"
    elif args.allow_older:
        order_mode = "allow-older"
    check_existing_order = not args.relax_order

    reader = create_client()
    existing = {
        key: reader.collection(key, check_order=check_existing_order) for key in COLLECTIONS
    }

    cutoff: Optional[datetime] = None
    if (
        not args.full_scan
        and order_mode != "allow-older"
        and all(len(posts) > 0 for posts in existing.values())
    ):
        oldest_head = min(posts[0].taken_at for posts in existing.values())
        cutoff = oldest_head - CUTOFF_BUFFER
        print(f"Incremental scan cutoff: {cutoff.isoformat()} (use --full-scan for all history).")

    source = {username: reader.user_posts(username, cutoff=cutoff) for username in SOURCES}
    plans = build_plans(
        source,
        existing,
        check_existing_order=check_existing_order,
        order_mode=order_mode,
    )

    for key, spec in COLLECTIONS.items():
        print(f"{spec.name}: {len(existing[key])} existing, {len(plans[key])} pending.")

    if not args.apply:
        print("Read-only preview: no posts were added.")
        return

    if all(len(items) == 0 for items in plans.values()):
        print("Already up to date: no new posts to add.")
        return

    planned_ops = sorted(
        (
            (post.taken_at, int(post.pk), key, post)
            for key, posts in plans.items()
            for post in posts
        ),
        key=lambda item: (item[0], item[1], item[2]),
    )[: args.limit]
    saved_by_key: dict[str, list[str]] = {key: [] for key in COLLECTIONS}
    for _, _, key, post in planned_ops:
        saved_by_key[key].append(post.pk)

    added = apply_plans(
        existing,
        plans,
        None,
        None,
        reader.save,
        args.limit,
        check_existing_order=check_existing_order,
        allow_older=(order_mode == "allow-older"),
    )

    for key, pks in saved_by_key.items():
        if pks:
            reader.verify_saved_on_first_page(key, pks)

    for key, spec in COLLECTIONS.items():
        print(
            f"{spec.name}: added and checked {added[key]}, "
            f"remaining from this scan {len(plans[key]) - added[key]}."
        )
    print("Saved batch verified on collection first page(s).")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except SafetyStop as exc:
        print(f"STOPPED: {redact(str(exc))}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(
            f"STOPPED: Instagram access failed ({type(exc).__name__}: {redact(str(exc))}); "
            "no automatic retry.",
            file=sys.stderr,
        )
        sys.exit(1)
