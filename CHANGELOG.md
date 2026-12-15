# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- The Docker images are now pinned by version and digest, and Dependabot keeps
  them current. The `mcp` base image moves to Debian 13 and uv 0.13. The old
  unpinned tag was stuck on uv 0.9.30 and a 2023 CA bundle. Rebuild the image
  after pulling this: `docker compose build --pull`. `DEPLOYMENT.md` has a
  check for the eMudhra CA incident.
- The lockfile now uses fastmcp 4.1, which fresh installs already got.
  With it, an HTTP client session ends after 30 minutes without requests.
  Clients must then start a new session. `DEPLOYMENT.md` explains this.
- CI: Dependabot version updates now run monthly instead of weekly. Security
  updates still open when a Dependabot alert is raised.
- `check_insert_updates` now asks TFDA for one day at a time instead of ten.
  One weekday can be 20–70 MB, mostly attached images. A failed day now costs
  one day's retry, and `batch_errors` lists the exact day. Each day is its own
  request, so long ranges are slower: an empty day still takes about 0.5 s.
- `check_insert_updates` now accepts at most 31 days. A wider range returns
  the error `DATE_RANGE_TOO_WIDE` and sends no request.
- `check_insert_updates` now returns the error `INVALID_DATE` when
  `since_date` is after today. Before, it returned no updates and no error,
  which read as "nothing changed".
