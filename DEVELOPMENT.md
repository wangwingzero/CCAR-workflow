# Development Guide

## Overview

`CCAR-workflow` monitors the CAAC website for newly published documents. A daily
GitHub Actions job crawls all 22 public-information categories, diffs the result
against `data/regulations.json`, downloads/renames PDFs, mirrors them to
Cloudflare R2, exports mini-program data and `JS/manifest.json` to `JS/`,
uploads `data/v1/{regulation,normative,specification,manifest}.json` to R2
(pulled directly by the static server), notifies subscribers, and commits the
new state back to the repo.

## Tech Stack

- Python 3.12+ (CI uses 3.12; `requires-python = ">=3.12"`)
- `uv` for dependency and Python management (`uv.lock` is committed)
- Patchright (anti-detection Playwright) for WAF-protected pages
- `httpx` for the jpaas list API, so-gov search API, and R2 Worker
- `BeautifulSoup` + `lxml` for detail-page parsing
- `loguru` for logging

## Module Map

| Module | Responsibility |
| --- | --- |
| `src/main.py` | CLI, 7-step pipeline, download-retry queue, notification filtering |
| `src/crawler.py` | jpaas + so-gov hits → `Document`, detail metadata, attachment download, partial-annex fallback, WAF detection, filename generation |
| `src/search_api.py` | `api.so-gov.cn/query/s` client, keyword fan-out, URL normalization, column-code → category mapping |
| `src/jpaas_api.py` | CAAC new `jpaas` Ajax list API across all 22 categories (`组配分类list` + `民航规章_list` for category 13) |
| `src/was5_api.py` | Legacy CAAC was5 column lists (retired with HTTP 404 in 2026-12; retained for historical compatibility) |
| `src/storage.py` | state load/save, change detection (new/updated/reposted), JS/JSON atomic export, purge |
| `src/notifier.py` | Email (SMTP_SSL), PushPlus, Telegram (MarkdownV2 with plain fallback) |
| `src/r2_uploader.py` | PDF upload via Worker proxy, public-URL index, legacy host normalization |
| `scripts/` | CI artifact merge, download/index verification, category repair, URL migration (`migrate_urls.py`) |

## Pipeline (`src/main.py`)

1. **Crawl** — `CaacCrawler.fetch_all_categories()` combines the authoritative
   `jpaas` official list (all 22 categories) with `SoGovSearch.fetch_recent()` as
   fallback. New `/xxgk/fdzdgknr/` URLs are normalized to
   `https://www.caac.gov.cn/...`, classified by both new `/xxgk/fdzdgknr/<CODE>/`
   and legacy `/XXGK/XXGK/<CODE>/` paths (falling back to the list item's
   `category_id` for direct attachment rows such as `统计数据(12)`), and
   attachment-only hits are resolved back to their detail page.
2. **Detect** — `Storage.detect_changes()` compares by URL:
   - known URL + tracked-field change → `updated`
   - unknown new `/xxgk/fdzdgknr/` URL matching a unique legacy `/XXGK/XXGK/`
     record (same doc number, or same title+date across all 22 categories) →
     recorded in `migrated_urls` and upgraded in-place (no duplicate notification
     or re-download; existing R2 `pdf_url` preserved)
   - unknown URL + same 文号 (any category), or same title+date for 13/14/15 →
     `reposted` (ignored)
   - otherwise → `new`
   Categories absent from the stored state are recorded as a baseline instead of
   being notified/downloaded in bulk.
3. **Download** — reuses `data/downloads.json` paths, renames to the canonical
   `{validity!}{doc_number}{title}{ext}` form, and falls back to `.txt` text
   extraction when no attachment can be downloaded (or when a long-body page
   only carries partial non-PDF supplementary annexes; see *jpaas List Source*).
4. **R2** — uploads 13/14/15 PDFs and records public URLs; missing URLs for
   newly downloaded PDFs abort the run.
