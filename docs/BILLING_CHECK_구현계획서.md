# BILLING CHECK — 구현 계획서

> 버전 v1.0 · 작성일 2026-11-30 · **승인 2026-11-30**
> 기준 문서: [BILLING_CHECK_데이터설계서.md](BILLING_CHECK_데이터설계서.md) v1.0 (2026-11-30 승인)
> 상태: **승인 완료** — 제안 D1~D6, Python 3.13, Docker, 주 20시간 가정, MVP 범위(P0)를 계획서 내용대로 확정했습니다. 단계(S0~S13)마다 시작 전에 확인받고, 끝나면 결과를 검토받은 뒤 다음 단계로 넘어갑니다.
> 2026-12-15: 데이터 기간을 12개월로 늘리면서(설계서 v1.2) 이 문서의 건수도 청구서 1,250건, 시나리오 78건(6.24%), 정상 1,172건으로 고쳤습니다.

---

## 0. 시작 전 확인 결과 (2026-11-30, 읽기만 함)

### 0.1 현재 프로젝트 폴더

```
BILLFLOW/                         ← 바탕 화면 OneDrive 폴더 (이 위치를 유지)
├─ README.md                      ┐
├─ requirements.txt               │
├─ streamlit_app.py               │  기존 Streamlit 프로토타입
├─ app_pages/  (화면 5개)          │  → 수정·삭제·이동하지 않음
├─ billflow/   (engine, issues, state)
├─ data/       (샘플 CSV 5개)      │
├─ scripts/    (generate_sample_data.py)
├─ .venv/      (Python 3.15)      ┘
└─ docs/
   ├─ BILLING_CHECK_데이터설계서.md   ← BILLING CHECK 문서 (프로토타입 아님)
   └─ BILLING_CHECK_구현계획서.md     ← 이 문서
```

### 0.2 개발 도구 설치 상태

| 도구 | 상태 | 계획에 미치는 영향 |
|---|---|---|
| Python | 3.15(기본), 3.13·3.12(Microsoft Store 버전) | 새 프로젝트는 **Python 3.13**을 쓴다(4.1) |
| PostgreSQL | **설치 안 됨** | 4.4에서 설치한다 |
| Docker | 29.8 설치됨 | PostgreSQL을 Docker로 실행하는 방식을 권장한다(4.4) |
| Git | 2.56 설치됨, 저장소 없음 | 새 구현 폴더 안에만 저장소를 만든다(4.6). 승인 후 진행 |

### 0.3 이 문서에서 기존 요청과 다르게 제안하는 것 (승인 필요)

| # | 제안 | 이유 | 위치 |
|---|---|---|---|
| D1 | **청구 계산 엔진을 가상 데이터 생성보다 먼저** 만든다 | 생성기가 "정상 청구 금액"을 계산하려면 계산 엔진이 먼저 있어야 한다. 순서를 바꾸지 않으면 생성기 안에 계산식을 따로 만들게 되어 두 계산식이 어긋난다 | 3.1 |
| D2 | **PostgreSQL 구축을 데이터 생성·검증 뒤로** 옮긴다 | 생성기는 CSV만 만들면 되므로 DB 없이도 진행할 수 있다. 초보자가 가장 막히기 쉬운 DB 설치에 초반부터 묶이지 않고, 데이터 모양이 확정된 뒤에 테이블을 만들어 다시 고치는 일이 줄어든다 | 3.1 |
| D3 | **Ground Truth 평가 모듈**을 별도 단계로 추가한다 (오류 탐지 바로 뒤) | 요청 목록에는 없지만 STEP 2의 핵심 모듈이다. 탐지 엔진을 만들자마자 채점해야 버그를 일찍 찾는다 | 3.1 |
| D4 | **FastAPI는 MVP 이후(P1)** 로 둔다 | 빌링 직무에서 보여줄 핵심은 계산·대사·탐지·정정 로직과 SQL이다. 업무 로직을 "서비스 함수"로 분리해 두면 MVP에서는 Streamlit이 직접 호출하고, 나중에 FastAPI를 얇게 씌우기만 하면 된다. 초보자가 서버 두 개를 동시에 띄우고 디버깅하는 부담을 MVP에서 뺀다 | 3.1, 7 |
| D5 | PostgreSQL을 **Docker로 실행** | 이미 설치되어 있고, 명령 한 줄로 DB를 지우고 다시 만들 수 있어 실습에 유리하다. DB 파일이 OneDrive 밖(Docker 저장소)에 저장되어 동기화 충돌이 없다 | 4.4 |
| D6 | 새 구현은 **`BILLFLOW/billing_check/` 폴더**에 따로 만들고, Git 저장소도 그 안에만 만든다 | 프로토타입 파일을 건드리지 않고, 실수로 커밋될 일도 없다 | 1.4 |

---

## STEP 1. 전체 프로젝트 구조

### 1.1 최종 폴더 구조

```
BILLFLOW/
├─ (기존 프로토타입 파일들 — 변경 없음)
├─ docs/                                   ← S0에서 billing_check/docs/로 옮김(승인 시)
└─ billing_check/                          ← ★ 신규 구현 영역 (Git 저장소 루트)
   ├─ README.md                            프로젝트 소개·실행 방법 (포트폴리오 첫 화면)
   ├─ pyproject.toml                       패키지 정보, pytest 설정
   ├─ requirements.txt                     라이브러리 버전 고정
   ├─ .env.example                         환경변수 예시 (Git에 올림)
   ├─ .env                                 실제 접속 정보 (Git에 올리지 않음)
   ├─ .gitignore
   ├─ docker-compose.yml                   PostgreSQL 컨테이너 설정
   │
   ├─ config/
   │  └─ generation.toml                   시드, 기준일, 고객 그룹 수, 시나리오별 주입 건수
   │
   ├─ sql/
   │  ├─ 01_schema.sql                     테이블 13개 생성 (S5)
   │  ├─ 02_views.sql                      조회용 뷰 (S5)
   │  └─ analysis/                         면접용 분석 SQL (P1)
   │
   ├─ src/billing_check/                   ★ 파이썬 패키지 (업무 로직)
   │  ├─ config.py                         설정 읽기 (.env, generation.toml)
   │  ├─ codes.py                          코드값 상수 (상태, 항목, 규칙 코드, 허용 상태 전이)
   │  ├─ billing/                          ② 청구 금액 계산 엔진
   │  │  ├─ rates.py                       유효 요율 찾기
   │  │  └─ calculator.py                  항목·청구서 금액 계산
   │  ├─ generator/                        ① 데이터 생성기
   │  │  ├─ master.py                      고객·계약·요금제·요율·담당자
   │  │  ├─ usage.py                       사용량
   │  │  ├─ invoicing.py                   정상 청구 계산 (billing 사용)
   │  │  ├─ injection.py                   오류 주입 (R01~R04, R07)
   │  │  ├─ payments.py                    결제 생성 (+ R05·R06 주입)
   │  │  ├─ disputes.py                    초기 이의제기
   │  │  ├─ ground_truth.py                정답 기록
   │  │  └─ pipeline.py                    1~8단계 실행 순서
   │  ├─ validation/                       데이터 무결성 검증 (T01~T20)
   │  │  └─ integrity.py
   │  ├─ db/                               DB 입출력 (다른 모듈은 SQL을 직접 쓰지 않음)
   │  │  ├─ connection.py
   │  │  ├─ loader.py                      CSV → 테이블 적재
   │  │  └─ repository.py                  테이블 읽기·결과 쓰기
   │  ├─ reconciliation/                   ③ 정산·대사 엔진
   │  │  └─ payment_status.py
   │  ├─ detection/                        ④ 오류 탐지 엔진
   │  │  ├─ rules/                         r01_rate.py … r07_increase.py (규칙 1개 = 파일 1개)
   │  │  ├─ evidence.py                    고객 제공용 근거 문장 생성
   │  │  └─ runner.py                      규칙 실행 → detection_results 저장
   │  ├─ disputes/                         ⑤ 이의제기 관리
   │  │  └─ service.py
   │  ├─ corrections/                      ⑥ 정정 처리
   │  │  └─ service.py
   │  ├─ history/                          ⑥ 처리 이력
   │  │  └─ recorder.py
   │  └─ evaluation/                       ⑦ Ground Truth 평가
   │     ├─ scorer.py
   │     └─ report.py
   │
   ├─ dashboard/                           ⑧ 대시보드 (Streamlit + Plotly)
   │  ├─ app.py
   │  └─ app_pages/                        화면별 파일
   │
   ├─ scripts/                             명령줄 실행 파일 (순서대로 실행)
   │  ├─ generate_data.py                  데이터 생성 → output/
   │  ├─ validate_data.py                  무결성 검증
   │  ├─ reset_db.py                       테이블 삭제 후 재생성
   │  ├─ load_db.py                        CSV 적재
   │  ├─ run_detection.py                  탐지 실행
   │  └─ evaluate.py                       채점 리포트 출력
   │
   ├─ output/                              생성 결과 (Git에 올리지 않음, 시드로 재생성)
   │  ├─ app_data/                         앱 DB에 적재할 CSV 13종
   │  ├─ ground_truth/                     정답 CSV 2종 + generation_meta.json
   │  └─ reports/                          채점 결과
   │
   ├─ tests/
   │  ├─ fixtures/hand_examples.json       설계서의 손 계산 예시 7개
   │  ├─ unit/                             DB 없이 도는 테스트
   │  └─ integration/                      테스트용 DB를 쓰는 테스트
   │
   └─ docs/
      ├─ BILLING_CHECK_데이터설계서.md
      ├─ BILLING_CHECK_구현계획서.md
      ├─ review_log.md                     단계별 검토·승인 기록
      └─ interview_notes.md                면접 설명 정리 (단계마다 채움)
```

