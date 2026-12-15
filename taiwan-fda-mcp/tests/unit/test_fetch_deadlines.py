# path: tests/unit/test_fetch_deadlines.py
# brief: Verify insert, Dataset 37, and NHI-probe fetches stop at their total deadline.

"""A request that never answers must fail at the deadline (#172).

The mocks set `assert_all_called=False`: respx does not count a call whose
side effect was cancelled.
"""

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
import respx

import taiwan_fda_mcp.tools as _tools_mod
from taiwan_fda_mcp.config import Settings
from taiwan_fda_mcp.exceptions import DatasetFetchError, InsertFetchError, RCode
from taiwan_fda_mcp.sources.insert.client import fetch_drug_insert_bytes
from taiwan_fda_mcp.sources.nhi.client import NHI_METADATA_PATH, probe_metadata
from taiwan_fda_mcp.sources.opendata.client import fetch_dataset37
from taiwan_fda_mcp.sources.opendata.dataset37 import parse_rows, write_to_cache
from taiwan_fda_mcp.tools import check_insert_updates, get_package_insert

FDA_INSERT = "https://mcp.fda.gov.tw"
FDA_OPENDATA = "https://data.fda.gov.tw"
NHI = "https://info.nhi.gov.tw"
INSERT_PATH = "/Serv/Query.asmx/GetDrugDoc"

# How late a call may end after its deadline.
SLACK = 0.15
# The deadline under test is SHORT. The others stay LARGE, so a call wired to
# the wrong setting hangs and fails.
SHORT = 0.05
LARGE = 30.0


def _assert_ended_at(start: float, deadline: float) -> None:
    """The call ended because of `deadline`: not sooner, and not much later."""
    elapsed = time.monotonic() - start
    assert elapsed >= deadline * 0.9, f"ended at {elapsed:.3f}s, before the {deadline}s deadline"
    assert elapsed < deadline + SLACK, f"ended at {elapsed:.3f}s, past the {deadline}s deadline"


async def _hang(request: httpx.Request) -> httpx.Response:
    """A request that never answers within the test's lifetime."""
    await asyncio.sleep(30)
    return httpx.Response(200)


@pytest.fixture(autouse=True)
def _reset_tools_state():
    """Clear tools.py module-level Dataset 37 state between tests."""
    _tools_mod._LICENSES_CACHE = None
    _tools_mod._LICENSES_LOADED_AT = None
    _tools_mod._LAST_REFRESH_FAILED_AT = None
    _tools_mod._REFRESH_TASK = None
    _tools_mod._REFRESH_LOCK = None


@pytest.fixture
def seeded_settings(tmp_path: Path, fixtures_dir: Path) -> Settings:
    """Settings with a seeded Dataset 37 cache and every deadline set to LARGE."""
    raw = json.loads((fixtures_dir / "dataset37_sample.json").read_text(encoding="utf-8"))
    cache_dir = tmp_path / "ds37"
    write_to_cache(parse_rows(raw), cache_dir)
    return Settings(  # type: ignore[call-arg]
        DATASET37_CACHE_DIR=cache_dir,
        DATASET37_TTL_HOURS=24,
        DATASET37_REFRESH_TIMEOUT_SECONDS=LARGE,
        DATASET37_FETCH_DEADLINE_SECONDS=LARGE,
        FDA_RATE_LIMIT_INTERVAL_SECONDS=0.0,
        INSERT_THROTTLE_MIN_INTERVAL_SECONDS=0.0,
        INSERT_FETCH_DEADLINE_SECONDS=LARGE,
        INSERT_UPDATES_REQUEST_DEADLINE_SECONDS=LARGE,
    )


def _with(settings: Settings, name: str) -> Settings:
    """Copy `settings` with only the deadline `name` shortened to SHORT."""
    return settings.model_copy(update={name: SHORT})


