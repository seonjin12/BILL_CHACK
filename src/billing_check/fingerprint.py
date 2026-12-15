"""데이터 지문(fingerprint) — 표 하나의 내용을 SHA-256 해시 문자열 하나로 요약한다.

쓰임새
- 재현성(T19): 같은 시드·같은 설정으로 다시 만든 데이터가 바이트 단위로 같은지 비교
- 원본 보존(T21): 어떤 처리를 하기 전과 후에 원본 표의 지문이 그대로인지 비교
- 기준 데이터 보존: 승인된 생성 결과의 지문을 기록해 두고, 나중에 코드를 고쳐도 결과가 바뀌지 않았는지 확인

표를 '정해진 형식의 CSV'로 바꾼 뒤 해시한다. 열 순서·행 순서·값 중 하나만 달라져도 지문이 바뀐다.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd


def canonical_csv(df: pd.DataFrame) -> bytes:
    """항상 같은 바이트가 나오도록 고정한 CSV. 날짜는 ISO 형식, 줄바꿈은 LF, 인덱스 제외."""
    return df.to_csv(index=False, lineterminator="\n").encode("utf-8")


def frame_fingerprint(df: pd.DataFrame) -> str:
    return hashlib.sha256(canonical_csv(df)).hexdigest()


def file_sha256(path: Path) -> str:
    """파일 내용의 해시. 설정 파일(generation.toml)이 바뀌었는지 기록할 때 쓴다."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
