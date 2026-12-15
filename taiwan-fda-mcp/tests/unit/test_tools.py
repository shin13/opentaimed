# path: tests/unit/test_tools.py
# brief: Verify tools.py entry-point behaviour.

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

import taiwan_fda_mcp.sources.opendata.appearance_store as _appearance_store_mod
import taiwan_fda_mcp.tools as _tools_mod
from taiwan_fda_mcp.config import Settings
from taiwan_fda_mcp.exceptions import DatasetFetchError, RCode
from taiwan_fda_mcp.models import DrugInsert
from taiwan_fda_mcp.sources.insert.cache import get_insert_cache
from taiwan_fda_mcp.sources.insert.throttle import get_insert_throttle
from taiwan_fda_mcp.sources.nhi.dataset import parse_rows as nhi_parse_rows
from taiwan_fda_mcp.sources.nhi.dataset import write_to_cache as nhi_write_to_cache
from taiwan_fda_mcp.sources.nhi.store import get_nhi_store
from taiwan_fda_mcp.sources.opendata.appearance_store import get_appearance_store
from taiwan_fda_mcp.sources.opendata.dataset37 import (
    load_from_cache,
    parse_rows,
    write_to_cache,
)
from taiwan_fda_mcp.sources.opendata.dataset42 import parse_rows as parse_rows_42
from taiwan_fda_mcp.sources.opendata.dataset42 import write_to_cache as write_to_cache_42
from taiwan_fda_mcp.tool_responses import (
    GetDrugAppearanceResponse,
    GetNhiDrugItemResponse,
    GetPackageInsertResponse,
    ListNhiDrugItemsResponse,
)
from taiwan_fda_mcp.tools import (
    check_insert_updates,
    get_drug_appearance,
    get_nhi_drug_item,
    get_package_insert,
    list_nhi_drug_items,
    search_by_ingredient,
    search_drugs,
)


@pytest.fixture(autouse=True)
def _reset_module_caches():
    """Clear tools.py module-level Dataset 37 refresh state between tests."""
    _tools_mod._LICENSES_CACHE = None
    _tools_mod._LICENSES_LOADED_AT = None
    _tools_mod._LAST_REFRESH_FAILED_AT = None
    _tools_mod._REFRESH_TASK = None
    _tools_mod._REFRESH_LOCK = None
    _tools_mod._UPDATES_SEMAPHORE = None


def make_settings(*, cache_dir: Path, ttl_hours: int = 24) -> Settings:
    """Settings pointed at a temp cache dir, with no real rate-limit delay."""
    return Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=cache_dir,
        DATASET37_TTL_HOURS=ttl_hours,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
    )


@pytest.fixture
def seeded_settings(tmp_path: Path, fixtures_dir: Path) -> Settings:
    """Settings with a pre-seeded Dataset 37 cache so tools never hit the network for it."""
    raw = json.loads((fixtures_dir / "dataset37_sample.json").read_text(encoding="utf-8"))
    rows = parse_rows(raw)
    cache_dir = tmp_path / "ds37"
    write_to_cache(rows, cache_dir)
    return Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=cache_dir,
        DATASET37_TTL_HOURS=24,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.0,
    )


def test_get_package_insert_response_has_cache_fields():
    r = GetPackageInsertResponse(license_no="X")
    assert r.from_cache is False  # safe default
    assert r.cache_age_hours is None
    r2 = GetPackageInsertResponse(license_no="X", from_cache=True, cache_age_hours=1.5)
    assert r2.from_cache is True
    assert r2.cache_age_hours == 1.5  # noqa: PLR2004


@pytest.mark.asyncio
async def test_search_drugs_returns_envelope_with_total(seeded_settings):
    response = (await search_drugs(query="脈優", settings=seeded_settings)).model_dump()
    assert response["query"] == "脈優"
    assert response["error"] is None
    assert response["total_matched"] == 1
    assert response["returned"] == 1
    assert response["truncated"] is False
    row = response["results"][0]
    assert row["license_no"] == "衛署藥輸字第021571號"
    assert row["name_zh"] == "脈優錠５毫克"
    assert row["manufacturers"] == ["久裕企業股份有限公司"]
    assert "manufacturer" not in row
    assert row["country"] == "IT"


@pytest.mark.asyncio
async def test_search_drugs_signals_truncation(seeded_settings):
    """When limit < total, response must signal truncation so caller can paginate."""
    response = (await search_drugs(query="錠", limit=1, settings=seeded_settings)).model_dump()
    assert response["total_matched"] >= 1
    if response["total_matched"] > 1:
        assert response["truncated"] is True
        assert response["returned"] == 1


@pytest.fixture
def ingredient_seeded_settings(tmp_path: Path, fixtures_dir: Path) -> Settings:
    """Settings seeded with the richer ingredient fixture (mono + combo rows)."""
    raw = json.loads(
        (fixtures_dir / "dataset37_ingredient_sample.json").read_text(encoding="utf-8")
    )
    cache_dir = tmp_path / "ds37"
    write_to_cache(parse_rows(raw), cache_dir)
    return Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=cache_dir,
        DATASET37_TTL_HOURS=24,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.0,
    )


@pytest.mark.asyncio
async def test_search_by_ingredient_groups_mono_and_combo(ingredient_seeded_settings):
    """Full orchestrator path: disk cache → filter → group → Pydantic response."""
    resp = await search_by_ingredient("amlodipine", settings=ingredient_seeded_settings)
    assert resp.error is None
    assert resp.total_matched == 7  # noqa: PLR2004  distinct amlodipine licenses
    assert resp.mono_count == 3  # noqa: PLR2004
    assert resp.combo_count == 4  # noqa: PLR2004
    # 單方 groups sort first.
    first_combo = next(i for i, g in enumerate(resp.groups) if not g.is_mono)
    assert all(resp.groups[i].is_mono for i in range(first_combo))
    # besylate/besilate stay distinct combo groups (deliberate 假分裂).
    combo_sigs = {tuple(g.components) for g in resp.groups if not g.is_mono}
    assert ("AMLODIPINE BESYLATE", "VALSARTAN") in combo_sigs
    assert ("AMLODIPINE BESILATE", "VALSARTAN") in combo_sigs
    # Attribution is surfaced (third-party wrapper disclosure).
    assert resp.attribution is not None


@pytest.mark.asyncio
async def test_search_by_ingredient_per_group_truncation(ingredient_seeded_settings):
    """limit_per_group caps licenses within a group but count reports the true size."""
    resp = await search_by_ingredient(
        "amlodipine", limit_per_group=1, settings=ingredient_seeded_settings
    )
    val = next(
        g for g in resp.groups if tuple(g.components) == ("AMLODIPINE BESYLATE", "VALSARTAN")
    )
    assert val.count == 2  # noqa: PLR2004  true group size preserved
    assert val.returned == 1
    assert val.truncated is True


@pytest.mark.asyncio
async def test_search_by_ingredient_blank_is_error(ingredient_seeded_settings):
    resp = await search_by_ingredient("   ", settings=ingredient_seeded_settings)
    assert resp.error is not None
    assert resp.error.code == RCode.SEARCH_NO_CRITERIA.name
    assert resp.groups == []


@pytest.mark.asyncio
async def test_get_package_insert_key_fields(seeded_settings, fixtures_dir):
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()

    assert result["license_no"] == "衛署藥輸字第021571號"
    fields = result["fields"]
    assert "indication" in fields
    assert "高血壓" in fields["indication"]
    assert "dosage" in fields
    assert "5 mg" in fields["dosage"]
    # warnings now maps purely to §5 (no longer merges the top-level <WARNING>).
    assert "warnings" in fields
    assert "葡萄柚汁" in fields["warnings"]
    assert "心衰竭" not in fields["warnings"]
    # The BBW (top-level <WARNING>) is its own field and is in the default set.
    assert "special_warning" in fields
    assert "心衰竭" in fields["special_warning"]
    assert "side_effects" in fields
    assert "頭痛" in fields["side_effects"]

    assert result["source_url"].endswith("license=02021571&s_code=&startdate=&enddate=")
    assert result["human_url"] == (
        "https://mcp.fda.gov.tw/im_detail_1/"
        "%E8%A1%9B%E7%BD%B2%E8%97%A5%E8%BC%B8%E5%AD%97%E7%AC%AC021571%E8%99%9F"
    )
    assert result["last_update_date"] == "2025-10-29"
    datetime.fromisoformat(result["retrieved_at"])

    # Section paths satisfy spec §14 citation requirement.
    assert result["field_sections"]["indication"] == "2"
    assert result["field_sections"]["dosage"] == "3"
    assert result["field_sections"]["warnings"] == "5"
    assert result["field_sections"]["side_effects"] == "8"

    # Attribution: data is official, wrapper is not.
    assert result["attribution"]["data_official"] is True
    assert "NOT a TFDA product" in result["attribution"]["wrapper"]