# --- source clients ---------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_fetch_stops_at_deadline():
    async with respx.mock(base_url=FDA_INSERT, assert_all_called=False) as router:
        router.get(INSERT_PATH).mock(side_effect=_hang)
        start = time.monotonic()
        with pytest.raises(InsertFetchError, match=r"deadline \(1 of 3 attempts") as exc:
            await fetch_drug_insert_bytes(
                base_url=FDA_INSERT, license_code="02021571", rate_limit_interval=0.0, deadline=SHORT
            )
    assert exc.value.code is RCode.INSERT_FETCH_FAILED
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_insert_retries_share_one_deadline():
    """Attempt 1 uses most of the budget, then the retry hangs. The call ends at the deadline."""
    deadline, first_attempt = 0.3, 0.25
    calls = 0

    async def _slow_fail_then_hang(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(first_attempt)
            raise httpx.ConnectError("refused", request=request)
        return await _hang(request)

    async with respx.mock(base_url=FDA_INSERT, assert_all_called=False) as router:
        router.get(INSERT_PATH).mock(side_effect=_slow_fail_then_hang)
        start = time.monotonic()
        with pytest.raises(InsertFetchError, match="deadline"):
            await fetch_drug_insert_bytes(
                base_url=FDA_INSERT,
                license_code="02021571",
                rate_limit_interval=0.0,
                retry_backoff=0.0,
                deadline=deadline,
            )
    assert calls == 2  # it did retry  # noqa: PLR2004
    _assert_ended_at(start, deadline)


@pytest.mark.asyncio
async def test_dataset37_fetch_stops_at_deadline():
    async with respx.mock(base_url=FDA_OPENDATA, assert_all_called=False) as router:
        router.get("/data/opendata/export/37/json").mock(side_effect=_hang)
        start = time.monotonic()
        with pytest.raises(DatasetFetchError, match="deadline") as exc:
            await fetch_dataset37(FDA_OPENDATA, deadline=SHORT)
    assert exc.value.code is RCode.DATASET_FETCH_FAILED
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_nhi_probe_is_bounded_by_its_timeout_and_retries():
    """The probe's documented worst case is timeout x attempts + backoff. Make it true."""
    async with respx.mock(base_url=NHI, assert_all_called=False) as router:
        router.get(NHI_METADATA_PATH).mock(side_effect=_hang)
        start = time.monotonic()
        with pytest.raises(DatasetFetchError, match="deadline") as exc:
            await probe_metadata(NHI, timeout=0.15, max_retries=1, retry_backoff=0.1)
    # Not DATASET_EMPTY or a parse error: those point the operator at the wrong fix.
    assert exc.value.code is RCode.DATASET_FETCH_FAILED
    # 2 attempts x timeout + one backoff.
    _assert_ended_at(start, 0.15 * 2 + 0.1)


async def _raise_timeout(request: httpx.Request) -> httpx.Response:
    """A TimeoutError that is not ours, e.g. `socket.timeout`."""
    raise TimeoutError("not ours")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "path", "fetch"),
    [
        (
            FDA_INSERT,
            INSERT_PATH,
            lambda: fetch_drug_insert_bytes(
                base_url=FDA_INSERT,
                license_code="02021571",
                rate_limit_interval=0.0,
                deadline=LARGE,
            ),
        ),
        (
            FDA_OPENDATA,
            "/data/opendata/export/37/json",
            lambda: fetch_dataset37(FDA_OPENDATA, deadline=LARGE),
        ),
        (NHI, NHI_METADATA_PATH, lambda: probe_metadata(NHI, deadline=LARGE)),
    ],
    ids=["insert", "dataset37", "nhi_probe"],
)
async def test_other_timeout_is_not_reported_as_our_deadline(base, path, fetch):
    """Only our own deadline becomes a 'deadline' error. Other TimeoutErrors pass through."""
    async with respx.mock(base_url=base) as router:
        router.get(path).mock(side_effect=_raise_timeout)
        with pytest.raises(TimeoutError, match="not ours"):
            await fetch()


