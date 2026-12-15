"""단계별 난수 생성기 (설계서 5.5).

마스터 시드 하나에서 단계마다 '서로 독립된' 난수 생성기를 만든다.
한 생성기를 모든 단계가 같이 쓰면, 앞 단계에서 난수를 하나 더 뽑는 순간 뒤 단계 결과가 전부 바뀐다.
단계별로 나눠 두면 예를 들어 이의제기 생성 방식을 고쳐도 고객·사용량 데이터는 그대로다.

번호는 한 번 정하면 바꾸지 않는다(바꾸면 그 단계의 데이터가 달라진다).
"""

from __future__ import annotations

import numpy as np

STAGE_IDS: dict[str, int] = {
    "customers": 1,
    "contracts": 2,
    "usage": 3,
    "injection": 4,
    "payments": 5,
    "disputes": 6,
}


def stage_rng(master_seed: int, stage: str) -> np.random.Generator:
    """예) stage_rng(20261120, "customers") — 같은 시드·같은 단계면 항상 같은 난수가 나온다."""
    if stage not in STAGE_IDS:
        raise KeyError(f"알 수 없는 생성 단계: {stage} (가능: {', '.join(STAGE_IDS)})")
    return np.random.default_rng([master_seed, STAGE_IDS[stage]])
