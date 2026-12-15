# path: src/taiwan_fda_mcp/sources/insert/client.py
# brief: Async GetDrugDoc client (mcp.fda.gov.tw) with simple rate limit.

import asyncio
import logging

import httpx

from taiwan_fda_mcp.exceptions import InsertFetchError, RCode
from taiwan_fda_mcp.models import DrugInsert
from taiwan_fda_mcp.sources.insert.parser import parse_get_drug_doc
from taiwan_fda_mcp.sources.insert.throttle import InsertEgressThrottle, get_insert_throttle

_logger = logging.getLogger(__name__)

_PATH = "/Serv/Query.asmx/GetDrugDoc"

# HTTP 5xx range — treated as transient/server-side and retried.
_HTTP_5XX_MIN = 500
_HTTP_6XX_MIN = 600

# Separate connect timeout. Reads use the caller's `timeout`.
_CONNECT_TIMEOUT_SECONDS = 10.0

# Hard ceiling on one GetDrugDoc response body to bound memory use.
# A heavy weekday change-feed response is 20-70 MB; 150 MiB gives >2x headroom.
_DEFAULT_MAX_RESPONSE_BYTES = 150 * 1024 * 1024

# mcp.fda.gov.tw blocks the default python-httpx UA with 403. Use a generic browser UA.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


async def _read_bounded_body(
    response: httpx.Response,
    *,
    max_bytes: int | None,
    params: dict[str, str],
) -> bytes:
    """Read a streamed response body while enforcing an optional byte cap."""
    if max_bytes is None:
        return await response.aread()

    header_len = response.headers.get("content-length")
    if header_len is not None:
        try:
            declared = int(header_len)
        except ValueError:
            declared = -1
        if declared > max_bytes:
            raise InsertFetchError(
                RCode.INSERT_FETCH_FAILED,
                f"GetDrugDoc response exceeds {max_bytes} byte limit ({declared} bytes declared)",
                detail={"params": params, "declared_bytes": declared, "max_bytes": max_bytes},
            )

    buf = bytearray()
    async for chunk in response.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise InsertFetchError(
                RCode.INSERT_FETCH_FAILED,
                f"GetDrugDoc response exceeded {max_bytes} byte limit while streaming",
                detail={"params": params, "received_bytes": len(buf), "max_bytes": max_bytes},
            )
    return bytes(buf)


async def _fetch_once(
    client: httpx.AsyncClient,
    url: str,
    params: dict[str, str],
    *,
    attempt: int,
    max_retries: int,
    max_bytes: int | None,
) -> tuple[bytes | None, int | None]:
    """Send one GetDrugDoc GET. Returns (body, None) on 2xx or (None, status) on retryable 5xx."""
    try:
        async with client.stream("GET", url, params=params) as response:
            if _HTTP_5XX_MIN <= response.status_code < _HTTP_6XX_MIN and attempt < max_retries:
                return None, response.status_code
            response.raise_for_status()
            return await _read_bounded_body(response, max_bytes=max_bytes, params=params), None
    except httpx.HTTPStatusError as exc:
        raise InsertFetchError(
            RCode.INSERT_FETCH_FAILED,
            f"GetDrugDoc HTTP {exc.response.status_code} after {attempt + 1} attempts",
            detail={"params": params, "attempts": attempt + 1},
        ) from exc


