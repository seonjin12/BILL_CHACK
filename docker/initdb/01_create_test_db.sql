-- 컨테이너를 처음 만들 때(볼륨이 비어 있을 때) 한 번만 실행된다.
-- 테스트용 DB를 개발용 DB와 분리한다: 통합 테스트는 이 DB만 지우고 다시 만든다.
CREATE DATABASE billing_check_test OWNER billing;
