"""Conservative, individually verified sync for two Instagram collections.

Instagram does not expose this operation in its official professional API.
This adapter uses the separately installed, unofficial instagrapi library.
"""

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass

from engine import Post, SafetyStop, apply_plans, make_plan, verify_collection


COMMON_SOURCES = (
    "aliazaita", "yoniekoto", "yonisarchives", "whatsthejuicepod",
    "irisradoizaita", "brendatienluu",
)
SOURCES = COMMON_SOURCES + ("thecarolinalifestyle",)
EXPECTED_ACCOUNT = "jibr.il_"
MAX_PAGES = 500


@dataclass(frozen=True)
class CollectionSpec:
    collection_id: str
    name: str
    sources: tuple[str, ...]


COLLECTIONS = {
    "fam": CollectionSpec("3648173652018010", "WTJ and Fam 💙", SOURCES),
    "wtj": CollectionSpec("1978231660259865", "WTJ 🧃💙", COMMON_SOURCES),
}


def build_plans(source_posts, existing):
    """Validate the complete scan and build an independent plan for each target."""
    if set(source_posts) != set(SOURCES) or set(existing) != set(COLLECTIONS):
        raise SafetyStop("The source or collection scan is incomplete; no posts were added.")
    plans = {}
    for key, spec in COLLECTIONS.items():
        source = (post for username in spec.sources for post in source_posts[username])
        plans[key] = make_plan(source, existing[key])
    return plans


class InstagramReader:
    def __init__(self, client, extractor):
        self.client = client
        self.extractor = extractor

    def request(self, endpoint, **kwargs):
        # Respect rate limits. Never change IP addresses or retry through another route.
        time.sleep(1)
        result = self.client.private_request(endpoint, **kwargs)
        if not isinstance(result, dict) or result.get("status", "ok") != "ok":
            raise SafetyStop("Instagram did not return a successful response.")
        return result

    def pages(self, read_page):
        cursor = ""
        seen = set()
        for _ in range(MAX_PAGES):
            data, next_cursor, more = read_page(cursor)
            if not isinstance(data, list):
                raise SafetyStop("Instagram returned an incomplete page.")
            yield data
            if more is False:
                return
            if not next_cursor:
                if more is True:
                    raise SafetyStop("Instagram did not provide the next page.")
                return
            if not data or next_cursor in seen:
                raise SafetyStop("Instagram pagination did not make progress.")
            seen.add(next_cursor)
            cursor = next_cursor
        raise SafetyStop("The page limit was reached before the scan completed.")

    def post(self, raw):
        try:
            media = self.extractor(raw.get("media", raw))
            return Post(str(media.pk), media.taken_at)
        except SafetyStop:
            raise
        except Exception as exc:
            raise SafetyStop("Instagram returned a post without a usable ID or timestamp.") from exc

    def collections(self):
        def get_page(cursor):
            data = self.request("collections/list/", params={
                "collection_types": '["ALL_MEDIA_AUTO_COLLECTION","PRODUCT_AUTO_COLLECTION","MEDIA"]',
                "max_id": cursor,
            })
            return data.get("items"), data.get("next_max_id") or data.get("max_id"), data.get("more_available")
        return [item for page in self.pages(get_page) for item in page]

    def collection_metadata(self, key):
        spec = COLLECTIONS[key]
        matches = [x for x in self.collections() if str(x.get("collection_id")) == spec.collection_id]
        if len(matches) != 1 or matches[0].get("collection_name") != spec.name:
            raise SafetyStop("An expected Instagram collection could not be verified.")
        count = matches[0].get("collection_media_count")
        if not isinstance(count, int) or count < 0:
            raise SafetyStop("Instagram did not provide a usable collection count.")
        return count

    def collection_page(self, key, cursor=""):
        params = {"include_igtv_preview": "false"}
        if cursor:
            params["max_id"] = cursor
        data = self.request(f"feed/collection/{COLLECTIONS[key].collection_id}/", params=params)
        return data.get("items"), data.get("next_max_id") or data.get("max_id"), data.get("more_available")

    def collection(self, key):
        expected_count = self.collection_metadata(key)
        posts = [self.post(item) for page in self.pages(lambda cursor: self.collection_page(key, cursor)) for item in page]
        if len(posts) != expected_count:
            raise SafetyStop("The collection changed or could not be read completely.")
        verify_collection(posts)
        return posts

    def collection_head_and_count(self, key):
        count = self.collection_metadata(key)
        raw, _, _ = self.collection_page(key)
        if not isinstance(raw, list) or (count and not raw):
            raise SafetyStop("The collection's newest posts could not be checked.")
        return [self.post(item) for item in raw], count

    def user_posts(self, username):
        user_id = self.client.user_id_from_username(username)
        if not user_id:
            raise SafetyStop("A source account could not be verified.")

        def feed(cursor):
            data = self.request(f"feed/user/{user_id}/", params={
                "max_id": cursor, "count": 33, "min_timestamp": None,
                "rank_token": self.client.rank_token, "ranked_content": "true",
            })
            return data.get("items"), data.get("next_max_id"), data.get("more_available")

        def reels(cursor):
            data = self.request("clips/user/", data={
                "target_user_id": int(user_id), "max_id": cursor,
                "page_size": 50, "include_feed_video": "true",
            })
            paging = data.get("paging_info")
            if not isinstance(paging, dict):
                raise SafetyStop("Instagram did not provide Reels pagination information.")
            return data.get("items"), paging.get("max_id"), paging.get("more_available")

        feed_posts = [self.post(item) for page in self.pages(feed) for item in page]
        reel_posts = [self.post(item) for page in self.pages(reels) for item in page]
        if not feed_posts and not reel_posts:
            raise SafetyStop("A source account returned no posts or Reels; scan is unverified.")
        print(f"Scanned @{username}: {len(feed_posts)} feed items and {len(reel_posts)} Reels.")
        return feed_posts + reel_posts

    def save(self, key, post):
        time.sleep(5)
        return self.client.media_save(post.pk, collection_pk=int(COLLECTIONS[key].collection_id)) is True


