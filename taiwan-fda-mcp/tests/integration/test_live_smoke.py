# path: tests/integration/test_live_smoke.py
# brief: Live real-API smoke tests guarding the TFDA contract against silent drift.

"""Live smoke tests against the real Taiwan FDA APIs.

These hit `data.fda.gov.tw` (Dataset 37) and `mcp.fda.gov.tw` (GetDrugDoc)
for real, so they are marked `integration` + `smoke` and are EXCLUDED from
the default `pytest` run (`addopts = -m 'not integration'`). Run explicitly:

    uv run pytest -m smoke

Why these exist: FDA contract drift (a renamed field, a dropped section, a
changed license number) propagates into LLM citations within hours. A daily
CI run of these guards against that silently happening.

Each case below was live-verified on 2026-06-02; the exact license numbers
are pinned so a regression points at a specific, reproducible drug.
"""

from datetime import timedelta

import pytest

# NOTE: `taiwan_fda_mcp.tools` is imported lazily inside each test, NOT at module
# top level. Importing it at collection time warms Pydantic's schema cache in a
# different order and reorders an `anyOf` union in the get_package_insert input
# schema, breaking tests/unit/test_mcp_schemas.py. Keeping the import local to the
# tests (which only run under `-m smoke`/`integration`) avoids that collection-time
# side effect entirely.

# Live-verified reference licenses (2026-06-02).
NORVASC = "衛署藥輸字第021571號"  # 脈優錠５毫克 — Rx, amlodipine
HERCEPTIN_150 = "衛署菌疫輸字第000790號"  # 賀癌平凍晶注射劑150mg — Rx, has 加框警語
PANADOL_500 = "衛署藥輸字第023624號"  # 普拿疼膜衣錠500mg — 指示藥 OTC

pytestmark = [pytest.mark.integration, pytest.mark.smoke]


async def test_search_finds_norvasc_by_exact_name():
    """`search_drugs(name_zh="脈優錠")` resolves to the pinned Norvasc license.

    Use the exact name `脈優錠`, NOT substring `脈優`: the latter also matches
    脂脈優 (Caduet, an amlodipine+atorvastatin combo) and would be ambiguous.
    """
    from taiwan_fda_mcp.tools import search_drugs

    resp = await search_drugs(name_zh="脈優錠")
    assert resp.error is None
    license_nos = {row.license_no for row in resp.results}
    assert NORVASC in license_nos, f"脈優錠 missing; got {license_nos}"


async def test_norvasc_insert_has_contraindications_section_4():
    """Citation traceability: contraindications must map to insert section 4."""
    from taiwan_fda_mcp.tools import get_package_insert

    resp = await get_package_insert(NORVASC, response_format="key")
    assert resp.error is None
    assert resp.format == "rx"
    assert resp.fields.get("contraindications", "").strip(), "contraindications empty"
    assert resp.field_sections.get("contraindications") == "4"


async def test_herceptin_has_black_box_special_warning():
    """加框警語 regression guard — 賀癌平 must surface a non-empty special_warning.

    The <WARNING> element → special_warning mapping (ADR-0007) is the strongest
    clinical safety signal. If this drug ever returns empty here, the mapping
    has silently broken.
    """
    from taiwan_fda_mcp.tools import get_package_insert

    resp = await get_package_insert(HERCEPTIN_150, response_format="concise")
    assert resp.error is None
    special_warning = resp.fields.get("special_warning", "")
    assert "心肌病變" in special_warning, f"加框警語 missing: {special_warning!r}"
    # Non-empty warning means it is NOT in confirmed_absent.
    assert "special_warning" not in resp.confirmed_absent


async def test_panadol_designated_otc_routes_to_otc_format():
    """指示藥 OTC dispatch guard — 普拿疼 (DTYPE=指示藥品) must classify as OTC.

    This drug's license 字軌 is the Rx-import `衛署藥輸字`, yet it is a designated
    OTC. Format dispatch must key on <DTYPE>, never the license prefix.
    """
    from taiwan_fda_mcp.tools import get_package_insert

    resp = await get_package_insert(PANADOL_500)
    assert resp.error is None
    assert resp.format == "otc", f"指示藥 misclassified as {resp.format}"
    assert resp.fields.get("otc_warnings", "").strip(), "otc_warnings empty"


