"""변경 기록 장치 (설계서 12.2).

오류·시나리오 주입은 반드시 이 장치를 통해서만 데이터를 바꾼다.
- 기준(baseline) 표는 복사해서 쓰므로 원본은 그대로 남는다.
- 셀 하나를 바꿀 때마다 '변경 전 값 → 변경 후 값'을 한 줄씩 기록한다. 행을 추가할 때도 기록한다.
- 기록은 CSV에 쓰이는 글자 그대로(문자열)로 남긴다. 그래야 기준 데이터에 기록을 적용해 최종 데이터를
  다시 만들거나(재구성), 최종 데이터에서 기록을 되돌려 기준 데이터를 복원하는 검사(T23)를 할 수 있다.
"""

from __future__ import annotations

import io
import json
from dataclasses import asdict, dataclass

import pandas as pd

from billing_check.fingerprint import canonical_csv

UPDATE = "UPDATE"
INSERT = "INSERT"
DELETE = "DELETE"  # 행 삭제. 변경 전 값에 지운 행 전체를 남긴다

CHANGE_COLUMNS = [
    "injection_id", "change_seq", "scenario_code", "invoice_id", "change_type",
    "target_table", "target_id", "target_column", "original_value", "injected_value", "note",
]


def to_text(value: object) -> str:
    """CSV에 쓰이는 모양 그대로의 문자열. 빈 값은 ""."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    return str(value)


def as_text_frame(df: pd.DataFrame) -> pd.DataFrame:
    """표 전체를 CSV 글자 그대로의 문자열 표로 바꾼다(비교·재구성용)."""
    return pd.read_csv(io.BytesIO(canonical_csv(df)), dtype=str, keep_default_na=False)


@dataclass
class Change:
    injection_id: str
    change_seq: int
    scenario_code: str
    invoice_id: str
    change_type: str
    target_table: str
    target_id: str
    target_column: str
    original_value: str
    injected_value: str
    note: str


class ChangeRecorder:
    """기준 표의 복사본을 들고 있다가, 기록을 남기면서만 바꾼다."""

    def __init__(self, tables: dict[str, tuple[pd.DataFrame, str]], first_change_seq: int = 1):
        # tables: {"invoices": (기준 표, "invoice_id"), ...}
        # first_change_seq: 앞 단계 기록에 이어 번호를 붙일 때 시작 번호
        self._first_seq = first_change_seq
        self._columns = {name: list(df.columns) for name, (df, _) in tables.items()}
        self._keys = {name: key for name, (_, key) in tables.items()}
        self._frames = {name: df.copy().set_index(key, drop=False) for name, (df, key) in tables.items()}
        self.changes: list[Change] = []
        self._injection_id = ""
        self._scenario = ""
        self._invoice_id = ""
        self._note = ""

    # -- 어떤 주입에 속한 변경인지 지정 -------------------------------------------------
    def begin(self, injection_id: str, scenario: str, invoice_id: str, note: str) -> None:
        self._injection_id, self._scenario, self._invoice_id, self._note = injection_id, scenario, invoice_id, note

    def _record(self, change_type: str, table: str, target_id: str, column: str, old: str, new: str) -> None:
        self.changes.append(
            Change(
                injection_id=self._injection_id,
                change_seq=self._first_seq + len(self.changes),
                scenario_code=self._scenario,
                invoice_id=self._invoice_id,
                change_type=change_type,
                target_table=table,
                target_id=target_id,
                target_column=column,
                original_value=old,
                injected_value=new,
                note=self._note,
            )
        )

    # -- 읽기 ---------------------------------------------------------------------------
    def get(self, table: str, row_id: str, column: str):
        return self._frames[table].at[row_id, column]

    def rows(self, table: str) -> pd.DataFrame:
        """현재 상태의 표(읽기 전용으로 써야 한다. 바꾸려면 set/insert를 쓴다)."""
        return self._frames[table]

    # -- 쓰기 (기록 남김) ----------------------------------------------------------------
    def set(self, table: str, row_id: str, column: str, value: object) -> None:
        if not self._injection_id:
            raise RuntimeError("begin()으로 어떤 주입인지 먼저 지정해야 합니다")
        old = self._frames[table].at[row_id, column]
        if to_text(old) == to_text(value):
            return  # 값이 같으면 변경도 기록도 없다
        self._frames[table].at[row_id, column] = value
        self._record(UPDATE, table, row_id, column, to_text(old), to_text(value))

    def insert(self, table: str, row: dict) -> None:
        if not self._injection_id:
            raise RuntimeError("begin()으로 어떤 주입인지 먼저 지정해야 합니다")
        key = self._keys[table]
        if row[key] in self._frames[table].index:
            raise KeyError(f"{table}에 이미 있는 ID입니다: {row[key]}")
        new = pd.DataFrame([row], columns=self._columns[table]).set_index(key, drop=False)
        self._frames[table] = pd.concat([self._frames[table], new])
        payload = json.dumps({c: to_text(row[c]) for c in self._columns[table]}, ensure_ascii=False)
        self._record(INSERT, table, row[key], "", "", payload)

    def delete(self, table: str, row_id: str) -> None:
        if not self._injection_id:
            raise RuntimeError("begin()으로 어떤 주입인지 먼저 지정해야 합니다")
        row = self._frames[table].loc[row_id]
        payload = json.dumps({c: to_text(row[c]) for c in self._columns[table]}, ensure_ascii=False)
        self._frames[table] = self._frames[table].drop(index=row_id)
        self._record(DELETE, table, row_id, "", payload, "")

    # -- 결과 ---------------------------------------------------------------------------
    def frame(self, table: str) -> pd.DataFrame:
        return self._frames[table].reset_index(drop=True)[self._columns[table]]

    def change_log(self) -> pd.DataFrame:
        return pd.DataFrame([asdict(c) for c in self.changes], columns=CHANGE_COLUMNS)


# ---------------------------------------------------------------------------
# 재구성·복원 (T23-b, T23-c)
# ---------------------------------------------------------------------------


def apply_changes(baseline: pd.DataFrame, key: str, table: str, log: pd.DataFrame) -> pd.DataFrame:
    """기준 표(문자열 표로 변환)에 기록의 '변경 후 값'을 적용 → 최종 표를 다시 만든다."""
    df = as_text_frame(baseline).set_index(key, drop=False)
    for c in log[log["target_table"] == table].itertuples(index=False):
        if c.change_type == UPDATE:
            df.at[c.target_id, c.target_column] = c.injected_value
        elif c.change_type == INSERT:
            row = json.loads(c.injected_value)
            df = pd.concat([df, pd.DataFrame([row], columns=df.columns).set_index(key, drop=False)])
        else:  # DELETE
            df = df.drop(index=c.target_id)
    return df.sort_index(kind="stable").reset_index(drop=True)  # 인덱스 = 키


def revert_changes(final: pd.DataFrame, key: str, table: str, log: pd.DataFrame) -> pd.DataFrame:
    """최종 표(문자열 표로 변환)에서 기록을 거꾸로 되돌림 → 기준 표를 복원한다."""
    df = as_text_frame(final).set_index(key, drop=False)
    for c in reversed(list(log[log["target_table"] == table].itertuples(index=False))):
        if c.change_type == UPDATE:
            df.at[c.target_id, c.target_column] = c.original_value
        elif c.change_type == INSERT:
            df = df.drop(index=c.target_id)
        else:  # DELETE → 지운 행을 되살린다
            row = json.loads(c.original_value)
            df = pd.concat([df, pd.DataFrame([row], columns=df.columns).set_index(key, drop=False)])
    return df.sort_index(kind="stable").reset_index(drop=True)  # 인덱스 = 키


def diff_rows(
    baseline: pd.DataFrame, final: pd.DataFrame, key: str
) -> tuple[set[tuple[str, str]], set[str], set[str]]:
    """기준과 최종의 실제 차이: (달라진 셀 {(행 ID, 컬럼)}, 새로 생긴 행 ID, 사라진 행 ID). (T23-d)"""
    b = as_text_frame(baseline).set_index(key)
    f = as_text_frame(final).set_index(key)
    kept = b.index.intersection(f.index)
    bk, fk = b.loc[kept], f.loc[kept]
    changed = {(rid, col) for col in b.columns for rid in kept[bk[col] != fk[col]]}
    return changed, set(f.index) - set(b.index), set(b.index) - set(f.index)


def diff_cells(baseline: pd.DataFrame, final: pd.DataFrame, key: str) -> tuple[set[tuple[str, str]], set[str]]:
    """기준과 최종을 비교해 (달라진 셀 집합 {(행 ID, 컬럼)}, 새로 생긴 행 ID 집합)을 돌려준다. (T23-d)"""
    b = as_text_frame(baseline).set_index(key)
    f = as_text_frame(final).set_index(key)
    removed = set(b.index) - set(f.index)
    if removed:
        raise AssertionError(f"기준 데이터의 행이 사라졌습니다: {sorted(removed)[:5]}")
    common = f.loc[b.index]
    changed = {(rid, col) for col in b.columns for rid in b.index[b[col] != common[col]]}
    return changed, set(f.index) - set(b.index)