def create_client():
    # Credentials come only from Actions secrets, never a command-line argument,
    # committed file, workflow artifact, or Actions cache.
    username = os.environ.get("IG_USERNAME", "").strip()
    password = os.environ.get("IG_PASSWORD", "")
    session = os.environ.get("IG_SESSION", "")
    if username.lower() != EXPECTED_ACCOUNT:
        raise SafetyStop("IG_USERNAME must be the expected Instagram account.")
    if not session and not password:
        raise SafetyStop("Configure IG_SESSION or IG_PASSWORD as an Actions secret.")
    settings = None
    if session:
        try:
            settings = json.loads(session)
            if not isinstance(settings, dict):
                raise ValueError("Invalid session")
        except (TypeError, ValueError) as exc:
            raise SafetyStop("IG_SESSION is not a valid settings JSON object.") from exc
    from instagrapi import Client
    from instagrapi.extractors import extract_media_v1

    client = Client()
    def no_prompt(*_args, **_kwargs):
        raise SafetyStop("Instagram requires an interactive verification; sign in again before retrying.")
    client.challenge_code_handler = no_prompt
    if hasattr(client, "two_factor_code_handler"):
        client.two_factor_code_handler = no_prompt
    if settings is not None:
        settings["tls_verify"] = True
        client.set_settings(settings)
    if password:
        # The library reuses a valid session and may attempt one password login
        # if that session has expired. Challenges and failures stop the run.
        client.login(username, password)
    current = client.account_info()
    if str(getattr(current, "username", "")).lower() != EXPECTED_ACCOUNT:
        raise SafetyStop("The Instagram session belongs to a different account.")
    return InstagramReader(client, extract_media_v1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Preview or safely add posts and Reels to both WTJ collections")
    parser.add_argument("--apply", action="store_true", help="add a limited batch; default is read-only")
    parser.add_argument("--limit", type=int, default=10, help="maximum total additions across both collections per run (1–20)")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 20:
        raise SafetyStop("The per-run limit must be between 1 and 20 posts.")
    reader = create_client()
    existing = {key: reader.collection(key) for key in COLLECTIONS}
    source = {username: reader.user_posts(username) for username in SOURCES}
    plans = build_plans(source, existing)
    for key, spec in COLLECTIONS.items():
        print(f"{spec.name}: {len(existing[key])} existing, {len(plans[key])} pending.")
    if not args.apply:
        print("Read-only preview: no posts were added.")
        return
    added = apply_plans(existing, plans, reader.collection, reader.collection_head_and_count, reader.save, args.limit)
    for key, spec in COLLECTIONS.items():
        print(f"{spec.name}: added and checked {added[key]}, remaining from this scan {len(plans[key]) - added[key]}.")
    print("Both complete collections were read back and checked for newest-first ordering.")


if __name__ == "__main__":
    # Library exceptions may contain sensitive HTTP details; do not print them.
    logging.disable(logging.CRITICAL)
    try:
        main()
    except SafetyStop as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"STOPPED: Instagram access failed ({type(exc).__name__}); no automatic retry.", file=sys.stderr)
        sys.exit(1)
