import re

import poruchenie


def test_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", poruchenie.__version__)
