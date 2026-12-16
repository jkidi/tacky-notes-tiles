#!/usr/bin/env python3
"""Lists the Geofabrik leaf extracts to build tiles from, for one of the
coverage regions in regions.txt (europe, north-america, central-america,
south-america, australia-oceania -- see README.md "Coverage").

Usage:
    python list_extracts.py <region> [--index-url URL] [--size-threshold-bytes N]
                            [--parts N --part K [--all-out FILE]]

Reads Geofabrik's index-v1(-nogeom).json (default:
https://download.geofabrik.de/index-v1-nogeom.json) and prints one Geofabrik
extract path per line to stdout (e.g. "europe/andorra", no "-latest.osm.pbf"
suffix -- the same format regions.txt itself uses, and what
build-tiles.yml's per-region job downloads
`https://download.geofabrik.de/<path>-latest.osm.pbf` for).

Selection rule
--------------

A direct child of [region] is a candidate when it has an ISO 3166-1 alpha-2
code (`iso3166-1:alpha2` in the index) and its own id has no `/` in it. That
excludes both:

- Geofabrik's overlapping multi-country convenience extracts (e.g. "dach",
  "alps", "britain-and-ireland", "us-midwest") -- these lack an ISO code
  entirely, since they aren't a single country.
- A country's own subdivisions when the index happens to list them as direct
  children of the continent rather than of the country (Geofabrik does this
  for the US: "us/california"'s "parent" is "north-america", not "us", even
  though its id already encodes the "us/" prefix) -- these still carry an ISO
  code (a state-level ISO 3166-2 code, in the US's case) but their id
  contains a "/", which their true parent country's plain id never does.

Each candidate country is listed as-is UNLESS its own `.osm.pbf` extract is
larger than [size_threshold_bytes] (default 1 GB: HTTP HEAD's `Content-Length`
on its `urls.pbf`) -- Poland's ~1.9 GB whole-country extract, for instance,
turns a single ~740 MB-memory, ~21-minute build (see the app repo's phase 5
measurement, before this pipeline moved into its own repo) into a much
riskier multi-hour, multi-GB one. When a country is over the threshold, its
own children take its place, found the same way regardless of which
Geofabrik nesting convention that country uses: every entry whose "parent" is
this country's id, unioned with every entry whose own id starts with
"<country id>/" (see `children_of`). A country over the threshold with no
children found for it either way is kept whole, with a warning on stderr --
there is nothing finer-grained to substitute. A country whose size can't be
learned (Geofabrik still not answering after the retries) is treated as over
the threshold: its children cover the same ground, so one slow lookup doesn't
fail the whole region.

This rule is deliberately just one level deep (country -> its direct
children only, never grandchildren): every region this pipeline covers
bottoms out there already (no country here has a > 1 GB subdivision as of
this writing) and re-measuring recursively adds a lot of complexity for a
case that doesn't currently exist. If that ever changes, re-derive/extend
this rather than assuming a single level is still enough.

Splitting a region into parts
-----------------------------

A big region (Europe, North America) can take longer to download than one
GitHub runner may run, so build-tiles.yml can build it as N parts, each on
its own runner. `--parts N --part K` prints only part K's share of the list:
every Nth extract, starting at the Kth (`split_into_parts`). Taking every Nth
spreads a split country's subdivisions, and the big and small extracts,
across the parts instead of giving one part a whole country.

Every part works out the full list itself, so the parts only cover the
region exactly when they all get the same list. Two things keep that so:

- With more than one part, a country whose size lookup still fails after the
  retries fails the step instead of being treated as big, since another
  part's lookup may have worked and chosen differently. build-region.yml's
  "List this region's extracts" step is one that rerun-failed.yml reruns.
- `--all-out FILE` writes the full, unsplit list, and the deploy job checks
  that every part of a region wrote the same one (it can differ if, say, a
  country crossed the size threshold between a part and a rerun of another).

Territories the selection rule above misses entirely
------------------------------------------------------

A handful of real, inhabited territories have no `iso3166-1:alpha2` code in
Geofabrik's index at all (Kosovo, the Azores, the Isle of Man,
Guernsey/Jersey), so `country_candidates` never picks them up no matter which
region they're nested under. The Canary Islands are Spanish territory but
Geofabrik files them as a child of "africa", not "europe", so even a
hypothetical ISO-code-based match wouldn't place them under the "europe"
region job. `EXTRA_EXTRACTS` below lists these explicitly, by their exact
Geofabrik path, so `main()` can append them to a region's selection
regardless of the ISO-code rule -- see `README.md` "Coverage" for the
reasoning kept in sync with this list.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_INDEX_URL = "https://download.geofabrik.de/index-v1-nogeom.json"
DEFAULT_SIZE_THRESHOLD_BYTES = 1_000_000_000
REQUEST_TIMEOUT_SECONDS = 30

# Geofabrik sometimes stalls for a minute or two: on 2026-10-19 every region's
# first request timed out and the whole build failed. Retry like the
# workflow's own downloads (`curl --retry 5`), waiting longer each time
# (10, 20, 40, 80 s), on timeouts, dropped connections and 429/5xx answers.
RETRY = Retry(
    total=5,
    backoff_factor=5,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET", "HEAD"}),
    raise_on_status=False,
)


def http_session(retry: Retry = RETRY) -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


SESSION = http_session()

# The index fetch is the one request the build can't do without, and it's
# made once, so it can afford to wait out a longer outage: on 2026-11-16 and
# 11-23 it kept failing ("Network is unreachable") for longer than RETRY's
# ~2.5 minutes. This waits ~11 minutes in all between tries (0, 10, 20, 40,
# 80, 160, then 180 s twice), plus up to REQUEST_TIMEOUT_SECONDS per try if
# Geofabrik stalls instead of refusing (~16 minutes at worst). The
# per-country size lookups keep the shorter RETRY, since a failed one only
# costs a split (see select_extracts). backoff_max needs urllib3 2.
# With --parts, a failed size lookup fails the step instead of costing a
# split (see strict_sizes), so those lookups use this patient session too:
# on 2026-12-15 one part's lookup for Latvia gave up after RETRY's tries.
INDEX_RETRY = RETRY.new(total=8, backoff_max=180)
INDEX_SESSION = http_session(INDEX_RETRY)

PropsById = dict[str, dict]

# Extra Geofabrik paths to include for a region beyond what the ISO-code-based
# `country_candidates` rule can ever find on its own (see the module
# docstring's "Territories the selection rule above misses entirely"). Listed
# by exact Geofabrik path (not id), since `region_path` needs a feature's
# `urls.pbf` to derive a path and these features either have no ISO code to
# match on, or (Canary Islands) sit under a different top-level region than
# the one whose coverage they belong to.
EXTRA_EXTRACTS: dict[str, list[str]] = {
    "europe": [
        "europe/kosovo",
        "europe/azores",
        "europe/isle-of-man",
        "europe/guernsey-jersey",
        "africa/canary-islands",
    ],
}


def index_by_id(index_json: dict) -> PropsById:
    """`{id: properties}` for every feature in a parsed index-v1(-nogeom).json
    document."""
    return {feature["properties"]["id"]: feature["properties"] for feature in index_json["features"]}


def region_path(props: dict) -> str:
    """The Geofabrik path (e.g. "europe/poland/mazowieckie") for a feature's
    properties, derived from its own `urls.pbf` download URL rather than by
    walking `parent` links -- the two nesting conventions `children_of`
    documents mean a naive parent-chain join would double up the "us/" prefix
    for a US state (e.g. "us/california"'s parent is "north-america", not
    "us"). The URL's path between the domain and the "-latest.osm.pbf" suffix
    is exactly this pipeline's/regions.txt's path format already, for every
    entry, top-level region or leaf extract alike."""
    pbf_url = props["urls"]["pbf"].removesuffix("-latest.osm.pbf")
    after_domain = pbf_url.split("://", 1)[-1].split("/", 1)[1]
    return after_domain


def country_candidates(region: str, props_by_id: PropsById) -> list[str]:
    """Direct children of [region] that look like a single real country --
    see the module docstring's "Selection rule"."""
    return [
        id_
        for id_, props in props_by_id.items()
        if props.get("parent") == region and props.get("iso3166-1:alpha2") and "/" not in id_
    ]


