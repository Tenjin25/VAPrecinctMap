#!/usr/bin/env python3
"""Audit or apply Hanover-only congressional split corrections to statewide slices."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import geopandas as gpd

import build_va_district_contests_from_crosswalks as builder
from reconcile_va_district_contests import largest_remainder


ROOT = Path(__file__).resolve().parents[1]
CONTESTS = {"president", "us_senate", "governor", "lieutenant_governor", "attorney_general"}
COUNTY = "HANOVER COUNTY"


def index(source: dict) -> dict[str, list[str]]:
    codes: dict[str, list[str]] = defaultdict(list)
    for county, code in source.get("precinct_map", {}):
        codes[county].append(code)
    return codes


def maps(precinct_file: str) -> tuple[dict, dict]:
    precincts = builder.load_precinct_polygons(ROOT / precinct_file)
    districts = gpd.read_file(ROOT / "Data/tl_2024_51_cd119.geojson")
    district_col = builder.pick_district_column(
        districts, ["DISTRICT", "CD119FP", "CD118FP", "district_id", "district"]
    )
    whole = builder.load_whole_congressional_localities(
        ROOT / "Data/tl_2020_51_county20.geojson",
        ROOT / "Data/scv_2021_block_assignments.csv",
        ROOT / "Data/va_2020_block_population.csv",
    )
    old = builder.build_scope_mapping_from_precinct_overlay(
        precincts, districts, district_col, builder.MIN_OVERLAY_SHARE, whole,
    )
    new = {
        "precinct_map": dict(old["precinct_map"]),
        "county_weights": dict(old["county_weights"]),
        "code_weights": old["code_weights"],
    }
    builder.constrain_hanover_congressional_mapping(
        new,
        ROOT / "Data/scv_2021_block_assignments.csv",
        ROOT / "Data/va_2020_block_population.csv",
    )
    return old, new


def contribution(rows: list[dict], source: dict, house_2026: dict | None = None) -> dict[str, dict[str, int]]:
    precinct_index = index(source)
    house_index = index(house_2026) if house_2026 else {}
    matched = defaultdict(lambda: defaultdict(float))
    unmatched = defaultdict(float)
    for row in rows:
        votes = float(row.get("votes") or 0)
        if votes <= 0:
            continue
        party = builder.normalize_party_bucket(row.get("party", ""))
        precinct = row.get("precinct", "")
        code = builder.extract_precinct_code(precinct)
        splits = None
        if code and not builder.is_non_geographic_precinct(precinct):
            if house_2026:
                splits = builder.resolve_precinct_splits(COUNTY, code, house_2026, house_index)
            if not splits:
                splits = builder.resolve_precinct_splits(COUNTY, code, source, precinct_index)
        if splits:
            for district, share in splits:
                matched[party][district] += votes * share
        else:
            unmatched[party] += votes

    for party in ("dem", "rep", "other"):
        district_votes = matched[party]
        weights = builder.normalize_weight_pairs(list(district_votes.items()))
        if not weights:
            weights = source.get("county_weights", {}).get(COUNTY, [])
        for district, share in weights:
            district_votes[district] += unmatched[party] * share
    return {
        party: largest_remainder(
            dict(matched[party]), int(round(sum(matched[party].values())))
        ) for party in ("dem", "rep", "other")
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    output = ROOT / "Data/benchmarks/hanover_congressional_split_audit.json"
    prior_report = json.loads(output.read_text(encoding="utf-8")) if output.exists() else {}
    previously_corrected = {
        entry["file"] for entry in prior_report.get("files", [])
    } if prior_report.get("mode") == "write" else set()
    old_vtd, new_vtd = maps("Data/va_precincts.geojson")
    old_current, new_current = maps("Data/va_precincts_current.geojson")
    old_historical = builder.build_historical_vtd_scope_mappings(
        ROOT / builder.DEFAULT_HISTORICAL_VTD_CROSSWALK,
        {"congressional": old_vtd, "state_house": old_vtd, "state_senate": old_vtd},
    )["congressional"]
    new_historical = builder.build_historical_vtd_scope_mappings(
        ROOT / builder.DEFAULT_HISTORICAL_VTD_CROSSWALK,
        {"congressional": new_vtd, "state_house": new_vtd, "state_senate": new_vtd},
    )["congressional"]
    explicit = builder.build_explicit_precinct_district_overrides(ROOT / "Data/openelections")
    house_2026 = explicit["by_year"][2026]["congressional"]
    by_contest = defaultdict(list)
    for path in builder.active_openelections_csvs(ROOT / "Data/openelections"):
        year = builder.parse_year_from_filename(path)
        for row in builder.preaggregate_csv_rows(path):
            if builder.normalize_locality_key(row.get("county", "")) != COUNTY:
                continue
            classified = builder.classify_office(row.get("office", ""), year)
            if classified and classified[0] == "statewide" and classified[1] in CONTESTS:
                by_contest[(classified[1], year)].append(row)

    report = []
    for (contest, year), rows in sorted(by_contest.items(), key=lambda x: (x[0][1], x[0][0])):
        path = ROOT / "Data/district_contests" / f"congressional_{contest}_{year}.json"
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        if path.name in previously_corrected and not payload["meta"].get("hanover_congressional_split_method"):
            raise ValueError(f"Previously corrected file was rebuilt; audit its new baseline before reapplying: {path}")
        if (payload["meta"].get("block_disaggregated_source")
                or payload["meta"].get("hanover_congressional_split_method")
                or year == 2026):
            continue
        if year <= 2009:
            old_map, new_map = old_historical, new_historical
        elif year <= 2021:
            old_map, new_map = old_vtd, new_vtd
        else:
            old_map, new_map = old_current, new_current
        old = contribution(rows, old_map)
        new = contribution(rows, new_map, house_2026 if year in {2024, 2025} else None)
        changes = {}
        for district in sorted(set().union(*(set(old[p]) | set(new[p]) for p in old)), key=int):
            delta = {party: new[party].get(district, 0) - old[party].get(district, 0)
                     for party in ("dem", "rep", "other")}
            if not any(delta.values()):
                continue
            node = payload["general"]["results"][district]
            before = float(node["margin_pct"])
            if args.write:
                for party, amount in delta.items():
                    node[f"{party}_votes"] += amount
                    if node[f"{party}_votes"] < 0:
                        raise ValueError(f"Negative {party} vote in {path.name} district {district}")
                dem, rep, other = (node[f"{party}_votes"] for party in ("dem", "rep", "other"))
            else:
                dem, rep, other = (node[f"{party}_votes"] + delta[party] for party in ("dem", "rep", "other"))
            total = dem + rep + other
            after = (rep - dem) * 100 / total if total else 0.0
            changes[district] = {"votes": delta, "before_margin_pct": before,
                                 "after_margin_pct": after, "change_pct": after - before}
            if args.write:
                node["total_votes"] = total
                node["margin"] = abs(rep - dem)
                node["margin_pct"] = after
                node["winner"] = "Republican" if rep > dem else "Democratic" if dem > rep else "Tie"
                node["color"] = builder.category_color_for_margin(abs(after), "R" if rep >= dem else "D")
        if changes and args.write:
            payload["meta"]["hanover_congressional_split_method"] = (
                "Official SCV blocks exclude VA-04; 2024-2025 use 2026 House precinct assignments "
                "for matching Hanover precinct codes."
            )
            path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        if changes:
            report.append({"file": path.name, "districts": changes})
    if report:
        output.write_text(json.dumps({"mode": "write" if args.write else "audit", "files": report}, indent=2) + "\n", encoding="utf-8")
    print(f"{'Updated' if args.write else 'Audited'} {len(report)} congressional statewide slices; {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
