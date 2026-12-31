"""Use the service fixtures from the same checkout as the imported runtime."""
from pathlib import Path
import sys

import opa_service
import pytest

service_tests = Path(opa_service.__file__).resolve().parents[2] / "tests"
if not (service_tests / "fixtures/network.py").is_file():
    raise pytest.UsageError("Gateway integration tests require an OPA Service checkout with tests/fixtures/network.py")
sys.path.insert(0, str(service_tests))
