"""Ordering and write guards for two independent Instagram collections."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping, Sequence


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


def verify_collection(posts: Sequence[Post]) -> None:
    ids = [post.pk for post in posts]
    if len(ids) != len(set(ids)):
        raise SafetyStop("A collection contains a duplicate; no posts were added.")
    if any(a.taken_at < b.taken_at for a, b in zip(posts, posts[1:])):
        raise SafetyStop("A collection is not newest-first; no posts were added.")


def make_plan(source: Iterable[Post], collection: Sequence[Post]) -> list[Post]:
    """Plan oldest-first additions, provided the caller scanned every source."""
    verify_collection(collection)
    current = {post.pk for post in collection}
    unique: dict[str, Post] = {}
    for post in source:
        old = unique.get(post.pk)
        if old is not None and old.taken_at != post.taken_at:
            raise SafetyStop("A post has conflicting timestamps; no posts were added.")
        unique[post.pk] = post
    missing = [post for post in unique.values() if post.pk not in current]
    if collection and any(post.taken_at < collection[0].taken_at for post in missing):
        raise SafetyStop(
            "A missing historical post would appear above newer posts. "
            "No posts were added; the order needs review."
        )
    return sorted(missing, key=lambda post: (post.taken_at, int(post.pk)))


def apply_plans(
    original: Mapping[str, Sequence[Post]],
    pending: Mapping[str, Sequence[Post]],
    fetch_collection: Callable[[str], list[Post]],
    fetch_head_and_count: Callable[[str], tuple[list[Post], int]],
    save_one: Callable[[str, Post], bool],
    limit: int,
) -> dict[str, int]:
    """Add at most limit items overall and verify *both* collections each time.

    Writes are interleaved oldest first. No unsave/removal is ever performed.
    A failed read-back stops immediately: the preceding write may have taken
    effect, so a later run must read live state before deciding what to do.
    """
    if not 1 <= limit <= 20:
        raise SafetyStop("The per-run limit must be between 1 and 20 writes.")
    if not original or original.keys() != pending.keys():
        raise SafetyStop("Collection plans do not match the requested collections.")
    expected = {key: list(posts) for key, posts in original.items()}
    added = {key: 0 for key in expected}
    for key, posts in expected.items():
        verify_collection(posts)
        if list(fetch_collection(key)) != posts:
            raise SafetyStop("A collection changed during the scan; no posts were added.")

    operations = sorted(
        ((post.taken_at, int(post.pk), key, post)
         for key, posts in pending.items() for post in posts),
        key=lambda item: (item[0], item[1], item[2]),
    )

    def check_heads():
        for key, posts in expected.items():
            head, count = fetch_head_and_count(key)
            if head != posts[:len(head)] or count != len(posts) or (posts and not head):
                raise SafetyStop("A collection changed or could not be verified; stopped immediately.")

    for _, _, key, post in operations[:limit]:
        check_heads()
        posts = expected[key]
        if any(item.pk == post.pk for item in posts):
            raise SafetyStop("A planned post is already present; stopped immediately.")
        if posts and post.taken_at < posts[0].taken_at:
            raise SafetyStop("A post would be added out of order; stopped immediately.")
        if not save_one(key, post):
            raise SafetyStop("Instagram did not confirm the save; stopped immediately.")
        posts.insert(0, post)
        check_heads()
        added[key] += 1

    for key, posts in expected.items():
        if list(fetch_collection(key)) != posts:
            raise SafetyStop("A collection could not be fully verified after additions.")
    return added
