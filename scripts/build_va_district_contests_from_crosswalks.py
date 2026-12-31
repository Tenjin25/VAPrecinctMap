#!/usr/bin/env python3
"""
Build district-contest layers for VA from OpenElections precinct CSVs + Census block crosswalks.

Outputs:
- Data/district_contests/<scope>_<contest_type>_<year>.json
- Data/district_contests/manifest.json
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

try:
    import geopandas as gpd
except ImportError as exc:
    raise SystemExit("Missing dependency: geopandas. Install it in your active environment first.") from exc


SCOPES = ("congressional", "state_house", "state_senate")
STATEWIDE_CONTESTS = ("president", "us_senate", "governor", "lieutenant_governor", "attorney_general")
DISTRICT_CONTESTS = ("us_house", "state_house", "state_senate")
ALL_CONTESTS = set(STATEWIDE_CONTESTS) | set(DISTRICT_CONTESTS)
# NCPrecinctMap precinct-candidate rule: redistribute each party's unmatched
# votes using that party's geographic precinct distribution in the locality.
# County-wide turnout/VAP weights remain the fallback when a party has no
# matched geographic votes.
PARTY_FALLBACK_BLEND = 1.00
PARTY_FALLBACK_BLEND_CONGRESSIONAL = 1.00
MIN_OVERLAY_SHARE = 0.001  # NCPrecinctMap rule: discard sub-0.1% geometry slivers.
CONGRESSIONAL_PARTY_BLEND_BY_COUNTY: dict[str, float] = {}
STATE_HOUSE_PARTY_BLEND_BY_COUNTY: dict[str, float] = {}
STATE_SENATE_PARTY_BLEND_BY_COUNTY: dict[str, float] = {}

DEFAULT_MARGIN_TARGETS_CSV = "Data/benchmarks/district_margin_targets.csv"
DEFAULT_RESULT_OVERRIDES_CSV = "Data/benchmarks/district_result_overrides.csv"
DEFAULT_HISTORICAL_VTD_CROSSWALK = "Data/vtd00_to_vtd20_block_crosswalk.csv"
DEFAULT_OFFICIAL_BLOCK_ASSIGNMENTS = "Data/scv_2021_block_assignments.csv"
DEFAULT_BLOCK_VAP = "Data/va_2020_block_population.csv"
HISTORICAL_VTD_MAX_YEAR = 2009
ASSIGN_MEMBER_VTD = "BlockAssign_ST51_VA_VTD.txt"
ASSIGN_MEMBER_CD = "BlockAssign_ST51_VA_CD.txt"
ASSIGN_MEMBER_SLDL = "BlockAssign_ST51_VA_SLDL.txt"
ASSIGN_MEMBER_SLDU = "BlockAssign_ST51_VA_SLDU.txt"


def active_openelections_csvs(openelections_root: Path) -> list[Path]:
    """Return source CSVs, excluding superseded multi-office snapshots.

    Single-office historical files can legitimately share an election date, so
    only multi-office exports are governed by the conversion manifest.
    """
    all_csvs = sorted(openelections_root.rglob("*.csv"))
    manifest_path = openelections_root / "manifest.json"
    if not manifest_path.exists():
        return all_csvs

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    active_multi_office_names = {
        Path(str(entry.get("output_file", ""))).name
        for entry in manifest.get("files", [])
        if "__multi_office__" in Path(str(entry.get("output_file", ""))).name
    }
    return [
        path
        for path in all_csvs
        if "__multi_office__" not in path.name or path.name in active_multi_office_names
    ]


def preaggregate_csv_rows(csv_path: Path) -> list[dict[str, str]]:
    """Collapse identical precinct/candidate rows before crosswalk allocation."""
    totals: dict[tuple[str, str, str, str, str], float] = defaultdict(float)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            try:
                votes = float(row.get("votes") or 0)
            except ValueError:
                votes = 0.0
            if votes <= 0:
                continue
            key = tuple((row.get(field) or "").strip() for field in ("office", "county", "precinct", "party", "candidate"))
            totals[key] += votes

    return [
        {
            "office": office,
            "county": county,
            "precinct": precinct,
            "party": party,
            "candidate": candidate,
            "votes": str(votes),
        }
        for (office, county, precinct, party, candidate), votes in sorted(totals.items())
    ]


def find_member(zip_path: Path, suffix: str) -> str:
    with zipfile.ZipFile(zip_path, "r") as zf:
        matches = [m for m in zf.namelist() if m.endswith(suffix)]
    if not matches:
        raise FileNotFoundError(f"No zip member ending with {suffix!r} in {zip_path}")
    return matches[0]


def normalize_precinct_code(raw: str) -> str:
    s = (raw or "").strip().upper()
    if not s:
        return ""
    s = re.sub(r"[^A-Z0-9.\-]", "", s)
    if re.fullmatch(r"\d+", s):
        return str(int(s))
    return s


def extract_precinct_code(precinct_raw: str) -> str:
    p = (precinct_raw or "").strip().upper()
    if not p:
        return ""
    if " - " in p:
        token = p.split(" - ", 1)[0].strip()
    else:
        token = re.split(r"[_\s]+", p, maxsplit=1)[0].strip()
    return normalize_precinct_code(token)


def normalize_district_id(raw: str) -> str:
    s = (raw or "").strip().upper()
    if not s:
        return ""
    s = re.sub(r"[^A-Z0-9\-]", "", s)
    if re.fullmatch(r"\d+", s):
        return str(int(s))
    return s


def normalize_party_bucket(party: str) -> str:
    p = (party or "").strip().upper()
    if p.startswith("DEM"):
        return "dem"
    if p.startswith("REP"):
        return "rep"
    return "other"


def normalize_office_text(office: str) -> str:
    return re.sub(r"[^A-Z0-9 ]+", "", (office or "").upper()).strip()


def classify_office(office: str, year: int) -> tuple[str, str, str | None] | None:
    norm = normalize_office_text(office)
    raw_u = (office or "").upper()
    if norm == "PRESIDENT":
        return ("statewide", "president", None)
    if norm in {"US SENATE", "U S SENATE", "MEMBER UNITED STATES SENATE"}:
        return ("statewide", "us_senate", None)
    if norm == "GOVERNOR":
        return ("statewide", "governor", None)
    if norm == "LIEUTENANT GOVERNOR":
        return ("statewide", "lieutenant_governor", None)
    if norm == "ATTORNEY GENERAL":
        return ("statewide", "attorney_general", None)

    m_us_house = re.search(r"MEMBER,\s*HOUSE OF REPRESENTATIVES\s*\((\d+)(?:ST|ND|RD|TH)\s+DISTRICT\)", raw_u)
    if m_us_house:
        return ("district", "us_house", str(int(m_us_house.group(1))))

    m_house = re.search(r"MEMBER,\s*HOUSE OF DELEGATES\s*\((\d+)(?:ST|ND|RD|TH)\s+DISTRICT\)", raw_u)
    if m_house and year in {2023, 2025, 2026}:
        return ("district", "state_house", str(int(m_house.group(1))))

    m_sen = re.search(r"MEMBER,\s*SENATE OF VIRGINIA\s*\((\d+)(?:ST|ND|RD|TH)\s+DISTRICT\)", raw_u)
    if m_sen and year in {2023, 2025, 2026}:
        return ("district", "state_senate", str(int(m_sen.group(1))))

    return None


def is_non_geographic_precinct(precinct_raw: str) -> bool:
    p = (precinct_raw or "").upper()
    tokens = (
        "ABSENTEE",
        "PROVISIONAL",
        "MAIL",
        "CURBSIDE",
        "ONE STOP",
        "OS ",
        "OS-",
    )
    return bool(re.search(r"\bEARLY\b", p)) or any(t in p for t in tokens)


def normalize_locality_key(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "").strip()).upper()
    if not s:
        return ""
    m_city_of = re.match(r"^CITY OF\s+(.+)$", s)
    if m_city_of:
        return f"{m_city_of.group(1).strip()} CITY"
    return s


def normalize_openelections_locality_key(raw: str, year: int | None = None) -> str:
    text = (raw or "").strip()
    if year == 2025:
        text = text.replace("&", " AND ")
    return normalize_locality_key(text)


def canonical_locality_from_census(name20: str, namelsad20: str) -> str:
    value = normalize_locality_key(namelsad20) or normalize_locality_key(name20)
    if not value:
        return ""
    m = re.match(r"^(.+?)\s+(COUNTY|CITY|TOWN)$", value)
    if m:
        return f"{m.group(1).strip()} {m.group(2)}"
    return value


def locality_aliases(canonical: str) -> set[str]:
    aliases = {normalize_locality_key(canonical)}
    m = re.match(r"^(.+?)\s+(COUNTY|CITY|TOWN)$", normalize_locality_key(canonical))
    if m:
        base = m.group(1).strip()
        suffix = m.group(2)
        aliases.add(base)
        aliases.add(f"{base} {suffix}")
        if suffix == "CITY":
            aliases.add(f"CITY OF {base}")
    return {a for a in aliases if a}


def build_locality_alias_map(county_geojson: Path) -> dict[str, str]:
    counties = gpd.read_file(county_geojson)
    alias_to_targets: dict[str, set[str]] = {}
    for _, row in counties.iterrows():
        canonical = canonical_locality_from_census(
            str(row.get("NAME20", "")),
            str(row.get("NAMELSAD20", "")),
        )
        if not canonical:
            continue
        for alias in locality_aliases(canonical):
            alias_to_targets.setdefault(alias, set()).add(canonical)
    return {
        alias: next(iter(targets))
        for alias, targets in alias_to_targets.items()
        if len(targets) == 1
    }


def canonicalize_locality(raw: str, locality_alias_map: dict[str, str], year: int | None = None) -> str:
    key = normalize_openelections_locality_key(raw, year)
    if not key:
        return ""
    return locality_alias_map.get(key, key)


def load_county_name_map(county_geojson: Path) -> dict[str, str]:
    counties = gpd.read_file(county_geojson)
    out: dict[str, str] = {}
    for _, row in counties.iterrows():
        county_fp = str(row.get("COUNTYFP20", "")).strip().zfill(3)
        county_name = canonical_locality_from_census(
            str(row.get("NAME20", "")),
            str(row.get("NAMELSAD20", "")),
        )
        if county_fp and county_name:
            out[county_fp] = county_name
    return out


def load_whole_congressional_localities(
    county_geojson: Path, official_assignments_csv: Path, block_vap_csv: Path
) -> dict[str, str]:
    """Use the reconciliation rule to identify localities wholly in one CD."""
    county_names = load_county_name_map(county_geojson)
    assignments = pd.read_csv(
        official_assignments_csv,
        dtype={"block_geoid20": str, "cd": str},
        usecols=["block_geoid20", "cd"],
    )
    vap = pd.read_csv(
        block_vap_csv,
        dtype={"block_geoid20": str},
        usecols=["block_geoid20", "voting_age_population_2020"],
    )
    blocks = assignments.merge(vap, on="block_geoid20", how="left")
    blocks["county_fp"] = blocks["block_geoid20"].str.slice(2, 5)
    blocks["district"] = blocks["cd"].map(normalize_district_id)
    blocks["vap"] = pd.to_numeric(blocks["voting_age_population_2020"], errors="coerce").fillna(0)
    grouped = blocks.groupby(["county_fp", "district"], as_index=False)["vap"].sum()
    totals = grouped.groupby("county_fp")["vap"].transform("sum")
    whole = grouped[(totals > 0) & (grouped["vap"] / totals >= 0.999)]
    return {
        county_names[row.county_fp]: row.district
        for row in whole.itertuples(index=False)
        if row.county_fp in county_names and row.district
    }


def constrain_hanover_congressional_mapping(
    mapping: dict[str, dict], official_assignments_csv: Path, block_vap_csv: Path,
) -> None:
    """Remove district-overlay slivers outside Hanover's official CDs."""
    assignments = pd.read_csv(
        official_assignments_csv, dtype=str, usecols=["block_geoid20", "cd"],
    )
    vap = pd.read_csv(
        block_vap_csv, dtype={"block_geoid20": str},
        usecols=["block_geoid20", "voting_age_population_2020"],
    )
    hanover = assignments[assignments["block_geoid20"].str.startswith("51085")]
    hanover = hanover.merge(vap, on="block_geoid20", how="left")
    hanover["vap"] = pd.to_numeric(
        hanover["voting_age_population_2020"], errors="coerce"
    ).fillna(0)
    allowed = {
        normalize_district_id(district)
        for district, total in hanover.groupby("cd")["vap"].sum().items()
        if total > 0
    }
    if allowed != {"1", "5"}:
        raise ValueError(f"Unexpected official Hanover congressional districts: {allowed}")

    for (county, code), splits in list(mapping["precinct_map"].items()):
        if county != "HANOVER COUNTY":
            continue
        kept = [(district, share) for district, share in splits if district in allowed]
        if not kept:
            raise ValueError(f"Hanover precinct {code} has no official congressional district")
        mapping["precinct_map"][(county, code)] = normalize_weight_pairs(kept)
    if "HANOVER COUNTY" in mapping["county_weights"]:
        mapping["county_weights"]["HANOVER COUNTY"] = normalize_weight_pairs(
            [(district, share) for district, share in mapping["county_weights"]["HANOVER COUNTY"]
             if district in allowed]
        )


