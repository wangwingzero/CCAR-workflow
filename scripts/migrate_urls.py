"""Migrate retired CAAC ``/XXGK/XXGK/`` URLs to ``/xxgk/fdzdgknr/`` URLs.

Matches historical state (and JS export) records carrying legacy URLs against
the official JPAAS list API using 3 conservative tiers:

- Tier 1: Same category + normalized non-empty doc_number (disambiguating
  multiple hits with normalized title + publish_date; otherwise ambiguous).
- Tier 2: Same category + normalized title (length >= 6) + matching
  publish_date or sign_date.
- Tier 3: Same category + normalized title (length >= 6) that appears strictly
  once in the legacy list and strictly once in the new list.

Runs in dry-run mode by default. Pass ``--apply`` to update
``data/regulations.json``, ``data/downloads.json``, ``JS/*``, and regenerate
``JS/manifest.json`` while verifying that no existing ``pdf_url`` is lost.
``data/r2_uploads.json`` is never modified.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.crawler import CATEGORIES  # noqa: E402
from src.storage import (  # noqa: E402
    JS_EXPORT_CONFIG,
    Storage,
    _compact,
    _doc_field_value,
    _normalize_date_for_match,
    _normalize_pdf_url,
    _read_js_data,
    is_legacy_xxgk_url,
    is_new_xxgk_url,
)

DEFAULT_STATE = PROJECT_ROOT / "data" / "regulations.json"
DEFAULT_JS_DIR = PROJECT_ROOT / "JS"

MANIFEST_FILES = {
    "regulation": {"label": "民航规章", "filename": "regulation.json"},
    "normative": {"label": "规范性文件", "filename": "normative.json"},
    "specification": {"label": "标准规范", "filename": "specification.json"},
}

_BRACKET_TRANS = str.maketrans(
    {
        "〔": "[",
        "〕": "]",
        "［": "[",
        "］": "]",
        "【": "[",
        "】": "]",
        "（": "[",
        "）": "]",
        "(": "[",
        ")": "]",
        "〈": "[",
        "〉": "]",
    }
)


def _normalize_doc_number(value: str) -> str:
    """Normalize whitespace, bracket variants, and ASCII case in doc numbers."""
    return _compact(value).translate(_BRACKET_TRANS).upper()


def _extract_record(item) -> dict:
    """Extract normalized matching fields from a dict or JpaasItem-like object."""
    url = _doc_field_value(item, "url")
    title = _doc_field_value(item, "title")
    doc_number = _doc_field_value(item, "doc_number")
    publish_date = _normalize_date_for_match(_doc_field_value(item, "publish_date"))
    sign_date = _normalize_date_for_match(_doc_field_value(item, "sign_date"))
    return {
        "url": url,
        "norm_title": _compact(title),
        "norm_doc_number": _normalize_doc_number(doc_number),
        "publish_date": publish_date,
        "sign_date": sign_date,
    }


def _merge_extracted(existing: dict, incoming: dict) -> dict:
    """Fill missing normalized fields on an already-collected record."""
    merged = dict(existing)
    for field_name in ("norm_title", "norm_doc_number", "publish_date", "sign_date"):
        if not merged.get(field_name) and incoming.get(field_name):
            merged[field_name] = incoming[field_name]
    return merged


def _collect_legacy_records(
    state_rows: list,
    js_rows: list,
) -> list[dict]:
    """Collect unique legacy /XXGK/XXGK/ records from state and JS rows."""
    by_url: dict[str, dict] = {}
    for source_rows in (state_rows, js_rows):
        for row in source_rows or ():
            if not isinstance(row, dict):
                continue
            rec = _extract_record(row)
            url = rec["url"]
            if not url or not is_legacy_xxgk_url(url):
                continue
            if url in by_url:
                by_url[url] = _merge_extracted(by_url[url], rec)
            else:
                by_url[url] = rec
    return list(by_url.values())


def _collect_new_records(items: list) -> list[dict]:
    """Collect unique new /xxgk/fdzdgknr/ records from fetched list items."""
    by_url: dict[str, dict] = {}
    for item in items or ():
        rec = _extract_record(item)
        url = rec["url"]
        if not url or not is_new_xxgk_url(url):
            continue
        if url in by_url:
            by_url[url] = _merge_extracted(by_url[url], rec)
        else:
            by_url[url] = rec
    return list(by_url.values())


def plan_url_migrations(
    state_documents: dict[str, list[dict]],
    new_items_by_cat: dict[str, list],
    js_rows_by_cat: dict[str, list[dict]] | None = None,
) -> tuple[dict[str, str], dict[str, dict]]:
    """Build a conservative ``old_url -> new_url`` map and per-category stats.

    Pure function with no network or filesystem side effects.
    """
    js_rows_by_cat = js_rows_by_cat or {}
    all_cats = list(dict.fromkeys([*state_documents.keys(), *js_rows_by_cat.keys()]))
    all_cats.sort(key=lambda c: (0, int(c)) if str(c).isdigit() else (1, str(c)))

    url_map: dict[str, str] = {}
    stats_by_cat: dict[str, dict] = {}

    for cat_id in all_cats:
        legacy_records = _collect_legacy_records(
            state_documents.get(cat_id, []),
            js_rows_by_cat.get(cat_id, []),
        )
        new_records = _collect_new_records(new_items_by_cat.get(cat_id, []))

        stats = {
            "total_legacy": len(legacy_records),
            "matched": 0,
            "tier1": 0,
            "tier2": 0,
            "tier3": 0,
            "unmatched": 0,
            "ambiguous": 0,
            "samples": [],
        }

        new_by_doc_num: dict[str, list[dict]] = defaultdict(list)
        new_by_title: dict[str, list[dict]] = defaultdict(list)
        for rec in new_records:
            if rec["norm_doc_number"]:
                new_by_doc_num[rec["norm_doc_number"]].append(rec)
            if len(rec["norm_title"]) >= 6:
                new_by_title[rec["norm_title"]].append(rec)

        legacy_title_counts = Counter(
            rec["norm_title"]
            for rec in legacy_records
            if len(rec["norm_title"]) >= 6
        )

        assigned_by_new_url: dict[str, list[tuple[dict, str]]] = defaultdict(list)

        for rec in legacy_records:
            matched_url = ""
            matched_tier = ""
            is_ambiguous = False

            # Tier 1: normalized doc_number
            doc_num = rec["norm_doc_number"]
            norm_title = rec["norm_title"]
            pub_date = rec["publish_date"]
            sign_date = rec["sign_date"]

            if doc_num:
                cands = new_by_doc_num.get(doc_num, [])
                if len(cands) == 1:
                    matched_url = cands[0]["url"]
                    matched_tier = "tier1"
                elif len(cands) > 1:
                    if norm_title and pub_date:
                        narrowed = [
                            c for c in cands
                            if c["norm_title"] == norm_title and c["publish_date"] == pub_date
                        ]
                        if len(narrowed) == 1:
                            matched_url = narrowed[0]["url"]
                            matched_tier = "tier1"
                        else:
                            is_ambiguous = True
                    else:
                        is_ambiguous = True

            # Tier 2: normalized title (len >= 6) + publish_date or sign_date
            if not matched_url and not is_ambiguous and len(norm_title) >= 6 and (pub_date or sign_date):
                cands = [
                    c for c in new_by_title.get(norm_title, [])
                    if (pub_date and c["publish_date"] == pub_date)
                    or (sign_date and c["sign_date"] == sign_date)
                ]
                if len(cands) == 1:
                    matched_url = cands[0]["url"]
                    matched_tier = "tier2"
                elif len(cands) > 1:
                    is_ambiguous = True

            # Tier 3: unique normalized title (len >= 6) in both legacy and new lists
            if not matched_url and not is_ambiguous and len(norm_title) >= 6:
                cands = new_by_title.get(norm_title, [])
                if len(cands) == 1 and legacy_title_counts[norm_title] == 1:
                    cand_doc_num = cands[0]["norm_doc_number"]
                    if doc_num and cand_doc_num and doc_num != cand_doc_num:
                        is_ambiguous = True
                    else:
                        matched_url = cands[0]["url"]
                        matched_tier = "tier3"
                elif len(cands) > 1:
                    is_ambiguous = True
                elif len(cands) == 1 and legacy_title_counts[norm_title] > 1:
                    is_ambiguous = True

            if matched_url:
                assigned_by_new_url[matched_url].append((rec, matched_tier))
            elif is_ambiguous:
                stats["ambiguous"] += 1
            else:
                stats["unmatched"] += 1

        # Reject many-to-one collisions unless they are identical legacy duplicates
        # (same normalized title and at most one distinct non-empty publish_date).
        for new_url, assigned in assigned_by_new_url.items():
            if len(assigned) > 1:
                distinct_titles = {rec["norm_title"] for rec, _ in assigned}
                distinct_pub_dates = {
                    rec["publish_date"] for rec, _ in assigned if rec["publish_date"]
                }
                if len(distinct_titles) > 1 or len(distinct_pub_dates) > 1:
                    stats["ambiguous"] += len(assigned)
                    continue

            for rec, tier in assigned:
                old_url = rec["url"]
                if old_url in url_map and url_map[old_url] != new_url:
                    stats["ambiguous"] += 1
                    continue
                url_map[old_url] = new_url
                stats["matched"] += 1
                stats[tier] += 1
                if len(stats["samples"]) < 3:
                    stats["samples"].append(f"{old_url} -> {new_url}")

        stats_by_cat[cat_id] = stats

    return url_map, stats_by_cat


def regenerate_manifest(js_dir: Path) -> dict:
    """Regenerate ``JS/manifest.json`` matching ``check-updates.yml`` schema."""
    js_dir = Path(js_dir)
    manifest = {
        "version": 1,
        "source": "CAAC",
        "lastUpdated": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "basePath": "data/v1",
        "files": {},
        "totalCount": 0,
    }

    for data_type, info in MANIFEST_FILES.items():
        local_path = js_dir / info["filename"]
        records = []
        sha256 = ""
        if local_path.exists():
            raw = local_path.read_bytes()
            sha256 = hashlib.sha256(raw).hexdigest()
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, list):
                records = parsed

        count = len(records)
        manifest["files"][data_type] = {
            "label": info["label"],
            "filename": info["filename"],
            "path": f"data/v1/{info['filename']}",
            "count": count,
            "sha256": sha256,
        }
        manifest["totalCount"] += count

    js_dir.mkdir(parents=True, exist_ok=True)
    (js_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest


def _load_js_rows_for_categories(js_dir: Path, categories: list[str]) -> dict[str, list[dict]]:
    """Read JS/JSON rows for exported categories (13/14/15)."""
    result: dict[str, list[dict]] = {}
    for cat_id in categories:
        config = JS_EXPORT_CONFIG.get(cat_id)
        if not config:
            continue
        js_path = js_dir / config["filename"]
        json_path = js_path.with_suffix(".json")
        rows: list[dict] = []
        if json_path.exists():
            try:
                parsed = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    rows = [item for item in parsed if isinstance(item, dict)]
            except (OSError, json.JSONDecodeError):
                rows = []
        if not rows:
            rows = _read_js_data(js_path)
        result[cat_id] = rows
    return result


def _snapshot_js_pdf_urls(js_dir: Path, url_map: dict[str, str]) -> dict[str, dict[str, set[str]]]:
    """Snapshot expected ``pdf_url`` values keyed by post-migration URL per JSON file."""
    snapshot: dict[str, dict[str, set[str]]] = {}
    for info in MANIFEST_FILES.values():
        filename = info["filename"]
        json_path = js_dir / filename
        if not json_path.exists():
            continue
        parsed = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, list):
            continue
        expected_by_target: dict[str, set[str]] = defaultdict(set)
        for row in parsed:
            if not isinstance(row, dict):
                continue
            pdf_url = _normalize_pdf_url(str(row.get("pdf_url", "") or "").strip())
            if not pdf_url:
                continue
            url = str(row.get("url", "") or "").strip()
            target_url = url_map.get(url, url)
            expected_by_target[target_url].add(pdf_url)
        snapshot[filename] = dict(expected_by_target)
    return snapshot


def _verify_js_pdf_urls(js_dir: Path, snapshot: dict[str, dict[str, set[str]]]) -> list[str]:
    """Verify every pre-migration ``pdf_url`` mapping still survives in JS JSON files."""
    errors: list[str] = []
    for filename, expected_by_target in snapshot.items():
        json_path = js_dir / filename
        if not json_path.exists():
            errors.append(f"{filename}: file missing after migration")
            continue
        parsed = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, list):
            errors.append(f"{filename}: invalid JSON array after migration")
            continue
        actual_by_url: dict[str, set[str]] = defaultdict(set)
        for row in parsed:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url", "") or "").strip()
            pdf_url = _normalize_pdf_url(str(row.get("pdf_url", "") or "").strip())
            if url and pdf_url:
                actual_by_url[url].add(pdf_url)
        for target_url, expected_pdfs in expected_by_target.items():
            actual_pdfs = actual_by_url.get(target_url, set())
            if not actual_pdfs:
                errors.append(f"{filename}: missing pdf_url for {target_url}")
            elif not (actual_pdfs & expected_pdfs):
                errors.append(
                    f"{filename}: unexpected pdf_url for {target_url} "
                    f"(expected one of {sorted(expected_pdfs)}, got {sorted(actual_pdfs)})"
                )
    return errors


def _format_rate(matched: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{matched / total * 100:.1f}%"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate retired CAAC /XXGK/XXGK/ URLs to /xxgk/fdzdgknr/ URLs using "
            "the official JPAAS list API. Dry-run unless --apply is given."
        )
    )
    parser.add_argument("--state", default=str(DEFAULT_STATE), help="state JSON path")
    parser.add_argument("--js-dir", default=str(DEFAULT_JS_DIR), help="JS export directory")
    parser.add_argument(
        "--categories",
        default=",".join(sorted(CATEGORIES.keys(), key=int)),
        help="comma separated category ids to migrate (default: all 22)",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=100,
        help="JPAAS list page size (default: 100)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply migrations to state, downloads.json, JS/*, and manifest.json",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    categories = [item.strip() for item in args.categories.split(",") if item.strip()]
    unknown = [cat for cat in categories if cat not in CATEGORIES]
    if unknown:
        print(f"Unknown category ids: {', '.join(unknown)}", file=sys.stderr)
        return 1
    if not categories:
        print("No category ids to migrate", file=sys.stderr)
        return 1
    if args.page_size <= 0:
        print("--page-size must be > 0", file=sys.stderr)
        return 1

    # Lazy import so pure functions and unit tests run without jpaas_api present.
    from src.jpaas_api import JPAAS_CATEGORY_KEYS, JpaasListFetcher

    unsupported = [cat for cat in categories if cat not in JPAAS_CATEGORY_KEYS]
    if unsupported:
        print(f"Categories not supported by JPAAS API: {', '.join(unsupported)}", file=sys.stderr)
        return 1

    js_dir = Path(args.js_dir)
    storage = Storage(args.state)
    state = storage.load()

    scoped_state_docs = {cat_id: state.documents.get(cat_id, []) for cat_id in categories}
    scoped_js_rows = _load_js_rows_for_categories(js_dir, categories)

    new_items_by_cat: dict[str, list] = {}
    with JpaasListFetcher() as fetcher:
        for cat_id in categories:
            items = fetcher.fetch_all_items(cat_id, page_size=args.page_size)
            new_items_by_cat[cat_id] = items
            print(
                f"Fetched {cat_id:>2} ({CATEGORIES.get(cat_id, cat_id)}): {len(items)} items"
            )

    url_map, stats_by_cat = plan_url_migrations(
        scoped_state_docs,
        new_items_by_cat,
        js_rows_by_cat=scoped_js_rows,
    )

    print(f"\nState: {args.state}")
    print(f"JS dir: {args.js_dir}")
    print(f"Categories inspected: {', '.join(categories)}")

    total_legacy = 0
    total_matched = 0
    total_tier1 = 0
    total_tier2 = 0
    total_tier3 = 0
    total_unmatched = 0
    total_ambiguous = 0

    for cat_id in categories:
        st = stats_by_cat.get(cat_id)
        if not st:
            continue
        total_legacy += st["total_legacy"]
        total_matched += st["matched"]
        total_tier1 += st["tier1"]
        total_tier2 += st["tier2"]
        total_tier3 += st["tier3"]
        total_unmatched += st["unmatched"]
        total_ambiguous += st["ambiguous"]
        print(
            f"  [{cat_id:>2} {CATEGORIES.get(cat_id, cat_id)}] "
            f"legacy={st['total_legacy']} matched={st['matched']} "
            f"({_format_rate(st['matched'], st['total_legacy'])}) "
            f"tier1={st['tier1']} tier2={st['tier2']} tier3={st['tier3']} "
            f"unmatched={st['unmatched']} ambiguous={st['ambiguous']}"
        )
        for sample in st["samples"]:
            print(f"    sample: {sample}")

    print(
        f"\nTotal: legacy={total_legacy} matched={total_matched} "
        f"({_format_rate(total_matched, total_legacy)}) "
        f"tier1={total_tier1} tier2={total_tier2} tier3={total_tier3} "
        f"unmatched={total_unmatched} ambiguous={total_ambiguous} "
        f"url_map={len(url_map)}"
    )

    if not url_map:
        print("Nothing to migrate.")
        return 0

    if not args.apply:
        print("Dry-run only. Re-run with --apply to write the changes.")
        return 0

    pdf_snapshot = _snapshot_js_pdf_urls(js_dir, url_map)
    counts = storage.apply_url_migrations(url_map, js_dir=str(js_dir))
    manifest = regenerate_manifest(js_dir)
    print(
        f"Applied migrations: state={counts['state']}, "
        f"downloads={counts['downloads']}, js={counts['js']}"
    )
    print(f"Regenerated {js_dir / 'manifest.json'} (totalCount={manifest['totalCount']})")

    pdf_errors = _verify_js_pdf_urls(js_dir, pdf_snapshot)
    if pdf_errors:
        print("ERROR: pdf_url verification failed after migration!", file=sys.stderr)
        for err in pdf_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("Verified: zero historical pdf_url entries lost.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
