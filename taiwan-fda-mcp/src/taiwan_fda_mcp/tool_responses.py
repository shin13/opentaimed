# path: src/taiwan_fda_mcp/tool_responses.py
# brief: Pydantic response models — the public wire contract for the 3 MCP tools.

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ErrorInfo(BaseModel):
    """Structured error block. `code` is the RCode name (string form, stable identifier)."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(description="Stable error code identifier (e.g. 'INSERT_NOT_FOUND').")
    message: str = Field(
        description="Human-readable error message in Traditional Chinese or English."
    )


class Attribution(BaseModel):
    """Per-response attribution — distinguishes official data from third-party wrapper."""

    model_config = ConfigDict(frozen=True)

    data_source: str = Field(description="Authoritative data origin.")
    data_official: bool = Field(description="True iff `data_source` is a government/official body.")
    wrapper: str = Field(
        description="Identity of the (third-party) MCP server returning this response."
    )


class DrugLicenseRow(BaseModel):
    """Public-facing license row in search results.

    Narrower than the internal `models.DrugLicense` — only fields suitable
    for downstream consumption are exposed.
    """

    license_no: str = Field(description="許可證字號 (e.g. 衛署藥輸字第021571號).")
    name_zh: str = Field(description="中文品名.")
    name_en: str = Field(description="英文品名.")
    ingredient: str = Field(description="主成分略述.")
    form: str = Field(description="劑型.")
    manufacturers: list[str] = Field(
        default_factory=list,
        description="All registered 製造商 for this license (collapsed from duplicate rows).",
    )
    applicant: str = Field(description="申請商.")
    drug_class: str | None = Field(default=None, description="藥品類別 (may be null).")
    country: str = Field(default="", description="製造廠國別 (manufacturing-site country).")
    status: str = Field(default="有效", description="Dataset 37 = 未註銷, so always 有效 in MVP.")


class SearchDrugsResponse(BaseModel):
    """Response shape for `search_drugs`."""

    query: str = Field(description="Echo of the fuzzy query the caller passed (may be empty).")
    total_matched: int = Field(
        description="Total distinct licenses matching BEFORE limit truncation."
    )
    returned: int = Field(description="Number of rows actually in `results`.")
    truncated: bool = Field(
        description="True iff total_matched > returned (i.e. caller needs to refine or paginate)."
    )
    results: list[DrugLicenseRow] = Field(
        default_factory=list,
        description="Sorted by license-prefix authority (import/原廠 first), then name_zh.",
    )
    dataset_retrieved_at: str | None = Field(
        default=None,
        description="ISO 8601 UTC time the search index (Dataset 37) was last loaded.",
    )
    dataset_age_hours: float | None = Field(
        default=None,
        description="Age of the search index in hours at response time.",
    )
    is_stale: bool = Field(
        default=False,
        description=(
            "True iff the search index is past its TTL AND a live refresh could "
            "not complete — results are served from the last-good snapshot dated "
            "`dataset_retrieved_at`, and a background retry is under way. False on "
            "the normal path (a blocking refresh kept the index current)."
        ),
    )
    error: ErrorInfo | None = Field(default=None, description="Null on success.")


class IngredientGroup(BaseModel):
    """Licenses sharing one identical 主成分略述 signature.

    Signature = 主成分略述 split on ';;' then sorted, VERBATIM (salt intact, no
    normalization). 'AMLODIPINE BESYLATE' and 'AMLODIPINE BESILATE' therefore
    form DISTINCT groups — the wrapper never decides salt-form equivalence, it
    only reports how TFDA registered each license.
    """

    model_config = ConfigDict(frozen=True)

    components: list[str] = Field(
        description="Sorted raw 主成分 components, salt intact. len==1 ⇒ 單方 (mono)."
    )
    is_mono: bool = Field(
        description="True iff single-ingredient (主成分略述 contained no ';;' delimiter)."
    )
    count: int = Field(description="Distinct licenses in this group, BEFORE per-group truncation.")
    returned: int = Field(description="Number of licenses actually in `licenses`.")
    truncated: bool = Field(description="True iff count > returned.")
    licenses: list[DrugLicenseRow] = Field(
        default_factory=list,
        description="Authority-sorted (import/原廠 first) then name_zh; capped per group.",
    )


class SearchByIngredientResponse(BaseModel):
    """Response shape for ingredient-scoped search — groups hits by 主成分略述.

    Splits the matched licenses into single-ingredient (單方) and combination
    (複方) groups keyed by verbatim ingredient signature, so a caller sees at a
    glance how many pure-ingredient products exist versus which fixed-dose
    combinations, then picks a `license_no` to pass to `get_package_insert`.
    """

    ingredient: str = Field(description="Echo of the ingredient term the caller searched.")
    total_matched: int = Field(
        description="Distinct licenses whose 主成分略述 contains the term (pre-truncation)."
    )
    mono_count: int = Field(description="Distinct 單方 licenses across all is_mono groups.")
    combo_count: int = Field(description="Distinct 複方 licenses across all combo groups.")
    group_count: int = Field(description="Number of distinct signature groups (pre-truncation).")
    groups: list[IngredientGroup] = Field(
        default_factory=list,
        description="One per signature. Sorted 單方-first (is_mono desc), then count desc, then components.",
    )
    dataset_retrieved_at: str | None = Field(
        default=None, description="ISO 8601 UTC time the search index (Dataset 37) was last loaded."
    )
    dataset_age_hours: float | None = Field(
        default=None, description="Age of the search index in hours at response time."
    )
    is_stale: bool = Field(
        default=False,
        description=(
            "True iff the search index is past its TTL AND a live refresh could "
            "not complete — results are served from the last-good snapshot dated "
            "`dataset_retrieved_at`, and a background retry is under way. False on "
            "the normal path (a blocking refresh kept the index current)."
        ),
    )
    attribution: Attribution | None = Field(
        default=None, description="Origin metadata — official data vs third-party wrapper."
    )
    error: ErrorInfo | None = Field(default=None, description="Null on success.")


class GetDrugAppearanceResponse(BaseModel):
    """Response shape for `get_drug_appearance` (Dataset 42, ADR-0013).

    Forward-only (license_no → appearance). Citation mirrors the dataset-backed
    `SearchDrugsResponse` precedent: `source_url` + `dataset_retrieved_at` +
    `attribution` (Dataset 42 has no per-row date). `appearance_on_file=false`
    is the 未載明 fact — the license is not in Dataset 42 — NOT a tool failure.
    """

    model_config = ConfigDict(extra="forbid")

    license_no: str = Field(description="Echo of the license_no the caller passed.")
    error: ErrorInfo | None = Field(default=None, description="Null on success.")
    appearance_on_file: bool | None = Field(
        default=None,
        description=(
            "True iff TFDA Dataset 42 has an appearance row for this license. "
            "False = 未載明 (not documented) — appearance covers only ~24% of "
            "active licenses; do NOT infer an appearance when this is false. Null "
            "means it could not be determined because `error` is set: report the "
            "error, and NEVER say 未載明."
        ),
    )
    name_zh: str = Field(default="", description="中文品名 (empty when not on file).")
    name_en: str = Field(default="", description="英文品名.")
    shape: str = Field(default="", description="形狀 (e.g. 圓形).")
    color: str = Field(default="", description="顏色.")
    special_dosage_form: str = Field(default="", description="特殊劑型.")
    odor: str = Field(default="", description="特殊氣味.")
    score_line: str = Field(default="", description="刻痕 (score line).")
    dimensions: str = Field(default="", description="外觀尺寸.")
    imprint_1: str = Field(default="", description="標註一 (imprint).")
    imprint_2: str = Field(default="", description="標註二 (imprint).")
    image_url: str | None = Field(
        default=None,
        description=(
            "Official TFDA appearance image URL (mcp.fda.gov.tw). Null if not on "
            "file or the stored URL failed host validation. Passed through, NOT "
            "fetched — the client loads it if an image is needed."
        ),
    )
    source_url: str | None = Field(
        default=None, description="Dataset 42 export URL (cite as evidence)."
    )
    dataset_retrieved_at: str | None = Field(
        default=None, description="ISO 8601 UTC time the appearance index was last loaded."
    )
    dataset_age_hours: float | None = Field(
        default=None, description="Age of the appearance index in hours at response time."
    )
    is_stale: bool = Field(
        default=False,
        description="True iff the index is past its TTL and a background reload is under way.",
    )
    attribution: Attribution | None = Field(
        default=None, description="Official-data vs third-party-wrapper origin."
    )


class UnknownFieldInfo(BaseModel):
    """One unknown field-name entry — annotated with closest valid match."""

    model_config = ConfigDict(frozen=True)

    input: str = Field(description="The unrecognised field name the caller passed.")
    did_you_mean: str | None = Field(
        description="Closest valid field name (via difflib), or null if none close enough."
    )


class AdditionalSection(BaseModel):
    """One insert section that carries text but has no named field in the active format.

    Supersedes the older `unmapped_sections` safety net: it returns the section's
    true `section_no` AND its verbatim `text`, so a section that this wrapper has
    not given a field name (e.g. an OTC §7+ block, or a future TFDA addition) is
    surfaced with its content intact rather than being silently dropped. Because
    the raw text and true section number are returned, there is no risk of the LLM
    fabricating a field mapping — quote `text` and cite `section_no` directly.
    """

    model_config = ConfigDict(frozen=True)

    section_no: str = Field(description="Section number as it appears in the FDA XML (e.g. '7', '16').")
    title: str = Field(description="Section title from the FDA XML (Traditional Chinese).")
    text: str = Field(description="Verbatim plain-text content of this section.")


class SectionTocEntry(BaseModel):
    """One entry in the `available_sections` table-of-contents.

    Lists EVERY populated section in the insert XML — including ones the caller
    did not request — so the LLM can see what else is available without fetching
    again. `field_name` is the wrapper field that returns this section's content
    (e.g. 'excipients' for §1.2), or None for tail sections this wrapper has not
    named (whose text lives in `additional_sections`).
    """

    model_config = ConfigDict(frozen=True)

    section_no: str = Field(description="Section number as in the FDA XML (e.g. '1.2', '6.5').")
    title: str = Field(description="Section title from the FDA XML (Traditional Chinese).")
    char_count: int = Field(description="Length in characters of this section's plain-text content.")
    field_name: str | None = Field(
        description=(
            "Wrapper field name that returns this section's content "
            "(e.g. 'excipients' for §1.2). None if not mapped to a named field."
        ),
    )


class ImageRef(BaseModel):
    """Metadata for one inline insert image (e.g. 藥品外觀).

    `data_url` carries the base64 payload as a `data:` URI ONLY when the caller
    requested `response_format="full"`; otherwise it is null so the LLM still
    knows an image exists (and which section) without paying the token cost.
    """

    model_config = ConfigDict(frozen=True)

    section_no: str = Field(description="Section number the image belongs to (e.g. '1.4').")
    caption: str = Field(description="Section title acting as the image caption.")
    mime: str = Field(description="MIME type (e.g. 'image/jpeg').")
    size_bytes: int = Field(description="Decoded payload size in bytes.")
    data_url: str | None = Field(
        default=None,
        description="`data:{mime};base64,...` URI — populated only when response_format='full'.",
    )


class FactoryEntity(BaseModel):
    """One <MAINFACTORY> / <SUBFACTORY> entry from the insert XML."""

    model_config = ConfigDict(frozen=True)

    number: str = Field(description="FACNO from XML (廠商編號).")
    name: str = Field(description="廠商名稱 (Chinese or English).")
    address: str = Field(description="完整地址.")


class CompanyEntity(BaseModel):
    """One <COMPANY> entry from the insert XML."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="國內藥商名稱.")
    address: str = Field(description="完整地址.")


