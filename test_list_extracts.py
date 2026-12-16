"""Unit tests for list_extracts.py. Uses a small, hand-built fixture standing
in for Geofabrik's real index-v1-nogeom.json -- never a real network call
(the retry tests talk to a local server only).
Run with:

    python -m unittest test_list_extracts.py
"""

import io
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import list_extracts as le  # noqa: E402


def _props(id_, parent=None, iso=None, path=None):
    """A minimal feature-properties dict, shaped like one entry of Geofabrik's
    index-v1-nogeom.json (see list_extracts.py's module docstring)."""
    p = {"id": id_, "urls": {"pbf": f"https://download.geofabrik.de/{path or id_}-latest.osm.pbf"}}
    if parent is not None:
        p["parent"] = parent
    if iso is not None:
        p["iso3166-1:alpha2"] = [iso]
    return p


# A small fixture mixing both Geofabrik nesting conventions:
# - "europe" has ordinary countries (poland: parent-based subdivisions) and a
#   multi-country convenience extract with no ISO code ("dach").
# - "north-america" has a country whose subdivisions are flattened directly
#   under the continent with an id-prefix convention ("us/california" etc,
#   parent "north-america", not "us").
FIXTURE_PROPS_BY_ID = {
    "europe": _props("europe"),
    "poland": _props("poland", parent="europe", iso="PL", path="europe/poland"),
    "mazowieckie": _props("mazowieckie", parent="poland", path="europe/poland/mazowieckie"),
    "malopolskie": _props("malopolskie", parent="poland", path="europe/poland/malopolskie"),
    "andorra": _props("andorra", parent="europe", iso="AD", path="europe/andorra"),
    "dach": _props("dach", parent="europe", path="europe/dach"),
    "north-america": _props("north-america"),
    "us": _props("us", parent="north-america", iso="US", path="north-america/us"),
    "us/california": _props("us/california", parent="north-america", path="north-america/us/california"),
    "us/nevada": _props("us/nevada", parent="north-america", path="north-america/us/nevada"),
    "us-midwest": _props("us-midwest", parent="north-america", path="north-america/us-midwest"),
    # Geofabrik really files its multi-state extracts under "us" by parent,
    # overlapping the id-prefixed states.
    "us-west": _props("us-west", parent="us", path="north-america/us-west"),
    "canada": _props("canada", parent="north-america", iso="CA", path="north-america/canada"),
}

SIZES = {
    "poland": 2_101_321_402,
    "andorra": 3_487_221,
    "us": 12_167_171_310,
    "canada": 6_501_385_076,
}


def _size_from_fixture(props: dict) -> int:
    return SIZES[props["id"]]


class RegionPathTest(unittest.TestCase):
    def test_ordinary_nested_country(self):
        self.assertEqual(le.region_path(FIXTURE_PROPS_BY_ID["mazowieckie"]), "europe/poland/mazowieckie")

    def test_id_prefixed_subdivision(self):
        self.assertEqual(le.region_path(FIXTURE_PROPS_BY_ID["us/california"]), "north-america/us/california")

    def test_top_level_region(self):
        self.assertEqual(le.region_path(FIXTURE_PROPS_BY_ID["europe"]), "europe")


class CountryCandidatesTest(unittest.TestCase):
    def test_excludes_extracts_without_an_iso_code(self):
        candidates = le.country_candidates("europe", FIXTURE_PROPS_BY_ID)
        self.assertIn("poland", candidates)
        self.assertIn("andorra", candidates)
        self.assertNotIn("dach", candidates)

    def test_excludes_id_prefixed_subdivisions_even_with_an_iso_code(self):
        candidates = le.country_candidates("north-america", FIXTURE_PROPS_BY_ID)
        self.assertIn("us", candidates)
        self.assertIn("canada", candidates)
        self.assertNotIn("us/california", candidates)
        self.assertNotIn("us-midwest", candidates)


class ChildrenOfTest(unittest.TestCase):
    def test_parent_based_children(self):
        self.assertEqual(le.children_of("poland", FIXTURE_PROPS_BY_ID), ["malopolskie", "mazowieckie"])

    def test_id_prefix_based_children(self):
        self.assertEqual(le.children_of("us", FIXTURE_PROPS_BY_ID), ["us/california", "us/nevada"])

    def test_multi_state_extracts_filed_by_parent_are_left_out_when_states_exist(self):
        self.assertNotIn("us-west", le.children_of("us", FIXTURE_PROPS_BY_ID))

    def test_no_children_for_a_country_with_none_listed(self):
        self.assertEqual(le.children_of("andorra", FIXTURE_PROPS_BY_ID), [])


