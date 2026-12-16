"""채점 결과 표 (설계서 6.6 형식) — 화면·마크다운·CSV."""

from __future__ import annotations

import csv
import io

from billing_check.evaluation.scorer import Evaluation

RULE_NAMES = {"R01": "요율 오류", "R02": "사용량 오류", "R03": "중복 청구", "R04": "과소 청구(할인 과다)",
              "R05": "미결제", "R06": "결제 불일치"}
CORRECTION_NOTE = "정정 금액 일치: 측정 안 함 — 정정이 아직 없음. scripts/process_corrections.py 실행 후 다시 채점"
DISPUTE_NOTE = "이의제기 결론 일치: 측정 안 함 — 진단 결과(dispute_diagnosis.csv)가 없음. scripts/process_disputes.py 실행 후 다시 채점"


def _mark(ok: bool) -> str:
    return "✅" if ok else "❌"


def _cases(ids: list[str], limit: int = 20) -> str:
    if not ids:
        return ""
    more = f" 외 {len(ids) - limit}건" if len(ids) > limit else ""
    return ", ".join(ids[:limit]) + more


def _injected_share(ev: Evaluation) -> str:
    """일부러 넣은 시나리오 청구서 ÷ 전체 청구서. 채점에 쓴 정답 건수에서 계산한다 (데이터가 바뀌면 함께 바뀐다)."""
    size = {m.key: m.ratio.den for m in ev.metrics}
    injected = sum(r.injected for r in ev.rules) + size["r07_recall"]
    return f"{injected / (injected + size['normal_false_positive']):.2%}"


def console_table(ev: Evaluation, run_id: str) -> str:
    lines = [f"[채점] {run_id} · 탐지 결과 {ev.detection_rows}행 · {'목표 모두 달성' if ev.passed else '목표 미달 있음'}"]
    lines.append(f"  {'규칙':<4} {'주입':>4} {'탐지':>4}  {'재현율':<16} {'정밀도':<16} 금액 일치")
    for r in ev.rules:
        lines.append(f"  {r.rule:<4} {r.injected:>4} {r.detected:>4}  {r.recall.text():<16} {r.precision.text():<16} "
                     f"{r.amount.text()} {_mark(r.passed)}")
    for m in ev.metrics:
        lines.append(f"  {_mark(m.passed)} {m.name}: {m.ratio.text()} (목표 {m.target})")
    for m in ev.dispute_metrics:
        lines.append(f"  {_mark(m.passed)} {m.name}: {m.ratio.text()} (목표 {m.target})")
    if not ev.dispute_metrics:
        lines.append(f"  - {DISPUTE_NOTE}")
    for m in ev.correction_metrics:
        lines.append(f"  {_mark(m.passed)} {m.name}: {m.ratio.text()} (목표 {m.target})")
    if not ev.correction_metrics:
        lines.append(f"  - {CORRECTION_NOTE}")
    return "\n".join(lines)


def markdown(ev: Evaluation, *, run_id: str, source: str, as_of) -> str:
    out = ["# 탐지 엔진 채점 결과", "",
           f"- 실행 번호: `{run_id}` · 입력: {source} · 기준일 {as_of} · 탐지 결과 {ev.detection_rows}행",
           f"- 판정: **{'목표 모두 달성' if ev.passed else '목표 미달 있음'}** — 규칙 기반이므로 100%에 못 미치면 성능이 아니라 버그로 본다 (설계서 6.5)",
           "- 채점 단위: 청구서. 정답은 평가 전용 파일(`gt_invoice_labels.csv`)이며 탐지 엔진은 읽지 않는다",
           f"- 아래 비율은 일부러 넣은 오류(테스트용 주입 {_injected_share(ev)})에 대한 것이며 실제 기업의 오류율이 아니다", "",
           "## 규칙별 (설계서 6.6)", "",
           "| 규칙 | 이름 | 주입 | 탐지 | 재현율 | 정밀도 | 금액 일치 | 판정 |", "|---|---|---:|---:|---|---|---|---|"]
    for r in ev.rules:
        out.append(f"| {r.rule} | {RULE_NAMES[r.rule]} | {r.injected} | {r.detected} | {r.recall.text()} | "
                   f"{r.precision.text()} | {r.amount.text()} | {_mark(r.passed)} |")
    out += ["", "## 전체 지표", "", "| 지표 | 결과 | 목표 | 판정 |", "|---|---|---|---|"]
    for m in ev.metrics:
        out.append(f"| {m.name} | {m.ratio.text()} | {m.target} | {_mark(m.passed)} |")
    for m in ev.dispute_metrics:
        out.append(f"| {m.name} | {m.ratio.text()} | {m.target} | {_mark(m.passed)} |")
    if not ev.dispute_metrics:
        out.append(f"| {DISPUTE_NOTE} | — | 100% | 대기 |")
    for m in ev.correction_metrics:
        out.append(f"| {m.name} | {m.ratio.text()} | {m.target} | {_mark(m.passed)} |")
    if not ev.correction_metrics:
        out.append(f"| {CORRECTION_NOTE} | — | 100% | 대기 |")

    out += ["", "## 미탐·오탐·금액 불일치 목록", ""]
    problems = [(f"{r.rule} 미탐(놓친 건)", r.misses) for r in ev.rules] + \
               [(f"{r.rule} 오탐(잘못 찾은 건)", r.false_positives) for r in ev.rules] + \
               [(f"{r.rule} 금액 불일치", r.amount_mismatches) for r in ev.rules] + \
               [(m.name, m.cases) for m in ev.metrics + ev.dispute_metrics + ev.correction_metrics if not m.passed]
    listed = [(name, ids) for name, ids in problems if ids]
    if listed:
        out += [f"- **{name}** ({len(ids)}건): {_cases(ids)}" for name, ids in listed]
    else:
        out.append("없음 — 놓친 건, 잘못 찾은 건, 금액이 틀린 건이 하나도 없다")
    if ev.review_status_counts:
        status = ", ".join(f"{k} {v}" for k, v in sorted(ev.review_status_counts.items()))
        out += ["", f"참고: 검토 상태와 관계없이 엔진이 낸 결과를 모두 채점했다 ({status})"]
    return "\n".join(out) + "\n"


def csv_text(ev: Evaluation, run_id: str) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["run_id", "metric", "rule", "numerator", "denominator", "target", "passed", "cases"])
    for r in ev.rules:
        for name, ratio, cases in (("recall", r.recall, r.misses), ("precision", r.precision, r.false_positives),
                                   ("amount_accuracy", r.amount, r.amount_mismatches)):
            w.writerow([run_id, name, r.rule, ratio.num, ratio.den, "100%", not cases, " ".join(cases)])
    for m in ev.metrics + ev.dispute_metrics + ev.correction_metrics:
        w.writerow([run_id, m.key, "", m.ratio.num, m.ratio.den, m.target, m.passed, " ".join(m.cases)])
    return buf.getvalue()