@pytest.mark.asyncio
async def test_get_package_insert_explicit_fields(seeded_settings, fixtures_dir):
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["indication", "name_zh", "manufacturer"],
                settings=seeded_settings,
            )
        ).model_dump(exclude_none=True)
    assert set(result["fields"]) == {"indication", "name_zh", "manufacturer"}
    assert result["fields"]["name_zh"] == "脈優錠５毫克"
    assert result["fields"]["manufacturer"] == "久裕企業股份有限公司"
    assert "unknown_fields" not in result


@pytest.mark.asyncio
async def test_get_package_insert_unknown_field_surfaces_error(seeded_settings, fixtures_dir):
    """Unknown field names must be surfaced in the response, not silently dropped.

    Otherwise the caller (an LLM) has no signal to correct itself and ends up
    re-fetching with fields="all", wasting tokens.
    """
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["indication", "contraindication", "bogus"],  # singular typo + nonsense
                settings=seeded_settings,
            )
        ).model_dump()
    assert "indication" in result["fields"]
    inputs = [u["input"] for u in result["unknown_fields"]]
    assert inputs == ["contraindication", "bogus"]
    # `contraindication` (singular) is one letter off → did_you_mean should catch it.
    by_input = {u["input"]: u["did_you_mean"] for u in result["unknown_fields"]}
    assert by_input["contraindication"] == "contraindications"
    # `bogus` has no close match → did_you_mean is None.
    assert by_input["bogus"] is None


@pytest.mark.asyncio
async def test_get_package_insert_new_section_fields(seeded_settings, fixtures_dir):
    """All 8 newly-mapped sections (1.2, 6, 9, 12, 13.2, 13.4, 14, 15) extract correctly."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=[
                    "excipients",
                    "special_populations",
                    "overdose",
                    "clinical_trials",
                    "shelf_life",
                    "storage_cautions",
                    "patient_instructions",
                    "other_info",
                ],
                settings=seeded_settings,
            )
        ).model_dump()

    fields = result["fields"]
    sections = result["field_sections"]

    assert "微晶纖維素" in fields["excipients"]
    assert sections["excipients"] == "1.2"
    # section 6 parent now folds 6.1 through 6.8; assert a fragment from the sub-sections.
    assert "避免使用" in fields["special_populations"]
    assert sections["special_populations"] == "6"
    assert "支持性治療" in fields["overdose"]
    assert sections["overdose"] == "9"
    assert "ALLHAT" in fields["clinical_trials"]
    assert sections["clinical_trials"] == "12"
    assert "36 個月" in fields["shelf_life"]
    assert sections["shelf_life"] == "13.2"
    assert "避光" in fields["storage_cautions"]
    assert sections["storage_cautions"] == "13.4"
    assert "葡萄柚汁" in fields["patient_instructions"]
    assert sections["patient_instructions"] == "14"
    assert "健保用藥" in fields["other_info"]
    assert sections["other_info"] == "15"


@pytest.mark.asyncio
async def test_get_package_insert_key_fields_includes_excipients(seeded_settings, fixtures_dir):
    """excipients is in KEY_FIELDS so default calls surface allergens."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()
    assert "excipients" in result["fields"]
    assert "微晶纖維素" in result["fields"]["excipients"]


@pytest.mark.asyncio
async def test_get_package_insert_unsupported_prefix(seeded_settings):
    result = (
        await get_package_insert(
            license_no="衛部中藥製字第000001號",
            settings=seeded_settings,
        )
    ).model_dump(exclude_none=True, exclude_defaults=True)
    # Unified error contract: error dict populated, payload defaults excluded so
    # they don't leak as empty values into the wire format.
    assert result["error"]["code"] == "LICENSE_PREFIX_UNSUPPORTED"
    assert "fields" not in result
    assert "source_url" not in result


@pytest.mark.asyncio
async def test_get_package_insert_success_has_null_error(seeded_settings, fixtures_dir):
    """Successful response has `error: null` so callers can branch uniformly."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()
    assert result["error"] is None
    assert result["alternate_versions"] == []  # fixture has 1 insert → no alternates
    assert result["insert_version"] is not None


@pytest.mark.asyncio
async def test_check_insert_updates_batches_date_ranges(seeded_settings, fixtures_dir):
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        results = (
            await check_insert_updates(
                since_date="2025-10-01",
                today="2025-10-29",
                settings=seeded_settings,
            )
        ).model_dump()
    # 29-day span → one call per day, every day once, in order, startdate == enddate.
    starts = [c.request.url.params["startdate"] for c in route.calls]
    ends = [c.request.url.params["enddate"] for c in route.calls]
    assert starts == [f"2025/10/{d:02d}" for d in range(1, 30)]
    assert ends == starts
    assert results["error"] is None
    assert results["since_date"] == "2025-10-01"
    assert results["today"] == "2025-10-29"
    assert results["total"] >= 1
    assert any(u["license_no"] == "衛署藥輸字第021571號" for u in results["updates"])
    # by_date is keyed by date string, values are counts.
    assert sum(results["by_date"].values()) == results["total"]
    assert results["batch_errors"] == []


@pytest.mark.asyncio
async def test_check_insert_updates_failed_day_is_surfaced_and_others_kept(
    seeded_settings, fixtures_dir
):
    """One failed day lands in `batch_errors` as that day alone; the other days still return."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()

    def _respond(request: httpx.Request) -> httpx.Response:
        # 404 is terminal (no retry), so the test needs no backoff sleeps.
        startdate = request.url.params["startdate"]
        if startdate == "2025/10/28":
            return httpx.Response(404)
        # A distinct license per day, so de-duplication cannot hide a lost day.
        day = startdate.replace("/", "-")
        body = xml.decode().replace("衛署藥輸字第021571號", f"TEST-{day}", 1)
        body = body.replace("<VDATE>2025-10-29</VDATE>", f"<VDATE>{day}</VDATE>", 1)
        return httpx.Response(200, content=body.encode())

    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(side_effect=_respond)
        results = (
            await check_insert_updates(
                since_date="2025-10-27", today="2025-10-29", settings=seeded_settings
            )
        ).model_dump()
    assert results["error"] is None
    assert [e["window"] for e in results["batch_errors"]] == [["2025-10-28", "2025-10-28"]]
    assert results["batch_errors"][0]["code"] == "INSERT_FETCH_FAILED"
    # The days before and after the failed one are both kept.
    assert sorted(u["license_no"] for u in results["updates"]) == [
        "TEST-2025-10-27",
        "TEST-2025-10-29",
    ]
    assert results["by_date"] == {"2025-10-29": 1, "2025-10-27": 1}


class _FrozenDatetime(datetime):
    """`datetime` whose now() is 2026-11-24 17:30 UTC = 2026-11-25 01:30 in Taiwan."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        frozen = datetime(2026, 11, 24, 17, 30, tzinfo=UTC)
        return frozen.astimezone(tz) if tz else frozen.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_check_insert_updates_default_today_is_taiwan_date(
    seeded_settings, fixtures_dir, monkeypatch
):
    """Between 00:00 and 08:00 Taiwan time the UTC date is still yesterday; use Taiwan's."""
    monkeypatch.setattr(_tools_mod, "datetime", _FrozenDatetime)
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = await check_insert_updates("2026-11-25", settings=seeded_settings)
    assert result.error is None
    assert result.today == "2026-11-25"
    assert [c.request.url.params["startdate"] for c in route.calls] == ["2026/11/25"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("since_date", "today", "code"),
    [
        ("2025-10-30", "2025-10-29", "INVALID_DATE"),  # since_date after today
        ("2025-10-29", "not-a-date", "INVALID_DATE"),  # today does not parse
        ("2025-09-28", "2025-10-29", "DATE_RANGE_TOO_WIDE"),  # 32 days
    ],
)
async def test_check_insert_updates_rejects_bad_ranges_without_requests(
    seeded_settings, since_date, today, code
):
    """A bad range is an error, never an empty success, and sends no FDA request."""
    async with respx.mock(base_url="https://mcp.fda.gov.tw", assert_all_called=False) as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(return_value=httpx.Response(500))
        result = await check_insert_updates(since_date, today=today, settings=seeded_settings)
    assert result.error is not None
    assert result.error.code == code
    assert result.total == 0
    assert route.call_count == 0


