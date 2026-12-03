"""Entity drafting tools for the ISA-Tox RO-Crate Builder.

These tools create lightweight entity stubs in CrateState. They do NOT create
ROCrate objects — just the state representation with completion tracking.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from builder.state import _RESERVED_INTERNAL_KEYS, CrateState, Entity, EntityProvenance
from lookups.orcid import lookup_orcid, lookup_orcid_by_name
from lookups.ror import fetch_ror_by_id
from profiles.ontology_iris import iri

logger = logging.getLogger(__name__)


def _stated(declared: list[dict[str, str]], key: str, name: str) -> str:
    """The bare ORCID or ROR id (*key*) the deposit states for exactly *name*, or ``""``.

    Two names are one whatever their case and their surrounding or repeated spaces,
    and an identifier is one however it is written, bare or as its address. A name
    the deposit gives two different identifiers is given neither: which one is meant
    would be a guess.
    """
    wanted = " ".join(str(name or "").split()).casefold()
    bare = {"orcid": _bare_orcid, "ror": _bare_ror}.get(key, lambda value: str(value or "").strip())
    found = {
        bare(each.get(key))
        for each in declared
        if " ".join(str(each.get("name") or "").split()).casefold() == wanted
    } - {""}
    return found.pop() if len(found) == 1 else ""


def declared_contact(state: CrateState, name: str) -> dict[str, str]:
    """The e-mail address and the role the deposit states for exactly *name*.

    The role is the one the person has in this dataset, so it outranks the job
    title a registry gives; a name the deposit states twice differently gets none.
    """
    return {
        field: stated
        for field in ("email", "jobTitle")
        if (stated := _stated(state.metadata.people, field, name))
    }


def _resolve_person_orcid(
    name: str, hints: dict, stated: str
) -> tuple[str | None, dict[str, str]]:
    """Resolve one unambiguous ORCID for a drafted person, best-effort.

    Name-only drafting must never fabricate an identifier. The bare ORCID the
    deposit states for a person of this name (*stated*) is tried first, then a
    single full-name ORCID search result; either is verified through the record
    endpoint before its URL is used as the entity id. The stated ORCID gives the
    iD alone, since the name stands as the deposit spells it; a search hit also
    gives the names its record states. Ambiguous, unavailable, unconfirmed or weak
    results leave the deterministic local id path intact.
    """
    explicit = hints.get("orcid") or hints.get("identifier")
    if explicit:
        return None, {}
    try:
        given, family = split_person_name(name)
        if not family:
            return None, {}
        if stated and _confirmed_orcid(stated, family):
            return f"https://orcid.org/{stated}", {"orcid": stated}
        if not given:
            return None, {}
        candidates = lookup_orcid_by_name(given, family, hints.get("affiliation"))
        strong = [
            candidate
            for candidate in candidates
            if str(candidate.get("given", "")).casefold().strip() == given.casefold().strip()
            and str(candidate.get("family", "")).casefold().strip() == family.casefold().strip()
        ]
        if len(strong) != 1:
            return None, {}
        bare = str(strong[0].get("orcid", "")).rsplit("/", 1)[-1]
        record = _confirmed_orcid(bare, family)
        if not record:
            return None, {}
        fields = {"orcid": bare}
        for key in ("givenName", "familyName", "name"):
            if record.get(key):
                fields[key] = str(record[key])
        return f"https://orcid.org/{bare}", fields
    except Exception:  # noqa: BLE001 — identifier lookup must not block drafting
        return None, {}


def _confirmed_orcid(bare: str, family: str) -> dict[str, Any]:
    """The record of the ORCID *bare*, or ``{}`` unless it resolves and states *family*."""
    record = lookup_orcid(bare)
    record_family = record.get("familyName", "").casefold().strip()
    if not record or record_family != family.casefold().strip():
        return {}
    return record


# The four ISA-Tox LabProcess discriminators, in the order the derivation chain
# runs: a supplied chain may be any subset of them and is wired in this order.
VALID_PROCESS_TYPES: tuple[str, ...] = (
    "TestSystemPreparation",
    "Exposure",
    "EndpointReadout",
    "DataAnalysis",
)

# A PropertyValue named "DOI"/"PubMedID" is SHACL-duck-typed by the tox profile
# (profiles/shapes/tox/10_doi_property_value.ttl, 11_pubmed_id_property_value.ttl)
# and MUST carry schema:propertyID with the exact OBI IRI as an @id node (the
# `sh:hasValue` of each shape). Default the IRI by name and always emit it as a
# reference object so the value is machine-resolvable rather than a string literal
# that silently fails the tox pass.
_IDENTIFIER_PROPERTY_IDS: dict[str, str] = {
    "DOI": iri("OBI:0002110"),  # digital object identifier
    "PubMedID": iri("OBI:0001617"),  # PubMed identifier
}


def _person_key(name: Any) -> str:
    """A person's name reduced to identity, ignoring a trailing role note.

    ``"Nathalie Dierichs (dataset contact)"`` and ``"Nathalie Dierichs"`` are one
    researcher; the parenthetical is a role, and a role is not part of a name —
    it belongs on the field that points at the person.
    """
    base = re.sub(r"\s*\([^)]*\)\s*$", "", str(name or ""))
    return " ".join(base.strip().lower().split())


def _bare_orcid(value: Any) -> str:
    """The digits of an ORCID, however it was written (URL, bare, with prefix)."""
    return str(value or "").strip().rstrip("/").rsplit("/", 1)[-1].upper()


def _existing_person(
    state: CrateState, name: str, orcid_id: str | None, hints: dict
) -> Entity | None:
    """The Person already in state that *name*/ORCID refers to, if any.

    ORCID decides when present — it is the identifier, and two people can share a
    name, so a namesake who holds another ORCID than the one ORCID confirmed
    (*orcid_id*) is another person, drafted at that ORCID's address. Otherwise an
    exact match on the normalised name, which is deliberately strict: merging two
    different people would be worse than the duplicate this prevents, so nothing
    fuzzy happens here.
    """
    wanted_orcid = _bare_orcid(orcid_id or hints.get("orcid"))
    confirmed = _bare_orcid(orcid_id)
    wanted_name = _person_key(name)
    people = state.list_entities("Person")
    # Every person is asked for the ORCID before any is asked for the name: a
    # namesake given an ORCID another person holds would put two people at one id.
    for person in people if wanted_orcid else []:
        held = _bare_orcid(person.fields.get("orcid") or person.entity_id)
        if held and held == wanted_orcid:
            return person
    for person in people if wanted_name else []:
        if _person_key(person.fields.get("name")) == wanted_name and (
            not confirmed or _real_orcid(person) in ("", confirmed)
        ):
            return person
    return None


_ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def _real_orcid(entity: Entity) -> str:
    """The entity's ORCID, or "" when it has none.

    ``_bare_orcid`` takes the last path segment of whatever it is given, so a
    locally minted id comes back as a non-empty string that is not an ORCID.
    That is harmless when comparing against a known ORCID (nothing matches it),
    but comparing two such values to each other reads as "two different ORCIDs,
    so two different people" and dismisses the pair. So the shape is checked.
    """
    candidate = _bare_orcid(entity.fields.get("orcid") or entity.entity_id)
    return candidate if _ORCID_RE.match(candidate) else ""


def _name_parts(name: Any) -> tuple[str, str]:
    """A person's name split into (given-part, family-name), both normalised."""
    tokens = _person_key(name).split()
    if len(tokens) < 2:
        return "", " ".join(tokens)
    return " ".join(tokens[:-1]), tokens[-1]