5. **Export** — writes `JS/{regulation,normative,specification}.{js,json}` and
   `JS/manifest.json`, then uploads `data/v1/{regulation,normative,specification}.json`
   followed last by `data/v1/manifest.json` to R2 (skips `manifest.json` if any
   of the three data JSON uploads fails).
6. **Notify** — sends new documents, optionally filtered by
   `--notify-categories`; `--notify-updated` also merges metadata-changed
   documents (marked `🔄 [更新]` in plain text and with a badge in HTML).
   A `--notify 1` heartbeat also lists how many documents were detected in
   other categories (`其他分类新增: N 条`), so a "0 条" email still proves
   the run completed. When core-category health issues are detected (see
   *jpaas List Source*), the unified notification prepends a subscriber-friendly
   alert card (and overrides `--notify 0` so alerts are still delivered); if
   `ALERT_EMAIL_TO` is configured, a separate technical alert email with full
   diagnostics is also sent without affecting `EMAIL_TO`. Attachments are capped
   at 10.
7. **State** — commits the freshly merged state (skipped in `--days`,
   `--backfill-r2`, and `--dry-run` modes). When `--health-report` (or
   `HEALTH_REPORT_PATH`) is set, the core-category health report JSON is
   written out separately so CI gates can inspect it without polluting `data/`
   or `JS/`.

All default paths (`data/`, `JS/`, `downloads/`) are anchored to the repository
root via `PROJECT_ROOT` in `src/main.py`, so the CLI can run from any working
directory. An explicitly passed relative `--download-dir` is still resolved
against the current directory.

### Download retry queue

Failed downloads are persisted to `data/download_retry.json` with an attempt
counter. The next incremental run merges those documents back into the download
list; the entry is removed on success and abandoned after
`MAX_DOWNLOAD_ATTEMPTS` (3), with an ERROR log.

## Category Repair

Historical state rows were grouped by the old was5 search channel, so categories
17/18/28/29 contained documents whose URLs belong to other XXGK columns. The
`scripts/repair_categories.py` helper re-classifies rows with
`src.search_api.classify_url()` (URL column code), drops exact duplicate rows,
and keeps rows whose URL cannot be classified. It is a dry-run by default:

```bash
uv run python scripts/repair_categories.py --categories 17,18,28,29
uv run python scripts/repair_categories.py --categories 17,18,28,29 --apply
```

Only `data/regulations.json` is rewritten; R2 objects, local attachments, and JS
exports are untouched (13/14/15 are never re-categorised).

## Search API Notes

- Endpoint: `POST https://api.so-gov.cn/query/s`, `siteCode=bm70000001`,
  `pageSize=20`, `maxPage=10`.
- The site truncates date filtering silently, so `fetch_keyword_wide()` also
  scans without a time filter and applies the cutoff locally.
- `date_from_url()` prefers `tYYYYMMDD` / `P0YYYYMMDD` in the URL over the API
  `docDate`, which is sometimes the 成文日期 and would hide new documents.
- HTTP 403/429 or API `code=-101` raises `SearchBannedError`; in the dual-source
  pipeline (`jpaas` + `so-gov`), the run only aborts when `so-gov` is banned
  **and** `jpaas` returns 0 items.
- `normalize_caac_url()` normalizes new `/xxgk/fdzdgknr/` links (including
  relative or `http://` links) to `https://www.caac.gov.cn/xxgk/fdzdgknr/...`,
  while leaving legacy `/XXGK/XXGK/` URLs as `http://www.caac.gov.cn/...` for
  state compatibility. Regional bureau subdomains (`xn./hd./zn.caac.gov.cn`) and
  index pages (`/index.html` or trailing `/`) classify as `0` (UNCLASSIFIED).