# --- tools wiring: the Settings knobs must reach the clients ----------------


@pytest.mark.asyncio
async def test_get_package_insert_returns_error_at_deadline(seeded_settings):
    async with respx.mock(base_url=FDA_INSERT, assert_all_called=False) as router:
        router.get(INSERT_PATH).mock(side_effect=_hang)
        start = time.monotonic()
        resp = await get_package_insert(
            "衛署藥輸字第021571號",
            settings=_with(seeded_settings, "INSERT_FETCH_DEADLINE_SECONDS"),
        )
    assert resp.error is not None
    assert resp.error.code == "INSERT_FETCH_FAILED"  # not INSERT_NOT_FOUND
    assert "deadline" in resp.error.message
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_check_insert_updates_reports_a_hung_request(seeded_settings):
    async with respx.mock(base_url=FDA_INSERT, assert_all_called=False) as router:
        router.get(INSERT_PATH).mock(side_effect=_hang)
        start = time.monotonic()
        resp = await check_insert_updates(
            "2026-11-02",
            today="2026-11-02",
            settings=_with(seeded_settings, "INSERT_UPDATES_REQUEST_DEADLINE_SECONDS"),
        )
    assert resp.batch_errors, "a hung request must surface in batch_errors"
    assert resp.batch_errors[0].code == "INSERT_FETCH_FAILED"
    assert "deadline" in resp.batch_errors[0].message
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_dataset37_blocking_refresh_honours_its_timeout(seeded_settings):
    """ADR-0012 promises a stalled refresh blocks at most DATASET37_REFRESH_TIMEOUT_SECONDS."""
    async with respx.mock(base_url=FDA_OPENDATA, assert_all_called=False) as router:
        router.get("/data/opendata/export/37/json").mock(side_effect=_hang)
        start = time.monotonic()
        refreshed = await _tools_mod._blocking_refresh(
            _with(seeded_settings, "DATASET37_REFRESH_TIMEOUT_SECONDS")
        )
    assert refreshed is False
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_dataset37_cold_start_uses_fetch_deadline_not_refresh_timeout(
    tmp_path: Path, seeded_settings
):
    """Cold start with no disk cache uses DATASET37_FETCH_DEADLINE_SECONDS (#191)."""
    cold_settings = seeded_settings.model_copy(
        update={
            "DATASET37_CACHE_DIR": tmp_path / "empty-ds37",
            "DATASET37_REFRESH_TIMEOUT_SECONDS": LARGE,
            "DATASET37_FETCH_DEADLINE_SECONDS": SHORT,
        }
    )
    async with respx.mock(base_url=FDA_OPENDATA, assert_all_called=False) as router:
        router.get("/data/opendata/export/37/json").mock(side_effect=_hang)
        start = time.monotonic()
        with pytest.raises(DatasetFetchError) as exc:
            await _tools_mod._load_or_refresh_licenses(cold_settings)
    assert exc.value.code is RCode.DATASET_FETCH_FAILED
    _assert_ended_at(start, SHORT)


@pytest.mark.asyncio
async def test_dataset37_background_retry_uses_fetch_deadline(seeded_settings):
    """Background retries use DATASET37_FETCH_DEADLINE_SECONDS so throttled downloads can finish."""
    _tools_mod._LICENSES_CACHE = []
    _tools_mod._LICENSES_LOADED_AT = 0.0
    bg_settings = seeded_settings.model_copy(
        update={
            "DATASET37_REFRESH_TIMEOUT_SECONDS": LARGE,
            "DATASET37_FETCH_DEADLINE_SECONDS": SHORT,
        }
    )
    async with respx.mock(base_url=FDA_OPENDATA, assert_all_called=False) as router:
        router.get("/data/opendata/export/37/json").mock(side_effect=_hang)
        start = time.monotonic()
        await _tools_mod._refresh_into_memo(bg_settings, retries=1, backoff=0.0)
    _assert_ended_at(start, SHORT)