class InsertVersionInfo(BaseModel):
    """One historical version of an insert (used in alternate_versions)."""

    model_config = ConfigDict(frozen=True)

    version: str = Field(description="Version label from the FDA XML.")
    update_date: str | None = Field(
        description="ISO date when this version was published, or null."
    )


class GetPackageInsertResponse(BaseModel):
    """Response shape for `get_package_insert`.

    On success: `error` is null and all payload fields are populated.
    On failure: `error` is populated and payload fields are absent / default.

    Citation requirement (per spec §14): every clinical claim returned in
    `fields` is traceable via (source_url, retrieved_at, last_update_date,
    field_sections[field_name]) — all four are present on success.
    """

    model_config = ConfigDict(extra="forbid")

    license_no: str = Field(description="Echo of the license_no the caller passed.")
    error: ErrorInfo | None = Field(default=None, description="Null on success.")
    format: Literal["rx", "otc"] = Field(
        default="rx",
        description=(
            "Insert format dispatched from <DTYPE>: 'rx' (prescription) or 'otc' "
            "(成藥/指示藥). Field names differ between formats — see fields docs."
        ),
    )
    fields: dict[str, str] = Field(
        default_factory=dict,
        description="Map of field-name → plain-text content. Keys are stable identifiers (see RX_FIELDS).",
    )
    field_sections: dict[str, str] = Field(
        default_factory=dict,
        description="Map of clinical field-name → insert section number (e.g. 'contraindications': '4').",
    )
    source_url: str | None = Field(
        default=None,
        description="Machine URL — TFDA GetDrugDoc API XML for this license (200 OK; cite as evidence).",
    )
    human_url: str | None = Field(
        default=None,
        description="Human URL — official TFDA web page for this insert.",
    )
    retrieved_at: str | None = Field(
        default=None, description="ISO 8601 UTC timestamp of this fetch."
    )
    from_cache: bool = Field(
        default=False,
        description=(
            "True iff this insert was served from the opt-in in-memory cache "
            "(ADR-0011) instead of freshly fetched. `retrieved_at` still reports "
            "the REAL TFDA fetch time, and `last_update_date` (the insert's own "
            "version date) is unaffected by caching — cite last_update_date as the "
            "clinical-currency signal, never cache_age_hours."
        ),
    )
    cache_age_hours: float | None = Field(
        default=None,
        description=(
            "Hours since the cached bytes were pulled from TFDA; null when "
            "from_cache is false. Reflects re-pull recency only, NOT clinical "
            "staleness (use last_update_date for that)."
        ),
    )
    last_update_date: str | None = Field(
        default=None, description="ISO date of the insert's last TFDA update."
    )
    insert_version: str | None = Field(
        default=None, description="Version label from the FDA XML, or null."
    )
    alternate_versions: list[InsertVersionInfo] = Field(
        default_factory=list,
        description="Older insert versions returned alongside the newest (rare; usually empty).",
    )
    attribution: Attribution | None = Field(
        default=None,
        description="Origin metadata — official data vs third-party wrapper.",
    )
    unknown_fields: list[UnknownFieldInfo] | None = Field(
        default=None,
        description="Present iff the caller passed field names not in RX_FIELDS; each entry has did_you_mean.",
    )
    confirmed_absent: list[str] = Field(
        default_factory=list,
        description=(
            "Field names whose source XML element exists but is empty — TFDA "
            "structurally confirms this drug has no such information. Distinguishes "
            "'查無 BBW' (tool failure) from 'TFDA 確認此藥無 BBW' (positive clinical fact). "
            "Currently populated for: special_warning, characteristics."
        ),
    )
    additional_sections: list[AdditionalSection] = Field(
        default_factory=list,
        description=(
            "Sections that carry text but have no named field in the active format "
            "(e.g. OTC §7+, or a future TFDA addition). Each carries section_no + "
            "title + verbatim text — quote and cite directly. Replaces the older "
            "unmapped_sections safety net (which omitted the text)."
        ),
    )
    available_sections: list[SectionTocEntry] = Field(
        default_factory=list,
        description=(
            "Table of contents — every populated section in the insert XML, with "
            "section number, title, char count, and the wrapper field name (or null "
            "if unmapped). Always returned regardless of which fields the caller "
            "requested. Lets LLM clients see what else is in this drug's insert "
            "without a second tool call; never assume `fields` is exhaustive."
        ),
    )
    images: list[ImageRef] = Field(
        default_factory=list,
        description=(
            "Inline insert images (e.g. 藥品外觀). Metadata always present; data_url "
            "(base64) only populated when response_format='full'."
        ),
    )
    main_factories: list[FactoryEntity] = Field(
        default_factory=list,
        description="主製造廠 — from <MAINFACTORY> XML repeats. Empty list if absent.",
    )
    sub_factories: list[FactoryEntity] = Field(
        default_factory=list,
        description="分裝/包裝廠 — from <SUBFACTORY> XML repeats. Empty list if absent.",
    )
    companies: list[CompanyEntity] = Field(
        default_factory=list,
        description="國內藥商 — from <COMPANY> XML repeats. Empty list if absent.",
    )