- Column codes map to categories for both legacy `/XXGK/XXGK/<CODE>/` and new
  `/xxgk/fdzdgknr/<CODE>/`, e.g. `MHGZ→13`, `GFXWJ→14`, `BZGF`/`bzgf/xybz`→15,
  `TZTG`/`tzgg`→9, `GATSHHZ`/`gathz`→17, `GJGY→18`, `JYTNDF`/`jytadf`→28,
  `ZFWZNDBB→29`, `FLFG`/`flfg/fl`→47. Unknown codes land in `0` (UNCLASSIFIED)
  and are not exported.

## jpaas List Source

The legacy `/was5/web/search` list endpoint began returning HTTP 404 in 2026-12
(`src/was5_api.py` is kept only for legacy compatibility). All 22 public
information categories now read the official CAAC `jpaas` Ajax list source,
complemented by `so-gov` as fallback:

- **Endpoint & params** —
  `GET https://www.caac.gov.cn/api-gateway/jpaas-publish-server/front/page/build/unit`
  with `parseType=bulidstatic` (exact upstream spelling — do not change to
  `buildstatic`) and `unitType=ajax-xxgk`. Responses wrap HTML in
  `{"success": true, "data": {"html": "..."}}`. The default `pageId` points to
  the main public-information entry `/xxgk/index.html`
  (`DOezZMFu10VTHYdG98M94`, synced with `DEFAULT_REFERER`). On HTTP/API failure
  or an empty first page for core categories, `JpaasListFetcher` attempts at
  most one on-demand `pageId` refresh per run by parsing `XXGK_INDEX_URL`.
- **Two-section portal & 22-category coverage** — `JPAAS_CATEGORY_KEYS` maps
  every category ID across all 22 columns spanning both portal sections:
  「政策文件」 (top-left sidebar, housing `民航规章` / `规范性文件`) and
  「法定主动公开内容」 (underlying `xxgkType=xxgk_combination` and `xxgkId=6/7`
  remain unchanged). Multi-key merges include `法律 + 行政法规 → 47` and
  `政策发布 + 市场/价格管理 → 10`. For **民航规章 (13)**, `JpaasListFetcher`
  merges `组配分类list` (`xxgkId="6"`) with `民航规章_list` to combine
  `CCAR部号` + `有效性` + `发文日期`; detail-page metadata such as
  `交通运输部令...` never overwrites an existing `CCAR-` doc number.
- **Core category health checks (13/14/15)** — `CrawlHealthReport` records two
  anti-outage signals for `CORE_GUARDED_CATEGORIES`:
  - **Signal A (`error`, outage)** — page-1 list request failure or `0` raw
    rows *before* date filtering (`list_fetch_failed` / `list_empty_raw`), plus
    `民航规章_list` failure or `0` rows (`reg_list_failed` / `reg_list_empty`).
    During quiet periods when category 13 has raw rows but no new documents in
    the lookback window, a lightweight `pageNo=1, pageSize=5` probe verifies
    `民航规章_list`.
  - **Signal B (`warning`, structural drift)** — fetches both sidebar trees
    (`组配分类子栏目` and `政策文件主题分类子栏目`) to verify keys `6/7/8`
    exist and have `infoNum > 0` (`tree_fetch_failed` / `tree_key_missing` /
    `tree_key_empty`), and flags `page_id_drifted` whenever the on-demand
    `pageId` refresh switches to a new ID.
- **Dual-source merge & detail visits** — `jpaas` rows take priority over
  `so-gov` fields when deduplicating by normalized URL, and a `jpaas` outage is
  logged and tolerated so `so-gov` can still run. Categories 13/14/15 still make
  at most one detail-page visit while newer than `DETAIL_VISIT_MAX_AGE_DAYS`
  (30) to fill missing `office_unit` / `sign_date`.
- **Redesigned detail pages & partial-annex fallback** — Detail parsing handles
  the new `div.xxgkxx_top` metadata block, `div.artcle-content` (exact upstream
  spelling, missing `i`) / `#article-content` body containers, and
  `/cms_files/.../attach/` attachments. When a page has **no `.pdf`**, contains
  long regulation text (`>= 1000` chars), and only links partial non-PDF
  annexes, the crawler skips downloading the single supplementary file and saves
  the full body as `.txt` with all attachment links appended at the end.