### 1.2 폴더와 파일의 역할 — 핵심만

| 폴더 | 한 줄 역할 | 꼭 지킬 규칙 |
|---|---|---|
| `src/billing_check/billing/` | 계산 공식 | DB·파일을 읽지 않는 **순수 함수**만 둔다. 입력이 같으면 결과가 항상 같다 |
| `src/billing_check/generator/` | 가상 데이터 만들기 | 결과는 `output/`에 CSV로만 쓴다. DB에 직접 쓰지 않는다 |
| `src/billing_check/validation/` | "데이터가 설계대로 만들어졌나" 검사 | 오류 **탐지**와 다르다. 이건 데이터 품질 검사다 |
| `src/billing_check/db/` | DB 읽기·쓰기 창구 | SQL은 이 폴더(+`sql/`)에만 있다 |
| `src/billing_check/reconciliation/` | 청구액과 결제액 맞대기 | 순수 함수(입력: 데이터프레임, 기준일) |
| `src/billing_check/detection/` | 오류 찾기 | **`generator`, `evaluation`을 import하지 않고 `ground_truth` 경로를 쓰지 않는다** |
| `src/billing_check/disputes/`, `corrections/`, `history/` | 업무 처리 | 원본 테이블(`invoices`, `invoice_lines`, `payments`)에 UPDATE·DELETE 금지 |
| `src/billing_check/evaluation/` | 채점 | `ground_truth/`를 읽는 **유일한** 모듈. 다른 모듈은 이걸 import하지 않는다 |
| `dashboard/` | 화면 | 업무 로직을 직접 쓰지 않고 서비스 함수를 호출만 한다 |
| `scripts/` | 실행 버튼 역할 | 로직을 두지 않고 `src`의 함수를 순서대로 부르기만 한다 |

> **"순수 함수"가 왜 중요한가요?** DB 없이 작은 표 몇 줄만 넣어 바로 테스트할 수 있습니다. 계산·대사·탐지 규칙을 모두 순수 함수로 만들면 단위 테스트가 쉬워지고, DB 문제와 로직 문제를 분리해서 디버깅할 수 있습니다.

### 1.3 모듈 간 의존 관계

화살표는 "A → B: A가 B를 사용한다(import)"입니다.

```mermaid
flowchart LR
    codes[codes / config]
    billing[② billing<br/>계산 엔진]
    gen[① generator]
    val[validation]
    db[db]
    rec[③ reconciliation]
    det[④ detection]
    dsp[⑤ disputes]
    cor[⑥ corrections]
    his[⑥ history]
    eva[⑦ evaluation]
    dash[⑧ dashboard]
    GT[(output/ground_truth)]
    APP[(output/app_data)]
    PG[(PostgreSQL)]

    billing --> codes
    gen --> billing
    gen --> APP
    gen --> GT
    val --> billing
    val --> APP
    db --> PG
    db --> APP
    rec --> codes
    det --> billing
    det --> rec
    det --> db
    dsp --> db
    dsp --> his
    cor --> billing
    cor --> db
    cor --> his
    his --> db
    eva --> db
    eva --> GT
    dash --> dsp
    dash --> cor
    dash --> det
    dash --> db
```

**금지된 의존** (아키텍처 테스트 `tests/unit/test_architecture.py`로 자동 검사)

| 모듈 | import하면 안 되는 것 | 이유 |
|---|---|---|
| detection, reconciliation, disputes, corrections | `generator`, `evaluation`, 문자열 `ground_truth` | 정답을 보고 오류를 찾는 구조를 원천 차단 (설계서 조건 4) |
| generator | `detection`, `evaluation`, `db` | 생성기가 탐지 결과에 맞춰 데이터를 만드는 것을 차단 |
| billing | `db`, `generator`, `detection` | 계산 공식은 어디에도 기대지 않는 바닥 모듈 |
| 누구든 | `evaluation` (scripts/evaluate.py와 대시보드 평가 화면 제외) | 채점 모듈이 업무 로직에 섞이지 않게 |

**계산 엔진을 생성기와 탐지 엔진이 함께 쓰는 문제**: 설계서 T16처럼 **손으로 계산한 예시 7개**와 비교하는 테스트로 계산 엔진 자체를 검증합니다. 두 모듈이 같은 공식을 쓰더라도 공식이 맞다는 것을 사람이 계산한 숫자로 보장하는 방식입니다.

### 1.4 기존 프로토타입과의 분리

| 항목 | 방법 |
|---|---|
| 폴더 | 모든 신규 파일은 `billing_check/` 안에만 만든다. `BILLFLOW/` 바로 아래 파일은 건드리지 않는다 |
| 패키지 이름 | 신규는 `billing_check`, 프로토타입은 `billflow` → import 이름이 겹치지 않는다 |
| 가상환경 | 신규는 `billing_check/.venv`(Python 3.13). 프로토타입의 `BILLFLOW/.venv`(3.15)와 따로 쓴다 |
| 데이터 | 신규는 `billing_check/output/`. 프로토타입의 `BILLFLOW/data/`는 읽지도 쓰지도 않는다 |
| Git | 저장소 루트가 `billing_check/`이므로 프로토타입은 저장소에 들어가지 않는다 |
| 설계 문서 | 현재 `BILLFLOW/docs/`에 있는 두 문서를 S0에서 `billing_check/docs/`로 **이동**한다(승인 필요). 문서가 저장소에 포함되어 포트폴리오에서 함께 보인다 |
| Streamlit 포트 | 프로토타입은 기본 8501, 신규 대시보드는 **8502**로 띄워 동시에 실행해도 충돌하지 않는다 |

---

## STEP 2. 핵심 모듈 설계

모든 모듈은 **"입력 → 처리 → 출력"** 이 분명하고, 혼자 테스트할 수 있게 설계합니다.

### 2.1 한눈에 보기

