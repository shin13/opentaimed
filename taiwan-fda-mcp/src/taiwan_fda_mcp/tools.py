# path: src/taiwan_fda_mcp/tools.py
# brief: Pure-Python tool entry points — wrap Layer 1 into MCP-friendly responses.

import asyncio
import contextlib
import difflib
import logging
import re
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote, urlparse

from taiwan_fda_mcp.config import Settings, get_settings
from taiwan_fda_mcp.exceptions import (
    DatasetFetchError,
    InsertFetchError,
    InsertParseError,
    InvalidLicenseError,
    LicensePrefixUnsupportedError,
    RCode,
)
from taiwan_fda_mcp.models import DrugInsert, DrugLicense, InsertSection, NhiDrugItem
from taiwan_fda_mcp.sources.insert.cache import InsertCache, get_insert_cache
from taiwan_fda_mcp.sources.insert.client import fetch_drug_insert, fetch_drug_insert_bytes
from taiwan_fda_mcp.sources.insert.html_text import html_to_text
from taiwan_fda_mcp.sources.insert.throttle import InsertEgressThrottle, get_insert_throttle
from taiwan_fda_mcp.sources.license_code import license_code_to_str, license_str_to_code
from taiwan_fda_mcp.sources.nhi.client import NHI_DOWNLOAD_PATH
from taiwan_fda_mcp.sources.nhi.store import get_nhi_store
from taiwan_fda_mcp.sources.opendata.appearance_store import get_appearance_store
from taiwan_fda_mcp.sources.opendata.client import fetch_dataset37
from taiwan_fda_mcp.sources.opendata.dataset37 import (
    cache_mtime,
    load_from_cache,
    write_to_cache,
)
from taiwan_fda_mcp.sources.opendata.ingredient import group_by_ingredient
from taiwan_fda_mcp.sources.opendata.search import LicenseGroup
from taiwan_fda_mcp.sources.opendata.search import search_drugs as _search
from taiwan_fda_mcp.tool_responses import (
    AdditionalSection,
    Attribution,
    BatchError,
    CheckInsertUpdatesResponse,
    CompanyEntity,
    DrugLicenseRow,
    ErrorInfo,
    FactoryEntity,
    GetDrugAppearanceResponse,
    GetNhiDrugItemResponse,
    GetPackageInsertResponse,
    ImageRef,
    IngredientGroup,
    InsertVersionInfo,
    ListNhiDrugItemsResponse,
    NhiDrugItemRow,
    SearchByIngredientResponse,
    SearchDrugsResponse,
    SectionTocEntry,
    UnknownFieldInfo,
    UpdateEntry,
)

_logger = logging.getLogger(__name__)

# Process-level memo for Dataset 37 — the stdio MCP server is long-running, so
# we avoid re-parsing 26K rows on every tool call. Over-TTL BLOCKING refresh
# (ADR-0012, supersedes ADR-0009's stale-while-revalidate): a stale call blocks
# on one bounded refresh and serves fresh; on failure it serves the last-good
# snapshot (is_stale=True) and retries in the background.
_LICENSES_CACHE: list[DrugLicense] | None = None
_LICENSES_LOADED_AT: float | None = None
_LAST_REFRESH_FAILED_AT: float | None = None
_REFRESH_TASK: "asyncio.Task[None] | None" = None

# Lazily-created single-flight refresh lock. Created on first use (not at import)
# so it binds to the running loop, mirroring the insert-cache / throttle
# singletons. Reset alongside the memo globals in tests.
_REFRESH_LOCK: "asyncio.Lock | None" = None
_UPDATES_SEMAPHORE: "asyncio.Semaphore | None" = None

_MAX_RESULT_LIMIT = 100
_MAX_UPDATES_LIMIT = 2000
_MAX_CONCURRENT_UPDATE_SCANS = 2
# Taiwan NHI drug codes are strictly 10 ASCII alphanumerics (e.g. AC49322100).
_NHI_CODE_RE = re.compile(r"^[A-Z0-9]{10}$")

# Background failure-retry policy (ADR-0012): after a foreground blocking refresh
# fails, keep trying so the NEXT call is fresh. Backoff is monkeypatched to 0 in
# tests. The single-in-flight guard in _trigger_background_refresh caps this to
# one running retry chain regardless of how many calls failed.
_BACKGROUND_REFRESH_RETRIES: int = 3
_BACKGROUND_REFRESH_BACKOFF_SECONDS: float = 2.0


def _get_refresh_lock() -> "asyncio.Lock":
    """Return the process-wide refresh lock, creating it on first use."""
    global _REFRESH_LOCK
    if _REFRESH_LOCK is None:
        _REFRESH_LOCK = asyncio.Lock()
    return _REFRESH_LOCK


def _get_updates_semaphore() -> "asyncio.Semaphore":
    """Cap concurrent multi-day check_insert_updates scans (created lazily per loop)."""
    global _UPDATES_SEMAPHORE
    if _UPDATES_SEMAPHORE is None:
        _UPDATES_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT_UPDATE_SCANS)
    return _UPDATES_SEMAPHORE


# Independent project disclaimer — surfaced in every get_package_insert response
# so end users see official-source-vs-third-party-wrapper distinction.
_ATTRIBUTION = Attribution(
    data_source="Taiwan FDA (TFDA) — mcp.fda.gov.tw GetDrugDoc API + data.fda.gov.tw opendata",
    data_official=True,
    wrapper="taiwan-fda-mcp (independent open-source project, NOT a TFDA product)",
)

# NHI responses cite a different agency, so they carry their own attribution.
_NHI_ATTRIBUTION = Attribution(
    data_source=(
        "衛生福利部中央健康保險署 (健保署, NHI) — info.nhi.gov.tw 開放資料 A21030000I-E41001-001"
    ),
    data_official=True,
    wrapper="taiwan-fda-mcp (independent open-source project, NOT an NHI product)",
)

# Dataset 42 (drug appearance) — export URL cited in every response, and the
# only host from which appearance image URLs are accepted (G4 hardening).
_DATASET42_EXPORT_PATH = "/data/opendata/export/42/json"
_APPEARANCE_IMAGE_HOST = "mcp.fda.gov.tw"