- **URL migration (`scripts/migrate_urls.py`)** — Rewrites historical legacy
  `/XXGK/XXGK/` URLs to their matched new `/xxgk/fdzdgknr/` URLs across
  `data/regulations.json`, `data/downloads.json`, and `JS/*` (rebuilding
  `JS/manifest.json` and asserting zero loss of existing `pdf_url` entries).
  **Never touches `data/r2_uploads.json`.** Dry-run by default:

```bash
uv run python scripts/migrate_urls.py
uv run python scripts/migrate_urls.py --categories 13,14,15 --page-size 100 --apply
```

## Data Contracts

`data/regulations.json`:

```json
{
  "documents": {
    "13": [
      {"title": "...", "url": "...", "category_id": "13", "doc_number": "...",
       "validity": "有效", "office_unit": "...", "sign_date": "...",
       "publish_date": "...", "pdf_url": "...", "has_pdf": true}
    ]
  }
}
```

Legacy top-level arrays (`regulations`, `normatives`, `standards`) are still
written for backward compatibility.

`data/downloads.json` maps document URL → `{relative_path, updated_at}`;
`data/r2_uploads.json` maps the same relative path → public URL.

JS export format:

```js
var data = [ ... ];
module.exports = { regulationData: data };
```

The accompanying `.json` file contains the same array for direct HTTP loading;
`JS/manifest.json` carries counts and sha256 hashes.

## File Naming

```
{validity!}{doc_number}{title}{ext}
```

- `validity` is empty/`有效` → no prefix; otherwise `失效!` / `废止!` etc.
- Illegal Windows characters are replaced with `_`; names are capped at 200
  UTF-8 bytes (extension preserved).

## CI

`.github/workflows/check-updates.yml` (daily at 07:25 UTC + manual dispatch):

1. checkout, then **fast-forward to the branch tip** (`git reset --hard origin/main`)
2. `uv sync --frozen` → Patchright Chromium
3. run the crawler with `NOTIFY_CATEGORIES=9,10,13,14,15,16`, optional
   `ALERT_EMAIL_TO`, and `--health-report "$HEALTH_REPORT_PATH"` writing to
   `${{ runner.temp }}/caac-health-report.json`
4. verify `JS/manifest.json` (generated by `src.main` before R2 upload) matches
   the three exported JSON files without overwriting `lastUpdated`
5. static server pulls `data/v1/{regulation,normative,specification,manifest}.json`
   directly from R2 (legacy CI SSH push step and `STATIC_SSH_*` secrets retired)
6. commit `data/` + `JS/` — **only when
   `github.repository == 'wangwingzero/CCAR-workflow'`**; forks skip this step
   and should keep scheduled Actions disabled (see *Fork Workflow* below)
7. `Check core category health` gate (after `Commit state update`, so healthy
   categories still persist state without duplicate notifications on the next
   run): emits `::error::` and exits `1` (red CI) when Signal A errors exist,
   emits `::warning::` and stays green when only Signal B warnings exist
8. upload `downloads/` as an artifact and prune old workflow runs

`.github/workflows/validate-so-gov.yml` checks `classify_url` (both legacy and
new paths), runs live `jpaas` list (`13/14/15/9`, verifying Signal A raw counts
and category-13 `民航规章_list`, plus Signal B sidebar-tree warnings) and
`so-gov` search smoke tests, compares recall against the committed state, softly
probes the legacy 404 URL without failing the run, and finishes with a dry run.

Jobs run with `TZ=Asia/Shanghai`; keep date/cutoff logic in Beijing time.

### Why the state commit does not rebase

`data/*.json` and `JS/*` are machine-generated and rewritten in full every run
(`JS/manifest.json` even embeds a per-run sha256/totalCount), so they are
snapshots, not patches.

