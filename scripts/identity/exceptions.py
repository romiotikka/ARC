class IdentityError(Exception):
    """Base exception for Identity Layer failures."""


class IdentityResolutionError(IdentityError):
    """Raised when an identity cannot be resolved safely."""


class ManualReviewRequired(IdentityResolutionError):
    """Raised when available evidence is insufficient for a safe match."""

    def __init__(
        self,
        message: str,
        details: dict[str, object] | None = None,
        *,
        reason_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.details = dict(details or {})
        if reason_code is not None:
            self.details["reason_code"] = reason_code
        self.details.setdefault("reason_code", "review")

    @property
    def reason_code(self) -> str:
        """Machine-readable review category; never parse the message text."""
        return str(self.details.get("reason_code") or "review")


class ProviderError(IdentityError):
    """Base exception for identity-provider failures."""


class ProviderCoverageError(ProviderError):
    """Raised when a provider rejects a request because coverage is unavailable."""


class ProviderNotImplementedError(ProviderError, NotImplementedError):
    """Raised by provider stubs before their integration is implemented."""
