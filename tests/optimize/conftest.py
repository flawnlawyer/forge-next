import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from forge.contracts.types import GenerativeTask  # noqa: E402
from optimize_fakes import ListSink  # noqa: E402


@pytest.fixture
def task() -> GenerativeTask:
    return GenerativeTask(id="t1", prompt="Draw a red circle on the canvas.")


@pytest.fixture
def sink() -> ListSink:
    return ListSink()