def _is_initials(given: str) -> bool:
    """Whether a given-name part is initials rather than a spelled-out name.

    ``"j."``, ``"j m"`` and ``"jm"`` are initials; a spelled-out given name is not.
    """
    stripped = given.replace(".", " ").split()
    return bool(stripped) and all(len(tok) == 1 for tok in stripped)


def probable_duplicate_people(state: CrateState) -> list[tuple[Entity, Entity, str]]:
    """Person pairs that plausibly name one human, for a person to confirm.

    ``_existing_person`` merges only on an exact ORCID or an exact name, and that
    strictness is right — silently fusing two researchers is worse than a
    duplicate. It leaves one gap standing: the same author written once with
    initials and once with a spelled-out given name becomes two Person nodes,
    splitting one researcher's provenance.

    Whether they are the same person is a question about the world, not about the
    data, so this only FINDS the pairs — it never merges. The answer comes from
    the human, who knows.

    Two ORCIDs that differ settle it: those are two people, and the pair is not
    reported.
    """
    people = list(state.list_entities("Person"))
    pairs: list[tuple[Entity, Entity, str]] = []
    for i, a in enumerate(people):
        for b in people[i + 1 :]:
            orcid_a, orcid_b = _real_orcid(a), _real_orcid(b)
            if orcid_a and orcid_b and orcid_a != orcid_b:
                continue  # the identifier has already answered this
            given_a, family_a = _name_parts(a.fields.get("name"))
            given_b, family_b = _name_parts(b.fields.get("name"))
            if not family_a or family_a != family_b:
                continue
            if given_a == given_b:
                continue  # identical names are _existing_person's business
            # One side abbreviated, and the surviving initial agrees.
            initials = (_is_initials(given_a), _is_initials(given_b))
            if not any(initials) or not (given_a[:1] and given_a[:1] == given_b[:1]):
                continue
            pairs.append(
                (
                    a,
                    b,
                    f"{a.fields.get('name')!r} and {b.fields.get('name')!r} share the "
                    f"surname {family_a!r} and first initial",
                )
            )
    return pairs