def load_block_weights(tabblock_zip: Path) -> pd.DataFrame:
    shp = find_member(tabblock_zip, ".shp")
    uri = f"zip://{tabblock_zip.resolve().as_posix()}!{shp}"
    blocks = gpd.read_file(uri, ignore_geometry=True)
    cols = set(blocks.columns)
    if {"GEOID20", "ALAND20", "AWATER20"}.issubset(cols):
        geoid_col, aland_col, awater_col = "GEOID20", "ALAND20", "AWATER20"
    elif {"GEOID10", "ALAND10", "AWATER10"}.issubset(cols):
        geoid_col, aland_col, awater_col = "GEOID10", "ALAND10", "AWATER10"
    elif {"GEOID", "ALAND", "AWATER"}.issubset(cols):
        geoid_col, aland_col, awater_col = "GEOID", "ALAND", "AWATER"
    else:
        raise ValueError(
            "Expected tabblock columns for either 2020 (GEOID20/ALAND20/AWATER20) "
            "or 2010-era (GEOID10/ALAND10/AWATER10 or GEOID/ALAND/AWATER)."
        )

    w = blocks[[geoid_col, aland_col, awater_col]].copy()
    w["BLOCKID"] = w[geoid_col].astype(str).str.strip()
    w["weight"] = pd.to_numeric(w[aland_col], errors="coerce").fillna(0) + pd.to_numeric(w[awater_col], errors="coerce").fillna(0)
    w["weight"] = w["weight"].where(w["weight"] > 0, 1.0)
    return w[["BLOCKID", "weight"]]


def load_assign_df(assign_zip: Path, member_name: str, keep_county: bool) -> pd.DataFrame:
    with zipfile.ZipFile(assign_zip, "r") as zf:
        with zf.open(member_name) as f:
            df = pd.read_csv(f, sep="|", dtype=str)
    if "BLOCKID" not in df.columns or "DISTRICT" not in df.columns:
        raise ValueError(f"Expected BLOCKID and DISTRICT in {member_name}")
    df["BLOCKID"] = df["BLOCKID"].astype(str).str.strip()
    df["DISTRICT"] = df["DISTRICT"].astype(str).str.strip()
    if keep_county:
        if "COUNTYFP" not in df.columns:
            raise ValueError(f"Expected COUNTYFP in {member_name}")
        df["COUNTYFP"] = df["COUNTYFP"].astype(str).str.strip().str.zfill(3)
        return df[["BLOCKID", "COUNTYFP", "DISTRICT"]]
    return df[["BLOCKID", "DISTRICT"]]


def load_vtd_polygons(vtd_zip: Path) -> gpd.GeoDataFrame:
    shp = find_member(vtd_zip, ".shp")
    uri = f"zip://{vtd_zip.resolve().as_posix()}!{shp}"
    vtd = gpd.read_file(uri)
    if "COUNTYFP20" not in vtd.columns or "VTDST20" not in vtd.columns:
        raise ValueError("Expected COUNTYFP20 and VTDST20 in VTD polygons")
    if vtd.crs is None:
        vtd = vtd.set_crs(epsg=4269, allow_override=True)
    out = vtd[["COUNTYFP20", "VTDST20", "geometry"]].copy()
    out["COUNTYFP20"] = out["COUNTYFP20"].astype(str).str.strip().str.zfill(3)
    out["VTDST20"] = out["VTDST20"].astype(str).str.strip()
    return out


def load_precinct_polygons(precinct_geojson: Path) -> gpd.GeoDataFrame:
    precincts = gpd.read_file(precinct_geojson)
    required = {"county_nam", "prec_id", "geometry"}
    missing = required - set(precincts.columns)
    if missing:
        raise ValueError(f"Missing expected precinct columns: {sorted(missing)}")
    if precincts.crs is None:
        precincts = precincts.set_crs(epsg=4326, allow_override=True)
    out = precincts[["county_nam", "prec_id", "geometry"]].copy()
    out["county_nam"] = out["county_nam"].astype(str).str.strip().str.upper()
    out["prec_id"] = out["prec_id"].astype(str).map(normalize_precinct_code)
    out = out[(out["county_nam"] != "") & (out["prec_id"] != "")]
    return out


def pick_district_column(gdf: gpd.GeoDataFrame, candidates: list[str]) -> str:
    for col in candidates:
        if col in gdf.columns:
            return col
    raise ValueError(f"None of district columns found: {candidates}")


