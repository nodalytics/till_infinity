from __future__ import annotations


class DerivHttpError(Exception):
    def __init__(self, status: int, code: str | None, message: str, path: str) -> None:
        super().__init__(f"[{status}] {code or '-'} on {path}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.path = path


class DerivAuthError(DerivHttpError):
    pass


class DerivRateLimitError(DerivHttpError):
    pass


def should_retry(exc: BaseException) -> bool:
    if isinstance(exc, DerivRateLimitError):
        return True
    if isinstance(exc, DerivHttpError):
        return 500 <= exc.status < 600
    return False