def _fill_empty_fields(entity: Entity, hints: dict) -> None:
    """Fill only what is missing, and never trade a cleaner name for a noisier one.

    An amend must not overwrite verified data with a later guess: an ORCID-backed
    record beats a hand-typed one, and ``"Dierichs (dataset contact)"`` must not
    replace ``"Dierichs"``. The reserved handles are dropped, as a draft drops them.
    """
    for key, value in hints.items():
        if value in (None, "", [], {}) or key in _RESERVED_INTERNAL_KEYS:
            continue
        current = entity.fields.get(key)
        if current in (None, "", [], {}):
            entity.fields[key] = value
            entity.set_field_status(key, "filled", "llm")
        elif key == "name" and _person_key(current) == _person_key(value):
            # Same person, two spellings — keep the one without the role note.
            if len(str(value)) < len(str(current)):
                entity.fields[key] = value


def _normalize_reference_hints(state: CrateState, entity_id: str, hints: dict) -> dict:
    """Canonicalise the reference-valued keys of a drafting ``hints`` dict.

    ``set_fields`` has always done this; the drafters wrote hints straight onto
    the entity, so the same value took a different shape depending on which tool
    happened to set it. Imported lazily: ``management`` imports the registry that
    this module registers into.
    """
    from builder.tools.management import _normalize_reference_value, is_reference_field

    normalized = dict(hints)
    for key, value in list(normalized.items()):
        if is_reference_field(key):
            normalized[key] = _normalize_reference_value(state, entity_id, value, key)
    return normalized


def _make_entity_id(prefix: str, name: str, hints: dict) -> str:
    """Generate a stable entity_id from hints, falling back to name."""
    if "entity_id" in hints:
        return hints["entity_id"]
    # Normalize name for use in entity_id
    base = name.lower().replace(" ", "_").replace("-", "_")
    # Remove non-alphanumeric chars (except underscores)
    base = "".join(c for c in base if c.isalnum() or c == "_")
    if not base:
        base = "unnamed"
    return f"{prefix}_{base}"


def _owned_id(
    state: CrateState, prefix: str, name: str, hints: dict, owner_field: str, owner_id: str
) -> str:
    """The entity_id of the entity *name* that belongs to *owner_id*.

    An entity is named after its name, so drafting it again reaches the same
    one. Two assays may name a step alike ("Exposure"), and two studies an assay
    ("Cell viability"), and each belongs to one of them: where the id the name
    gives is held by the entity of another owner, this one is named after its
    owner as well, and keeps that id from then on. *owner_field* is the field
    that names an entity's owner (``assay_id``, ``study_id``).
    """
    plain = _make_entity_id(prefix, name, hints)
    own = _make_entity_id(prefix, f"{owner_id} {name}", hints)
    if state.get_entity(own) is not None:
        return own
    held = state.get_entity(plain)
    if held is not None and held.fields.get(owner_field) not in (None, "", owner_id):
        return own
    return plain


