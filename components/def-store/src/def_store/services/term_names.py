"""The unified term-name model: normalization, validation, projections.

A term is a code (`value`) plus a set of names (`TermName`). The API edge
still accepts the legacy `aliases` (plain strings) and `translations`
(language + label) shapes; this module folds them into names on the way in
and derives them back on the way out. Each legacy field maps to a disjoint
partition of the names list:

- in: legacy aliases become names with type=None and language=None;
  legacy translations become names with a language and type=None
- out: `aliases` lists EVERY name's value (typed and language names
  included, so a legacy reader sees everything a term resolves by);
  `translations` lists the language-bearing, untyped names
- the two directions are not inverses: a legacy client that reads `aliases`
  and writes them back submits typed names' values again as untyped names,
  which validation refuses as duplicates — write `names` instead
"""

import logging

from ..models.term import TermName, TermTranslation

logger = logging.getLogger(__name__)

# Value of the system terminology that defines valid name types.
NAME_TYPES_TERMINOLOGY_VALUE = "_NAME_TYPES"


class TermNameError(ValueError):
    """A names list that violates the naming rules (loud, per-term)."""


def normalize_names(
    names: list[TermName] | None,
    aliases: list[str] | None = None,
    translations: list[TermTranslation] | None = None,
) -> list[TermName]:
    """Fold structured names and legacy shapes into one names list.

    Plain-string aliases become untyped names; translations become
    language-bearing names carrying their description. Order is preserved:
    structured names first, then aliases, then translations.
    """
    result: list[TermName] = list(names or [])
    for alias in aliases or []:
        result.append(TermName(value=alias))
    for tr in translations or []:
        result.append(TermName(
            value=tr.label,
            language=tr.language,
            description=tr.description,
        ))
    return result


def validate_names(
    names: list[TermName],
    term_value: str,
    valid_types: dict[str, str],
) -> None:
    """Enforce the naming rules on a final (normalized) names list.

    Raises TermNameError on: empty name value, a name exactly duplicating
    another name's value within the same language, a name exactly equal to
    the term's own value, an unknown type, or two preferred names in one
    (type, language) group. Loud by design — a silently-dropped or
    silently-deduped name is how vocabularies rot.

    Duplicate detection is exact-match, not case-folded: case-variant
    names ('MR.', 'Mr.') are an established vocabulary idiom, and in a
    case-sensitive terminology a case variant of the value is genuine
    resolution the value alone does not provide.
    """
    seen: set[tuple[str, str | None]] = set()
    preferred_seen: set[tuple[str | None, str | None]] = set()

    for name in names:
        if not name.value or not name.value.strip():
            raise TermNameError("A name's value must be a non-empty string")

        key = (name.value, name.language)
        if key in seen:
            raise TermNameError(
                f"Duplicate name '{name.value}'"
                + (f" (language '{name.language}')" if name.language else "")
                + " — each name may appear once per language"
            )
        seen.add(key)

        if name.value == term_value and name.language is None:
            raise TermNameError(
                f"Name '{name.value}' duplicates the term's own value"
            )

        _refuse_without_name_types(name, valid_types)
        if name.type is not None and name.type not in valid_types:
            raise TermNameError(
                f"Unknown name type '{name.type}'. Valid types (from "
                f"{NAME_TYPES_TERMINOLOGY_VALUE}): {sorted(valid_types)}"
            )

        if name.preferred:
            group = (name.type, name.language)
            if group in preferred_seen:
                raise TermNameError(
                    f"More than one preferred name in group (type={name.type}, "
                    f"language={name.language}) — at most one allowed"
                )
            preferred_seen.add(group)


def derived_aliases(names: list[TermName]) -> list[str]:
    """Flat resolvable-name projection served to legacy readers.

    Every name resolves, so every name's value appears here — including
    language names, which legacy `translations` never exposed to
    resolution. That widening is deliberate: a translated label validating
    is correct behavior, not a regression.
    """
    return [n.value for n in names]


def derived_translations(names: list[TermName]) -> list[TermTranslation]:
    """Legacy translations projection: language-bearing, untyped names."""
    return [
        TermTranslation(
            language=n.language,
            label=n.value,
            description=n.description,
        )
        for n in names
        if n.language is not None and n.type is None
    ]


def replace_untyped(names: list[TermName], aliases: list[str]) -> list[TermName]:
    """Apply a legacy aliases update: replace the untyped, language-less
    partition with the given strings; typed and language names survive."""
    kept = [n for n in names if n.type is not None or n.language is not None]
    return kept + [TermName(value=a) for a in aliases]


def replace_translations(
    names: list[TermName], translations: list[TermTranslation]
) -> list[TermName]:
    """Apply a legacy translations update: replace the language-bearing,
    untyped partition; typed and plain names survive."""
    kept = [n for n in names if n.language is None or n.type is not None]
    return kept + [
        TermName(value=t.label, language=t.language, description=t.description)
        for t in translations
    ]


def _refuse_without_name_types(name: TermName, valid_types: dict[str, str]) -> None:
    """No types loaded is a missing vocabulary, not an empty one: say so
    instead of calling every type unknown."""
    if name.type is None or valid_types:
        return
    from .errors import DefStoreError
    raise DefStoreError(
        f"Cannot validate name type '{name.type}': the {NAME_TYPES_TERMINOLOGY_VALUE} "
        "terminology is missing from namespace 'wip'. Restart def-store to bootstrap "
        "it, or check that it has not been retired.",
        "internal_error", rule="name_types_unavailable",
    )


class NameTypeService:
    """Loads and caches the valid name types from _NAME_TYPES.

    Same pattern as OntologyService's relation-type cache: populated on
    first use, invalidated when the system terminology's terms change.
    """

    _name_types: dict[str, str] | None = None

    @classmethod
    async def get_valid_name_types(cls) -> dict[str, str]:
        """Dict mapping term value -> label (e.g. {"INN": "INN"})."""
        if cls._name_types is not None:
            return cls._name_types

        from ..models.term import Term
        from .system_vocabulary import find_system_terminology

        terminology = await find_system_terminology(NAME_TYPES_TERMINOLOGY_VALUE)
        if not terminology:
            logger.warning("%s terminology not found", NAME_TYPES_TERMINOLOGY_VALUE)
            return {}

        types: dict[str, str] = {}
        async for term in Term.find({
            "terminology_id": terminology.terminology_id,
            "status": "active",
        }):
            types[term.value] = term.label or term.value

        cls._name_types = types
        logger.info("Loaded %d valid name types", len(types))
        return cls._name_types

    @classmethod
    def invalidate_name_type_cache(cls) -> None:
        """Invalidate the cache so the next call reloads from the DB."""
        cls._name_types = None
