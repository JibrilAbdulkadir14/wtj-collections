"""Conservative sync for two Instagram collections with resumable/incremental
catalog caching and rate-limit protection.

Instagram does not expose this operation in its official professional API.
This adapter uses the separately installed, unofficial instagrapi library.
"""

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from engine import (
    MAX_SAVES_PER_RUN,
    Post,
    RateLimitStop,
    SafetyStop,
    ScanBudgetReached,
    apply_plans,
    make_plan,
    verify_collection,
)


COMMON_SOURCES = (
    "aliazaita",
    "yoniekoto",
    "yonisarchives",
    "whatsthejuicepod",
    "irisradoizaita",
    "brendatienluu",
)
SOURCES = COMMON_SOURCES + ("thecarolinalifestyle",)
EXPECTED_ACCOUNT_SHA256 = "09a698217de1810c27578064347eedc884254520c479e0866c3944769e083de9"
MAX_PAGES = 1000
DEFAULT_SCHEDULED_LIMIT = 60
DEFAULT_MAX_SCAN_PAGES = 0
INCREMENTAL_KNOWN_STREAK = 5
RATE_LIMIT_COOLDOWN_HOURS = 6


@dataclass(frozen=True)
class CollectionSpec:
    collection_id: str
    name: str
    sources: tuple[str, ...]


COLLECTIONS = {
    "fam": CollectionSpec("3648173652018010", "WTJ and Fam 💙", SOURCES),
    "wtj": CollectionSpec("1978231660259865", "WTJ 🧃💙", COMMON_SOURCES),
}


def safe_exception(exc: Exception) -> str:
    """Describe known failure fields without logging an exception or response body."""
    name = type(exc).__name__
    parts = [name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,80}", name) else "Error"]
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        parts.append(f"HTTP {status}")
    error_type = getattr(exc, "error_type", None)
    if error_type in {
        "needs_upgrade",
        "challenge_required",
        "login_required",
        "rate_limit_error",
        "feedback_required",
    }:
        parts.append(error_type)
    elif "your version of instagram is out of date" in str(exc).lower():
        parts.append("app_out_of_date")
    return ", ".join(parts)


def is_rate_limit_exception(exc: Exception) -> bool:
    """Detect HTTP 429 / ClientThrottledError / feedback_required rate limits."""
    name = type(exc).__name__
    if name in {"ClientThrottledError", "PleaseWaitFewMinutes", "FeedbackRequired"}:
        return True
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "code", None)
    if status == 429:
        return True
    error_type = getattr(exc, "error_type", None)
    if error_type in {"rate_limit_error", "feedback_required"}:
        return True
    msg = str(exc).lower()
    return "feedback_required" in msg or "please wait a few minutes" in msg