async def fetch_drug_insert_bytes(
    *,
    base_url: str,
    license_code: str | None = None,
    s_code: str | None = None,
    startdate: str | None = None,
    enddate: str | None = None,
    rate_limit_interval: float = 0.5,
    timeout: float = 120.0,  # noqa: ASYNC109 — wide date ranges return 20MB+ XML in 30-60s
    max_retries: int = 2,
    retry_backoff: float = 0.5,
    throttle: InsertEgressThrottle | None = None,
    deadline: float | None = None,
    max_bytes: int | None = _DEFAULT_MAX_RESPONSE_BYTES,
) -> bytes:
    """Fetch the raw GetDrugDoc XML bytes from mcp.fda.gov.tw (no parsing).

    At least one of license_code / s_code / startdate / enddate must be supplied.
    Date range is capped by the API at 10 days — caller is responsible for batching.

    Retries transient failures (5xx responses + transport/timeout errors) with
    exponential backoff: `retry_backoff * 2**attempt` seconds. 4xx responses
    and parse errors are NOT retried — they are deterministic per (params, body).

    `timeout` limits each read, not the whole call. `deadline` limits the whole
    call, retries included (#172).

    Args:
        base_url: e.g. 'https://mcp.fda.gov.tw'
        license_code: 8-digit code from license_str_to_code.
        s_code: 健保代碼 (rarely used in MVP).
        startdate / enddate: 'YYYY/MM/DD' bounds (inclusive, ≤ 10 days apart).
        rate_limit_interval: seconds to sleep AFTER the (final) request.
        timeout: per-read timeout, not a total limit.
        max_retries: number of retry attempts on transient failure (default 2,
            i.e. up to 3 total HTTP calls).
        retry_backoff: base sleep seconds between retries; doubles each attempt.
        throttle: process-wide egress gate; defaults to the shared singleton.
            Each HTTP attempt awaits `throttle.acquire()` before sending.
        deadline: total seconds for the whole call. None means no total limit.
        max_bytes: maximum response size in bytes; None disables the cap.

    Raises:
        InsertFetchError: HTTP failure (after retries exhausted), the deadline
            passed, response exceeded `max_bytes`, or missing required params.
    """
    if not any([license_code, s_code, startdate, enddate]):
        raise InsertFetchError(
            RCode.INSERT_FETCH_FAILED,
            "GetDrugDoc requires at least one of license_code, s_code, startdate, enddate",
        )

    params: dict[str, str] = {
        "license": license_code or "",
        "s_code": s_code or "",
        "startdate": startdate or "",
        "enddate": enddate or "",
    }

    url = f"{base_url.rstrip('/')}{_PATH}"
    _logger.info("insert.fetch.start", extra={"params": params})

    throttle = throttle or get_insert_throttle()

    body: bytes | None = None
    last_exc: Exception | None = None
    attempts = 0
    budget = asyncio.timeout(deadline)
    try:
        async with (
            budget,
            httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=min(timeout, _CONNECT_TIMEOUT_SECONDS)),
                headers={"User-Agent": _USER_AGENT},
            ) as client,
        ):
            for attempt in range(max_retries + 1):
                await throttle.acquire()
                attempts = attempt + 1
                try:
                    body, retry_status = await _fetch_once(
                        client,
                        url,
                        params,
                        attempt=attempt,
                        max_retries=max_retries,
                        max_bytes=max_bytes,
                    )
                except httpx.RequestError as exc:
                    last_exc = exc
                    if attempt >= max_retries:
                        raise InsertFetchError(
                            RCode.INSERT_FETCH_FAILED,
                            f"GetDrugDoc transport failure after {attempt + 1} attempts: {exc}",
                            detail={"params": params, "attempts": attempt + 1},
                        ) from exc
                    sleep_for = retry_backoff * (2**attempt)
                    _logger.warning(
                        "insert.fetch.retry",
                        extra={
                            "attempt": attempt + 1,
                            "reason": "transport_error",
                            "error": str(exc),
                            "sleep_for": sleep_for,
                        },
                    )
                    await asyncio.sleep(sleep_for)
                    continue

                if retry_status is not None:
                    sleep_for = retry_backoff * (2**attempt)
                    _logger.warning(
                        "insert.fetch.retry",
                        extra={
                            "attempt": attempt + 1,
                            "reason": "http_5xx",
                            "status_code": retry_status,
                            "sleep_for": sleep_for,
                        },
                    )
                    await asyncio.sleep(sleep_for)
                    continue
                break
    except TimeoutError as exc:
        if not budget.expired():
            raise  # not ours: only our own deadline is converted here
        _logger.warning(
            "insert.fetch.deadline_exceeded",
            extra={"params": params, "deadline": deadline, "attempts": attempts},
        )
        raise InsertFetchError(
            RCode.INSERT_FETCH_FAILED,
            f"GetDrugDoc did not finish within the {deadline} s deadline "
            f"({attempts} of {max_retries + 1} attempts sent). TFDA is slow or not "
            "answering. Try again later.",
            detail={"params": params, "attempts": attempts, "deadline": deadline},
        ) from exc
    finally:
        if rate_limit_interval > 0:
            await asyncio.sleep(rate_limit_interval)

    if body is None:
        # Defensive: loop exited without setting body and without raising.
        # Should be unreachable, but surface clearly if it ever happens.
        raise InsertFetchError(
            RCode.INSERT_FETCH_FAILED,
            "GetDrugDoc retries exhausted without response",
            detail={"params": params, "last_error": str(last_exc)},
        )

    return body


async def fetch_drug_insert(
    *,
    base_url: str,
    license_code: str | None = None,
    s_code: str | None = None,
    startdate: str | None = None,
    enddate: str | None = None,
    rate_limit_interval: float = 0.5,
    timeout: float = 120.0,  # noqa: ASYNC109 — see fetch_drug_insert_bytes
    max_retries: int = 2,
    retry_backoff: float = 0.5,
    throttle: InsertEgressThrottle | None = None,
    deadline: float | None = None,
) -> list[DrugInsert]:
    """Fetch and parse inserts from GetDrugDoc.

    Thin wrapper over `fetch_drug_insert_bytes` for callers that want parsed
    models directly (e.g. `check_insert_updates`). `get_package_insert` does NOT
    use this — it fetches bytes through the ADR-0011 cache and parses on hit.

    Raises:
        InsertFetchError: HTTP failure (after retries) or missing required params.
        InsertParseError: XML parse failure / API <Error> response.
    """
    body = await fetch_drug_insert_bytes(
        base_url=base_url,
        license_code=license_code,
        s_code=s_code,
        startdate=startdate,
        enddate=enddate,
        rate_limit_interval=rate_limit_interval,
        timeout=timeout,
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        throttle=throttle,
        deadline=deadline,
    )
    return parse_get_drug_doc(body)