@pytest.mark.parametrize(
    "license_no",
    [NORVASC, HERCEPTIN_150, PANADOL_500],
)
async def test_every_insert_carries_attribution(license_no: str):
    """P1.2 guard — every insert response must carry the non-official wrapper disavowal."""
    from taiwan_fda_mcp.tools import get_package_insert

    resp = await get_package_insert(license_no, response_format="concise")
    assert resp.error is None
    assert resp.attribution is not None
    assert resp.attribution.wrapper.strip(), "attribution.wrapper empty"
    assert resp.attribution.data_official is True


async def test_check_insert_updates_returns_recent_activity():
    """The newest day with insert updates must be found and carry a per-date histogram.

    Runs AFTER the fast single-drug and attribution guards so a slow weekday
    change-feed download never hides contract regressions in the rest of the
    suite (#181). Asks one day at a time, walking back from today in Taipei
    time (TFDA's dates). A weekday is 20-70 MB, but an empty day costs about
    0.5 s, so this downloads one day's data, not a multi-day window. A 3-day
    window reached 115 MB and failed on CI (#168). 14 days covers a 9-day
    Lunar New Year break plus today, which is usually still empty when the
    02:00 cron runs.
    """
    from taiwan_fda_mcp.tools import check_insert_updates, taipei_today

    days_back = 14
    day = taipei_today()
    for _ in range(days_back):
        resp = await check_insert_updates(day.isoformat(), today=day.isoformat())
        assert resp.error is None
        assert resp.batch_errors == [], f"{day}: {resp.batch_errors}"
        if resp.total >= 1:
            assert resp.by_date, "by_date histogram empty"
            return
        day -= timedelta(days=1)
    pytest.fail(
        f"no insert updates in the {days_back} days up to {day + timedelta(days=days_back)}"
    )


@pytest.mark.nhi  # not run in CI: NHI resets most GitHub runners (#113). Run it from Taiwan.
async def test_smoke_nhi_probe_is_reachable():
    """The NHI metadata probe is the cheap half of the two-tier refresh.

    EVERY failure here is red on purpose, a transient outage included — this
    alert is meant to be seen and confirmed by hand, not silently skipped. What
    the failure tells you is WHICH fix it needs, via the `DatasetFetchError`
    RCode (see `sources/nhi/client.probe_metadata`):

    - `DATASET_FETCH_FAILED` — unreachable after 3 attempts. Upstream
      availability; confirm the host, then close if it was a blip.
    - `DATASET_HTTP_STATUS`  — a response with a non-2xx status. The endpoint
      moved: re-verify the URL and dataset ID.
    - `DATASET_EMPTY`        — 2xx carrying no dataset. Investigate whether the
      dataset ID was retired.
    - `DATASET_PARSE_FAILED` — a dataset, but a field moved. Upstream schema
      drift: the parsing logic has to follow it.
    - plain `AssertionError`  — reachable and parsed, but the row count is
      implausible. Investigate before trusting NHI answers.

    Import stays function-local to match this file's convention (see the
    module-level NOTE) and keep collection free of schema-cache side effects.
    """
    from taiwan_fda_mcp.sources.nhi.client import probe_metadata

    # Deliberately more patient than production, which caps at one retry
    # because it probes under the store lock. Nothing queues behind CI, so
    # spend the wall-clock here instead: 3 attempts, 2 s and 4 s apart. Worst
    # case ~66 s.
    meta = await probe_metadata(
        "https://info.nhi.gov.tw", timeout=20.0, max_retries=2, retry_backoff=2.0
    )
    assert meta.number_of_data > 100_000, (  # noqa: PLR2004
        f"NHI declared only {meta.number_of_data} rows — reachable and parsed, but the "
        "declared row count is implausible for this dataset"
    )
