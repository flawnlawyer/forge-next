"""Fixtures for tests/integration (A7 QA)."""
import pytest

from qa_int_support import make_config, open_forge_or_skip


@pytest.fixture
def forge_fake(tmp_path):
    """Forge facade with scripted provider + fake sandbox on a private home dir."""
    f = open_forge_or_skip(make_config(tmp_path))
    try:
        yield f
    finally:
        f.close()
