"""User-facing errors for missing or unavailable subsystems.

Each error subclass carries an actionable message — the caller (CLI or
HTTP handler) can print ``str(exc)`` directly to surface remediation steps.
"""

from __future__ import annotations


class A2XRegistryError(RuntimeError):
    """Base class for library-level user-facing errors."""


class VectorSearchUnavailableError(A2XRegistryError):
    """Embedding model failed to load — vector search is unavailable.

    Raised when :class:`~a2x_registry.vector.utils.embedding.EmbeddingModel`
    cannot instantiate the underlying SentenceTransformer (typically because
    the HuggingFace model download is blocked by regional restrictions, or
    the model has never been cached and this host is offline).
    """


class LLMNotConfiguredError(A2XRegistryError):
    """LLM API key config is missing or invalid — A2X build/search unavailable.

    Raised when :class:`~a2x_registry.common.llm_client.LLMClient` cannot
    locate, parse, or find any usable provider in ``llm_apikey.json``.
    """


class TaxonomyUnavailableError(A2XRegistryError, ValueError):
    """A2X search needs a taxonomy that is missing or out of date.

    ``reason`` is a stable machine-readable code the HTTP layer maps to a
    409 response body:

      - ``not_built`` — the dataset has no usable taxonomy (never built, or
        build output is incomplete)
      - ``outdated``  — services changed since the last build; a rebuild is
        required before search can use the tree

    Subclasses ``ValueError`` as well so callers of the Python API that
    already catch ``ValueError`` keep working.
    """

    def __init__(self, dataset: str, reason: str, detail: str):
        self.dataset = dataset
        self.reason = reason
        super().__init__(detail)


class FeatureNotInstalledError(A2XRegistryError):
    """A heavy backend feature was hit but its optional extras are not installed.

    Carries ``feature`` (logical capability name) and ``extras`` (the pip
    extras key) so the FastAPI exception handler can render a structured
    503 body. ``str(exc)`` is a copy-pasteable install command.
    """

    def __init__(self, feature: str, extras: str):
        self.feature = feature
        self.extras = extras
        super().__init__(
            f"This endpoint requires '{feature}', which is not installed. "
            f"Run: pip install 'a2x-registry[{extras}]' and restart the backend."
        )
