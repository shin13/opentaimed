# path: src/taiwan_fda_mcp/sources/opendata/client.py
# brief: Async HTTP client for data.fda.gov.tw open-data exports.

import asyncio
import io
import json
import logging
import zipfile

import httpx

from taiwan_fda_mcp.exceptions import DatasetFetchError, RCode
from taiwan_fda_mcp.models import DrugAppearance, DrugLicense
from taiwan_fda_mcp.sources.opendata.dataset37 import parse_rows
from taiwan_fda_mcp.sources.opendata.dataset42 import parse_rows as _parse_rows_42

_logger = logging.getLogger(__name__)

_DATASET37_PATH = "/data/opendata/export/37/json"
_DATASET42_PATH = "/data/opendata/export/42/json"

# Separate connect timeout. Reads use the caller's `timeout`.
_CONNECT_TIMEOUT_SECONDS = 10.0


async def fetch_dataset37(
    base_url: str,
    timeout: float = 60.0,  # noqa: ASYNC109
    rate_limit_interval: float = 0.0,
    deadline: float | None = None,
) -> list[DrugLicense]:
    """Download, unzip, and parse the Dataset 37 export.

    Args:
        base_url: e.g. 'https://data.fda.gov.tw'
        timeout: per-read timeout in seconds, not a total limit.
        rate_limit_interval: seconds to sleep AFTER the request — a good-citizen
            throttle so background refreshes never hammer the government endpoint.
            0 disables it (the default, for tests).
        deadline: total seconds for the download. None means no total limit.

    Returns:
        List of DrugLicense.

    Raises:
        DatasetFetchError: HTTP failure, malformed zip, or parse failure.
    """
    url = f"{base_url.rstrip('/')}{_DATASET37_PATH}"
    _logger.info("dataset37.fetch.start", extra={"url": url})

    budget = asyncio.timeout(deadline)
    try:
        async with (
            budget,
            httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=min(timeout, _CONNECT_TIMEOUT_SECONDS)),
                follow_redirects=True,
            ) as client,
        ):
            response = await client.get(url)
            response.raise_for_status()
            zip_bytes = response.content
    except httpx.HTTPError as exc:
        raise DatasetFetchError(
            RCode.DATASET_FETCH_FAILED,
            f"Failed to download Dataset 37: {exc}",
        ) from exc
    except TimeoutError as exc:
        if not budget.expired():
            raise  # not ours: only our own deadline is converted here
        raise DatasetFetchError(
            RCode.DATASET_FETCH_FAILED,
            f"Dataset 37 download did not finish within the {deadline} s deadline",
        ) from exc
    finally:
        if rate_limit_interval > 0:
            await asyncio.sleep(rate_limit_interval)

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            json_member = next(
                (n for n in zf.namelist() if n.endswith(".json")),
                None,
            )
            if json_member is None:
                raise DatasetFetchError(
                    RCode.DATASET_PARSE_FAILED,
                    "Dataset 37 ZIP contains no .json member",
                )
            raw_json = zf.read(json_member)
    except zipfile.BadZipFile as exc:
        raise DatasetFetchError(
            RCode.DATASET_PARSE_FAILED,
            "Dataset 37 download is not a valid ZIP",
        ) from exc

    try:
        raw_rows = json.loads(raw_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DatasetFetchError(
            RCode.DATASET_PARSE_FAILED,
            "Dataset 37 JSON could not be decoded",
        ) from exc

    rows = parse_rows(raw_rows)
    _logger.info("dataset37.fetch.done", extra={"count": len(rows)})
    return rows


async def fetch_dataset42(
    base_url: str,
    timeout: float = 60.0,  # noqa: ASYNC109
    rate_limit_interval: float = 0.0,
) -> list[DrugAppearance]:
    """Download, unzip, and parse the Dataset 42 (藥品外觀) export.

    Args:
        base_url: e.g. 'https://data.fda.gov.tw'
        timeout: per-read timeout in seconds, not a total limit.
        rate_limit_interval: seconds to sleep AFTER the request (good-citizen
            throttle). 0 disables it (the default, for tests).

    Returns:
        List of DrugAppearance.

    Raises:
        DatasetFetchError: HTTP failure, malformed zip, or parse failure.
    """
    url = f"{base_url.rstrip('/')}{_DATASET42_PATH}"
    _logger.info("dataset42.fetch.start", extra={"url": url})

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            zip_bytes = response.content
    except httpx.HTTPError as exc:
        raise DatasetFetchError(
            RCode.DATASET_FETCH_FAILED,
            f"Failed to download Dataset 42: {exc}",
        ) from exc
    finally:
        if rate_limit_interval > 0:
            await asyncio.sleep(rate_limit_interval)

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            json_member = next((n for n in zf.namelist() if n.endswith(".json")), None)
            if json_member is None:
                raise DatasetFetchError(
                    RCode.DATASET_PARSE_FAILED,
                    "Dataset 42 ZIP contains no .json member",
                )
            raw_json = zf.read(json_member)
    except zipfile.BadZipFile as exc:
        raise DatasetFetchError(
            RCode.DATASET_PARSE_FAILED,
            "Dataset 42 download is not a valid ZIP",
        ) from exc

    try:
        raw_rows = json.loads(raw_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DatasetFetchError(
            RCode.DATASET_PARSE_FAILED,
            "Dataset 42 JSON could not be decoded",
        ) from exc

    rows = _parse_rows_42(raw_rows)
    _logger.info("dataset42.fetch.done", extra={"count": len(rows)})
    return rows