def build_scope_mapping_from_overlay(
    vtd_polys: gpd.GeoDataFrame,
    district_polys: gpd.GeoDataFrame,
    district_col: str,
    county_name_by_fp: dict[str, str],
    minimum_share: float = MIN_OVERLAY_SHARE,
) -> dict[str, dict]:
    if district_polys.crs is None:
        district_polys = district_polys.set_crs(vtd_polys.crs, allow_override=True)
    if vtd_polys.crs != district_polys.crs:
        district_polys = district_polys.to_crs(vtd_polys.crs)

    vtd_proj = vtd_polys.to_crs(epsg=3857)
    dst_proj = district_polys[[district_col, "geometry"]].to_crs(epsg=3857)
    inter = gpd.overlay(
        vtd_proj[["COUNTYFP20", "VTDST20", "geometry"]],
        dst_proj,
        how="intersection",
    )
    if inter.empty:
        raise ValueError(f"No intersections found between VTDs and districts ({district_col})")

    inter["weight"] = inter.geometry.area
    inter = inter[inter["weight"] > 0]

    grouped = (
        inter.groupby(["COUNTYFP20", "VTDST20", district_col], as_index=False)["weight"]
        .sum()
    )
    grouped["total_weight"] = grouped.groupby(["COUNTYFP20", "VTDST20"])["weight"].transform("sum")
    grouped["share"] = grouped["weight"] / grouped["total_weight"]
    grouped = grouped[grouped["share"] >= float(minimum_share)].copy()

    mapping: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    county_weights: dict[str, list[tuple[str, float]]] = defaultdict(list)
    code_weights: dict[tuple[str, str], float] = {}

    for _, row in grouped.iterrows():
        county_fp = str(row["COUNTYFP20"]).zfill(3)
        county_name = county_name_by_fp.get(county_fp, county_fp).upper()
        prec_code = normalize_precinct_code(str(row["VTDST20"]))
        district_id = normalize_district_id(str(row[district_col]))
        share = float(row["share"])
        if not county_name or not prec_code or not district_id or share <= 0:
            continue
        mapping[(county_name, prec_code)].append((district_id, share))
        key = (county_name, prec_code)
        code_weights[key] = max(code_weights.get(key, 0.0), float(row["total_weight"]))

    for key, vals in list(mapping.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del mapping[key]
            continue
        mapping[key] = [(d, v / s) for d, v in vals]

    county_grouped = (
        inter.groupby(["COUNTYFP20", district_col], as_index=False)["weight"]
        .sum()
    )
    county_grouped["county_total_weight"] = county_grouped.groupby(["COUNTYFP20"])["weight"].transform("sum")
    county_grouped["share"] = county_grouped["weight"] / county_grouped["county_total_weight"]
    county_grouped = county_grouped[county_grouped["share"] >= float(minimum_share)].copy()

    for _, row in county_grouped.iterrows():
        county_fp = str(row["COUNTYFP20"]).zfill(3)
        county_name = county_name_by_fp.get(county_fp, county_fp).upper()
        district_id = normalize_district_id(str(row[district_col]))
        share = float(row["share"])
        if not county_name or not district_id or share <= 0:
            continue
        county_weights[county_name].append((district_id, share))

    for county, vals in list(county_weights.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del county_weights[county]
            continue
        county_weights[county] = [(d, v / s) for d, v in vals]

    return {
        "precinct_map": mapping,
        "county_weights": county_weights,
        "code_weights": code_weights,
    }


def build_scope_mapping_from_precinct_overlay(
    precinct_polys: gpd.GeoDataFrame,
    district_polys: gpd.GeoDataFrame,
    district_col: str,
    minimum_share: float = MIN_OVERLAY_SHARE,
    whole_locality_districts: dict[str, str] | None = None,
) -> dict[str, dict]:
    if district_polys.crs is None:
        district_polys = district_polys.set_crs(precinct_polys.crs, allow_override=True)
    if precinct_polys.crs != district_polys.crs:
        district_polys = district_polys.to_crs(precinct_polys.crs)

    prec_proj = precinct_polys.to_crs(epsg=3857)
    dst_proj = district_polys[[district_col, "geometry"]].to_crs(epsg=3857)
    inter = gpd.overlay(
        prec_proj[["county_nam", "prec_id", "geometry"]],
        dst_proj,
        how="intersection",
    )
    if inter.empty:
        raise ValueError(f"No intersections found between precincts and districts ({district_col})")

    inter["weight"] = inter.geometry.area
    inter = inter[inter["weight"] > 0]

    grouped = (
        inter.groupby(["county_nam", "prec_id", district_col], as_index=False)["weight"]
        .sum()
    )
    grouped["total_weight"] = grouped.groupby(["county_nam", "prec_id"])["weight"].transform("sum")
    grouped["share"] = grouped["weight"] / grouped["total_weight"]
    grouped = grouped[grouped["share"] >= float(minimum_share)].copy()

    mapping: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    county_weights: dict[str, list[tuple[str, float]]] = defaultdict(list)
    code_weights: dict[tuple[str, str], float] = {}

    for _, row in grouped.iterrows():
        county_name = str(row["county_nam"]).strip().upper()
        prec_code = normalize_precinct_code(str(row["prec_id"]))
        district_id = normalize_district_id(str(row[district_col]))
        share = float(row["share"])
        if not county_name or not prec_code or not district_id or share <= 0:
            continue
        mapping[(county_name, prec_code)].append((district_id, share))
        key = (county_name, prec_code)
        code_weights[key] = max(code_weights.get(key, 0.0), float(row["total_weight"]))

    for key, vals in list(mapping.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del mapping[key]
            continue
        mapping[key] = [(d, v / s) for d, v in vals]

    # A displayed polygon can cross a district line by a small amount even when
    # the official block assignment places the entire locality in one district.
    for (county, code), vals in list(mapping.items()):
        whole_district = (whole_locality_districts or {}).get(county)
        if whole_district and vals != [(whole_district, 1.0)]:
            mapping[(county, code)] = [(whole_district, 1.0)]

    county_grouped = (
        inter.groupby(["county_nam", district_col], as_index=False)["weight"]
        .sum()
    )
    county_grouped["county_total_weight"] = county_grouped.groupby(["county_nam"])["weight"].transform("sum")
    county_grouped["share"] = county_grouped["weight"] / county_grouped["county_total_weight"]
    county_grouped = county_grouped[county_grouped["share"] >= float(minimum_share)].copy()

    for _, row in county_grouped.iterrows():
        county_name = str(row["county_nam"]).strip().upper()
        district_id = normalize_district_id(str(row[district_col]))
        share = float(row["share"])
        if not county_name or not district_id or share <= 0:
            continue
        county_weights[county_name].append((district_id, share))

    for county, vals in list(county_weights.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del county_weights[county]
            continue
        county_weights[county] = [(d, v / s) for d, v in vals]

    for county, district in (whole_locality_districts or {}).items():
        if county in county_weights:
            county_weights[county] = [(district, 1.0)]

    return {
        "precinct_map": mapping,
        "county_weights": county_weights,
        "code_weights": code_weights,
    }


def build_scope_mapping(
    weights: pd.DataFrame,
    vtd_df: pd.DataFrame,
    target_df: pd.DataFrame,
    county_name_by_fp: dict[str, str],
) -> dict[str, dict]:
    # Join block -> VTD and block -> target district, then weight by block area.
    merged = vtd_df.merge(target_df, on="BLOCKID", suffixes=("_VTD", "_DST"))
    merged = merged.merge(weights, on="BLOCKID", how="left")
    merged["weight"] = merged["weight"].fillna(1.0)

    grouped = (
        merged.groupby(["COUNTYFP", "DISTRICT_VTD", "DISTRICT_DST"], as_index=False)["weight"]
        .sum()
    )
    grouped["total_weight"] = grouped.groupby(["COUNTYFP", "DISTRICT_VTD"])["weight"].transform("sum")
    grouped["share"] = grouped["weight"] / grouped["total_weight"]

    mapping: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    county_weights: dict[str, list[tuple[str, float]]] = defaultdict(list)
    code_weights: dict[tuple[str, str], float] = {}
    for _, row in grouped.iterrows():
        county_fp = str(row["COUNTYFP"]).zfill(3)
        county_name = county_name_by_fp.get(county_fp, county_fp).upper()
        prec_code = normalize_precinct_code(str(row["DISTRICT_VTD"]))
        district_id = normalize_district_id(str(row["DISTRICT_DST"]))
        share = float(row["share"])
        if not county_name or not prec_code or not district_id or share <= 0:
            continue
        mapping[(county_name, prec_code)].append((district_id, share))
        key = (county_name, prec_code)
        code_weights[key] = max(code_weights.get(key, 0.0), float(row["total_weight"]))

    # Normalize any floating drift so each precinct sums to exactly 1.
    for key, vals in list(mapping.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del mapping[key]
            continue
        mapping[key] = [(d, v / s) for d, v in vals]

    county_grouped = (
        merged.groupby(["COUNTYFP", "DISTRICT_DST"], as_index=False)["weight"]
        .sum()
    )
    county_grouped["county_total_weight"] = county_grouped.groupby(["COUNTYFP"])["weight"].transform("sum")
    county_grouped["share"] = county_grouped["weight"] / county_grouped["county_total_weight"]

    for _, row in county_grouped.iterrows():
        county_fp = str(row["COUNTYFP"]).zfill(3)
        county_name = county_name_by_fp.get(county_fp, county_fp).upper()
        district_id = normalize_district_id(str(row["DISTRICT_DST"]))
        share = float(row["share"])
        if not county_name or not district_id or share <= 0:
            continue
        county_weights[county_name].append((district_id, share))

    for county, vals in list(county_weights.items()):
        s = sum(v for _, v in vals)
        if s <= 0:
            del county_weights[county]
            continue
        county_weights[county] = [(d, v / s) for d, v in vals]

    return {
        "precinct_map": mapping,
        "county_weights": county_weights,
        "code_weights": code_weights,
    }


def build_all_scope_mappings(
    assign_zip: Path,
    tabblock_zip: Path,
    county_geojson: Path,
    vtd_zip: Path,
    precinct_geojson: Path,
    congressional_geojson: Path,
    state_house_geojson: Path,
    state_senate_geojson: Path,
    mapping_source: str = "overlay",
    minimum_overlay_share: float = MIN_OVERLAY_SHARE,
    official_assignments_csv: Path = Path(DEFAULT_OFFICIAL_BLOCK_ASSIGNMENTS),
    block_vap_csv: Path = Path(DEFAULT_BLOCK_VAP),
) -> dict[str, dict]:
    mapping_source = (mapping_source or "overlay").strip().lower()

    def build_overlay() -> dict[str, dict]:
        # Build mappings from displayed district geometries over displayed precinct
        # polygons, so contest precinct IDs align with the rendered map lines.
        precinct_polys = load_precinct_polygons(precinct_geojson)
        cd_polys = gpd.read_file(congressional_geojson)
        cd_col = pick_district_column(cd_polys, ["DISTRICT", "CD119FP", "CD118FP", "district_id", "district"])
        whole_congressional_localities = load_whole_congressional_localities(
            county_geojson, official_assignments_csv, block_vap_csv
        )
        congressional_map = build_scope_mapping_from_precinct_overlay(
            precinct_polys, cd_polys, cd_col, minimum_overlay_share,
            whole_congressional_localities,
        )
        constrain_hanover_congressional_mapping(
            congressional_map, official_assignments_csv, block_vap_csv,
        )
        sldl_polys = gpd.read_file(state_house_geojson)
        sldu_polys = gpd.read_file(state_senate_geojson)
        sldl_col = pick_district_column(sldl_polys, ["SLDLST", "DISTRICT", "district_id", "district"])
        sldu_col = pick_district_column(sldu_polys, ["SLDUST", "DISTRICT", "district_id", "district"])
        return {
            "congressional": congressional_map,
            "state_house": build_scope_mapping_from_precinct_overlay(
                precinct_polys, sldl_polys, sldl_col, minimum_overlay_share
            ),
            "state_senate": build_scope_mapping_from_precinct_overlay(
                precinct_polys, sldu_polys, sldu_col, minimum_overlay_share
            ),
        }

    def build_blockassign() -> dict[str, dict]:
        county_names = load_county_name_map(county_geojson)
        weights = load_block_weights(tabblock_zip)
        vtd_df = load_assign_df(assign_zip, ASSIGN_MEMBER_VTD, keep_county=True)
        cd_df = load_assign_df(assign_zip, ASSIGN_MEMBER_CD, keep_county=False)
        sldl_df = load_assign_df(assign_zip, ASSIGN_MEMBER_SLDL, keep_county=False)
        sldu_df = load_assign_df(assign_zip, ASSIGN_MEMBER_SLDU, keep_county=False)
        return {
            "congressional": build_scope_mapping(weights, vtd_df, cd_df, county_names),
            "state_house": build_scope_mapping(weights, vtd_df, sldl_df, county_names),
            "state_senate": build_scope_mapping(weights, vtd_df, sldu_df, county_names),
        }

    if mapping_source == "overlay":
        return build_overlay()
    if mapping_source == "blockassign":
        return build_blockassign()
    if mapping_source == "auto":
        try:
            return build_blockassign()
        except (FileNotFoundError, ValueError, KeyError) as exc:
            print(f"WARNING: Falling back to overlay mappings: {exc}")
            return build_overlay()
    raise ValueError(f"Unsupported mapping_source: {mapping_source!r}")


def build_current_legislative_mappings(
    current_precinct_geojson: Path,
    state_house_geojson: Path,
    state_senate_geojson: Path,
    minimum_overlay_share: float,
) -> dict[str, dict]:
    """Map precincts created after 2025 to the unchanged legislative plan."""
    precincts = load_precinct_polygons(current_precinct_geojson)
    out = {}
    for scope, path, candidates in (
        ("state_house", state_house_geojson, ["SLDLST", "DISTRICT", "district_id", "district"]),
        ("state_senate", state_senate_geojson, ["SLDUST", "DISTRICT", "district_id", "district"]),
    ):
        districts = gpd.read_file(path)
        column = pick_district_column(districts, candidates)
        out[scope] = build_scope_mapping_from_precinct_overlay(
            precincts, districts, column, minimum_overlay_share
        )
    return out


def load_district_margin_targets(csv_path: Path) -> dict[tuple[str, str, int, str], float]:
    if not csv_path.exists():
        print(f"INFO: No district margin benchmark file at {csv_path}; continuing without manual anchors.")
        return {}

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        required = {"scope", "contest_type", "year", "district", "target_margin_pct"}
        header = set(reader.fieldnames or [])
        missing = required - header
        if missing:
            raise ValueError(f"Missing required columns in {csv_path}: {sorted(missing)}")

        out: dict[tuple[str, str, int, str], float] = {}
        for row_num, row in enumerate(reader, start=2):
            scope = (row.get("scope") or "").strip().lower()
            contest_type = (row.get("contest_type") or "").strip().lower()
            year_raw = (row.get("year") or "").strip()
            district = normalize_district_id((row.get("district") or "").strip())
            margin_raw = (row.get("target_margin_pct") or "").strip()

            if not scope and not contest_type and not year_raw and not district and not margin_raw:
                continue
            if not scope or not contest_type or not year_raw or not district or not margin_raw:
                raise ValueError(f"Incomplete benchmark row at {csv_path}:{row_num}")
            if scope not in SCOPES:
                raise ValueError(f"Invalid scope {scope!r} at {csv_path}:{row_num}")
            if contest_type not in ALL_CONTESTS:
                raise ValueError(f"Invalid contest_type {contest_type!r} at {csv_path}:{row_num}")
            try:
                year = int(year_raw)
            except ValueError as exc:
                raise ValueError(f"Invalid year {year_raw!r} at {csv_path}:{row_num}") from exc
            try:
                target_margin_pct = float(margin_raw)
            except ValueError as exc:
                raise ValueError(f"Invalid target_margin_pct {margin_raw!r} at {csv_path}:{row_num}") from exc

            out[(scope, contest_type, year, district)] = target_margin_pct

    print(f"Loaded {len(out)} district margin benchmarks from {csv_path}")
    return out


def load_district_result_overrides(csv_path: Path) -> dict[tuple[str, str, int, str], dict]:
    if not csv_path.exists():
        print(f"INFO: No district result override file at {csv_path}; continuing without exact overrides.")
        return {}

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        required = {"scope", "contest_type", "year", "district", "dem_votes", "rep_votes", "other_votes"}
        header = set(reader.fieldnames or [])
        missing = required - header
        if missing:
            raise ValueError(f"Missing required columns in {csv_path}: {sorted(missing)}")

        out: dict[tuple[str, str, int, str], dict] = {}
        for row_num, row in enumerate(reader, start=2):
            scope = (row.get("scope") or "").strip().lower()
            contest_type = (row.get("contest_type") or "").strip().lower()
            year_raw = (row.get("year") or "").strip()
            district = normalize_district_id((row.get("district") or "").strip())
            dem_raw = (row.get("dem_votes") or "").strip()
            rep_raw = (row.get("rep_votes") or "").strip()
            other_raw = (row.get("other_votes") or "").strip()

            if not scope and not contest_type and not year_raw and not district and not dem_raw and not rep_raw and not other_raw:
                continue
            if not scope or not contest_type or not year_raw or not district:
                raise ValueError(f"Incomplete result override row at {csv_path}:{row_num}")
            if scope not in SCOPES:
                raise ValueError(f"Invalid scope {scope!r} at {csv_path}:{row_num}")
            if contest_type not in ALL_CONTESTS:
                raise ValueError(f"Invalid contest_type {contest_type!r} at {csv_path}:{row_num}")
            try:
                year = int(year_raw)
            except ValueError as exc:
                raise ValueError(f"Invalid year {year_raw!r} at {csv_path}:{row_num}") from exc
            try:
                dem_votes = float(dem_raw)
                rep_votes = float(rep_raw)
                other_votes = float(other_raw)
            except ValueError as exc:
                raise ValueError(f"Invalid vote totals at {csv_path}:{row_num}") from exc
            if dem_votes < 0 or rep_votes < 0 or other_votes < 0:
                raise ValueError(f"Negative vote totals are not allowed at {csv_path}:{row_num}")

            override = {
                "dem_votes": dem_votes,
                "rep_votes": rep_votes,
                "other_votes": other_votes,
            }
            dem_candidate = (row.get("dem_candidate") or "").strip()
            rep_candidate = (row.get("rep_candidate") or "").strip()
            if dem_candidate:
                override["dem_candidate"] = dem_candidate
            if rep_candidate:
                override["rep_candidate"] = rep_candidate
            out[(scope, contest_type, year, district)] = override

    print(f"Loaded {len(out)} district result overrides from {csv_path}")
    return out


def category_color_for_margin(margin_pct_abs: float, winner: str) -> str:
    if margin_pct_abs >= 40:
        return "#67000d" if winner == "R" else "#08306b"
    if margin_pct_abs >= 30:
        return "#a50f15" if winner == "R" else "#08519c"
    if margin_pct_abs >= 20:
        return "#cb181d" if winner == "R" else "#3182bd"
    if margin_pct_abs >= 10:
        return "#ef3b2c" if winner == "R" else "#6baed6"
    if margin_pct_abs >= 5.5:
        return "#fb6a4a" if winner == "R" else "#9ecae1"
    if margin_pct_abs >= 1.0:
        return "#fcae91" if winner == "R" else "#c6dbef"
    if margin_pct_abs >= 0.5:
        return "#fee8c8" if winner == "R" else "#e1f5fe"
    return "#f7f7f7"


def parse_year_from_filename(path: Path) -> int:
    m = re.match(r"(\d{4})\d{4}__", path.name)
    if m:
        return int(m.group(1))
    m2 = re.match(r"(\d{4})", path.name)
    if m2:
        return int(m2.group(1))
    raise ValueError(f"Could not parse year from filename: {path.name}")


def build_explicit_precinct_district_overrides(
    openelections_root: Path,
) -> dict[str, dict[str, dict]]:
    """
    Build high-confidence precinct->district mappings from district contests
    embedded in OpenElections files (2026 U.S. House, 2023/2025 House,
    and 2023 state Senate).
    """
    raw: dict[str, dict[tuple[str, str], dict[str, float]]] = {
        "congressional": defaultdict(lambda: defaultdict(float)),
        "state_house": defaultdict(lambda: defaultdict(float)),
        "state_senate": defaultdict(lambda: defaultdict(float)),
    }
    raw_by_year: dict[int, dict[str, dict[tuple[str, str], dict[str, float]]]] = defaultdict(
        lambda: {
            "congressional": defaultdict(lambda: defaultdict(float)),
            "state_house": defaultdict(lambda: defaultdict(float)),
            "state_senate": defaultdict(lambda: defaultdict(float)),
        }
    )

    for csv_path in active_openelections_csvs(openelections_root):
        year = parse_year_from_filename(csv_path)
        for row in preaggregate_csv_rows(csv_path):
                office = row.get("office", "")
                classified = classify_office(office, year)
                if not classified:
                    continue
                kind, contest_type, office_district = classified
                if kind != "district":
                    continue
                if contest_type == "us_house" and year == 2026:
                    scope = "congressional"
                elif contest_type in {"state_house", "state_senate"}:
                    scope = contest_type
                else:
                    continue
                district_id = normalize_district_id(office_district or "")
                if not district_id:
                    continue

                county = normalize_locality_key(row.get("county", ""))
                prec_code = extract_precinct_code(row.get("precinct", ""))
                if not county or not prec_code:
                    continue

                try:
                    votes = float(row.get("votes") or 0)
                except ValueError:
                    votes = 0.0
                if votes <= 0:
                    continue

                raw[scope][(county, prec_code)][district_id] += votes
                raw_by_year[year][scope][(county, prec_code)][district_id] += votes

    def render(source: dict[str, dict[tuple[str, str], dict[str, float]]]) -> dict[str, dict[str, dict]]:
        rendered: dict[str, dict[str, dict]] = {
            "congressional": {"precinct_map": {}, "code_weights": {}},
            "state_house": {"precinct_map": {}, "code_weights": {}},
            "state_senate": {"precinct_map": {}, "code_weights": {}},
        }
        for scope in SCOPES:
            for key, dist_votes in source[scope].items():
                total = float(sum(dist_votes.values()))
                if total <= 0:
                    continue
                pairs = [(d, float(v / total)) for d, v in dist_votes.items() if v > 0]
                s = sum(v for _, v in pairs)
                if s <= 0:
                    continue
                rendered[scope]["precinct_map"][key] = [(d, v / s) for d, v in pairs]
                rendered[scope]["code_weights"][key] = total
        return rendered

    out = render(raw)
    out["by_year"] = {year: render(source) for year, source in raw_by_year.items()}
    return out


def leading_digits_token(code: str) -> str:
    m = re.match(r"^(\d+)", (code or "").strip().upper())
    return m.group(1) if m else ""


def combine_candidate_splits(
    county: str,
    candidate_codes: set[str],
    precinct_map: dict[tuple[str, str], list[tuple[str, float]]],
    code_weights: dict[tuple[str, str], float] | None,
) -> list[tuple[str, float]] | None:
    merged: dict[str, float] = defaultdict(float)
    total_w = 0.0
    for code in candidate_codes:
        key = (county, code)
        splits = precinct_map.get(key)
        if not splits:
            continue
        w = float((code_weights or {}).get(key, 1.0))
        if w <= 0:
            continue
        total_w += w
        for district_id, share in splits:
            merged[district_id] += share * w
    if total_w <= 0 or not merged:
        return None
    out = [(d, v / total_w) for d, v in merged.items() if v > 0]
    s = sum(v for _, v in out)
    if s <= 0:
        return None
    return [(d, v / s) for d, v in out]


def resolve_precinct_splits(
    county: str,
    prec_code: str,
    source: dict,
    county_code_index: dict[str, list[str]],
) -> list[tuple[str, float]] | None:
    if not county or not prec_code:
        return None
    precinct_map = source.get("precinct_map", {})
    code_weights = source.get("code_weights", {})

    exact = precinct_map.get((county, prec_code))
    if exact:
        return exact

    codes = county_code_index.get(county, [])
    if not codes:
        return None

    p = (prec_code or "").strip().upper().rstrip("-")
    if not p:
        return None

    def numeric_norm(code: str) -> str:
        c = (code or "").strip().upper().rstrip("-")
        if re.fullmatch(r"\d+", c):
            return str(int(c))
        return ""

    p_num = numeric_norm(p)
    if p_num:
        # Prefer direct numeric-equivalent matches first (e.g., "07" -> "7").
        numeric_equiv = {
            (c or "").strip().upper()
            for c in codes
            if numeric_norm(c) == p_num
        }
        if numeric_equiv:
            out = combine_candidate_splits(county, numeric_equiv, precinct_map, code_weights)
            if out:
                return out

        # Controlled split expansion (e.g., 701 -> 7011/7012, 4 -> 41/42).
        split_candidates = set()
        for c in codes:
            cu = (c or "").strip().upper()
            c_num = numeric_norm(cu)
            if not c_num:
                continue
            if (
                c_num.startswith(p_num)
                and len(c_num) > len(p_num)
                and len(c_num) <= (len(p_num) + 1)
            ):
                split_candidates.add(cu)
        if 0 < len(split_candidates) <= 3:
            out = combine_candidate_splits(county, split_candidates, precinct_map, code_weights)
            if out:
                return out

    # Alphanumeric/base-token fallback with tight suffix guards.
    p_digits = leading_digits_token(p)
    candidates: set[str] = set()
    for c in codes:
        cu = (c or "").strip().upper()
        if not cu:
            continue

        if cu.startswith(p):
            suffix = cu[len(p) :]
            if suffix and len(suffix) <= 2 and re.fullmatch(r"[A-Z0-9]{1,2}", suffix):
                candidates.add(cu)
                continue
        if p.startswith(cu):
            suffix = p[len(cu) :]
            if suffix and len(suffix) <= 2 and re.fullmatch(r"[A-Z0-9]{1,2}", suffix):
                candidates.add(cu)
                continue

        c_digits = leading_digits_token(cu)
        if len(p_digits) >= 3 and p_digits and c_digits and p_digits == c_digits:
            p_suffix = p[len(p_digits) :]
            c_suffix = cu[len(c_digits) :]
            p_ok = bool(p_suffix and len(p_suffix) <= 2 and re.fullmatch(r"[A-Z0-9]{1,2}", p_suffix))
            c_ok = bool(c_suffix and len(c_suffix) <= 2 and re.fullmatch(r"[A-Z0-9]{1,2}", c_suffix))
            if p_ok or c_ok:
                candidates.add(cu)

    if not candidates or len(candidates) > 4:
        return None
    return combine_candidate_splits(county, candidates, precinct_map, code_weights)


def build_historical_vtd_scope_mappings(
    crosswalk_csv: Path,
    scope_mappings: dict[str, dict],
) -> dict[str, dict]:
    """Project Census-2000 VTD codes through the NHGIS block chain to districts."""
    if not crosswalk_csv.exists():
        raise FileNotFoundError(f"Historical VTD crosswalk not found: {crosswalk_csv}")

    scope_indexes: dict[str, dict[str, list[str]]] = {}
    for scope, source in scope_mappings.items():
        index: dict[str, set[str]] = defaultdict(set)
        for locality, code in source.get("precinct_map", {}):
            index[locality].add(code)
        scope_indexes[scope] = {locality: sorted(codes) for locality, codes in index.items()}

    accumulated: dict[str, dict[tuple[str, str], dict[str, float]]] = {
        scope: defaultdict(lambda: defaultdict(float)) for scope in SCOPES
    }
    source_weights: dict[tuple[str, str], float] = defaultdict(float)
    with crosswalk_csv.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            locality = normalize_locality_key(row.get("county_nam", ""))
            old_code = normalize_precinct_code(row.get("vtdst00", ""))
            successor_code = normalize_precinct_code(row.get("vtd20_code", ""))
            try:
                share = float(row.get("area_share", 0) or 0)
                source_area = float(row.get("old_vtd_area_weight_m2", 0) or 0)
            except ValueError:
                continue
            if not locality or not old_code or not successor_code or share <= 0:
                continue
            source_weights[(locality, old_code)] = max(source_weights[(locality, old_code)], source_area)
            for scope in SCOPES:
                successor_splits = resolve_precinct_splits(
                    locality,
                    successor_code,
                    scope_mappings[scope],
                    scope_indexes[scope],
                )
                if not successor_splits:
                    continue
                for district_id, district_share in successor_splits:
                    accumulated[scope][(locality, old_code)][district_id] += share * district_share

    out: dict[str, dict] = {}
    for scope in SCOPES:
        precinct_map: dict[tuple[str, str], list[tuple[str, float]]] = {}
        code_weights: dict[tuple[str, str], float] = {}
        for key, district_weights in accumulated[scope].items():
            pairs = normalize_weight_pairs(list(district_weights.items()))
            if not pairs:
                continue
            precinct_map[key] = pairs
            code_weights[key] = source_weights.get(key, 1.0)
        out[scope] = {
            "precinct_map": precinct_map,
            "code_weights": code_weights,
        }
    return out


def normalize_weight_pairs(pairs: list[tuple[str, float]]) -> list[tuple[str, float]]:
    vals = [(d, float(v)) for d, v in pairs if float(v) > 0]
    s = float(sum(v for _, v in vals))
    if s <= 0:
        return []
    return [(d, v / s) for d, v in vals]


def blend_weight_pairs(
    primary: list[tuple[str, float]],
    fallback: list[tuple[str, float]],
    primary_alpha: float,
) -> list[tuple[str, float]]:
    p = {d: float(v) for d, v in normalize_weight_pairs(primary)}
    f = {d: float(v) for d, v in normalize_weight_pairs(fallback)}
    if not p and not f:
        return []
    if not p:
        return normalize_weight_pairs(fallback)
    if not f:
        return normalize_weight_pairs(primary)
    a = min(1.0, max(0.0, float(primary_alpha)))
    out: dict[str, float] = {}
    for district_id in set(p) | set(f):
        out[district_id] = (a * p.get(district_id, 0.0)) + ((1.0 - a) * f.get(district_id, 0.0))
    return normalize_weight_pairs(list(out.items()))


def l1_distance_weight_pairs(
    a_pairs: list[tuple[str, float]],
    b_pairs: list[tuple[str, float]],
) -> float:
    a = {d: float(v) for d, v in normalize_weight_pairs(a_pairs)}
    b = {d: float(v) for d, v in normalize_weight_pairs(b_pairs)}
    if not a and not b:
        return 0.0
    return float(sum(abs(a.get(d, 0.0) - b.get(d, 0.0)) for d in (set(a) | set(b))))


def build_district_contests(
    openelections_root: Path,
    scope_mappings: dict[str, dict],
    locality_alias_map: dict[str, str],
    benchmark_filter: set[tuple[str, str, int]] | None = None,
    historical_scope_mappings: dict[str, dict] | None = None,
    current_scope_mappings: dict[str, dict] | None = None,
) -> tuple[dict[tuple[str, str, int, str], dict], dict[tuple[str, str, int], dict], dict[tuple[str, str, int], dict]]:
    # district_key -> accum
    district_acc = defaultdict(
        lambda: {
            "dem": 0.0,
            "rep": 0.0,
            "other": 0.0,
            "dem_cands": Counter(),
            "rep_cands": Counter(),
        }
    )
    totals = defaultdict(lambda: {"dem": 0.0, "rep": 0.0, "other": 0.0})
    coverage = defaultdict(
        lambda: {
            "input_votes": 0.0,
            "direct_matched_votes": 0.0,
            "same_year_assignment_votes": 0.0,
            "prior_year_assignment_votes": 0.0,
            "allocated_votes": 0.0,
            "matched_votes": 0.0,
        }
    )
    unmatched_by_county = defaultdict(
        lambda: {
            "dem": 0.0,
            "rep": 0.0,
            "other": 0.0,
            "dem_cands": Counter(),
            "rep_cands": Counter(),
        }
    )
    matched_county_district = defaultdict(lambda: defaultdict(float))
    matched_county_district_by_party = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))

    allowed_scope_by_contest_year: dict[tuple[str, int], set[str]] = defaultdict(set)
    needed_years: set[int] = set()
    if benchmark_filter:
        for scope, contest_type, year in benchmark_filter:
            allowed_scope_by_contest_year[(contest_type, year)].add(scope)
            needed_years.add(year)

    explicit_overrides = build_explicit_precinct_district_overrides(openelections_root)
    scope_code_index: dict[str, dict[str, list[str]]] = {}
    for scope in SCOPES:
        idx: dict[str, set[str]] = defaultdict(set)
        for county_name, code in scope_mappings.get(scope, {}).get("precinct_map", {}).keys():
            idx[county_name].add(code)
        scope_code_index[scope] = {k: sorted(v) for k, v in idx.items()}
    explicit_code_index: dict[str, dict[str, list[str]]] = {}
    for scope in SCOPES:
        idx: dict[str, set[str]] = defaultdict(set)
        for county_name, code in explicit_overrides.get(scope, {}).get("precinct_map", {}).keys():
            idx[county_name].add(code)
        explicit_code_index[scope] = {k: sorted(v) for k, v in idx.items()}
    explicit_year_code_index: dict[int, dict[str, dict[str, list[str]]]] = {}
    for explicit_year, year_sources in explicit_overrides.get("by_year", {}).items():
        explicit_year_code_index[explicit_year] = {}
        for scope in SCOPES:
            idx: dict[str, set[str]] = defaultdict(set)
            for county_name, code in year_sources.get(scope, {}).get("precinct_map", {}).keys():
                idx[county_name].add(code)
            explicit_year_code_index[explicit_year][scope] = {k: sorted(v) for k, v in idx.items()}
    historical_code_index: dict[str, dict[str, list[str]]] = {}
    for scope in SCOPES:
        idx: dict[str, set[str]] = defaultdict(set)
        for county_name, code in (historical_scope_mappings or {}).get(scope, {}).get("precinct_map", {}).keys():
            idx[county_name].add(code)
        historical_code_index[scope] = {k: sorted(v) for k, v in idx.items()}
    current_code_index: dict[str, dict[str, list[str]]] = {}
    for scope, source in (current_scope_mappings or {}).items():
        idx: dict[str, set[str]] = defaultdict(set)
        for county_name, code in source.get("precinct_map", {}):
            idx[county_name].add(code)
        current_code_index[scope] = {k: sorted(v) for k, v in idx.items()}

    for csv_path in active_openelections_csvs(openelections_root):
        year = parse_year_from_filename(csv_path)
        if needed_years and year not in needed_years:
            continue
        for row in preaggregate_csv_rows(csv_path):
                office = row.get("office", "")
                classified = classify_office(office, year)
                if not classified:
                    continue

                kind, contest_type, office_district = classified
                if contest_type not in ALL_CONTESTS:
                    continue

                allowed_scopes = None
                if benchmark_filter:
                    allowed_scopes = allowed_scope_by_contest_year.get((contest_type, year), set())
                    if not allowed_scopes:
                        continue

                county = canonicalize_locality(row.get("county", ""), locality_alias_map, year=year)
                precinct = row.get("precinct", "")
                party_bucket = normalize_party_bucket(row.get("party", ""))
                candidate = (row.get("candidate") or "").strip()
                votes = float(row.get("votes") or 0)
                if not county or votes <= 0:
                    continue

                if kind == "statewide":
                    if allowed_scopes is None:
                        scope_iter = SCOPES
                    else:
                        scope_iter = [s for s in SCOPES if s in allowed_scopes]
                    for scope in scope_iter:
                        cov_key = (scope, contest_type, year)
                        coverage[cov_key]["input_votes"] += votes
                        splits = None
                        used_same_year_assignment = False
                        used_prior_year_assignment = False
                        prec_code = extract_precinct_code(precinct)
                        if prec_code and not is_non_geographic_precinct(precinct):
                            if year <= HISTORICAL_VTD_MAX_YEAR and historical_scope_mappings:
                                splits = resolve_precinct_splits(
                                    county,
                                    prec_code,
                                    historical_scope_mappings.get(scope, {}),
                                    historical_code_index.get(scope, {}),
                                )
                            # District returns provide an official precinct-to-district
                            # assignment. Prefer the same year, then the latest
                            # legislative returns for the unchanged 2026 plan.
                            if not splits and (scope in {"state_house", "state_senate"} or (scope == "congressional" and (year == 2026 or (county == "HANOVER COUNTY" and year in {2024, 2025})))):
                                assignment_years = [2026] if scope == "congressional" and county == "HANOVER COUNTY" and year in {2024, 2025} else [year]
                                if scope == "state_house" and year == 2026:
                                    assignment_years.append(2025)
                                elif scope == "state_senate" and year == 2026:
                                    assignment_years.append(2023)
                                for assignment_year in assignment_years:
                                    year_sources = explicit_overrides.get("by_year", {}).get(assignment_year, {})
                                    assignment_code = prec_code
                                    # Norfolk created precinct 416 in 2026 from campus
                                    # residents previously assigned to Chesterfield (405).
                                    # https://www.norfolk.gov/AgendaCenter/ViewFile/Minutes/_04282026-1297
                                    if (scope, year, assignment_year, county, prec_code) == (
                                        "state_house", 2026, 2025, "NORFOLK CITY", "416"
                                    ):
                                        assignment_code = "405"
                                    splits = resolve_precinct_splits(
                                        county,
                                        assignment_code,
                                        year_sources.get(scope, {}),
                                        explicit_year_code_index.get(assignment_year, {}).get(scope, {}),
                                    )
                                    if splits:
                                        used_same_year_assignment = assignment_year == year
                                        used_prior_year_assignment = assignment_year != year
                                        break
                            if not splits:
                                if year == 2026 and scope in {"state_house", "state_senate"}:
                                    splits = resolve_precinct_splits(
                                        county,
                                        prec_code,
                                        (current_scope_mappings or {}).get(scope, {}),
                                        current_code_index.get(scope, {}),
                                    )
                            if not splits:
                                splits = resolve_precinct_splits(
                                    county,
                                    prec_code,
                                    scope_mappings[scope],
                                    scope_code_index.get(scope, {}),
                                )
                            # Other current-plan legislative returns remain a final fallback
                            # for unresolved precinct codes when no same-year assignment exists.
                            if not splits and scope in {"state_house", "state_senate"}:
                                splits = resolve_precinct_splits(
                                    county,
                                    prec_code,
                                    explicit_overrides.get(scope, {}),
                                    explicit_code_index.get(scope, {}),
                                )

                        if splits:
                            coverage[cov_key]["direct_matched_votes"] += votes
                            if used_same_year_assignment:
                                coverage[cov_key]["same_year_assignment_votes"] += votes
                            if used_prior_year_assignment:
                                coverage[cov_key]["prior_year_assignment_votes"] += votes
                            coverage[cov_key]["matched_votes"] += votes
                            county_scope_key = (scope, contest_type, year, county)
                            for district_id, share in splits:
                                amount = votes * share
                                k = (scope, contest_type, year, district_id)
                                district_acc[k][party_bucket] += amount
                                totals[(scope, contest_type, year)][party_bucket] += amount
                                matched_county_district[county_scope_key][district_id] += amount
                                matched_county_district_by_party[county_scope_key][party_bucket][district_id] += amount
                                if party_bucket == "dem" and candidate:
                                    district_acc[k]["dem_cands"][candidate] += amount
                                elif party_bucket == "rep" and candidate:
                                    district_acc[k]["rep_cands"][candidate] += amount
                        else:
                            u_key = (scope, contest_type, year, county)
                            unmatched_by_county[u_key][party_bucket] += votes
                            if party_bucket == "dem" and candidate:
                                unmatched_by_county[u_key]["dem_cands"][candidate] += votes
                            elif party_bucket == "rep" and candidate:
                                unmatched_by_county[u_key]["rep_cands"][candidate] += votes
                else:
                    if not office_district:
                        continue
                    scope = "congressional" if contest_type == "us_house" else contest_type
                    if allowed_scopes is not None and scope not in allowed_scopes:
                        continue
                    district_id = normalize_district_id(office_district)
                    if not district_id:
                        continue
                    k = (scope, contest_type, year, district_id)
                    district_acc[k][party_bucket] += votes
                    totals[(scope, contest_type, year)][party_bucket] += votes
                    cov_key = (scope, contest_type, year)
                    coverage[cov_key]["input_votes"] += votes
                    coverage[cov_key]["direct_matched_votes"] += votes
                    coverage[cov_key]["matched_votes"] += votes
                    if party_bucket == "dem" and candidate:
                        district_acc[k]["dem_cands"][candidate] += votes
                    elif party_bucket == "rep" and candidate:
                        district_acc[k]["rep_cands"][candidate] += votes

    # Reallocate unmatched county votes by district share.
    for (scope, contest_type, year, county), node in unmatched_by_county.items():
        cov_key = (scope, contest_type, year)
        county_scope_key = (scope, contest_type, year, county)

        to_allocate = float(node["dem"] + node["rep"] + node["other"])
        if to_allocate <= 0:
            continue

        matched_dist = matched_county_district.get(county_scope_key, {})
        matched_sum = float(sum(matched_dist.values()))
        matched_weights = normalize_weight_pairs(list(matched_dist.items()))
        county_weights = normalize_weight_pairs(scope_mappings[scope]["county_weights"].get(county, []))

        if scope == "congressional":
            # Congressional non-geographic buckets can dominate in split counties
            # (e.g., Prince William, Chesapeake). A fixed high-direct blend
            # has tracked benchmark district numbers better than county-heavy mixes.
            matched_alpha = 1.00
            alloc_weights_total = blend_weight_pairs(matched_weights, county_weights, matched_alpha)
        else:
            alloc_weights_total = matched_weights if matched_weights else county_weights

        if not alloc_weights_total:
            continue

        coverage[cov_key]["allocated_votes"] += to_allocate
        coverage[cov_key]["matched_votes"] += to_allocate

        total_weight_map = {d: float(v) for d, v in alloc_weights_total}

        def get_bucket_alloc_weights(bucket: str) -> list[tuple[str, float]]:
            party_dist = matched_county_district_by_party.get(county_scope_key, {}).get(bucket, {})
            party_sum = float(sum(party_dist.values()))
            if party_sum > 0:
                party_weight_map = {d: float(v / party_sum) for d, v in party_dist.items() if v > 0}
                if scope == "congressional":
                    party_blend = CONGRESSIONAL_PARTY_BLEND_BY_COUNTY.get(county, PARTY_FALLBACK_BLEND_CONGRESSIONAL)
                elif scope == "state_house":
                    party_blend = STATE_HOUSE_PARTY_BLEND_BY_COUNTY.get(county, PARTY_FALLBACK_BLEND)
                elif scope == "state_senate":
                    party_blend = STATE_SENATE_PARTY_BLEND_BY_COUNTY.get(county, PARTY_FALLBACK_BLEND)
                else:
                    party_blend = PARTY_FALLBACK_BLEND
                if total_weight_map and party_blend > 0:
                    districts = set(total_weight_map) | set(party_weight_map)
                    blended = {}
                    for district_id in districts:
                        total_share = total_weight_map.get(district_id, 0.0)
                        party_share = party_weight_map.get(district_id, 0.0)
                        blended[district_id] = ((1.0 - party_blend) * total_share) + (party_blend * party_share)
                    s = float(sum(v for v in blended.values() if v > 0))
                    if s > 0:
                        return [(d, v / s) for d, v in blended.items() if v > 0]
                return list(party_weight_map.items())
            return alloc_weights_total

        for bucket in ("dem", "rep", "other"):
            base_votes = float(node[bucket])
            if base_votes <= 0:
                continue
            bucket_weights = get_bucket_alloc_weights(bucket)
            for district_id, share in bucket_weights:
                amount = base_votes * share
                k = (scope, contest_type, year, district_id)
                district_acc[k][bucket] += amount
                totals[(scope, contest_type, year)][bucket] += amount

        dem_weights = get_bucket_alloc_weights("dem")
        for cand, cand_votes in node["dem_cands"].items():
            if cand_votes <= 0:
                continue
            for district_id, share in dem_weights:
                k = (scope, contest_type, year, district_id)
                district_acc[k]["dem_cands"][cand] += cand_votes * share

        rep_weights = get_bucket_alloc_weights("rep")
        for cand, cand_votes in node["rep_cands"].items():
            if cand_votes <= 0:
                continue
            for district_id, share in rep_weights:
                k = (scope, contest_type, year, district_id)
                district_acc[k]["rep_cands"][cand] += cand_votes * share

    return district_acc, totals, coverage


def apply_district_margin_targets(
    district_acc: dict[tuple[str, str, int, str], dict],
    totals: dict[tuple[str, str, int], dict],
    margin_targets: dict[tuple[str, str, int, str], float],
) -> None:
    for key, target_signed_margin_pct in margin_targets.items():
        if key not in district_acc:
            continue

        scope, contest_type, year, district = key
        node = district_acc[key]

        dem = float(node.get("dem", 0.0) or 0.0)
        rep = float(node.get("rep", 0.0) or 0.0)
        other = float(node.get("other", 0.0) or 0.0)
        total = dem + rep + other
        if total <= 0:
            continue

        major_total = total - other
        if major_total <= 0:
            continue

        target_diff = (float(target_signed_margin_pct) / 100.0) * total  # rep - dem
        # Clamp to feasible range given fixed two-party total.
        if target_diff > major_total:
            target_diff = major_total
        if target_diff < -major_total:
            target_diff = -major_total

        rep_new = 0.5 * (major_total + target_diff)
        dem_new = major_total - rep_new
        if rep_new < 0 or dem_new < 0:
            continue

        d_dem = dem_new - dem
        d_rep = rep_new - rep
        node["dem"] = dem_new
        node["rep"] = rep_new
        totals[(scope, contest_type, year)]["dem"] += d_dem
        totals[(scope, contest_type, year)]["rep"] += d_rep


def apply_district_result_overrides(
    district_acc: dict[tuple[str, str, int, str], dict],
    totals: dict[tuple[str, str, int], dict],
    result_overrides: dict[tuple[str, str, int, str], dict],
) -> None:
    for key, override in result_overrides.items():
        node = district_acc.get(key)
        if node is None:
            continue

        scope, contest_type, year, _district = key
        dem = float(override.get("dem_votes", 0.0) or 0.0)
        rep = float(override.get("rep_votes", 0.0) or 0.0)
        other = float(override.get("other_votes", 0.0) or 0.0)

        totals[(scope, contest_type, year)]["dem"] += dem - float(node.get("dem", 0.0) or 0.0)
        totals[(scope, contest_type, year)]["rep"] += rep - float(node.get("rep", 0.0) or 0.0)

        node["dem"] = dem
        node["rep"] = rep
        node["other"] = other

        dem_candidate = (override.get("dem_candidate") or "").strip()
        rep_candidate = (override.get("rep_candidate") or "").strip()
        if dem_candidate:
            node["dem_cands"] = Counter({dem_candidate: dem})
        if rep_candidate:
            node["rep_cands"] = Counter({rep_candidate: rep})


def compute_signed_margin_pct(node: dict) -> float | None:
    dem = float(node.get("dem", 0.0) or 0.0)
    rep = float(node.get("rep", 0.0) or 0.0)
    other = float(node.get("other", 0.0) or 0.0)
    total = dem + rep + other
    if total <= 0:
        return None
    return ((rep - dem) / total) * 100.0


def write_margin_target_report(
    output_dir: Path,
    district_acc: dict[tuple[str, str, int, str], dict],
    margin_targets: dict[tuple[str, str, int, str], float],
    raw_margin_snapshot: dict[tuple[str, str, int, str], float | None],
    threshold_pct: float,
) -> tuple[Path, Path] | None:
    if not margin_targets:
        return None

    rows = []
    for key, target_margin_pct in margin_targets.items():
        scope, contest_type, year, district = key
        node = district_acc.get(key)
        raw_margin_pct = raw_margin_snapshot.get(key)
        raw_error_pct = (float(raw_margin_pct - target_margin_pct) if raw_margin_pct is not None else None)
        raw_abs_error_pct = (abs(raw_error_pct) if raw_error_pct is not None else None)
        if node is None:
            rows.append(
                {
                    "scope": scope,
                    "contest_type": contest_type,
                    "year": year,
                    "district": district,
                    "target_margin_pct": round(float(target_margin_pct), 3),
                    "raw_margin_pct": round(float(raw_margin_pct), 3) if raw_margin_pct is not None else "",
                    "raw_error_pct": round(raw_error_pct, 3) if raw_error_pct is not None else "",
                    "raw_abs_error_pct": round(raw_abs_error_pct, 3) if raw_abs_error_pct is not None else "",
                    "calibrated_margin_pct": "",
                    "calibrated_error_pct": "",
                    "calibrated_abs_error_pct": "",
                    "needs_calibration": "yes" if (raw_abs_error_pct or float("inf")) >= threshold_pct else "no",
                    "status": "missing_output",
                }
            )
            continue

        calibrated_margin_pct = compute_signed_margin_pct(node)
        if calibrated_margin_pct is None:
            rows.append(
                {
                    "scope": scope,
                    "contest_type": contest_type,
                    "year": year,
                    "district": district,
                    "target_margin_pct": round(float(target_margin_pct), 3),
                    "raw_margin_pct": round(float(raw_margin_pct), 3) if raw_margin_pct is not None else "",
                    "raw_error_pct": round(raw_error_pct, 3) if raw_error_pct is not None else "",
                    "raw_abs_error_pct": round(raw_abs_error_pct, 3) if raw_abs_error_pct is not None else "",
                    "calibrated_margin_pct": "",
                    "calibrated_error_pct": "",
                    "calibrated_abs_error_pct": "",
                    "needs_calibration": "yes" if (raw_abs_error_pct or float("inf")) >= threshold_pct else "no",
                    "status": "no_votes",
                }
            )
            continue

        calibrated_error_pct = float(calibrated_margin_pct - target_margin_pct)
        calibrated_abs_error_pct = abs(calibrated_error_pct)
        rows.append(
            {
                "scope": scope,
                "contest_type": contest_type,
                "year": year,
                "district": district,
                "target_margin_pct": round(float(target_margin_pct), 3),
                "raw_margin_pct": round(float(raw_margin_pct), 3) if raw_margin_pct is not None else "",
                "raw_error_pct": round(raw_error_pct, 3) if raw_error_pct is not None else "",
                "raw_abs_error_pct": round(raw_abs_error_pct, 3) if raw_abs_error_pct is not None else "",
                "calibrated_margin_pct": round(float(calibrated_margin_pct), 3),
                "calibrated_error_pct": round(calibrated_error_pct, 3),
                "calibrated_abs_error_pct": round(calibrated_abs_error_pct, 3),
                "needs_calibration": "yes" if (raw_abs_error_pct or float("inf")) >= threshold_pct else "no",
                "status": "ok",
            }
        )

    rows.sort(
        key=lambda r: (
            0 if r["status"] == "ok" else 1,
            -float(r["raw_abs_error_pct"] or 0.0),
            SCOPES.index(r["scope"]) if r["scope"] in SCOPES else 99,
            r["contest_type"],
            int(r["year"]),
            district_sort_key(str(r["district"])),
        )
    )

    report_path = output_dir / "district_margin_target_report.csv"
    fields = [
        "scope",
        "contest_type",
        "year",
        "district",
        "target_margin_pct",
        "raw_margin_pct",
        "raw_error_pct",
        "raw_abs_error_pct",
        "calibrated_margin_pct",
        "calibrated_error_pct",
        "calibrated_abs_error_pct",
        "needs_calibration",
        "status",
    ]
    with report_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    outlier_rows = [r for r in rows if r["needs_calibration"] == "yes"]
    outlier_path = output_dir / "district_margin_target_outliers.csv"
    with outlier_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(outlier_rows)

    return report_path, outlier_path


def build_raw_margin_snapshot(
    district_acc: dict[tuple[str, str, int, str], dict],
    margin_targets: dict[tuple[str, str, int, str], float],
) -> dict[tuple[str, str, int, str], float | None]:
    out: dict[tuple[str, str, int, str], float | None] = {}
    for key in margin_targets.keys():
        node = district_acc.get(key)
        out[key] = compute_signed_margin_pct(node) if node is not None else None
    return out


def district_sort_key(d: str) -> tuple[int, int | str]:
    if re.fullmatch(r"\d+", d or ""):
        return (0, int(d))
    return (1, d or "")


def render_payload_for_group(
    scope: str,
    contest_type: str,
    year: int,
    district_acc: dict[tuple[str, str, int, str], dict],
    coverage_stats: dict[tuple[str, str, int], dict],
) -> tuple[dict, int]:
    keys = [k for k in district_acc.keys() if k[0] == scope and k[1] == contest_type and k[2] == year]
    keys = sorted(keys, key=lambda k: district_sort_key(k[3]))

    results = {}
    for _, _, _, district in keys:
        node = district_acc[(scope, contest_type, year, district)]
        dem = int(round(node["dem"]))
        rep = int(round(node["rep"]))
        other = int(round(node["other"]))
        total = dem + rep + other
        if total <= 0:
            continue
        signed_margin_pct = ((rep - dem) / total) * 100.0
        margin_pct_abs = abs(signed_margin_pct)
        if rep > dem:
            winner = "Republican"
            winner_short = "R"
        elif dem > rep:
            winner = "Democratic"
            winner_short = "D"
        else:
            winner = "Tie"
            winner_short = "T"

        dem_cand = node["dem_cands"].most_common(1)[0][0] if node["dem_cands"] else ""
        rep_cand = node["rep_cands"].most_common(1)[0][0] if node["rep_cands"] else ""
        color = category_color_for_margin(margin_pct_abs, "R" if winner_short in {"R", "T"} else "D")

        results[str(district)] = {
            "dem_votes": dem,
            "rep_votes": rep,
            "other_votes": other,
            "total_votes": total,
            "dem_candidate": dem_cand,
            "rep_candidate": rep_cand,
            "winner": winner,
            "margin": abs(rep - dem),
            "margin_pct": signed_margin_pct,
            "color": color,
        }

    cov = coverage_stats.get(
        (scope, contest_type, year),
        {
            "input_votes": 0.0,
            "matched_votes": 0.0,
            "direct_matched_votes": 0.0,
            "same_year_assignment_votes": 0.0,
            "prior_year_assignment_votes": 0.0,
            "allocated_votes": 0.0,
        },
    )
    input_votes = float(cov["input_votes"] or 0.0)
    matched_votes = float(cov["matched_votes"] or 0.0)
    direct_matched_votes = float(cov.get("direct_matched_votes", 0.0) or 0.0)
    same_year_assignment_votes = float(cov.get("same_year_assignment_votes", 0.0) or 0.0)
    prior_year_assignment_votes = float(cov.get("prior_year_assignment_votes", 0.0) or 0.0)
    allocated_votes = float(cov.get("allocated_votes", 0.0) or 0.0)
    match_pct = (matched_votes / input_votes * 100.0) if input_votes > 0 else 0.0
    direct_match_pct = (direct_matched_votes / input_votes * 100.0) if input_votes > 0 else 0.0

    payload = {
        "meta": {
            "scope": scope,
            "contest_type": contest_type,
            "year": year,
            "district_count": len(results),
            "input_votes": int(round(input_votes)),
            "matched_votes": int(round(matched_votes)),
            "direct_matched_votes": int(round(direct_matched_votes)),
            "same_year_assignment_votes": int(round(same_year_assignment_votes)),
            "same_year_assignment_coverage_pct": (
                same_year_assignment_votes / input_votes * 100.0 if input_votes > 0 else 0.0
            ),
            "prior_year_assignment_votes": int(round(prior_year_assignment_votes)),
            "prior_year_assignment_coverage_pct": (
                prior_year_assignment_votes / input_votes * 100.0 if input_votes > 0 else 0.0
            ),
            "allocated_votes": int(round(allocated_votes)),
            "match_coverage_pct": match_pct,
            "direct_match_coverage_pct": direct_match_pct,
        },
        "general": {
            "results": results,
        },
    }
    return payload, len(results)


def write_outputs(
    output_dir: Path,
    district_acc: dict[tuple[str, str, int, str], dict],
    totals: dict[tuple[str, str, int], dict],
    coverage: dict[tuple[str, str, int], dict],
) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)

    # Remove previously generated json slices to avoid stale files lingering.
    for old in output_dir.glob("*.json"):
        if old.name == "manifest.json":
            continue
        old.unlink()

    groups = sorted({(k[0], k[1], k[2]) for k in district_acc.keys()}, key=lambda t: (SCOPES.index(t[0]), t[1], t[2]))
    manifest_entries = []

    for scope, contest_type, year in groups:
        payload, row_count = render_payload_for_group(scope, contest_type, year, district_acc, coverage)
        if row_count <= 0:
            continue

        filename = f"{scope}_{contest_type}_{year}.json"
        out_path = output_dir / filename
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        t = totals[(scope, contest_type, year)]
        dem_total = int(round(t["dem"]))
        rep_total = int(round(t["rep"]))
        manifest_entries.append(
            {
                "scope": scope,
                "contest_type": contest_type,
                "year": year,
                "file": filename,
                "rows": row_count,
                "dem_total": dem_total,
                "rep_total": rep_total,
                "major_party_contested": bool(dem_total > 0 and rep_total > 0),
            }
        )

    manifest = {"files": manifest_entries}
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build VA district contest layers from CSVs + crosswalks.")
    parser.add_argument("--openelections-dir", default="Data/openelections")
    parser.add_argument("--assign-zip", default="Data/BlockAssign_ST51_VA.zip")
    parser.add_argument(
        "--tabblock-zip",
        default="Data/tl_2020_51_tabblock20.zip",
        help="Tabblock ZIP for weights (supports 2020 GEOID20 schema or 2010 GEOID10 schema).",
    )
    parser.add_argument("--county-geojson", default="Data/tl_2020_51_county20.geojson")
    parser.add_argument("--official-block-assignments-csv", default=DEFAULT_OFFICIAL_BLOCK_ASSIGNMENTS)
    parser.add_argument("--block-vap-csv", default=DEFAULT_BLOCK_VAP)
    parser.add_argument("--vtd-zip", default="Data/tl_2020_51_vtd20.zip")
    parser.add_argument("--precinct-geojson", default="Data/va_precincts.geojson")
    parser.add_argument("--current-precinct-geojson", default="Data/va_precincts_current.geojson")
    parser.add_argument("--congressional-geojson", default="Data/tl_2024_51_cd119.geojson")
    parser.add_argument("--state-house-geojson", default="Data/tl_2022_51_sldl.geojson")
    parser.add_argument("--state-senate-geojson", default="Data/tl_2022_51_sldu.geojson")
    parser.add_argument(
        "--mapping-source",
        choices=("overlay", "blockassign", "auto"),
        default="overlay",
        help=(
            "How to build precinct->district splits. "
            "'overlay' uses displayed district lines (current map vintages), "
            "'blockassign' uses BlockAssign_* tables, "
            "'auto' tries blockassign then falls back to overlay."
        ),
    )
    parser.add_argument("--margin-targets-csv", default=DEFAULT_MARGIN_TARGETS_CSV)
    parser.add_argument(
        "--calibration-threshold-pct",
        type=float,
        default=1.0,
        help="Flag benchmark rows as needing calibration when abs(actual-target) is >= this value.",
    )
    parser.add_argument("--result-overrides-csv", default=DEFAULT_RESULT_OVERRIDES_CSV)
    parser.add_argument(
        "--minimum-overlay-share",
        type=float,
        default=MIN_OVERLAY_SHARE,
        help="Drop smaller overlay shares and renormalize (default: 0.001, matching NCPrecinctMap).",
    )
    parser.add_argument("--scope", action="append", choices=SCOPES, default=[])
    parser.add_argument("--contest-type", action="append", choices=sorted(ALL_CONTESTS), default=[])
    parser.add_argument("--year", action="append", type=int, default=[])
    parser.add_argument("--output-dir", default="Data/district_contests")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    openelections_dir = Path(args.openelections_dir)
    assign_zip = Path(args.assign_zip)
    tabblock_zip = Path(args.tabblock_zip)
    county_geojson = Path(args.county_geojson)
    official_assignments_csv = Path(args.official_block_assignments_csv)
    block_vap_csv = Path(args.block_vap_csv)
    vtd_zip = Path(args.vtd_zip)
    precinct_geojson = Path(args.precinct_geojson)
    current_precinct_geojson = Path(args.current_precinct_geojson)
    congressional_geojson = Path(args.congressional_geojson)
    state_house_geojson = Path(args.state_house_geojson)
    state_senate_geojson = Path(args.state_senate_geojson)
    margin_targets_csv = Path(args.margin_targets_csv) if args.margin_targets_csv else Path("")
    result_overrides_csv = Path(args.result_overrides_csv) if args.result_overrides_csv else Path("")
    output_dir = Path(args.output_dir)

    required_paths = [
        openelections_dir,
        county_geojson,
        precinct_geojson,
        congressional_geojson,
        state_house_geojson,
        state_senate_geojson,
    ]
    if args.mapping_source in {"overlay", "auto"}:
        required_paths.extend([official_assignments_csv, block_vap_csv])
    if not args.year or 2026 in args.year:
        required_paths.append(current_precinct_geojson)
    if args.mapping_source in {"blockassign", "auto"}:
        required_paths.extend([assign_zip, tabblock_zip, vtd_zip])
    for p in required_paths:
        if not p.exists():
            raise FileNotFoundError(f"Required input not found: {p}")

    scope_maps = build_all_scope_mappings(
        assign_zip,
        tabblock_zip,
        county_geojson,
        vtd_zip,
        precinct_geojson,
        congressional_geojson,
        state_house_geojson,
        state_senate_geojson,
        args.mapping_source,
        float(args.minimum_overlay_share),
        official_assignments_csv,
        block_vap_csv,
    )
    locality_alias_map = build_locality_alias_map(county_geojson)
    current_scope_maps = (
        build_current_legislative_mappings(
            current_precinct_geojson,
            state_house_geojson,
            state_senate_geojson,
            float(args.minimum_overlay_share),
        )
        if not args.year or 2026 in args.year else None
    )
    benchmark_filter = None
    if args.scope or args.contest_type or args.year:
        scopes = set(args.scope or SCOPES)
        contests = set(args.contest_type or ALL_CONTESTS)
        years = set(args.year)
        if not years:
            raise ValueError("--year is required when using --scope or --contest-type filters")
        benchmark_filter = {
            (scope, contest, year)
            for scope in scopes
            for contest in contests
            for year in years
        }
    district_acc, totals, coverage = build_district_contests(
        openelections_dir,
        scope_maps,
        locality_alias_map,
        benchmark_filter=benchmark_filter,
        current_scope_mappings=current_scope_maps,
    )
    margin_targets = load_district_margin_targets(margin_targets_csv) if args.margin_targets_csv else {}
    result_overrides = load_district_result_overrides(result_overrides_csv) if args.result_overrides_csv else {}
    raw_margin_snapshot = build_raw_margin_snapshot(district_acc, margin_targets)
    apply_district_margin_targets(district_acc, totals, margin_targets)
    apply_district_result_overrides(district_acc, totals, result_overrides)
    manifest = write_outputs(output_dir, district_acc, totals, coverage)
    report_paths = write_margin_target_report(
        output_dir,
        district_acc,
        margin_targets,
        raw_margin_snapshot,
        float(args.calibration_threshold_pct),
    )

    print(f"Wrote {len(manifest.get('files', []))} district contest slices to {output_dir}")
    if report_paths:
        report_path, outlier_path = report_paths
        print(f"Wrote district benchmark report: {report_path}")
        print(f"Wrote districts needing calibration: {outlier_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