class UpdateEntry(BaseModel):
    """One updated insert in `check_insert_updates.updates`."""

    model_config = ConfigDict(frozen=True)

    license_no: str
    name_zh: str
    last_update_date: str


class BatchError(BaseModel):
    """One per-window failure in `check_insert_updates.batch_errors`.

    Surfaced (not swallowed) so the caller knows part of the date range
    failed and can decide whether to retry that window.
    """

    model_config = ConfigDict(frozen=True)

    window: list[str] = Field(description="[start_iso, end_iso] of the batch that failed.")
    code: str = Field(description="RCode name.")
    message: str


class CheckInsertUpdatesResponse(BaseModel):
    """Response shape for `check_insert_updates`."""

    since_date: str = Field(description="Lower bound of the date range (echo, ISO format).")
    today: str | None = Field(
        default=None, description="Upper bound (defaults to today's Taiwan date)."
    )
    error: ErrorInfo | None = Field(
        default=None,
        description=(
            "Top-level error when the call could not check any day (invalid date, "
            "range too wide, or every day in the range failed). Never read total=0 "
            "as 'no updates' when error is set."
        ),
    )
    days_checked: int = Field(
        default=0,
        description="Number of days successfully queried from TFDA.",
    )
    days_failed: int = Field(
        default=0,
        description="Number of days whose TFDA request failed (each listed in `batch_errors`).",
    )
    total: int = Field(
        default=0,
        description=(
            "Number of unique inserts updated across the days that succeeded "
            "(`days_checked`), pre-truncation."
        ),
    )
    returned: int = Field(
        default=0,
        description="Number of entries actually in `updates` (== total unless truncated).",
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True iff total > returned — `updates` was capped at `limit`. The newest "
            "entries are kept; narrow the date range or raise `limit` to see the rest. "
            "`by_date` and `total` still reflect ALL updates."
        ),
    )
    by_date: dict[str, int] = Field(
        default_factory=dict,
        description="Histogram of {YYYY-MM-DD: count} over ALL updates, sorted newest-first.",
    )
    updates: list[UpdateEntry] = Field(
        default_factory=list,
        description="Updated inserts, sorted by last_update_date descending, capped at `limit`.",
    )
    batch_errors: list[BatchError] = Field(
        default_factory=list,
        description="Per-window failures (surfaced rather than swallowed).",
    )


