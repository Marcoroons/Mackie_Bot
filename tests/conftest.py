import pytest

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def no_factor_download(monkeypatch):
    """Tests never reach Kenneth French's server: the factor check is off unless a test loads factors itself."""
    from mackie.research import factors

    def offline(name):
        raise RuntimeError("no factor download in tests")

    monkeypatch.setattr(factors, "_fetch", offline)
    factors.use(None)
    yield
    factors.use(None)
