import builtins
from typing import Any
from unittest.mock import Mock

import pytest
from pytest_mock import MockerFixture

from zendriver.core.browser import Browser


@pytest.fixture
def mock_print(mocker: MockerFixture) -> Mock:
    real_print = builtins.print
    mock = Mock()

    def print_to_mock(*args: Any, **kwargs: Any) -> None:
        if "file" in kwargs:
            real_print(*args, **kwargs)
        else:
            mock(*args, **kwargs)

    mocker.patch("builtins.print", new=print_to_mock)
    return mock


@pytest.fixture
def mock_start(mocker: MockerFixture, browser: Browser) -> Mock:
    return mocker.patch("zendriver.start", return_value=browser)