def _validated_image_url(raw: str) -> str | None:
    """Return the URL only if it is https on the expected TFDA host (G4 hardening)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme == "https" and parsed.netloc == _APPEARANCE_IMAGE_HOST:
        return raw
    return None


# Pre-section fields sourced from top-level <WARNING> / <CHARACT> XML elements —
# always returned (even when empty) so the LLM gets a positive "TFDA confirms
# absent" signal via `confirmed_absent`, distinct from "tool failed to fetch".
# OTC has no <WARNING>/BBW slot, so only characteristics is always-present there.
_RX_ALWAYS_PRESENT_FIELDS: tuple[str, ...] = ("special_warning", "characteristics")
_OTC_ALWAYS_PRESENT_FIELDS: tuple[str, ...] = ("characteristics",)

# Metadata exposed as TOP-LEVEL response fields, never inside the `fields` map.
# Requesting one explicitly is accepted (served top-level), not flagged unknown —
# it is simply not duplicated into `fields` (S4.1). `last_update_date` is always
# returned top-level; `insert_version` remains a `fields` entry (its top-level twin
# is a separate, intentional surface).
_TOP_LEVEL_METADATA_FIELDS: frozenset[str] = frozenset({"last_update_date"})

RX_KEY_FIELDS: list[str] = [
    "indication",
    "dosage",
    "contraindications",
    "excipients",
    "warnings",
    "side_effects",
    "special_warning",
]

RX_FIELDS: list[str] = [
    # INFO block fields
    "name_zh",
    "name_en",
    "license_no",
    "insert_version",
    # Dataset 37 fields (with XML fallback when row missing from cache)
    "applicant",
    "manufacturer",
    "form",
    "drug_class",
    "valid_until",
    # Pre-section (always returned; populates confirmed_absent when empty)
    "special_warning",
    "characteristics",
    # CONTENT — Rx structure (parents + sub-sections)
    "indication",
    "dosage",
    "dosage_general",
    "dosage_preparation",
    "dosage_special_populations",
    "contraindications",
    "warnings",
    "abuse_dependence",
    "machine_operation",
    "lab_tests",
    "other_precautions",
    "interactions",
    "side_effects",
    "adverse_clinical",
    "adverse_trial",
    "adverse_postmarketing",
    "ingredients",
    "excipients",
    "form_detail",
    "appearance",
    "pharmacology",
    "mechanism_of_action",
    "pharmacodynamics",
    "nonclinical_safety",
    "pharmacokinetics",
    "special_populations",
    "pregnancy",
    "lactation",
    "reproductive",
    "pediatric",
    "geriatric",
    "hepatic_impairment",
    "renal_impairment",
    "other_populations",
    "overdose",
    "clinical_trials",
    "packaging",
    "shelf_life",
    "storage_conditions",
    "storage_cautions",
    "patient_instructions",
    "other_info",
]

# OTC (非處方藥) field space — disjoint section meanings vs Rx (ADR-0007 §2,
# Strategy B). Field names are distinct where semantics differ (usage ≠ Rx
# indication, directions ≠ Rx dosage, otc_warnings ≠ Rx warnings) and shared
# where identical (ingredients / excipients / packaging / characteristics).
OTC_KEY_FIELDS: list[str] = [
    "usage",
    "directions",
    "otc_warnings",
    "ingredients",
]

OTC_FIELDS: list[str] = [
    # INFO block fields
    "name_zh",
    "name_en",
    "license_no",
    "insert_version",
    # Dataset 37 fields (with XML fallback when row missing from cache)
    "applicant",
    "manufacturer",
    "form",
    "drug_class",
    "valid_until",
    # Pre-section (OTC: characteristics only — no <WARNING>/BBW in OTC structure)
    "characteristics",
    # CONTENT — OTC structure (official top-level sections only; see
    # _OTC_SECTION_NUMBERS for why §3.x / §5.x sub-fields are not named)
    "ingredients",
    "excipients",
    "usage",
    "usage_precautions",
    "directions",
    "otc_warnings",
    "packaging",
]

ResponseFormat = Literal["concise", "key", "detailed", "full"]

# Field set per response_format, per format. `fields=` (explicit) overrides this.
_RX_RESPONSE_FORMAT_FIELDS: dict[ResponseFormat, list[str]] = {
    "concise": ["name_zh", "indication", "special_warning"],
    "key": RX_KEY_FIELDS,
    "detailed": RX_FIELDS,
    "full": RX_FIELDS,  # entity lists + image data_url additionally surfaced (not via fields)
}
_OTC_RESPONSE_FORMAT_FIELDS: dict[ResponseFormat, list[str]] = {
    "concise": ["name_zh", "usage"],
    "key": OTC_KEY_FIELDS,
    "detailed": OTC_FIELDS,
    "full": OTC_FIELDS,
}

# OTC discriminator categories (ADR-0007 附錄二). Anything else is Rx.
_OTC_CATEGORIES: frozenset[str] = frozenset(
    {
        "成藥",
        "乙類成藥",
        "甲類成藥",
        "須經醫師指示使用",
        "牙醫師指示使用",
        "醫師藥師藥劑生指示藥品",
    }
)


def _is_stale(settings: Settings) -> bool:
    """True iff the memo is unloaded or older than DATASET37_TTL_HOURS."""
    if _LICENSES_LOADED_AT is None:
        return True
    return (time.time() - _LICENSES_LOADED_AT) >= settings.DATASET37_TTL_HOURS * 3600


def _in_refresh_cooldown(settings: Settings) -> bool:
    """True iff a foreground refresh failed recently and cooldown has not elapsed."""
    if _LAST_REFRESH_FAILED_AT is None or settings.DATASET37_REFRESH_COOLDOWN_SECONDS <= 0:
        return False
    return (time.monotonic() - _LAST_REFRESH_FAILED_AT) < settings.DATASET37_REFRESH_COOLDOWN_SECONDS


async def _blocking_refresh(
    settings: Settings,
    *,
    deadline: float | None = None,
) -> bool:
    """One refresh attempt, bounded by `deadline` (defaults to DATASET37_REFRESH_TIMEOUT_SECONDS).

    Returns True and swaps the memo (+ disk cache) on success; returns False on
    timeout/HTTP/parse failure, leaving the memo and its timestamp untouched (so
    `is_stale` stays true) and recording the failure timestamp for cooldown.
    Callers MUST hold the refresh lock — this function does not acquire it, so
    foreground and background writes never race.
    """
    global _LICENSES_CACHE, _LICENSES_LOADED_AT, _LAST_REFRESH_FAILED_AT
    effective_deadline = settings.DATASET37_REFRESH_TIMEOUT_SECONDS if deadline is None else deadline
    try:
        rows = await fetch_dataset37(
            settings.FDA_OPENDATA_BASE_URL,
            timeout=effective_deadline,
            rate_limit_interval=settings.FDA_RATE_LIMIT_INTERVAL_SECONDS,
            deadline=effective_deadline,
        )
    except DatasetFetchError as exc:
        # Keep stale. The caller decides the fallback.
        _LAST_REFRESH_FAILED_AT = time.monotonic()
        _logger.warning("dataset37.blocking_refresh.failed", extra={"error": exc.message})
        return False
    write_to_cache(rows, settings.DATASET37_CACHE_DIR)
    _LICENSES_CACHE, _LICENSES_LOADED_AT = rows, time.time()
    _LAST_REFRESH_FAILED_AT = None
    _logger.info("dataset37.blocking_refresh.done", extra={"count": len(rows)})
    return True


async def _load_or_refresh_licenses(settings: Settings) -> list[DrugLicense]:
    """Return Dataset 37 rows under an over-TTL BLOCKING refresh policy (ADR-0012).

    Fast path: a fresh memo is served with no lock and no fetch. A stale memo
    within the failure cooldown is served immediately (with background retry
    scheduled) so callers do not queue behind repeated failing attempts (#179).
    Otherwise, a stale memo is refreshed under a single-flight lock: one
    blocking attempt bounded by DATASET37_REFRESH_TIMEOUT_SECONDS. Success
    serves fresh data; timeout/failure serves the last-good snapshot
    (is_stale=True) and schedules a background retry. True first run with no
    disk cache blocks once (with the wider DATASET37_FETCH_DEADLINE_SECONDS
    budget) and raises on failure (nothing to serve).
    """
    # Fast path — fresh memo, no lock, no network.
    cached = _LICENSES_CACHE
    if cached is not None and not _is_stale(settings):
        return cached
    if cached is not None and _in_refresh_cooldown(settings):
        _trigger_background_refresh(settings)
        return cached

    async with _get_refresh_lock():
        # Re-check under the lock: a concurrent caller may have just refreshed
        # or entered cooldown after failing.
        cached = _LICENSES_CACHE
        if cached is not None and not _is_stale(settings):
            return cached
        if cached is None:
            await _ensure_loaded(settings)  # populate from disk, or block-download once (may raise)
            loaded = _LICENSES_CACHE
            if loaded is not None and not _is_stale(settings):
                return loaded  # disk was fresh, or first-run download succeeded
        # Memo present but stale → skip if a preceding caller just failed, else try once.
        if not _in_refresh_cooldown(settings) and await _blocking_refresh(settings):
            fresh = _LICENSES_CACHE
            assert fresh is not None  # a successful refresh sets the memo
            return fresh
        stale = _LICENSES_CACHE  # capture before releasing the lock

    # Blocking refresh failed (or in cooldown) → serve stale + background retry (outside the lock).
    _trigger_background_refresh(settings)
    assert stale is not None  # _ensure_loaded either populated the memo or raised
    return stale


async def _ensure_loaded(settings: Settings) -> None:
    """Populate the memo on first use: prefer the disk cache, else block-download once.

    A stale disk cache is loaded as-is (the caller then applies the freshness
    policy). A truly first run with no disk cache blocks on one refresh using
    DATASET37_FETCH_DEADLINE_SECONDS and RAISES on failure — distinct from the
    stale-memo path, which degrades to serving stale. Caller MUST hold the
    refresh lock.
    """
    global _LICENSES_CACHE, _LICENSES_LOADED_AT
    disk = load_from_cache(settings.DATASET37_CACHE_DIR)
    if disk is not None:
        _LICENSES_CACHE = disk
        _LICENSES_LOADED_AT = cache_mtime(settings.DATASET37_CACHE_DIR)  # real on-disk age
        return
    if not await _blocking_refresh(settings, deadline=settings.DATASET37_FETCH_DEADLINE_SECONDS):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "Dataset 37 unavailable on first run")


async def _refresh_into_memo(
    settings: Settings,
    *,
    retries: int | None = None,
    backoff: float | None = None,
) -> None:
    """Background failure-fallback: retry downloading Dataset 37 up to `retries` times.

    The network download runs OUTSIDE the refresh lock with the wider
    DATASET37_FETCH_DEADLINE_SECONDS budget so a slow background download never
    stalls foreground callers and can finish on throttled links (#191). Only
    the final cache write and memo swap take the lock (mirroring NhiItemStore).
    Bails early if a foreground caller has already refreshed the memo.
    """
    global _LICENSES_CACHE, _LICENSES_LOADED_AT, _LAST_REFRESH_FAILED_AT
    retries = _BACKGROUND_REFRESH_RETRIES if retries is None else retries
    backoff = _BACKGROUND_REFRESH_BACKOFF_SECONDS if backoff is None else backoff
    deadline = settings.DATASET37_FETCH_DEADLINE_SECONDS
    for attempt in range(1, retries + 1):
        if not _is_stale(settings):
            return  # a foreground call refreshed while we waited/backed off
        try:
            rows = await fetch_dataset37(
                settings.FDA_OPENDATA_BASE_URL,
                timeout=deadline,
                rate_limit_interval=settings.FDA_RATE_LIMIT_INTERVAL_SECONDS,
                deadline=deadline,
            )
        except DatasetFetchError as exc:
            _logger.warning(
                "dataset37.background_refresh.attempt_failed",
                extra={"attempt": attempt, "error": exc.message},
            )
            if attempt < retries:
                await asyncio.sleep(backoff * attempt)
            continue

        async with _get_refresh_lock():
            if not _is_stale(settings):
                return  # a foreground call refreshed while we downloaded
            write_to_cache(rows, settings.DATASET37_CACHE_DIR)
            _LICENSES_CACHE, _LICENSES_LOADED_AT = rows, time.time()
            _LAST_REFRESH_FAILED_AT = None
            _logger.info("dataset37.background_refresh.done", extra={"count": len(rows)})
            return
    _logger.warning("dataset37.background_refresh.exhausted", extra={"retries": retries})


def _trigger_background_refresh(settings: Settings) -> None:
    """Schedule a single background refresh; no-op if one is already in flight."""
    global _REFRESH_TASK
    if _REFRESH_TASK is not None and not _REFRESH_TASK.done():
        return  # single in-flight guard
    _REFRESH_TASK = asyncio.create_task(_refresh_into_memo(settings))


async def shutdown() -> None:
    """Cancel the in-flight background refresh task, if any.

    Called on server shutdown so a graceful SIGTERM does not leave a pending
    asyncio task (and its traceback) behind. Idempotent.
    """
    global _REFRESH_TASK
    task = _REFRESH_TASK
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    _REFRESH_TASK = None


def _dataset_freshness(settings: Settings) -> tuple[str | None, float | None, bool]:
    """Derive (retrieved_at ISO, age_hours, is_stale) for the currently-served memo.

    Read after `_load_or_refresh_licenses` so `_LICENSES_LOADED_AT` reflects the
    age of the data actually returned. Under ADR-0012, `is_stale=True` here means
    the served snapshot is past its TTL AND a live refresh could not complete.
    """
    if _LICENSES_LOADED_AT is None:
        return None, None, False
    age_hours = (time.time() - _LICENSES_LOADED_AT) / 3600
    retrieved_at = datetime.fromtimestamp(_LICENSES_LOADED_AT, UTC).isoformat()
    is_stale = age_hours >= settings.DATASET37_TTL_HOURS
    return retrieved_at, age_hours, is_stale


async def search_drugs(
    query: str = "",
    *,
    name_zh: str = "",
    name_en: str = "",
    ingredient: str = "",
    indication: str = "",
    applicant: str = "",
    manufacturer: str = "",
    form: str = "",
    drug_class: str = "",
    country: str = "",
    limit: int = 10,
    settings: Settings | None = None,
) -> SearchDrugsResponse:
    """Search Dataset 37 by flat, optional, AND-combined filters.

    Dataset 37 = 「未註銷藥品許可證資料集」 — all rows are active by upstream
    definition. At least one of `query` or a filter must be non-empty.

    See `SearchDrugsResponse` for the full response shape.
    """
    s = settings or get_settings()
    # Strip before the empty-criteria check so whitespace-only input is treated
    # the same as no input (search.py also strips) — a consistent error, not a
    # silent empty success.
    if not any(
        v.strip()
        for v in (query, name_zh, name_en, ingredient, indication, applicant, manufacturer,
                  form, drug_class, country)
    ):
        return SearchDrugsResponse(
            query=query,
            total_matched=0,
            returned=0,
            truncated=False,
            results=[],
            error=ErrorInfo(
                code=RCode.SEARCH_NO_CRITERIA.name,
                message="Provide at least one of query or a filter parameter.",
            ),
        )

    try:
        licenses = await _load_or_refresh_licenses(s)
    except DatasetFetchError as exc:
        return SearchDrugsResponse(
            query=query,
            total_matched=0,
            returned=0,
            truncated=False,
            results=[],
            error=ErrorInfo(code=exc.code.name, message=exc.message),
        )
    retrieved_at, age_hours, is_stale = _dataset_freshness(s)
    total, groups = _search(
        licenses,
        query=query,
        name_zh=name_zh,
        name_en=name_en,
        ingredient=ingredient,
        indication=indication,
        applicant=applicant,
        manufacturer=manufacturer,
        form=form,
        drug_class=drug_class,
        country=country,
        limit=limit,
    )
    results = [
        DrugLicenseRow(
            license_no=g.license.license_no,
            name_zh=g.license.name_zh,
            name_en=g.license.name_en,
            ingredient=g.license.ingredient,
            form=g.license.form,
            manufacturers=g.manufacturers,
            applicant=g.license.applicant,
            drug_class=g.license.drug_class,
            country=g.license.country,
        )
        for g in groups
    ]
    return SearchDrugsResponse(
        query=query,
        total_matched=total,
        returned=len(results),
        truncated=total > len(results),
        results=results,
        dataset_retrieved_at=retrieved_at,
        dataset_age_hours=age_hours,
        is_stale=is_stale,
        error=None,
    )


def _license_row(group: LicenseGroup) -> DrugLicenseRow:
    """Map an internal collapsed LicenseGroup to the public DrugLicenseRow shape."""
    lic = group.license
    return DrugLicenseRow(
        license_no=lic.license_no,
        name_zh=lic.name_zh,
        name_en=lic.name_en,
        ingredient=lic.ingredient,
        form=lic.form,
        manufacturers=group.manufacturers,
        applicant=lic.applicant,
        drug_class=lic.drug_class,
        country=lic.country,
    )


async def search_by_ingredient(
    ingredient: str,
    *,
    limit_per_group: int = 10,
    settings: Settings | None = None,
) -> SearchByIngredientResponse:
    """Search Dataset 37 by active ingredient, grouping hits by 主成分略述 signature.

    Filters licenses whose 主成分略述 contains `ingredient` (case-insensitive
    substring), then groups them by verbatim signature: 單方 (no ';;') vs 複方
    (';;'-joined), with salt forms preserved (no normalization). See
    `SearchByIngredientResponse`.
    """
    s = settings or get_settings()
    ingredient = ingredient.strip()
    if not ingredient:
        return SearchByIngredientResponse(
            ingredient=ingredient,
            total_matched=0,
            mono_count=0,
            combo_count=0,
            group_count=0,
            groups=[],
            error=ErrorInfo(
                code=RCode.SEARCH_NO_CRITERIA.name,
                message="Provide an ingredient term to search.",
            ),
        )

    try:
        licenses = await _load_or_refresh_licenses(s)
    except DatasetFetchError as exc:
        return SearchByIngredientResponse(
            ingredient=ingredient,
            total_matched=0,
            mono_count=0,
            combo_count=0,
            group_count=0,
            groups=[],
            attribution=_ATTRIBUTION,
            error=ErrorInfo(code=exc.code.name, message=exc.message),
        )
    retrieved_at, age_hours, is_stale = _dataset_freshness(s)

    needle = ingredient.lower()
    matched = [lic for lic in licenses if needle in lic.ingredient.lower()]

    groups: list[IngredientGroup] = []
    mono_count = 0
    combo_count = 0
    bounded_limit = max(1, min(limit_per_group, _MAX_RESULT_LIMIT))
    for sig_group in group_by_ingredient(matched):
        count = len(sig_group.licenses)
        if sig_group.is_mono:
            mono_count += count
        else:
            combo_count += count
        kept = sig_group.licenses[:bounded_limit]
        groups.append(
            IngredientGroup(
                components=list(sig_group.components),
                is_mono=sig_group.is_mono,
                count=count,
                returned=len(kept),
                truncated=count > len(kept),
                licenses=[_license_row(m) for m in kept],
            )
        )

    return SearchByIngredientResponse(
        ingredient=ingredient,
        total_matched=mono_count + combo_count,
        mono_count=mono_count,
        combo_count=combo_count,
        group_count=len(groups),
        groups=groups,
        dataset_retrieved_at=retrieved_at,
        dataset_age_hours=age_hours,
        is_stale=is_stale,
        attribution=_ATTRIBUTION,
        error=None,
    )


async def get_drug_appearance(
    license_no: str,
    *,
    settings: Settings | None = None,
) -> GetDrugAppearanceResponse:
    """Return TFDA Dataset 42 appearance for one license (forward-only, URL passthrough)."""
    s = settings or get_settings()
    store = get_appearance_store()
    try:
        index = await store.get_index(s)
    except DatasetFetchError as exc:
        return GetDrugAppearanceResponse(
            license_no=license_no,
            error=ErrorInfo(code=exc.code.name, message=exc.message),
            attribution=_ATTRIBUTION,
        )

    retrieved_at, age_hours, is_stale = store.freshness(s)
    source_url = f"{s.FDA_OPENDATA_BASE_URL.rstrip('/')}{_DATASET42_EXPORT_PATH}"
    row = index.get(license_no.strip())

    if row is None:
        return GetDrugAppearanceResponse(
            license_no=license_no,
            appearance_on_file=False,
            source_url=source_url,
            dataset_retrieved_at=retrieved_at,
            dataset_age_hours=age_hours,
            is_stale=is_stale,
            attribution=_ATTRIBUTION,
        )

    return GetDrugAppearanceResponse(
        license_no=license_no,
        appearance_on_file=True,
        name_zh=row.name_zh,
        name_en=row.name_en,
        shape=row.shape,
        color=row.color,
        special_dosage_form=row.special_dosage_form,
        odor=row.odor,
        score_line=row.score_line,
        dimensions=row.dimensions,
        imprint_1=row.imprint_1,
        imprint_2=row.imprint_2,
        image_url=_validated_image_url(row.image_url),
        source_url=source_url,
        dataset_retrieved_at=retrieved_at,
        dataset_age_hours=age_hours,
        is_stale=is_stale,
        attribution=_ATTRIBUTION,
    )


def _armed_insert_throttle(s: Settings) -> InsertEgressThrottle:
    """Return the shared insert egress throttle, mutating its ``min_interval``
    to the configured ``INSERT_THROTTLE_MIN_INTERVAL_SECONDS``.

    Side effect: writes to the process-wide singleton (idempotent; the write
    is atomic under single-threaded asyncio)."""
    throttle = get_insert_throttle()
    throttle.min_interval = s.INSERT_THROTTLE_MIN_INTERVAL_SECONDS
    return throttle


def _configured_insert_cache(s: Settings) -> InsertCache:
    """Return the shared insert cache with the configured ADR-0011 knobs applied.

    Side effect: writes to the process-wide singleton (idempotent; atomic under
    single-threaded asyncio), mirroring ``_armed_insert_throttle``."""
    cache = get_insert_cache()
    cache.enabled = s.INSERT_CACHE_ENABLED
    cache.ttl_hours = s.INSERT_CACHE_TTL_HOURS
    cache.max_entries = s.INSERT_CACHE_MAX_ENTRIES
    cache.max_mb = s.INSERT_CACHE_MAX_MB
    return cache


async def get_package_insert(
    license_no: str,
    *,
    fields: list[str] | Literal["all", "key_fields"] | None = None,
    response_format: ResponseFormat = "key",
    settings: Settings | None = None,
) -> GetPackageInsertResponse:
    """Fetch one license's package insert and return the requested fields.

    `response_format` selects a default field set (concise / key / detailed /
    full); an explicit `fields` list overrides it for fine-grained selection.
    Entity lists (main_factories / sub_factories / companies) and image
    `data_url` payloads are surfaced only when `response_format="full"`.

    See `GetPackageInsertResponse` for the full response shape, including
    citation traceability (`field_sections` mapping each clinical field to
    its insert section number), self-correcting `unknown_fields`, the
    `confirmed_absent` trust signal, and `additional_sections` carrying any
    text-bearing section without a named field.

    When FDA returns multiple inserts for one license (rare — usually
    historical versions), the newest by update_date is selected and the
    rest are surfaced in `alternate_versions`.
    """
    s = settings or get_settings()

    try:
        code = license_str_to_code(license_no)
    except (LicensePrefixUnsupportedError, InvalidLicenseError) as exc:
        return _error_response(license_no, exc.code, exc.message)

    cache = _configured_insert_cache(s)

    async def _fetch_bytes() -> bytes:
        # Only runs on a cache miss — so the egress throttle fires only on misses.
        return await fetch_drug_insert_bytes(
            base_url=s.FDA_INSERT_BASE_URL,
            license_code=code,
            rate_limit_interval=s.FDA_RATE_LIMIT_INTERVAL_SECONDS,
            throttle=_armed_insert_throttle(s),
            deadline=s.INSERT_FETCH_DEADLINE_SECONDS,
        )

    try:
        fetched = await cache.get_or_fetch(code, _fetch_bytes)
    except (InsertFetchError, InsertParseError) as exc:
        return _error_response(license_no, exc.code, exc.message)

    inserts = fetched.inserts
    if not inserts:
        return _error_response(license_no, RCode.INSERT_NOT_FOUND, "FDA API returned no documents")

    # Pick the newest insert; surface older ones as alternate_versions for transparency.
    inserts_sorted = sorted(inserts, key=lambda i: i.update_date or "", reverse=True)
    insert = inserts_sorted[0]
    alternates = [
        InsertVersionInfo(version=alt.version, update_date=alt.update_date or None)
        for alt in inserts_sorted[1:]
    ]
    license_row = await _find_license_row(license_no, s)

    fmt = _classify_format(insert)
    is_full = response_format == "full"

    # Dispatch the field space by format (ADR-0007 Strategy B). OTC reuses
    # numeric <NO> with different meanings, and carries content in nested
    # <TITLE>s, so it needs a separate section map + title-folding extraction.
    is_otc = fmt == "otc"
    section_numbers = _OTC_SECTION_NUMBERS if is_otc else _RX_SECTION_NUMBERS
    all_fields = OTC_FIELDS if is_otc else RX_FIELDS
    always_present = _OTC_ALWAYS_PRESENT_FIELDS if is_otc else _RX_ALWAYS_PRESENT_FIELDS

    field_list = _resolve_fields(fields, response_format, is_otc=is_otc)
    known_fields = set(all_fields)
    field_values: dict[str, str] = {}
    field_sections: dict[str, str] = {}
    unknown_fields: list[UnknownFieldInfo] = []
    for f in field_list:
        if f in _TOP_LEVEL_METADATA_FIELDS:
            # Exposed top-level (e.g. last_update_date) — never duplicated into `fields`.
            continue
        if f not in known_fields:
            close = difflib.get_close_matches(f, all_fields, n=1, cutoff=0.6)
            unknown_fields.append(
                UnknownFieldInfo(input=f, did_you_mean=close[0] if close else None)
            )
            continue
        value = _extract_field(
            f, insert=insert, license_row=license_row, section_numbers=section_numbers, fold_titles=is_otc
        )
        # Always-present pre-section fields stay in `fields` even when empty
        # (positive "TFDA confirms absent" signal); others only when non-empty.
        if value or f in always_present:
            field_values[f] = value
            section_no = section_numbers.get(f)
            if section_no:
                field_sections[f] = section_no

    confirmed_absent = [
        f
        for f in always_present
        if f in field_values and not field_values[f] and _is_confirmed_absent(f, insert)
    ]

    additional = _build_additional_sections(insert.sections, set(section_numbers.values()))
    available = _build_section_toc(
        insert.sections, {v: k for k, v in section_numbers.items()}, fold_titles=is_otc
    )
    images = _build_images(insert.sections, include_data=is_full)
    main_factories = _build_factories(insert.main_factory) if is_full else []
    sub_factories = _build_factories(insert.sub_factories) if is_full else []
    companies = _build_companies(insert.companies) if is_full else []

    # retrieved_at is the REAL TFDA fetch time (on a cache hit, the original fetch,
    # not now); cache_age_hours reflects re-pull recency only (ADR-0011 §7).
    retrieved_at = datetime.fromtimestamp(fetched.fetched_at, UTC).isoformat()
    cache_age_hours = (
        (time.time() - fetched.fetched_at) / 3600 if fetched.from_cache else None
    )

    return GetPackageInsertResponse(
        license_no=license_no,
        error=None,
        format=fmt,
        fields=field_values,
        field_sections=field_sections,
        source_url=(
            f"{s.FDA_INSERT_BASE_URL.rstrip('/')}/Serv/Query.asmx/GetDrugDoc"
            f"?license={code}&s_code=&startdate=&enddate="
        ),
        human_url=f"{s.FDA_INSERT_BASE_URL.rstrip('/')}/im_detail_1/{quote(license_no, safe='')}",
        retrieved_at=retrieved_at,
        from_cache=fetched.from_cache,
        cache_age_hours=cache_age_hours,
        last_update_date=insert.update_date or None,
        insert_version=insert.version or None,
        alternate_versions=alternates,
        attribution=_ATTRIBUTION,
        unknown_fields=unknown_fields if unknown_fields else None,
        confirmed_absent=confirmed_absent,
        additional_sections=additional,
        available_sections=available,
        images=images,
        main_factories=main_factories,
        sub_factories=sub_factories,
        companies=companies,
    )


def _error_response(license_no: str, code: RCode, message: str) -> GetPackageInsertResponse:
    """Unified failure shape for get_package_insert."""
    return GetPackageInsertResponse(
        license_no=license_no,
        error=ErrorInfo(code=code.name, message=message),
    )


# One GetDrugDoc call per day, although the API allows 10. One weekday is 20-70 MB,
# mostly attached images (measured 2026-11-24), so a 10-day call can reach hundreds
# of MB. Per-day calls keep a failure and its retry to one day. An empty day still
# costs ~0.5 s, the default rate-limit sleep after each call.
_INSERT_UPDATES_WINDOW_DAYS = 1

# Widest range one call may ask for. Each day is one request, so 31 days is up to
# ~22 weekday downloads; wider ranges would run for an hour or more.
INSERT_UPDATES_MAX_DAYS = 31

# TFDA dates are Taiwan dates. A fixed UTC+8 offset is exact (no DST since 1979)
# and, unlike ZoneInfo, does not need tzdata in the slim Docker image.
_TAIPEI_TZ = timezone(timedelta(hours=8), "Asia/Taipei")


def taipei_today() -> date:
    """Return today's date in Taiwan, the calendar TFDA dates its inserts in."""
    return datetime.now(_TAIPEI_TZ).date()


async def check_insert_updates(
    since_date: str,
    *,
    license_list: list[str] | None = None,
    today: str | None = None,
    limit: int = 200,
    settings: Settings | None = None,
) -> CheckInsertUpdatesResponse:
    """Find inserts updated between `since_date` and `today` (inclusive).

    `today` defaults to the Taiwan date. Sends one GetDrugDoc call per day
    (`_INSERT_UPDATES_WINDOW_DAYS`). A failed day is SURFACED in `batch_errors`
    rather than silently dropped, and the other days still return.

    Returns an `INVALID_DATE` error, never an empty success, when a date does
    not parse or `since_date` is after `today`, and `DATE_RANGE_TOO_WIDE` when
    the range spans more than `INSERT_UPDATES_MAX_DAYS` days. An empty success
    would read as "no inserts were updated" although nothing was checked.

    `updates` is capped at `limit` (default 200, newest-first) to bound the
    response size; `total`, `returned`, `truncated`, and `by_date` let the
    caller tell whether anything was cut. A non-positive `limit` disables the
    cap. See `CheckInsertUpdatesResponse` for the full response shape.
    """
    s = settings or get_settings()
    try:
        start = date.fromisoformat(since_date)
        end = date.fromisoformat(today) if today else taipei_today()
    except ValueError as exc:
        return CheckInsertUpdatesResponse(
            since_date=since_date,
            today=today,
            error=ErrorInfo(code="INVALID_DATE", message=str(exc)),
        )

    if end < start:
        return CheckInsertUpdatesResponse(
            since_date=start.isoformat(),
            today=end.isoformat(),
            error=ErrorInfo(
                code="INVALID_DATE",
                message=f"since_date {start} is after today {end} (Taiwan date).",
            ),
        )
    span_days = (end - start).days + 1
    if span_days > INSERT_UPDATES_MAX_DAYS:
        earliest = end - timedelta(days=INSERT_UPDATES_MAX_DAYS - 1)
        return CheckInsertUpdatesResponse(
            since_date=start.isoformat(),
            today=end.isoformat(),
            error=ErrorInfo(
                code="DATE_RANGE_TOO_WIDE",
                message=(
                    f"The range {start} to {end} is {span_days} days. The maximum is "
                    f"{INSERT_UPDATES_MAX_DAYS} days, because each day is a separate FDA "
                    f"request. Use a since_date of {earliest} or later."
                ),
            ),
        )

    filter_set = set(license_list) if license_list else None
    # Keep only the summary row, not the parsed insert: a weekday's inserts hold
    # ~24 MB of section text and inline images (measured), which would pile up per day.
    seen: dict[str, UpdateEntry] = {}
    batch_errors: list[BatchError] = []
    days_checked = 0
    days_failed = 0

    async with _get_updates_semaphore():
        window_start = start
        while window_start <= end:
            window_end = min(window_start + timedelta(days=_INSERT_UPDATES_WINDOW_DAYS - 1), end)
            try:
                inserts = await fetch_drug_insert(
                    base_url=s.FDA_INSERT_BASE_URL,
                    startdate=window_start.strftime("%Y/%m/%d"),
                    enddate=window_end.strftime("%Y/%m/%d"),
                    rate_limit_interval=s.FDA_RATE_LIMIT_INTERVAL_SECONDS,
                    throttle=_armed_insert_throttle(s),
                    deadline=s.INSERT_UPDATES_REQUEST_DEADLINE_SECONDS,
                )
            except (InsertFetchError, InsertParseError) as exc:
                days_failed += 1
                _logger.warning(
                    "check_insert_updates.batch_failed",
                    extra={
                        "window": (window_start.isoformat(), window_end.isoformat()),
                        "error": exc.message,
                    },
                )
                batch_errors.append(
                    BatchError(
                        window=[window_start.isoformat(), window_end.isoformat()],
                        code=exc.code.name,
                        message=exc.message,
                    )
                )
                window_start = window_end + timedelta(days=1)
                continue

            days_checked += 1
            for ins in inserts:
                if filter_set is not None and ins.license_no not in filter_set:
                    continue
                seen[ins.license_no] = UpdateEntry(
                    license_no=ins.license_no,
                    name_zh=ins.name_zh,
                    last_update_date=ins.update_date,
                )
            del inserts  # free this day's parsed inserts before the next download
            window_start = window_end + timedelta(days=1)

    updates = sorted(seen.values(), key=lambda u: u.last_update_date or "", reverse=True)
    by_date_counter = Counter(u.last_update_date for u in updates if u.last_update_date)
    by_date = dict(sorted(by_date_counter.items(), key=lambda kv: kv[0], reverse=True))

    total = len(updates)
    bounded_limit = min(limit, _MAX_UPDATES_LIMIT) if limit > 0 else _MAX_UPDATES_LIMIT
    returned_updates = updates[:bounded_limit]

    top_error: ErrorInfo | None = None
    if days_checked == 0 and days_failed > 0:
        # Never return error=None with total=0 when every day failed (#175):
        # an LLM would read that as "no inserts were updated".
        top_error = ErrorInfo(
            code=RCode.INSERT_FETCH_FAILED.name,
            message=(
                f"All {days_failed} day(s) in {start} to {end} failed to fetch from TFDA; "
                "no updates could be checked. See batch_errors."
            ),
        )

    return CheckInsertUpdatesResponse(
        since_date=start.isoformat(),
        today=end.isoformat(),
        error=top_error,
        days_checked=days_checked,
        days_failed=days_failed,
        total=total,
        returned=len(returned_updates),
        truncated=total > len(returned_updates),
        by_date=by_date,
        updates=returned_updates,
        batch_errors=batch_errors,
    )


# --- internals ----------------------------------------------------------------


def _is_confirmed_absent(field: str, insert: DrugInsert) -> bool:
    """True iff the source XML element is present AND structurally empty (#176).

    Guards against falsely claiming 'TFDA 確認此藥無加框警語' when the element
    was omitted from the XML or carries non-text content (such as an inline
    image whose plain-text extraction is empty).
    """
    if field == "special_warning":
        return (
            insert.warning_present
            and not insert.warning_html.strip()
            and not insert.warning_has_children
        )
    if field == "characteristics":
        return (
            insert.characteristics_present
            and not insert.characteristics_html.strip()
            and not insert.characteristics_has_children
        )
    return False


async def _find_license_row(license_no: str, settings: Settings) -> DrugLicense | None:
    """Best-effort Dataset 37 lookup to enrich an already-fetched package insert.

    Never lets a Dataset 37 failure discard a live insert (#179).
    """
    try:
        licenses = await _load_or_refresh_licenses(settings)
    except DatasetFetchError as exc:
        _logger.warning(
            "dataset37.enrichment.failed",
            extra={"license_no": license_no, "error": exc.message},
        )
        return None
    return next((r for r in licenses if r.license_no == license_no), None)


def _resolve_fields(
    fields: list[str] | Literal["all", "key_fields"] | None,
    response_format: ResponseFormat,
    *,
    is_otc: bool,
) -> list[str]:
    if fields is None:
        rf_map = _OTC_RESPONSE_FORMAT_FIELDS if is_otc else _RX_RESPONSE_FORMAT_FIELDS
        return list(rf_map[response_format])
    if fields == "key_fields":
        return list(OTC_KEY_FIELDS if is_otc else RX_KEY_FIELDS)
    if fields == "all":
        return list(OTC_FIELDS if is_otc else RX_FIELDS)
    return list(fields)


def _classify_format(insert: DrugInsert) -> Literal["rx", "otc"]:
    """Dispatch Rx vs OTC from <DTYPE> (ADR-0007 附錄二), with a structural check.

    `成藥`/指示藥 categories → OTC (separate field space + title-folding
    extraction); everything else → Rx. A structural cross-check (§1 title ==
    "成分") logs a warning on mismatch so a miscategorised insert is visible.
    """
    fmt: Literal["rx", "otc"] = "otc" if insert.drug_type in _OTC_CATEGORIES else "rx"
    first = insert.sections[0] if insert.sections else None
    structural_otc = bool(first and first.number == "1" and first.title == "成分")
    if structural_otc and fmt == "rx":
        _logger.warning(
            "insert.format.mismatch",
            extra={"drug_type": insert.drug_type, "section1_title": first.title if first else None},
        )
    return fmt


# Section number per Rx CONTENT field. Parents (e.g. "3") fold their sub-sections;
# sub-sections (e.g. "3.1") are individually addressable for precise citation.
_RX_SECTION_NUMBERS: dict[str, str] = {
    # Section 1 — 性狀
    "ingredients": "1.1",
    "excipients": "1.2",
    "form_detail": "1.3",
    "appearance": "1.4",
    # Section 2 — 適應症
    "indication": "2",
    # Section 3 — 用法及用量 (parent + sub-sections)
    "dosage": "3",
    "dosage_general": "3.1",
    "dosage_preparation": "3.2",
    "dosage_special_populations": "3.3",
    # Section 4 — 禁忌
    "contraindications": "4",
    # Section 5 — 警語及注意事項 (parent + sub-sections; no longer merges <WARNING>)
    "warnings": "5",
    "abuse_dependence": "5.2",
    "machine_operation": "5.3",
    "lab_tests": "5.4",
    "other_precautions": "5.5",
    # Section 6 — 特殊族群之用藥 (parent + sub-sections)
    "special_populations": "6",
    "pregnancy": "6.1",
    "lactation": "6.2",
    "reproductive": "6.3",
    "pediatric": "6.4",
    "geriatric": "6.5",
    "hepatic_impairment": "6.6",
    "renal_impairment": "6.7",
    "other_populations": "6.8",
    # Section 7 — 交互作用
    "interactions": "7",
    # Section 8 — 副作用/不良反應 (parent + sub-sections)
    "side_effects": "8",
    "adverse_clinical": "8.1",
    "adverse_trial": "8.2",
    "adverse_postmarketing": "8.3",
    # Section 9 — 過量
    "overdose": "9",
    # Section 10 — 藥理特性 (parent + sub-sections)
    "pharmacology": "10",
    "mechanism_of_action": "10.1",
    "pharmacodynamics": "10.2",
    "nonclinical_safety": "10.3",
    # Section 11 — 藥物動力學
    "pharmacokinetics": "11",
    # Section 12 — 臨床試驗資料
    "clinical_trials": "12",
    # Section 13 — 藥品保存
    "packaging": "13.1",
    "shelf_life": "13.2",
    "storage_conditions": "13.3",
    "storage_cautions": "13.4",
    # Section 14 — 病人使用須知
    "patient_instructions": "14",
    # Section 15 — 其他
    "other_info": "15",
}

# Section number per OTC CONTENT field (ADR-0007 §2 / 衛福部 105.03.08 公告).
# OTC reuses numeric <NO> with DIFFERENT meanings than Rx — hence a separate
# dict dispatched by <DTYPE>.
#
# Only the OFFICIAL top-level sections are named. Live verification (2026-05-30)
# showed OTC §3.x / §5.x sub-numbering is NOT stable across drugs — e.g. one
# insert's §3.2 is 諮詢藥師 while another's §3.2 is 洽醫師. A by-position sub-field
# map therefore mislabels content, so §3 / §5 are exposed only via their stable
# parents (`usage_precautions` / `otc_warnings`); title-folding keeps every
# sub-item's text (with its heading) inside the parent. §7+ tail (儲存方式/類別/
# 適用時機/急救及解毒方法/…) is NOT named — it flows through additional_sections.
_OTC_SECTION_NUMBERS: dict[str, str] = {
    # Section 1 — 成分
    "ingredients": "1.1",
    "excipients": "1.2",
    # Section 2 — 用途(適應症)  ← distinct from Rx `indication`
    "usage": "2",
    # Section 3 — 使用上注意事項 (parent only; sub-numbering varies per drug)
    "usage_precautions": "3",
    # Section 4 — 用法用量  ← distinct from Rx `dosage`
    "directions": "4",
    # Section 5 — 警語 (parent only; sub-numbering varies per drug)
    "otc_warnings": "5",
    # Section 6 — 包裝
    "packaging": "6",
}

# Invariant: within each format, every section number maps from at most one field
# (the TOC inverts these dicts, which would silently drop entries on collision).
for _fmt_name, _fmt_map in (("rx", _RX_SECTION_NUMBERS), ("otc", _OTC_SECTION_NUMBERS)):
    assert len(set(_fmt_map.values())) == len(_fmt_map), (
        f"duplicate section numbers in {_fmt_name} map"
    )


def _extract_field(  # noqa: PLR0911, PLR0912
    field: str,
    *,
    insert: DrugInsert,
    license_row: DrugLicense | None,
    section_numbers: dict[str, str],
    fold_titles: bool,
) -> str:
    """Resolve one field name to text. Read top-down: each field has one home.

    `section_numbers` is the active format's section map (Rx or OTC) and
    `fold_titles` enables OTC's nested-<TITLE> content folding.
    """
    # INFO block — always present in GetDrugDoc response
    if field == "name_zh":
        return insert.name_zh
    if field == "name_en":
        return insert.name_en
    if field == "license_no":
        return insert.license_no
    if field == "insert_version":
        return insert.version
    # NOTE: last_update_date is served as a top-level response field
    # (_TOP_LEVEL_METADATA_FIELDS), not via this resolver — no branch here.

    # Dataset 37 fields — prefer cache row, fall back to GetDrugDoc XML
    # (so newly-issued licenses not yet in cache still get manufacturer / applicant).
    if field == "manufacturer":
        if license_row and license_row.manufacturer:
            return license_row.manufacturer
        return insert.main_factory[0].get("name", "") if insert.main_factory else ""
    if field == "applicant":
        if license_row and license_row.applicant:
            return license_row.applicant
        return insert.companies[0].get("name", "") if insert.companies else ""
    if field == "drug_class":
        if license_row and license_row.drug_class:
            return license_row.drug_class
        return insert.drug_type or ""
    if field == "form":
        return license_row.form if license_row else ""
    if field == "valid_until":
        return license_row.valid_until if license_row else ""

    # Special: special_warning sources from the top-level <WARNING> XML element
    # — TFDA's 加框警語 / black box warning (BBW) pre-section, distinct from §5
    # 警語及注意事項. MUST-quote rule applies (see server instructions). When empty,
    # the response builder additionally records this field in `confirmed_absent`.
    if field == "special_warning":
        return html_to_text(insert.warning_html)
    # Special: characteristics sources from the top-level <CHARACT> XML element
    # — 特殊性狀 pre-section. Same confirmed_absent treatment.
    if field == "characteristics":
        return html_to_text(insert.characteristics_html)
    # warnings (§5) now maps purely to section 5 — no longer merges <WARNING>.

    # CONTENT section-based fields — strip HTML to plain text. Saves ~75% tokens
    # and prevents the LLM from leaking raw <p style="..."> markup into responses.
    section_no = section_numbers.get(field)
    if section_no:
        return _field_text(insert.sections, section_no, fold_titles=fold_titles)

    return ""


def _build_additional_sections(
    sections: list[InsertSection],
    mapped_numbers: set[str],
) -> list[AdditionalSection]:
    """Return text-bearing sections that have no named field (with verbatim text).

    Supersedes the old `unmapped_sections` net: it carries the section's true
    number, title, AND text, so an unmapped section (e.g. OTC §7+, or a future
    TFDA addition) is surfaced with content intact rather than silently dropped.
    Ancestor check: when a parent number (e.g. "10") is mapped, `_section_text`
    folds its descendants into the parent's field — listing those descendants
    here would be a false "missing" signal, so they are suppressed.
    """
    out: list[AdditionalSection] = []

    def has_mapped_ancestor(number: str) -> bool:
        """Is any dot-prefix of `number` in mapped_numbers? e.g. "10.1" → check "10"."""
        parts = number.split(".")
        return any(
            ".".join(parts[:i]) in mapped_numbers for i in range(len(parts) - 1, 0, -1)
        )

    def walk(section: InsertSection) -> None:
        for child in section.children:
            walk(child)
        if (
            section.text
            and section.number not in mapped_numbers
            and not has_mapped_ancestor(section.number)
        ):
            out.append(
                AdditionalSection(
                    section_no=section.number,
                    title=section.title,
                    text=html_to_text(section.text),
                )
            )

    for s in sections:
        walk(s)
    out.sort(key=lambda a: a.section_no)
    return out


def _build_images(sections: list[InsertSection], *, include_data: bool) -> list[ImageRef]:
    """Flatten inline section images into ImageRef metadata.

    `data_url` is populated only when `include_data` (response_format='full');
    otherwise it stays null so the LLM still knows an image exists.
    """
    out: list[ImageRef] = []

    def walk(section: InsertSection) -> None:
        for img in section.images:
            data_url = f"data:{img.mime};base64,{img.data}" if include_data and img.data else None
            out.append(
                ImageRef(
                    section_no=section.number,
                    caption=section.title,
                    mime=img.mime,
                    size_bytes=img.size_bytes,
                    data_url=data_url,
                )
            )
        for child in section.children:
            walk(child)

    for s in sections:
        walk(s)
    return out


def _build_factories(entities: list[dict[str, str]]) -> list[FactoryEntity]:
    return [
        FactoryEntity(
            number=e.get("number", ""),
            name=e.get("name", ""),
            address=e.get("address", ""),
        )
        for e in entities
    ]


def _build_companies(entities: list[dict[str, str]]) -> list[CompanyEntity]:
    return [
        CompanyEntity(name=e.get("name", ""), address=e.get("address", ""))
        for e in entities
    ]


def _build_section_toc(
    sections: list[InsertSection],
    section_to_field: dict[str, str],
    *,
    fold_titles: bool,
) -> list[SectionTocEntry]:
    """Build a flat TOC of every section that carries content or is a named field.

    A section is listed if it has its own <VALUE> text OR maps to a wrapper field
    (so OTC §3.x, whose content is title-borne, still appears). `char_count` is the
    length of the resolved (folded for OTC) text; `field_name` comes from the
    inverse of the active section map (None for unmapped/tail sections).
    """
    out: list[SectionTocEntry] = []

    def walk(section: InsertSection) -> None:
        for child in section.children:
            walk(child)
        field_name = section_to_field.get(section.number)
        if section.text or field_name is not None:
            text = _resolve_section_text(section, fold_titles=fold_titles)
            out.append(
                SectionTocEntry(
                    section_no=section.number,
                    title=section.title,
                    char_count=len(text),
                    field_name=field_name,
                )
            )

    for s in sections:
        walk(s)
    out.sort(key=lambda e: e.section_no)
    return out


def _find_section(sections: list[InsertSection], wanted: str) -> InsertSection | None:
    """Depth-first search for the first section whose number == `wanted`."""
    for section in sections:
        if section.number == wanted:
            return section
        found = _find_section(section.children, wanted)
        if found is not None:
            return found
    return None


def _resolve_section_text(section: InsertSection, *, fold_titles: bool) -> str:
    """Plain text of a section's whole subtree.

    Collects each node's <VALUE> text. When `fold_titles` (OTC), a node with no
    <VALUE> contributes its <TITLE> instead — OTC inserts carry content in nested
    <TITLE> elements (e.g. §3.1.1 「曾因本藥成分引起過敏的人。」). Nodes with a blank
    <NO> (the malformed duplicate placeholders in some OTC §5 警語 blocks) are
    skipped to avoid double-rendering.
    """
    parts: list[str] = []

    def collect(s: InsertSection) -> None:
        if s.number == "" and s is not section:
            return
        if s.text:
            parts.append(html_to_text(s.text))
        elif fold_titles and s.title:
            parts.append(s.title)
        for child in s.children:
            collect(child)

    collect(section)
    return "\n\n".join(p for p in parts if p)


def _field_text(sections: list[InsertSection], wanted_number: str, *, fold_titles: bool) -> str:
    """Resolve a named field's section number to its full subtree text."""
    node = _find_section(sections, wanted_number)
    return _resolve_section_text(node, fold_titles=fold_titles) if node else ""


def _nhi_row(item: NhiDrugItem) -> NhiDrugItemRow:
    """Map the internal NHI item onto the public row shape."""
    return NhiDrugItemRow(**item.model_dump())


async def get_nhi_drug_item(
    nhi_code: str,
    *,
    settings: Settings | None = None,
) -> GetNhiDrugItemResponse:
    """Return the NHI drug item for one 健保代碼 (forward lookup)."""
    normalized = nhi_code.strip().upper()
    if not _NHI_CODE_RE.match(normalized):
        return GetNhiDrugItemResponse(
            nhi_code=nhi_code,
            error=ErrorInfo(
                code=RCode.INVALID_NHI_CODE.name,
                message=(
                    f"Invalid NHI drug code {nhi_code!r}: expected 10 alphanumeric "
                    "characters (e.g. 'AC49322100')."
                ),
            ),
            attribution=_NHI_ATTRIBUTION,
        )

    s = settings or get_settings()
    store = get_nhi_store()
    source_url = f"{s.NHI_BASE_URL.rstrip('/')}{NHI_DOWNLOAD_PATH}"
    try:
        by_code, _ = await store.get_indexes(s)
    except DatasetFetchError as exc:
        return GetNhiDrugItemResponse(
            nhi_code=nhi_code,
            error=ErrorInfo(code=exc.code.name, message=exc.message),
            attribution=_NHI_ATTRIBUTION,
        )

    retrieved_at, age_hours, is_stale = store.freshness(s)
    item = by_code.get(normalized)
    return GetNhiDrugItemResponse(
        nhi_code=nhi_code,
        item_on_file=item is not None,
        item=_nhi_row(item) if item is not None else None,
        source_url=source_url,
        dataset_retrieved_at=retrieved_at,
        dataset_age_hours=age_hours,
        is_stale=is_stale,
        attribution=_NHI_ATTRIBUTION,
    )


async def list_nhi_drug_items(
    license_no: str,
    limit: int = 25,
    *,
    settings: Settings | None = None,
) -> ListNhiDrugItemsResponse:
    """Return every NHI item registered under one 許可證字號 (reverse lookup)."""
    try:
        # Round-trip to canonical zero-padded form so unpadded inputs like
        # '衛署藥製字第49322號' match instead of returning nhi_listed=False (#174).
        canonical_license = license_code_to_str(license_str_to_code(license_no.strip()))
    except (InvalidLicenseError, LicensePrefixUnsupportedError) as exc:
        return ListNhiDrugItemsResponse(
            license_no=license_no,
            error=ErrorInfo(code=exc.code.name, message=exc.message),
            attribution=_NHI_ATTRIBUTION,
        )

    s = settings or get_settings()
    store = get_nhi_store()
    source_url = f"{s.NHI_BASE_URL.rstrip('/')}{NHI_DOWNLOAD_PATH}"
    try:
        _, by_licence = await store.get_indexes(s)
    except DatasetFetchError as exc:
        return ListNhiDrugItemsResponse(
            license_no=license_no,
            error=ErrorInfo(code=exc.code.name, message=exc.message),
            attribution=_NHI_ATTRIBUTION,
        )

    retrieved_at, age_hours, is_stale = store.freshness(s)
    matches = by_licence.get(canonical_license, [])
    bounded_limit = max(1, min(limit, _MAX_RESULT_LIMIT))
    capped = matches[:bounded_limit]
    return ListNhiDrugItemsResponse(
        license_no=license_no,
        nhi_listed=bool(matches),
        any_reimbursed=any(m.reimbursement_status == "reimbursed" for m in matches),
        items=[_nhi_row(m) for m in capped],
        total=len(matches),
        truncated=len(capped) < len(matches),
        source_url=source_url,
        dataset_retrieved_at=retrieved_at,
        dataset_age_hours=age_hours,
        is_stale=is_stale,
        attribution=_NHI_ATTRIBUTION,
    )


async def nhi_shutdown() -> None:
    """Cancel the NHI store's in-flight background reload. Idempotent."""
    await get_nhi_store().shutdown()


__all__ = [
    "OTC_FIELDS",
    "OTC_KEY_FIELDS",
    "RX_FIELDS",
    "RX_KEY_FIELDS",
    "check_insert_updates",
    "get_package_insert",
    "search_drugs",
]