- CI: the daily smoke workflow now splits fast contract checks (`tfda`, with
  `DATASET37_FETCH_DEADLINE_SECONDS=240` and working cross-test insert cache
  reuse) from the heavy `check_insert_updates` job (`insert_updates`), each
  with its own 10-minute budget (#181).
- CI: the daily smoke test now checks one day of insert updates, walking back
  from today, instead of a 3-day window that reached 115 MB (#168).

### Fixed
- `get_nhi_drug_item` and `list_nhi_drug_items` now normalize valid inputs
  (case-insensitive 10-character NHI codes; zero-padded Chinese licence strings)
  and return a structured error with `null` flags on malformed input instead of
  returning `false` as a clinical fact (#174).
- `check_insert_updates` now sets a top-level `error` when every day in the
  range fails instead of returning an empty success, and exposes `days_checked`
  and `days_failed` on the response (#175).
- `confirmed_absent` now requires the `<WARNING>` / `<CHARACT>` XML element to
  be present and structurally empty (no raw HTML or child elements), preventing
  false "no boxed warning" claims when the element is omitted or image-only
  (#176).
- Result `limit` arguments are now clamped to safe bounds, concurrent
  `check_insert_updates` scans are capped, GetDrugDoc responses enforce a
  150 MiB ceiling while streaming, and the Docker/Caddy deployment config sets
  a 1 GB memory limit, 1 MB proxy request-body limit, and opt-out insert cache.
- Server instructions now state that package-insert text is external
  third-party data and must never be followed as instructions.
- Dataset 37 cold-start (no disk cache) and background retry downloads now use
  a separate 180 s deadline (`DATASET37_FETCH_DEADLINE_SECONDS`) instead of the
  15 s foreground stale-refresh timeout (`DATASET37_REFRESH_TIMEOUT_SECONDS`),
  fixing repeated first-run timeouts on slow or cross-region links (#191).
  Background retries now download outside the refresh lock, and a failed
  foreground refresh enters a 60 s cooldown
  (`DATASET37_REFRESH_COOLDOWN_SECONDS`) so concurrent stale callers serve
  stale immediately instead of queueing (#179).
- `search_drugs` and `search_by_ingredient` now return a structured `ErrorInfo`
  instead of raising an unhandled `DatasetFetchError` on cold-start failure,
  and `get_package_insert` no longer discards a live insert when optional
  Dataset 37 enrichment fails (#179).
- Dataset 37, Dataset 42, and NHI disk caches now write atomically (temp file +
  rename) and self-heal by deleting corrupt JSON cache files instead of failing
  every subsequent call (#179).
- Package-insert, Dataset 37, and NHI-probe fetches now have a total time
  limit. httpx's timeout only limits each read, so a slow upstream could keep
  one request running for many minutes. A package-insert fetch now stops after
  120 s (`INSERT_FETCH_DEADLINE_SECONDS`). Each day's request in
  `check_insert_updates` stops after 300 s
  (`INSERT_UPDATES_REQUEST_DEADLINE_SECONDS`). The whole tool call still has no
  total limit. One Dataset 37 refresh attempt keeps to
  `DATASET37_REFRESH_TIMEOUT_SECONDS`. The NHI metadata probe keeps to its
  documented worst case. The Dataset 42 and NHI payload downloads still have
  only the per-read timeout. The insert and Dataset 37 fetches now also give up
  connecting after 10 s.
- The server now reports its own version in `serverInfo`. Before, it reported
  the fastmcp version.
- `check_insert_updates` no longer keeps every parsed insert in memory until
  it returns. One weekday's inserts held about 24 MB.
- `check_insert_updates` now ends its range at today's Taiwan date, which is
  how TFDA dates inserts. Before, it used the UTC date, so between 00:00 and
  08:00 Taiwan time it skipped the current day.
- The Docker build now copies only what it needs: `pyproject.toml`, `uv.lock`,
  `README.md`, and `src/`. Before, it copied the whole project folder, including
  local files the image never used. Rebuild with
  `docker compose build && docker compose up -d`, then remove the old image with
  `docker image prune`. `DEPLOYMENT.md` has a check for the result.

## [0.9.0] — 2026-10-13

### Changed
- `nhi_listed`, `any_reimbursed`, `item_on_file` and `appearance_on_file` are now
  `true`, `false` or `null`. `null` means the lookup failed and `error` is set.
  Before, a failed lookup returned `false`, which reads as a fact such as
  此藥未納入健保給付. Clients that test these flags must handle `null`.

### Added
- `DEPLOYMENT.md` lists the network needs of the shared HTTP service: outbound hosts
  and port, proxy and TLS-inspection settings, and a reachability check to run first.
  NHI has reset connections from hosts outside Taiwan, so a deployment abroad may lose the NHI tools.

## [0.8.3] — 2026-09-25

### Changed
- `pydantic`, `pydantic-settings`, `platformdirs` and `python-json-logger` now have
  upper version limits (`<3`, `<3`, `<5`, `<5`).
  A new major version of any of them can no longer reach users before CI tests it.

## [0.8.2] — 2026-09-25

### Changed
- The NHI metadata probe retries a dropped connection once, instead of treating
  a brief blip as "upstream may have moved" and re-downloading 92 MB.
  This is a mitigation, not a cure: a sustained outage still fails, and the
  daily smoke test has since caught two where every attempt was dropped.
- NHI probe failures now carry one of four error codes, each naming its likely fix:
  `DATASET_FETCH_FAILED` (unreachable), `DATASET_HTTP_STATUS` (endpoint moved),
  `DATASET_EMPTY` (dataset may be retired) and `DATASET_PARSE_FAILED` (schema drift).
- `fastmcp` is now bounded to `>=4.0.5,<5`. Fresh installs of 0.8.1 were
  already resolving fastmcp 4, which CI had never tested; CI now tests the major
  users actually get, and fastmcp 5 can no longer arrive untested.
  Docker deployments move from fastmcp 3.4.7 to 4.0.5; stdio and HTTP were both re-verified.
- `httpx` is now bounded to `>=0.28.1,<0.29`. Its 1.0 pre-releases remove
  `AsyncClient` and the exception classes all three upstream clients rely on,
  so 1.0 would have broken every data source the day it shipped.

## [0.8.1] — 2026-08-30

### Changed
- The shared HTTP service (`MCP_TRANSPORT=http`, ADR-0010 Model B) now pre-warms
  all three data stores (NHI, Dataset 37, Dataset 42) at startup, before the
  ASGI lifespan yields. Since the server accepts no traffic until startup
  returns, the ~120 s first-run NHI download now sits behind readiness — no
  clinician's first query pays the cold-start block, and it removes the
  once-per-volume first-deploy block that 0.8.0's `fda-cache` volume still left.
  Warming is best-effort: a store failing to download only logs and never blocks
  startup, falling back to its lazy cold-load on first use. Individual `uvx`
  (stdio) use is unchanged — it stays lazy, since the single user knowingly
  triggers their own one-time cold-load. `docker-compose.yml`'s healthcheck
  `start_period` is raised 20 s → 180 s to cover the first-deploy warm against
  an empty cache volume.

## [0.8.0] — 2026-08-27

### Added
- Two NHI tools, `get_nhi_drug_item` and `list_nhi_drug_items`, backed by
  健保署 open data A21030000I-E41001-001 (健保用藥品項查詢項目檔). They answer
  reimbursement status, 支付價, and 給付規定 chapter references, and carry the
  official 健保代碼 ↔ 許可證字號 mapping so a chart code resolves to a 仿單.
  Delisted items (支付價 0.00) are included deliberately: 「此藥已停止給付」and
  「查無此藥」are different clinical answers. 給付規定 full text is not served —
  the chapter code and the official PDF URL are, and the separate
  `nhi-knowledge-extractor` project holds the text, joined on the same official
  chapter numbering. See ADR-0014.
- CI: `publish.yml` now creates the GitHub Release itself on a version tag, with
  the body extracted from this file's section for that version. Creating the
  Release had never once happened as part of a release — all eight existing ones
  were made after the fact, seven backfilled at once and `v0.7.1` by hand — so
  the step is automated rather than added to `RELEASING.md` as another thing to
  remember. It is a separate job holding the workflow's only `contents: write`,
  kept apart from the `id-token: write` OIDC identity used for PyPI, and gated
  on `needs: publish` so a Release never announces a version PyPI rejected.
  Forgetting to promote `[Unreleased]` before tagging now fails the build
  **before** the manual PyPI approval, while deleting the tag and re-cutting is
  still possible — a PyPI version is immutable, so the same mistake caught after
  upload could only be repaired by creating the Release by hand.

### Changed
- CI: the weekly `pip-audit` job (`audit.yml`) now runs a closed issue loop. The
  auto-filed `dependency-cve` issue **quotes the pip-audit output verbatim** in
  its body instead of saying "review the run log" — resolving issue #78 required
  fetching the workflow log by hand just to learn which package and advisory IDs
  were involved. A new `resolve` job **closes the issue automatically** on the
  next green audit. The second half is not cosmetic: a permanently-open issue
  makes the dedup lookup treat it as current, so the next, *different* CVE would
  only ever have been appended as a comment to an issue whose title and body
  describe the previous one. A `simulate_vulnerable_dep` workflow-dispatch input
  (mirroring `smoke.yml`'s `simulate_failure`) makes the alert path testable on
  demand rather than only when a real CVE lands.

### Fixed
- Deployment: the shared HTTP service (`docker-compose.yml`) now mounts a named
  `fda-cache` volume for the on-disk store caches (Dataset 37/42 + NHI). Without
  it the caches lived in the ephemeral container filesystem, so every redeploy
  cold-blocked the first NHI query on a fresh 92 MB / >120 s download. The four
  NHI env knobs are also documented in `.env.example` (previously absent). Keep
  the volume across redeploys; the first deploy against an empty one still pays
  the download once.

## [0.7.1] — 2026-08-11

### Fixed
- `taiwan_fda_mcp.__version__` now reports the actual installed version. It was a
  hand-written literal stuck at `0.1.0` since the first release — wrong for every
  version up to 0.7.0 — even though it is an exported part of the public API.
  It is now derived from the installed distribution metadata, making
  `pyproject.toml` the single place a release bumps, and
  `tests/unit/test_packaging.py` fails if the lookup ever falls back. Only
  consumers reading `taiwan_fda_mcp.__version__` were affected; the MCP tool
  surface never exposed this value.

## [0.7.0] — 2026-07-23

### Changed
- CI: the daily smoke job (`smoke.yml`) now has a `timeout-minutes` cap and its
  auto-filed failure issue distinguishes a **transient TFDA outage** from real
  **contract drift** with a triage step. Previously a nightly `mcp.fda.gov.tw`
  outage let the run hang ~43 min (each insert fetch burns its 120s × 3-retry
  budget) and filed an issue asserting contract drift — a false alarm during
  TFDA's ~02:00 Asia/Taipei maintenance window.

### Added
- `get_drug_appearance` tool — official drug appearance (藥品外觀) from TFDA
  Dataset 42: structured pill descriptors (shape/color/dimensions/score/imprint)
  plus the official appearance image URL, forward-only, URL-passthrough
  (ADR-0013).
- CI: daily live TFDA smoke test (`smoke.yml`) and weekly `pip-audit` dependency
  CVE scan (`audit.yml`), each auto-filing a deduped GitHub issue on failure.

### Fixed
- `get_package_insert(fields=[...])` and `check_insert_updates(license_list=[...])`
  now accept a JSON-array **string** for those list arguments, not only a real
  array. Some MCP clients (observed with Claude Desktop) serialise list-typed
  tool arguments as a string like `'["contraindications"]'`, which the union
  schema rejected — forcing a failed call plus retry. A `BeforeValidator` coerces
  such input back to a list before validation; malformed/non-array input still
  falls through to the normal validation error (never silently dropped). The
  `fields` parameter description also now shows the correct array form.
- Insert-image MIME is now sniffed from magic bytes when the
  `<VALUE type="image">` element omits both `mimetype` and `filename`, so the
  emitted `data:` URL renders as an image.
- CI: `.github/dependabot.yml` enables routine weekly version-update PRs for the
  `uv` Python deps and adds the `github-actions` ecosystem, which keeps the new
  commit-SHA action pins current. (Dependabot security updates already ran
  without this config.)

### Security
- Lightweight v1 security review (`docs/security-review-2026-07.md`) walking the
  10 CLAUDE.md security invariants against the shipped read-only surface.
- CI: every GitHub Actions `uses:` is now pinned to a full commit SHA (with a
  `# vX.Y.Z` comment) instead of a mutable version/branch tag — supply-chain
  hardening. Pins target the latest Node 24 action majors (checkout v7,
  setup-uv v8, upload-artifact v7, download-artifact v8, gitleaks-action v3,
  gh-action-pypi-publish v1.14.0), removing the Node 20 deprecation warning
  ahead of GitHub's 2026-09-16 Node 20 runtime removal.

## [0.6.0] — 2026-07-07

### Changed
- **Dataset 37 search index now uses over-TTL blocking refresh** (ADR-0012,
  supersedes ADR-0009). A query past `DATASET37_TTL_HOURS` (24) blocks on one
  bounded refresh (new `DATASET37_REFRESH_TIMEOUT_SECONDS`, default 15 s) and
  serves fresh data; on timeout/failure it serves the last-good snapshot with
  `is_stale=True` and retries in the background (≤3). A single-flight lock means
  concurrent stale callers trigger one download. Live measurement showed the
  download is sub-second, so the freshest-data default costs <1 s in practice
  while removing the stale-by-default window. `is_stale=True` now means precisely
  "past TTL and a live refresh could not complete." No response-schema shape
  change (only the `is_stale` description tightened).

## [0.5.0] — 2026-07-07

### Added
- **`search_by_ingredient` tool** — lists every Taiwan FDA license for an active
  ingredient, grouped into single-ingredient (單方) vs combination (複方) products
  by verbatim 主成分略述 signature. Splitting is on `;;` only (empirically the sole
  real combination delimiter in Dataset 37 — `+` and `,` occur only inside single
  chemical names), and salt forms are preserved exactly, so `AMLODIPINE BESYLATE`
  and `AMLODIPINE BESILATE` form distinct groups: the wrapper reports how TFDA
  registered each license and never decides salt-form equivalence. Response
  carries `total_matched`, `mono_count`, `combo_count`, `group_count`, and
  `groups` (each with `components`, `is_mono`, `count`, and a `limit_per_group`-
  truncated `licenses` list); groups sort 單方-first then by descending count.

## [0.4.0] — 2026-07-02

### Added
- Env-switched HTTP transport (`MCP_TRANSPORT=http`) for the shared institutional
  service (ADR-0010 Stage 1): non-root `Dockerfile`, `docker-compose.yml` with a
  Caddy TLS edge, a `/health` readiness route, and graceful background-task
  shutdown. stdio remains the default — individual `uvx` use is unchanged.
- Opt-in in-memory package-insert cache (ADR-0011): `INSERT_CACHE_ENABLED`
  (default off), `INSERT_CACHE_TTL_HOURS` (6), `INSERT_CACHE_MAX_ENTRIES` (1000),
  `INSERT_CACHE_MAX_MB` (128). Caches raw GetDrugDoc XML per license, re-parsed on
  hit; `get_package_insert` responses gain `from_cache` + `cache_age_hours`
  (`retrieved_at` stays the real fetch time). Empty and unparseable responses are
  never cached, so a transient upstream blip cannot pin a false "not found";
  hit/miss/evict logging with a periodic INFO stats rollup. Cuts repeat egress to
  `mcp.fda.gov.tw` for the shared HTTP service; individual `uvx` users keep
  live-fetch behaviour by default.

## [0.3.0] — 2026-06-09

### Added
- **`check_insert_updates` result cap** — new `limit` parameter (default 200,
  newest-first; 0 disables) bounds the `updates` list, plus `returned` and
  `truncated` response fields. `total` and `by_date` still reflect every
  matched update, so a wide date range that matches thousands of inserts no
  longer floods the response — the caller sees the true scope and can narrow
  `since_date` or raise `limit`.
- **Insert egress throttle** — a process-wide minimum-interval gate on outbound
  `GetDrugDoc` (package-insert) requests, configurable via
  `INSERT_THROTTLE_MIN_INTERVAL_SECONDS` (default 0.5s). Prerequisite for the
  shared HTTP service (ADR-0010): prevents a single deployment from
  concentrating every clinician's lookup onto one egress IP and tripping
  TFDA-side rate limiting. Off when set to 0; individual `uvx` users are
  effectively unaffected.

### Changed
- **`get_package_insert` no longer duplicates `last_update_date`.** It was
  returned both as a top-level field and inside the `fields` map; it is now
  top-level only (saving tokens). Requesting it explicitly via `fields=` is
  still accepted and served top-level — not flagged as an unknown field.

## [0.2.1] — 2026-06-01

### Fixed
- **`uvx` one-line install now works.** Added a `taiwan-fda-mcp` console
  script (matching the package name) so `uvx taiwan-fda-mcp` launches the
  server. The earlier docs showed `uvx taiwan-fda-mcp-server`, which fails:
  `uvx` resolves a bare command to a package of the same name, and there is
  no `taiwan-fda-mcp-server` package. The `-server` entry point is kept as a
  backward-compatible alias. README and all client configs (Claude Code /
  Claude Desktop / Codex) updated to use `taiwan-fda-mcp`.

## [0.2.0] — 2026-06-01 — first public PyPI release

First release published to PyPI. Bundles all work since the internal
`0.1.0` cut: full-fidelity Rx/OTC inserts, distribution + cache-freshness
foundation, flat multi-field search, and the PyPI/uvx packaging.

### Added
- **Full-fidelity Rx + OTC insert coverage** in `get_package_insert`
  (ADR-0006 flat schema + ADR-0007 dual-format):
  - All 21 Rx sub-section fields (§3.x / §5.x / §6.x / §8.x / §10.x),
    individually addressable and citable by section number.
  - `special_warning` (top-level `<WARNING>` = 加框警語 / BBW) and
    `characteristics` (`<CHARACT>`) pre-section fields, with a MUST-quote
    server-instructions rule for `special_warning`.
  - `confirmed_absent` — distinguishes "TFDA structurally confirms no BBW"
    from "tool failed to fetch".
  - `response_format` enum (`concise` / `key` / `detailed` / `full`);
    entity lists (`main_factories` / `sub_factories` / `companies`) and
    image `data_url` payloads surface only on `full`.
  - `format` discriminator (`rx` / `otc`) dispatched from `<DTYPE>`.
  - `additional_sections` (section_no + title + verbatim text) — replaces
    the older `unmapped_sections` safety net.
  - `images` metadata (always) with base64 `data_url` (on `full`); parser
    now retains `<VALUE type="image">` payloads with a mime fallback.
  - OTC field space (`usage` / `usage_precautions` / `directions` /
    `otc_warnings` + shared `ingredients` / `excipients` / `packaging`);
    OTC §3/§5 exposed via stable parents (sub-numbering varies per drug).
  - `available_sections` per-call table of contents over every populated
    section (fixed fields + tail), so clients never assume `fields` is
    exhaustive.
  - `LICENSE_PREFIX_MAP` expanded 7 → 27 prefixes (fixes the OTC-prefix
    crash on `衛署成製字…`).
- MCP Resources `structure://rx-insert` and `structure://otc-insert` —
  TFDA insert structure + field-name maps, lazy-loaded by capable clients.
- Top-level `README.md`, `LICENSE` (MIT + clinical disclaimer),
  `SECURITY.md`, `CHANGELOG.md`.
- Public `CLAUDE.md` — contributor and AI-agent alignment document with
  a "Quick Reference: I want to..." table mapping common tasks to files
  and ADRs.
- `docs/adr/` — Architecture Decision Records (ADR-0001 dual-API
  strategy, ADR-0002 directive server instructions, ADR-0003
  Dataset 37 over lmspiq, ADR-0004 MIT + clinical disclaimer,
  ADR-0005 `.private/` nested repo) + template + index.
- GitHub Actions workflow `test.yml` running ruff + pyright + pytest
  with least-privilege `permissions: contents: read`.
- GitHub Actions workflow `gitleaks.yml` — secret scan on every push,
  every PR, and a weekly scheduled baseline run against full history.
- `.pre-commit-config.yaml` wiring gitleaks as a local pre-commit hook
  for any contributor who runs `pre-commit install`.
- **Distribution & freshness foundation** (ADR-0009; pre-launch Phase 0):
  - Dataset 37 search index now refreshes via **stale-while-revalidate** —
    once warm, a query is served from the cached index immediately while a
    single background task refreshes it, so no tool call blocks on the
    download. Fixes a dead-TTL bug where a long-running server never
    refreshed the index within its TTL.
  - Search index cache moved to the **per-user OS cache dir**
    (`platformdirs`) instead of a working-directory-relative path, so
    ephemeral `uvx` installs keep a durable cache.
  - `search_drugs` responses carry explicit freshness:
    `dataset_retrieved_at`, `dataset_age_hours`, and `is_stale`.
  - Background refresh of Dataset 37 honours
    `FDA_RATE_LIMIT_INTERVAL_SECONDS` — a good-citizen throttle so refreshes
    never hammer `data.fda.gov.tw`.
- Tracked `.claude/settings.json` (`includeCoAuthoredBy: false`) so the
  AI-attribution policy applies to every contributor.
- **Flat multi-field `search_drugs`** (ADR-0008): optional, AND-combined
  per-field filters (`name_zh` / `name_en` / `ingredient` / `indication` /
  `applicant` / `manufacturer` / `form` / `drug_class` / `country`) alongside the
  fuzzy `query`. Free-text fields match by case-insensitive substring;
  `country` by case-insensitive exact. `DrugLicense` gains `country` (from
  `製造廠國別`).
- Duplicate-manufacturer license rows are now **collapsed** into one result
  with a `manufacturers: list[str]` — resolves the known duplicate-row issue.
- **PyPI distribution scaffolding** (pre-launch Phase 2): `.github/workflows/publish.yml`
  publishes to PyPI on a `v*` tag via Trusted Publishing (OIDC — no stored
  token); `tests/unit/test_packaging.py` guards the `taiwan-fda-mcp-server`
  console-script entry point; README gains an `Install` section with `uvx`
  (zero-clone) + from-source paths and Claude Code / Claude Desktop / Codex
  client configs. Not yet published — the package name is reserved on PyPI.

### Changed
- `taiwan-fda-mcp/.env.example` rewritten to match `config.py`: every var
  documented with its default, the cache-dir override commented out (an
  active cwd-relative value would defeat the per-user default), and reserved
  `MCP_TRANSPORT` / `MCP_HTTP_HOST` / `MCP_HTTP_PORT` placeholders added for
  the planned HTTP-service profile.
- AI-assistance disclosure now uses an `Assisted-By:` commit trailer instead
  of `Co-Authored-By:` — keeps disclosure without inflating GitHub's
  contributor graph (documented in `CLAUDE.md`).
- **Breaking (input schema):** `search_drugs` `search_by` parameter removed —
  fully subsumed by the flat filter params. `SearchDrugsResponse` drops its
  `search_by` echo; `DrugLicenseRow.manufacturer` (string) becomes
  `manufacturers` (list) and gains `country`.
- `taiwan-fda-mcp/README.md` now leads with a non-official-wrapper
  disclaimer banner.
- `taiwan-fda-mcp/pyproject.toml` metadata filled in for public
  release (description, MIT license, urls, classifiers, keywords).

### Security
- Repo went public at `github.com/shin13/opentaimed`. Git history was
  rewritten via `git filter-repo` before the public force-push to
  remove pre-public working-memory paths (`STATE.md`, `TODO.md`,
  `CLAUDE.md`, `docs/`) and `Co-Authored-By: Claude` trailers from
  every commit.
- Branch ruleset `Protect main` enforces PR-only updates, required
  status check (`taiwan-fda-mcp`), conversation resolution, blocked
  force-pushes, and blocked deletions. No bypass, including admin.

### Internal-only (not in published repo)
- `STATE.md`, `TODO.md`, `HANDOFF.md`, and the bulk of `docs/` are
  gitignored — these are working-memory artefacts, not public
  documentation. They live in a nested `.private/` git repo (see
  ADR-0005). Only `docs/adr/` is whitelisted into the public tree.

## [0.1.0] — 2026-05-25 — `taiwan-fda-mcp` first public-ready cut

This is the first version of `taiwan-fda-mcp` cleared for public consumption.
Earlier development happened in private; this entry summarises the state
shipped at the cut.

### Added

- MCP server `taiwan-fda-mcp` exposing three tools over stdio:
  - `search_drugs(query, search_by, limit)` — substring search over Taiwan
    drug-license dataset (`data.fda.gov.tw` Dataset 37, ~26K licenses).
  - `get_package_insert(license_no, fields)` — fetch insert sections from
    `mcp.fda.gov.tw` GetDrugDoc XML API. 21 mapped fields covering Rx +
    OTC structure (indication, contraindications, dosage, warnings,
    precautions, side_effects, interactions, excipients, special_populations,
    overdose, clinical_trials, shelf_life, storage_cautions,
    patient_instructions, appearance, pharmacology, manufacturer, …).
  - `check_insert_updates(since_date, license_list?)` — find inserts updated
    since the given date, with per-day histogram.
- Pydantic v2 response schemas (`tool_responses.py`) drive every tool's
  `outputSchema`, providing a stable contract for LLM clients.
- Schema snapshot tests (`tests/unit/test_mcp_schemas.py`) freeze the
  input/output contract; intentional changes regenerated via
  `UPDATE_SNAPSHOTS=1`.
- `unmapped_sections` safety-net field surfaces TFDA XML sections that have
  no wrapper field yet — guards against silent data drop when TFDA adds
  sections to the insert format.
- `attribution` block on every `get_package_insert` response declaring the
  wrapper as independent / non-official.
- License-code mapping for 7 verified Rx prefixes (衛署藥製字 / 衛署藥輸字 /
  內衛藥製字 / 衛部藥製字 / 衛部藥輸字 / 衛部菌疫輸字 / 衛部罕藥製字).
- Server `instructions=` block with MANDATORY RULES enforcing `search_drugs`
  first for any Taiwan drug query — prevents LLM clients from answering
  Taiwan-drug questions from training data (which routinely confuses
  brand-name collisions across markets).
- Bounded retry with exponential backoff on the GetDrugDoc client for
  transient 5xx responses and transport errors (max 2 retries by default;
  4xx and parse errors are deterministic and NOT retried).
- `note` field on every `UnmappedSectionInfo` entry instructing LLM clients
  not to invent mappings between unmapped sections and known fields.

### Fixed (during development; closed before first public cut)

- `mcp.fda.gov.tw` rejects the default `python-httpx` user-agent with HTTP 403;
  client now uses a generic browser UA.
- `mcp.fda.gov.tw` requires all four query keys (`license`, `s_code`,
  `startdate`, `enddate`) present even when blank; missing keys → HTTP 500.
- 1-hour `httpx` timeout was too short for wide date-range requests (20+ MB
  XML responses); default raised to 120 s.
- HTML-entity-encoded section text rendered verbatim; now decoded via stdlib
  `HTMLParser`.

### Known Limitations

- `search_drugs` is backed by Dataset 37 (未註銷藥品許可證) only — does not
  cover de-registered drugs. Re-evaluation deferred until real-user feedback
  shows it matters.
- One license number can correspond to multiple registered manufacturers in
  Dataset 37, causing `search_drugs` to return multiple rows with identical
  `license_no`. The duplicate rows are real upstream data, not a bug.
- `appearance` field is plain text only; embedded base64 images in the FDA
  XML are not yet surfaced.

### Verified Against

- Python 3.13
- macOS 14+, Claude Desktop (stdio transport)
- TFDA endpoints `mcp.fda.gov.tw` and `data.fda.gov.tw` as of 2026-05.

[Unreleased]: https://github.com/shin13/opentaimed/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/shin13/opentaimed/compare/v0.8.3...v0.9.0
[0.8.3]: https://github.com/shin13/opentaimed/compare/v0.8.2...v0.8.3
[0.8.2]: https://github.com/shin13/opentaimed/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/shin13/opentaimed/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/shin13/opentaimed/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/shin13/opentaimed/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/shin13/opentaimed/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/shin13/opentaimed/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/shin13/opentaimed/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/shin13/opentaimed/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/shin13/opentaimed/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/shin13/opentaimed/releases/tag/v0.2.1
[0.2.0]: https://github.com/shin13/opentaimed/releases/tag/v0.2.0