def children_of(country_id: str, props_by_id: PropsById) -> list[str]:
    """Every entry that's a subdivision of [country_id], under either
    Geofabrik nesting convention (see the module docstring).

    When a country has id-prefixed subdivisions ("us/california"), only those
    count: Geofabrik also files multi-state convenience extracts under the US
    by "parent" ("us-west", "us-south", "us-midwest", "us-northeast",
    "us-pacific"), and those overlap the states entirely. Until 2026-12-16
    they were downloaded alongside every state, a second copy of most of the
    US and the largest files in the build."""
    by_id_prefix = {id_ for id_ in props_by_id if id_.startswith(country_id + "/")}
    if by_id_prefix:
        return sorted(by_id_prefix)
    by_parent = {id_ for id_, props in props_by_id.items() if props.get("parent") == country_id}
    return sorted(by_parent)


def select_extracts(
    region: str,
    props_by_id: PropsById,
    get_size_bytes: Callable[[dict], int],
    size_threshold_bytes: int = DEFAULT_SIZE_THRESHOLD_BYTES,
    extra_extracts: dict[str, list[str]] | None = None,
) -> list[str]:
    """The list of Geofabrik paths to build tiles from for [region] -- see the
    module docstring's "Selection rule". [get_size_bytes] takes a country's
    properties and returns its `.osm.pbf` extract's size in bytes; injected so
    tests never make a real network call. [extra_extracts] (keyed by region,
    see `EXTRA_EXTRACTS`) is appended verbatim -- omitted (the default) so
    existing callers/tests that only care about the ISO-code-based rule are
    unaffected; `main()` passes the real `EXTRA_EXTRACTS`."""
    paths: list[str] = []

    for country_id in sorted(country_candidates(region, props_by_id)):
        props = props_by_id[country_id]
        try:
            size_bytes = get_size_bytes(props)
        except requests.RequestException as error:
            # Geofabrik didn't answer even after retries. Splitting a country
            # covers the same ground, so assume it's big rather than fail the
            # whole region over one size lookup.
            print(f"WARNING: couldn't get {country_id}'s size ({error}) -- treating it as big.", file=sys.stderr)
            size_bytes = None

        if size_bytes is not None and size_bytes <= size_threshold_bytes:
            paths.append(region_path(props))
            continue

        children = children_of(country_id, props_by_id)
        if not children:
            print(
                f"WARNING: {country_id} is {'of unknown size' if size_bytes is None else f'{size_bytes} bytes'} "
                f"(over the {size_threshold_bytes}-byte threshold) but has no listed subdivisions -- keeping it whole.",
                file=sys.stderr,
            )
            paths.append(region_path(props))
            continue

        paths.extend(region_path(props_by_id[child_id]) for child_id in children)

    paths.extend((extra_extracts or {}).get(region, []))

    return paths


