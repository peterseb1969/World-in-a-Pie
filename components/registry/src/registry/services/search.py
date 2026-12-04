"""Search service for registry entries."""

import re
from typing import Any

from ..models.entry import RegistryEntry


class SearchService:
    """Service for searching registry entries."""

    @staticmethod
    def build_field_query(
        field_criteria: dict[str, Any],
        restrict_to_namespaces: list[str] | None = None,
        restrict_to_entity_types: list[str] | None = None,
        include_inactive: bool = False
    ) -> dict[str, Any]:
        """
        Build a MongoDB query for searching composite key fields.

        Args:
            field_criteria: Field-value pairs to search for
            restrict_to_namespaces: Optional list of namespaces to restrict search
            restrict_to_entity_types: Optional list of entity types to restrict search
            include_inactive: Whether to include inactive entries

        Returns:
            MongoDB query dictionary
        """
        # A match is one key holding every field: the primary key, or one
        # active synonym. Each value is compared as a value ($eq), never read
        # as a query operator, and only with a stored value that is not a
        # list: $eq alone also matches a list holding it, which the match
        # check (_matches_criteria, a whole-value comparison) then drops.
        if not field_criteria:
            raise ValueError("field_criteria needs at least one field")
        primary_condition: dict[str, Any] = {}
        synonym_match: dict[str, Any] = {
            # A retired entity's synonym does not resolve.
            "status": {"$ne": "inactive"},
        }
        for field_name, field_value in field_criteria.items():
            safe_field_name = SearchService._sanitize_field_name(field_name)
            whole_value = {"$eq": field_value, "$not": {"$type": "array"}}
            primary_condition[f"primary_composite_key.{safe_field_name}"] = whole_value
            synonym_match[f"composite_key.{safe_field_name}"] = dict(whole_value)

        # Add namespace/entity_type restriction to synonym search
        if restrict_to_namespaces:
            synonym_match["namespace"] = {"$in": restrict_to_namespaces}
        if restrict_to_entity_types:
            synonym_match["entity_type"] = {"$in": restrict_to_entity_types}

        or_conditions = [primary_condition, {"synonyms": {"$elemMatch": synonym_match}}]

        query: dict[str, Any] = {"$or": or_conditions}

        # Add namespace/entity_type restriction for primary entries
        restriction_conditions = []
        if restrict_to_namespaces:
            restriction_conditions.append({
                "$or": [
                    {"namespace": {"$in": restrict_to_namespaces}},
                    {"synonyms.namespace": {"$in": restrict_to_namespaces}}
                ]
            })
        if restrict_to_entity_types:
            restriction_conditions.append({
                "$or": [
                    {"entity_type": {"$in": restrict_to_entity_types}},
                    {"synonyms.entity_type": {"$in": restrict_to_entity_types}}
                ]
            })

        if restriction_conditions:
            query = {"$and": [query, *restriction_conditions]}

        # Filter by status unless including inactive
        if not include_inactive:
            if "$and" in query:
                query["$and"].append({"status": "active"})
            else:
                query = {"$and": [query, {"status": "active"}]}

        return query

    @staticmethod
    def build_regex_search_query(
        term: str,
        restrict_to_namespaces: list[str] | None = None,
        restrict_to_entity_types: list[str] | None = None,
        include_inactive: bool = False
    ) -> dict[str, Any]:
        """
        Build a MongoDB query using regex for partial matching.

        Args:
            term: Search term (will be escaped for regex safety)
            restrict_to_namespaces: Optional list of namespaces
            restrict_to_entity_types: Optional list of entity types
            include_inactive: Whether to include inactive entries

        Returns:
            MongoDB query dictionary
        """
        escaped_term = re.escape(term)

        # CASE-568: match against entry_id + search_values (the flat string
        # array rebuilt from all primary + synonym key values), the same
        # fields browse and unified_search regex over. The old query applied
        # $regex to primary_composite_key / synonyms.composite_key — embedded
        # OBJECTS, which $regex never matches — so by-term returned empty for
        # every query.
        query: dict[str, Any] = {
            "$or": [
                {"entry_id": {"$regex": escaped_term, "$options": "i"}},
                {"search_values": {"$regex": escaped_term, "$options": "i"}}
            ]
        }

        restriction_conditions = []
        if restrict_to_namespaces:
            restriction_conditions.append({
                "$or": [
                    {"namespace": {"$in": restrict_to_namespaces}},
                    {"synonyms.namespace": {"$in": restrict_to_namespaces}}
                ]
            })
        if restrict_to_entity_types:
            restriction_conditions.append({
                "$or": [
                    {"entity_type": {"$in": restrict_to_entity_types}},
                    {"synonyms.entity_type": {"$in": restrict_to_entity_types}}
                ]
            })

        if restriction_conditions:
            query = {"$and": [query, *restriction_conditions]}

        if not include_inactive:
            if "$and" in query:
                query["$and"].append({"status": "active"})
            else:
                query["status"] = "active"

        return query

    @staticmethod
    def _sanitize_field_name(field_name: str) -> str:
        """Sanitize a field name to prevent NoSQL injection.

        Search names a top-level field of a key, so a field name has no dots:
        a dotted one would be read by the query as a nested path and by the
        match check as a literal key, and the two would disagree. This is a
        limit of search, not of the data: a key may be registered with any
        field names and nested values, and such a field cannot be searched.
        """
        if field_name.startswith("$"):
            raise ValueError(f"Invalid field name: {field_name}")
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', field_name):
            raise ValueError(f"Invalid field name format: {field_name}")
        return field_name

    @staticmethod
    def find_match_location(
        entry: RegistryEntry,
        field_criteria: dict[str, Any]
    ) -> tuple[str, str, str, dict[str, Any]] | None:
        """
        Determine where in the entry the match was found.

        Returns:
            Tuple of (matched_in, matched_namespace, matched_entity_type,
            matched_composite_key), or None when no single key holds every
            field: the entry is then not a match, whatever found it.
        """
        if SearchService._matches_criteria(entry.primary_composite_key, field_criteria):
            return "primary", entry.namespace, entry.entity_type, entry.primary_composite_key

        for synonym in entry.active_synonyms():
            if SearchService._matches_criteria(synonym.composite_key, field_criteria):
                return "synonym", synonym.namespace, synonym.entity_type, synonym.composite_key

        return None

    @staticmethod
    def _matches_criteria(composite_key: dict[str, Any], criteria: dict[str, Any]) -> bool:
        """Check if a composite key matches the search criteria."""
        for field, value in criteria.items():
            if field not in composite_key:
                return False
            if composite_key[field] != value:
                return False
        return True
