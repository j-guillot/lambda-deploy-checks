from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def project() -> Path:
    return FIXTURES / "project"


@pytest.fixture
def plans() -> Path:
    return FIXTURES / "plans"
