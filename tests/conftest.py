import pytest


@pytest.fixture(autouse=True)
def _enable_custom(enable_custom_integrations):
    """Load custom_components from this repository."""