@pytest.mark.asyncio
async def test_check_insert_updates_allows_exactly_max_days(seeded_settings, fixtures_dir):
    """The cap is inclusive: a 31-day range runs, one call per day."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = await check_insert_updates(
            "2025-09-29", today="2025-10-29", settings=seeded_settings
        )
    assert result.error is None
    assert route.call_count == _tools_mod.INSERT_UPDATES_MAX_DAYS == 31  # noqa: PLR2004


@pytest.mark.asyncio
async def test_check_insert_updates_filters_license_list(seeded_settings, fixtures_dir):
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        results = (
            await check_insert_updates(
                since_date="2025-10-25",
                today="2025-10-29",
                license_list=["衛部藥輸字第026701號"],
                settings=seeded_settings,
            )
        ).model_dump()
    assert results["updates"] == []
    assert results["total"] == 0
    assert results["by_date"] == {}
    assert results["error"] is None


@pytest.mark.asyncio
async def test_check_insert_updates_truncates_at_limit(seeded_settings, monkeypatch):
    """S4.3: `updates` is capped at `limit`; `total` keeps the full count and
    `truncated` flags the cut. `by_date` still summarises ALL updates."""
    many = [
        DrugInsert(license_no=f"L{i}", name_zh=f"藥{i}", name_en=f"D{i}", update_date="2025-10-20")
        for i in range(5)
    ]

    async def _fake_fetch(**_kwargs):
        return many

    monkeypatch.setattr(_tools_mod, "fetch_drug_insert", _fake_fetch)
    result = (
        await check_insert_updates(
            since_date="2025-10-19", today="2025-10-20", limit=2, settings=seeded_settings
        )
    ).model_dump()
    assert result["total"] == 5  # noqa: PLR2004
    assert result["returned"] == 2  # noqa: PLR2004
    assert len(result["updates"]) == 2  # noqa: PLR2004
    assert result["truncated"] is True
    # Histogram reflects every update, not just the returned slice.
    assert sum(result["by_date"].values()) == 5  # noqa: PLR2004


@pytest.mark.asyncio
async def test_check_insert_updates_not_truncated_under_limit(seeded_settings, fixtures_dir):
    """Default limit leaves a small result set untouched: returned == total, truncated False."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await check_insert_updates(
                since_date="2025-10-25", today="2025-10-29", settings=seeded_settings
            )
        ).model_dump()
    assert result["truncated"] is False
    assert result["returned"] == result["total"]


@pytest.mark.asyncio
async def test_get_package_insert_last_update_date_not_duplicated_in_fields(
    seeded_settings, fixtures_dir
):
    """S4.1: last_update_date is top-level metadata only — never duplicated inside `fields`."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(license_no="衛署藥輸字第021571號", settings=seeded_settings)
        ).model_dump(exclude_none=True)
    assert result["last_update_date"] == "2025-10-29"
    assert "last_update_date" not in result["fields"]


@pytest.mark.asyncio
async def test_get_package_insert_explicit_last_update_date_not_flagged_unknown(
    seeded_settings, fixtures_dir
):
    """Explicitly requesting last_update_date is accepted (served top-level), not 'unknown'."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["last_update_date", "indication"],
                settings=seeded_settings,
            )
        ).model_dump(exclude_none=True)
    assert result["last_update_date"] == "2025-10-29"
    assert "last_update_date" not in result["fields"]
    assert "indication" in result["fields"]
    assert "unknown_fields" not in result


@pytest.mark.asyncio
async def test_get_package_insert_surfaces_additional_sections(
    seeded_settings, fixtures_dir
):
    """Text-bearing sections with no named field surface in additional_sections.

    Carries section_no + title + verbatim text, so a future TFDA-added section
    is not silently dropped (the way 1.2 賦形劑 was, before this plan).
    """
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()

    additional = result["additional_sections"]
    # Fixture has section 99 ("未來新欄位") deliberately without a named field.
    assert any(a["section_no"] == "99" for a in additional), additional
    entry_99 = next(a for a in additional if a["section_no"] == "99")
    assert entry_99["title"] == "未來新欄位"
    # The text is carried verbatim (HTML-stripped), not just the section number.
    assert "模擬" in entry_99["text"]
    # Sanity: known sections (e.g. 1.1 ingredients, 2 indication) MUST NOT appear here.
    assert not any(a["section_no"] == "1.1" for a in additional)
    assert not any(a["section_no"] == "2" for a in additional)


@pytest.mark.asyncio
async def test_additional_sections_suppresses_mapped_parent_subsections(
    seeded_settings,
):
    """Sub-sections whose parent section is mapped must NOT appear in additional_sections.

    Example: section 10 'pharmacology' is mapped. The XML walker for that field
    already collects 10.1/10.2/10.3 descendants, so listing 10.1 in
    additional_sections would be a false positive — implying data is missing
    when it is in fact returned via the parent field.
    """
    xml = """<?xml version="1.0" encoding="utf-8"?>
<ROOTDOCUMENT>
  <DOCUMENT>
    <INFO>
      <SNO>衛署藥輸字第000001號</SNO>
      <CNAME>測試藥</CNAME>
      <ENAME>TESTDRUG</ENAME>
      <DTYPE>須由醫師處方使用</DTYPE>
      <SNAME></SNAME>
      <VERSION>1</VERSION>
      <VDATE>2026-01-01</VDATE>
    </INFO>
    <CONTENT>
      <SECTION LEVEL="1" ID="10">
        <NO>10</NO>
        <TITLE>藥理特性</TITLE>
        <SECTION LEVEL="2" ID="10.1">
          <NO>10.1</NO>
          <TITLE>作用機轉</TITLE>
          <VALUE type="text">&lt;p&gt;阻斷鈣離子通道。&lt;/p&gt;</VALUE>
        </SECTION>
        <SECTION LEVEL="2" ID="10.2">
          <NO>10.2</NO>
          <TITLE>藥效藥理特性</TITLE>
          <VALUE type="text">&lt;p&gt;血壓降低。&lt;/p&gt;</VALUE>
        </SECTION>
      </SECTION>
      <SECTION LEVEL="1" ID="99">
        <NO>99</NO>
        <TITLE>未來新欄位</TITLE>
        <VALUE type="text">&lt;p&gt;假章節。&lt;/p&gt;</VALUE>
      </SECTION>
    </CONTENT>
  </DOCUMENT>
</ROOTDOCUMENT>
""".encode()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第000001號",
                settings=seeded_settings,
            )
        ).model_dump()

    additional_numbers = {a["section_no"] for a in result["additional_sections"]}
    # 99 should appear (truly unmapped, no mapped parent).
    assert "99" in additional_numbers, additional_numbers
    # 10.1 and 10.2 must NOT appear (parent 10 is mapped → walker covers them).
    assert "10.1" not in additional_numbers, additional_numbers
    assert "10.2" not in additional_numbers, additional_numbers


_RX_SUBSECTION_EXPECTED = {
    "dosage_general": "3.1",
    "dosage_preparation": "3.2",
    "dosage_special_populations": "3.3",
    "abuse_dependence": "5.2",
    "machine_operation": "5.3",
    "lab_tests": "5.4",
    "other_precautions": "5.5",
    "pregnancy": "6.1",
    "lactation": "6.2",
    "reproductive": "6.3",
    "pediatric": "6.4",
    "geriatric": "6.5",
    "hepatic_impairment": "6.6",
    "renal_impairment": "6.7",
    "other_populations": "6.8",
    "adverse_clinical": "8.1",
    "adverse_trial": "8.2",
    "adverse_postmarketing": "8.3",
    "mechanism_of_action": "10.1",
    "pharmacodynamics": "10.2",
    "nonclinical_safety": "10.3",
}