class NhiDrugItemRow(BaseModel):
    """One currently-effective NHI drug item, as returned to an MCP client."""

    model_config = ConfigDict(extra="forbid")

    nhi_code: str = Field(description="健保藥品代號 (e.g. AC49322100).")
    name_zh: str = Field(description="藥品中文名稱.")
    name_en: str = Field(description="藥品英文名稱.")
    ingredient: str = Field(description="分類分組名稱 — ingredient, form, and strength.")
    form: str = Field(description="劑型.")
    spec_amount: str = Field(default="", description="規格量 (often blank upstream).")
    spec_unit: str = Field(default="", description="規格單位 (often blank upstream).")
    single_or_compound: str = Field(default="", description="單方 or 複方.")
    drug_classify: str = Field(default="", description="藥品分類 (e.g. BA/BE學名藥, 研發廠).")
    atc_code: str = Field(default="", description="ATC 代碼.")
    reimbursement_status: Literal["reimbursed", "delisted", "not_priced"] = Field(
        description=(
            "'reimbursed' = NHI lists a unit price. 'delisted' = 支付價 is 0.00, "
            "meaning 停止給付 — this is NOT a free drug. 'not_priced' = 支付價 is "
            "'-'; 健保署未以單價列示，原因未載明，不要推論 (do NOT infer a reason)."  # noqa: RUF001
        )
    )
    price: float | None = Field(
        default=None,
        description=(
            "支付價 in TWD. Null whenever reimbursement_status is not 'reimbursed'. "
            "Never present a null or a zero to the user as 'free'."
        ),
    )
    price_raw: str = Field(
        default="", description="Verbatim upstream 支付價 cell ('8.60' / '0.00' / '-')."
    )
    effective_start: str | None = Field(
        default=None, description="有效起日 as ISO 'YYYY-MM-DD' (converted from ROC)."
    )
    effective_end: str | None = Field(
        default=None, description="有效迄日; null means no end date (the 9991231 sentinel)."
    )
    vendor: str = Field(default="", description="藥商.")
    manufacturer: str = Field(default="", description="製造廠名稱.")
    payment_rule_sections: list[str] = Field(
        default_factory=list,
        description=(
            "健保給付規定章節 codes, verbatim with the trailing dot ('1.2.1.'). An "
            "empty list is 未載明 — the item carries no chapter reference (60.4% of "
            "current rows) — NOT 'no restrictions apply'."
        ),
    )
    payment_rule_urls: list[str] = Field(
        default_factory=list,
        description=(
            "Official NHI chapter PDF URLs. Passed through, NOT fetched — the "
            "client opens them if the regulation text is needed."
        ),
    )
    license_no: str | None = Field(
        default=None,
        description=(
            "TFDA 許可證字號 derived from the item's official licence link; pass it "
            "to get_package_insert. Null when the upstream link carries a six-digit "
            "legacy code that maps to no known prefix — do NOT guess the licence."
        ),
    )