class SizeLookupFailed(Exception):
    """A country's size couldn't be learned when the caller can't afford to
    guess (see `strict_sizes`). Deliberately not a RequestException, so
    `select_extracts` doesn't treat it as "assume big"."""


def strict_sizes(get_size_bytes: Callable[[dict], int]) -> Callable[[dict], int]:
    """[get_size_bytes], but a failed lookup raises SizeLookupFailed instead
    of letting `select_extracts` assume the country is big. Used when a region
    is built in parts: every part has to arrive at the same list (see the
    module docstring's "Splitting a region into parts")."""

    def lookup(props: dict) -> int:
        try:
            return get_size_bytes(props)
        except requests.RequestException as error:
            raise SizeLookupFailed(f"couldn't get {props.get('id', '?')}'s size ({error})") from error

    return lookup


def split_into_parts(paths: list[str], parts: int, part: int) -> list[str]:
    """Part [part] (1-based) of [parts]: every [parts]th path, starting at the
    [part]th. Across part = 1..parts, every path lands in exactly one part,
    and the parts' counts differ by at most one."""
    if parts < 1 or not 1 <= part <= parts:
        raise ValueError(f"part must be between 1 and parts ({parts}), got {part}")
    return [path for i, path in enumerate(paths) if i % parts == part - 1]


def fetch_index(index_url: str) -> dict:
    response = INDEX_SESSION.get(index_url, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def http_head_content_length(props: dict, session: requests.Session | None = None) -> int:
    """A real `get_size_bytes` for `select_extracts`: HTTP HEAD's
    `Content-Length` for a country's `urls.pbf` (no body downloaded, just to
    learn its size). [session] defaults to SESSION's shorter retries."""
    session = session or SESSION
    response = session.head(props["urls"]["pbf"], timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=True)
    response.raise_for_status()
    return int(response.headers["Content-Length"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("region", help="A top-level Geofabrik region, e.g. europe (see regions.txt).")
    parser.add_argument("--index-url", default=DEFAULT_INDEX_URL, help=f"Default: {DEFAULT_INDEX_URL}")
    parser.add_argument(
        "--size-threshold-bytes",
        type=int,
        default=DEFAULT_SIZE_THRESHOLD_BYTES,
        help=f"A country extract over this size is replaced by its own children (default {DEFAULT_SIZE_THRESHOLD_BYTES}).",
    )
    parser.add_argument(
        "--parts", type=int, default=1, help="Split the region's list into this many parts (default 1: no split)."
    )
    parser.add_argument("--part", type=int, default=1, help="Which part to print, from 1 to --parts (default 1).")
    parser.add_argument("--all-out", type=Path, help="Also write the full, unsplit list to this file.")
    args = parser.parse_args(argv)
    if args.parts < 1 or not 1 <= args.part <= args.parts:
        parser.error(f"--part must be between 1 and --parts ({args.parts}), got {args.part}")

    props_by_id = index_by_id(fetch_index(args.index_url))
    if args.region not in props_by_id:
        print(f"ERROR: {args.region!r} is not a known Geofabrik region id.", file=sys.stderr)
        return 1

    if args.parts > 1:
        # A failed lookup would fail the step, so wait out an outage as
        # patiently as the index fetch does.
        get_size_bytes = strict_sizes(lambda props: http_head_content_length(props, INDEX_SESSION))
    else:
        get_size_bytes = http_head_content_length
    try:
        paths = select_extracts(args.region, props_by_id, get_size_bytes, args.size_threshold_bytes, EXTRA_EXTRACTS)
    except SizeLookupFailed as error:
        print(f"ERROR: {error}. With --parts, every part must choose the same extracts, so not guessing.", file=sys.stderr)
        return 1

    if args.all_out is not None:
        args.all_out.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")

    for path in split_into_parts(paths, args.parts, args.part):
        print(path)

    return 0


if __name__ == "__main__":
    sys.exit(main())
