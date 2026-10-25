from __future__ import annotations


class CodeAgentError(Exception):
    """Root of every domain error raised by the service."""


class ConfigurationError(CodeAgentError):
    pass


class WebhookSignatureError(CodeAgentError):
    pass


class GitHubAuthError(CodeAgentError):
    pass


class AuthError(CodeAgentError):
    """A user sign-in failed: OAuth exchange, identity lookup or session handling."""


class GitHubAPIError(CodeAgentError):
    pass


class RepoNotFoundError(CodeAgentError):
    pass


class RepoNotIndexedError(CodeAgentError):
    pass


class CloneError(CodeAgentError):
    pass


class ParseError(CodeAgentError):
    pass


class EmbeddingError(CodeAgentError):
    pass


class VectorStoreError(CodeAgentError):
    pass


class GraphStoreError(CodeAgentError):
    pass


class DatabaseError(CodeAgentError):
    pass


class LLMError(CodeAgentError):
    pass


class LLMRateLimitError(LLMError):
    pass
