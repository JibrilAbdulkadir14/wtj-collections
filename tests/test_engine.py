import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Post, SafetyStop, apply_plans, make_plan
from runner import COLLECTIONS, COMMON_SOURCES, SOURCES, InstagramReader, build_plans, main


START = datetime(2020, 1, 1, tzinfo=timezone.utc)


def post(i):
    return Post(str(i), START + timedelta(days=i))


class PlannerTests(unittest.TestCase):
    def test_target_ids_and_exact_seven_and_six_sources(self):
        self.assertEqual(COLLECTIONS["fam"].collection_id, "3648173652018010")
        self.assertEqual(COLLECTIONS["wtj"].collection_id, "1978231660259865")
        self.assertEqual(set(COMMON_SOURCES), {
            "aliazaita", "yoniekoto", "yonisarchives", "whatsthejuicepod",
            "irisradoizaita", "brendatienluu",
        })
        self.assertEqual(set(COLLECTIONS["fam"].sources), set(COMMON_SOURCES) | {"thecarolinalifestyle"})
        self.assertEqual(set(COLLECTIONS["wtj"].sources), set(COMMON_SOURCES))

    def test_both_plans_are_chronological_deduplicated_and_exclude_carolina(self):
        scans = {username: [] for username in SOURCES}
        scans["aliazaita"] = [post(5), post(1)]
        scans["yoniekoto"] = [post(2), post(5)]
        scans["brendatienluu"] = [post(3)]
        scans["thecarolinalifestyle"] = [post(4)]
        plans = build_plans(scans, {"fam": [], "wtj": []})
        self.assertEqual(plans["fam"], [post(1), post(2), post(3), post(4), post(5)])
        self.assertEqual(plans["wtj"], [post(1), post(2), post(3), post(5)])

    def test_shared_post_is_included_if_also_on_an_allowed_account(self):
        scans = {username: [] for username in SOURCES}
        scans["aliazaita"] = [post(2)]
        scans["thecarolinalifestyle"] = [post(1), post(2)]
        plans = build_plans(scans, {"fam": [], "wtj": []})
        self.assertEqual(plans["fam"], [post(1), post(2)])
        self.assertEqual(plans["wtj"], [post(2)])

    def test_partial_batches_resume_until_both_collections_are_complete(self):
        scans = {username: [] for username in SOURCES}
        scans["aliazaita"] = [post(4), post(1), post(2)]
        scans["thecarolinalifestyle"] = [post(3)]
        state = {"fam": [], "wtj": []}
        for _ in range(4):
            plans = build_plans(scans, state)
            def read(key):
                return list(state[key])
            def head(key):
                return list(state[key][:2]), len(state[key])
            def save(key, item):
                state[key].insert(0, item)
                return True
            apply_plans({k: list(v) for k, v in state.items()}, plans, read, head, save, 2)
        self.assertEqual(state["fam"], [post(4), post(3), post(2), post(1)])
        self.assertEqual(state["wtj"], [post(4), post(2), post(1)])
        self.assertEqual(build_plans(scans, state), {"fam": [], "wtj": []})

    def test_missing_source_or_collection_stops_before_planning(self):
        scans = {username: [] for username in SOURCES}
        del scans["brendatienluu"]
        with self.assertRaises(SafetyStop):
            build_plans(scans, {"fam": [], "wtj": []})
        scans["brendatienluu"] = []
        with self.assertRaises(SafetyStop):
            build_plans(scans, {"fam": []})

    def test_existing_items_are_preserved_and_duplicates_are_skipped(self):
        self.assertEqual(make_plan([post(5), post(3), post(4), post(3)], [post(2), post(1)]),
                         [post(3), post(4), post(5)])

    def test_missing_historical_post_stops_instead_of_breaking_order(self):
        with self.assertRaises(SafetyStop):
            make_plan([post(1), post(2), post(3)], [post(2)])

    def test_existing_out_of_order_collection_stops(self):
        with self.assertRaises(SafetyStop):
            make_plan([post(3)], [post(1), post(2)])

    def test_conflicting_duplicate_timestamps_stop(self):
        with self.assertRaises(SafetyStop):
            make_plan([post(2), Post("2", START)], [])

    def test_timestamp_must_be_timezone_aware(self):
        with self.assertRaises(SafetyStop):
            Post("1", datetime(2020, 1, 1))

    def test_interleaved_writes_preserve_order_and_use_one_overall_limit(self):
        state = {"fam": [post(1)], "wtj": [post(1)]}
        pending = {"fam": [post(2), post(3)], "wtj": [post(2), post(4)]}
        calls = []
        def read(key):
            return list(state[key])
        def head(key):
            return list(state[key][:2]), len(state[key])
        def save(key, item):
            calls.append((key, item))
            state[key].insert(0, item)
            return True
        result = apply_plans({key: list(value) for key, value in state.items()}, pending,
                             read, head, save, 3)
        self.assertEqual(result, {"fam": 2, "wtj": 1})
        self.assertEqual(calls, [("fam", post(2)), ("wtj", post(2)), ("fam", post(3))])
        self.assertEqual(state["fam"], [post(3), post(2), post(1)])
        self.assertEqual(state["wtj"], [post(2), post(1)])

    def test_change_to_either_collection_before_first_write_stops(self):
        original = {"fam": [post(1)], "wtj": [post(1)]}
        writes = []
        with self.assertRaises(SafetyStop):
            apply_plans(original, {"fam": [post(2)], "wtj": []},
                        lambda key: [post(3), post(1)] if key == "wtj" else [post(1)],
                        lambda key: ([], 0), lambda key, item: writes.append((key, item)), 1)
        self.assertEqual(writes, [])

    def test_unverified_save_is_never_retried(self):
        calls = []
        original = {"fam": [post(1)], "wtj": []}
        def save(key, item):
            calls.append((key, item))
            return True
        with self.assertRaises(SafetyStop):
            apply_plans(original, {"fam": [post(2)], "wtj": []},
                        lambda key: list(original[key]),
                        lambda key: (list(original[key]), len(original[key])), save, 1)
        self.assertEqual(calls, [("fam", post(2))])

    def test_writing_to_one_collection_cannot_silently_change_the_other(self):
        state = {"fam": [post(1)], "wtj": [post(1)]}
        original = {key: list(value) for key, value in state.items()}
        def save(key, item):
            state[key].insert(0, item)
            state["wtj"].clear()  # Simulate an unexpected cross-collection side effect.
            return True
        with self.assertRaises(SafetyStop):
            apply_plans(original, {"fam": [post(2)], "wtj": []},
                        lambda key: list(state[key]),
                        lambda key: (list(state[key]), len(state[key])), save, 1)

    def test_final_full_read_detects_a_hidden_change(self):
        state = {"fam": [post(2), post(1)], "wtj": []}
        original = {key: list(value) for key, value in state.items()}
        calls = {"fam": 0, "wtj": 0}
        def read(key):
            calls[key] += 1
            if key == "fam" and calls[key] == 2:
                return [post(3), post(2), post(9)]
            return list(state[key])
        def save(key, item):
            state[key].insert(0, item)
            return True
        with self.assertRaises(SafetyStop):
            apply_plans(original, {"fam": [post(3)], "wtj": []}, read,
                        lambda key: (list(state[key][:2]), len(state[key])), save, 1)

    def test_repeating_a_pagination_cursor_stops(self):
        reader = InstagramReader(None, None)
        with self.assertRaises(SafetyStop):
            list(reader.pages(lambda cursor: ([1], "same-cursor", True)))

    def test_missing_next_page_stops(self):
        reader = InstagramReader(None, None)
        with self.assertRaises(SafetyStop):
            list(reader.pages(lambda cursor: ([1], "", True)))

    def test_cursor_is_followed_when_more_available_is_absent(self):
        reader = InstagramReader(None, None)
        visited = []
        def page(cursor):
            visited.append(cursor)
            return ([1], "next", None) if not cursor else ([2], "", None)
        self.assertEqual(list(reader.pages(page)), [[1], [2]])
        self.assertEqual(visited, ["", "next"])

    def test_missing_page_items_stops_instead_of_being_an_empty_page(self):
        reader = InstagramReader(None, None)
        with self.assertRaises(SafetyStop):
            list(reader.pages(lambda cursor: (None, "", False)))

    def test_persistent_collection_count_mismatch_stops_before_writes(self):
        reader = InstagramReader(None)
        family_id = COLLECTIONS["fam"].collection_id
        metadata = {family_id: {"collection_media_count": 2}}
        with patch.object(reader, "verify_collections_exist", return_value=metadata):
            with patch.object(reader, "collection_page", return_value=([{"pk": "1", "taken_at": int(post(1).taken_at.timestamp())}], "", False)):
                with self.assertRaises(SafetyStop):
                    reader.collection("fam", require_consistent_count=True)

    def test_stale_collection_count_may_settle_before_writes(self):
        reader = InstagramReader(None)
        family_id = COLLECTIONS["fam"].collection_id
        initial = {family_id: {"collection_media_count": 2}}
        refreshed = {family_id: {"collection_media_count": 1}}
        with patch.object(reader, "verify_collections_exist", side_effect=[initial, refreshed]):
            with patch.object(reader, "collection_page", return_value=([{"pk": "1", "taken_at": int(post(1).taken_at.timestamp())}], "", False)):
                self.assertEqual(reader.collection("fam", require_consistent_count=True), [post(1)])

    def test_source_feed_and_reels_follow_all_cursors_without_more_flags(self):
        def item(i):
            return {"pk": str(i), "taken_at": int(post(i).taken_at.timestamp())}
        class Client:
            def private_request(self, endpoint, **kwargs):
                if endpoint.startswith("users/"):
                    return {"user": {"pk": "42"}}
                if endpoint.startswith("feed/user/"):
                    if kwargs["params"].get("max_id"):
                        return {"items": [item(1)]}
                    return {"items": [item(3)], "next_max_id": "feed-next"}
                if endpoint == "clips/user/":
                    if kwargs["data"].get("max_id"):
                        return {"items": [{"media": item(2)}], "paging_info": {}}
                    return {"items": [{"media": item(4)}], "paging_info": {"max_id": "clip-next"}}
                raise AssertionError(endpoint)
        with patch("runner.time.sleep"):
            with redirect_stdout(StringIO()):
                result = InstagramReader(Client()).user_posts("aliazaita")
        self.assertEqual({p.pk for p in result}, {"1", "2", "3", "4"})

    def test_nonempty_collections_do_not_cut_off_a_backfill(self):
        class Reader:
            def __init__(self):
                self.scanned = []
            def user_posts(self, username):
                self.scanned.append(username)
                return [post(1), post(50), post(100)] if username == "aliazaita" else []
            def collection(self, key, check_order=True, require_consistent_count=False):
                return [post(1)]
        reader = Reader()
        with patch("runner.create_client", return_value=reader):
            output = StringIO()
            with redirect_stdout(output):
                main([])
        self.assertEqual(reader.scanned, list(SOURCES))
        self.assertIn("WTJ and Fam 💙: 1 existing, 2 pending.", output.getvalue())
        self.assertIn("WTJ 🧃💙: 1 existing, 2 pending.", output.getvalue())

    def test_main_apply_verifies_both_targets_and_final_contents(self):
        class Reader:
            def __init__(self):
                self.state = {"fam": [post(1)], "wtj": [post(1)]}
                self.full_reads = []
                self.head_reads = []
                self.saved = []
            def user_posts(self, username):
                return [post(1), post(2)] if username == "aliazaita" else []
            def collection(self, key, check_order=True, require_consistent_count=False):
                self.full_reads.append(key)
                return list(self.state[key])
            def collection_head(self, key):
                self.head_reads.append(key)
                return list(self.state[key]), None
            def save(self, key, item):
                self.saved.append((key, item))
                self.state[key].insert(0, item)
                return True
        reader = Reader()
        with patch("runner.create_client", return_value=reader), redirect_stdout(StringIO()):
            main(["--apply", "--limit", "1"])
        self.assertEqual(reader.saved, [("fam", post(2))])
        self.assertEqual(reader.full_reads, ["fam", "wtj", "fam", "wtj"])
        self.assertEqual(reader.head_reads, ["fam", "wtj", "fam", "wtj"])

    def test_stale_head_is_rechecked_without_trusting_cached_counts(self):
        state = {"fam": [post(1)], "wtj": [post(1)]}
        original = {key: list(value) for key, value in state.items()}
        seen_after_save = []
        def head(key):
            if key == "fam" and len(state[key]) == 2:
                seen_after_save.append(True)
                if len(seen_after_save) == 1:
                    return [post(1)], None  # stale page, not evidence of failure yet
            return list(state[key]), None
        def save(key, item):
            state[key].insert(0, item)
            return True
        result = apply_plans(original, {"fam": [post(2)], "wtj": []},
                             lambda key: list(state[key]), head, save, 1,
                             verify_before_apply=False, head_check_attempts=2)
        self.assertEqual(result, {"fam": 1, "wtj": 0})
        self.assertEqual(len(seen_after_save), 2)

    def test_head_mismatch_after_write_stops_before_the_next_write(self):
        original = {"fam": [post(1)], "wtj": [post(1)]}
        writes = []
        def save(key, item):
            writes.append((key, item))
            return True
        with self.assertRaises(SafetyStop):
            apply_plans(original, {"fam": [post(2), post(3)], "wtj": []},
                        None, lambda key: (list(original[key]), None), save, 2,
                        verify_before_apply=False, head_check_attempts=2)
        self.assertEqual(writes, [("fam", post(2))])


if __name__ == "__main__":
    unittest.main()
