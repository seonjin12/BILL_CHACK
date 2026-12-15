"""화면에 보이는 한글 이름표 (S11 결정 H8). 코드값은 DB에 영문으로 저장하고, 화면에서만 한글로 바꾼다."""

import math

import pandas as pd

RULE = {"R01": "R01 요율 오류", "R02": "R02 사용량 오류", "R03": "R03 중복 청구", "R04": "R04 과소 청구(할인 과다)",
        "R05": "R05 미결제", "R06": "R06 결제 불일치", "R07": "R07 비정상 청구 증가"}
SEVERITY = {"ERROR": "오류", "WARNING": "경고"}

# 그래프 색 — 테마(크림 바탕 + 빨강 강조)에 맞춘 따뜻한 파스텔 두 갈래.
# 청구 오류(R01~R04)는 장밋빛 진함→옅음, 수납 문제(R05·R06)는 따뜻한 회갈색, 경고(R07)는 가장 옅은 크림 회색.
RULE_COLORS = {"R01 요율 오류": "#e8818f", "R02 사용량 오류": "#ef9fa9", "R03 중복 청구": "#f4bcc3",
               "R04 과소 청구(할인 과다)": "#f8d8dc", "R05 미결제": "#b3ada0", "R06 결제 불일치": "#d0cbc0",
               "R07 비정상 청구 증가": "#e6e4dc"}
CHART_TEXT = "#1f2937"
REVIEW = {"OPEN": "미확인", "CONFIRMED": "오류 확정", "DISMISSED": "오류 아님"}
DISPUTE_STATUS = {"RECEIVED": "접수", "IN_REVIEW": "검토 중", "RESOLVED_CORRECTED": "정정 후 종결",
                  "RESOLVED_NO_ERROR": "정상 안내 후 종결"}
DISPUTE_TYPE = {"AMOUNT_HIGH": "금액이 많음", "USAGE_DOUBT": "사용량 의문", "RATE_DOUBT": "요율 의문",
                "DUPLICATE": "중복 청구 의심", "PAYMENT": "결제 문제", "OTHER": "기타"}
CHANNEL = {"EMAIL": "이메일", "PHONE": "전화", "PORTAL": "고객 포털"}
CONCLUSION = {"CORRECTION_REQUIRED": "정정 필요", "OVERPAYMENT_REFUND": "청구 정상 · 초과 수납 환불 안내",
              "PAYMENT_FOLLOW_UP": "청구 정상 · 수납 안내", "NO_BILLING_ERROR": "청구 정상 · 계산 근거 안내"}
REASON = {"RATE_ERROR": "요율 오류", "USAGE_ERROR": "사용량 오류", "DUPLICATE_CHARGE": "중복 청구",
          "DISCOUNT_ERROR": "할인 오류"}
CORRECTION_STATUS = {"REQUESTED": "승인 대기", "APPROVED": "승인", "REJECTED": "반려"}
SETTLEMENT = {"NEXT_INVOICE_CREDIT": "다음 청구에서 차감", "REFUND": "환불", "ADDITIONAL_CHARGE": "추가 청구"}
PAYMENT_STATE = {"PAID": "완납", "PENDING": "납부 기한 전", "UNPAID": "미납", "SHORT": "부족 납부", "OVER": "초과 수납"}
PAYMENT_METHOD = {"CARD": "카드", "BANK_TRANSFER": "계좌이체", "AUTO_DEBIT": "자동이체"}
PAYMENT_STATUS = {"SUCCESS": "성공", "FAILED": "실패"}
ITEM = {"BASE_FEE": "기본료", "API_CALL": "API 호출", "STORAGE": "저장공간"}
ROLE = {"OPERATOR": "처리 담당", "APPROVER": "승인 담당"}
ENTITY = {"DISPUTE": "이의제기", "DETECTION": "탐지", "CORRECTION": "정정"}
STATUS = {**DISPUTE_STATUS, **REVIEW, **CORRECTION_STATUS}
AMOUNT_NAME = {"subtotal": "할인 전 금액", "discount_pct": "할인율(%)", "discount": "할인 금액", "supply": "공급가액",
               "vat": "부가세", "total": "합계"}


def name(table: dict[str, str], code) -> str:
    if code is None or (isinstance(code, float) and math.isnan(code)):
        return ""
    return table.get(code, str(code))


def missing(value) -> bool:
    """None·NaN·NaT — pandas는 빈 문자열 칸을 NaN으로 바꾸므로 `or` 대신 이걸로 검사한다."""
    return value is None or (not isinstance(value, str) and bool(pd.isna(value)))


def text(value, empty: str = "—") -> str:
    return empty if missing(value) else str(value)


def blank(df, columns: list[str], empty: str = "—"):
    """표에 None·NaN 대신 '—'를 보이게 한다 (화면 표시용 복사본)."""
    return df.assign(**{c: df[c].astype(object).where(df[c].notna(), empty) for c in columns})


# 표의 금액 칸 형식 — 천 단위 쉼표(음수는 -96,870). 차이처럼 부호를 늘 보여야 하는 칸은 "%+,d".
MONEY = {"format": "localized"}
AMOUNT_COLUMNS = {"공급가액": MONEY, "부가세": MONEY, "합계": MONEY}


def won(amount) -> str:
    return f"{int(amount):,}원"


def signed_won(amount) -> str:
    return f"{int(amount):+,}원"