def parse_utc_timestamp(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def stable_device_uuids(seed: str) -> dict[str, str]:
    ns = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
    return {
        "phone_id": str(uuid.uuid5(ns, f"ig-phone:{seed}")),
        "uuid": str(uuid.uuid5(ns, f"ig-uuid:{seed}")),
        "advertising_id": str(uuid.uuid5(ns, f"ig-adid:{seed}")),
        "android_device_id": "android-" + hashlib.sha256(f"ig-android:{seed}".encode()).hexdigest()[:16],
    }


def pin_device_uuids(client, seed: str) -> None:
    """Populate client.settings['uuids'] BEFORE login_by_sessionid() so client.init()
    hydrates persistent hardware/install UUIDs instead of randomizing them every run.
    """
    stable = stable_device_uuids(seed)
    settings = getattr(client, "settings", None)
    if isinstance(settings, dict):
        existing = settings.get("uuids")
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(stable)
        settings["uuids"] = merged
    uuids_attr = getattr(client, "uuids", None)
    if isinstance(uuids_attr, dict):
        uuids_attr.update(stable)
    for key, val in stable.items():
        if hasattr(client, key):
            setattr(client, key, val)


def account_sha256(username: str) -> str:
    return hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()


class SyncCache:
    """Persistent per-page checkpoint for WTJ source catalogs, collection snapshots,
    and automatic HTTP 429 cooldown state.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.data: dict = {
            "version": 1,
            "account_sha256": EXPECTED_ACCOUNT_SHA256,
            "cooldown_until": None,
            "creators": {},
            "collections": {},
        }
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(loaded, dict) or loaded.get("version") != 1:
            return
        loaded_hash = str(loaded.get("account_sha256") or "")
        legacy_acct = str(loaded.get("account") or "")
        if loaded_hash != EXPECTED_ACCOUNT_SHA256 and (
            not legacy_acct or account_sha256(legacy_acct) != EXPECTED_ACCOUNT_SHA256
        ):
            return
        if isinstance(loaded.get("creators"), dict):
            self.data["creators"] = loaded["creators"]
        if isinstance(loaded.get("collections"), dict):
            self.data["collections"] = loaded["collections"]
        if isinstance(loaded.get("cooldown_until"), str):
            self.data["cooldown_until"] = loaded["cooldown_until"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def creator_entry(self, username: str) -> dict:
        creators = self.data.setdefault("creators", {})
        entry = creators.get(username)
        if not isinstance(entry, dict):
            entry = {
                "user_id": None,
                "posts": {},
                "feed_complete": False,
                "feed_cursor": "",
                "reels_complete": False,
                "reels_cursor": "",
            }
            creators[username] = entry
        entry.setdefault("user_id", None)
        if not isinstance(entry.get("posts"), dict):
            entry["posts"] = {}
        entry.setdefault("feed_complete", False)
        entry.setdefault("feed_cursor", "")
        entry.setdefault("reels_complete", False)
        entry.setdefault("reels_cursor", "")
        return entry

    def collection_entry(self, key: str, collection_id: str) -> dict:
        cols = self.data.setdefault("collections", {})
        entry = cols.get(key)
        if not isinstance(entry, dict) or entry.get("collection_id") != collection_id:
            entry = {
                "collection_id": collection_id,
                "complete": False,
                "cursor": "",
                "items": [],
            }
            cols[key] = entry
        if not isinstance(entry.get("items"), list):
            entry["items"] = []
        entry.setdefault("complete", False)
        entry.setdefault("cursor", "")
        return entry

    def reset_for_full_rescan(self) -> None:
        self.data["creators"] = {}
        self.data["collections"] = {}
        self.save()

    def completed_creator_count(self, sources) -> int:
        count = 0
        for u in sources:
            entry = self.data.get("creators", {}).get(u)
            if isinstance(entry, dict) and entry.get("feed_complete") and entry.get("reels_complete"):
                count += 1
        return count

    def active_cooldown(self, env_cooldown: Optional[str] = None, now: Optional[datetime] = None) -> Optional[datetime]:
        current = now or datetime.now(timezone.utc)
        candidates = []
        env_dt = parse_utc_timestamp(env_cooldown)
        if env_dt is not None and env_dt > current:
            candidates.append(env_dt)
        cached_dt = parse_utc_timestamp(self.data.get("cooldown_until"))
        if cached_dt is not None and cached_dt > current:
            max_cached = current + timedelta(hours=RATE_LIMIT_COOLDOWN_HOURS)
            candidates.append(min(cached_dt, max_cached))
        return max(candidates) if candidates else None

    def set_cooldown(self, hours: float, now: Optional[datetime] = None) -> datetime:
        current = now or datetime.now(timezone.utc)
        until = (current + timedelta(hours=hours)).astimezone(timezone.utc)
        existing = parse_utc_timestamp(self.data.get("cooldown_until"))
        if existing is None or until > existing:
            self.data["cooldown_until"] = until.isoformat()
        self.save()
        return parse_utc_timestamp(self.data["cooldown_until"]) or until

    def prepend_collection_post(self, key: str, collection_id: str, post: Post) -> None:
        entry = self.data.get("collections", {}).get(key)
        if not isinstance(entry, dict) or entry.get("collection_id") != collection_id or not entry.get("complete"):
            return
        items = entry.setdefault("items", [])
        if any(isinstance(it, dict) and str(it.get("pk")) == post.pk for it in items):
            return
        items.insert(0, {"pk": post.pk, "taken_at": post.taken_at.isoformat()})
        self.save()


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
    def __init__(
        self,
        client,
        extractor=None,
        cache: Optional[SyncCache] = None,
        max_scan_pages: Optional[int] = None,
    ):
        self.client = client
        self.extractor = extractor
        self.cache = cache
        self.max_scan_pages = max_scan_pages
        self.scan_pages_used = 0
        self.requests_made = 0
        self.saves_performed = 0
        self._collections_cache: Optional[dict[str, dict]] = None
        self._user_id_cache: dict[str, str] = {}

    def _consume_scan_page(self) -> None:
        self.scan_pages_used += 1

    def _check_scan_budget(self) -> None:
        if self.max_scan_pages is not None and self.scan_pages_used >= self.max_scan_pages:
            raise ScanBudgetReached(
                f"Reached proactive scan budget of {self.max_scan_pages} page requests."
            )

    def request(self, endpoint, **kwargs):
        if self.requests_made > 0 and self.requests_made % 18 == 0:
            time.sleep(random.uniform(45.0, 70.0))
        if endpoint == "clips/user/":
            time.sleep(random.uniform(8.5, 13.5))
        elif endpoint.startswith("users/"):
            time.sleep(random.uniform(5.0, 8.0))
        else:
            time.sleep(random.uniform(4.5, 7.5))
        try:
            result = self.client.private_request(endpoint, **kwargs)
        except Exception as exc:
            cls = RateLimitStop if is_rate_limit_exception(exc) else SafetyStop
            raise cls(f"Instagram request {endpoint} failed ({safe_exception(exc)}).") from None
        self.requests_made += 1
        if not isinstance(result, dict) or result.get("status", "ok") != "ok":
            raise SafetyStop(f"Instagram did not return a successful response for {endpoint}.")
        return result

    def pages_with_cursor(self, read_page, start_cursor: str = ""):
        cursor = start_cursor
        seen = {start_cursor} if start_cursor else set()
        for _ in range(MAX_PAGES):
            self._check_scan_budget()
            data, next_cursor, more = read_page(cursor)
            self._consume_scan_page()
            if not isinstance(data, list):
                raise SafetyStop("Instagram returned an incomplete page.")
            if not next_cursor and more:
                raise SafetyStop("Instagram reported another page without a cursor; scan is incomplete.")
            if next_cursor and (not data or str(next_cursor) in seen):
                raise SafetyStop("Instagram pagination did not make progress.")
            yield data, (str(next_cursor) if next_cursor else "")
            if not next_cursor:
                return
            seen.add(str(next_cursor))
            cursor = str(next_cursor)
        raise SafetyStop("The page limit was reached before the scan completed.")

    def pages(self, read_page):
        for data, _ in self.pages_with_cursor(read_page):
            yield data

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
                data.get("items"),
                data.get("next_max_id") or data.get("max_id"),
                data.get("more_available"),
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
            data.get("items"),
            data.get("next_max_id") or data.get("max_id"),
            data.get("more_available"),
        )

    @staticmethod
    def _serialize_post(p: Post) -> dict:
        return {"pk": p.pk, "taken_at": p.taken_at.isoformat()}

    @staticmethod
    def _deserialize_post(raw: dict) -> Post:
        dt = parse_utc_timestamp(raw.get("taken_at"))
        if dt is None:
            raise SafetyStop("Cached collection item has an invalid timestamp.")
        return Post(str(raw.get("pk") or ""), dt)

    def collection(self, key, *, check_order: bool = True, require_consistent_count: bool = False):
        meta_map = self.verify_collections_exist()
        spec = COLLECTIONS[key]
        reported_count = meta_map[spec.collection_id].get("collection_media_count")

        def reconcile_count(posts: list[Post]) -> list[Post]:
            nonlocal reported_count
            if isinstance(reported_count, int) and reported_count != len(posts):
                if require_consistent_count:
                    self._collections_cache = None
                    refreshed = self.verify_collections_exist()[spec.collection_id]
                    reported_count = refreshed.get("collection_media_count")
                    if isinstance(reported_count, int) and reported_count != len(posts):
                        raise SafetyStop(
                            f"Cannot verify '{spec.name}': Instagram reports {reported_count} items "
                            f"but returned {len(posts)}. No new posts were added."
                        )
                else:
                    print(
                        f"Note for {spec.name}: Instagram reports {reported_count} items "
                        f"but returned {len(posts)}; the count or scan may be incomplete.",
                        flush=True,
                    )
            verify_collection(posts, check_order=check_order)
            return posts

        if self.cache is None:
            posts = [
                self.post(item)
                for page in self.pages(lambda cursor: self.collection_page(key, cursor))
                for item in page
            ]
            return reconcile_count(posts)

        col = self.cache.collection_entry(key, spec.collection_id)

        def run_resumable_full_scan() -> list[Post]:
            existing_items = [
                self._deserialize_post(it)
                for it in col.get("items", [])
                if isinstance(it, dict)
            ]
            seen_ids = {p.pk for p in existing_items}
            start_cursor = str(col.get("cursor") or "")
            for page, next_cursor in self.pages_with_cursor(
                lambda cursor: self.collection_page(key, cursor), start_cursor=start_cursor
            ):
                for item in page:
                    parsed = self.post(item)
                    if parsed.pk not in seen_ids:
                        existing_items.append(parsed)
                        seen_ids.add(parsed.pk)
                col["items"] = [self._serialize_post(p) for p in existing_items]
                col["cursor"] = next_cursor
                col["complete"] = not bool(next_cursor)
                self.cache.save()
            return reconcile_count(existing_items)

        if not col.get("complete"):
            return run_resumable_full_scan()

        cached_posts = [
            self._deserialize_post(it)
            for it in col.get("items", [])
            if isinstance(it, dict)
        ]
        cached_index = {p.pk: idx for idx, p in enumerate(cached_posts)}
        prefix: list[Post] = []
        prefix_ids: set[str] = set()

        for page, next_cursor in self.pages_with_cursor(lambda cursor: self.collection_page(key, cursor)):
            page_posts = [self.post(item) for item in page]
            anchor_pos = None
            for idx_in_page, p in enumerate(page_posts):
                if p.pk in cached_index:
                    anchor_pos = idx_in_page
                    break
                if p.pk not in prefix_ids:
                    prefix.append(p)
                    prefix_ids.add(p.pk)

            if anchor_pos is not None:
                c_idx = cached_index[page_posts[anchor_pos].pk]
                overlap = page_posts[anchor_pos:]
                expected_slice = cached_posts[c_idx : c_idx + len(overlap)]
                if [p.pk for p in overlap] == [p.pk for p in expected_slice]:
                    tail = [p for p in cached_posts[c_idx:] if p.pk not in prefix_ids]
                    merged = prefix + tail
                    count_ok = True
                    if require_consistent_count and isinstance(reported_count, int) and len(merged) != reported_count:
                        self._collections_cache = None
                        refreshed = self.verify_collections_exist()[spec.collection_id]
                        reported_count = refreshed.get("collection_media_count")
                        if isinstance(reported_count, int) and len(merged) != reported_count:
                            count_ok = False
                    if count_ok:
                        col["items"] = [self._serialize_post(p) for p in merged]
                        self.cache.save()
                        return reconcile_count(merged)
                col.clear()
                col.update({"collection_id": spec.collection_id, "complete": False, "cursor": "", "items": []})
                self.cache.save()
                return run_resumable_full_scan()

            if not next_cursor:
                if require_consistent_count and isinstance(reported_count, int) and cached_posts and len(prefix) != reported_count:
                    col.clear()
                    col.update({"collection_id": spec.collection_id, "complete": False, "cursor": "", "items": []})
                    self.cache.save()
                    return run_resumable_full_scan()
                col["items"] = [self._serialize_post(p) for p in prefix]
                col["complete"] = True
                col["cursor"] = ""
                self.cache.save()
                return reconcile_count(prefix)

        return reconcile_count(cached_posts)

    def collection_head(self, key):
        raw, _, _ = self.collection_page(key)
        if not isinstance(raw, list):
            raise SafetyStop(f"Instagram returned an incomplete page for '{COLLECTIONS[key].name}'.")
        return [self.post(item) for item in raw], None

    def resolve_user_id(self, username: str) -> str:
        if username in self._user_id_cache:
            return self._user_id_cache[username]
        if self.cache is not None:
            cached_uid = self.cache.creator_entry(username).get("user_id")
            if cached_uid:
                self._user_id_cache[username] = str(cached_uid)
                return str(cached_uid)
        data = self.request(f"users/{username}/usernameinfo/")
        user = data.get("user")
        user_id = user.get("pk") if isinstance(user, dict) else None
        if not user_id:
            raise SafetyStop(f"Source account @{username} could not be verified.")
        uid_str = str(user_id)
        self._user_id_cache[username] = uid_str
        if self.cache is not None:
            self.cache.creator_entry(username)["user_id"] = uid_str
            self.cache.save()
        return uid_str

    @staticmethod
    def _merge_post_into_map(posts_map: dict[str, str], p: Post, username: str) -> None:
        iso = p.taken_at.isoformat()
        prev_iso = posts_map.get(p.pk)
        if prev_iso is not None:
            prev_dt = parse_utc_timestamp(prev_iso)
            if prev_dt is not None and prev_dt != p.taken_at:
                raise SafetyStop(f"Source @{username} returned conflicting timestamps for one post.")
        posts_map[p.pk] = iso

    def user_posts(self, username):
        user_id = self.resolve_user_id(username)

        def feed(cursor):
            params = {"count": 33, "ranked_content": "true"}
            if getattr(self.client, "rank_token", None):
                params["rank_token"] = self.client.rank_token
            if cursor:
                params["max_id"] = cursor
            data = self.request(f"feed/user/{user_id}/", params=params)
            return data.get("items"), data.get("next_max_id"), data.get("more_available")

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
            return data.get("items"), paging.get("max_id"), paging.get("more_available")

        if self.cache is None:
            feed_posts = [self.post(item) for page in self.pages(feed) for item in page]
            reel_posts = [self.post(item) for page in self.pages(reels) for item in page]
            if not feed_posts and not reel_posts:
                raise SafetyStop(f"Source account @{username} returned no posts or Reels; scan is unverified.")

            deduped: dict[str, Post] = {}
            for p in feed_posts + reel_posts:
                previous = deduped.get(p.pk)
                if previous is not None and previous.taken_at != p.taken_at:
                    raise SafetyStop(f"Source @{username} returned conflicting timestamps for one post.")
                deduped[p.pk] = p

            print(
                f"Scanned @{username}: {len(feed_posts)} feed items and {len(reel_posts)} Reels "
                f"({len(deduped)} unique).",
                flush=True,
            )
            return list(deduped.values())

        entry = self.cache.creator_entry(username)
        posts_map: dict[str, str] = entry["posts"]
        known_before_run = set(posts_map.keys())
        feed_pages_read = 0
        reels_pages_read = 0
        mode_labels = []

        if not entry.get("feed_complete"):
            mode_labels.append("feed:backfill")
            start_cursor = str(entry.get("feed_cursor") or "")
            for page, next_cursor in self.pages_with_cursor(feed, start_cursor=start_cursor):
                feed_pages_read += 1
                for item in page:
                    self._merge_post_into_map(posts_map, self.post(item), username)
                entry["feed_cursor"] = next_cursor
                entry["feed_complete"] = not bool(next_cursor)
                self.cache.save()
        else:
            mode_labels.append("feed:incremental")
            for page_idx, (page, next_cursor) in enumerate(self.pages_with_cursor(feed, start_cursor="")):
                feed_pages_read += 1
                page_posts = [self.post(item) for item in page]
                for p in page_posts:
                    self._merge_post_into_map(posts_map, p, username)
                self.cache.save()
                unpinned_tail = page_posts[3:] if page_idx == 0 else page_posts
                if not next_cursor or (
                    len(unpinned_tail) >= INCREMENTAL_KNOWN_STREAK
                    and all(p.pk in known_before_run for p in unpinned_tail[-INCREMENTAL_KNOWN_STREAK:])
                ):
                    break

        if not entry.get("reels_complete"):
            mode_labels.append("reels:backfill")
            start_cursor = str(entry.get("reels_cursor") or "")
            for page, next_cursor in self.pages_with_cursor(reels, start_cursor=start_cursor):
                reels_pages_read += 1
                for item in page:
                    self._merge_post_into_map(posts_map, self.post(item), username)
                entry["reels_cursor"] = next_cursor
                entry["reels_complete"] = not bool(next_cursor)
                self.cache.save()
        else:
            mode_labels.append("reels:incremental")
            for page_idx, (page, next_cursor) in enumerate(self.pages_with_cursor(reels, start_cursor="")):
                reels_pages_read += 1
                page_posts = [self.post(item) for item in page]
                for p in page_posts:
                    self._merge_post_into_map(posts_map, p, username)
                self.cache.save()
                unpinned_tail = page_posts[3:] if page_idx == 0 else page_posts
                if not next_cursor or (
                    len(unpinned_tail) >= INCREMENTAL_KNOWN_STREAK
                    and all(p.pk in known_before_run for p in unpinned_tail[-INCREMENTAL_KNOWN_STREAK:])
                ):
                    break

        result = []
        for pk, iso in posts_map.items():
            dt = parse_utc_timestamp(iso)
            if dt is None:
                raise SafetyStop(f"Cached timestamp for @{username} post {pk} is invalid.")
            result.append(Post(pk, dt))

        if not result:
            raise SafetyStop(f"Source account @{username} returned no posts or Reels; scan is unverified.")

        print(
            f"Scanned @{username} ({', '.join(mode_labels)}): "
            f"{feed_pages_read} feed page(s), {reels_pages_read} Reels page(s), "
            f"{len(result)} total cataloged.",
            flush=True,
        )
        return result

    def save(self, key, post):
        if self.saves_performed == 30:
            time.sleep(random.uniform(90.0, 135.0))
        elif self.saves_performed > 0 and self.saves_performed % 10 == 0:
            time.sleep(random.uniform(45.0, 75.0))
        time.sleep(random.uniform(18.0, 30.0))
        try:
            ok = (
                self.client.media_save(post.pk, collection_pk=int(COLLECTIONS[key].collection_id))
                is True
            )
        except Exception as exc:
            cls = RateLimitStop if is_rate_limit_exception(exc) else SafetyStop
            raise cls(
                f"The save outcome for '{COLLECTIONS[key].name}' is unknown "
                f"({safe_exception(exc)}). Inspect both collections before retrying."
            ) from None
        if ok:
            self.saves_performed += 1
            if self._collections_cache is not None:
                cached_meta = self._collections_cache.get(COLLECTIONS[key].collection_id)
                if isinstance(cached_meta, dict) and isinstance(cached_meta.get("collection_media_count"), int):
                    cached_meta["collection_media_count"] += 1
            if self.cache is not None:
                self.cache.prepend_collection_post(key, COLLECTIONS[key].collection_id, post)
        return ok


def create_client():
    # Credentials come only from Actions secrets / environment variables.
    username = os.environ.get("IG_USERNAME", "").strip()
    password = os.environ.get("IG_PASSWORD", "")
    session = os.environ.get("IG_SESSION", "").strip()
    if not username or account_sha256(username) != EXPECTED_ACCOUNT_SHA256:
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
        if session.startswith(("{", "[")):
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
                cls = RateLimitStop if is_rate_limit_exception(exc) else SafetyStop
                raise cls(
                    f"Saved Instagram session could not be verified ({safe_exception(exc)}). "
                    "No password login or automatic retry was attempted."
                ) from None
        else:
            cleaned_session = urllib.parse.unquote(session.strip().strip('"').strip("'"))
            if len(cleaned_session) <= 30 or not cleaned_session[0].isdigit() or any(c.isspace() for c in cleaned_session):
                raise SafetyStop("IG_SESSION must be a settings JSON object or a valid session ID.")
            pin_device_uuids(client, username.lower())
            try:
                client.login_by_sessionid(cleaned_session)
                current = client.account_info()
            except Exception as exc:
                cls = RateLimitStop if is_rate_limit_exception(exc) else SafetyStop
                raise cls(
                    f"Saved Instagram session could not be verified ({safe_exception(exc)}). "
                    "No password login or automatic retry was attempted."
                ) from None

    if current is None:
        if not password:
            raise SafetyStop("Could not authenticate with IG_SESSION and IG_PASSWORD is not set.")
        try:
            client.login(username, password)
            current = client.account_info()
        except SafetyStop:
            raise
        except Exception as exc:
            cls = RateLimitStop if is_rate_limit_exception(exc) else SafetyStop
            raise cls(f"Instagram password login failed ({safe_exception(exc)}).") from None

    if account_sha256(str(getattr(current, "username", ""))) != EXPECTED_ACCOUNT_SHA256:
        raise SafetyStop("The Instagram session belongs to a different account.")
    # Prevent urllib3 inside instagrapi from firing 3 rapid retries in ~14s on HTTP 429.
    if hasattr(client, "set_retry_config"):
        client.set_retry_config(session_retry_statuses=[500, 502, 503, 504])
    # Clear instagrapi's per-request delay_range after login so pagination only
    # sleeps once in InstagramReader.request() instead of double-sleeping.
    client.delay_range = []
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
        default=DEFAULT_SCHEDULED_LIMIT,
        help=f"maximum total additions across both collections per run (1-{MAX_SAVES_PER_RUN})",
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
        help="force a complete historical re-scan (clears cached creator/collection catalog)",
    )
    parser.add_argument(
        "--cache-file",
        default="",
        help="path to persistent JSON catalog/collection cache across runs",
    )
    parser.add_argument(
        "--max-scan-pages",
        type=int,
        default=0,
        help="optional proactive page-request budget per run (0 = scan completely in one run)",
    )
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="ignore active IG_COOLDOWN_UNTIL or cached 429 cooldown window",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= MAX_SAVES_PER_RUN:
        raise SafetyStop(f"The per-run limit must be between 1 and {MAX_SAVES_PER_RUN} posts.")
    if args.max_scan_pages < 0:
        raise SafetyStop("--max-scan-pages must be 0 or greater.")

    order_mode = "strict"
    if args.skip_older:
        order_mode = "skip-older"
        print("WARNING: --skip-older leaves historical posts unsaved.", flush=True)
    elif args.allow_older:
        order_mode = "allow-older"
        print("WARNING: --allow-older can put older posts above newer posts.", flush=True)
    check_existing_order = not args.relax_order
    if not check_existing_order:
        print("WARNING: --relax-order permits an existing out-of-order collection.", flush=True)

    cache: Optional[SyncCache] = SyncCache(args.cache_file) if args.cache_file else None
    max_pages: Optional[int] = args.max_scan_pages if args.max_scan_pages > 0 else None

    if not args.ignore_cooldown:
        env_cd = os.environ.get("IG_COOLDOWN_UNTIL")
        active_cd = (
            cache.active_cooldown(env_cooldown=env_cd)
            if cache is not None
            else parse_utc_timestamp(env_cd)
        )
        if active_cd is not None and active_cd > datetime.now(timezone.utc):
            print(
                f"Cooldown active until {active_cd.isoformat()}; skipping run without "
                "contacting Instagram so rate limits recover cleanly.",
                flush=True,
            )
            return

    if cache is not None and args.full_scan:
        print("Clearing cached catalogs (--full-scan requested).", flush=True)
        cache.reset_for_full_rescan()

    try:
        reader = create_client()
        if cache is not None and hasattr(reader, "cache"):
            reader.cache = cache
        if max_pages is not None and hasattr(reader, "max_scan_pages"):
            reader.max_scan_pages = max_pages

        if cache is not None:
            ordered_sources = sorted(
                SOURCES,
                key=lambda u: bool(
                    cache.creator_entry(u).get("feed_complete")
                    and cache.creator_entry(u).get("reels_complete")
                ),
            )
        else:
            ordered_sources = list(SOURCES)
        source = {username: reader.user_posts(username) for username in ordered_sources}
        existing = {
            key: reader.collection(
                key,
                check_order=check_existing_order,
                require_consistent_count=args.apply,
            )
            for key in COLLECTIONS
        }
        plans = build_plans(
            source,
            existing,
            check_existing_order=check_existing_order,
            order_mode=order_mode,
        )

        for key, spec in COLLECTIONS.items():
            print(f"{spec.name}: {len(existing[key])} existing, {len(plans[key])} pending.", flush=True)

        if not args.apply:
            print("Read-only preview: no posts were added.", flush=True)
            return

        if all(len(items) == 0 for items in plans.values()):
            print("Already up to date: no new posts to add.", flush=True)
            return

        added = apply_plans(
            existing,
            plans,
            lambda key: reader.collection(key, check_order=check_existing_order),
            reader.collection_head,
            reader.save,
            args.limit,
            check_existing_order=check_existing_order,
            allow_older=(order_mode == "allow-older"),
            verify_before_apply=False,
            head_check_attempts=3,
            head_retry_delay=5,
            head_check_every=10 if cache is not None else 1,
        )

        for key, spec in COLLECTIONS.items():
            print(
                f"{spec.name}: added and checked {added[key]}, "
                f"remaining from this scan {len(plans[key]) - added[key]}.",
                flush=True,
            )
        print("Both full collections verified after the batch.", flush=True)
    except ScanBudgetReached:
        done_sources = cache.completed_creator_count(SOURCES) if cache is not None else 0
        print(
            f"Paused initial catalog scan cleanly after {args.max_scan_pages} page requests "
            f"({done_sources}/{len(SOURCES)} sources complete) to stay below Instagram HTTP 429 limits. "
            "Progress is saved in cache; next run will resume automatically without adding posts yet.",
            flush=True,
        )
        return
    except RateLimitStop:
        if cache is not None:
            until = cache.set_cooldown(RATE_LIMIT_COOLDOWN_HOURS)
            print(
                f"Saved scan progress and set automatic {RATE_LIMIT_COOLDOWN_HOURS}h cooldown "
                f"until {until.isoformat()} to let the account recover.",
                file=sys.stderr,
                flush=True,
            )
        raise


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except SafetyStop as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(
            f"STOPPED: Instagram access failed ({safe_exception(exc)}); "
            "no automatic retry.",
            file=sys.stderr,
        )
        sys.exit(1)