class GetNhiDrugItemResponse(BaseModel):
    """Response shape for `get_nhi_drug_item` (forward: 健保代碼 → item)."""

    model_config = ConfigDict(extra="forbid")

    nhi_code: str = Field(description="Echo of the nhi_code the caller passed.")
    error: ErrorInfo | None = Field(default=None, description="Null on success.")
    item_on_file: bool | None = Field(
        default=None,
        description=(
            "True iff this 健保代碼 exists in the NHI drug-item file. False means "
            "查無此健保代碼 — usually a mistyped code. Null means it could not be "
            "determined because `error` is set: report the error, and NEVER say the "
            "code is mistyped or 查無此健保代碼."
        ),
    )
    item: NhiDrugItemRow | None = Field(default=None, description="Null when not on file.")
    source_url: str | None = Field(default=None, description="NHI dataset URL (cite as evidence).")
    dataset_retrieved_at: str | None = Field(
        default=None, description="ISO 8601 UTC time the NHI index was last loaded."
    )
    dataset_age_hours: float | None = Field(
        default=None, description="Age of the NHI index in hours at response time."
    )
    is_stale: bool = Field(
        default=False,
        description="True iff the index is past its TTL and a background reload is under way.",
    )
    attribution: Attribution | None = Field(
        default=None, description="Official-data vs third-party-wrapper origin."
    )