@pytest.mark.asyncio
async def test_get_package_insert_rx_sub_sections_complete_coverage(
    seeded_settings, fixtures_dir
):
    """All 21 Rx sub-sections (§3.x/5.x/6.x/8.x/10.x) are individually addressable.

    Per 衛福部 110.09.14 公告, each sub-section must be exposable as its own field
    so callers can cite specific numbers (e.g. field_sections['geriatric'] == '6.5').
    """
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=list(_RX_SUBSECTION_EXPECTED),
                settings=seeded_settings,
            )
        ).model_dump()

    fields = result["fields"]
    field_sections = result["field_sections"]
    for f, expected_no in _RX_SUBSECTION_EXPECTED.items():
        assert f in fields, f"missing field {f}"
        assert fields[f], f"field {f} is empty (fixture broken?)"
        assert field_sections.get(f) == expected_no, (
            f"field {f} maps to section {field_sections.get(f)} expected {expected_no}"
        )
    assert result["unknown_fields"] is None


@pytest.mark.asyncio
async def test_special_warning_from_top_level_warning_element(seeded_settings, fixtures_dir):
    """`special_warning` returns the top-level <WARNING> element (加框警語 / BBW)."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["special_warning"],
                settings=seeded_settings,
            )
        ).model_dump()
    assert "心衰竭" in result["fields"]["special_warning"]
    # Non-empty BBW → not flagged as confirmed_absent.
    assert "special_warning" not in result["confirmed_absent"]


@pytest.mark.asyncio
async def test_confirmed_absent_for_empty_characteristics(seeded_settings, fixtures_dir):
    """An always-present field is confirmed_absent ONLY when its XML element exists and is empty.

    Distinguishes 'TFDA structurally confirms empty' from a missing XML element (#176).
    """
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    # The fixture omits <CHARACT> — missing element must NOT land in confirmed_absent.
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        missing_result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["characteristics"],
                settings=seeded_settings,
            )
        ).model_dump()
    assert missing_result["fields"]["characteristics"] == ""
    assert "characteristics" not in missing_result["confirmed_absent"]

    # Explicit empty <CHARACT></CHARACT> IS confirmed_absent.
    xml_with_empty_charact = xml.replace(b"<WARNING>", b"<CHARACT></CHARACT><WARNING>")
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml_with_empty_charact)
        )
        present_empty = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["characteristics"],
                settings=seeded_settings,
            )
        ).model_dump()
    assert present_empty["fields"]["characteristics"] == ""
    assert "characteristics" in present_empty["confirmed_absent"]


@pytest.mark.asyncio
async def test_confirmed_absent_excludes_missing_or_image_only_warning(
    seeded_settings, fixtures_dir
):
    """Missing or image-only <WARNING> must NEVER claim no boxed warning (#176)."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    warning_tag = b"<WARNING>&lt;p&gt;&lt;strong&gt;\xe8\xad\xa6\xe8\xaa\x9e\xef\xbc\x9a&lt;/strong&gt;\xe5\xbf\x83\xe8\xa1\xb0\xe7\xab\xad\xe6\x82\xa3\xe8\x80\x85\xe6\x85\x8e\xe7\x94\xa8\xe3\x80\x82&lt;/p&gt;</WARNING>"
    assert warning_tag in xml

    # Case 1: <WARNING> element omitted completely.
    xml_no_warning = xml.replace(warning_tag, b"")
    # Case 2: <WARNING> holds only an <img> (html_to_text returns "").
    xml_img_warning = xml.replace(
        warning_tag, b"<WARNING>&lt;img src=&quot;bbw.png&quot;/&gt;</WARNING>"
    )
    # Case 3: <WARNING> is present and truly empty.
    xml_empty_warning = xml.replace(warning_tag, b"<WARNING></WARNING>")

    for payload, expected_absent in [
        (xml_no_warning, False),
        (xml_img_warning, False),
        (xml_empty_warning, True),
    ]:
        async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
            router.get("/Serv/Query.asmx/GetDrugDoc").mock(
                return_value=httpx.Response(200, content=payload)
            )
            resp = await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["special_warning"],
                settings=seeded_settings,
            )
        assert resp.fields["special_warning"] == ""
        assert ("special_warning" in resp.confirmed_absent) is expected_absent


@pytest.mark.asyncio
async def test_format_discriminator_rx(seeded_settings, fixtures_dir):
    """Fixture DTYPE=須由醫師處方使用 → format 'rx'."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()
    assert result["format"] == "rx"


@pytest.mark.asyncio
async def test_images_metadata_present_data_url_gated_on_full(seeded_settings, fixtures_dir):
    """Image metadata always surfaces; data_url only when response_format='full'."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        key_result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()
        full_result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                response_format="full",
                settings=seeded_settings,
            )
        ).model_dump()

    # Metadata present in both; the fixture §1.4 carries one image.
    assert len(key_result["images"]) == 1
    img = key_result["images"][0]
    assert img["section_no"] == "1.4"
    assert img["mime"] == "image/jpeg"
    assert img["size_bytes"] == 6  # noqa: PLR2004
    assert img["data_url"] is None  # not 'full' → no payload

    full_img = full_result["images"][0]
    assert full_img["data_url"] == "data:image/jpeg;base64,QUJDREVG"


