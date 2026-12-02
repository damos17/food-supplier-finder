# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the deployment settings.

@devops found the site came up without styles: uvicorn did not trust
X-Forwarded-Proto from the docker gateway, so url_for() built http:// links
and the browser cut them as mixed content on the https page.

The fix is FORWARDED_ALLOW_IPS pointing at the same pinned gateway as
TRUSTED_PROXIES. These tests pin it down so a fresh deploy does not lose
the styles again.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def _compose() -> dict:
    import yaml

    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def _env_example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


# --- the deployment carries the setting -------------------------------------
def test_the_compose_passes_the_forwarded_allow_ips():
    env = _compose()["services"]["api"]["environment"]
    assert "FORWARDED_ALLOW_IPS" in env, (
        "uvicorn would not trust X-Forwarded-Proto and the styles would not load"
    )


def test_the_compose_defaults_to_the_pinned_gateway():
    env = _compose()["services"]["api"]["environment"]
    assert env["FORWARDED_ALLOW_IPS"] == "${FORWARDED_ALLOW_IPS:-10.99.0.1}"


def test_the_env_example_carries_the_setting():
    values = _env_example()
    assert values.get("FORWARDED_ALLOW_IPS") == "10.99.0.1"


def test_both_settings_point_at_the_same_address():
    """One proxy address: the gateway the container actually sees."""
    values = _env_example()
    assert values["FORWARDED_ALLOW_IPS"] == values["TRUSTED_PROXIES"]


def test_the_env_example_has_no_secrets():
    """The example is committed, so no value may look like a secret."""
    forbidden = re.compile(r"^[A-Za-z0-9_\-]{16,}$")
    for key, value in _env_example().items():
        if key.endswith(("_KEY", "_TOKEN", "_SECRET")):
            assert value == "", f"{key} must be empty in the example"
        assert not forbidden.match(value), f"{key} looks like a secret: {value}"


# --- the setting does what it is there for ---------------------------------
def test_uvicorn_reads_the_setting_from_the_environment():
    """uvicorn defaults to 127.0.0.1, which is not the peer in the container."""
    config_source = (
        ROOT / ".venv/Lib/site-packages/uvicorn/config.py"
    )
    if not config_source.exists():
        pytest.skip("uvicorn is not installed in this environment")
    text = config_source.read_text(encoding="utf-8", errors="ignore")
    assert 'os.environ.get("FORWARDED_ALLOW_IPS"' in text
