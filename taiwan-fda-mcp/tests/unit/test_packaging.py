# path: tests/unit/test_packaging.py
# brief: Guard the packaging contract — console-script entry points so
#        `uvx`/`pip` installs keep launching the server, the reported
#        __version__ so it cannot drift from the distribution again, and the
#        Docker build-context allow-list so local files stay out of the image.

from importlib.metadata import entry_points, version
from pathlib import Path

import pytest

import taiwan_fda_mcp

DOCKERIGNORE = Path(__file__).resolve().parents[2] / ".dockerignore"
# The only paths the Docker build context may carry. The Dockerfile runs
# `COPY . .`, so anything else (certs/, .env, caches) would land in the image.
DOCKER_ALLOW_LIST = {"pyproject.toml", "uv.lock", "README.md", "src"}

DISTRIBUTION = "taiwan-fda-mcp"
SOURCE_TREE_FALLBACK = "0.0.0+unknown"

# `taiwan-fda-mcp` matches the package name so `uvx taiwan-fda-mcp` works
# (uvx resolves a bare command to the package of the same name); `-server`
# is the backward-compatible alias.
CONSOLE_SCRIPTS = ("taiwan-fda-mcp", "taiwan-fda-mcp-server")
EXPECTED_TARGET = "taiwan_fda_mcp.mcp_server:main"


@pytest.mark.parametrize("script", CONSOLE_SCRIPTS)
def test_console_script_is_declared(script):
    """Each documented console script is declared and points at main().

    `uvx taiwan-fda-mcp` and a client's MCP config rely on this contract.
    Renaming or dropping an entry point silently breaks every install.
    """
    scripts = {e.name: e.value for e in entry_points(group="console_scripts")}
    assert script in scripts
    assert scripts[script] == EXPECTED_TARGET


@pytest.mark.parametrize("script", CONSOLE_SCRIPTS)
def test_console_script_loads_to_callable(script):
    """Each entry point resolves to a callable (the stdio server boot)."""
    (ep,) = (e for e in entry_points(group="console_scripts") if e.name == script)
    assert callable(ep.load())


def test_version_is_read_from_distribution_metadata():
    """`__version__` reports the installed distribution version, not a fallback.

    Asserting `__version__ == version(DISTRIBUTION)` alone would be tautological,
    since that call *is* the implementation. The load-bearing assertion is the
    first one: in any properly installed environment — CI, the Docker image,
    a `uvx`/`pip` install — the source-tree fallback must NOT be what consumers
    see. That fails if the distribution is renamed in pyproject.toml without
    updating this package, or if packaging breaks such that no metadata is
    installed alongside the importable module.
    """
    assert taiwan_fda_mcp.__version__ != SOURCE_TREE_FALLBACK
    assert taiwan_fda_mcp.__version__ == version(DISTRIBUTION)


def test_dockerignore_is_allow_list():
    """The Docker build context is an allow-list, so local files cannot slip into the image.

    The Dockerfile runs `COPY . .`. A deny-list has to name every file to keep out,
    and misses new ones. Starting with `*` excludes every file unless named here.
    """
    patterns = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert patterns[0] == "*", "the first pattern must exclude everything"
    # Docker drops a trailing slash, so `!src` and `!src/` mean the same.
    allowed = {p[1:].rstrip("/") for p in patterns if p.startswith("!")}
    assert allowed == DOCKER_ALLOW_LIST
