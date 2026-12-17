import pytest

from _res_helpers import MIN_AVAILABLE, MiB, available_bytes


@pytest.fixture
def ram_floor():
    """Skip limit tests when the machine has < 2 GiB available (shared dev laptop)."""
    avail = available_bytes()
    if avail and avail < MIN_AVAILABLE:
        pytest.skip("available RAM %.0f MiB < 2048 MiB safety floor" % (avail / MiB))
    return avail
