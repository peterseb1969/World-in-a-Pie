"""
Dependency Service for Template Store.

Checks what depends on a template before allowing deactivation.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable, Collection
from typing import Literal, cast

import httpx
from beanie.odm.enums import SortDirection
from pydantic import BaseModel, Field

from wip_auth import DOCUMENT_STORE_KEY, service_api_key

from ..models.template import Template
from .errors import TemplateError
from .inheritance_service import InheritanceService


class TemplateDependencies(BaseModel):
    """Dependencies of a template."""

    template_id: str
    template_value: str

    # Templates that extend this one
    child_template_count: int = Field(
        default=0,
        description=(
            "Active templates that extend this one, counted over the namespaces "
            "counts_scope names: every namespace under 'all', only the namespaces "
            "the caller can read under 'readable'. It can be larger than "
            "len(child_templates): only 10 children are ever named, and under 'all' "
            "a child in a namespace the caller cannot read is counted but not named."
        ),
    )
    child_templates: list[dict] = Field(
        default_factory=list,
        description=(
            "At most 10 of the templates counted in child_template_count, each "
            "with template_id, value and label. Only children in namespaces the "
            "caller can read are named, whatever counts_scope says."
        ),
    )

    # Documents that use this template
    document_count: int = 0

    # Summary. When the document count could not be established
    # (document_count -1), whether anything depends on the template is unknown
    # (None) and it cannot be deactivated: a delete is refused until the count
    # is known.
    has_dependencies: bool | None = False
    can_deactivate: bool = True
    warning_message: str | None = None

    counts_scope: Literal["all", "readable"] = Field(
        default="all",
        description=(
            "What the counts cover. 'all': every namespace, the counts a "
            "deactivation is judged by; a caller who may deactivate the template "
            "(write on its namespace) gets these. 'readable': only the namespaces "
            "the caller can read, for any other caller; can_deactivate is then "
            "false, since that caller cannot deactivate the template."
        ),
    )


class DependencyService:
    """Service to check dependencies before deactivation."""

    # Document Store configuration (from environment)
    DOCUMENT_STORE_URL = os.getenv("DOCUMENT_STORE_URL", "http://localhost:8004")

    @classmethod
    async def check_template_dependencies(
        cls,
        template_id: str,
        *,
        visible: Callable[[str], Awaitable[bool]] | None = None,
        counted_in: Collection[str] | None = None,
    ) -> TemplateDependencies:
        """
        Check all dependencies of a template.

        With neither argument, every dependent is counted and named: what the
        delete guards judge by. ``visible`` answers whether the caller can read
        a namespace; a child template is named only in a namespace it admits.
        ``counted_in`` limits the counts to the namespaces it lists, for a
        caller who may not deactivate the template: child templates among those
        visible, documents in each listed namespace ``visible`` admits (it
        admits all of them when ``visible`` is absent). Without ``counted_in``
        the counts cover every namespace.

        Returns:
            TemplateDependencies with counts and details
        """
        # Get template info
        # Get latest version (template_id is stable across versions)
        results = await Template.find(Template.template_id == template_id).sort([("version", SortDirection.DESCENDING)]).limit(1).to_list()
        template = results[0] if results else None
        if not template:
            raise TemplateError(f"Template {template_id} not found", "not_found")

        result = TemplateDependencies(
            template_id=template_id,
            template_value=template.value
        )

        # Child templates still in use (an active version extends this one):
        # every one counted where the counts cover every namespace, the visible
        # ones where they cover the caller's; named only when visible.
        children = await InheritanceService.get_children(template_id, active_only=True)
        shown = await cls._visible_children(children, visible)
        if counted_in is not None:
            result.counts_scope = "readable"
        result.child_template_count = len(children if counted_in is None else shown)
        result.child_templates = [
            {"template_id": c.template_id, "value": c.value, "label": c.label}
            for c in shown[:10]  # Limit to first 10
        ]

        # Documents, over the namespaces the counts cover. The reason says why
        # an unknown count stayed unknown.
        result.document_count, unknown_reason = await cls._count_documents(
            template_id, visible=visible, counted_in=counted_in,
        )

        # Calculate summary; an unknown count is not "no documents"
        result.has_dependencies = (
            None if result.document_count == -1 and result.child_template_count == 0
            else result.child_template_count > 0 or result.document_count > 0
        )

        # Build warning message
        warnings = []
        if result.child_template_count > 0:
            warnings.append(f"{result.child_template_count} template(s) extend this template")
        if result.document_count > 0:
            warnings.append(f"{result.document_count} document(s) use this template")
        elif unknown_reason:
            warnings.append(unknown_reason)

        if warnings:
            # With has_dependencies None (unknown count, no children counted)
            # nothing was established: say so instead of claiming dependencies.
            lead = (
                "Whether this template has dependencies could not be established: "
                if result.has_dependencies is None
                else "This template has dependencies: "
            )
            result.warning_message = lead + ", ".join(warnings)

        # Can only deactivate with no active children (documents can remain,
        # with force) and a document count that was actually taken. Counts
        # limited to the caller's namespaces cannot tell (a dependent outside
        # them would still refuse it), and that caller may not deactivate it.
        result.can_deactivate = (
            counted_in is None
            and result.child_template_count == 0 and result.document_count != -1
        )

        return result

    @classmethod
    async def _admitted_namespaces(
        cls, namespaces: Collection[str], visible: Callable[[str], Awaitable[bool]] | None,
    ) -> list[str]:
        """The namespaces ``visible`` admits (all of them without it), each
        asked once and all at once.

        This is where ``visible`` is awaited for the counts: it raises 503 when
        the Registry gives no answer, and that outage must reach the caller as
        one instead of being taken for a Document Store that did not reply.
        """
        listed = list(dict.fromkeys(namespaces))
        if visible is None:
            return listed
        answers = await asyncio.gather(*(visible(ns) for ns in listed))
        return [ns for ns, admitted in zip(listed, answers, strict=True) if admitted]

    @classmethod
    async def _visible_children(
        cls, children: list[Template], visible: Callable[[str], Awaitable[bool]] | None,
    ) -> list[Template]:
        """The children in namespaces ``visible`` admits (all without it),
        each namespace asked once, and all of them at once."""
        if visible is None:
            return children
        admitted = set(await cls._admitted_namespaces([c.namespace for c in children], visible))
        return [c for c in children if c.namespace in admitted]

    @classmethod
    async def _count_documents(
        cls, template_id: str, *,
        visible: Callable[[str], Awaitable[bool]] | None,
        counted_in: Collection[str] | None,
    ) -> tuple[int, str | None]:
        """How many active documents use this template, and why the count is
        unknown (-1) when it cannot be given.

        Over every namespace when ``counted_in`` is absent — what a
        deactivation is judged by — and otherwise over the namespaces it lists
        that ``visible`` admits. That cross-check matters: the accessible-
        namespaces list and ``can_read`` are two caches of their own, so the one
        the count comes from is judged by the one the names are filtered by.
        A ``counted_in`` naming no namespace stays unknown too: nothing was
        listed, so no read check ran and no count could be taken. An admitted
        set that comes out empty counts nothing, and is not "no documents": the
        door that passes ``counted_in`` has already read-gated this template's
        own namespace, so an empty set means the two sources disagree about
        what the caller can read, not that there is nothing to count.
        """
        if counted_in is None:
            try:
                return await cls._get_document_count(template_id), None
            except Exception:
                return -1, "Could not check document count (Document Store unavailable)"

        listed = list(dict.fromkeys(counted_in))
        if not listed:
            # No namespace was ever listed, so no read check ran: the reason
            # must not blame one.
            return -1, (
                "Could not check document count (the caller's accessible-namespace "
                "list named no namespace)"
            )
        namespaces = await cls._admitted_namespaces(listed, visible)
        if not namespaces:
            return -1, (
                "Could not check document count (no listed namespace passed the read check)"
            )
        count, unreachable = await cls._document_count_in_scope(template_id, namespaces)
        if unreachable:
            return -1, (
                f"Could not count documents in namespace(s) {', '.join(unreachable)} "
                "(Document Store did not answer)"
            )
        return count, None

    @classmethod
    async def _document_count_in_scope(
        cls, template_id: str, readable: Collection[str],
    ) -> tuple[int, list[str]]:
        """Active documents using this template, summed over ``readable``'s
        namespaces, every one asked at once. Documents can use a template of
        another namespace, so each namespace's own are counted, never the
        others'.

        Returns the sum and the namespaces that did not answer. One missing
        namespace leaves the total unknown (-1), since a partial sum would
        understate what depends on the template; the names say which counts
        could not be taken.
        """
        namespaces = list(dict.fromkeys(readable))
        answers = await asyncio.gather(
            *(cls._get_document_count(template_id, namespace=ns) for ns in namespaces),
            return_exceptions=True,
        )
        counts: list[int] = []
        unreachable: list[str] = []
        for ns, answer in zip(namespaces, answers, strict=True):
            if isinstance(answer, BaseException):
                unreachable.append(ns)
            else:
                counts.append(answer)
        return (-1, unreachable) if unreachable else (sum(counts), [])

    @classmethod
    async def hard_delete_document_rows(cls, template_id: str) -> int:
        """Document rows of ANY status that reference this template.

        The count a hard-delete is judged by: archived and inactive rows carry
        the template_id too, and are orphaned just the same when the template
        disappears. Raises when the count cannot be established — the caller
        must refuse an irreversible delete on "unknown", never treat it as 0.
        """
        return await cls._get_document_count(template_id, all_statuses=True)

    @classmethod
    async def active_documents_on_version(cls, template_id: str, version: int) -> int:
        """Active documents whose current version is pinned to this template version.

        The count a soft delete of one version is judged by. A document has at
        most one active row, so these are the documents still on the version,
        not ones migrated away (their superseded rows keep resolving against
        an inactive version). Raises when the count cannot be established.
        """
        return await cls._get_document_count(template_id, template_version=version)

    @classmethod
    async def _get_document_count(
        cls, template_id: str, *, all_statuses: bool = False, template_version: int | None = None,
        namespace: str | None = None,
    ) -> int:
        """Count document rows using this template, from Document Store (in
        ``namespace`` only, when given).

        Active rows only, unless `all_statuses`. Raises on a transport failure
        AND on any non-200 answer: an auth, routing or server error is an
        unknown count, and reporting it as 0 would make every guard built on
        this count fail open.
        """
        params: dict[str, str | int] = {"template_id": template_id, "page_size": 1}
        if not all_statuses:
            params["status"] = "active"
        if template_version is not None:
            params["template_version"] = template_version
        if namespace is not None:
            params["namespace"] = namespace
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{cls.DOCUMENT_STORE_URL}/api/document-store/documents",
                params=params,
                headers={"X-API-Key": service_api_key(*DOCUMENT_STORE_KEY)},
            )
        if response.status_code != 200:
            raise RuntimeError(
                f"Document Store answered {response.status_code}: {response.text[:200]}"
            )
        return cast(int, response.json().get("total", 0))