@pytest.mark.asyncio
async def test_entity_lists_only_on_full(seeded_settings, fixtures_dir):
    """main_factories / sub_factories / companies surface only on response_format='full'."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        key_result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                settings=seeded_settings,
            )
        ).model_dump()
        full_result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                response_format="full",
                settings=seeded_settings,
            )
        ).model_dump()

    assert key_result["main_factories"] == []
    assert key_result["companies"] == []

    assert len(full_result["main_factories"]) == 1
    assert full_result["main_factories"][0]["name"] == "久裕企業股份有限公司"
    assert full_result["main_factories"][0]["number"] == "1"
    assert len(full_result["sub_factories"]) == 1
    assert len(full_result["companies"]) == 2  # noqa: PLR2004
    assert full_result["companies"][0]["name"] == "暉致醫藥股份有限公司"


# --- OTC dispatch + title-folding fidelity (Phase 3.2, ADR-0007 Strategy B) ----

_OTC_LICENSE = "衛署成製字第007884號"  # 安皮露 (ONPYLU)


async def _fetch_otc(seeded_settings, fixtures_dir, **kwargs):
    xml = (fixtures_dir / "getdrugdoc_otc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        return (
            await get_package_insert(license_no=_OTC_LICENSE, settings=seeded_settings, **kwargs)
        ).model_dump()


@pytest.mark.asyncio
async def test_otc_dispatch_and_coverage(seeded_settings, fixtures_dir):
    """安皮露 (DTYPE=成藥) dispatches to the OTC field space, not the Rx one."""
    result = await _fetch_otc(seeded_settings, fixtures_dir, fields="all")
    assert result["format"] == "otc"
    fields = result["fields"]
    # OTC field names present and populated:
    assert "香港腳" in fields["usage"]  # §2 用途(適應症)
    assert "Salicylic" in fields["ingredients"]  # §1.1
    assert "敷於患部" in fields["directions"]  # §4 用法用量
    assert result["field_sections"]["usage"] == "2"
    assert result["field_sections"]["directions"] == "4"
    # Rx-only field names MUST NOT appear in an OTC response:
    for rx_only in ("indication", "dosage", "warnings", "side_effects", "pharmacology"):
        assert rx_only not in fields, rx_only


@pytest.mark.asyncio
async def test_otc_title_borne_content_folds_into_stable_parents(seeded_settings, fixtures_dir):
    """OTC §3/§5 content lives in nested <TITLE>s — folded into the stable parents.

    §3.x / §5.x sub-numbering varies per drug (live-verified 2026-05-30), so only
    the parents usage_precautions / otc_warnings are named; title-folding keeps
    every sub-item's safety-critical text inside them.
    """
    result = await _fetch_otc(seeded_settings, fixtures_dir, fields="all")
    fields = result["fields"]
    # §3 parent folds 3.1 請勿使用 (過敏) + 3.4 其他 (外用-not-internal warning).
    assert "過敏" in fields["usage_precautions"]
    assert "不得內服" in fields["usage_precautions"]
    assert result["field_sections"]["usage_precautions"] == "3"
    # §5 parent folds the §5.1 副作用 table (紅斑) + §5.2 症狀 anaphylaxis red flags.
    assert "紅斑" in fields["otc_warnings"]
    assert "呼吸困難" in fields["otc_warnings"]
    assert result["field_sections"]["otc_warnings"] == "5"
    # Brittle per-number sub-fields are NOT exposed (they mislabel content across drugs).
    for dropped in ("do_not_use", "consult_doctor_before_use", "adverse_warning", "symptom_warning"):
        assert dropped not in fields


@pytest.mark.asyncio
async def test_otc_characteristics_shared_special_warning_invalid(seeded_settings, fixtures_dir):
    """characteristics (<CHARACT>) is shared; special_warning is Rx-only (no OTC BBW)."""
    result = await _fetch_otc(seeded_settings, fixtures_dir, fields=["characteristics", "special_warning"])
    assert "殺菌" in result["fields"]["characteristics"]
    assert "characteristics" not in result["confirmed_absent"]  # populated
    # special_warning is not a valid OTC field → surfaced as unknown, not silently dropped.
    assert result["unknown_fields"] is not None
    assert any(u["input"] == "special_warning" for u in result["unknown_fields"])


@pytest.mark.asyncio
async def test_get_package_insert_returns_available_sections_toc(seeded_settings, fixtures_dir):
    """Every response carries a TOC of every populated section, regardless of `fields`."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        result = (
            await get_package_insert(
                license_no="衛署藥輸字第021571號",
                fields=["indication"],  # narrow request — TOC must still list everything
                settings=seeded_settings,
            )
        ).model_dump()

    toc = result["available_sections"]
    assert isinstance(toc, list)
    assert len(toc) > 5  # noqa: PLR2004
    for entry in toc:
        assert set(entry) >= {"section_no", "title", "char_count", "field_name"}
        assert entry["char_count"] >= 0

    indication_entry = next(e for e in toc if e["section_no"] == "2")
    assert indication_entry["title"] == "適應症"
    assert indication_entry["field_name"] == "indication"
    assert indication_entry["char_count"] > 0

    # A section NOT requested but present must still appear, tagged with its field name.
    pediatric_entry = next((e for e in toc if e["section_no"] == "6.4"), None)
    assert pediatric_entry is not None
    assert pediatric_entry["field_name"] == "pediatric"

    # Unmapped section 99 appears with field_name=None.
    section99 = next((e for e in toc if e["section_no"] == "99"), None)
    assert section99 is not None
    assert section99["field_name"] is None


@pytest.mark.asyncio
async def test_otc_toc_lists_stable_parent_sections(seeded_settings, fixtures_dir):
    """OTC TOC lists the stable §3 使用上注意事項 parent (folded title content counted)."""
    result = await _fetch_otc(seeded_settings, fixtures_dir)
    toc = {e["section_no"]: e for e in result["available_sections"]}
    assert toc["2"]["field_name"] == "usage"
    assert toc["3"]["field_name"] == "usage_precautions"
    assert toc["3"]["char_count"] > 0  # folded §3 sub-item titles counted
    # §3.x sub-sections are not named fields; title-only ones are not listed individually.
    assert "3.1.1" not in toc
    assert toc.get("3.1", {}).get("field_name") is None


# --- Over-TTL blocking refresh (ADR-0012, supersedes ADR-0009 SWR) ------------


@pytest.mark.asyncio
async def test_stale_memo_blocks_and_serves_fresh_no_background(monkeypatch, tmp_path):
    """A stale memo blocks on an inline refresh, serves FRESH, schedules no retry."""
    fetched = {"n": 0}

    async def fake_fetch(base_url, **_kwargs):
        fetched["n"] += 1
        return []

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", fake_fetch)
    s = make_settings(cache_dir=tmp_path, ttl_hours=24)
    _tools_mod._LICENSES_CACHE = ["stale"]
    _tools_mod._LICENSES_LOADED_AT = 0.0  # epoch 1970 → unambiguously stale
    _tools_mod._REFRESH_TASK = None

    out = await _tools_mod._load_or_refresh_licenses(s)

    assert out == []  # served the freshly-fetched data, NOT the stale memo
    assert fetched["n"] == 1  # blocked on exactly one refresh
    assert _tools_mod._REFRESH_TASK is None  # success ⇒ no background retry scheduled
    assert _tools_mod._is_stale(s) is False


@pytest.mark.asyncio
async def test_fresh_memo_after_refresh_skips_second_fetch(monkeypatch, tmp_path):
    """After a stale call refreshes the memo, the next call is served fast (no fetch)."""
    started = {"n": 0}

    async def slow_fetch(base_url, **_kwargs):
        started["n"] += 1
        await asyncio.sleep(0.05)
        return []

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", slow_fetch)
    s = make_settings(cache_dir=tmp_path, ttl_hours=24)
    _tools_mod._LICENSES_CACHE = ["stale"]
    _tools_mod._LICENSES_LOADED_AT = 0.0
    _tools_mod._REFRESH_TASK = None

    await _tools_mod._load_or_refresh_licenses(s)  # blocks, refreshes memo to fresh
    await _tools_mod._load_or_refresh_licenses(s)  # now fresh → fast path, no fetch
    assert started["n"] == 1
    assert _tools_mod._REFRESH_TASK is None


@pytest.mark.asyncio
async def test_blocking_failure_serves_stale_and_schedules_background(monkeypatch, tmp_path):
    """On refresh failure: serve the stale memo (is_stale stays), schedule a bg retry."""
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_BACKOFF_SECONDS", 0.0)

    async def boom(*a, **k):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", boom)
    s = make_settings(cache_dir=tmp_path, ttl_hours=0)  # always stale
    _tools_mod._LICENSES_CACHE = ["old"]
    _tools_mod._LICENSES_LOADED_AT = 0.0
    _tools_mod._REFRESH_TASK = None

    out = await _tools_mod._load_or_refresh_licenses(s)

    assert out == ["old"]  # served stale, no raise
    assert _tools_mod._REFRESH_TASK is not None  # background retry scheduled on failure
    await _tools_mod._REFRESH_TASK
    assert _tools_mod._LICENSES_CACHE == ["old"]  # exhausted retries kept the stale memo


@pytest.mark.asyncio
async def test_cold_start_stale_disk_blocks_to_fresh(monkeypatch, tmp_path):
    """Cold start with a stale on-disk cache loads it, then blocks to refresh fresh."""
    fetched = {"n": 0}

    async def fake_fetch(base_url, **_kwargs):
        fetched["n"] += 1
        return []

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", fake_fetch)
    s = make_settings(cache_dir=tmp_path, ttl_hours=24)
    # Seed a cache file and backdate its mtime so it reads as stale.
    write_to_cache([], tmp_path)
    stale_path = tmp_path / "dataset37.json"
    old = time.time() - 48 * 3600
    os.utime(stale_path, (old, old))

    out = await _tools_mod._load_or_refresh_licenses(s)  # cold start (memo is None)

    assert out == []  # served the refreshed data
    assert fetched["n"] == 1  # stale disk → one blocking refresh
    assert _tools_mod._REFRESH_TASK is None  # success ⇒ no background retry
    assert _tools_mod._is_stale(s) is False


@pytest.mark.asyncio
async def test_search_response_carries_freshness(seeded_settings):
    """search_drugs surfaces explicit dataset freshness so the LLM can judge staleness."""
    resp = await search_drugs(query="脈優", settings=seeded_settings)
    assert resp.dataset_retrieved_at is not None
    datetime.fromisoformat(resp.dataset_retrieved_at)  # valid ISO 8601
    assert isinstance(resp.dataset_age_hours, float)
    assert resp.dataset_age_hours >= 0
    assert resp.is_stale is False  # freshly seeded cache is within TTL