For `schedule` events `github.sha` is the default-branch head *at trigger time*.
The concurrency queue (`cancel-in-progress: false`) can delay the job by minutes,
so a scheduled run can start on a commit that is already behind — and it will
then commit a full stale snapshot. With two such runs, `git pull --rebase`
conflicts on every generated file, and `git rebase --abort` returns to the same
stale base, so all three retries reproduced the identical conflict. This is
exactly what failed run 44348423270:

```
Auto-merging JS/manifest.json
CONFLICT (content): Merge conflict in JS/manifest.json
Auto-merging data/downloads.json
CONFLICT (content): Merge conflict in data/downloads.json
❌ Could not push state update after 3 attempts
```

The workflow therefore:

- fast-forwards to the branch tip **before** crawling, so the run works on
  current code and current state; and
- commits only the files this run actually rewrote: it parks those paths, does
  `git reset --hard origin/main`, copies the parked files back, and pushes a
  single new commit. No content merge happens, so no conflict is possible.
  Files this run did not write (e.g. `data/downloads.json` under
  `--no-download`) keep the remote version instead of being clobbered by a stale
  local copy; files another run created are preserved.

`scripts/check_state_commit.sh` extracts those two `run:` blocks straight from the
workflow file and replays the race scenarios locally (stale base, late push,
identical content, untouched file) — run it after editing the workflow:

```bash
bash scripts/check_state_commit.sh   # needs git + ruby; exit 0 = pass
```

## Fork Workflow

Forks that keep the scheduled job enabled used to diverge permanently: both the
fork and upstream commit regenerated `data/*.json` and `JS/*`, so the same
machine-generated files were rewritten on two unconnected histories and the
fork could never fast-forward again (merging back reintroduces stale data,
including the pre-fix category mislabelling).

The `Commit state update` step is therefore guarded:

```yaml
      - name: Commit state update
        if: github.repository == 'wangwingzero/CCAR-workflow'
```

Skipping `Commit state update` keeps a fork fast-forwardable by preventing
branch divergence, **but** if the fork keeps scheduled Actions enabled, its
`data/regulations.json` stays permanently frozen at the sync date. Because the
crawler uses a 30-day lookback window for categories 13/14/15 (14 days for the
remaining categories), a frozen state causes the same documents within the
window to be repeatedly treated as "new" and emailed every day.

Therefore, forks should keep scheduled Actions **disabled**. If you need email
updates, add subscriber addresses to the upstream repository's `EMAIL_TO` Secret
(comma-separated). To pull a diverged fork up to date, **discard** its own
state commits instead of merging them:

```bash
gh repo sync <owner>/CCAR-workflow --source wangwingzero/CCAR-workflow --force
```

Caveat: the guard hardcodes the canonical `owner/repo`. Renaming or transferring
upstream silently disables the state commit (the job still succeeds); update the
string when that happens. `FORK_SYNC_FOR_AI.md` holds the step-by-step runbook.

## Local Development

```bash
uv sync
uv run patchright install chromium
uv run python -m src.main --days 7 --no-notify --dry-run
uv run python -m unittest discover -s tests -v
```

Environment variables and data files are documented in `README.md`.

### Troubleshooting

- **WAF / 502 page** — the crawler retries with exponential backoff and detects
  known WAF markers; keep request pacing at 1.2–2 s and detail-page delays at
  2–5 s.
- **`InvalidURL: Invalid port: ':1]'` locally** — a malformed `NO_PROXY`
  environment variable (e.g. `[::1]`) breaks httpx. Unset/fix `NO_PROXY`, or
  use `httpx.Client(trust_env=False)` in ad-hoc scripts.
- **Chinese console garbling on Windows** — set `PYTHONIOENCODING=utf-8`.
- **Working directory** — default data/JS/download paths are anchored to the
  repository root, so the CLI works from any directory. Only an explicitly
  passed relative `--download-dir` is resolved against the current directory.