def draft_investigation(state: CrateState, hints: dict) -> Entity:
    """Create a new Investigation entity from hints.

    Args:
        state: The crate state to add the entity to.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The newly created Investigation Entity.
    """
    name = hints.get("name", "Untitled Investigation")
    entity_id = _make_entity_id("inv", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="Investigation",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(hints, source="llm")
    state.add_entity(entity)
    return entity


def draft_study(state: CrateState, investigation_id: str, hints: dict) -> Entity:
    """Create a new Study entity linked to an investigation.

    Args:
        state: The crate state to add the entity to.
        investigation_id: The entity_id of the parent Investigation.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The newly created Study Entity.
    """
    name = hints.get("name", "Untitled Study")
    entity_id = _make_entity_id("study", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="Study",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(hints, source="llm")
    entity.fields["investigation_id"] = investigation_id
    entity.set_field_status("investigation_id", "filled", "llm")
    state.add_entity(entity)
    return entity


def draft_assay(state: CrateState, study_id: str, hints: dict) -> Entity:
    """Create a new Assay entity linked to a study.

    Args:
        state: The crate state to add the entity to.
        study_id: The entity_id of the parent Study.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The newly created Assay Entity.
    """
    name = hints.get("name", "Untitled Assay")
    entity_id = _owned_id(state, "assay", name, hints, "study_id", study_id)
    entity = Entity(
        entity_id=entity_id,
        type="Assay",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(hints, source="llm")
    entity.fields["study_id"] = study_id
    entity.set_field_status("study_id", "filled", "llm")
    state.add_entity(entity)
    return entity


def draft_molecular_entity(state: CrateState, name: str, hints: dict) -> Entity:
    """Create a MolecularEntity from compound name + hints.

    Args:
        state: The crate state to add the entity to.
        name: The compound name.
        hints: Dictionary of additional field values.

    Returns:
        The newly created MolecularEntity.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    entity_id = _make_entity_id("chem", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="MolecularEntity",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def draft_cell_line_sample(state: CrateState, name: str, hints: dict) -> Entity:
    """Create a CellLineSample from cell line name + hints.

    Args:
        state: The crate state to add the entity to.
        name: The cell line name.
        hints: Dictionary of additional field values.

    Returns:
        The newly created CellLineSample entity.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    entity_id = _make_entity_id("cell", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="CellLineSample",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def draft_process(state: CrateState, assay_id: str, process_type: str, hints: dict) -> Entity:
    """Create a LabProcess entity.

    Args:
        state: The crate state to add the entity to.
        assay_id: The entity_id of the parent Assay.
        process_type: One of TestSystemPreparation, Exposure, EndpointReadout, DataAnalysis.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The newly created LabProcess Entity.

    Raises:
        ValueError: If process_type is not a valid process type.
    """
    if process_type not in VALID_PROCESS_TYPES:
        raise ValueError(
            f"Invalid process_type: {process_type!r}. "
            f"Must be one of: {', '.join(sorted(VALID_PROCESS_TYPES))}"
        )
    name = hints.get("name", f"{process_type} Process")
    entity_id = _owned_id(state, "proc", name, hints, "assay_id", assay_id)
    entity = Entity(
        entity_id=entity_id,
        type="LabProcess",
        _provenance=EntityProvenance(created_by="llm"),
    )
    # Reference-valued hints go through the SAME canonicalisation set_fields
    # applies. Writing them raw is how `chemicals` came to hold the workbook's
    # prose — "Amiodarone; BSP; Cefuroxime; …" — which the build cannot resolve,
    # leaving every compound in the crate connected to nothing.
    hints = _normalize_reference_hints(state, entity_id, hints)
    entity.set_fields_from_dict(hints, source="llm")
    entity.fields["assay_id"] = assay_id
    entity.set_field_status("assay_id", "filled", "llm")
    entity.fields["process_type"] = process_type
    entity.set_field_status("process_type", "filled", "llm")
    state.add_entity(entity)
    return entity


def draft_defined_term(state: CrateState, name: str, hints: dict) -> Entity:
    """Create a schema:DefinedTerm contextual entity from an ontology term.

    Persists a looked-up ontology / AOP / Key-Event term (e.g. from
    ``lookup_aop`` / ``lookup_bao_term``) so it round-trips into the crate
    ``@graph`` and can be referenced (via ``link`` / ``set_fields``) as a
    ``mentions`` / ``measurementMethod`` / ``sampleType`` target.

    Args:
        state: The crate state to add the entity to.
        name: Human-readable term label.
        hints: Field values. Recognised keys (any extras are kept):

            - ``term_code`` / ``termCode``: the ontology code, e.g. ``"BAO:0002993"``.
            - ``in_defined_term_set`` / ``inDefinedTermSet``: the term set IRI.
            - ``url`` / ``entity_id`` / ``@id``: a dereferenceable IRI used as the
              entity's stable ``entity_id`` so the node's ``@id`` resolves.

    Returns:
        The newly created DefinedTerm Entity.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    # Normalize the camelCase schema.org property names the model emits.
    if "term_code" in merged_hints:
        merged_hints["termCode"] = merged_hints.pop("term_code")
    if "in_defined_term_set" in merged_hints:
        merged_hints["inDefinedTermSet"] = merged_hints.pop("in_defined_term_set")

    # A looked-up term carries a dereferenceable IRI; use it as the entity's
    # entity_id so _mint_id keeps it as the @id (an IRI containing "://" is
    # preserved verbatim). The IRI is the entity's @id HANDLE, not a property, so
    # the entity_id/@id keys are stripped from merged_hints before
    # set_fields_from_dict — otherwise they would serialize as bare JSON-LD keys
    # absent from the @context and fail base validation (Issue #286).
    iri = merged_hints.get("entity_id") or merged_hints.get("@id") or merged_hints.get("url")
    merged_hints.pop("entity_id", None)
    merged_hints.pop("@id", None)
    if iri:
        entity_id = str(iri)
    else:
        entity_id = _make_entity_id("dt", name, merged_hints)
    entity = Entity(
        entity_id=entity_id,
        type="DefinedTerm",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def draft_property_value(state: CrateState, name: str, hints: dict) -> Entity:
    """Create a schema:PropertyValue contextual entity (a typed key/value).

    Args:
        state: The crate state to add the entity to.
        name: The property name (also used to mint the entity id).
        hints: Field values. Recognised keys (any extras are kept):

            - ``value``: the measured / asserted value.
            - ``property_id`` / ``propertyID``: the ontology IRI for the key.
            - ``unit_text`` / ``unitText``: a human-readable unit (e.g. ``"uM"``).
            - ``unit_code`` / ``unitCode``: a UN/CEFACT unit code.

    Returns:
        The newly created PropertyValue Entity.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    for snake, camel in (
        ("property_id", "propertyID"),
        ("unit_text", "unitText"),
        ("unit_code", "unitCode"),
    ):
        if snake in merged_hints:
            merged_hints[camel] = merged_hints.pop(snake)

    # DOI / PubMedID PropertyValues MUST pin propertyID to the OBI IRI as an @id
    # node, or the tox profile raises a silent Violation. Default the IRI by name
    # when absent, and wrap any supplied IRI string as a reference object.
    obi_iri = _IDENTIFIER_PROPERTY_IDS.get(name)
    if obi_iri is not None:
        supplied = merged_hints.get("propertyID")
        iri = obi_iri
        if isinstance(supplied, dict) and supplied.get("@id"):
            iri = supplied["@id"]
        elif isinstance(supplied, str) and supplied:
            iri = supplied
        merged_hints["propertyID"] = {"@id": iri}

    # A DOI PropertyValue carries the bare DOI (the ISA-Tox shape checks its form);
    # the scheme is the propertyID's to state, so a URL or CURIE form is unwrapped.
    if name == "DOI" and isinstance(merged_hints.get("value"), str):
        from builder.tools._crate_mapping import _bare_doi

        merged_hints["value"] = _bare_doi(merged_hints["value"])

    entity_id = _make_entity_id("pv", name, merged_hints)
    entity = Entity(
        entity_id=entity_id,
        type="PropertyValue",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def split_person_name(name: str) -> tuple[str, str]:
    """Split a full name into ``(givenName, familyName)`` deterministically.

    A purely descriptive parse of a person's name (no identifier involved, so
    D5-safe). The contract:

    * **Inverted "Last, First" form** — a comma is the strongest split signal:
      ``"Wagenaars, J." -> ("J.", "Wagenaars")``. The text before the first comma
      is the family name, the text after is the given name; the comma and
      surrounding whitespace are stripped (internal dots in initials are kept).
    * **Plain "First Last" form** — the last whitespace-separated token is the
      family name and the rest is the given name: ``"Ada Lovelace" ->
      ("Ada", "Lovelace")``. The lowercase words right before it are a surname
      particle and belong to the family name, as ORCID records it: ``"Lenya de
      Brouwer" -> ("Lenya", "de Brouwer")``, ``"Jan van der Berg" -> ("Jan",
      "van der Berg")``. The given name keeps at least its first word.
    * **Lone token** — a single bare token is treated as a *family-name
      candidate*, NOT silently mapped into the given name (the surname must never
      masquerade as a first name): ``"Wagenaars" -> ("", "Wagenaars")``. The
      empty given name is a genuine gap left for a later lookup or the user
      rather than a fabricated first name.

    Returns ``("", "")`` for an empty/whitespace-only name.
    """
    text = (name or "").strip()
    if not text:
        return "", ""

    # Inverted "Last, First" form wins (a comma). Split on the FIRST comma so a
    # trailing-suffix comma never inverts the wrong way; strip the comma and
    # surrounding whitespace but keep internal dots ("J." stays "J.").
    if "," in text:
        family_part, _, given_part = text.partition(",")
        return given_part.strip(), family_part.strip()

    parts = text.split()
    if len(parts) == 1:
        # A lone bare token is a family-name candidate, not a first name.
        return "", parts[0]
    start = len(parts) - 1
    while start > 1 and parts[start - 1].islower():
        start -= 1
    return " ".join(parts[:start]), " ".join(parts[start:])


def draft_person(state: CrateState, name: str, hints: dict) -> Entity:
    """Create a Person entity.

    When the caller supplies neither ``givenName`` nor ``familyName`` in *hints*,
    a deterministic :func:`split_person_name` split of *name* is applied so EVERY
    ``draft_person`` path (a ReAct tool call or a direct call) produces an
    ISA-shaped Person — the ISA profile REQUIRES a non-empty ``schema:givenName``.
    Splitting a name is descriptive parsing, not identifier fabrication, so it is
    D5-safe. An explicit ``givenName`` / ``familyName`` the caller passes is
    preserved (never overwritten by the split).

    Without an ORCID in *hints*, the person takes the one the deposit states for
    exactly this name, else a single strong name-search hit, and either only once
    ORCID's record confirms it (:func:`_resolve_person_orcid`). An ORCID in *hints*
    is the caller's: the model's goes through :func:`draft_person_tool` first.

    Args:
        state: The crate state to add the entity to.
        name: The person's name.
        hints: Dictionary of additional field values.

    Returns:
        The newly created Person Entity.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    # Fall back to a deterministic split only when the caller gave no explicit
    # name parts at all (a partial hint is respected as-is, not second-guessed).
    if not merged_hints.get("givenName") and not merged_hints.get("familyName"):
        given, family = split_person_name(name)
        if given:
            merged_hints["givenName"] = given
        if family:
            merged_hints["familyName"] = family
    orcid_id, orcid_fields = _resolve_person_orcid(
        name, merged_hints, _stated(state.metadata.people, "orcid", name)
    )
    if orcid_id:
        merged_hints.update(orcid_fields)
    # What the deposit states for this name outranks a registry's, not the caller's.
    for field, stated in declared_contact(state, name).items():
        if not hints.get(field):
            merged_hints[field] = stated

    # Drafting someone the crate already holds AMENDS them. Without this, naming
    # the dataset contact created a second node for a person who was already an
    # author — "Nathalie Dierichs (dataset contact)" alongside
    # "Nathalie Dierichs" — and the metadata pointed at the copy with no ORCID,
    # splitting one researcher's provenance in two.
    existing = _existing_person(state, name, orcid_id, merged_hints)
    if existing is not None:
        _fill_empty_fields(existing, merged_hints)
        if orcid_id and _bare_orcid(existing.fields.get("orcid")) == _bare_orcid(orcid_id):
            existing.set_field_status("orcid", "verified", "lookup")
        logger.info(
            "Amended existing Person %s instead of drafting a duplicate", existing.entity_id
        )
        return existing

    entity_id = orcid_id or _make_entity_id("person", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="Person",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    if orcid_id:
        entity.set_field_status("orcid", "verified", "lookup")
    state.add_entity(entity)
    return entity


def draft_protocol(state: CrateState, hints: dict) -> Entity:
    """The protocol a step follows: the deposited document, or what the lab stated (D17).

    With ``hints["source_file"]`` (a File id, crate path, or scanned path or
    filename) that deposited File IS the protocol: it is returned co-typed
    ``LabProtocol`` with only its empty name/description/url/version filled, and
    nothing is minted — a copy would leave the document followed by no step
    (#789). Otherwise a described protocol is minted, which needs ``name`` AND
    ``description``: a name alone is a stub behind which no procedure stands.

    Args:
        state: The crate state to add the entity to.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The deposited File, or the newly created LabProtocol Entity.

    Raises:
        ValueError: If ``source_file`` is not exactly one file of this deposit, or
            if neither it nor both ``name`` and ``description`` are given.
    """
    merged_hints = dict(hints)
    source = merged_hints.pop("source_file", None)
    if source:
        from builder.tools.management import resolve_entity_id
        from builder.tools.provenance import _scanned_dest, find_or_create_file

        document = state.get_entity(resolve_entity_id(state, str(source)))
        if document is None or document.type != "File":
            input_path = state.metadata.input_path
            hits = [
                fc
                for fc in state.scanned_files
                if source in (fc.path, fc.filename, _scanned_dest(fc.path, fc.filename, input_path))
            ]
            if len(hits) != 1:
                raise ValueError(
                    f"source_file {source!r} is not one file of this deposit; pass its "
                    "scanned path or File id"
                )
            document = find_or_create_file(state, hits[0])
        _fill_empty_fields(
            document, {k: merged_hints.get(k) for k in ("name", "description", "url", "version")}
        )
        types = list(document.fields.get("additional_types") or [])
        if "LabProtocol" not in types:
            document.fields["additional_types"] = [*types, "LabProtocol"]
        return document
    if not (merged_hints.get("name") and merged_hints.get("description")):
        raise ValueError(
            "draft_protocol needs hints.source_file (the deposited protocol document) "
            "or, when none was deposited, the name and description the lab stated."
        )
    name = merged_hints["name"]
    entity_id = _make_entity_id("proto", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="LabProtocol",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def draft_sample(state: CrateState, hints: dict) -> Entity:
    """Create a Sample entity from hints.

    Args:
        state: The crate state to add the entity to.
        hints: Dictionary of field values to pre-populate.

    Returns:
        The newly created Sample Entity.
    """
    merged_hints = dict(hints)
    if "name" not in merged_hints:
        merged_hints["name"] = "Untitled Sample"
    name = merged_hints["name"]
    entity_id = _make_entity_id("sample", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="Sample",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


def _bare_ror(value: Any) -> str:
    """The id of a ROR id, however it was written (URL or bare)."""
    return str(value or "").strip().rstrip("/").rsplit("/", 1)[-1].casefold()


def _stated_ror(state: CrateState, name: str) -> dict[str, str]:
    """The ROR id the deposit states for exactly *name*, once ROR returns its record.

    No id is ever taken for a name alone (:func:`_confirmed_ror`).
    """
    return _confirmed_ror(_stated(state.metadata.organizations, "ror", name))


def _confirmed_ror(stated: Any) -> dict[str, str]:
    """The ROR id *stated*, with the website and country its record states, once ROR returns it.

    A ROR id ROR does not return, a record of another id and an unreachable registry
    all give nothing: an id, stated or hinted, is not taken unconfirmed.
    """
    stated = _bare_ror(stated)
    if not stated:
        return {}
    try:
        record = fetch_ror_by_id(f"https://ror.org/{stated}") or {}
    except Exception:  # noqa: BLE001 — identifier lookup must not block drafting
        return {}
    ror = str(record.get("@id") or "")
    if not ror or _bare_ror(ror) != stated:
        return {}
    facts = ("url", "addressCountry", "countryName")
    return {"ror": ror, **{key: str(record[key]) for key in facts if record.get(key)}}


def _existing_organization(state: CrateState, ror: Any) -> Entity | None:
    """The Organization already in state under the ROR id *ror*, if any."""
    wanted = _bare_ror(ror)
    organizations = state.list_entities("Organization") if wanted else []
    return next((o for o in organizations if _bare_ror(o.fields.get("ror")) == wanted), None)


def draft_organization(state: CrateState, name: str, hints: dict) -> Entity:
    """Create an Organization entity.

    Without a ``ror`` in *hints*, the organisation takes the ROR id the deposit
    states for exactly this name, with the website and country ROR states for it,
    once ROR returns that record (:func:`_stated_ror`). A ``ror`` in *hints* is the
    caller's: the model's goes through :func:`draft_organization_tool` first. An
    Organization the crate already holds under the ROR id is amended instead of
    drafted again: two
    entities at one address would leave the crate only one of them. So is one
    that holds the id this name gives, where it holds a ROR id or goes by another
    spelling of the name, unless the two hold different ROR ids. Drafting a name
    again replaces an Organization of exactly that name that holds no ROR id, as
    drafting does for every type.

    Args:
        state: The crate state to add the entity to.
        name: The organization name.
        hints: Dictionary of additional field values.

    Returns:
        The newly created Organization Entity, or the one amended.
    """
    merged_hints = dict(hints)
    merged_hints["name"] = name
    stated = {} if merged_hints.get("ror") else _stated_ror(state, name)
    merged_hints.update(stated)
    entity = _existing_organization(state, merged_hints.get("ror"))
    entity_id = _make_entity_id("org", name, hints)
    held = state.get_entity(entity_id) if entity is None and "entity_id" not in hints else None
    if held is not None and held.type == "Organization":
        # The id this name gives is held. Drafting would replace that Organization
        # and lose what it states: its fields where the name is another spelling
        # ("UTRECHT UNIVERSITY" for "Utrecht University"), its ROR id where the
        # name is drafted again without one. It is the same organisation unless
        # each holds a ROR id of its own, and then this one takes an id that says
        # so. A plain re-draft of a name that holds no ROR id replaces it, as
        # drafting does for every type.
        ours, theirs = _bare_ror(merged_hints.get("ror")), _bare_ror(held.fields.get("ror"))
        same_name = str(held.fields.get("name") or "").strip() == name.strip()
        if ours and theirs and ours != theirs:
            entity_id = f"{entity_id}_{ours}"
        elif theirs or not same_name:
            entity = held
    if entity is not None:
        _fill_empty_fields(entity, merged_hints)
        logger.info(
            "Amended existing Organization %s instead of drafting a duplicate", entity.entity_id
        )
    else:
        entity = Entity(
            entity_id=entity_id,
            type="Organization",
            _provenance=EntityProvenance(created_by="llm"),
        )
        entity.set_fields_from_dict(merged_hints, source="llm")
        state.add_entity(entity)
    # What the entity now holds from ROR's record was looked up, not drafted.
    _record_looked_up(entity, stated)
    return entity


def _record_looked_up(entity: Entity, facts: dict[str, str]) -> None:
    """Mark what *entity* holds from ROR's record *facts* as looked up, its ROR id verified."""
    for key, value in facts.items():
        if entity.fields.get(key) == value:
            entity.set_field_status(key, "filled", "lookup")
    if facts and entity.fields.get("ror") == facts.get("ror"):
        entity.set_field_status("ror", "verified", "lookup")


def draft_person_tool(state: CrateState, name: str, hints: dict) -> Entity:
    """``draft_person`` as the model calls it: an ORCID it hands in is confirmed first (D5).

    The iD becomes the person's ``@id``. One the model hands in is kept only once
    ORCID's record states the family name the person is drafted under, the check a
    stated iD gets (:func:`_confirmed_orcid`); otherwise the person is drafted without
    it and takes what the deposit states for the name.
    """
    hinted = _bare_orcid(hints.get("orcid"))
    if not hinted:
        return draft_person(state, name, hints)
    family = str(hints.get("familyName") or split_person_name(name)[1])
    try:
        confirmed = bool(family and _confirmed_orcid(hinted, family))
    except Exception:  # noqa: BLE001 — an unreachable ORCID confirms nothing
        confirmed = False
    if not confirmed:
        logger.info("Not keeping the ORCID handed in for %s: no ORCID record confirms it", name)
        return draft_person(state, name, {k: v for k, v in hints.items() if k != "orcid"})
    person = draft_person(state, name, hints)
    if _bare_orcid(person.fields.get("orcid")) == hinted:
        person.set_field_status("orcid", "verified", "lookup")
    return person


def draft_organization_tool(state: CrateState, name: str, hints: dict) -> Entity:
    """``draft_organization`` as the model calls it: a ROR id it hands in is confirmed first.

    The id becomes the organisation's ``@id``. One the model hands in is kept, with
    the website and country ROR states, only once ROR returns its record
    (:func:`_confirmed_ror`), the check a stated id gets (D5); otherwise the
    organisation is drafted without it and takes what the deposit states for the name.
    """
    if not hints.get("ror"):
        return draft_organization(state, name, hints)
    confirmed = _confirmed_ror(hints["ror"])
    rest = {k: v for k, v in hints.items() if k != "ror"}
    if not confirmed:
        logger.info("Not keeping the ROR id handed in for %s: ROR does not return it", name)
        return draft_organization(state, name, rest)
    organisation = draft_organization(state, name, {**rest, **confirmed})
    _record_looked_up(organisation, confirmed)
    return organisation


def draft_publication(state: CrateState, doi: str, hints: dict) -> Entity:
    """Create a Publication entity from DOI + hints.

    Args:
        state: The crate state to add the entity to.
        doi: The DOI of the publication.
        hints: Dictionary of additional field values.

    Returns:
        The newly created Publication Entity.
    """
    merged_hints = dict(hints)
    if "identifier" not in merged_hints:
        merged_hints["identifier"] = doi
    name = hints.get("name", f"Publication {doi}")
    merged_hints["name"] = name
    entity_id = _make_entity_id("pub", name, hints)
    entity = Entity(
        entity_id=entity_id,
        type="Publication",
        _provenance=EntityProvenance(created_by="llm"),
    )
    entity.set_fields_from_dict(merged_hints, source="llm")
    state.add_entity(entity)
    return entity


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------
from builder.tools.registry import TOOL_REGISTRY  # noqa: E402

TOOL_REGISTRY.register("draft_investigation", draft_investigation, takes_state=True)
TOOL_REGISTRY.register("draft_study", draft_study, takes_state=True)
TOOL_REGISTRY.register("draft_assay", draft_assay, takes_state=True)
TOOL_REGISTRY.register("draft_process", draft_process, takes_state=True)
TOOL_REGISTRY.register("draft_protocol", draft_protocol, takes_state=True)
TOOL_REGISTRY.register("draft_sample", draft_sample, takes_state=True)
TOOL_REGISTRY.register("draft_molecular_entity", draft_molecular_entity, takes_state=True)
TOOL_REGISTRY.register("draft_cell_line_sample", draft_cell_line_sample, takes_state=True)
TOOL_REGISTRY.register("draft_person", draft_person_tool, takes_state=True)
TOOL_REGISTRY.register("draft_organization", draft_organization_tool, takes_state=True)
TOOL_REGISTRY.register("draft_publication", draft_publication, takes_state=True)
TOOL_REGISTRY.register("draft_defined_term", draft_defined_term, takes_state=True)
TOOL_REGISTRY.register("draft_property_value", draft_property_value, takes_state=True)
