# path: tests/integration/conftest.py
# brief: Keep the opt-in insert cache across integration/smoke tests when enabled.

import pytest


@pytest.fixture(autouse=True)
def _reset_insert_cache():
    """Override root conftest's per-test cache wipe for live integration suites.

    Unit tests need a clean insert cache before each test. Live smoke runs set
    `INSERT_CACHE_ENABLED=true` so attribution guards reuse the inserts already
    fetched by the content guards instead of hitting mcp.fda.gov.tw twice (#181).
    """