class ListNhiDrugItemsResponse(BaseModel):
    """Response shape for `list_nhi_drug_items` (reverse: 許可證 → items)."""

    model_config = ConfigDict(extra="forbid")

    license_no: str = Field(description="Echo of the license_no the caller passed.")
    error: ErrorInfo | None = Field(default=None, description="Null on success.")
    nhi_listed: bool | None = Field(
        default=None,
        description=(
            "True iff this licence has at least one NHI item. False is a FACT, not "
            "a failure: 此藥未納入健保給付. It applies to 42.9% of active licences, so "
            "report it as 'not covered by NHI', never as 查無此藥. Null means it could "
            "not be determined because `error` is set: report the error, and NEVER "
            "say 未納入健保給付."
        ),
    )
    any_reimbursed: bool | None = Field(
        default=None,
        description=(
            "True iff at least one item is currently reimbursed. False with "
            "nhi_listed true means every item is 停止給付. Null means it could not be "
            "determined because `error` is set: report the error, and NEVER say "
            "停止給付 or 未給付."
        ),
    )
    items: list[NhiDrugItemRow] = Field(
        default_factory=list, description="Items for this licence (avg 1.88, max 23)."
    )
    total: int = Field(default=0, description="Total matching items before `limit` was applied.")
    truncated: bool = Field(default=False, description="True iff `items` was capped by `limit`.")
    source_url: str | None = Field(default=None, description="NHI dataset URL (cite as evidence).")
    dataset_retrieved_at: str | None = Field(
        default=None, description="ISO 8601 UTC time the NHI index was last loaded."
    )
    dataset_age_hours: float | None = Field(
        default=None, description="Age of the NHI index in hours at response time."
    )
    is_stale: bool = Field(
        default=False,
        description="True iff the index is past its TTL and a background reload is under way.",
    )
    attribution: Attribution | None = Field(
        default=None, description="Official-data vs third-party-wrapper origin."
    )


__all__ = [
    "AdditionalSection",
    "Attribution",
    "BatchError",
    "CheckInsertUpdatesResponse",
    "CompanyEntity",
    "DrugLicenseRow",
    "ErrorInfo",
    "FactoryEntity",
    "GetDrugAppearanceResponse",
    "GetNhiDrugItemResponse",
    "GetPackageInsertResponse",
    "ImageRef",
    "IngredientGroup",
    "InsertVersionInfo",
    "ListNhiDrugItemsResponse",
    "NhiDrugItemRow",
    "SearchByIngredientResponse",
    "SearchDrugsResponse",
    "SectionTocEntry",
    "UnknownFieldInfo",
    "UpdateEntry",
]