| # | 모듈 | 입력 | 출력 | DB 필요? | 혼자 테스트하는 방법 |
|---|---|---|---|---|---|
| ① | 데이터 생성기 | generation.toml(시드·건수) | output/app_data/*.csv, output/ground_truth/*.csv | X | 같은 시드로 두 번 생성 → 결과 동일, 건수 = 기준값 |
| ② | 청구 계산 엔진 | 요율표, 계약 할인율, 사용량 | 항목 금액, 청구서 합계(공급가액·부가세·최종) | X | 손 계산 예시 7개와 원 단위 일치 |
| ③ | 정산·대사 엔진 | 청구서, 결제, 기준일 | 청구서별 수납 상태(완납/대기/미결제/부족/초과)와 차액 | X | 상태별 작은 예시 표 |
| ④ | 오류 탐지 엔진 | 원천 데이터 + 청구 + 대사 결과 | 탐지 결과 목록(규칙, 기대값, 실제값, 금액 영향, 근거) | 규칙은 X, runner만 O | 규칙마다 "정상 1건 + 오류 1건" 예시 표 |
| ⑤ | 이의제기 관리 | 접수 정보, 상태 변경 요청 | disputes 행, 이력 행 | O | 허용/금지 상태 전이 |
| ⑥ | 정정·이력 | 탐지 결과, 요청자·승인자 | corrections 행, 이력 행 | O | 정정 전후 금액, 승인 규칙, 원본 불변 |
| ⑦ | 평가 모듈 | detection_results(최신 run), ground_truth CSV | 유형별 재현율·정밀도·오탐률·금액 정확도 | O(읽기) | 작은 가짜 탐지 결과로 지표 계산 검증 |
| ⑧ | 대시보드 | 서비스 함수 결과 | 화면 | O | 화면별 수동 점검 + Streamlit AppTest |

### 2.2 ① 데이터 생성기 (`generator/`)

- **책임**: 설계서 STEP 5의 1~8단계를 그대로 실행해 CSV를 만든다.
- **하지 않는 것**: DB에 쓰기, 탐지 규칙 호출.
- **핵심 설계**
  - `pipeline.py`가 단계 순서를 정하고, 각 단계 함수는 "앞 단계 결과 → 이번 단계 결과"만 처리한다.
  - 단계마다 **별도의 난수 생성기**(마스터 시드에서 파생)를 받는다. 한 단계를 고쳐도 다른 단계 결과가 바뀌지 않게 하기 위해서다.
  - 정상 청구는 `billing.calculator`로 계산하고 **정답에 먼저 기록한 뒤**, 복사본에 오류를 주입한다.
  - 마지막에 `validation.integrity`를 실행해 하나라도 실패하면 파일을 저장하지 않는다.
- **주요 함수(이름만)**: `build_master_data`, `generate_usage`, `price_invoices`, `inject_billing_errors`, `generate_payments`, `generate_disputes`, `write_outputs`

### 2.3 ② 청구 금액 계산 엔진 (`billing/`)

- **책임**: 설계서 STEP 3의 공식만 구현한다.
- **함수(이름만)**
  - `find_effective_rate(rates, plan_id, charge_item, period)` → 요율 1개 (0개나 2개 이상이면 오류)
  - `price_line(qty, included_qty, unit_price)` → 과금 수량, 항목 금액
  - `price_invoice(line_amounts, discount_pct)` → 할인 전 금액, 할인, 공급가액, 부가세, 최종 청구액
  - `reprice_from_source(contract, rates, usage, period)` → 원천 데이터로 다시 계산한 청구서 전체
- **규칙**: 금액은 정수만 다루고, 비율 계산은 `금액 × pct // 100`(원 미만 버림). 소수(float)를 쓰지 않는다.

### 2.4 ③ 정산·대사 엔진 (`reconciliation/`)

- **책임**: 설계서 3.7 판정표를 구현한다.
- **함수(이름만)**: `reconcile(invoices, payments, as_of_date)` → 청구서별 `paid_amount`, `payment_state`(PAID / PENDING / UNPAID / SHORT / OVER), `difference`
- **경계 규칙**: 납부기한 = 기준일이면 아직 기한 전(PENDING)이다. 설계서의 "납부기한 < 기준일" 조건 그대로 구현한다.
- **SQL 교차 검증(P1)**: 같은 판정을 SQL 뷰로도 만들어 파이썬 결과와 같은지 비교한다. SQL 실력을 보여주는 좋은 소재다.

### 2.5 ④ 오류 탐지 엔진 (`detection/`)

- **책임**: R01~R07 규칙을 실행하고 결과를 `detection_results`에 저장한다.
- **구조**
  - 규칙 1개 = 파일 1개 = 함수 1개: `detect(tables, context) → list[Finding]`. `tables`는 원천·청구·결제 데이터프레임 묶음, `context`는 기준일과 run_id다.
  - 규칙 함수는 DB를 모른다(순수 함수). `runner.py`만 DB에서 읽고 결과를 저장한다.
  - `Finding`에는 규칙 코드, finding_type, severity, 대상 청구서·항목, 기대값, 실제값, 금액 영향, 근거(JSON)가 들어간다.
  - 청구서 금액 영향은 `billing.reprice_from_source` 결과와 청구액의 차이로 **한 번만** 계산한다(설계서 4.1 원칙 4).
  - R07은 다른 규칙이 끝난 뒤 실행하고, 같은 청구서에 ERROR가 있으면 "오류 동반"으로 표시한다.
- **실행할 때마다** 새 `run_id`를 발급한다. 이전 결과를 지우지 않는다.

### 2.6 ⑤ 이의제기 관리 (`disputes/`)

- **책임**: 접수, 담당자 배정, 상태 변경, 종결.
- **함수(이름만)**: `receive`, `assign`, `start_review`, `resolve_with_correction`, `resolve_no_error`, `diagnose`(탐지 결과와 재계산 근거를 모아 보여줌)
- **상태 전이 규칙**: `codes.py`에 허용 전이표를 두고, 허용되지 않은 전이(예: RECEIVED → RESOLVED_NO_ERROR 바로 가기)는 거부한다.
- **트랜잭션**: 상태 변경과 이력 기록은 **같은 트랜잭션**에서 처리한다. 둘 중 하나만 저장되는 일이 없게 하기 위해서다.

### 2.7 ⑥ 정정 처리 및 이력 관리 (`corrections/`, `history/`)

- **정정 요청** `request_correction(invoice_id, detection_id, requested_by, dispute_id=None)`
  - 정정 전 금액 = 원 청구서 + 이미 승인된 정정 합계 (설계서 3.8)
  - 정정 후 금액 = `billing.reprice_from_source`
  - 정정 금액이 0이면 거부하고, 같은 청구서에 REQUESTED 정정이 있으면 거부한다.
  - 수납 규칙(R05·R06) 탐지 결과로는 정정을 만들 수 없다(설계서 조건 2).
- **승인·반려** `approve(correction_id, approver_id)`, `reject(...)`
  - 승인자는 APPROVER 역할이어야 하고, 요청자와 달라야 한다.
- **이력** `history.recorder.record(entity_type, entity_id, from, to, changed_by, note)`는 추가(INSERT)만 하고 수정 기능이 없다.
- **원본 보존**: 이 모듈들에는 `invoices`·`invoice_lines`·`payments`에 대한 UPDATE·DELETE 코드가 아예 없다. 테스트 T21로 확인하고, P1에서 DB 트리거로 한 번 더 막는다.

### 2.8 ⑦ Ground Truth 및 평가 모듈 (`evaluation/`)

- **책임**: 최신 탐지 결과를 정답과 맞대어 설계서 6.5의 지표를 계산한다.
- **입력**: DB의 `detection_results`(최신 run_id), `output/ground_truth/gt_invoice_labels.csv`
- **출력**: 콘솔 표 + `output/reports/evaluation_<run_id>.md`, `.csv`. 못 찾은 건(미탐)과 잘못 찾은 건(오탐)은 **목록으로** 출력한다.
- **하지 않는 것**: 탐지 규칙을 직접 호출하지 않는다. "이미 저장된 결과"만 채점한다.

### 2.9 ⑧ 대시보드 (`dashboard/`)

MVP 화면 4개 (P1에서 평가 화면 추가)

| 화면 | 사용자 | 내용 |
|---|---|---|
| 검증 현황 | 담당자 | 최신 탐지 결과 요약: 규칙별 건수·금액 영향, 월별 추이(Plotly), 이의제기 없이 탐지된 건 |
| 청구서 근거 | 담당자 | 청구서 선택 → 항목별 "청구값 vs 재계산값" 비교, 결제 내역, 탐지 결과와 고객 제공 근거 문장 |
| 이의제기 처리 | 담당자 | 목록·배정·진단·종결, 처리 이력 |
| 정정 승인 | 승인자 | 요청 목록, 정정 전후 금액, 승인·반려, 처리 이력 |

---

## STEP 3. 실제 구현 순서

### 3.1 순서 (요청 순서에서 바뀐 부분 표시)

| 단계 | 이름 | 요청 순서와 비교 |
|---|---|---|
| S0 | 개발 환경 준비 | 같음 |
| S1 | 공통 기반 (설정·코드값) | **추가** — 모든 모듈이 쓰는 상수를 먼저 정한다 |
| S2 | 청구 계산 엔진 | **앞당김** (D1) |
| S3 | 가상 데이터 생성 | 같음 |
| S4 | 데이터 무결성 검증 | 같음 |
| S5 | PostgreSQL 설정 및 데이터베이스 구축 | **뒤로 옮기고 합침** (D2) |
| S6 | 정산·대사 엔진 | 같음 |
| S7 | 오류 탐지 엔진 | 같음 |
| S8 | Ground Truth 평가 | **추가** (D3) |
| S9 | 이의제기 관리 | 같음 |
| S10 | 정정 처리 및 이력 관리 | 같음 |
| S11 | 대시보드 | 같음 |
| S12 | 통합 테스트 | 같음 |
| S13 | 문서화 및 포트폴리오 정리 | 같음 → **여기까지 MVP** |
| P1 | FastAPI, SQL 교차 검증, DB 트리거, 평가 화면 | **MVP 이후** (D4) |

**모든 단계의 끝은 같습니다**: 완료 기준 확인 → `docs/review_log.md`에 결과 기록 → **검토 요청 → 승인** → (승인 시) Git 커밋 여부 확인 → 다음 단계.

### 3.2 단계별 상세

난이도: ★ 쉬움 ~ ★★★★★ 어려움. 예상 시간은 초보자 기준이며 학습 시간을 포함합니다.

---

#### S0. 개발 환경 준비 — ★★ · 6~10시간

| 항목 | 내용 |
|---|---|
| 목적 | 코드를 쓰고 실행하고 테스트할 준비를 끝낸다 |
| 세부 작업 | ① Python 3.13 설치 확인 ② `billing_check/` 폴더 생성 ③ 가상환경 생성 ④ 라이브러리 설치 ⑤ VS Code에서 인터프리터 선택 ⑥ 설계 문서 이동 ⑦ Git 저장소 생성(승인 후) ⑧ `pytest`가 "테스트 0개"로 정상 실행되는지 확인 |
| 생성 파일 | `billing_check/` 폴더, `.venv/`, `requirements.txt`, `pyproject.toml`, `.gitignore`, `.env.example`, `README.md`(뼈대), `docs/review_log.md` |
| 선행 조건 | 이 계획서 승인 |
| 테스트 방법 | `python --version`이 3.13.x, `pip list`에 필요한 라이브러리 존재, `pytest` 실행 시 오류 없음 |
| 완료 기준 | 새 터미널에서 가상환경을 켜고 `pytest`를 실행할 수 있다. 프로토타입 파일은 변경 없음 |
| 주의할 점 | PowerShell에서 가상환경 활성화가 막히면 실행 정책을 바꿔야 한다(4.2). 경로에 공백과 한글("바탕 화면")이 있으므로 **경로를 항상 따옴표로 감싼다**. Microsoft Store 버전 Python 대신 python.org 버전을 쓴다(4.1) |

#### S1. 공통 기반 — ★ · 3~5시간

| 항목 | 내용 |
|---|---|
| 목적 | 코드값과 설정을 한곳에 모아 오타로 인한 버그를 막는다 |
| 세부 작업 | ① `codes.py`: 설계서 STEP 2의 모든 허용값(상태, 항목, 규칙 코드, 시나리오 코드)과 상태 전이표 ② `config.py`: `.env`와 `generation.toml` 읽기 ③ `generation.toml`: 시드 20261120, 기준일 2026-11-20, 그룹 수(67/15/8/10), 시나리오별 건수 |
| 생성 파일 | `src/billing_check/codes.py`, `config.py`, `config/generation.toml`, `tests/unit/test_codes.py` |
| 선행 조건 | S0 |
| 테스트 방법 | 설정 파일을 읽은 값이 설계서와 같은지, 상태 전이표에 정의되지 않은 상태가 없는지 |
| 완료 기준 | 모든 모듈이 `"ISSUED"` 같은 문자열 대신 상수를 쓸 준비가 됨 |
| 주의할 점 | 코드값을 여러 파일에 직접 타이핑하지 않는다. 한 글자만 틀려도 탐지가 조용히 실패한다 |

#### S2. 청구 계산 엔진 — ★★ · 10~16시간

| 항목 | 내용 |
|---|---|
| 목적 | 프로젝트의 심장. 설계서 STEP 3의 공식을 정확히 구현한다 |
| 세부 작업 | ① 유효 요율 찾기 ② 항목 금액 ③ 청구서 합계 ④ 원천 데이터로 전체 재계산 ⑤ 손 계산 예시 7개를 `hand_examples.json`에 옮기기 |
| 생성 파일 | `billing/rates.py`, `billing/calculator.py`, `tests/fixtures/hand_examples.json`, `tests/unit/test_calculator.py`, `test_rates.py` |
| 선행 조건 | S1 |
| 테스트 방법 | 손 계산 7개 원 단위 일치(T16), 경계값(사용량 0, 사용량 = 무료 제공량, 할인 0%), 요율 0개·2개일 때 오류 발생, 2026-07은 R005·2026-08은 R006 |
| 완료 기준 | 단위 테스트 전부 통과. 설계서 예시 503,167원 / 634,194원이 그대로 나온다 |
| 주의할 점 | `round()`를 쓰지 않는다(파이썬의 round는 은행가 반올림이라 2.5 → 2). 할인·부가세를 항목별로 계산하지 않는다. float을 섞지 않는다 |

#### S3. 가상 데이터 생성 — ★★★★ · 30~45시간 (가장 큰 단계)

| 항목 | 내용 |
|---|---|
| 목적 | 설계서대로 고객 100명 → 계약 115건 → 청구서 1,250건과 정답 데이터를 만든다 |
| 세부 작업 (나눠서 검토) | **S3-a** 기준 정보(고객 그룹 G1~G4, 계약, 요율, 담당자) → **S3-b** 사용량(월 변동 ±20% 제한) → **S3-c** 정상 청구서·청구 상세 + 정답 기록 → **S3-d** 청구 오류 주입(R01~R04, R07) → **S3-e** 결제(+R05·R06) → **S3-f** 이의제기 15건 → **S3-g** 파일 저장과 generation_meta.json |
| 생성 파일 | `generator/*.py`, `scripts/generate_data.py`, `tests/unit/test_generator_*.py` |
| 선행 조건 | S2 |
| 테스트 방법 | 하위 단계마다: 행 수가 기준값과 같음(고객 100, 계약 115, 월별 청구서 100~107), 같은 시드 → 같은 결과, 주입 건수 = 설정값, 청구서당 시나리오 최대 1개 |
| 완료 기준 | `python scripts/generate_data.py` 한 번으로 output/ 아래 CSV가 생기고, 두 번 실행해도 파일이 같다 |
| 주의할 점 | 이 단계는 **하위 단계 7개를 각각 검토·승인**받으며 진행한다. 한 번에 다 만들면 어디서 틀렸는지 찾기 어렵다. 정답 금액은 반드시 주입 **전에** 기록한다. 결제는 주입 **후** 청구액으로 만든다 |

#### S4. 데이터 무결성 검증 — ★★★ · 12~18시간

| 항목 | 내용 |
|---|---|
| 목적 | 생성된 데이터가 설계 규칙을 지키는지 자동으로 검사한다 |
| 세부 작업 | 설계서 T01~T20을 함수로 구현. 각 검사는 "위반 행 목록"을 반환하고, 위반이 0건이면 통과 |
| 생성 파일 | `validation/integrity.py`, `scripts/validate_data.py`, `tests/unit/test_integrity.py` |
| 선행 조건 | S3 |
| 테스트 방법 | 정상 데이터 → 전부 통과. 일부러 망가뜨린 작은 데이터(PK 중복, 없는 FK, 기간 밖 청구) → 해당 검사만 실패 |
| 완료 기준 | 생성기 마지막 단계에서 자동 실행되고, 리포트에 T01~T20 결과가 표로 나온다 |
| 주의할 점 | 검사 함수가 항상 "통과"만 내는 버그가 흔하다. **일부러 틀린 데이터로 실패하는지** 꼭 확인한다 |

#### S5. PostgreSQL 설정 및 데이터베이스 구축 — ★★★★ · 18~28시간

| 항목 | 내용 |
|---|---|
| 목적 | 검증된 CSV를 실제 DB에 적재하고, DB가 PK·FK 규칙을 강제하게 한다 |
| 세부 작업 | ① Docker로 PostgreSQL 실행(4.4) ② 개발용 DB와 테스트용 DB 분리 ③ `01_schema.sql`(테이블 13개, PK·FK·CHECK 제약) ④ `02_views.sql`(고객 정보가 붙은 청구서 뷰 등) ⑤ 적재 스크립트(부모 테이블부터 순서대로) ⑥ 초기화 스크립트 ⑦ GUI 도구(DBeaver 또는 pgAdmin)로 접속해 눈으로 확인 |
| 생성 파일 | `docker-compose.yml`, `.env`, `sql/01_schema.sql`, `sql/02_views.sql`, `db/connection.py`, `db/loader.py`, `scripts/reset_db.py`, `scripts/load_db.py`, `tests/integration/test_load.py` |
| 선행 조건 | S4 |
| 테스트 방법 | 적재 후 행 수 = CSV 행 수, FK 위반 데이터를 넣으면 DB가 거부, `invoice_lines`에 같은 항목 2줄이 들어가는지(중복 청구 재현을 위해 **허용되어야 함**) |
| 완료 기준 | `reset_db` → `load_db` 두 명령으로 언제든 같은 DB를 다시 만들 수 있다 |
| 주의할 점 | 적재 순서가 틀리면 FK 오류가 난다(고객 → 계약 → … 순서). `invoice_lines`에 고유 제약을 걸지 않는다(설계서 P8). 비밀번호는 `.env`에만 두고 코드에 쓰지 않는다. 테스트는 **테스트용 DB에서만** 돌린다 |

#### S6. 정산·대사 엔진 — ★★ · 8~12시간

| 항목 | 내용 |
|---|---|
| 목적 | 청구액과 실제 수납액을 맞대어 수납 상태를 판정한다 |
| 세부 작업 | 설계서 3.7 판정표 구현, 실패·취소 결제 제외, 분할 납부 합산 |
| 생성 파일 | `reconciliation/payment_status.py`, `tests/unit/test_reconciliation.py` |
| 선행 조건 | S1 (S5 없이도 개발 가능, 실제 데이터 확인은 S5 이후) |
| 테스트 방법 | 상태 5종 각각의 예시, 경계값(납부기한 = 기준일, 분할 납부 합계 일치, 실패 후 재시도 성공) |
| 완료 기준 | 실제 데이터에서 NORMAL 청구서 중 기한이 지난 건은 모두 PAID(T17) |
| 주의할 점 | FAILED 결제 금액을 더하지 않는다. 날짜 비교에서 `<`와 `<=`를 헷갈리지 않는다 |

#### S7. 오류 탐지 엔진 — ★★★★ · 25~35시간

| 항목 | 내용 |
|---|---|
| 목적 | 고객 이의제기가 없어도 시스템이 스스로 오류를 찾는다 |
| 세부 작업 | **S7-a** 공통 틀(Finding, runner, run_id 저장) → **S7-b** R01·R02(항목 단위) → **S7-c** R03·R04 → **S7-d** R05·R06(대사 엔진 사용) → **S7-e** R07과 "오류 동반" 표시 → **S7-f** 고객 제공 근거 문장 |
| 생성 파일 | `detection/rules/r01~r07*.py`, `detection/evidence.py`, `detection/runner.py`, `db/repository.py`, `scripts/run_detection.py`, `tests/unit/test_rule_r0*.py`, `tests/unit/test_architecture.py` |
| 선행 조건 | S2, S5, S6 |
| 테스트 방법 | 규칙마다 작은 표로 "정상이면 0건, 오류면 1건 + 정확한 금액". 아키텍처 테스트(정답 참조 금지) |
| 완료 기준 | 실제 데이터에 실행하면 detection_results가 채워지고, 다시 실행하면 새 run_id로 쌓인다 |
| 주의할 점 | 중복 청구는 항목별 비교로는 안 잡힌다(설계서 3.9) — 개수 세기 규칙이 따로 필요하다. 정답 파일을 열어 보고 규칙을 "맞추는" 유혹을 피한다. 규칙은 설계서 기준으로 만들고, 결과는 S8에서 채점한다 |

#### S8. Ground Truth 평가 — ★★ · 10~15시간

| 항목 | 내용 |
|---|---|
| 목적 | 탐지 엔진이 정답을 얼마나 맞혔는지 숫자로 증명한다 |
| 세부 작업 | 지표 계산(설계서 6.5), 미탐·오탐 목록, 마크다운·CSV 리포트 |
| 생성 파일 | `evaluation/scorer.py`, `evaluation/report.py`, `scripts/evaluate.py`, `tests/unit/test_scorer.py` |
| 선행 조건 | S7 |
| 테스트 방법 | 가짜 탐지 결과(일부러 1건 놓치고 1건 잘못 찾음) → 지표가 손으로 계산한 값과 같은지 |
| 완료 기준 | 실제 데이터에서 R01~R06 재현율·정밀도 100%, 정상 오탐률 0%, 금액 정확도 100%. 100%가 아니면 **원인을 찾아 고친 뒤** 완료 |
| 주의할 점 | 목표에 못 미치면 성능 문제가 아니라 버그다. 미탐·오탐 목록을 한 건씩 따라가며 고친다. 이 과정 자체가 면접 소재다 |

#### S9. 이의제기 관리 — ★★★ · 10~15시간

| 항목 | 내용 |
|---|---|
| 목적 | 문의 접수부터 종결까지 상태를 관리하고, 시스템 진단 근거를 붙인다 |
| 세부 작업 | 서비스 함수, 상태 전이 검사, 이력 기록(같은 트랜잭션), 진단 정보 조회 |
| 생성 파일 | `disputes/service.py`, `history/recorder.py`, `tests/unit/test_dispute_transitions.py`, `tests/integration/test_disputes.py` |
| 선행 조건 | S7 |
| 테스트 방법 | 허용 전이는 성공하고 금지 전이는 거부, 상태가 바뀔 때마다 이력 1행 추가 |
| 완료 기준 | 초기 이의제기 15건 각각에 진단 결과가 붙고, 기대 결론(정정 필요/정상)과 같다(설계서 5.6) |
| 주의할 점 | 상태 변경과 이력 기록을 따로 커밋하면 한쪽만 저장될 수 있다. 하나의 트랜잭션으로 묶는다 |

#### S10. 정정 처리 및 이력 관리 — ★★★★ · 15~22시간

| 항목 | 내용 |
|---|---|
| 목적 | 정정 금액을 계산하고, 승인 절차를 거쳐, 원본을 보존한 채 기록한다 |
| 세부 작업 | 정정 요청(전후 금액 계산), 승인·반려(권한, 요청자 ≠ 승인자), 이의제기 종결과 연결, 이력 |
| 생성 파일 | `corrections/service.py`, `tests/unit/test_correction_amounts.py`, `tests/integration/test_corrections.py` |
| 선행 조건 | S9 |
| 테스트 방법 | 설계서 3.8 예시(−131,027원) 재현, 두 번째 정정의 "정정 전 금액"에 첫 정정이 반영되는지, 수납 탐지로는 정정 불가, 승인 규칙 위반 거부, 원본 해시 불변(T21) |
| 완료 기준 | 이의제기 → 정정 요청 → 승인 → 이의제기 종결 흐름이 이력과 함께 남고, 원본 테이블은 그대로다 |
| 주의할 점 | 부호를 헷갈리기 쉽다. 탐지의 금액 영향은 "청구 − 정상"(양수 = 과다), 정정 금액은 "정정 후 − 정정 전"(음수 = 감액)이다. 원본 청구서를 UPDATE하는 코드를 절대 쓰지 않는다 |

#### S11. 대시보드 — ★★★ · 25~35시간

| 항목 | 내용 |
|---|---|
| 목적 | 담당자가 실제로 쓰는 화면으로 업무 흐름을 보여준다 |
| 세부 작업 | 화면 4개(2.9), Plotly 차트, 서비스 함수 연결 |
| 생성 파일 | `dashboard/app.py`, `dashboard/app_pages/*.py`, `tests/integration/test_dashboard_smoke.py` |
| 선행 조건 | S10 |
| 테스트 방법 | 화면마다 수동 점검표, Streamlit 테스트 도구로 화면 4개가 오류 없이 열리는지 |
| 완료 기준 | 신규 대시보드(포트 8502)에서 "탐지 확인 → 청구서 근거 → 이의제기 진단 → 정정 요청 → 승인"을 끝까지 클릭해 진행할 수 있다 |
| 주의할 점 | 화면 코드에 계산식을 넣지 않는다. 화면은 서비스 함수가 준 결과만 보여준다. 처음부터 예쁘게 만들려 하지 말고 흐름부터 완성한다 |

#### S12. 통합 테스트 — ★★★ · 10~15시간

| 항목 | 내용 |
|---|---|
| 목적 | 전체 흐름이 처음부터 끝까지 맞는지 한 번에 확인한다 |
| 세부 작업 | 테스트 DB에서 "생성 → 검증 → 적재 → 탐지 → 채점 → 이의제기 처리 → 정정 승인" 시나리오를 자동 실행 |
| 생성 파일 | `tests/integration/test_end_to_end.py` |
| 선행 조건 | S11 |
| 테스트 방법 | 5.2의 통합 테스트 목록 |
| 완료 기준 | 깨끗한 환경에서 명령 하나(`pytest`)로 단위·통합 테스트가 모두 통과한다 |
| 주의할 점 | 테스트끼리 데이터를 공유하면 순서에 따라 결과가 달라진다. 통합 테스트는 시작할 때마다 테스트 DB를 초기화한다 |

#### S13. 문서화 및 포트폴리오 정리 — ★★ · 15~20시간

| 항목 | 내용 |
|---|---|
| 목적 | 처음 보는 사람이 10분 안에 "무슨 문제를 어떻게 풀었는지" 이해하게 한다 |
| 세부 작업 | README(문제 → 해결 → 결과 숫자 → 실행 방법), 아키텍처 그림, 채점 결과표, 화면 캡처, 면접 노트 정리, 시연 시나리오(3분) |
| 생성 파일 | `README.md`, `docs/interview_notes.md`, `docs/images/` |
| 선행 조건 | S12 |
| 완료 기준 | 다른 컴퓨터에서 README만 보고 실행할 수 있고, 면접 예상 질문(6.3)에 모두 답할 수 있다 |
| 주의할 점 | 기술 이름을 나열하지 말고 "어떤 업무 문제를 해결했는지"를 먼저 쓴다. 오류 비율 6.24%는 **테스트용 주입 비율**이라고 명시한다 |

---

## STEP 4. 개발 환경 준비

> 아래 명령은 **S0 단계에서 승인받은 뒤** 실행합니다. 지금은 실행하지 않습니다.

### 4.1 Python 버전 — 3.13

| 선택지 | 판단 |
|---|---|
| 3.15 (현재 기본) | 너무 새 버전이라 일부 라이브러리(특히 DB 드라이버)의 설치 파일이 늦게 나올 수 있다 → **사용 안 함** |
| **3.13** | 주요 라이브러리가 모두 지원하는 안정 버전 → **사용** |
| Microsoft Store 버전 | 파일 경로가 숨겨진 폴더로 바뀌는 등 초보자에게 헷갈리는 동작이 있다 → python.org 설치 파일로 3.13을 설치한다 |

설치 확인:

```powershell
py -0
```

```powershell
py -3.13 --version
```

`py -0` 목록에 Store가 아닌 3.13이 보이면 준비가 끝난 것입니다.

### 4.2 가상환경 구성

**가상환경**은 이 프로젝트 전용 라이브러리 상자입니다. 프로토타입이나 다른 프로젝트와 라이브러리 버전이 섞이지 않게 합니다.

```powershell
cd "C:\Users\user\OneDrive\바탕 화면\BILLFLOW\billing_check"
```

```powershell
py -3.13 -m venv .venv
```

```powershell
.\.venv\Scripts\Activate.ps1
```

활성화되면 프롬프트 앞에 `(.venv)`가 붙습니다. "스크립트를 실행할 수 없습니다" 오류가 나면 **한 번만** 아래를 실행합니다(현재 사용자에게만 적용).

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

> **OneDrive 주의**: 가상환경에는 파일이 수천 개 있어서 OneDrive 동기화가 느려지거나 설치 중 "파일이 사용 중" 오류가 날 수 있습니다. 설치하는 동안 OneDrive 동기화를 **일시 중지**하세요. 그래도 문제가 계속되면 가상환경만 OneDrive 밖(`C:\Users\user\.venvs\billing_check`)에 만드는 방법으로 바꿉니다. 프로젝트 폴더 위치는 그대로 둡니다.

### 4.3 필요한 라이브러리

설치 시점의 최신 안정 버전을 설치한 뒤 `requirements.txt`에 **버전을 고정**합니다. 버전을 고정해야 나중에 다시 설치해도 같은 결과가 나옵니다.

| 라이브러리 | 용도 | 단계 |
|---|---|---|
| pandas | 표 데이터 처리 | S2~ |
| numpy | 시드 고정 난수 생성 | S3 |
| psycopg[binary] (3.x) | PostgreSQL 접속 드라이버 | S5 |
| SQLAlchemy (2.x, Core만) | DB 연결 관리, pandas와 DB 연결 | S5 |
| python-dotenv | `.env` 파일 읽기 | S1 |
| streamlit | 대시보드 | S11 |
| plotly | 차트 | S11 |
| pytest | 테스트 | S0~ |
| ruff | 코드 스타일 검사(선택) | S0~ |
| fastapi, uvicorn, httpx | API와 API 테스트 | P1 |

```powershell
python -m pip install --upgrade pip
```

```powershell
pip install pandas numpy "psycopg[binary]" sqlalchemy python-dotenv streamlit plotly pytest ruff
```

```powershell
pip freeze | Out-File -Encoding utf8 requirements.txt
```

> Windows PowerShell 5.1에서 `pip freeze > requirements.txt`처럼 `>`를 쓰면 파일이 UTF-16으로 저장되어 다른 도구에서 깨져 보일 수 있습니다. 그래서 인코딩을 지정합니다.

```powershell
pip install -e .
```

마지막 명령은 `src/billing_check`를 "설치된 패키지"처럼 등록해서 어디서든 `import billing_check`가 되게 합니다(S0에서 `pyproject.toml`을 만든 뒤 실행).

### 4.4 PostgreSQL 설치 및 설정

**권장: Docker로 실행** (D5)

| 설정 | 값 | 설명 |
|---|---|---|
| 이미지 | postgres 공식 이미지, 설치 시점 안정 버전(17 이상) | |
| 컨테이너 이름 | billing_check_db | |
| 포트 | 5432 | PC의 5432번으로 접속 |
| 사용자 / 비밀번호 | billing / (`.env`에 직접 정함) | 비밀번호는 문서·코드에 쓰지 않는다 |
| DB | billing_check_dev(개발용), billing_check_test(테스트용) | 테스트가 개발 데이터를 지우지 않도록 분리 |
| 데이터 저장 위치 | Docker 볼륨 | OneDrive 밖에 저장되어 동기화 문제가 없다 |

주요 명령 (S5에서 `docker-compose.yml`을 만든 뒤):

```powershell
docker compose up -d
```

```powershell
docker compose ps
```

```powershell
docker exec -it billing_check_db psql -U billing -d billing_check_dev
```

```powershell
docker compose down -v
```

- `up -d`: DB를 백그라운드로 켠다 / `ps`: 켜져 있는지 확인 / `exec … psql`: DB에 직접 SQL을 입력하는 창을 연다 / `down -v`: DB를 끄고 **데이터까지 삭제**한다(초기화할 때만 사용).
- Docker Desktop이 켜져 있어야 명령이 동작합니다.
- 표를 눈으로 보려면 **DBeaver**(무료)나 **pgAdmin**을 설치해 localhost:5432로 접속합니다.

**대안: 설치형** — Docker가 어렵다면 PostgreSQL 공식 Windows 설치 파일로 설치하고(pgAdmin 포함), 포트 5432와 같은 사용자·DB 이름을 씁니다. 나머지 계획은 동일합니다.

### 4.5 환경변수 관리

| 파일 | 내용 | Git |
|---|---|---|
| `.env` | 실제 접속 정보: `DATABASE_URL`, `TEST_DATABASE_URL`, `POSTGRES_PASSWORD` | **올리지 않음** (`.gitignore`) |
| `.env.example` | 같은 항목, 값은 예시(`비밀번호를_입력하세요`) | 올림 |
| `config/generation.toml` | 시드, 기준일, 건수 (비밀 아님) | 올림 |

`config.py`가 `.env`를 읽어 다른 모듈에 넘겨줍니다. 코드 안에 비밀번호를 직접 쓰지 않습니다.

### 4.6 Git 브랜치 및 파일 관리

- 저장소는 `billing_check/` 안에서만 만든다(`git init`은 S0에서 **승인 후**).
- **브랜치 전략**(초보자용으로 단순하게)
  - `main`: 승인된 결과만 있는 브랜치
  - `step/S02-calculator`처럼 **단계마다 브랜치 1개** → 단계 승인 후 `main`에 합친다
- **커밋·push는 매번 승인받은 뒤에만** 한다. GitHub 원격 저장소 연결과 공개 여부도 별도로 승인받는다.
- `.gitignore`에 넣을 것: `.venv/`, `.env`, `output/`, `__pycache__/`, `*.pyc`, `.pytest_cache/`
- `output/`을 올리지 않는 이유: 시드와 생성기만 있으면 언제든 똑같이 다시 만들 수 있다. 대신 README에 재생성 명령을 적는다.

---

## STEP 5. 테스트 및 품질 관리

### 5.1 단위 테스트 vs 통합 테스트

| 구분 | 단위 테스트 (`tests/unit/`) | 통합 테스트 (`tests/integration/`) |
|---|---|---|
| 대상 | 함수 하나 | 여러 모듈 + DB |
| DB | 사용 안 함 | 테스트용 DB(`billing_check_test`) |
| 데이터 | 손으로 만든 작은 표(2~5행) | 생성기로 만든 전체 데이터 |
| 속도 | 수 초 | 수십 초 ~ 1분 |
| 언제 실행 | 코드를 고칠 때마다 | 단계 완료 시, 승인 요청 전 |
| 실행 명령 | `pytest tests/unit` | `pytest tests/integration` |

### 5.2 검증 항목별 테스트 계획

| 검증 항목 | 단위 테스트 | 통합 테스트 | 설계서 기준 | 단계 |
|---|---|---|---|---|
| 청구 금액 계산 정확성 | 손 계산 예시 7개, 경계값(사용량 0, = 무료 제공량, 할인 0%) | NORMAL 청구서 1,172건 재계산 = 청구액 | T13~T16 | S2, S4 |
| 사용량·요율 검증 | 유효 요율 찾기(7월 R005, 8월 R006), R01·R02 규칙에 정상 1건/오류 1건 | R01 8건, R02 6건 모두 탐지, 금액 일치 | T11, R01·R02 | S2, S7 |
| 중복 청구 탐지 | 같은 항목 2줄 → 1건, 다른 항목 3줄 → 0건 | R03 5건 탐지, 정상 오탐 0 | 3.9, R03 | S7 |
| 결제 대사 정확성 | 상태 5종, 납부기한 = 기준일, 분할 납부, 실패 후 재시도 | R05 8건·R06 6건 탐지, NORMAL 기한 경과 건 모두 PAID | 3.7, T17 | S6, S7 |
| 오류 유형별 탐지 정확도 | 채점 지표 계산 함수(가짜 결과로) | 전체 파이프라인 후 R01~R06 재현율·정밀도 100% | 6.5 | S8, S12 |
| 정상 데이터 오탐률 | 규칙별 정상 예시에서 0건 | NORMAL 1,172건 중 ERROR 0건, R07 경고 0건 | 6.5 | S8, S12 |
| 정정 전후 금액 추적 | 전후 금액 계산, 두 번째 정정의 기준 금액, 부호 | 이의제기 → 정정 → 승인 후 금액 사슬 확인 | 3.8 | S10 |
| 원본 데이터 보존 | 서비스 코드에 UPDATE·DELETE 없음(정적 검사) | 탐지·정정 실행 전후 원본 테이블 해시 동일 | T21 | S10, S12 |
| 처리 이력 관리 | 허용·금지 상태 전이 | 상태 변경 횟수 = 이력 행 수, 시간 순서, 승인자 ≠ 요청자 | T05, 1.2 ⑬ | S9, S10 |
| 탐지-정답 분리 | import 검사(아키텍처 테스트) | 앱 DB에 gt 테이블 없음 | T22 | S7 |
| 재현성 | 같은 시드 → 같은 데이터 | — | T19 | S3 |

### 5.3 품질 관리 습관

- 단계를 끝낼 때마다 `pytest` **전체**를 실행한다. 새 기능이 예전 기능을 망가뜨리지 않았는지 확인하기 위해서다.
- 버그를 찾으면 먼저 그 버그를 재현하는 테스트를 만들고, 그다음 고친다.
- `docs/review_log.md`에 단계별 테스트 결과(통과 수, 실패 원인과 해결)를 남긴다. 그대로 면접 소재가 된다.

---

## STEP 6. 포트폴리오 및 면접 설명

### 6.1 말하는 틀

모든 설명은 **"업무 문제 → 내가 한 것 → 결과(숫자)"** 순서로 합니다. 예를 들면 "Python, PostgreSQL을 썼다"가 아니라 "고객 문의마다 수작업으로 대조하던 일을 원천 데이터 재계산으로 자동화했고, 주입한 오류 38건을 원 단위까지 모두 찾았다"처럼 말합니다.

### 6.2 단계별 설명 포인트

| 단계 | 보여주는 역량 | 내가 한 것 (이렇게 말한다) |
|---|---|---|
| 데이터 설계 | 빌링 구조 이해, DB 설계 | "청구서를 합계만 두면 원인을 못 찾기 때문에 **항목 단위로 나누고 청구 당시 값을 스냅샷으로** 남겼습니다. 단가가 달랐는지 사용량이 달랐는지를 컬럼 하나로 특정할 수 있습니다." |
| S2 계산 엔진 | 계약 요율 기반 계산 | "할인 후 부가세, 원 미만 버림을 **청구서 단위로 한 번만** 적용했습니다. 항목별 차액에 1.1을 곱하면 131,026.5원이 나오지만 실제 정정액은 131,027원이라, 정정 시에는 청구서 전체를 다시 계산합니다." |
| S3 데이터 생성 | 업무 시나리오 설계 | "요율 인하 미반영, 사용량 중복 적재처럼 **실무에서 실제로 일어나는 원인**을 골라 주입했고, 정답은 앱과 분리해 채점에만 썼습니다." |
| S4·S5 무결성·DB | SQL, DB 설계 | "PK·FK·CHECK 제약으로 DB가 규칙을 강제하게 했습니다. 다만 중복 청구를 재현하려고 청구 상세에는 **일부러 고유 제약을 걸지 않았고**, 이를 탐지 규칙으로 잡았습니다." |
| S6 대사 | 정산·데이터 대사 | "실패·취소 결제를 빼고 합산해 완납·대기·미결제·부족·초과 5가지로 판정했습니다. **미납과 청구 오류는 처리 방법이 다르기 때문에** 정정 대상에서 분리했습니다." |
| S7 탐지 | 오류 탐지·원인 분석 | "규칙 7개를 만들었고, 그중 과소 청구는 고객이 문의하지 않는 오류라 **시스템이 먼저 찾아야** 했습니다. 중복 청구는 항목별 비교로는 안 잡혀서 개수를 세는 규칙을 따로 만들었습니다." |
| S8 평가 | 검증·품질 관리 | "정답 데이터로 채점해 유형별 재현율·정밀도, 정상 청구 1,172건의 오탐률을 측정했습니다. 처음에 놓친 건은 원인을 추적해 고쳤습니다." ← 실제 겪은 버그로 채운다 |
| S9·S10 이의제기·정정 | 정정 처리·이력 관리 | "원본 청구서는 절대 수정하지 않고 정정을 별도 테이블에 쌓았습니다. 요청자와 승인자를 분리했고, 상태가 바뀔 때마다 이력을 남겨 **언제 누가 왜 바꿨는지** 추적할 수 있습니다." |
| S11 대시보드 | 업무 프로세스 자동화 | "탐지 → 근거 확인 → 이의제기 진단 → 정정 요청 → 승인까지 한 화면 흐름으로 묶었습니다. 정상 청구 문의에는 사용량 증가 근거를 자동으로 보여줍니다." |

### 6.3 면접 예상 질문 (S13까지 답을 직접 준비)

1. 할인과 부가세 중 무엇을 먼저 적용했고, 왜 그런가요?
2. 정정 금액을 항목별 차액으로 계산하지 않은 이유는 무엇인가요?
3. 청구 오류와 미결제를 왜 다르게 처리했나요?
4. 비정상 청구 증가가 꼭 오류인가요? 어떻게 구분했나요?
5. 탐지 로직이 정답 데이터를 보지 않는다는 것을 어떻게 보장했나요?
6. 원본 청구 데이터를 보존해야 하는 이유는 무엇인가요?
7. 실무에서 오류율이 6.24%나 되나요? (→ 테스트용 주입 비율이라고 설명)
8. 이 시스템을 실제 회사에 적용한다면 무엇을 더 해야 하나요? (→ 일할 계산, 구간 요금, 세금계산서, 권한 관리)

### 6.4 역량 ↔ 증거 매핑

| 보여줄 역량 | 증거 (포트폴리오에서 가리킬 곳) |
|---|---|
| 빌링·청구 구조 이해 | 데이터 설계서 STEP 1, ERD, 청구 상세 스냅샷 설계 |
| 계약 요율 기반 계산 | `billing/calculator.py`, 손 계산 예시 7개 테스트 |
| 정산·데이터 대사 | `reconciliation/`, 판정표, (P1) SQL 교차 검증 |
| 오류 탐지·원인 분석 | `detection/rules/`, 고객 제공 근거 문장, 채점 결과표 |
| 정정·이력 관리 | `corrections/`, `status_history`, 원본 불변 테스트 |
| SQL·DB 설계 | `sql/01_schema.sql`, 제약 조건 설명, `sql/analysis/` |
| 업무 프로세스 자동화 | 대시보드 시연 3분 시나리오, 명령 몇 줄로 끝나는 전체 파이프라인 |

---

## 7. MVP와 추가 기능

### 7.1 우선순위

| 우선순위 | 기능 | 왜 이 순위인가 |
|---|---|---|
| **P0 (MVP, 필수)** | 계산 엔진, 데이터 생성기, 무결성 검증, PostgreSQL 적재, 대사 엔진, 탐지 R01~R07, 평가 리포트(명령줄), 이의제기 관리, 정정·승인·이력, 대시보드 4화면, 통합 테스트, README | 세 가지 핵심 질문(재계산·원인 추적·이력 보존)에 답하고, 결과를 숫자로 증명하는 최소 구성 |
| **P1 (강력 권장)** | ① 대시보드 평가 화면 ② SQL 교차 검증(대사 판정을 SQL 뷰로도 구현) ③ 원본 테이블 UPDATE·DELETE를 막는 DB 트리거 ④ FastAPI(서비스 함수를 API로 노출, 대시보드가 API 호출) ⑤ 면접용 분석 SQL 5개 | 완성도와 SQL·백엔드 역량을 높인다. ①~③은 작고 효과가 커서 먼저 한다 |
| **P2 (여유 있을 때)** | 외부 CSV 업로드, 로그인과 역할 권한, 고객용 화면, GitHub Actions 자동 테스트, 앱 전체 Docker화, 배포 | 직무 역량보다는 일반 개발 역량. 시간이 남을 때만 |
| **범위 밖** | 일할 계산, 구간 요금, 세금계산서, 독촉·환불 실행, 다중 통화 | 데이터 설계서 8장. 면접에서 "확장 계획"으로 말한다 |

### 7.2 일정 추정

**가정**: 혼자 개발, **주 20시간**(하루 3~4시간, 주 5~6일), Python 기초 문법은 알고 DB·테스트는 처음 배우는 수준. 시간에는 학습, 디버깅, 단계별 검토 대기가 포함됩니다.

| 단계 | 예상 시간 | 누적(최소~최대) |
|---|---|---|
| S0 개발 환경 | 6~10h | 6~10h |
| S1 공통 기반 | 3~5h | 9~15h |
| S2 계산 엔진 | 10~16h | 19~31h |
| S3 데이터 생성 | 30~45h | 49~76h |
| S4 무결성 검증 | 12~18h | 61~94h |
| S5 PostgreSQL·DB | 18~28h | 79~122h |
| S6 대사 엔진 | 8~12h | 87~134h |
| S7 탐지 엔진 | 25~35h | 112~169h |
| S8 평가 | 10~15h | 122~184h |
| S9 이의제기 | 10~15h | 132~199h |
| S10 정정·이력 | 15~22h | 147~221h |
| S11 대시보드 | 25~35h | 172~256h |
| S12 통합 테스트 | 10~15h | 182~271h |
| S13 문서화 | 15~20h | 197~291h |
| 예비 시간(+25%) | 49~73h | **246~364h** |

| 범위 | 총 시간 | 주 20시간 기준 | 주 30시간 기준 |
|---|---|---|---|
| **MVP (P0)** | 246~364h | **약 12~18주 (3~4.5개월)** | 약 8~12주 |
| P1 추가 | +40~60h | +2~3주 | +1.5~2주 |

> **예비 시간을 25% 넣은 이유**: 초보자는 환경 설정(특히 DB 접속, 경로, 가상환경)에서 예상보다 오래 막히는 일이 많습니다. 이 시간을 빼고 계획하면 중반에 일정이 무너집니다.

**중간 점검 지점**: S5(DB 구축)가 끝났을 때 실제 걸린 시간과 계획을 비교하고 남은 일정을 다시 잡습니다. S8에서 채점 결과가 나오면 그 자체로 "보여줄 수 있는 결과물"이 생기므로, 일정이 밀리면 S9~S11 범위를 줄이는 결정을 이 시점에 합니다.

---

## 8. 승인 요청 사항

이 계획서가 승인되기 전에는 S0(환경 준비)을 포함해 어떤 작업도 시작하지 않습니다.

1. **구현 순서 변경 D1~D4**: 계산 엔진을 먼저, DB는 데이터 검증 뒤, 평가 모듈을 별도 단계로, FastAPI는 P1로 미루는 것에 동의하시나요?
2. **PostgreSQL 실행 방식 D5**: Docker(권장) / 설치형 중 무엇으로 할까요?
3. **폴더·Git D6**: `BILLFLOW/billing_check/`에 새로 만들고, 설계 문서 두 개를 그 안의 `docs/`로 옮기고, Git 저장소는 그 폴더에만 만드는 방식이 괜찮으신가요?
4. **Python 3.13**(python.org 설치판) 사용에 동의하시나요?
5. **일정 가정**: 주 20시간 기준이 맞나요? 실제 투입 가능한 시간을 알려 주시면 일정을 다시 계산합니다.
6. **MVP 범위**(7.1의 P0)가 충분한가요? 빼거나 더할 기능이 있나요?
