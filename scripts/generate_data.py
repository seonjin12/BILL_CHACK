"""가상 데이터를 생성해 output/ 폴더에 저장한다 (S3-g).

사용법 (billing_check 폴더에서, 가상환경을 켠 뒤):
    python scripts/generate_data.py            # output/이 없을 때
    python scripts/generate_data.py --force    # 이미 있는 output/을 다시 만들 때

같은 시드·같은 설정이면 generation_run.json을 뺀 모든 파일이 바이트 단위로 같다.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from billing_check.config import OUTPUT_DIR
from billing_check.generator.pipeline import run_pipeline
from billing_check.generator.writer import (
    OutputExistsError,
    OutputValidationError,
    save_outputs,
    scenario_summary,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 가상 데이터 생성")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="저장할 폴더 (기본: billing_check/output)")
    parser.add_argument("--force", action="store_true", help="output 폴더가 이미 있으면 다시 만든다")
    args = parser.parse_args(argv)

    if args.output.exists() and not args.force:
        print(f"[중단] {args.output}이(가) 이미 있습니다. 다시 만들려면 --force를 붙이세요. 아무것도 바꾸지 않았습니다.")
        return 2

    started = time.perf_counter()
    print("1/2 데이터 생성 중 (S3-a ~ S3-f)...")
    data = run_pipeline()
    print("2/2 검증 후 저장 중...")
    try:
        meta = save_outputs(data, args.output, force=args.force)
    except (OutputExistsError, OutputValidationError) as exc:
        print(f"[실패] {exc}")
        return 1

    print(f"\n[완료] {args.output} ({time.perf_counter() - started:.1f}초)")
    if "leftover_old" in meta:
        print(f"[경고] 옛 폴더 {meta['leftover_old']}을(를) 지우지 못했습니다(다른 프로그램이 사용 중). 새 데이터는 정상 저장됐으니 나중에 직접 지우세요.")
    for rel, info in meta["files"].items():
        print(f"  {rel:<45} {info['rows']:>6,}행  {info['sha256'][:12]}")
    print("\n시나리오별 청구서 수:", scenario_summary(data))
    print("※ 오류 주입 비율", f"{meta['injection_ratio']['pct']}%는 테스트용이며 실제 기업 오류율이 아닙니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