@pytest.mark.asyncio
async def test_search_response_is_stale_when_serving_stale(monkeypatch, tmp_path):
    """When the served index is past TTL (refresh pending/failed), is_stale is True."""

    async def boom(base_url, **_kwargs):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", boom)
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_BACKOFF_SECONDS", 0.0)
    s = make_settings(cache_dir=tmp_path, ttl_hours=0)  # any age reads as stale
    _tools_mod._LICENSES_CACHE = []
    _tools_mod._LICENSES_LOADED_AT = 0.0

    resp = await search_drugs(query="脈優", settings=s)

    assert resp.is_stale is True
    assert resp.dataset_age_hours is not None
    assert resp.dataset_age_hours > 0
    if _tools_mod._REFRESH_TASK is not None:  # drain the scheduled background refresh
        await _tools_mod._REFRESH_TASK


@pytest.mark.asyncio
async def test_search_no_criteria_returns_error(seeded_settings):
    """No criteria → explicit SEARCH_NO_CRITERIA error, not a silent empty success."""
    resp = (await search_drugs(settings=seeded_settings)).model_dump()
    assert resp["error"]["code"] == "SEARCH_NO_CRITERIA"
    assert resp["total_matched"] == 0


@pytest.mark.asyncio
async def test_search_whitespace_only_is_no_criteria_error(seeded_settings):
    """Whitespace-only input is treated the same as no input (guard strips first)."""
    resp = (await search_drugs(query="   ", name_zh="  ", settings=seeded_settings)).model_dump()
    assert resp["error"]["code"] == "SEARCH_NO_CRITERIA"
    assert resp["total_matched"] == 0


@pytest.mark.asyncio
async def test_get_package_insert_configures_throttle_from_settings(
    seeded_settings, fixtures_dir: Path
):
    """tools.get_package_insert must push the configured interval onto the
    shared egress throttle so the gate is actually armed in Model B."""
    get_insert_throttle().min_interval = 0.0  # ensure pre-state is 0 before test

    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    settings = Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=seeded_settings.DATASET37_CACHE_DIR,
        DATASET37_TTL_HOURS=24,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        FDA_INSERT_BASE_URL="https://mcp.fda.gov.tw",
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.7,
    )
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        await get_package_insert("衛署藥輸字第021571號", settings=settings)
    assert get_insert_throttle().min_interval == 0.7  # noqa: PLR2004


@pytest.mark.asyncio
async def test_shutdown_cancels_inflight_refresh():
    async def never_finishes(*a, **k):
        await asyncio.sleep(3600)
        return []

    _tools_mod._REFRESH_TASK = asyncio.create_task(never_finishes())
    await asyncio.sleep(0)  # let it start
    await _tools_mod.shutdown()
    assert _tools_mod._REFRESH_TASK is None  # cancelled and cleared, no raise


@pytest.mark.asyncio
async def test_get_package_insert_cache_hit_skips_refetch(seeded_settings, fixtures_dir):
    """With the cache on, a repeat lookup is served from memory (one network call)."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    settings = seeded_settings.model_copy(update={"INSERT_CACHE_ENABLED": True})
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        first = await get_package_insert(license_no="衛署藥輸字第021571號", settings=settings)
        second = await get_package_insert(license_no="衛署藥輸字第021571號", settings=settings)

    assert route.call_count == 1  # second served from cache
    assert first.from_cache is False
    assert first.cache_age_hours is None
    assert second.from_cache is True
    assert second.cache_age_hours is not None
    assert second.cache_age_hours >= 0
    assert first.fields == second.fields  # identical content on a hit
    assert first.last_update_date == second.last_update_date  # citation currency unaffected


@pytest.mark.asyncio
async def test_get_package_insert_cache_disabled_refetches(seeded_settings, fixtures_dir):
    """Default (cache off): every call fetches live (ADR-0009 behaviour preserved)."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        route = router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        r1 = await get_package_insert(license_no="衛署藥輸字第021571號", settings=seeded_settings)
        r2 = await get_package_insert(license_no="衛署藥輸字第021571號", settings=seeded_settings)

    assert route.call_count == 2  # noqa: PLR2004
    assert r1.from_cache is False
    assert r2.from_cache is False
    assert r1.cache_age_hours is None
    assert r2.cache_age_hours is None


@pytest.mark.asyncio
async def test_check_insert_updates_bypasses_insert_cache(seeded_settings, fixtures_dir):
    """check_insert_updates must neither read nor write the insert cache (ADR-0011 §6)."""
    xml = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()
    settings = seeded_settings.model_copy(update={"INSERT_CACHE_ENABLED": True})
    cache = get_insert_cache()
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml)
        )
        await check_insert_updates("2025-10-20", today="2025-10-29", settings=settings)

    assert len(cache._store) == 0  # the date-sweep path never populated the cache


# --- ADR-0012: over-TTL blocking refresh -----------------------------------


def _seed_stale_memo(rows):
    """Put `rows` in the memo with a load time older than the TTL."""
    _tools_mod._LICENSES_CACHE = rows
    _tools_mod._LICENSES_LOADED_AT = time.time() - 25 * 3600


@pytest.mark.asyncio
async def test_is_stale_reflects_loaded_at(seeded_settings):
    _tools_mod._LICENSES_CACHE = []
    _tools_mod._LICENSES_LOADED_AT = time.time()
    assert _tools_mod._is_stale(seeded_settings) is False

    _tools_mod._LICENSES_LOADED_AT = time.time() - 25 * 3600  # older than 24h TTL
    assert _tools_mod._is_stale(seeded_settings) is True

    _tools_mod._LICENSES_LOADED_AT = None
    assert _tools_mod._is_stale(seeded_settings) is True  # never loaded ⇒ stale


@pytest.mark.asyncio
async def test_blocking_refresh_success_updates_memo(seeded_settings, monkeypatch):
    sentinel = ["ROWS"]

    async def _fake_fetch(base_url, **_kwargs):
        assert _kwargs["timeout"] == seeded_settings.DATASET37_REFRESH_TIMEOUT_SECONDS
        return sentinel

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _fake_fetch)
    # Sentinel rows aren't real DrugLicense objects — stub the disk write, which
    # is not what this test exercises (it verifies the memo swap + timeout wiring).
    monkeypatch.setattr(_tools_mod, "write_to_cache", lambda rows, cache_dir: None)
    ok = await _tools_mod._blocking_refresh(seeded_settings)
    assert ok is True
    assert _tools_mod._LICENSES_CACHE is sentinel
    assert _tools_mod._is_stale(seeded_settings) is False


@pytest.mark.asyncio
async def test_blocking_refresh_failure_keeps_memo(seeded_settings, monkeypatch):
    prior = ["OLD"]
    _tools_mod._LICENSES_CACHE = prior
    _tools_mod._LICENSES_LOADED_AT = time.time() - 25 * 3600

    async def _boom(base_url, **_kwargs):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _boom)
    ok = await _tools_mod._blocking_refresh(seeded_settings)
    assert ok is False
    assert _tools_mod._LICENSES_CACHE is prior  # unchanged
    assert _tools_mod._is_stale(seeded_settings) is True  # loaded_at untouched


@pytest.mark.asyncio
async def test_fresh_memo_serves_without_fetch(seeded_settings, monkeypatch):
    _tools_mod._LICENSES_CACHE = []
    _tools_mod._LICENSES_LOADED_AT = time.time()  # fresh

    async def _must_not_fetch(*a, **k):
        raise AssertionError("fetch_dataset37 must not be called on the fast path")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _must_not_fetch)
    out = await _tools_mod._load_or_refresh_licenses(seeded_settings)
    assert out == []


@pytest.mark.asyncio
async def test_stale_memo_blocks_then_serves_fresh(seeded_settings, monkeypatch):
    _seed_stale_memo(["OLD"])
    fresh = ["NEW"]
    calls = 0

    async def _fake_fetch(base_url, **_kwargs):
        nonlocal calls
        calls += 1
        return fresh

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _fake_fetch)
    monkeypatch.setattr(_tools_mod, "write_to_cache", lambda rows, cache_dir: None)
    out = await _tools_mod._load_or_refresh_licenses(seeded_settings)
    assert out is fresh
    assert calls == 1
    assert _tools_mod._is_stale(seeded_settings) is False


