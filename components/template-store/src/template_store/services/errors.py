"""Machine-readable errors for template operations.

Bulk results carry an ``error_code`` so callers branch on the code, not the
message. A ``TemplateError`` names its code (and, where one code covers many
rules, the rule that failed, as ``details.rule``). It is a ``ValueError`` so
every existing handler keeps catching it, and its message is the same text a
plain ``ValueError`` would have carried.

Codes raised here: ``validation_failed``, ``not_found``, ``already_exists``,
``reference_violation``, ``cross_namespace_reference``,
``identity_fields_immutable``, ``immutable_property``, ``invalid_state`` and
``invalid_request``. A ``RegistryUnavailableError`` reaching a bulk item is the
dependency that went silent, not a fault of the item: it reports
``registry_error`` with ``details.rule: registry_unavailable``, the same fields
document-store stamps for it. The reference gates hand it back unaltered for
that reason — wrapped in a ``TemplateError`` it is no longer the outage the
batch is supposed to latch, and reads as this item's own refusal. A permission
read that could not be answered is the one check that reports it as
``details.rule: unreachable``, on the item alone. Any other ``ValueError``
reaching a bulk handler is reported as ``invalid_request`` and any other
exception as ``internal_error``, so no error item is ever without a code.
"""

from typing import Any

from wip_auth.registry_client import RegistryUnavailableError


class TemplateError(ValueError):
    """A template operation refused for a reason callers can branch on."""

    def __init__(self, message: str, code: str, rule: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] | None = {"rule": rule} if rule else None


class TemplateUnresolvable(TemplateError):
    """A template whose inheritance chain cannot be resolved.

    Serving the child's own fields instead would hand callers a partial
    schema that looks complete, so resolving reads refuse with this.
    ``details.rule`` says why (see ``InheritanceError``). The stored template
    stays readable through the raw routes.
    """

    def __init__(self, message: str, rule: str) -> None:
        super().__init__(message, "inheritance_unresolved", rule=rule)


def error_fields(exc: Exception) -> dict[str, Any]:
    """The error, error_code and details of a per-item bulk result for ``exc``."""
    if isinstance(exc, TemplateError):
        return {"error": str(exc), "error_code": exc.code, "details": exc.details}
    if isinstance(exc, RegistryUnavailableError):
        # A Registry that did not answer is an outage, never the item's fault
        # and never a miss: it is named as one, with the rule that says so, so
        # a caller can tell it from a Registry that refused.
        return {
            "error": str(exc),
            "error_code": "registry_error",
            "details": {"rule": "registry_unavailable"},
        }
    if isinstance(exc, ValueError):
        return {"error": str(exc), "error_code": "invalid_request"}
    # Not a refusal of the request: a fault on the server's side.
    return {"error": str(exc), "error_code": "internal_error"}