class SelectExtractsTest(unittest.TestCase):
    def test_small_country_is_kept_whole(self):
        paths = le.select_extracts("europe", {"europe": FIXTURE_PROPS_BY_ID["europe"], "andorra": FIXTURE_PROPS_BY_ID["andorra"]}, _size_from_fixture)
        self.assertEqual(paths, ["europe/andorra"])

    def test_big_country_is_replaced_by_its_children(self):
        subset = {k: FIXTURE_PROPS_BY_ID[k] for k in ["europe", "poland", "mazowieckie", "malopolskie"]}
        paths = le.select_extracts("europe", subset, _size_from_fixture)
        self.assertEqual(sorted(paths), ["europe/poland/malopolskie", "europe/poland/mazowieckie"])

    def test_convenience_extract_without_iso_is_never_selected(self):
        paths = le.select_extracts("europe", FIXTURE_PROPS_BY_ID, _size_from_fixture)
        self.assertNotIn("europe/dach", paths)

    def test_id_prefixed_big_country_is_replaced_by_its_children(self):
        subset = {k: FIXTURE_PROPS_BY_ID[k] for k in ["north-america", "us", "us/california", "us/nevada"]}
        paths = le.select_extracts("north-america", subset, _size_from_fixture)
        self.assertEqual(sorted(paths), ["north-america/us/california", "north-america/us/nevada"])

    def test_big_country_with_no_children_is_kept_whole_with_a_warning(self):
        subset = {"north-america": FIXTURE_PROPS_BY_ID["north-america"], "canada": FIXTURE_PROPS_BY_ID["canada"]}
        paths = le.select_extracts("north-america", subset, _size_from_fixture)
        self.assertEqual(paths, ["north-america/canada"])

    def test_threshold_is_configurable(self):
        # Andorra (3.5MB) is "big" relative to a 1KB threshold.
        subset = {"europe": FIXTURE_PROPS_BY_ID["europe"], "andorra": FIXTURE_PROPS_BY_ID["andorra"]}
        paths = le.select_extracts("europe", subset, _size_from_fixture, size_threshold_bytes=1_000)
        # No children listed for andorra -> kept whole despite being "big".
        self.assertEqual(paths, ["europe/andorra"])

    def test_a_country_whose_size_lookup_fails_is_split_rather_than_failing_the_region(self):
        def size_or_timeout(props):
            if props["id"] == "poland":
                raise le.requests.ConnectionError("Read timed out")
            return _size_from_fixture(props)

        subset = {k: FIXTURE_PROPS_BY_ID[k] for k in ["europe", "poland", "mazowieckie", "malopolskie", "andorra"]}
        with mock.patch("sys.stderr"):
            paths = le.select_extracts("europe", subset, size_or_timeout, size_threshold_bytes=10_000_000_000)
        self.assertEqual(sorted(paths), ["europe/andorra", "europe/poland/malopolskie", "europe/poland/mazowieckie"])

    def test_a_country_whose_size_lookup_fails_and_has_no_children_is_kept_whole(self):
        def timeout(props):
            raise le.requests.ConnectionError("Read timed out")

        subset = {"europe": FIXTURE_PROPS_BY_ID["europe"], "andorra": FIXTURE_PROPS_BY_ID["andorra"]}
        with mock.patch("sys.stderr"):
            paths = le.select_extracts("europe", subset, timeout)
        self.assertEqual(paths, ["europe/andorra"])

    def test_full_fixture_end_to_end(self):
        europe_paths = le.select_extracts("europe", FIXTURE_PROPS_BY_ID, _size_from_fixture)
        self.assertEqual(
            sorted(europe_paths),
            ["europe/andorra", "europe/poland/malopolskie", "europe/poland/mazowieckie"],
        )

        na_paths = le.select_extracts("north-america", FIXTURE_PROPS_BY_ID, _size_from_fixture)
        self.assertEqual(
            sorted(na_paths),
            ["north-america/canada", "north-america/us/california", "north-america/us/nevada"],
        )

    def test_extra_extracts_is_omitted_by_default(self):
        # Callers who don't pass extra_extracts (e.g. every other test above)
        # get exactly the ISO-code-based selection, unaffected by the real
        # EXTRA_EXTRACTS constant.
        paths = le.select_extracts("europe", FIXTURE_PROPS_BY_ID, _size_from_fixture)
        self.assertNotIn("europe/kosovo", paths)

    def test_extra_extracts_are_appended_for_their_region(self):
        paths = le.select_extracts(
            "europe",
            {"europe": FIXTURE_PROPS_BY_ID["europe"], "andorra": FIXTURE_PROPS_BY_ID["andorra"]},
            _size_from_fixture,
            extra_extracts={"europe": ["europe/kosovo", "europe/azores"]},
        )
        self.assertEqual(paths, ["europe/andorra", "europe/kosovo", "europe/azores"])

    def test_extra_extracts_for_a_different_region_are_not_appended(self):
        paths = le.select_extracts(
            "north-america",
            {"north-america": FIXTURE_PROPS_BY_ID["north-america"], "canada": FIXTURE_PROPS_BY_ID["canada"]},
            _size_from_fixture,
            extra_extracts={"europe": ["europe/kosovo"]},
        )
        self.assertEqual(paths, ["north-america/canada"])

    def test_the_real_extra_extracts_constant_covers_the_known_iso_code_gap_territories(self):
        paths = le.select_extracts(
            "europe",
            {"europe": FIXTURE_PROPS_BY_ID["europe"], "andorra": FIXTURE_PROPS_BY_ID["andorra"]},
            _size_from_fixture,
            extra_extracts=le.EXTRA_EXTRACTS,
        )
        for expected in [
            "europe/kosovo",
            "europe/azores",
            "europe/isle-of-man",
            "europe/guernsey-jersey",
            "africa/canary-islands",
        ]:
            self.assertIn(expected, paths)


