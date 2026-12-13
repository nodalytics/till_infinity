from __future__ import annotations


class DerivNotSentError(ConnectionError):
    """The request never left this process: safe to treat as not placed."""


class DerivNoReplyError(TimeoutError):
    """The request was sent and no reply came. For a `buy`, the contract may exist."""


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


class DerivRequestError(RuntimeError):
    """The socket answered with an `error`: the venue refused, with its own code."""

    def __init__(self, msg_type: str, error: dict) -> None:
        super().__init__(f"{msg_type}: {error.get('code', '-')}: {error.get('message', error)}")
        self.msg_type = msg_type
        self.code = error.get("code")
        self.message = error.get("message")
