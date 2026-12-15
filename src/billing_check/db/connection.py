"""DB 접속 (S5). 접속 주소는 .env에서만 읽는다 — 코드에 비밀번호를 쓰지 않는다.

안전장치(결정 B8): 이 프로젝트의 명령·테스트는 DB 이름이 `_dev` 또는 `_test`로 끝날 때만 접속한다.
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

import psycopg

from billing_check.config import ConfigError, load_database_settings

Target = Literal["dev", "test"]
SAFE_SUFFIXES = ("_dev", "_test")


class UnsafeDatabaseError(RuntimeError):
    """개발·테스트용이 아닌 DB에 접속하려 할 때."""


def psycopg_url(url: str) -> str:
    """SQLAlchemy 형식(postgresql+psycopg://)을 psycopg가 받는 형식(postgresql://)으로."""
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def database_name(url: str) -> str:
    return urlsplit(psycopg_url(url)).path.lstrip("/")


def check_safe(url: str, expected: Target | None = None) -> None:
    name = database_name(url)
    if not name.endswith(SAFE_SUFFIXES):
        raise UnsafeDatabaseError(f"DB 이름 '{name}'이(가) _dev·_test로 끝나지 않습니다. 이 프로젝트는 그런 DB에 접속하지 않습니다.")
    if expected and not name.endswith(f"_{expected}"):
        raise UnsafeDatabaseError(f"{expected}용 접속 주소인데 DB 이름이 '{name}'입니다. .env를 확인하세요.")


def url_for(target: Target) -> str:
    settings = load_database_settings()
    url = settings.database_url if target == "dev" else settings.test_database_url
    check_safe(url, target)
    return url


def connect(target: Target, *, autocommit: bool = True) -> psycopg.Connection:
    """기본은 자동 커밋. 여러 문장을 묶을 때는 `with conn.transaction():`으로 명시한다(적재·초기화)."""
    return psycopg.connect(psycopg_url(url_for(target)), autocommit=autocommit, connect_timeout=5)


def is_reachable(target: Target) -> tuple[bool, str]:
    """접속 가능 여부와 이유 (통합 테스트를 건너뛸지 정할 때 쓴다)."""
    try:
        with psycopg.connect(psycopg_url(url_for(target)), connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True, ""
    except UnsafeDatabaseError as exc:
        return False, str(exc)
    except (psycopg.Error, ConfigError, OSError) as exc:  # 컨테이너 꺼짐, 비밀번호 불일치, .env 없음 등
        return False, f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