class SplitIntoPartsTest(unittest.TestCase):
    PATHS = [f"europe/country-{i:02d}" for i in range(10)]

    def test_every_path_lands_in_exactly_one_part(self):
        for parts in (1, 2, 3, 4):
            with self.subTest(parts=parts):
                split = [le.split_into_parts(self.PATHS, parts, k) for k in range(1, parts + 1)]
                self.assertEqual(sorted(p for part in split for p in part), self.PATHS)
                sizes = [len(part) for part in split]
                self.assertLessEqual(max(sizes) - min(sizes), 1)

    def test_one_part_is_the_whole_list_in_order(self):
        self.assertEqual(le.split_into_parts(self.PATHS, 1, 1), self.PATHS)

    def test_neighbouring_extracts_go_to_different_parts(self):
        # A split country's subdivisions sit next to each other in the list,
        # so taking every Nth spreads them across the parts.
        self.assertEqual(
            le.split_into_parts(self.PATHS, 3, 1),
            ["europe/country-00", "europe/country-03", "europe/country-06", "europe/country-09"],
        )
        self.assertEqual(
            le.split_into_parts(self.PATHS, 3, 2), ["europe/country-01", "europe/country-04", "europe/country-07"]
        )

    def test_rejects_a_part_out_of_range(self):
        for parts, part in ((3, 0), (3, 4), (0, 1)):
            with self.subTest(parts=parts, part=part), self.assertRaises(ValueError):
                le.split_into_parts(self.PATHS, parts, part)


def _timeout(_props):
    raise le.requests.Timeout("stalled")


class StrictSizesTest(unittest.TestCase):
    def test_a_failed_lookup_raises_instead_of_assuming_big(self):
        with self.assertRaises(le.SizeLookupFailed):
            le.select_extracts("europe", FIXTURE_PROPS_BY_ID, le.strict_sizes(_timeout))

    def test_a_working_lookup_is_unchanged(self):
        self.assertEqual(
            le.select_extracts("europe", FIXTURE_PROPS_BY_ID, le.strict_sizes(_size_from_fixture)),
            le.select_extracts("europe", FIXTURE_PROPS_BY_ID, _size_from_fixture),
        )


class MainPartsTest(unittest.TestCase):
    def run_main(self, argv, head):
        out = io.StringIO()
        index = {"features": [{"properties": props} for props in FIXTURE_PROPS_BY_ID.values()]}
        sessions = []

        def fake_head(props, session=None):
            sessions.append(session)
            return head(props)

        with mock.patch.object(le, "fetch_index", return_value=index), mock.patch.object(
            le, "http_head_content_length", side_effect=fake_head
        ), mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            code = le.main(argv)
        self.sessions = sessions
        return code, out.getvalue().split()

    def test_with_parts_size_lookups_use_the_patient_session(self):
        self.run_main(["europe", "--parts", "3", "--part", "1"], _size_from_fixture)
        self.assertTrue(self.sessions)
        self.assertTrue(all(session is le.INDEX_SESSION for session in self.sessions))

    def test_without_parts_size_lookups_use_the_default_session(self):
        self.run_main(["europe"], _size_from_fixture)
        self.assertTrue(self.sessions)
        self.assertTrue(all(session is None for session in self.sessions))

    def test_parts_together_cover_the_whole_list_and_all_out_writes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            all_out = Path(tmp) / "all.txt"
            code, whole = self.run_main(["north-america"], _size_from_fixture)
            self.assertEqual(code, 0)
            printed = []
            for k in (1, 2, 3):
                code, part = self.run_main(
                    ["north-america", "--parts", "3", "--part", str(k), "--all-out", str(all_out)],
                    _size_from_fixture,
                )
                self.assertEqual(code, 0)
                self.assertEqual(all_out.read_text(encoding="utf-8").split(), whole)
                printed.extend(part)
            self.assertEqual(sorted(printed), sorted(whole))

    def test_with_parts_a_failed_size_lookup_fails_the_step(self):
        code, printed = self.run_main(["europe", "--parts", "3", "--part", "1"], _timeout)
        self.assertEqual(code, 1)
        self.assertEqual(printed, [])

    def test_without_parts_a_failed_size_lookup_still_splits_the_country(self):
        code, printed = self.run_main(["europe"], _timeout)
        self.assertEqual(code, 0)
        self.assertIn("europe/poland/mazowieckie", printed)


