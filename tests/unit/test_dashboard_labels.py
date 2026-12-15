"""화면 표시 도우미 — 빈 값(None·NaN·NaT)을 '미배정'·'—'로 바꾸는지.

브라우저 확인에서 찾은 버그: pandas가 빈 문자열 칸을 NaN으로 바꾸는데, NaN은 참으로 취급되어
`값 or '미배정'`이 "nan"을 보여 줬다(이의제기 '담당: nan').
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dashboard"))
import labels as L


@pytest.mark.parametrize("value", [None, float("nan"), pd.NaT, pd.NA])
def test_missing_values(value):
    assert L.missing(value)
    assert L.text(value, "미배정") == "미배정"


@pytest.mark.parametrize("value", ["S01", "", 0, 0.0])
def test_present_values(value):
    assert not L.missing(value)


def test_blank_replaces_only_missing_cells():
    df = pd.DataFrame({"staff": ["S01", None], "at": [pd.Timestamp("2026-11-20 09:01"), pd.NaT], "n": [1, 2]})
    shown = L.blank(df, ["staff", "at"])
    assert shown["staff"].tolist() == ["S01", "—"]
    assert shown["at"].tolist()[1] == "—"
    assert shown["n"].tolist() == [1, 2]
    assert df["staff"].isna().tolist() == [False, True]  # 원본은 그대로


def test_rule_colors_cover_every_rule():
    assert set(L.RULE_COLORS) == set(L.RULE.values())
