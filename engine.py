"""Ordering and write guards for two independent Instagram collections."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping, Optional, Sequence


class SafetyStop(RuntimeError):
    """Stop when a collection or its order cannot be verified."""


@dataclass(frozen=True)
class Post:
    pk: str
    taken_at: datetime

    def __post_init__(self):
        if not self.pk or not str(self.pk).isdigit():
            raise SafetyStop("A post has an invalid identifier.")
        if self.taken_at.tzinfo is None or self.taken_at.utcoffset() is None:
            raise SafetyStop("A post does not have a timezone-aware timestamp.")
        object.__setattr__(self, "pk", str(self.pk))
        object.__setattr__(self, "taken_at", self.taken_at.astimezone(timezone.utc))


def verify_collection(posts: Sequence[Post], *, check_order: bool = True) -> None:
    ids = [post.pk for post in posts]
    if len(ids) != len(set(ids)):
        raise SafetyStop("A collection contains a duplicate; no posts were added.")
    if check_order:
        for newer, older in zip(posts, posts[1:]):
            if newer.taken_at < older.taken_at:
                raise SafetyStop(
                    f"A collection is not newest-first (post {newer.pk} at "
                    f"{newer.taken_at.isoformat()} is above {older.pk} at "
                    f"{older.taken_at.isoformat()}); no posts were added."
                )


def make_plan(
    source: Iterable[Post],
    collection: Sequence[Post],
    *,
    check_existing_order: bool = True,
    order_mode: str = "strict",
) -> list[Post]:
    """Plan oldest-first additions, provided the caller scanned every source.

    order_mode:
      - 'strict': raise SafetyStop if missing posts are older than collection[0]
      - 'skip-older': skip missing posts older than collection[0]
      - 'allow-older': include missing older posts sorted oldest-first
    """
    if order_mode not in ("strict", "skip-older", "allow-older"):
        raise SafetyStop(f"Unsupported order_mode: {order_mode}")

    verify_collection(collection, check_order=check_existing_order)
    current = {post.pk for post in collection}
    unique: dict[str, Post] = {}
    for post in source:
        old = unique.get(post.pk)
        if old is not None and old.taken_at != post.taken_at:
            raise SafetyStop("A post has conflicting timestamps; no posts were added.")
        unique[post.pk] = post

    missing = [post for post in unique.values() if post.pk not in current]
    if collection and missing:
        newest_saved = collection[0].taken_at
        older_missing = [post for post in missing if post.taken_at < newest_saved]
        if older_missing:
            if order_mode == "strict":
                oldest_straggler = min(p.taken_at for p in older_missing)
                raise SafetyStop(
                    "A missing historical post would appear above newer posts "
                    f"({len(older_missing)} unsaved older post(s), oldest at "
                    f"{oldest_straggler.isoformat()} vs collection head "
                    f"{newest_saved.isoformat()}). Empty the collection for a clean "
                    "backfill, or pass --skip-older or --allow-older."
                )
            if order_mode == "skip-older":
                missing = [post for post in missing if post.taken_at >= newest_saved]

    return sorted(missing, key=lambda post: (post.taken_at, int(post.pk)))


def apply_plans(
    original: Mapping[str, Sequence[Post]],
    pending: Mapping[str, Sequence[Post]],
    fetch_collection: Optional[Callable[[str], list[Post]]],
    fetch_head_and_count: Optional[Callable[[str], tuple[list[Post], int]]],
    save_one: Callable[[str, Post], bool],
    limit: int,
    *,
    check_existing_order: bool = True,
    allow_older: bool = False,
) -> dict[str, int]:
    """Add at most limit items overall oldest-first across collections.

    When fetch_collection / fetch_head_and_count are None (production mode),
    redundant full-collection re-scans and per-item count polls are skipped so
    Instagram's rate limits and cached media counts do not abort valid runs.
    """
    if not 1 <= limit <= 20:
        raise SafetyStop("The per-run limit must be between 1 and 20 writes.")
    if not original or original.keys() != pending.keys():
        raise SafetyStop("Collection plans do not match the requested collections.")

    expected = {key: list(posts) for key, posts in original.items()}
    added = {key: 0 for key in expected}

    for key, posts in expected.items():
        verify_collection(posts, check_order=check_existing_order)
        if fetch_collection is not None and list(fetch_collection(key)) != posts:
            raise SafetyStop("A collection changed during the scan; no posts were added.")

    operations = sorted(
        (
            (post.taken_at, int(post.pk), key, post)
            for key, posts in pending.items()
            for post in posts
        ),
        key=lambda item: (item[0], item[1], item[2]),
    )

    def check_heads():
        if fetch_head_and_count is None:
            return
        for key, posts in expected.items():
            head, count = fetch_head_and_count(key)
            if head != posts[: len(head)] or count != len(posts) or (posts and not head):
                raise SafetyStop(
                    "A collection changed or could not be verified; stopped immediately."
                )

    for _, _, key, post in operations[:limit]:
        check_heads()
        posts = expected[key]
        if any(item.pk == post.pk for item in posts):
            raise SafetyStop("A planned post is already present; stopped immediately.")
        if not allow_older and posts and post.taken_at < posts[0].taken_at:
            raise SafetyStop("A post would be added out of order; stopped immediately.")
        if not save_one(key, post):
            raise SafetyStop("Instagram did not confirm the save; stopped immediately.")
        posts.insert(0, post)
        check_heads()
        added[key] += 1

    if fetch_collection is not None:
        for key, posts in expected.items():
            if list(fetch_collection(key)) != posts:
                raise SafetyStop("A collection could not be fully verified after additions.")

    return added