class IndexByIdTest(unittest.TestCase):
    def test_parses_a_geojson_style_index(self):
        index_json = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": _props("andorra", parent="europe", iso="AD", path="europe/andorra")}
            ],
        }
        result = le.index_by_id(index_json)
        self.assertEqual(list(result.keys()), ["andorra"])
        self.assertEqual(result["andorra"]["id"], "andorra")


class RetryTest(unittest.TestCase):
    """Geofabrik stalling or failing for a moment doesn't fail the build."""

    def serve(self, failures, stalls=0):
        """A local server answering HEAD and GET with 503 [failures] times, then
        200; the first [stalls] requests first hang for a second."""
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self, body):
                calls.append(self.command)
                if len(calls) <= stalls:
                    time.sleep(1)
                if len(calls) <= failures:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "1234" if not body else str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_HEAD(self):
                self.answer(None)

            def do_GET(self):
                self.answer(b'{"features": []}')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # No waiting between retries in a test.
        for name, retry in (("SESSION", le.RETRY), ("INDEX_SESSION", le.INDEX_RETRY)):
            patcher = mock.patch.object(le, name, le.http_session(retry.new(backoff_factor=0)))
            patcher.start()
            self.addCleanup(patcher.stop)
        return f"http://127.0.0.1:{server.server_address[1]}/x", calls

    def test_head_retries_until_geofabrik_answers(self):
        url, calls = self.serve(failures=2)
        self.assertEqual(le.http_head_content_length({"urls": {"pbf": url}}), 1234)
        self.assertEqual(calls, ["HEAD", "HEAD", "HEAD"])

    def test_head_with_the_index_session_outlasts_an_outage_the_default_would_not(self):
        url, calls = self.serve(failures=le.RETRY.total + 1)
        self.assertEqual(le.http_head_content_length({"urls": {"pbf": url}}, le.INDEX_SESSION), 1234)
        self.assertEqual(len(calls), le.RETRY.total + 2)

    def test_index_download_retries_until_geofabrik_answers(self):
        url, calls = self.serve(failures=2)
        self.assertEqual(le.fetch_index(url), {"features": []})
        self.assertEqual(len(calls), 3)

    def test_index_download_outlasts_an_outage_the_size_lookups_would_not(self):
        # On 2026-11-16 and 11-23 the index fetch kept failing ("Network is
        # unreachable") for longer than the size lookups' ~2.5 min of retries.
        self.assertGreater(le.INDEX_RETRY.total, le.RETRY.total)
        url, calls = self.serve(failures=le.INDEX_RETRY.total)
        self.assertEqual(le.fetch_index(url), {"features": []})
        self.assertEqual(len(calls), le.INDEX_RETRY.total + 1)

    def test_index_download_gives_up_eventually(self):
        url, calls = self.serve(failures=100)
        with self.assertRaises(le.requests.HTTPError):
            le.fetch_index(url)
        self.assertEqual(len(calls), le.INDEX_RETRY.total + 1)

    def test_index_download_waits_about_eleven_minutes_between_tries(self):
        retry, waits = le.INDEX_RETRY, []
        for _ in range(retry.total):
            retry = retry.increment(method="GET", url="/", error=ConnectionError())
            waits.append(retry.get_backoff_time())
        self.assertEqual(waits, [0, 10, 20, 40, 80, 160, 180, 180])

    def test_gives_up_after_five_retries(self):
        url, calls = self.serve(failures=100)
        with self.assertRaises(le.requests.HTTPError):
            le.http_head_content_length({"urls": {"pbf": url}})
        self.assertEqual(len(calls), 6)

    def test_retries_a_request_that_stalls_past_the_timeout(self):
        url, calls = self.serve(failures=0, stalls=1)
        with mock.patch.object(le, "REQUEST_TIMEOUT_SECONDS", 0.3):
            self.assertEqual(le.http_head_content_length({"urls": {"pbf": url}}), 1234)
        self.assertEqual(calls, ["HEAD", "HEAD"])


if __name__ == "__main__":
    unittest.main()