@pytest.mark.asyncio
async def test_no_disk_first_run_failure_raises(tmp_path, monkeypatch):
    settings = make_settings(cache_dir=tmp_path / "empty-ds37")  # no cache file

    async def _boom(*a, **k):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _boom)
    with pytest.raises(DatasetFetchError):
        await _tools_mod._load_or_refresh_licenses(settings)


@pytest.mark.asyncio
async def test_blocking_timeout_serves_stale_and_labels(seeded_settings, monkeypatch):
    """On refresh failure the search serves the stale snapshot with is_stale=True."""
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_BACKOFF_SECONDS", 0.0)
    # Seed a stale memo from the real fixture so the search matches something.
    _tools_mod._LICENSES_CACHE = load_from_cache(seeded_settings.DATASET37_CACHE_DIR)
    _tools_mod._LICENSES_LOADED_AT = time.time() - 25 * 3600

    async def _boom(*a, **k):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _boom)
    resp = (await search_drugs(query="脈優", settings=seeded_settings)).model_dump()
    assert resp["total_matched"] == 1  # served from the stale snapshot
    assert resp["is_stale"] is True
    assert resp["dataset_retrieved_at"] is not None
    if _tools_mod._REFRESH_TASK is not None:  # drain the scheduled background retry
        await _tools_mod._REFRESH_TASK


@pytest.mark.asyncio
async def test_concurrent_stale_callers_fetch_once(seeded_settings, monkeypatch):
    """Two concurrent stale calls trigger exactly one download (lock + re-check)."""
    _seed_stale_memo(["OLD"])
    calls = 0

    async def _slow_fetch(base_url, **_kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)  # widen the race window
        return ["NEW"]

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _slow_fetch)
    monkeypatch.setattr(_tools_mod, "write_to_cache", lambda rows, cache_dir: None)
    await asyncio.gather(
        _tools_mod._load_or_refresh_licenses(seeded_settings),
        _tools_mod._load_or_refresh_licenses(seeded_settings),
    )
    assert calls == 1


@pytest.mark.asyncio
async def test_background_refresh_retries_until_success(seeded_settings, monkeypatch):
    """_refresh_into_memo retries up to the cap; a later attempt can succeed."""
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_BACKOFF_SECONDS", 0.0)
    _seed_stale_memo(["OLD"])
    attempts = 0

    async def _fail_then_succeed(base_url, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 2:  # noqa: PLR2004
            raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "transient")
        return ["NEW"]

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _fail_then_succeed)
    monkeypatch.setattr(_tools_mod, "write_to_cache", lambda rows, cache_dir: None)
    await _tools_mod._refresh_into_memo(seeded_settings)
    assert attempts == 2  # noqa: PLR2004
    assert _tools_mod._LICENSES_CACHE == ["NEW"]
    assert _tools_mod._is_stale(seeded_settings) is False


@pytest.mark.asyncio
async def test_search_tools_return_error_info_on_first_run_dataset37_failure(tmp_path, monkeypatch):
    """search_drugs and search_by_ingredient return structured ErrorInfo, never raise (#179)."""
    settings = make_settings(cache_dir=tmp_path / "empty-ds37")

    async def _boom(*_a, **_k):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "upstream unreachable")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _boom)

    r_drugs = await search_drugs(query="脈優", settings=settings)
    assert r_drugs.error is not None
    assert r_drugs.error.code == "DATASET_FETCH_FAILED"
    assert r_drugs.results == []

    r_ing = await search_by_ingredient("amlodipine", settings=settings)
    assert r_ing.error is not None
    assert r_ing.error.code == "DATASET_FETCH_FAILED"
    assert r_ing.groups == []


@pytest.mark.asyncio
async def test_get_package_insert_succeeds_even_when_dataset37_fails(
    tmp_path, fixtures_dir, monkeypatch
):
    """A Dataset 37 failure must never discard an insert already fetched from TFDA (#179)."""
    settings = Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=tmp_path / "empty-ds37",
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.0,
    )
    xml_bytes = (fixtures_dir / "getdrugdoc_sample.xml").read_bytes()

    async def _boom(*_a, **_k):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "dataset37 down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _boom)

    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(
            return_value=httpx.Response(200, content=xml_bytes)
        )
        resp = await get_package_insert("衛署藥輸字第021571號", settings=settings)

    assert resp.error is None
    assert resp.fields.get("indication") == "高血壓、心絞痛。"


@pytest.mark.asyncio
async def test_failed_refresh_enters_cooldown_and_stops_herd(seeded_settings, monkeypatch):
    """Concurrent stale callers after a failing refresh must not queue N attempts (#179)."""
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(_tools_mod, "_BACKGROUND_REFRESH_RETRIES", 0)
    _seed_stale_memo(["OLD"])
    calls = 0

    async def _slow_boom(*_a, **_k):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _slow_boom)
    results = await asyncio.gather(
        *(_tools_mod._load_or_refresh_licenses(seeded_settings) for _ in range(5))
    )
    assert all(r == ["OLD"] for r in results)
    assert calls == 1  # remaining 4 saw cooldown and served stale immediately
    if _tools_mod._REFRESH_TASK is not None:
        await _tools_mod._REFRESH_TASK


@pytest.mark.asyncio
async def test_background_refresh_does_not_hold_lock_during_download(seeded_settings, monkeypatch):
    """A slow background Dataset 37 download must not block foreground stale callers."""
    _seed_stale_memo(["OLD"])
    _tools_mod._LAST_REFRESH_FAILED_AT = time.monotonic()  # foreground in cooldown
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_bg(*_a, **_k):
        started.set()
        await release.wait()
        return ["NEW"]

    monkeypatch.setattr(_tools_mod, "fetch_dataset37", _slow_bg)
    monkeypatch.setattr(_tools_mod, "write_to_cache", lambda rows, cache_dir: None)

    bg_task = asyncio.create_task(_tools_mod._refresh_into_memo(seeded_settings, retries=1, backoff=0.0))
    await started.wait()

    # While background download is in flight, acquiring the refresh lock must not block.
    assert not _tools_mod._get_refresh_lock().locked()
    out = await asyncio.wait_for(_tools_mod._load_or_refresh_licenses(seeded_settings), timeout=0.2)
    assert out == ["OLD"]

    release.set()
    await bg_task
    assert _tools_mod._LICENSES_CACHE == ["NEW"]
    assert _tools_mod._LAST_REFRESH_FAILED_AT is None


def test_get_drug_appearance_response_importable_and_flat():
    r = GetDrugAppearanceResponse(license_no="L1", appearance_on_file=False)
    assert r.appearance_on_file is False
    assert r.image_url is None
    assert r.shape == ""


@pytest.fixture(autouse=True)
def _reset_appearance_store():
    """Clear the process-wide appearance index between tests."""
    get_appearance_store().reset()


def _appearance_settings(tmp_path: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        DATASET42_CACHE_DIR=tmp_path,
        DATASET42_TTL_HOURS=24,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
    )


def _seed_appearance_cache(tmp_path: Path, rows: list[dict]) -> None:
    write_to_cache_42(parse_rows_42(rows), tmp_path)


@pytest.mark.asyncio
async def test_get_drug_appearance_hit(tmp_path):
    _seed_appearance_cache(
        tmp_path,
        [
            {
                "許可證字號": "內衛成製字第000075號",
                "中文品名": "蘇打錠",
                "形狀": "圓形",
                "顏色": "白",
                "標註一": "FY T061",
                "外觀圖檔連結": "https://mcp.fda.gov.tw/insert/shapeImg/abc?c=o",
            }
        ],
    )
    resp = await get_drug_appearance(
        "內衛成製字第000075號", settings=_appearance_settings(tmp_path)
    )
    assert resp.appearance_on_file is True
    assert resp.shape == "圓形"
    assert resp.imprint_1 == "FY T061"
    assert resp.image_url == "https://mcp.fda.gov.tw/insert/shapeImg/abc?c=o"
    assert resp.source_url is not None
    assert resp.attribution is not None
    assert resp.error is None


