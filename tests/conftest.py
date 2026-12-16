import pytest

from lore.config import Config
from lore.core.service import Service


@pytest.fixture
def service(tmp_path):
    return Service(Config(tmp_path / "data", tmp_path / "state"))
