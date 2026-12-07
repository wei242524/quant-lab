"""Allowlist codecheck for screening strategies (no network)."""

from __future__ import annotations

from pathlib import Path

from lab.screening.codecheck import check_strategy_source

_VALID = '''\
from __future__ import annotations

import math
import numpy as np
import pandas as pd


class SignalEngine:
    def generate(self, data_map: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
        out = {}
        for code, frame in data_map.items():
            ma = frame["close"].rolling(20).mean()
            signal = (frame["close"] > ma).astype(float)
            out[code] = signal.fillna(0.0)
        return out
'''


def test_allows_normal_numpy_pandas_strategy() -> None:
    assert check_strategy_source(_VALID) == []


def test_allows_numpy_typing_submodule() -> None:
    src = '''\
import numpy as np
import numpy.typing as npt
import pandas as pd

class SignalEngine:
    def generate(self, data_map):
        return {c: pd.Series(0.0, index=f.index) for c, f in data_map.items()}
'''
    assert check_strategy_source(src) == []


def test_rejects_disallowed_imports() -> None:
    cases = [
        "import requests\n",
        "import os\n",
        "from urllib import request\n",
        "import pandas.io\n",
        "from pandas.io import parsers\n",
    ]
    for prefix in cases:
        src = prefix + _VALID
        violations = check_strategy_source(src)
        assert violations, prefix
        assert any("import" in v for v in violations), (prefix, violations)


def test_rejects_read_to_attrs_and_url_string() -> None:
    assert any(
        "read_" in v for v in check_strategy_source(_VALID + '\nx = pd.read_csv("x")\n')
    )
    assert any(
        "to_" in v
        for v in check_strategy_source(
            _VALID + '\ndf = pd.DataFrame()\ndf.to_csv("x")\n'
        )
    )
    assert any(
        "://" in v for v in check_strategy_source(_VALID + 'URL = "https://x"\n')
    )


def test_rejects_forbidden_calls() -> None:
    for call in ("open", "eval", "__import__", "getattr"):
        src = _VALID + f"\nx = {call}('y')\n"
        violations = check_strategy_source(src)
        assert any(call in v for v in violations), (call, violations)


def test_rejects_syntax_error_and_missing_engine() -> None:
    assert any("syntax error" in v for v in check_strategy_source("def (\n"))
    assert any(
        "SignalEngine" in v
        for v in check_strategy_source("import pandas as pd\n")
    )
    assert any(
        "SignalEngine" in v
        for v in check_strategy_source(
            "class SignalEngine:\n    def other(self):\n        return 1\n"
        )
    )


def test_rejects_dunder_introspection() -> None:
    subclass_escape = _VALID + "\nx = ().__class__.__base__.__subclasses__()\n"
    violations = check_strategy_source(subclass_escape)
    assert any("dunder" in v for v in violations), violations

    builtins_escape = _VALID + "\nx = __builtins__\n"
    violations = check_strategy_source(builtins_escape)
    assert any("__builtins__" in v for v in violations), violations


def test_rejects_numpy_file_url_io_attrs() -> None:
    for snippet in (
        'x = np.loadtxt("x")\n',
        'x = np.genfromtxt("x")\n',
        "x = np.lib\n",
    ):
        violations = check_strategy_source(_VALID + "\n" + snippet)
        assert violations, snippet


def test_allows_safe_to_helpers_and_init() -> None:
    src = '''\
import numpy as np
import pandas as pd


class SignalEngine:
    def __init__(self, window: int = 20) -> None:
        self.window = int(window)

    def generate(self, data_map):
        out = {}
        for code, frame in data_map.items():
            close = frame["close"]
            arr = close.to_numpy()
            as_list = close.to_list()
            ts = pd.to_datetime(frame.index)
            _ = arr, as_list, ts
            out[code] = pd.Series(0.0, index=frame.index)
        return out
'''
    assert check_strategy_source(src) == []


def test_existing_ma_cross_strategy_passes() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "strategies"
        / "ma-cross"
        / "signal_engine.py"
    )
    source = path.read_text(encoding="utf-8")
    assert check_strategy_source(source) == []