@pytest.mark.asyncio
async def test_get_drug_appearance_miss_is_not_error(tmp_path):
    _seed_appearance_cache(tmp_path, [{"許可證字號": "OTHER", "中文品名": "藥"}])
    resp = await get_drug_appearance("查無此證", settings=_appearance_settings(tmp_path))
    assert resp.appearance_on_file is False
    assert resp.error is None
    assert resp.image_url is None
    assert resp.dataset_retrieved_at is not None  # still cites the dataset


@pytest.mark.asyncio
async def test_get_drug_appearance_fetch_failure_is_unknown_not_absent(tmp_path, monkeypatch):
    """No cache and Dataset 42 unreachable: the flag is null, never False (未載明)."""

    async def _boom(*_args, **_kwargs):
        raise DatasetFetchError(RCode.DATASET_FETCH_FAILED, "down")

    monkeypatch.setattr(_appearance_store_mod, "fetch_dataset42", _boom)
    resp = await get_drug_appearance("L1", settings=_appearance_settings(tmp_path))
    assert resp.error is not None
    assert resp.error.code == "DATASET_FETCH_FAILED"
    assert resp.appearance_on_file is None


@pytest.mark.asyncio
async def test_get_drug_appearance_rejects_offhost_image_url(tmp_path):
    _seed_appearance_cache(
        tmp_path,
        [{"許可證字號": "L1", "中文品名": "藥", "外觀圖檔連結": "https://evil.example/x.png"}],
    )
    resp = await get_drug_appearance("L1", settings=_appearance_settings(tmp_path))
    assert resp.appearance_on_file is True
    assert resp.image_url is None  # off-host URL dropped


def test_get_nhi_drug_item_response_defaults_to_unknown():
    # False is a clinical fact (查無此健保代碼), so an unset flag must read as unknown.
    r = GetNhiDrugItemResponse(nhi_code="X")
    assert r.item_on_file is None
    assert r.item is None
    assert r.is_stale is False


def test_list_nhi_drug_items_response_defaults_to_unknown():
    # False is a clinical fact (此藥未納入健保給付), so an unset flag must read as unknown.
    r = ListNhiDrugItemsResponse(license_no="X")
    assert r.nhi_listed is None
    assert r.any_reimbursed is None
    assert r.items == []
    assert r.total == 0
    assert r.truncated is False


@pytest.fixture
def nhi_settings(tmp_path, fixtures_dir):
    """Settings with a pre-seeded NHI cache so the tools never hit the network."""
    rows = nhi_parse_rows((fixtures_dir / "nhi_drug_items_sample.csv").read_text(encoding="utf-8"))
    cache_dir = tmp_path / "nhi"
    nhi_write_to_cache(rows, cache_dir)
    get_nhi_store().reset()
    return Settings(  # type: ignore[call-arg]
        NHI_CACHE_DIR=cache_dir,
        NHI_TTL_HOURS=24,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.0,
    )


@pytest.mark.asyncio
async def test_get_nhi_drug_item_found(nhi_settings):
    r = await get_nhi_drug_item("AC49322100", settings=nhi_settings)
    assert r.item_on_file is True
    assert r.item is not None
    assert r.item.reimbursement_status == "reimbursed"
    assert r.item.license_no == "衛署藥製字第049322號"
    assert r.attribution is not None
    assert r.attribution.data_official is True
    assert "健保署" in r.attribution.data_source


@pytest.mark.asyncio
async def test_get_nhi_drug_item_not_found_is_a_fact_not_an_error(nhi_settings):
    r = await get_nhi_drug_item("ZZ00000000", settings=nhi_settings)
    assert r.item_on_file is False
    assert r.item is None
    assert r.error is None


@pytest.mark.asyncio
async def test_get_nhi_drug_item_trims_whitespace(nhi_settings):
    r = await get_nhi_drug_item("  AC49322100  ", settings=nhi_settings)
    assert r.item_on_file is True


@pytest.mark.asyncio
async def test_list_nhi_drug_items_returns_the_fan_out(nhi_settings):
    r = await list_nhi_drug_items("衛署藥製字第049322號", settings=nhi_settings)
    assert r.nhi_listed is True
    assert r.total == 2  # noqa: PLR2004
    assert r.truncated is False
    assert sorted(i.nhi_code for i in r.items) == ["A049322100", "AC49322100"]
    assert r.any_reimbursed is True  # AC49322100 is 8.60


@pytest.mark.asyncio
async def test_list_nhi_drug_items_unlisted_licence_is_a_fact_not_an_error(nhi_settings):
    r = await list_nhi_drug_items("衛署藥輸字第999999號", settings=nhi_settings)
    assert r.nhi_listed is False
    assert r.any_reimbursed is False
    assert r.items == []
    assert r.error is None


@pytest.mark.asyncio
async def test_list_nhi_drug_items_all_delisted_sets_any_reimbursed_false(nhi_settings):
    r = await list_nhi_drug_items("衛署藥製字第051728號", settings=nhi_settings)
    assert r.nhi_listed is True
    assert r.any_reimbursed is False


@pytest.mark.asyncio
async def test_list_nhi_drug_items_respects_limit(nhi_settings):
    r = await list_nhi_drug_items("衛署藥製字第049322號", limit=1, settings=nhi_settings)
    assert len(r.items) == 1
    assert r.total == 2  # noqa: PLR2004
    assert r.truncated is True


@pytest.mark.asyncio
async def test_nhi_lookups_normalize_and_reject_malformed_inputs(nhi_settings):
    """Format differences normalize or return error+null, NEVER false as a clinical fact (#174)."""
    # Lower-case NHI code normalizes to upper-case and hits.
    r_lower = await get_nhi_drug_item("ac49322100", settings=nhi_settings)
    assert r_lower.error is None
    assert r_lower.item_on_file is True

    # Malformed NHI codes return INVALID_NHI_CODE with item_on_file=None (not False).
    for bad_code in ("", "049322", "AC4932", "衛署藥製字第049322號"):
        r_bad = await get_nhi_drug_item(bad_code, settings=nhi_settings)
        assert r_bad.error is not None
        assert r_bad.error.code == "INVALID_NHI_CODE"
        assert r_bad.item_on_file is None

    # Unpadded Chinese license string normalizes via zero-padding and finds items.
    r_unpadded = await list_nhi_drug_items("衛署藥製字第49322號", settings=nhi_settings)
    assert r_unpadded.error is None
    assert r_unpadded.nhi_listed is True
    assert r_unpadded.total == 2  # noqa: PLR2004

    # Malformed license strings return INVALID_LICENSE with null flags (not False).
    for bad_lic in ("", "049322", "AC49322100"):
        r_bad_lic = await list_nhi_drug_items(bad_lic, settings=nhi_settings)
        assert r_bad_lic.error is not None
        assert r_bad_lic.error.code == "INVALID_LICENSE"
        assert r_bad_lic.nhi_listed is None
        assert r_bad_lic.any_reimbursed is None


@pytest.mark.asyncio
async def test_check_insert_updates_all_days_failed_sets_top_level_error(seeded_settings):
    """When every day fails, error MUST be set so total=0 is never read as no updates (#175)."""
    async with respx.mock(base_url="https://mcp.fda.gov.tw") as router:
        router.get("/Serv/Query.asmx/GetDrugDoc").mock(return_value=httpx.Response(404))
        resp = await check_insert_updates(
            since_date="2025-10-28", today="2025-10-29", settings=seeded_settings
        )
    assert resp.error is not None
    assert resp.error.code == "INSERT_FETCH_FAILED"
    assert resp.days_checked == 0
    assert resp.days_failed == 2  # noqa: PLR2004
    assert len(resp.batch_errors) == 2  # noqa: PLR2004


@pytest.mark.asyncio
async def test_search_and_nhi_clamp_negative_limits(seeded_settings, nhi_settings):
    """Negative limits must never slice from the end; clamp to at least 1."""
    r_search = await search_drugs(query="錠", limit=-1, settings=seeded_settings)
    assert r_search.error is None
    assert r_search.returned == 1

    r_nhi = await list_nhi_drug_items("衛署藥製字第049322號", limit=-1, settings=nhi_settings)
    assert r_nhi.error is None
    assert len(r_nhi.items) == 1
