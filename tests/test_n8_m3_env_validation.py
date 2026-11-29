"""N8/M3 regression — get_environment() must reject unknown APP_ENV values."""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from broast_pos.config.config import _VALID_ENVIRONMENTS, get_environment, is_production


class TestGetEnvironmentValidation:
    """get_environment() must only return known, valid environment names."""

    def test_default_is_dev(self):
        """No APP_ENV set → 'dev'."""
        env = {k: v for k, v in os.environ.items() if k not in ("APP_ENV", "ENVIRONMENT")}
        with patch.dict(os.environ, env, clear=True):
            assert get_environment() == "dev"

    def test_prod_accepted(self):
        """APP_ENV=prod is valid."""
        with patch.dict(os.environ, {"APP_ENV": "prod"}):
            assert get_environment() == "prod"

    def test_test_accepted(self):
        """APP_ENV=test is valid."""
        with patch.dict(os.environ, {"APP_ENV": "test"}):
            assert get_environment() == "test"

    def test_dev_accepted(self):
        """APP_ENV=dev is valid."""
        with patch.dict(os.environ, {"APP_ENV": "dev"}):
            assert get_environment() == "dev"

    def test_production_typo_rejected(self):
        """APP_ENV=production is a common typo — must raise ValueError."""
        with patch.dict(os.environ, {"APP_ENV": "production"}):
            with pytest.raises(ValueError, match="APP_ENV"):
                get_environment()

    def test_staging_rejected(self):
        """APP_ENV=staging is not a valid environment."""
        with patch.dict(os.environ, {"APP_ENV": "staging"}):
            with pytest.raises(ValueError, match="APP_ENV"):
                get_environment()

    def test_typo_rejected(self):
        """APP_ENV=prodction (typo) must raise ValueError, not silently become dev."""
        with patch.dict(os.environ, {"APP_ENV": "prodction"}):
            with pytest.raises(ValueError, match="APP_ENV"):
                get_environment()

    def test_uppercase_prod_accepted(self):
        """APP_ENV=PROD (uppercase) normalises to 'prod'."""
        with patch.dict(os.environ, {"APP_ENV": "PROD"}):
            assert get_environment() == "prod"

    def test_valid_environments_set(self):
        """The valid environments set must contain exactly dev, prod, test."""
        assert _VALID_ENVIRONMENTS == {"dev", "prod", "test"}


class TestIsProductionAfterValidation:
    """is_production() must return True only for 'prod'."""

    def test_prod_is_production(self):
        with patch.dict(os.environ, {"APP_ENV": "prod"}):
            assert is_production() is True

    def test_dev_not_production(self):
        with patch.dict(os.environ, {"APP_ENV": "dev"}):
            assert is_production() is False

    def test_production_typo_raises_before_is_production_check(self):
        """A typo raises ValueError before is_production() can return False."""
        with patch.dict(os.environ, {"APP_ENV": "production"}):
            with pytest.raises(ValueError, match="APP_ENV"):
                is_production()
