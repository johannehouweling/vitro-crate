"""Map a CrateState onto an ro-crate-py ROCrate using the ISA-Tox domain model.

This is the heart of crate assembly: each CrateState entity becomes a typed
graph node built from the `profiles/models` classes (the same classes the
ISA-Tox SHACL shapes target), with cross-entity references resolved and the
Investigation → Study → Assay → LabProcess derivation graph wired together.

Build order is dependency-first (leaves → structural datasets → processes) so a
process can resolve the Samples, Files and LabProtocol it references. Missing
structured data is defaulted or synthesized rather than fabricated, matching the
profile's "guidance over strictness" stance.

Identifiers follow RO-Crate best practice (ro-crate-1.2.0.md §Recommended
Identifiers): a resolvable URI when a field provides one, else a `#`-prefixed
local fragment; Files use a relative URI path, and so does a Study or an Assay
deposited in a folder of its own.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from rocrate.model import ContextEntity, DataEntity, Dataset, File, Person
from rocrate.rocrate import ROCrate

from builder.state import CrateState, Entity
from builder.tools.deposit_structure import ROOT as DEPOSIT_ROOT
from builder.tools.deposit_structure import _contains, normalise_structure
from builder.tools.document_discovery import CLASS_PROTOCOL, SCRIPT_SUFFIXES
from lookups.compoundwiki import BASE as COMPOUND_WIKI
from profiles.identifier_namespaces import uri_prefix, value_pattern
from profiles.licenses import describe_license
from profiles.models.isa import CharacteristicValue, LabProcess, LabProtocol, Sample, param_id
from profiles.models.tox import (
    _PLACEHOLDER_VALUES,
    PREPARATION_TYPES,
    CellLineSample,
    LabProcessDataAnalysis,
    LabProcessEndpointReadout,
    LabProcessExposure,
    LabProcessTestSystemPreparation,
    _pv,
)
from profiles.ontology_iris import iri

logger = logging.getLogger(__name__)

ROCRATE_SPEC = "https://w3id.org/ro/crate/1.2"
# The ISA layer the tox profile actually extends (profiles/shapes/tox/profile.ttl
# prof:isProfileOf) and that resolves — the w3id ISA permalink is not yet live.
PROFILE_ISA = "https://github.com/nfdi4plants/isa-ro-crate-profile"
PROFILE_ISATOX = "https://w3id.org/ro/crate/isa-tox/1.0"
# A test-system source's `source_kind` -> (sampleType CURIE, term name, IUCLID OHT 201
# IntEff_Type code, term set). The sampleType is what types the source (D16). NCIT's
# "Cell Line" proliferates indefinitely; EFO's "primary cell" is taken directly from an
# organism. Else a cell line.
_SOURCE_KINDS: dict[str, tuple[str, str, str, str]] = {
    "cell line": (
        "NCIT:C16403", "cell line", "IUCLID:108174", "http://purl.obolibrary.org/obo/ncit.owl",
    ),
    "primary cells": (
        "EFO:0002660", "primary cell", "IUCLID:108175", "http://www.ebi.ac.uk/efo/efo.owl",
    ),
}
# The material a TestSystemPreparation produces and an Exposure passes on: OBI's "cell
# culture" is "a material entity comprised of cultured cells and the media in
# which they are being propagated or stored" — exactly what both are. Exposure
# changes a sample's STATE, not its kind, so both carry this one type and no
# tox: class is invented for either (#650). What distinguishes the exposed one is
# the compound and dose it received; those are ISA Factors, and a Factor cannot
# be attached to a sample that stands for several wells at once (#654).
CELL_CULTURE_TERM_ID = iri("OBI:0001876")

# The spellings a LabProcess's protocol link arrives under. `labprotocol` is what
# the draft schema advertises; `protocol` is the word the agent actually reaches
# for, and a link written under it used to resolve to nothing.
_PROTOCOL_ALIASES = ("labprotocol", "protocol")

# The Assay's measurement method. The camelCase term is the context's, and the
# snake_case spelling is the one an agent reaches for; both name the same
# property, so both are read where the reference is wired.
_MEASUREMENT_METHOD_ALIASES = ("measurementMethod", "measurement_method")
# How the Assay measures it, e.g. its detection instrument, wired the same way.
_MEASUREMENT_TECHNIQUE_ALIASES = ("measurementTechnique", "measurement_technique")

# Fields that hold references to other entities (resolved via the index), not literals.
_REF_FIELDS = frozenset(
    {
        "samples",
        "labprotocol",
        # Alias of `labprotocol` (see `_PROTOCOL_ALIASES`). Listed here so the
        # raw state id is consumed as a reference rather than also shipping as a
        # literal `protocol` string on the process node.
        "protocol",
        "cell_line",
        "object",
        "result",
        "input",
        "output",
        "investigation_id",
        "study_id",
        "assay_id",
        "author",
        "mentions",
        "chemicals",
        # The compounds a step's protocol applied that are no test article: the
        # substrate a readout measures. Reagents of the protocol it executes.
        "reagents",
        "cell_lines",
        "biological_models",
        "biologicalModels",
        "has_part",
        "hasPart",
        # hasPart-family aliases (profiles/context.py): studies/assays/resources/
        # dataFiles all expand to schema:hasPart. Held here so _scalar_props strips
        # them as resolver inputs rather than leaking the raw id/{@id} onto the node
        # (#180 Lane C); they are re-emitted as resolved references by
        # _wire_dataset_aliases.
        "studies",
        "assays",
        "resources",
        "dataFiles",
        "about",
        # schema:about alias for a Study/Assay's LabProcess list (PageTab-aligned).
        "labProcesses",
        # schema:additionalProperty — PropertyValue reference(s) wired onto a
        # LabProcess (#180, gold #report_analysis). Held here so _scalar_props
        # strips the raw id/{@id} rather than leaking it onto the node; it is
        # re-emitted as a resolved reference by _add_processes.
        "additionalProperty",
        # schema:funder — root/Investigation funding Organization reference(s).
        "funder",
        # schema:measurementMethod — the Assay's BAO method DefinedTerm reference.
        "measurementMethod",
        # schema:measurementTechnique — how it is measured, a BAO DefinedTerm too.
        "measurementTechnique",
        "aop",
        "organism",
        "anatomy",
        "key_event",
        "keyEvent",
        "key_events",
        "derives_from",
        "derivesFrom",
    }
)

# Provenance edge verbs the `link` tool (builder/tools/provenance.py) accepts to
# wire one entity to another in the derivation chain. A strict subset of
# _REF_FIELDS (asserted by tests) so the edge vocabulary the agent uses and the
# reference resolver can never drift. Each maps to a short, model-readable gloss
# used in `link`'s rejection messages. Issue #88.
PROVENANCE_RELATIONS: dict[str, str] = {
    "object": "entity this process consumes as input (schema:object)",
    "input": "entity this process consumes (alias of object)",
    "samples": "sample(s) this process takes as input",
    "result": "entity this process produces as output (schema:result)",
    "output": "entity this process produces (alias of result)",
    "derives_from": "source entity this sample/output is derived from",
}

# ---------------------------------------------------------------------------
# Typed entity-draft schema (Issue #90, sub-task 1)
#
# Single source of truth for the per-entity-type parameter schema advertised by
# the ``draft_*`` tools. It replaces the schema-less ``hints: {type: object}``
# param so a weak model is told exactly which scalar and reference keys an entity
# accepts. ``ref_fields`` keys are a strict subset of ``_REF_FIELDS`` (asserted by
# test) so the advertised reference vocabulary and the crate-mapping resolver can
# never drift. Extra keys remain allowed (the schema is open) — this advertises
# the high-value fields without forbidding the long tail.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityDraftSchema:
    """The advertised draft parameters for one entity type.

    Attributes:
        scalar_fields: ``field name -> description`` for literal-valued fields
            (names, identifiers, free-text metadata).
        ref_fields: ``field name -> description`` for fields whose value is an
            entity reference (an ``entity_id`` or ``{"@id": ...}``). Keys are a
            subset of :data:`_REF_FIELDS`.
    """

    scalar_fields: dict[str, str] = dataclass_field(default_factory=dict)
    ref_fields: dict[str, str] = dataclass_field(default_factory=dict)


# Shared field descriptions reused across entity types.
_NAME = "Human-readable name (also used to mint the entity id)."
_DESC = "Free-text description."
_IDENTIFIER = "Identifier or accession for this entity."

ENTITY_DRAFT_SCHEMA: dict[str, EntityDraftSchema] = {
    "Investigation": EntityDraftSchema(
        scalar_fields={
            "name": _NAME,
            "description": _DESC,
            "identifier": _IDENTIFIER,
        },
    ),
    "Study": EntityDraftSchema(
        scalar_fields={"name": _NAME, "description": _DESC, "identifier": _IDENTIFIER},
        ref_fields={
            "aop": (
                "Entity ref of the pathway the study addresses (schema:mentions). "
                "resolve_aop looks the pathway up on AOP-Wiki and sets "
                "this, so do not write an AOP-Wiki id here by hand."
            ),
            "organism": "Organism term/entity the study concerns (schema:mentions).",
            "chemicals": "MolecularEntity id(s) studied (schema:mentions).",
            "cell_lines": "CellLineSample id(s) studied (schema:mentions).",
        },
    ),
    "Assay": EntityDraftSchema(
        scalar_fields={"name": _NAME, "description": _DESC, "identifier": _IDENTIFIER},
        ref_fields={
            "key_event": (
                "Entity ref of the Key Event the assay measures (schema:mentions). "
                "link_assay_to_key_event matches the event on AOP-Wiki and sets "
                "this, so do not write an AOP-Wiki id here by hand."
            ),
        },
    ),
    "MolecularEntity": EntityDraftSchema(
        scalar_fields={
            "name": "Compound name (passed as the `name` argument).",
            "identifier": "CAS number or other identifier.",
            "inchikey": "InChIKey, if known.",
            "smiles": "SMILES string, if known.",
            "molecular_formula": "Molecular formula, if known.",
            "pubchem_cid": (
                "PubChem CID (resolves the entity @id unless a lookup found the compound "
                "in the Compound Wiki)."
            ),
        },
    ),
    "CellLineSample": EntityDraftSchema(
        scalar_fields={
            "name": "Cell-line name (passed as the `name` argument).",
            "accession": (
                "Cellosaurus accession (CVCL_*) as returned by a lookup for THIS "
                "cell line — never guessed, never reused from another line."
            ),
            "description": _DESC,
            "source_kind": (
                "'cell line' (default) or 'primary cells' — cells taken directly from "
                "donor tissue, which have no Cellosaurus record and are never looked up there."
            ),
            "taxonomicRange": "Species the cells come from, e.g. 'Homo sapiens'.",
            "cell_type": "Cell type, e.g. 'hepatocyte'.",
            "organ": "Organ the cells come from, e.g. 'liver'.",
            "tissue": "Tissue the cells come from, e.g. 'epithelium'.",
            "passage": "Passage number the cells were used at.",
            "growth": "Growth or culture conditions, e.g. 'adherent'.",
            "supplier": "Who supplied the cells, e.g. 'ATCC'.",
            "catalogue_number": "The supplier's catalogue number, as the documents state it.",
            "lot_number": "The supplier's lot number, as the documents state it.",
            "donor_code": "Primary cells: the code the documents give the donor.",
            "number_of_donors": "Primary cells: how many donors the cells come from.",
            "donor_age": "Primary cells: the donor's age as a reported band, never a birth date.",
            "donor_health_status": "Primary cells: the donor's health status.",
            "sex": "Primary cells: the biological sex of the donor.",
        },
    ),
    "LabProcess": EntityDraftSchema(
        scalar_fields={
            "name": _NAME,
            "description": _DESC,
            "culture_medium": "TestSystemPreparation: the culture medium used.",
            "preparation_type": (
                "TestSystemPreparation: what the step does to the cells, only when the "
                "documents say so: 'culture' (the default, plating included), "
                "'transfection' (transient) or 'differentiation'. A stably transfected "
                "line is the cell line itself, not a transfection step."
            ),
            "duration": "Exposure: exposure duration.",
            "cell_seeding_density": "Exposure: cell seeding density.",
            "microplate": "Exposure: microplate format.",
            "detection_instrument": "EndpointReadout: detection instrument.",
            "instrument_manufacturer": "EndpointReadout: instrument manufacturer.",
            "measured_entity": "EndpointReadout: what is measured.",
            "technical_replicate": "EndpointReadout: number of technical replicates.",
            "endpoint": "EndpointReadout: the measured endpoint.",
            "data_processing": "DataAnalysis: data-processing description.",
            "software": "DataAnalysis: software used.",
            "units": (
                "Per-parameter unit map, e.g. {'Exposure Duration': 'h'}; "
                "threaded into the matching ParameterValue's unitText."
            ),
            "assay_kit": "EndpointReadout: assay kit used (optional ParameterValue).",
            "substrate": "EndpointReadout: substrate used (optional ParameterValue).",
            "acceptance_criteria": "DataAnalysis: acceptance criteria (optional ParameterValue).",
            "evaluation_criteria": "DataAnalysis: evaluation criteria (optional ParameterValue).",
        },
        ref_fields={
            "object": "Input entity the process consumes (alias: input).",
            "samples": "Sample id(s) the process takes as input.",
            "cell_line": "TestSystemPreparation: the cell-line Sample id consumed.",
            "result": "Output entity the process produces (alias: output).",
            "chemicals": (
                "Exposure: MolecularEntity id(s) the cells are exposed to; the "
                "reagents of the protocol it executes."
            ),
            "reagents": (
                "EndpointReadout: MolecularEntity id(s) of its substrate, when the "
                "substrate is a chemical (the labelled hormone an uptake assay "
                "measures). Resolve it with resolve_compound first: it becomes a reagent "
                "of the protocol the readout executes and carries the identifiers, while "
                "`substrate` keeps the name as the documents state it. Never a test "
                "chemical: those are the Exposure's `chemicals`."
            ),
            "labprotocol": (
                "LabProtocol id(s) the step follows: deposited documents, or the "
                "protocol the lab stated."
            ),
        },
    ),
    "LabProtocol": EntityDraftSchema(
        scalar_fields={
            "name": _NAME,
            "description": _DESC,
            "url": "Link to the protocol (e.g. protocols.io).",
        },
    ),
    "Sample": EntityDraftSchema(
        scalar_fields={"name": _NAME, "description": _DESC},
        ref_fields={
            "derives_from": "Source entity/sample this sample is derived from.",
        },
    ),
    "Person": EntityDraftSchema(
        scalar_fields={
            "name": "Person's name (passed as the `name` argument).",
            "givenName": "Given (first) name. ISA REQUIRES a non-empty given name.",
            "familyName": "Family (last) name.",
            "orcid": "ORCID iD (resolves the entity @id when present).",
            "email": "Email address.",
            "affiliation": "Affiliation (organization name or ROR id).",
        },
    ),
    "Organization": EntityDraftSchema(
        scalar_fields={
            "name": "Organization name (passed as the `name` argument).",
            "ror": "ROR id (resolves the entity @id when present).",
            "url": "Organization website URL.",
            "addressCountry": "Country, as an ISO 3166-1 alpha-2 code (e.g. NL).",
        },
    ),
    "Publication": EntityDraftSchema(
        scalar_fields={
            "name": "Title of the publication.",
            "identifier": "DOI or other identifier (defaults to the `doi` argument).",
            "doi": "DOI (resolves the entity @id when present).",
        },
        ref_fields={
            "author": "Person id(s) who authored the publication.",
        },
    ),
    "DefinedTerm": EntityDraftSchema(
        scalar_fields={
            "name": "Term label (passed as the `name` argument).",
            "term_code": (
                "Ontology term CURIE ('PREFIX:LOCALID', e.g. 'BAO:NNNNNNN', "
                "'GO:NNNNNNN') exactly as returned by the term lookup."
            ),
            "in_defined_term_set": "IRI of the term set / ontology the term belongs to.",
            "url": "Dereferenceable IRI for the term (used as the entity @id).",
            "description": _DESC,
        },
    ),
    "PropertyValue": EntityDraftSchema(
        scalar_fields={
            "name": "Property name (passed as the `name` argument).",
            "value": "The measured or asserted value.",
            "property_id": "Ontology IRI identifying the property key.",
            "unit_text": "Human-readable unit, e.g. 'uM' or 'h'.",
            "unit_code": "UN/CEFACT unit code, if known.",
        },
    ),
}


# Any other parameter a step states, under the name the deposit gives it
# (docs/design/toolbox.md, "A step states any parameter the deposit names").
NAMED_PARAMETERS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": (
        "Any other parameter the documents state for this step, under the name they "
        "give it: replicates, a positive control, a time point, the exposure type or "
        "concentration, a wavelength. Only what is stated; never an identifier."
    ),
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The parameter's name, as stated."},
            "value": {"type": "string", "description": "Its value, without the unit."},
            "unit": {"type": "string", "description": "Its unit, when one is stated."},
        },
        "required": ["name", "value"],
        "additionalProperties": False,
    },
}


def named_parameters(value: Any) -> list[dict[str, str]]:
    """A step's ``parameters`` as ``{"name", "value"[, "unit"]}`` entries, in the order stated.

    Reads the list the tools advertise and a plain ``{name: value}`` mapping. An
    entry without a name or without a value states nothing and is left out.
    """
    if isinstance(value, dict):
        value = [{"name": name, "value": stated} for name, stated in value.items()]
    found: list[dict[str, str]] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        name, stated = str(item.get("name") or "").strip(), item.get("value")
        if not name or stated is None or not str(stated).strip():
            continue
        entry = {"name": name, "value": str(stated).strip()}
        if unit := str(item.get("unit") or "").strip():
            entry["unit"] = unit
        found.append(entry)
    return found


def draft_hints_schema(entity_type: str) -> dict[str, Any]:
    """Build the JSON-Schema for a ``draft_*`` tool's ``hints`` parameter.

    Returns an open object schema (``additionalProperties: true``) whose typed
    ``properties`` are the scalar and reference fields advertised for
    ``entity_type`` in :data:`ENTITY_DRAFT_SCHEMA`. Reference fields accept an
    entity id string or a list of ids. Falls back to a bare open object for
    unknown entity types.
    """
    schema = ENTITY_DRAFT_SCHEMA.get(entity_type)
    properties: dict[str, Any] = {}
    if schema is not None:
        for name, desc in schema.scalar_fields.items():
            properties[name] = {"type": "string", "description": desc}
        for name, desc in schema.ref_fields.items():
            properties[name] = {
                "description": desc + " Pass an entity_id (or a list of them).",
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
            }
        if entity_type == "LabProcess":
            properties["parameters"] = NAMED_PARAMETERS_SCHEMA
    return {
        "type": "object",
        "description": (
            f"Field values for the {entity_type}. The keys below are recognised; "
            "additional fields are allowed."
        ),
        "properties": properties,
        "additionalProperties": True,
    }


# Study/Assay annotation fields that expand to schema:mentions via the @context
# (paper §Methods: Study ← linked AOP; Assay endpoint ← corresponding Key Event).
_STUDY_MENTION_FIELDS = {
    "aop": "aop",
    "organism": "organism",
    "anatomy": "anatomy",
    "chemicals": "chemicals",
    "biological_models": "biologicalModels",
    "biologicalModels": "biologicalModels",
    "cell_lines": "biologicalModels",
    "mentions": "mentions",
}
_ASSAY_MENTION_FIELDS = {
    "key_event": "keyEvent",
    "keyEvent": "keyEvent",
    "key_events": "keyEvent",
    "mentions": "mentions",
}
# The properties that link a pathway to its events and one event to another. The
# crate describes the pathway a Study addresses and the key events an Assay
# measures; the rest of a pathway is on AOP-Wiki, at each entity's address, so
# none of these is written, on any entity (`_scalar_props`).
AOP_LINK_FIELDS: tuple[str, ...] = (
    "has_molecular_initiating_event",
    "has_key_event",
    "has_adverse_outcome",
    "has_key_event_relationship",
    "upstream_event",
    "downstream_event",
)

# What AOP-Wiki states about a key event that the crate leaves to AOP-Wiki: its
# type (molecular initiating event, key event, adverse outcome). The crate's
# context declares no AOP term, so neither these nor the link fields are written,
# not even as a PropertyValue: they are on AOP-Wiki, at the event's address.
AOP_WIKI_FIELDS: tuple[str, ...] = (*AOP_LINK_FIELDS, "eventType")
_AOP_TYPES = frozenset({"AdverseOutcomePathway", "KeyEvent", "KeyEventRelationship"})


def _measured_key_events(state: CrateState) -> list[Entity]:
    """The KeyEvent entities an Assay names as what it measures, in state order.

    Read from the Assay's mention fields through the resolver the build wires
    them with, so a key event is written exactly when an Assay's reference
    reaches it.
    """
    events: dict[str, Any] = {}
    for event in state.list_entities("KeyEvent"):
        _idx_add(events, event, event)
    named = [
        event
        for assay in state.list_entities("Assay")
        for field in _ASSAY_MENTION_FIELDS
        for event in _resolve_many(events, assay.fields.get(field))
    ]
    return [event for event in state.list_entities("KeyEvent") if any(event is n for n in named)]


# The ontology whose own terms name what a characteristic states: an organ or a
# tissue is an UBERON structure, a cell type a CL cell. The word the documents use
# stays the value; `composites.resolve_characteristic_terms` adds the term that
# word names in the ontology, held in the field `term_field` names.
CHARACTERISTIC_ONTOLOGIES: dict[str, str] = {
    "organ": "uberon",
    "tissue": "uberon",
    "cell_type": "cl",
}


def term_field(field: str) -> str:
    """The field that holds the looked-up term of the word stated in *field*."""
    return f"{field}_term"


# The species of a source of cells is no characteristic: `taxonomicRange` holds a
# term, as it does for a cell line whose record names the organism. The term
# NCBITaxon has for a species stated in words is looked up the same way and is
# then the property's value.
SPECIES_FIELD = "taxonomicRange"
STATED_TERM_ONTOLOGIES: dict[str, str] = {**CHARACTERISTIC_ONTOLOGIES, SPECIES_FIELD: "ncbitaxon"}

TERM_FIELDS: frozenset[str] = frozenset(map(term_field, STATED_TERM_ONTOLOGIES))

# Discriminator / id-source fields consumed structurally, never emitted as literals.
_STRUCT_FIELDS = frozenset(
    {
        "process_type",
        "orcid",
        "ror",
        "pubchem_cid",
        # MolecularEntity identifier sources promoted to identifier PropertyValue
        # nodes (#180) — kept off the node as raw literals.
        "cas",
        "casrn",
        "cas_number",
        # EPA CompTox/DSSTox substance id promoted to a DTXSID identifier
        # PropertyValue (#179) — consumed structurally, not a stray node literal.
        "dtxsid",
        # VHP4Safety Compound Wiki item id, promoted the same way.
        "compoundwiki_id",
        "doi",
        "dest_path",
        "path",
        "contentUrl",
        # Nothing writes `provisional` any more — a step with no deposited output
        # gets no File at all (#592) — but a session saved before that change
        # still carries it on File entities, and resuming one would emit
        # `"provisional": true` into the crate as a stray literal. Kept as a
        # dropped legacy key so old sessions export clean.
        "provisional",
        # LabProcess kwargs threaded into the typed subtype constructors (#143)
        # rather than emitted as stray literals on the process node.
        "units",
        "assay_kit",
        "substrate",
        "acceptance_criteria",
        "evaluation_criteria",
        # CellLineSample characteristics promoted to additionalProperty PropertyValue
        # nodes (#143 passage/growth, #180 organ/tissue, #788 cell_type) and its
        # `source_kind` discriminator — consumed structurally, never raw literals.
        "source_kind",
        # A preparation step's `preparation_type`, consumed as the intendedUse of the
        # protocol it executes (#785): the step's type, never a parameter of it.
        "preparation_type",
        "passage",
        "growth",
        "cell_type",
        "organ",
        "tissue",
        # The looked-up term of such a word, written as its valueReference.
        *TERM_FIELDS,
        # draft_file's extra @type term(s) — consumed to co-type the File node
        # (#180), never emitted as a literal property.
        "additional_types",
        # draft_file / attach_files' state-tracking placement label — not a
        # crate property and absent from the RO-Crate @context, so emitting it
        # raw fails the base context check (ro-crate-1.2_2.1). Strip it here.
        "role",
    }
)


def populate_crate(
    state: CrateState,
    crate: ROCrate,
    output_dir: Path | None = None,
    *,
    materialize_payload: bool = True,
    include_all_scanned: bool = True,
) -> None:
    """Populate `crate` from `state` using the ISA-Tox domain model.

    output_dir is the crate root being written; the Exposure condition table is
    materialised there as a (placeholder) CSV so it is a valid in-payload File.

    When ``materialize_payload`` is False (the in-memory build_and_validate path,
    #87) no payload file is written to disk — the condition-table File node is
    still added to the graph so the metadata document validates, but its CSV is
    not created. This keeps validation a zero-disk operation.

    ``include_all_scanned`` (#175) auto-includes every un-placed scanned file as a
    root ``File`` leaf so the crate packages the whole dataset; the hot
    build_and_validate path passes False (plain leaves don't move the verdict).
    """
    idx: dict[str, Any] = {}
    _populate_root_and_conformance(state, crate)
    _add_leaves(
        state,
        crate,
        idx,
        output_dir,
        materialize_payload=materialize_payload,
        include_all_scanned=include_all_scanned,
    )
    _add_structural(state, crate, idx)
    _add_processes(state, crate, idx, output_dir, materialize_payload=materialize_payload)
    # After the index is complete, so publisher/creator/contact can point at any
    # Person or Organization in the crate (or at a bare ORCID/ROR IRI).
    _wire_root_attribution(state, crate, idx)
    _add_generator_provenance(state, crate)
    _wire_mentions(state, idx)
    _wire_dataset_aliases(state, crate, idx)
    _add_declared_funding(state, crate, idx)
    _preserve_unowned_fields(state, crate, idx)
    _mirror_profile_predicates(crate)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _slug(text: str) -> str:
    return re.sub(r"[^\w.-]", "_", str(text)).strip("_") or "x"


# ---------------------------------------------------------------------------
# Identifier PropertyValue nodes (#180)
#
# Looked-up identifiers (a Person's ORCID, a MolecularEntity's CAS / PubChem CID)
# round-trip into the crate as `schema:PropertyValue` identifier nodes carrying
# their scheme (`name` + optional `propertyID` as an `@id` IRI node) instead of
# collapsing into an indistinguishable string. Ids mirror rocrate-wizard's
# `param_id` scheme (`#param_<slug(name)>_<sha1("name|value")[:10]>`) so the
# output matches the gold crate. NEVER fabricate values (D5) — only fields that
# came from a lookup or are already in state are wired here.
# ---------------------------------------------------------------------------


# Files the TOOL created rather than the lab: header-only templates minted to
# satisfy a profile shape, and the crate's own generated artifacts. Their name
# carries this marker so no reader — human or machine — mistakes a scaffold for
# measured data.
AUTOGENERATED_MARKER = "AUTOGENERATED"


def _autogenerated_name(name: str) -> str:
    """Prefix *name* with the autogenerated marker (idempotent)."""
    text = str(name or "").strip()
    if not text:
        return AUTOGENERATED_MARKER
    if text.upper().startswith(AUTOGENERATED_MARKER):
        return text
    return f"{AUTOGENERATED_MARKER} — {text}"


def _identifier_pv(
    crate: ROCrate, name: str, value: str, property_id_url: str | None = None
) -> ContextEntity:
    """Build (and add) a schema:PropertyValue identifier node with a stable id.

    The id is ``param_id(name, value)`` (the wizard scheme); ``propertyID`` is
    emitted as an ``{"@id": …}`` reference when a url is given, else omitted.

    Emitting it as a bare URI string is arguable — schema:propertyID does take
    Text|URL, and these values name WHICH scheme this is (ORCID, PubChem CID,
    DTXSID) rather than an entity the crate describes. ``profiles/models/tox.py``
    makes exactly that argument for its own ParameterValues. But it is a
    deliberate output change with gold-crate tests pinning the reference form
    (tests/test_crate_mapping_identifiers.py), so it belongs in a change of its
    own that updates them on purpose — not as a side effect of a report edit.

    Returns the added node so callers can reference it.
    """
    props: dict[str, Any] = {"@type": "PropertyValue", "name": name, "value": str(value)}
    if property_id_url:
        props["propertyID"] = {"@id": property_id_url}
    return crate.add(ContextEntity(crate, param_id(name, str(value)), properties=props))


# Per-MolecularEntity identifier fields, in the order the gold crate lists them
# (CAS first, then PubChem CID, then the EPA DTXSID). Each tuple is
# (field aliases, scheme name, propertyID url | None).
_MOLECULAR_IDENTIFIERS: tuple[tuple[tuple[str, ...], str, str | None], ...] = (
    (("cas", "casrn", "cas_number"), "CAS", None),
    (
        ("pubchem_cid",),
        "PubChem CID",
        "https://pubchem.ncbi.nlm.nih.gov/compound",
    ),
    # EPA CompTox/DSSTox substance id (#179). Appended AFTER CAS + PubChem CID so
    # existing identifier order and PropertyValue ids stay byte-stable; propertyID
    # is the CompTox chemical-details base, mirroring the PubChem-CID convention.
    (
        ("dtxsid",),
        "DTXSID",
        "https://comptox.epa.gov/dashboard/chemical/details",
    ),
    # VHP4Safety Compound Wiki item id; propertyID is the wiki's entity base.
    (
        ("compoundwiki_id",),
        "Compound Wiki",
        "https://compoundcloud.wikibase.cloud/entity",
    ),
)


def _first_field(entity: Entity, aliases: tuple[str, ...]) -> str | None:
    """The first non-empty value among ``aliases`` on ``entity`` (or None)."""
    for alias in aliases:
        value = entity.fields.get(alias)
        if value not in (None, ""):
            return str(value)
    return None


def _first_of(fields: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    """The first non-empty value among ``aliases`` in a raw field dict."""
    for alias in aliases:
        value = fields.get(alias)
        if value not in (None, "", [], {}):
            return value
    return None


def _build_identifier_pvs(
    crate: ROCrate,
    specs: tuple[tuple[tuple[str, ...], str, str | None], ...],
    entity: Entity,
) -> list[ContextEntity]:
    """The ordered identifier PropertyValue nodes for ``entity`` (empty if none)."""
    out: list[ContextEntity] = []
    for aliases, scheme_name, property_id_url in specs:
        value = _first_field(entity, aliases)
        if value is not None:
            out.append(_identifier_pv(crate, scheme_name, value, property_id_url))
    return out


@lru_cache(maxsize=1)
def _context_terms() -> frozenset[str]:
    """Every term the crate's ``@context`` defines: RO-Crate's base context plus ISA-Tox's.

    The authority for "is this a real property?". A key outside it ships as a
    bare JSON-LD key the base pass rejects, whatever its shape: ``bioassay`` is
    as absent as ``release_date``, and the snake_case AOP-Wiki vocabulary is as
    present as ``hasPart``.
    """
    from profiles.context import ISA_TOX_CONTEXT, ro_crate_context_terms

    blocks = ISA_TOX_CONTEXT if isinstance(ISA_TOX_CONTEXT, list) else [ISA_TOX_CONTEXT]
    isa_tox = frozenset(key for block in blocks if isinstance(block, dict) for key in block)
    return ro_crate_context_terms() | isa_tox


def _identifier_terms() -> tuple[str, ...]:
    """Every context term that expands to ``schema:identifier`` (``accession``, ``dsstoxId``, …)."""
    from profiles.context import ISA_TOX_CONTEXT

    ident = "http://schema.org/identifier"
    return tuple(term for block in ISA_TOX_CONTEXT for term, v in block.items() if v == ident)


def _preserved_name(field: str) -> str:
    """A field key said the way a person would read it: ``work_package`` -> "work package"."""
    return field.replace("_", " ").strip() or field


def _says_nothing(value: Any) -> bool:
    """Whether *value* is empty, or a placeholder standing in for an answer.

    The emitters' own placeholder set, imported rather than copied so the two
    cannot drift (the single-source rule eval/scorers.py already follows).

    Without this the rescue undid `_pv`: a value `_pv` refuses for saying nothing
    was re-attached here under schema:additionalProperty — the predicate
    `profiles/context.py` also maps `parameter` onto, and the one
    tox:TestSystemPreparationRequirements counts — so a process whose only stated parameter
    was "not recorded" satisfied a MUST that exists to prompt someone to go and
    fill it in (D5). #677 closed the route through constructor-consumed fields;
    `work_package` on a process, and any dropped field on a File, still carried
    placeholders into the graph.

    This does not, on its own, make that MUST falsifiable: any unowned field
    holding a REAL value still satisfies it, which matters more once the
    fabricated culture-medium default is gone. It stops the crate asserting a
    value nobody supplied, which is the narrower and checkable claim.
    """
    if value in (None, "", [], {}):
        return True
    return isinstance(value, str) and value.strip().casefold() in _PLACEHOLDER_VALUES


def _preserve_unowned_fields(state: CrateState, crate: ROCrate, idx: dict[str, Any]) -> None:
    """Keep a field the build cannot emit, as a ``PropertyValue``, instead of deleting it.

    ``_scalar_props`` deletes a key the JSON-LD context does not define, and it
    must: emitting one fails BASE conformance in a way nobody can repair by
    editing the crate, because it is regenerated from state on every build.

    Deleting was never the only option, though. ``schema:additionalProperty``
    takes a PropertyValue node, the context defines it, and the crate already
    uses it for ISA characteristics — so the value can be kept in a form that
    validates. ``work_package`` and ``project_reference`` reached a real build,
    were declared by no entity type (so :mod:`builder.tools.rehome` had nowhere
    to route them) and were dropped: a WP number somebody typed deliberately,
    deleted for being unmodelled rather than for being wrong.

    A plain ``PropertyValue`` node, NOT ``ParameterValue``: that class stamps
    ``additionalType: "ParameterValue"``, which asserts the value is an ISA
    experimental parameter. A work-package number is not one, and saying so would
    be inventing a claim about the data in the act of rescuing it.

    Runs after the index is complete, so every entity has a built node to hang
    the property on, and after ``rehome_misplaced_fields`` has already moved
    anything that had a home — what reaches here is what nothing else could
    place.
    """
    root = crate.root_dataset
    # Two chemicals that mint one @id are written as one node, which the first in
    # state describes (`_add_leaves`). A later one gave it only its name, so what
    # is kept of it here would describe that node as another sample.
    chemical_nodes: set[str] = set()
    for entity in state.list_entities():
        node = idx.get(f"{entity.type}:{entity.entity_id}") or idx.get(entity.entity_id)
        if entity.type == "MolecularEntity" and node is not None:
            if node.id in chemical_nodes:
                continue
            chemical_nodes.add(node.id)
        # A field a process constructor consumes is NOT unowned: the constructor
        # mints the parameter. Scoped to LabProcess, because the same name on
        # another entity really is unowned — `detection_instrument` on a File is
        # consumed by nothing and must still be kept (#677).
        consumed = _process_constructor_fields() if entity.type == "LabProcess" else frozenset()
        if node is root and _is_root_contact(root, entity.fields.get("contact"), idx):
            consumed = frozenset({"contact"})  # the sole Investigation's, stated once
        if entity.type == "Organization" and str(entity.fields.get("addressCountry") or "").strip():
            consumed = frozenset(_COUNTRY_FIELDS)  # stated once, on its address (_attach_country)
        if entity.type == "CellLineSample":
            # Stated once, as characteristics. Scoped to the source of cells: a
            # chemical's supplier and lot number are no characteristic of cells.
            consumed = frozenset(a for c in _CELL_LINE_CHARACTERISTICS for a in c.aliases)
        if entity.type in _AOP_TYPES:
            consumed = consumed | frozenset(AOP_WIKI_FIELDS)
        leftovers = {
            key: value
            for key, value in entity.fields.items()
            if field_would_be_dropped(key)
            and key not in consumed
            # A link to the rest of a pathway is never written, on any entity.
            and key not in AOP_LINK_FIELDS
            and not _says_nothing(value)
        }
        if not leftovers:
            continue
        if node is None:
            # No built node to attach to — nothing to do, and inventing one to
            # hold a stray field would put an entity in the crate that the crate
            # does not otherwise describe.
            continue
        for key, value in leftovers.items():
            text = str(value)
            prop = crate.add(
                ContextEntity(
                    crate,
                    param_id(key, text),
                    properties={
                        "@type": "PropertyValue",
                        "name": _preserved_name(key),
                        "value": text,
                    },
                )
            )
            node.append_to("additionalProperty", prop)
            logger.info(
                "Kept %r on %s as a PropertyValue (no entity type declares it)",
                key,
                entity.entity_id,
            )


# Spellings ``_build_process`` reads from state and maps onto a constructor's own
# parameter name, so they are consumed without appearing in any signature. The
# tool spec advertises these, and the tox profile's violation message names them.
_PROCESS_FIELD_ALIASES = frozenset(
    {"data_calculation_and_statistics", "computational_tool", "parameters"}
)


@lru_cache(maxsize=1)
def _process_constructor_fields() -> frozenset[str]:
    """State fields a typed LabProcess constructor consumes into a parameter.

    Derived from the constructors rather than listed, because a list drifts: the
    dropped-field set names ``units``, ``assay_kit`` and ``substrate`` as "kwargs
    threaded into the typed subtype constructors" and never gained
    ``detection_instrument``, ``instrument_manufacturer``, ``measured_entity`` or
    ``technical_replicate``. Those four went on looking unowned, so
    :func:`_preserve_unowned_fields` "kept" each one as a second PropertyValue
    beside the parameter the constructor had already minted from it — 18 of the
    reference crate's 99 PropertyValue nodes, carrying no information (#677).

    ``properties`` and ``add`` are ``ContextEntity``'s own construction
    arguments, not crate fields, and are excluded.
    """
    import inspect

    from profiles.models import tox

    fields: set[str] = set()
    for attribute in dir(tox):
        if not attribute.startswith("LabProcess"):
            continue
        model = getattr(tox, attribute)
        if not isinstance(model, type):
            continue
        try:
            signature = inspect.signature(model.__init__)
        except (TypeError, ValueError):  # pragma: no cover — a C-level __init__
            continue
        fields.update(
            name
            for name in signature.parameters
            if name not in ("self", "crate", "properties", "add")
        )
    return frozenset(fields | _PROCESS_FIELD_ALIASES)


def field_would_be_dropped(field: str) -> bool:
    """Whether :func:`_scalar_props` would DELETE *field* rather than emit it.

    The one copy of the drop rule, asked as a question: ``_scalar_props`` itself,
    :mod:`builder.tools.rehome` (which moves such a field to the entity that
    consumes it) and :func:`_preserve_unowned_fields` (which keeps whatever is
    left as a PropertyValue) all consult it, so none can drift from the others.

    A field is dropped when no term of the crate's ``@context`` defines it under
    its own spelling or its camelCase one, and the reference/structural pipelines
    do not consume it. The key's shape plays no part.
    """
    owned = _REF_FIELDS | _STRUCT_FIELDS
    if field.startswith("@") or field in owned or field in _context_terms():
        return False
    renamed = _camel_case(field)
    return renamed not in _context_terms() and renamed not in owned


def _scalar_props(entity: Entity, skip: tuple[str, ...] = ()) -> dict[str, Any]:
    """Plain-value properties of an entity (references/discriminators removed).

    A key is emitted only when the crate's ``@context`` defines it
    (:func:`_context_terms`), whatever its shape: a snake_case AOP-Wiki term
    (``short_name``) is kept, and an invented single word (``bioassay``,
    ``endpoint``) is not. The properties that link a pathway to its events and one
    event to another, and an event's type (:data:`AOP_WIKI_FIELDS`), are never
    emitted: the rest of a pathway is on AOP-Wiki.
    Emitting an undefined key produces a bare JSON-LD key that fails BASE with
    "not allowed in the compacted format" — a failure the agent cannot fix by
    editing the crate, because the key is regenerated from state on every build.
    :func:`field_would_be_dropped` is the rule; :func:`_preserve_unowned_fields`
    keeps such a value as a PropertyValue on the same entity.

    A key the context defines only under its camelCase spelling is renamed to it:
    ``measurement_method`` IS ``measurementMethod``, and dropping it threw away an
    answer the crate then reported as missing. An explicit camelCase value already
    on the entity wins, since that one was written deliberately. A ``None`` value
    says nothing and is not emitted.

    The mapper's OWN snake_case inputs (``pubchem_cid``, ``dest_path``,
    ``process_type``, ``cell_seeding_density``, …) never reach here: they are
    consumed upstream into identifiers, parameters and paths, and listed in
    ``_REF_FIELDS`` / ``_STRUCT_FIELDS`` / the caller's ``skip``.
    """
    drop = _REF_FIELDS | _STRUCT_FIELDS | set(AOP_WIKI_FIELDS) | set(skip)
    props: dict[str, Any] = {}
    for key, value in entity.fields.items():
        if key in drop or key.startswith("@") or value is None:
            continue
        if field_would_be_dropped(key):
            logger.debug(
                "%r is not a JSON-LD term; keeping it on %s as a PropertyValue",
                key,
                entity.entity_id,
            )
            continue
        if key in _context_terms():
            props[key] = value
            continue
        renamed = _camel_case(key)
        if renamed in drop:
            # A real term the build holds back, and its alias with it: the
            # reference pipeline owns it (it resolves the value to an entity,
            # drops prose that names nothing, and reads the alias where the
            # reference is wired), or the caller's `skip` excludes it
            # (`dsstoxId` on a Study or Assay, #739). Emitting it here as a
            # scalar would smuggle a literal past either rule.
            continue
        if renamed not in entity.fields:
            props.setdefault(renamed, value)
    return props


def _is_prose(value: Any) -> bool:
    """Whether *value* is a phrase a human wrote, not a reference that failed.

    Separates the two ways a string can arrive in a reference-typed field. An
    entity id and an IRI are single tokens — ``bao``,
    ``http://…/bao#BAO_0010196`` — so one that resolves to nothing is a BROKEN
    reference, and emitting it would ship a dangling pointer as though it were
    data (the #180 guard, still enforced).

    A phrase with spaces was never going to be an id. "T4 uptake; parallel
    CellTiter-Glo ATP cell-viability control" is a scientist describing their
    method, and for the one property whose shape reads
    ``sh:or [sh:datatype xsd:string] [sh:class schema:DefinedTerm]`` that IS a
    conformant answer. Dropping it deleted the answer and left the crate
    reporting the method as missing.
    """
    text = value if isinstance(value, str) else ""
    return bool(text.strip()) and any(ch.isspace() for ch in text.strip())


def _camel_case(key: str) -> str:
    """``measurement_method`` -> ``measurementMethod``."""
    head, *rest = key.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _bare_doi(raw: str) -> str:
    """Strip a DOI's URL or CURIE prefix down to the bare ``10.xxxx/...`` form.

    Recognises ``https://doi.org/`` / ``http://doi.org/`` URL forms and a ``doi:``
    CURIE prefix (case-insensitive). Returns the input unchanged when no prefix is
    present (it is already bare). Used to rebuild the canonical
    ``https://doi.org/<bare>`` @id from whatever DOI form a field carries (#179).
    """
    value = raw.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/"):
        if value.startswith(prefix):
            return value[len(prefix) :]
    if value.lower().startswith("doi:"):
        return value[len("doi:") :]
    return value


def _registry_iri(prefix: str, local: str) -> str | None:
    """*local* as an IRI in *prefix*'s namespace, when it is an identifier there.

    The form is the registry's own (`profiles.identifier_namespaces`), the same the
    ISA-Tox shapes check, so an identifier written as `http://orcid.org/…` or
    `https://dx.doi.org/…` is written as the address the shape expects instead of
    becoming a finding the build caused. ``None`` for anything that does not match:
    the caller keeps what it was given, and the shape reports it.
    """
    if re.search(value_pattern(prefix), local):
        return uri_prefix(prefix) + local
    return None


def _bare_orcid(raw: Any) -> str:
    """The iD an ``orcid`` field states, without the address it may be written at.

    A final ``x`` is written ``X`` where that makes it an ORCID iD, the one
    difference in spelling that is not a difference in iD. Anything else is
    returned as given, for the shape to report.
    """
    bare = str(raw).strip().rstrip("/").rsplit("/", 1)[-1]
    return bare.upper() if _registry_iri("orcid", bare.upper()) else bare


# The field that states the registry identifier `_mint_id` identifies an entity
# by, and the address a bare identifier is written under.
_REGISTRY_FIELDS: dict[str, tuple[tuple[str, ...], str]] = {
    "Person": (("orcid",), "https://orcid.org/"),
    "Organization": (("ror",), "https://ror.org/"),
    "CellLineSample": (("accession", "rrid"), "https://www.cellosaurus.org/"),
    "Publication": (("doi", "identifier"), "https://doi.org/"),
}


def _stated_addresses(entity: Entity) -> list[str]:
    """The forms a reference may hold for an entity a registry identifies.

    :func:`_mint_id` writes the registry's own address. A reference written
    before the entity had it, or copied from the deposit, holds the identifier as
    the field states it (``http://orcid.org/…``, a bare iD) or the address that
    form was written at. The build index knows the entity by each, as it knows a
    chemical by each of its addresses (:func:`_compound_addresses`), so such a
    reference reaches the node instead of pointing beside it.
    """
    fields, base = _REGISTRY_FIELDS.get(entity.type, ((), ""))
    forms: list[str] = []
    for name in fields:
        value = str(entity.fields.get(name) or "").strip()
        if not value:
            continue
        forms.append(value)
        if "://" in value:
            continue
        bare = _bare_doi(value) if entity.type == "Publication" else value.lstrip("/")
        if entity.type != "Publication" or bare.startswith("10."):
            forms.append(base + bare)
    return forms


def _compound_wiki_iri(entity: Entity) -> str | None:
    """The Compound Wiki address of a MolecularEntity a lookup found there, or None.

    ``resolve_compound`` asks the wiki which one item states the InChIKey the
    lookup returned, and records the ``compoundwiki_id`` it writes as looked up.
    Only that record makes the id an address: an id a caller, a model or a person
    wrote stays an identifier value, and a value that is no bare ``Q`` id is never
    joined into an address (D5).
    """
    status = entity.get_field_status("compoundwiki_id")
    wiki_id = str(entity.fields.get("compoundwiki_id") or "")
    if status is None or status.source != "lookup" or not re.fullmatch(r"Q[0-9]+", wiki_id):
        return None
    return f"{COMPOUND_WIKI}/entity/{wiki_id}"


def _compound_addresses(entity: Entity) -> list[str]:
    """The addresses a MolecularEntity is known by, the one that identifies it first.

    Its Compound Wiki item where a lookup found one, its PubChem compound and its
    ChEBI PURL, where it has them. :func:`_mint_id` takes the first as the
    ``@id``; a reference may hold any of them, and the build index knows the
    chemical by each.
    """
    cid = entity.fields.get("pubchem_cid")
    found = (
        _compound_wiki_iri(entity),
        f"https://pubchem.ncbi.nlm.nih.gov/compound/{cid}" if cid else None,
        _chebi_purl(entity),
    )
    return [address for address in found if address]


def _chebi_purl(entity: Entity) -> str | None:
    """The resolvable ChEBI PURL for a ChEBI-fallback MolecularEntity, or None.

    ``lookup_compound``'s ChEBI fallback (no PubChem CID) carries the
    dereferenceable ontology IRI on ``sameAs`` as an ``{"@id": <PURL>}`` node and
    the ChEBI CURIE on ``chebiId`` (the OLS ``short_form`` ``CHEBI_<n>`` or the
    ``CHEBI:<n>`` colon form). Prefer the ``sameAs`` PURL verbatim when it is a
    ChEBI obo IRI, else derive ``http://purl.obolibrary.org/obo/CHEBI_<n>`` from
    the ``chebiId`` CURIE. Returns None when neither is present so the caller falls
    back to the local fragment — never fabricating an id (D5).
    """
    same_as = entity.fields.get("sameAs")
    iri = same_as.get("@id") if isinstance(same_as, dict) else same_as
    if isinstance(iri, str) and "obo/CHEBI_" in iri:
        return iri.strip()
    chebi_id = entity.fields.get("chebiId")
    if chebi_id:
        num = str(chebi_id).strip().replace("CHEBI:", "CHEBI_")
        if num.startswith("CHEBI_"):
            return f"http://purl.obolibrary.org/obo/{num}"
    return None


def _mint_id(entity: Entity, folders: dict[tuple[str, str], str] | None = None) -> str:
    """A spec-correct @id: a folder or resolvable URI when available, else `#`-fragment.

    A Study or an Assay that *folders* (:func:`dataset_folders`) gives a folder
    is that folder: its path percent-encoded as a File's is, ending in ``/``,
    which is the id ro-crate-py gives the directory Dataset. Fragment @ids are
    type-qualified (``#Sample_my_cell``) so two entities of different types
    sharing an ``entity_id`` produce distinct @ids and ro-crate-py never
    silently merges them in the graph (see Issue #57).
    """
    t, f, eid = entity.type, entity.fields, entity.entity_id
    if t in ("Study", "Assay") and (folder := (folders or {}).get((t, eid))):
        return urllib.parse.quote(folder) + "/"
    if t == "Person" and f.get("orcid"):
        o = str(f["orcid"]).strip()
        if canonical := _registry_iri("orcid", _bare_orcid(o)):
            return canonical
        return o if o.startswith("http") else f"https://orcid.org/{o}"
    if t == "Organization" and f.get("ror"):
        r = str(f["ror"]).strip()
        if canonical := _registry_iri("ror", r.rstrip("/").rsplit("/", 1)[-1].lower()):
            return canonical
        return r if r.startswith("http") else f"https://ror.org/{r.lstrip('/')}"
    if t == "MolecularEntity":
        # A chemical is identified by its Compound Wiki address where a lookup
        # found it there, and by its PubChem address otherwise. A ChEBI-fallback
        # compound (no CID) carries a resolvable ChEBI PURL on sameAs / chebiId —
        # use it instead of a `#MolecularEntity_<eid>` fragment so the @id is
        # externally resolvable (#179, D5: only ids the lookup produced).
        addresses = _compound_addresses(entity)
        if addresses:
            return addresses[0]
        # An address on the Compound Wiki that the chemical was given as its own id
        # is no lookup's answer, so the chemical keeps a local id (D5).
        host = eid.partition("://")[2].partition("/")[0]
        if host.lower() == COMPOUND_WIKI.partition("://")[2]:
            return "#" + _slug(t) + "_" + eid
    if t == "CellLineSample":
        # A Cellosaurus accession IS the cell line's identifier, and it
        # dereferences. Minting `#CellLineSample_cell_cho_k1` next to a field
        # holding CVCL_0214 published a private handle for something the world
        # already has a public name for — the same crate would not merge with
        # anyone else's, and a reader could not follow it. Person/ORCID,
        # Organization/ROR, MolecularEntity/PubChem and Publication/DOI already
        # work this way; the cell line was the gap.
        accession = str(f.get("accession") or f.get("rrid") or "").strip()
        accession = accession.removeprefix("RRID:").removeprefix("CVCL:").strip()
        tail = accession.rstrip("/").rsplit("/", 1)[-1].upper()
        if tail.startswith("CVCL_") and (canonical := _registry_iri("cellosaurus", tail[5:])):
            return canonical
        if accession.startswith("http"):
            return accession
        if accession.upper().startswith("CVCL_"):
            return f"https://www.cellosaurus.org/{accession}"
    if t == "Publication":
        # Recognise a DOI on either `doi` or `identifier` in URL, CURIE, or bare
        # form. The real drafting path never sets a `doi` field — Crossref returns the
        # DOI as the full URL `https://doi.org/10...` on `identifier` (#179).
        # Because that value does not start with the literal `"10."`, the old
        # branch fell through to a `#Publication_...` fragment, so the auto-wired
        # root `citation` referenced a fragment @id and the base check
        # ro-crate-1.2_19.1 failed ("Citation … must be an absolute URI"). Minting
        # the absolute `https://doi.org/<bare>` URL keeps the citation @id valid.
        raw = str(f.get("doi") or f.get("identifier") or "").strip()
        is_doi = raw.startswith("10.") or "doi.org/" in raw or raw.lower().startswith("doi:")
        if is_doi:
            if canonical := _registry_iri("doi", _bare_doi(raw)):
                return canonical
            return raw if raw.startswith("http") else f"https://doi.org/{_bare_doi(raw)}"
    if eid.startswith(("#", "http://", "https://", "./")) or "://" in eid:
        return eid
    return "#" + _slug(t) + "_" + eid


def dataset_folders(state: CrateState) -> dict[tuple[str, str], str]:
    """The folder of the deposit each Study and Assay that has one is identified by (#852).

    "The folder tree is the depositor's own statement of what the studies and
    assays are." A Study or an Assay whose files lie in one folder that is its
    alone is that folder in the crate. The result is keyed by ``(type,
    entity_id)`` and gives the folder's path relative to the crate root; an
    entity left out has no folder and keeps its local id.

    A folder counts only if the scan saw a file in it. It is never the deposit
    root, which is the Investigation, never one that another Study or Assay takes
    or that is nested with another's, and never one that holds a file placed on
    another Assay, or for a Study on an entity not its own. The evidence, in this
    order:

    * The labelling the checks accepted (``deposit_structure`` from the model),
      when it is relative to the crate root. An Assay takes the one assay folder
      that holds its files, and when none of its files lies in an assay folder,
      the only one, if the labelling and the state each have one assay. A Study
      takes its study folder the same way.
    * Without such a labelling, the deepest folder common to the deposited files
      placed on the entity. An Assay that holds every deposited file takes none
      this way: the folder that holds them all is the deposit's or its study's,
      not one assay's.

    Placed means what ``attach_files`` writes, the entity's ``hasPart``. A file
    the build adds itself, such as a step's result, a protocol it places or the
    condition table, is no evidence. A Study's folder holds the folders of its
    Assays, and without a labelling the files placed on them as well; where a
    Study and an Assay would take one folder the Assay takes it.
    """
    input_path = state.metadata.input_path
    if not input_path:
        return {}
    # The scan records each file under the resolved input folder, so its crate
    # path is the rest of its path: what `provenance._scanned_dest` gives it.
    root = Path(input_path).resolve()
    inside = os.path.join(str(root), "")
    deposited: set[str] = set()
    seen: set[str] = set()
    for scanned in state.scanned_files:
        path = os.path.normpath(os.path.join(root, scanned.path))
        if not path.startswith(inside):
            continue
        relative = path[len(inside) :].replace(os.sep, "/")
        deposited.add(relative)
        parts = relative.split("/")[:-1]
        seen.update("/".join(parts[:end]) for end in range(1, len(parts) + 1))
    studies, assays = state.list_entities("Study"), state.list_entities("Assay")
    placed: dict[tuple[str, str], list[str]] = {
        (entity.type, entity.entity_id): _placed_files(state, entity, deposited)
        for entity in (*studies, *assays)
    }

    labelled = _labelled_studies(state, root)
    proposed: dict[tuple[str, str], str] = {}
    for key, files in placed.items():
        if labelled is None:
            wholesale = key[0] == "Assay" and set(files) == deposited
            folder = _common_folder(files) if files and not wholesale else None
        elif key[0] == "Assay":
            labels = [assay["folder"] for study in labelled for assay in study["assays"]]
            folder = _labelled_folder(files, labels, len(assays))
        else:
            folder = _labelled_folder(files, [study["folder"] for study in labelled], len(studies))
        if folder in seen:
            proposed[key] = folder

    def nested(one: str, other: str) -> bool:
        return _contains(one, other) or _contains(other, one)

    def holds_files_of(folder: str, keys: list[tuple[str, str]]) -> bool:
        return any(_contains(folder, path) for key in keys for path in placed[key])

    folders: dict[tuple[str, str], str] = {}
    for assay in assays:
        key = ("Assay", assay.entity_id)
        folder = proposed.get(key)
        others = [other for other in placed if other[0] == "Assay" and other != key]
        if folder is None or any(nested(folder, proposed[o]) for o in others if o in proposed):
            continue
        if holds_files_of(folder, others):
            continue
        folders[key] = folder
    assay_folders = dict(folders)
    for study in studies:
        key = ("Study", study.entity_id)
        folder = proposed.get(key)
        others = [other for other in proposed if other[0] == "Study" and other != key]
        if folder is None or any(nested(folder, proposed[other]) for other in others):
            continue
        own = {("Assay", a.entity_id) for a in assays if a.fields.get("study_id") == key[1]}
        if any(_contains(taken, folder) for taken in assay_folders.values()):
            continue  # an Assay takes the folder, or one around it
        if any(_contains(folder, at) != (other in own) for other, at in assay_folders.items()):
            continue  # an Assay of its own lies outside it, or another's inside
        if labelled is None and any(
            not _contains(folder, path) for assay in own for path in placed[assay]
        ):
            continue  # without a labelling, an Assay of its own lies where its files do
        strangers = [other for other in placed if other != key and other not in own]
        if holds_files_of(folder, strangers):
            continue
        folders[key] = folder
    return folders


def _placed_files(state: CrateState, entity: Entity, deposited: set[str]) -> list[str]:
    """The crate paths of the deposited files ``attach_files`` placed on *entity*."""
    paths = []
    for key in ("hasPart", "has_part"):
        value = entity.fields.get(key)
        for ref in value if isinstance(value, list) else [value]:
            ref_id = ref.get("@id") if isinstance(ref, dict) else ref
            member = state.get_entity(str(ref_id)) if ref_id else None
            if member is not None and member.type == "File":
                if (path := _file_dest(member)) in deposited:
                    paths.append(path)
    return paths


def _common_folder(paths: list[str]) -> str:
    """The deepest folder that holds every one of *paths*: ``"."`` when only the root does."""
    common: list[str] = []
    for level in zip(*(path.split("/")[:-1] for path in paths)):
        if len(set(level)) > 1:
            break
        common.append(level[0])
    return "/".join(common) or DEPOSIT_ROOT


def _labelled_studies(state: CrateState, root: Path) -> list[dict[str, Any]] | None:
    """The studies of the labelling the checks accepted, when its folders are crate paths.

    The labelling is relative to the folder that was scanned, the first approved
    root as ``build._derive_structure`` reads it, and the crate to the input path.
    Where the two differ, a labelled folder is not a path of the crate, and the
    labelling is not used.
    """
    structure = state.deposit_structure
    if not structure or structure.get("source") != "model":
        return None
    approved = sorted(state.approved_scan_roots)
    scanned_from = approved[0] if approved else state.metadata.input_path
    try:
        if not scanned_from or Path(scanned_from).resolve() != root:
            return None
        return normalise_structure(structure)["studies"]
    except (OSError, ValueError):
        return None


def _labelled_folder(files: list[str], folders: list[str], entities: int) -> str | None:
    """The one labelled folder that holds *files*.

    With none of *files* in a labelled folder, the only folder there is, when the
    state has one entity to take it.
    """
    holding = {
        folder
        for folder in folders
        if folder != DEPOSIT_ROOT and any(_contains(folder, path) for path in files)
    }
    if len(holding) == 1:
        return holding.pop()
    if not holding and len(folders) == 1 and entities == 1:
        return folders[0]
    return None


def entity_for_crate_id(state: CrateState, crate_id: str, *, files: bool = True) -> Entity | None:
    """The state entity whose node in the crate has *crate_id*, or None.

    A finding, a reference or a tool argument names an entity by the ``@id`` the
    crate gave it, and everything that turns that id back into a state entity
    asks here. The match is exact: the ``./`` a validator puts before a relative
    id is removed as a prefix, and an entity is found by the id of its node and
    by the ``#<Type>_<entity_id>`` fragment it would have without a path, an
    address or a folder. The id of a File's node is its path percent-encoded,
    which is the id ro-crate-py gives it, and that of any other the one
    :func:`_mint_id` gives it. A Study or an Assay is therefore found by the
    folder it is identified by (:func:`dataset_folders`, asked only for an id that
    ends in ``/``) and by the local id it had before it took one. A metadata-only
    crate describes a file or a folder it leaves out at ``#`` and the id it has
    with its payload (``builder._leave_files_out``), and that id finds it too
    when no node has it as its own. *files* False leaves Files out, for a caller
    that reports a finding on a file rather than acting on it.
    """
    candidate = str(crate_id or "").removeprefix("./")
    if candidate in ("", "."):
        return None
    folders = dataset_folders(state) if candidate.endswith("/") and "://" not in candidate else None
    left_out: Entity | None = None
    for entity in state.list_entities():
        if entity.type == "File" and not files:
            continue
        node_id = (
            urllib.parse.quote(Path(_file_dest(entity)).as_posix())
            if entity.type == "File"
            else _mint_id(entity, folders)
        )
        if candidate in (node_id, "#" + _slug(entity.type) + "_" + entity.entity_id):
            return entity
        relative = not node_id.startswith("#") and "://" not in node_id
        if left_out is None and relative and candidate == "#" + node_id:
            left_out = entity
    return left_out


def _contain_dest(raw: str, fallback: str) -> str:
    """Contain a crate-relative ``dest_path`` so it can never escape the crate
    output dir (#167).

    ``ro-crate-py`` writes a File at ``output_dir / dest_path`` and only blocks
    *absolute* dest paths, so an LLM/injection-set ``../../../escaped.csv`` would
    write source bytes **outside** the crate. This normalises *raw*, rejects an
    absolute path or any ``..`` component that climbs out of the crate root, and
    falls back to a safe in-crate *fallback* (``data/<slug>``) when the requested
    destination would escape. A remote URL is left untouched (it is not a write).
    """
    if raw.startswith(("http://", "https://")) or raw.startswith("#"):
        return raw
    # Absolute paths (POSIX or drive/UNC) can never stay inside the crate root.
    pure = Path(raw)
    if pure.is_absolute() or raw.startswith(("/", "\\")):
        logger.warning("Refusing absolute dest_path %r; falling back to %r", raw, fallback)
        return fallback
    # Normalise and reject anything that climbs above the crate root.
    normalized = PurePosixPath(os.path.normpath(raw.replace("\\", "/")))
    parts = normalized.parts
    if not parts or parts[0] in ("..", os.pardir) or any(p == ".." for p in parts):
        logger.warning("Refusing traversal dest_path %r; falling back to %r", raw, fallback)
        return fallback
    return normalized.as_posix()


def _file_dest(fe: Entity) -> str:
    """A relative URI path for a File data entity, contained to the crate root.

    The destination is sandboxed (#167): a traversal/absolute ``dest_path`` set
    by the LLM (or via prompt injection) is refused and replaced with the safe
    ``data/<slug>`` fallback so no payload byte is ever written outside the crate
    output directory.
    """
    f = fe.fields
    fallback = f"data/{_slug(f.get('name') or fe.entity_id)}"
    path = f.get("dest_path") or f.get("path") or f.get("contentUrl")
    if not path:
        return fallback
    return _contain_dest(str(path), fallback)


def _known_file_size(state: CrateState, fe: Entity, input_path: str | None) -> int | None:
    """Bytes for a drafted File, from whatever already knows — never a guess.

    Three places may know, in order of authority: the entity's own
    ``contentSize``, the scan that measured the file, and the file itself. A
    drafted File that matches none of them has no size stated, which is correct:
    a synthesized placeholder describes no bytes on disk.

    This exists because the size used to depend on HOW a file entered the crate.
    The scanned-file loop set it; the drafted-File loop emitted only the entity's
    own fields; and a file that was BOTH drafted and scanned took the drafted path
    and was skipped by the scanned one as already covered. So the same file in the
    same crate carried a size or not depending on which tool created it — two
    exports of one session differed on exactly this.
    """
    existing = fe.fields.get("contentSize")
    if existing:
        try:
            return int(str(existing))
        except (TypeError, ValueError):
            pass  # a malformed value is replaced below, not propagated

    if (fc := _scan_record(state, fe, input_path)) is not None:
        return int(fc.size)

    source = _file_source(fe, input_path)
    if source:
        try:
            return Path(source).stat().st_size
        except OSError:
            logger.debug("Could not size %s for contentSize", source, exc_info=True)

    return None


def _scanned_class(state: Any, fe: Entity) -> str | None:
    """What the scan called this file, or ``None`` if it holds no record of it.

    The record is :func:`_scan_record`'s, as for :func:`_known_file_size`: the two
    answer questions about the same file from the same inventory.

    :func:`~builder.tools.document_discovery.classification_of` is the accessor
    rather than the raw field, so a session saved before the scan stamped its
    records (#591) is derived from what the record already holds instead of
    being treated as unclassified.
    """
    from builder.tools.document_discovery import classification_of

    input_root = state.metadata.input_path
    fc = _scan_record(state, fe, input_root)
    return classification_of(fc, input_root=input_root or "") if fc is not None else None


def _scan_record(state: Any, fe: Entity, input_path: str | None) -> Any:
    """The scan's record of the file *fe* describes, or ``None`` if it holds none.

    The record at the file's own path, the destination
    :func:`~builder.tools.provenance._scanned_dest` gives a scanned file, else the
    scan's only file of that name. A file of that name elsewhere is another file:
    S-VHPS28 has a README.txt in every assay folder, and each took the size of the
    one at the top of the deposit (#940).
    """
    from builder.tools.provenance import _scanned_dest

    dest = _file_dest(fe)
    scanned = getattr(state, "scanned_files", []) or []
    namesakes = [fc for fc in scanned if fc.filename == Path(dest).name]
    for fc in namesakes:
        if _scanned_dest(fc.path, fc.filename, input_path) == dest:
            return fc
    return namesakes[0] if len(namesakes) == 1 else None


def _file_source(fe: Entity, input_path: str | None) -> str | None:
    """Resolve the on-disk source for a File data entity, or ``None`` (#128).

    Returns an absolute path when the referenced file exists locally, so
    ``ro-crate-py`` copies it into the crate payload at ``crate.write()`` time
    (its ``_copy_file`` skips the copy when source and dest are the same file, so
    in-place builds where ``output_path == input_path`` are safe). Returns
    ``None`` for remote (``http(s)://``) references or files not found on disk —
    leaving the File as a metadata-only reference rather than a phantom copy.

    Security (#167): when ``input_path`` is known, a source is refused unless its
    **realpath** stays inside ``input_path``. This contains a symlink whose
    target escapes the input tree (the resolved path is what gets matched), so
    injection cannot package an arbitrary local file into the shareable crate.
    """
    f = fe.fields
    raw = f.get("path") or f.get("contentUrl") or f.get("dest_path")
    if not raw:
        return None
    raw = str(raw)
    if raw.startswith(("http://", "https://")):
        return None
    src = Path(raw)
    if not src.is_absolute() and input_path:
        src = Path(input_path) / raw
    if not src.is_file():
        return None
    # Contain against the input tree: refuse a source whose realpath escapes
    # ``input_path`` (e.g. a symlink pointing outside it). With no input_path we
    # cannot define a boundary, so fall back to the prior is_file() behaviour.
    if input_path:
        from builder.tools.scanner import _contain

        if _contain(src, {str(Path(input_path).resolve())}) is None:
            logger.warning(
                "Refused file %s: it resolves outside the input folder %s.",
                src,
                input_path,
            )
            return None
    return str(src)


def _resolve_many(idx: dict[str, Any], value: Any) -> list[Any]:
    """Resolve an entity reference (id, {@id}, or list thereof) to crate entities.

    Resolution order:
    1. Exact match on ``key``
    2. Strip a leading ``#`` and try again
    3. Try type-qualified fragments (``#Sample_cell_01``) via ``_resolve_typed``
       so references from state's bare ``entity_id`` can still resolve when
       ``_mint_id`` has type-qualified the fragment (Issue #57).
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    out: list[Any] = []
    for v in items:
        key = v.get("@id") if isinstance(v, dict) else v
        if key is None:
            continue
        ent = idx.get(key) or idx.get(str(key).lstrip("#"))
        if ent is not None:
            out.append(ent)
            continue
        # Fallback: try type-qualified lookup (bare entity_id → typed fragment)
        for etype in _ENTITY_TYPES:
            typed_key = f"{etype}:{key}"
            frag_key = "#" + _slug(etype) + "_" + str(key).lstrip("#")
            ent = idx.get(typed_key) or idx.get(frag_key)
            if ent is not None:
                out.append(ent)
                break
    return out


# Known entity types for typed-id resolution fallback.
_ENTITY_TYPES = (
    "Investigation",
    "Study",
    "Assay",
    "LabProcess",
    "LabProtocol",
    "Sample",
    "CellLineSample",
    "MolecularEntity",
    "Person",
    "Organization",
    "Publication",
    "DefinedTerm",
    "PropertyValue",
    "File",
    "AdverseOutcomePathway",
    "KeyEvent",
    "KeyEventRelationship",
)


def _resolve_one(idx: dict[str, Any], value: Any) -> Any:
    found = _resolve_many(idx, value)
    return found[0] if found else None


def _idx_add(idx: dict[str, Any], entity: Entity, node: Any) -> Any:
    """Register ``node`` in ``idx`` under both bare and type-qualified keys.

    The bare ``entity.entity_id`` key preserves backward compatibility for
    cross-references that use bare entity IDs. The type-qualified key
    ``{type}:{entity_id}`` guarantees uniqueness when two entity types
    share the same ``entity_id`` (e.g. Sample and CellLineSample, Issue #57).

    Returns ``node`` for chaining.
    """
    bare = entity.entity_id
    typed = f"{entity.type}:{bare}"
    idx[typed] = node
    if bare not in idx:
        idx[bare] = node
    for address in _stated_addresses(entity):
        idx.setdefault(address, node)
    return node


def _written_as_one(idx: dict[str, Any], entity: Entity, node: Any, kind: str) -> None:
    """Write *entity* as *node*, the one already at the ``@id`` it would take.

    Two entities one registry identifier names are one thing and one node: two
    names the Compound Wiki holds as one item, a person drafted twice with one
    ORCID iD written two ways. The first in state describes the node, the name of
    a later one is an alternate name, and a reference to either reaches it.
    ``crate.add`` would replace the first without a word.
    """
    name = entity.fields.get("name")
    if name and name not in (node.get("name"), *_child_ids(node, "alternateName")):
        node.append_to("alternateName", name)
    logger.info(
        "%s is written as the %s already at %s", entity.entity_id, kind, node.id
    )
    _idx_add(idx, entity, node)


# ---------------------------------------------------------------------------
# Root, conformance & contextual/leaf entities
# ---------------------------------------------------------------------------


# Values a crate must carry under TWO predicates because the two profiles it
# declares ask for the same thing in different vocabularies. Each pair is
# (key the builder emits, key that mirrors it) — both are context terms, so the
# mirror lands on the second profile's IRI. Kept as data, not four call sites,
# so adding a profile means adding a row.
_PROFILE_MIRRORED_KEYS: tuple[tuple[str, str], ...] = (("parameter", "parameterValue"),)


def _mirror_profile_predicates(crate: ROCrate) -> None:
    """Re-emit values that two declared profiles name differently.

    A process's parameters are ``schema:additionalProperty`` to schema.org (and
    to our own tox shapes) and ``bioschemas:parameterValue`` to the ISA profile.
    Both are true, and a crate declaring conformance to both owes the reader
    both — writing only one leaves half the shapes looking at an IRI that is not
    there, which reads as missing data when the parameters are right in the
    node.

    The mirror is a reference to the SAME PropertyValue nodes, not a copy, so
    the graph gains a predicate rather than duplicate entities.
    """
    for entity in crate.get_entities():
        for source, mirror in _PROFILE_MIRRORED_KEYS:
            value = entity.get(source)
            if value not in (None, "", [], {}) and entity.get(mirror) in (None, "", [], {}):
                entity[mirror] = value


# The root identifier stays a PLAIN STRING, and the RO-Crate 1.2 recommendation
# "the Root Data Entity SHOULD use PropertyValue entities for identifiers"
# (Science-on-Schema.org) is deliberately left unsatisfied. The two profiles this
# crate declares contradict each other here:
#
#   ro-crate-1.2 should/2_root_data_entity_identifier.ttl
#       every schema:identifier on ./ SHOULD be a schema:PropertyValue  (Warning)
#   isa-ro-crate 0_investigation.ttl
#       schema:identifier on ./ MUST have sh:datatype xsd:string        (Violation)
#
# A PropertyValue is referenced by IRI, so satisfying the first breaks the
# second, and no mixed form escapes it: the SHOULD's SPARQL flags ANY identifier
# that is not a PropertyValue, while the MUST's sh:datatype constrains EVERY
# value of the path. Trading a Violation for a Warning is a bad trade — ISA
# conformance is the stronger claim.
#
# This was tried (the wrap ran last, after the ISA hierarchy had derived
# study/assay identifiers from the root's as text) and it flipped ISA conformance
# to False. Leaving the note so the next reader knows the finding is a decision,
# not an oversight.


# The licence entity a crate carries when the depositor stated no terms (#540).
# `license` is a base MUST, so the field cannot be left empty — but answering it
# with "ALL RIGHTS RESERVED BY THE AUTHORS", as this did, turns an unanswered
# question into the most restrictive claim available, asserted by machine over
# someone else's data by a tool whose purpose is FAIR outputs.
#
# RO-Crate allows `license` to be a CreativeWork rather than a URL, so the crate
# satisfies the requirement while claiming nothing. The id is stable and local so
# a consumer can branch on it instead of string-matching English prose, and so
# `mit_assessment` can keep refusing to credit it — an unstated licence must not
# read as filled, or the loop stops asking for the real one.
LICENCE_NOT_STATED_ID = "#licence-not-stated"
_LICENCE_NOT_STATED_NAME = "Licence not stated"
_LICENCE_NOT_STATED_DESCRIPTION = (
    "The depositor did not state licence terms for this dataset. This is neither "
    "a grant of rights nor a restriction — the terms are simply unknown. Ask the "
    "depositor before reusing this data."
)


def _licence_not_stated(crate: ROCrate) -> Any:
    """The licence entity for a crate whose depositor stated no terms (#540)."""
    return crate.add(
        ContextEntity(
            crate,
            LICENCE_NOT_STATED_ID,
            properties={
                "@type": "CreativeWork",
                "name": _LICENCE_NOT_STATED_NAME,
                "description": _LICENCE_NOT_STATED_DESCRIPTION,
            },
        )
    )


def _license_value(crate: ROCrate, license_value: str) -> Any:
    """The root's ``license``: a described contextual entity when we can name it.

    The profile asks a License entity for a name and a description, and a bare
    URL string is neither. When `describe_license` recognises the URL, the crate
    carries a real entity that says what the licence is; when it does not, the
    value is left exactly as given rather than dressed up with an invented name.
    """
    value = (license_value or "").strip()
    described = describe_license(value)
    if described is None:
        return license_value
    return crate.add(
        ContextEntity(
            crate,
            value,
            properties={
                "@type": "CreativeWork",
                "name": described["name"],
                "description": described["description"],
            },
        )
    )


def _populate_root_and_conformance(state: CrateState, crate: ROCrate) -> None:
    m = state.metadata
    # Base RO-Crate MUST: the Root Data Entity has a name and a description.
    crate.root_dataset["name"] = m.title or "Untitled Investigation"
    crate.root_dataset["description"] = (
        m.description or m.title or "RO-Crate generated by vitro-crate."
    )
    # The DOI the deposit declares outranks its accession: both identify the deposit,
    # but only the DOI still does so outside the repository it came from, which is the
    # whole of what DSM-1-C0 and RDA-F1-01M ask (#682).
    if m.doi:
        crate.root_dataset["identifier"] = m.doi
    elif m.accession:
        crate.root_dataset["identifier"] = m.accession
    # Root dates (#180). Emit schema:releaseDate / schema:dateModified only when
    # set — never fabricated (D5). ro-crate-py auto-sets datePublished at crate
    # construction, so it is left untouched here unless explicitly provided.
    if m.release_date:
        crate.root_dataset["releaseDate"] = m.release_date
    if m.date_modified:
        crate.root_dataset["dateModified"] = m.date_modified
    # The crate's version is the day it is written, the stamp bsmeta also puts on
    # the deposited zip, so a crate and its file on BioStudies name one version.
    from builder.config import now

    crate.root_dataset["version"] = now().strftime("%Y.%m.%d")
    crate.root_dataset["additionalType"] = "Investigation"
    # Base RO-Crate MUST: the Root Data Entity has a license. One the depositor
    # stated wins; otherwise the crate says the terms were never stated rather
    # than asserting the most restrictive ones on their behalf (#540).
    if m.license:
        crate.root_dataset["license"] = _license_value(crate, m.license)
    elif not crate.root_dataset.get("license"):
        crate.root_dataset["license"] = _licence_not_stated(crate)

    # Conformance placement follows RO-Crate 1.2 (ro-crate-1.2.0.md §Profiles,
    # isa_tox.md §Conformance): the metadata file descriptor's conformsTo is
    # reserved for the single base-spec URI, while the profiles the crate targets
    # are declared on the Root Data Entity (./) — Issue #91.
    #
    # The base spec is now 1.2 (ROCRATE_SPEC). The #105 deferral to 1.1 is lifted:
    # roc-validator 0.11.0 ships a ro-crate-1.2 base profile
    # (crs4/rocrate-validator#164), so the base pass validates against 1.2 and
    # build_and_validate (#87) + the golden fixtures (#97) stay green — Issue #110.
    crate.metadata["conformsTo"] = {"@id": ROCRATE_SPEC}

    # Profiles the crate TARGETS, declared on ./ whatever a validation pass later
    # says: the three-layer (RO-Crate → ISA → ISA-Tox) duck-typing architecture
    # rests on this declaration and validation should be able to see the profiles
    # a crate claims (#89, "guidance over strictness"); conformance is reported
    # separately via build_and_validate (#87). The claim is the session's
    # (``metadata.profile``): a study without an exposure claims ISA alone.
    profiles = {
        "isa": (PROFILE_ISA, {"name": "ISA RO-Crate Profile"}),
        "tox": (PROFILE_ISATOX, {"name": "ISA-Tox RO-Crate Profile", "version": "1.1.0"}),
    }
    for layer in state.layers:
        if layer not in profiles:
            continue
        pid, described = profiles[layer]
        crate.root_dataset.append_to("conformsTo", {"@id": pid})
        properties = {"@type": ["CreativeWork", "Profile"], **described}
        crate.add(ContextEntity(crate, pid, properties=properties))


# CellLineSample fields promoted to schema:additionalProperty Characteristic
# PropertyValue nodes (ISA Sample Characteristics; #143, #180).
#
# Each entry maps the recognised state field (plus any drafter aliases) to the
# PropertyValue's display ``name`` and its ``propertyID`` ontology IRI.
# ``passage``/``growth`` keep their lower-case ISA names (#143). ``organ`` and
# ``tissue`` once carried profile-local ``param/{organ,tissue}`` IRIs copied from
# the gold crate; they now carry the UBERON terms the MIT YAML curates, so the
# propertyID resolves and `eval/scorers.py` can join on it (#856).
@dataclass(frozen=True)
class _Characteristic:
    aliases: tuple[str, ...]  # candidate state field names (first non-empty wins)
    name: str  # PropertyValue display name
    property_id: str | None  # ontology IRI for propertyID, or None


_CELL_LINE_CHARACTERISTICS: tuple[_Characteristic, ...] = (
    _Characteristic(("passage",), "passage", iri("EFO:0007061")),
    _Characteristic(("growth",), "growth", iri("EFO:0000523")),
    _Characteristic(("organ",), "Organ", iri("UBERON:0000062")),
    _Characteristic(("tissue",), "Tissue", iri("UBERON:0000479")),
    _Characteristic(("cell_type",), "cell type", iri("EFO:0000324")),
    # Commercially sourced material, then the donor of primary cells: the names and
    # terms the specification lists for source cells, which a test holds these to.
    _Characteristic(("supplier",), "supplier", iri("NCIT:C90473")),
    _Characteristic(("catalogue_number", "catalog_number"), "catalogue number", iri("NCIT:C99286")),
    _Characteristic(("lot_number",), "lot number", iri("NCIT:C70848")),
    _Characteristic(("donor_code",), "donor code", None),
    _Characteristic(("number_of_donors",), "number of donors", None),
    _Characteristic(("donor_age",), "donor age", iri("EFO:0000246")),
    _Characteristic(("donor_health_status",), "donor health status", None),
)
# NB: passage/growth/organ/tissue/cell_type are also listed in _STRUCT_FIELDS, so
# _scalar_props strips them from every node. The others are held back for a source
# of cells alone (_preserve_unowned_fields): a chemical has a supplier and a lot too.


def _cell_line_characteristics(crate: ROCrate, cl: Entity) -> list[Any]:
    """Build CharacteristicValue (PropertyValue) nodes for a CellLineSample.

    Promotes each field :data:`_CELL_LINE_CHARACTERISTICS` names to an ISA Sample
    Characteristic — a schema:additionalProperty PropertyValue carrying the value
    and, when known, the property's ontology IRI as ``propertyID``. Returns an
    empty list when none are present (D5: a field that is absent is never
    fabricated).
    """
    out: list[Any] = []
    for char in _CELL_LINE_CHARACTERISTICS:
        value = _first_field(cl, char.aliases)
        if value in (None, ""):
            continue
        props: dict[str, Any] = {}
        if char.property_id:
            # An @id reference — see `_identifier_property_value`.
            props["propertyID"] = {"@id": char.property_id}
        node_id = param_id(char.name, str(value))
        if reference := _value_reference(crate, cl, char.aliases[0], node_id):
            props["valueReference"] = reference
        out.append(
            CharacteristicValue(
                crate,
                node_id,
                name=char.name,
                value=str(value),
                properties=props or None,
            )
        )
    return out


def confirmed_term(entity: Entity, field: str) -> dict[str, Any] | None:
    """The looked-up term of the word *entity* states in *field*, or ``None``.

    A term counts only while both hold: a lookup confirmed it (its status says
    so, which no drafted or typed value can), and the field still states the
    word it was confirmed for (``confirmedFor``, which the lookup's caller
    records: the word may be the term's label, an exact synonym or a plural).
    A word edited since, or a term a model wrote, has none (D5).
    """
    term = entity.fields.get(term_field(field))
    status = entity.get_field_status(term_field(field))
    if not isinstance(term, dict) or not term.get("@id") or status is None:
        return None
    if (status.status, status.source) != ("verified", "lookup"):
        return None
    stated = entity.fields.get(field)
    if not isinstance(stated, str) or _folded(term.get("confirmedFor")) != _folded(stated):
        return None
    return term


def _folded(text: Any) -> str:
    """*text* with case and spacing set aside, the way a label is compared."""
    return " ".join(str(text or "").split()).casefold()


def _value_reference(crate: ROCrate, cl: Entity, field: str, node_id: str) -> dict[str, str] | None:
    """A reference to the ontology term a characteristic's value is, if one is confirmed.

    The term is written as its own ``DefinedTerm`` entity. Sources that state the
    same word share one characteristic node, so a term confirmed for one of them
    is the node's, whichever of them is written last.
    """
    if field not in CHARACTERISTIC_ONTOLOGIES:
        return None
    term = confirmed_term(cl, field)
    if term is None:
        shared = crate.dereference(node_id)
        return shared.properties().get("valueReference") if shared is not None else None
    if crate.dereference(term["@id"]) is None:
        described = {"@type": "DefinedTerm", "name": term["name"]}
        if term.get("termCode"):
            described["termCode"] = term["termCode"]
        crate.add(ContextEntity(crate, term["@id"], properties=described))
    return {"@id": term["@id"]}


# Fields that describe how to reach a Person or Organization. Held back from the
# node's scalar properties and re-emitted as a ContactPoint entity instead.
_CONTACT_FIELDS: tuple[str, ...] = ("email", "telephone", "contactPoint", "contact_point")


def _attach_contact_point(crate: ROCrate, node: Any, entity: Entity) -> None:
    """Emit an entity's contact details as a ContactPoint, referenced from *node*.

    Both profiles ask for the same thing in the same way: an Organization's
    ``contactPoint`` SHOULD reference a ContactPoint contextual entity, and the
    root's authors/publishers SHOULD have one between them. An email written as a
    literal on the Person satisfies neither, because the shapes want an entity to
    point at — the same reference-not-literal rule that already governs
    affiliation and creator.

    Nothing is invented (D5): with no contact details in state this emits
    nothing, and the finding stays open rather than being answered with a made-up
    address. The details arrive from the human, which is the only place a contact
    for a real person can legitimately come from.
    """
    email = _first_field(entity, ("email", "contactPoint", "contact_point"))
    telephone = _first_field(entity, ("telephone",))
    if not email and not telephone:
        return
    properties: dict[str, Any] = {"@type": "ContactPoint", "contactType": "correspondence"}
    if email:
        # A `mailto:` prefix is how a human often writes it; the shapes and
        # schema.org both want the bare address.
        properties["email"] = email.removeprefix("mailto:").strip()
    if telephone:
        properties["telephone"] = telephone
    anchor = properties.get("email") or properties.get("telephone") or ""
    contact = crate.add(
        ContextEntity(crate, f"#contact_{_slug(str(anchor))}", properties=properties)
    )
    node.append_to("contactPoint", contact)


# An Organization's country: the ISO code and the name it is printed under. Held
# back from the node's scalar properties and re-emitted as a PostalAddress.
_COUNTRY_FIELDS: tuple[str, ...] = ("addressCountry", "countryName")


def _attach_country(crate: ROCrate, node: Any, org: Entity) -> None:
    """Emit an Organization's country as a PostalAddress, referenced from *node*.

    schema.org puts ``addressCountry`` on a PostalAddress. The address states the
    country and nothing else, so organizations in one country share one node.
    """
    country = str(org.fields.get("addressCountry") or "").strip()
    if not country:
        return
    node["address"] = crate.add(
        ContextEntity(
            crate,
            f"#address_{_slug(country)}",
            properties={
                "@type": "PostalAddress",
                "name": str(org.fields.get("countryName") or country),
                "addressCountry": country,
            },
        )
    )


# Where an article was published. Held back from the node's scalar properties
# and re-emitted as the Periodical, and the PublicationVolume, it is part of.
_JOURNAL_FIELDS: tuple[str, ...] = ("journal", "volumeNumber", "issn")


def _attach_journal(crate: ROCrate, node: Any, pub: Entity) -> None:
    """Emit an article's journal and volume, referenced from *node* by ``isPartOf``.

    schema.org puts ``issn`` on a Periodical and ``volumeNumber`` on a
    PublicationVolume: the article is part of the volume, the volume of the
    journal. A volume with no journal named is part of nothing, so it is not
    written.
    """
    journal = str(pub.fields.get("journal") or "").strip()
    if not journal:
        return
    issn = pub.fields.get("issn") or []
    issn = [issn] if isinstance(issn, str) else list(issn)
    properties: dict[str, Any] = {"@type": "Periodical", "name": journal}
    if issn:
        properties["issn"] = issn
    key = _slug(issn[0] if issn else journal)
    part_of = crate.add(ContextEntity(crate, f"#journal_{key}", properties=properties))
    if volume := str(pub.fields.get("volumeNumber") or "").strip():
        part_of = crate.add(
            ContextEntity(
                crate,
                f"#journal_{key}_volume_{_slug(volume)}",
                properties={
                    "@type": "PublicationVolume",
                    "name": f"{journal}, volume {volume}",
                    "volumeNumber": volume,
                    "isPartOf": {"@id": part_of.id},
                },
            )
        )
    node["isPartOf"] = part_of


def _source_term(crate: ROCrate, kind: str) -> ContextEntity:
    """A test-system source's shared, resolvable sampleType DefinedTerm, which types
    it (D16) — one node per kind, referenced by every source of that kind."""
    curie, name, iuclid, term_set = _SOURCE_KINDS.get(
        kind, _SOURCE_KINDS["cell line"]
    )
    term = crate.add(
        ContextEntity(
            crate,
            iri(curie),
            properties={
                "@type": "DefinedTerm",
                "name": name,
                "termCode": [curie, iuclid],
                "inDefinedTermSet": {"@id": term_set},
            },
        )
    )
    return term


def _cell_culture_term(crate: ROCrate) -> ContextEntity:
    """The shared, resolvable 'cell culture' DefinedTerm for a synthesized
    Sample's ``sampleType`` — one node, referenced by every sample that is one."""
    return crate.add(
        ContextEntity(
            crate,
            CELL_CULTURE_TERM_ID,
            properties={
                "@type": "DefinedTerm",
                "name": "cell culture",
                "termCode": "OBI:0001876",
                "inDefinedTermSet": {"@id": "http://purl.obolibrary.org/obo/obi.owl"},
            },
        )
    )


def _protocol_record(
    crate: ROCrate,
    pid: str,
    ptype: str,
    name: str,
    documents: list[Any],
    reagents: list[Any],
    reserved: frozenset[str] = frozenset(),
    stated: dict[str, Any] | None = None,
    preparation: str | None = None,
) -> LabProtocol | None:
    """The protocol record a step is built with: what the deposit states (D17).

    ``intendedUse`` is the step's protocol type (:data:`_STEP_PROTOCOL_TYPES`),
    ``isBasedOn`` the step's *documents*, and ``reagent`` the compounds an Exposure
    applied, each listed once. *stated* is what the lab stated about the step, a
    protocol the drafter recorded from the deposit: its name, description and url
    fill the record (#789). Nothing else is written: a builder sentence would
    satisfy the checks that ask for a description (#670). ``None`` for an untyped
    step with no document and nothing stated. A preparation step's record takes the
    *preparation* type it states, from the profile's set (:data:`PREPARATION_TYPES`).
    Once every step is built, :func:`_execute_documents` lets a step whose documents
    are deposited files execute them in place of its record.

    The record sits at ``<pid>_protocol`` unless an entity already holds that id or
    a step in *reserved* will: a step drafted as "Exposure protocol" beside
    "Exposure", or a protocol drafted under the id a finding reported.
    ``crate.add`` replaces silently, so the record takes ``<pid>_protocol_<n>``.
    """
    curie, term = _STEP_PROTOCOL_TYPES.get(ptype, (None, None))
    if curie in PREPARATION_TYPES:
        curie = _PREPARATION_TYPE_WORDS.get(str(preparation or "").strip().lower(), curie)
        term = PREPARATION_TYPES[curie]
    stated = stated or {}
    if curie is None and not documents and not stated:
        return None
    intended_use = None
    if curie is not None:
        props = {"@type": "DefinedTerm", "name": term, "termCode": curie}
        intended_use = crate.add(ContextEntity(crate, iri(curie), properties=props))
    record_id, n = f"{pid}_protocol", 1
    while record_id in reserved or crate.dereference(record_id) is not None:
        n += 1
        record_id = f"{pid}_protocol_{n}"
    return LabProtocol(
        crate,
        record_id,
        stated.get("name") or f"{name} protocol",
        intended_use=intended_use,
        is_based_on=list({d.id: d for d in documents}.values()),
        reagents=list({r.id: r for r in reagents}.values()),
        description=stated.get("description"),
        url=stated.get("url"),
    )


def _add_leaves(
    state: CrateState,
    crate: ROCrate,
    idx: dict[str, Any],
    output_dir: Path | None = None,
    *,
    materialize_payload: bool = True,
    include_all_scanned: bool = True,
) -> None:
    # Terms first: a Person's jobTitle references one (#837), and the rest of the
    # graph only ever points at a term, never the other way round.
    for dt in state.list_entities("DefinedTerm"):
        _idx_add(
            idx,
            dt,
            crate.add(
                ContextEntity(
                    crate,
                    _mint_id(dt),
                    properties={"@type": "DefinedTerm", **_scalar_props(dt)},
                )
            ),
        )

    agent_nodes: dict[str, Any] = {}
    for org in state.list_entities("Organization"):
        org_id = _mint_id(org)
        if (held := agent_nodes.get(org_id)) is not None:
            _written_as_one(idx, org, held, "organisation")
            continue
        org_node = agent_nodes[org_id] = crate.add(
            ContextEntity(
                crate,
                org_id,
                properties={
                    "@type": "Organization",
                    **_scalar_props(org, skip=(*_CONTACT_FIELDS, *_COUNTRY_FIELDS)),
                },
            )
        )
        _attach_contact_point(crate, org_node, org)
        _attach_country(crate, org_node, org)
        _idx_add(idx, org, org_node)

    for person in state.list_entities("Person"):
        # affiliation and worksFor are references, not literals: resolve each to the
        # in-crate Organization node (or keep a bare IRI), and never emit the
        # builder's own handle as a string (S-VHPS17 published "org_…" for one).
        person_id = _mint_id(person)
        if (held := agent_nodes.get(person_id)) is not None:
            _written_as_one(idx, person, held, "person")
            continue
        node = agent_nodes[person_id] = crate.add(
            Person(
                crate,
                person_id,
                properties=_scalar_props(
                    person, skip=("affiliation", "worksFor", "jobTitle", *_CONTACT_FIELDS)
                ),
            )
        )
        _attach_contact_point(crate, node, person)
        _idx_add(idx, person, node)
        # A looked-up ORCID round-trips as an ORCID PropertyValue identifier (#180),
        # its value the iD as the @id spells it.
        orcid = person.fields.get("orcid")
        if orcid not in (None, ""):
            node.append_to(
                "identifier", _identifier_pv(crate, "ORCID", _bare_orcid(orcid), "https://orcid.org")
            )
        # An author can hold several affiliations; `_wire_reference` wires one value,
        # so each is wired on its own and every one is kept.
        for prop in ("affiliation", "worksFor"):
            value = person.fields.get(prop)
            refs: list[Any] = []
            for item in value if isinstance(value, list) else [value]:
                wired: dict[str, Any] = {}
                _wire_reference(wired, prop, item, idx, keep_literal=True)
                refs.extend(wired.values())
            if refs:
                node[prop] = refs if len(refs) > 1 else refs[0]
        _wire_job_title(crate, node, person.fields.get("jobTitle"), idx)

    # Two chemicals that mint one @id are one molecule and one node: two names
    # the Compound Wiki holds as one item (`_written_as_one`).
    chem_nodes: dict[str, Any] = {}
    for chem in state.list_entities("MolecularEntity"):
        chem_id = _mint_id(chem)
        if (node := chem_nodes.get(chem_id)) is not None:
            _written_as_one(idx, chem, node, "chemical")
            continue
        props = _scalar_props(chem)
        # The Compound Wiki's by-name record states its item as sameAs. Once that
        # item is the chemical's own @id the link says nothing, so it is left out.
        if _compound_wiki_iri(chem) and props.get("sameAs") in (chem_id, {"@id": chem_id}):
            del props["sameAs"]
        node = chem_nodes[chem_id] = crate.add(
            ContextEntity(
                crate,
                chem_id,
                properties={"@type": "MolecularEntity", **props},
            )
        )
        _idx_add(idx, chem, node)
        # Looked-up CAS / PubChem CID round-trip as identifier PropertyValues, in
        # gold-crate order (CAS first, then PubChem CID) (#180).
        for pv in _build_identifier_pvs(crate, _MOLECULAR_IDENTIFIERS, chem):
            node.append_to("identifier", pv)
    # A reference may hold one of a chemical's addresses instead of its id in the
    # state, such as the PubChem address a chemical had before the Compound Wiki
    # named it, or the id it is written at, such as the local id of one given a
    # wiki address as its own id. It reaches the chemical written at that address,
    # and otherwise the one that has the address beside the one it is identified by.
    for chem in state.list_entities("MolecularEntity"):
        chem_id = _mint_id(chem)
        node = chem_nodes[chem_id]
        for address in (chem_id, *_compound_addresses(chem)):
            idx.setdefault(address, chem_nodes.get(address, node))

    for pv in state.list_entities("PropertyValue"):
        _idx_add(
            idx,
            pv,
            crate.add(
                ContextEntity(
                    crate,
                    _mint_id(pv),
                    properties={"@type": "PropertyValue", **_scalar_props(pv)},
                )
            ),
        )

    # The pathway a Study addresses and the key events an Assay measures (Issue
    # #180). Each is a DefinedTerm whose @id is the resolvable AOP-Wiki IRI, with
    # the facts the lookup gave for it — no fabricated ids (D5). The rest of
    # a pathway is on AOP-Wiki at that IRI and is not written, whatever the state
    # holds: a key event no Assay names, a KeyEventRelationship, and the
    # properties that link a pathway to its events and one event to another
    # (AOP_LINK_FIELDS).
    #
    # A pathway and a Key Event ARE defined terms — entries in a controlled
    # vocabulary, with AOP-Wiki as its DefinedTermSet — and the crate declares no
    # AOP class (profiles/context.py). Which of the two a node is, its address
    # says: an AOP-Wiki /aops/ or /events/ IRI, which is what the Study and Assay
    # shapes read (6_study_aop.ttl, 7_assay_key_event.ttl).
    for aop_entities in (state.list_entities("AdverseOutcomePathway"), _measured_key_events(state)):
        for aop_entity in aop_entities:
            _idx_add(
                idx,
                aop_entity,
                crate.add(
                    ContextEntity(
                        crate,
                        _mint_id(aop_entity),
                        properties={
                            "@type": "DefinedTerm",
                            **_scalar_props(aop_entity),
                        },
                    )
                ),
            )

    for pub in state.list_entities("Publication"):
        node = crate.add(
            ContextEntity(
                crate,
                _mint_id(pub),
                properties={
                    "@type": "ScholarlyArticle",
                    **_scalar_props(pub, skip=_JOURNAL_FIELDS),
                },
            )
        )
        _attach_journal(crate, node, pub)
        _idx_add(idx, pub, node)
        # ScholarlyArticle.author is an array of Person references (#180). Persons
        # are added earlier in this pass, so their nodes resolve from the index.
        for author in _resolve_many(idx, pub.fields.get("author")):
            node.append_to("author", author)
        crate.root_dataset.append_to("citation", node)

    for fe in state.list_entities("File"):
        # Resolve the on-disk source so ro-crate-py copies the file into the
        # payload at write() time (#128). Skip on the in-memory build_and_validate
        # path (materialize_payload=False) — nothing is written there.
        source = _file_source(fe, state.metadata.input_path) if materialize_payload else None
        # Co-type an extra-typed File as a @type list; a plain File keeps its
        # scalar @type. additional_types is consumed here, never emitted as a
        # stray literal (see _STRUCT_FIELDS). A source-code file is typed by its
        # extension, with or without a scan: SoftwareSourceCode, and LabProtocol,
        # the procedure an analysis step follows (RO-Crate 1.2 multi-type, #786,
        # D17).
        # A protocol document is typed as one (#646). The scan already decided
        # this — `classify_file` stamps every deposit file — and the crate used
        # to drop the answer, so the document went in as plain data while a
        # separate fileless LabProtocol stub carried the description. `LabProtocol`
        # resolves to https://bioschemas.org/LabProtocol through the context, and
        # the report's categoriser tests it before File, so co-typing is all the
        # graph view needs to draw the file as the protocol it is.
        extra_types = list(fe.fields.get("additional_types") or [])
        if Path(_file_dest(fe)).suffix.lower() in SCRIPT_SUFFIXES:
            extra_types += ["SoftwareSourceCode", "LabProtocol"]
        elif _scanned_class(state, fe) == CLASS_PROTOCOL:
            extra_types.append("LabProtocol")
        file_type: Any = "File"
        if extra_types:
            seen: set[str] = set()
            file_type = []
            for t in ["File", *extra_types]:
                if t and t not in seen:
                    seen.add(t)
                    file_type.append(t)
        props: dict[str, Any] = {"@type": file_type, **_scalar_props(fe)}
        # Every File gets a size if anything knows one — see `_known_file_size`.
        # The base profile asks each File Data Entity for a contentSize, and the
        # answer was already in the scan or on disk.
        size = _known_file_size(state, fe, state.metadata.input_path)
        if size is not None:
            props["contentSize"] = str(size)
        _idx_add(
            idx,
            fe,
            crate.add(
                File(
                    crate,
                    source,
                    dest_path=_file_dest(fe),
                    properties=props,
                )
            ),
        )

    # Samples / CellLineSamples auto-add themselves (AutoAddContextEntity).
    lineage: list[tuple[Entity, Any]] = []
    for s in state.list_entities("Sample"):
        node = _idx_add(
            idx,
            s,
            Sample(
                crate,
                identifier=_mint_id(s),
                name=str(s.fields.get("name", "")),
                # Cells made from a line state a cell type and a tissue of their own.
                additionalProperty=_cell_line_characteristics(crate, s) or None,
                properties=_scalar_props(s, skip=("name",)) or None,
            ),
        )
        lineage.append((s, node))

    for cl in state.list_entities("CellLineSample"):
        sample_type = _source_term(crate, str(cl.fields.get("source_kind")))
        characteristics = _cell_line_characteristics(crate, cl)
        # The organism a lookup returned is a term: written as its own
        # DefinedTerm entity and referenced. A species given in words is written
        # as the term a lookup confirmed for that word, and stays a string without one.
        organism = cl.fields.get(SPECIES_FIELD)
        recorded = isinstance(organism, dict) and organism.get("@id")
        taxon = organism if recorded else confirmed_term(cl, SPECIES_FIELD)
        node = CellLineSample(
            crate,
            identifier=_mint_id(cl),
            name=str(cl.fields.get("name", "")),
            sample_type=sample_type,
            accession=cl.fields.get("accession"),
            additionalProperty=characteristics or None,
            properties=_scalar_props(
                cl, skip=("name", "accession", *(("taxonomicRange",) if taxon else ()))
            )
            or None,
        )
        if taxon:
            node["taxonomicRange"] = crate.dereference(taxon["@id"]) or crate.add(
                ContextEntity(
                    crate,
                    taxon["@id"],
                    properties={"@type": "DefinedTerm", "name": taxon.get("name", "")},
                )
            )
        _idx_add(idx, cl, node)

    # A Sample's declared lineage is a REFERENCE field, so `_scalar_props` drops
    # it, and nothing wired it afterwards: `derives_from` is a documented `link`
    # verb and a member of `_REF_FIELDS`, yet a Sample carrying one reached the
    # crate with no `derivesFrom` at all — the profile's own "a derived Sample's
    # derivesFrom links the Sample it was made from" (isa_tox.md) went unhonoured.
    # Wired here, once every leaf exists, so a target built later in this function
    # (a CellLineSample) still resolves (#650).
    for entity, node in lineage:
        _wire_references(
            node,
            "derivesFrom",
            _first_of(entity.fields, ("derives_from", "derivesFrom")),
            idx,
        )

    if include_all_scanned:
        _add_scanned_leaves(state, crate, materialize_payload=materialize_payload)


# RO-Crate-reserved filenames that must never be auto-added as payload leaves.
_RESERVED_CRATE_FILES = frozenset(
    # `ro-crate-graph.mmd` is no longer written (#618), and stays listed: crates
    # built before that still contain one, and re-scanning such a crate must not
    # package a generated artifact as though it were the researcher's data.
    {"ro-crate-metadata.json", "ro-crate-preview.html", "ro-crate-graph.mmd"}
)


def _add_scanned_leaves(state: CrateState, crate: ROCrate, *, materialize_payload: bool) -> None:
    """Package every scanned file not already a drafted File entity (#175).

    Auto-include is an honest *fallback*: files the agent has not explicitly
    placed are attached to the root ``hasPart`` as plain ``File`` leaves (dataset
    data whose assay/role is simply not annotated yet), so the exported crate
    never silently drops a file. Files the agent drafted/placed take precedence —
    they already have a File entity, so they are deduped out here by resolved
    source path (and dest). Semantic placement (under a Study/Assay/process, with
    a role) stays an agent decision via the drafting/linking tools; this only
    catches the untouched tail.
    """
    input_path = state.metadata.input_path
    root = Path(input_path).resolve() if input_path else None

    covered_src: set[str] = set()
    covered_dest: set[str] = set()
    for fe in state.list_entities("File"):
        src = _file_source(fe, input_path)
        if src:
            covered_src.add(str(Path(src).resolve()))
        covered_dest.add(_file_dest(fe))

    seen_dest: set[str] = set()
    for fc in state.scanned_files:
        if fc.filename in _RESERVED_CRATE_FILES:
            continue
        abspath = Path(fc.path)
        if not abspath.is_absolute() and input_path:
            abspath = Path(input_path) / fc.path
        try:
            abspath = abspath.resolve()
        except OSError:
            continue
        if str(abspath) in covered_src:
            continue

        dest: str | None = None
        if root is not None:
            try:
                dest = abspath.relative_to(root).as_posix()
            except ValueError:
                dest = None
        if not dest:
            dest = f"data/{fc.filename}"
        if dest in _RESERVED_CRATE_FILES or dest in covered_dest or dest in seen_dest:
            continue
        seen_dest.add(dest)

        source = str(abspath) if (materialize_payload and abspath.is_file()) else None
        props: dict[str, Any] = {"@type": "File", "name": fc.filename}
        if fc.mime_type:
            props["encodingFormat"] = fc.mime_type
        # The scan already measured this file, so the size costs nothing to state
        # and the base profile asks every File Data Entity for one.
        if fc.size:
            props["contentSize"] = str(fc.size)
        crate.add(File(crate, source, dest_path=dest, properties=props))


# ---------------------------------------------------------------------------
# Structural datasets & processes
# ---------------------------------------------------------------------------


def _child_ids(node: Any, key: str = "hasPart") -> list[str]:
    """The @id strings currently under ``node[key]`` (handles None/dict/list/str)."""
    value = node.get(key)
    if value is None:
        return []
    out: list[str] = []
    for item in value if isinstance(value, list) else [value]:
        cid = getattr(item, "id", None)
        if cid is None and isinstance(item, str):
            cid = item
        if cid is not None:
            out.append(cid)
    return out


def _append_unique(node: Any, key: str, child: Any) -> None:
    """append_to(node, key, child) but skip if child's @id is already present."""
    cid = getattr(child, "id", None)
    if cid is None or cid not in _child_ids(node, key):
        node.append_to(key, child)


def _remove_child(node: Any, key: str, child_id: str) -> None:
    """Drop the reference to ``child_id`` from ``node[key]`` (ro-crate-py auto-adds
    every data entity to the root's hasPart; this un-parents it)."""
    value = node.get(key)
    if value is None:
        return
    items = value if isinstance(value, list) else [value]
    kept = [
        it
        for it in items
        if (getattr(it, "id", None) or (it if isinstance(it, str) else None)) != child_id
    ]
    if len(kept) != len(items):
        if kept:
            node[key] = kept
        else:
            del node[key]


# What ARCtrl, the ISA RO-Crate reference implementation, accepts in a Study's or an
# Assay's identifier (an ARC names its folders by them). Anything else is written "_".
_ISA_IDENTIFIER_REFUSED = re.compile(r"[^A-Za-z0-9_\- ]")


def _isa_safe(text: str) -> str:
    """*text* as a Study or Assay identifier an ISA RO-Crate reader accepts (#918)."""
    return _ISA_IDENTIFIER_REFUSED.sub("_", text)


def _isa_identifier(entity: Entity, parent_identifier: str | None, level: str) -> str:
    """A distinct, hierarchical ISA identifier so the levels never collide.

    The identifier nests under its parent and embeds the level
    (``FAB-2026`` → ``FAB-2026_study-study_1`` → ``…_assay-assay_1``), keeping each
    a single, non-empty string. ISA requires a non-empty identifier; the bare
    entity_id alone collides when the Investigation/Study/Assay were drafted with
    the same accession, and a Study and an Assay sharing an entity_id under the
    same parent would still collide without the level prefix. The levels are
    joined with ``_``, as ``/`` is refused (:func:`_isa_safe`).
    """
    slug = _slug(entity.entity_id)
    base = f"{level}-{slug}" if slug else level
    parent = (parent_identifier or "").rstrip("/")
    return _isa_safe(f"{parent}_{base}" if parent and parent != "." else base)


def _is_file_node(node: Any) -> bool:
    """True if an ro-crate node is a File/MediaObject data entity."""
    t = getattr(node, "type", None)
    if t is None:
        return False
    types = t if isinstance(t, list) else [t]
    return any(
        str(x).rsplit("/", 1)[-1].rsplit("#", 1)[-1] in ("File", "MediaObject") for x in types
    )


def _cell_line_named_in(name: str, idx: dict[str, Any]) -> Any | None:
    """The single CellLineSample whose name occurs in *name*, else None.

    A culture may arrive with no ``cell_line`` field at all while its title says
    exactly which line it grew — S-VHPS22's "SK-N-AS culture for thyroid hormone
    receptor activation" did, and the crate recorded a synthesized placeholder as
    the material being cultured. ``wire_unreferenced_domain_entities`` does not
    reach this case: it rescues orphans, and that cell line was referenced by
    three other cultures, so it was never orphaned.

    Deliberately conservative. The match is on a word boundary, so a line called
    "MO" does not match "MOre", and **two** matching lines resolve to None rather
    than a coin flip — a title naming both is not evidence for either. Nothing is
    claimed that the title does not say (D5).
    """
    if not name:
        return None
    haystack = name.casefold()
    matches: list[Any] = []
    seen: set[Any] = set()
    for key, node in idx.items():
        if not str(key).startswith("CellLineSample:"):
            continue
        nid = getattr(node, "id", None)
        if nid in seen:
            continue
        label = str(node.get("name") or "").strip()
        if len(label) < 2:
            continue
        pattern = r"(?<![0-9a-z])" + re.escape(label.casefold()) + r"(?![0-9a-z])"
        if re.search(pattern, haystack):
            seen.add(nid)
            matches.append(node)
    return matches[0] if len(matches) == 1 else None


def _is_sample_node(node: Any) -> bool:
    """True if an ro-crate node is a Sample/BioSample material entity."""
    t = getattr(node, "type", None)
    if t is None:
        return False
    types = t if isinstance(t, list) else [t]
    return any(
        str(x).rsplit("/", 1)[-1].rsplit("#", 1)[-1] in ("Sample", "BioSample") for x in types
    )


def _result_file_nodes(process_node: Any) -> list[Any]:
    """The File node(s) a built LabProcess produces (its schema:result/output)."""
    out: list[Any] = []
    seen: set[Any] = set()
    for key in ("output", "result"):
        value = process_node.get(key)
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            cid = getattr(item, "id", None)
            if cid is not None and _is_file_node(item) and cid not in seen:
                seen.add(cid)
                out.append(item)
    return out


def _protocol_file_nodes(process_node: Any) -> list[Any]:
    """The deposited document(s) a built LabProcess's protocol record is based on.

    The sibling of :func:`_result_file_nodes`. Every step is built executing a
    record ``isBasedOn`` the documents it follows, and only once every step is
    placed may it execute them instead (D17); a document that is not a File is a
    reference to something outside the payload and is not nested.
    """
    return [
        doc
        for record in _linked_nodes(process_node, "executesLabProtocol")
        for doc in _linked_nodes(record, "isBasedOn")
        if _is_file_node(doc)
    ]


def _attach_explicit_parts(node: Any, entity: Entity, idx: dict[str, Any], root: Any) -> None:
    """Move a Study/Assay entity's explicit ``hasPart`` File members under its node.

    ``attach_files`` (#177) records placement by appending File entity_ids to the
    dataset entity's ``hasPart`` field. Resolve those to their built File nodes
    and attach them under the dataset — **in addition to** the root's reference,
    never instead of it (#532). RO-Crate lets a data entity be ``hasPart`` of
    more than one Dataset, and the root's copy is what makes the file reachable
    at all: the file tree is walked from ``./`` through *directory* Datasets, and
    an ISA container without a folder of its own is a contextual ``#Study_…`` /
    ``#Assay_…`` node, not a directory. Re-parenting therefore stranded every
    payload file — ro-crate-py refuses to load such a crate, while all three
    SHACL profiles pass it. A file under a container that is a folder keeps the
    root's reference as well, so no file's place in the tree depends on which
    containers have one.
    """
    for key in ("hasPart", "has_part"):
        for child in _resolve_many(idx, entity.fields.get(key)):
            if child is node:
                continue
            _append_unique(node, "hasPart", child)


def _add_structural(state: CrateState, crate: ROCrate, idx: dict[str, Any]) -> None:
    root = crate.root_dataset

    # The Investigation IS the Root Data Entity (ISA: ./ represents the
    # Investigation). With exactly one Investigation, fold its scalar props onto
    # the root instead of emitting a duplicate #Investigation_* node, and index it
    # to the root so investigation_id references resolve to ./. (0 or 2+ is rare —
    # keep separate nodes.)
    investigations = state.list_entities("Investigation")
    if len(investigations) == 1:
        inv = investigations[0]
        # Same skip as the unfolded branch: agent references are resolved later
        # by `_wire_dataset_aliases`. Folding them on raw put the state id
        # `org_erasmus_mc` on the ROOT — the most visible node in the crate —
        # pointing at nothing, while the Organization itself sat under its ROR.
        for key, value in _scalar_props(inv, skip=_AGENT_REFERENCE_FIELDS).items():
            if key == "identifier":
                continue
            if root.get(key) in (None, ""):
                root[key] = value
        if root.get("identifier") in (None, ""):
            root["identifier"] = inv.fields.get("identifier") or inv.entity_id
        _idx_add(idx, inv, root)
    else:
        for inv in investigations:
            props = {
                "@type": "Dataset",
                "additionalType": "Investigation",
                # Agent references are stripped here and re-emitted RESOLVED by
                # _wire_dataset_aliases; left in, the raw state id ships beside
                # the resolved one and the crate carries both.
                **_scalar_props(inv, skip=_AGENT_REFERENCE_FIELDS),
            }
            props["identifier"] = _isa_identifier(inv, None, "investigation")
            node = crate.add(DataEntity(crate, _mint_id(inv), properties=props))
            _idx_add(idx, inv, node)
            _append_unique(root, "hasPart", node)

    root_ident = root.get("identifier") or "./"
    # A descriptor is built under the root's identifier, unless that is a web address
    # (the deposit's DOI): built under one, it reads as an address that resolves to
    # nothing. It is then built under the deposit's accession, or under nothing.
    nest_ident = root_ident if "://" not in str(root_ident) else state.metadata.accession or "."
    # ISA caps a Study's or Assay's schema:identifier at one: the minted one (#739).
    isa_skip = (*_AGENT_REFERENCE_FIELDS, *_identifier_terms())
    # A Study or an Assay with a folder of its own is that folder (#852): a
    # directory Dataset, which ro-crate-py walks, whose identifier is the folder's
    # path, written as an ISA RO-Crate reader takes it (#918), unless another level
    # already states that one. One without a folder keeps the hierarchical
    # descriptor, an Assay's nested under its Study's descriptor whether or not that
    # Study has a folder.
    folders = dataset_folders(state)
    stated = {root_ident}
    descriptors: dict[str, str] = {}

    for st in state.list_entities("Study"):
        folder = folders.get(("Study", st.entity_id))
        props = {
            "@type": "Dataset",
            "additionalType": "Study",
            **_scalar_props(st, skip=isa_skip),
        }
        descriptor = _isa_identifier(st, nest_ident, "study")
        safe_folder = _isa_safe(folder) if folder else ""
        props["identifier"] = (
            safe_folder if safe_folder and safe_folder not in stated else descriptor
        )
        stated.add(props["identifier"])
        node = crate.add(
            Dataset(crate, dest_path=folder, properties=props)
            if folder
            else DataEntity(crate, _mint_id(st), properties=props)
        )
        descriptors[node.id] = descriptor
        _idx_add(idx, st, node)
        _append_unique(root, "hasPart", node)  # Study MUST be hasPart of the root
        _attach_explicit_parts(node, st, idx, root)

    for asy in state.list_entities("Assay"):
        folder = folders.get(("Assay", asy.entity_id))
        props = {
            "@type": "Dataset",
            "additionalType": "Assay",
            **_scalar_props(asy, skip=isa_skip),
        }
        parent = _resolve_one(idx, asy.fields.get("study_id")) or root
        above = (
            descriptors.get(parent.id)
            or (parent is not root and parent.get("identifier"))
            or nest_ident
        )
        safe_folder = _isa_safe(folder) if folder else ""
        props["identifier"] = (
            safe_folder
            if safe_folder and safe_folder not in stated
            else _isa_identifier(asy, above, "assay")
        )
        stated.add(props["identifier"])
        node = crate.add(
            Dataset(crate, dest_path=folder, properties=props)
            if folder
            else DataEntity(crate, _mint_id(asy), properties=props)
        )
        _idx_add(idx, asy, node)
        # crate.add auto-added the Assay to the root's hasPart; nest it under its
        # Study instead (no double-parenting). A folder under a Study that is none
        # stays listed by the root as well: ro-crate-py reaches a directory only
        # through directories, and refuses a crate with one it does not reach.
        if parent is not root and not (folder and parent.id.startswith("#")):
            _remove_child(root, "hasPart", node.id)
        _append_unique(parent, "hasPart", node)
        _attach_explicit_parts(node, asy, idx, root)


# A culture protocol has to be about CULTURING, not merely a protocol that happens
# to name a cell line. "4.1 Deiodinase activity assay protocol SK-N-AS" is
# classified as a protocol and names the line, yet describes the readout —
# basing the TestSystemPreparation's protocol on it would assert it explains how
# that line was grown, which nobody checked (#650).
_CULTURE_PROTOCOL_CUE = re.compile(r"cell\s*culture|culturing|culture\s+protocol")
# Analysis is cued, never assumed. A document reaches DataAnalysis only by being
# source code or by saying so — fitting a curve, running statistics, normalising,
# quantifying. On the real deposit nothing matches, and that is the right answer:
# no S-VHPS22 document describes the analysis step, so the honest output is a
# protocol record based on nothing rather than a readout SOP misfiled as an
# analysis one.
_ANALYSIS_PROTOCOL_CUE = re.compile(
    r"data\s*analys|analysis|analyz|statistic|curve\s*fit|fitting|"
    r"normalis|normaliz|quantif|calculat"
)
# What kind of protocol each step executes: the `intendedUse` of its record or of its
# documents, the protocol type as an ontology term (ISA). No protocol-type term exists
# for data analysis, so the OBI process class stands in, as ISA's BII-I-1 does for
# extraction (#799). "CellCulture" is the preparation step's older name (#785).
_STEP_PROTOCOL_TYPES: dict[str, tuple[str, str]] = {
    "TestSystemPreparation": ("EFO:0003789", "growth protocol"),
    "CellCulture": ("EFO:0003789", "growth protocol"),
    "Exposure": ("EFO:0003969", "treatment protocol"),
    "EndpointReadout": ("BAO:0000523", "assay protocol"),
    "DataAnalysis": ("OBI:0200000", "data transformation"),
}
# Measuring is what an assay's SOP describes, so EndpointReadout is where an
# assay-scoped protocol lands unless it is source code or a cue sends it elsewhere.
# Ordered: the first cue that matches wins, and culture is asked first because a
# culture document naming an assay would otherwise read as that assay's readout
# procedure.
_STEP_PROTOCOL_CUES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TestSystemPreparation", _CULTURE_PROTOCOL_CUE),
    ("DataAnalysis", _ANALYSIS_PROTOCOL_CUE),
)
_DEFAULT_PROTOCOL_STEP = "EndpointReadout"
# A preparation step's stated `preparation_type`, by the words it may take, as a term
# one of the three preparation terms (#785). Anything else stays a growth
# protocol, "stable transfection" included: a stably transfected line is the source.
_PREPARATION_TYPE_WORDS: dict[str, str] = {
    **{curie.lower(): curie for curie in PREPARATION_TYPES},
    **{name: curie for curie, name in PREPARATION_TYPES.items()},
    "culture": "EFO:0003789",
    "transient transfection": "OBI:0001152",
    "differentiation": "GO:0030154",
}


def _culture_cell_lines(f: dict[str, Any], idx: dict[str, Any], name: str) -> list[Any]:
    """The cell line(s) a TestSystemPreparation grows, or [] when none can be resolved.

    Reads the whole ``cell_line`` list, falling back to the sample/object aliases
    and finally to a line named in the process title. Shared by the branch that
    builds the process and the one that picks its protocol, so "which lines is
    this?" cannot be answered two different ways (#650).
    """
    lines = (
        _resolve_many(idx, f.get("cell_line"))
        or _resolve_many(idx, f.get("samples"))
        or _resolve_many(idx, f.get("object"))
        or _resolve_many(idx, f.get("input"))
    )
    if lines:
        return lines
    named = _cell_line_named_in(name, idx)
    return [named] if named is not None else []


def _scanned_protocol_document(
    state: CrateState,
    crate: ROCrate,
    label: str,
    cue: re.Pattern[str],
    *,
    materialize_payload: bool,
) -> Any | None:
    """Attach the deposit's own protocol document for *label*, if it holds one.

    A deposited protocol IS its file: the ``@id`` is the crate-relative path of a
    document that exists in the deposit, and only ``name`` is derived on top. What
    kind of protocol it is goes on it only once every step is built
    (:func:`_execute_documents`).

    Two independent pieces of evidence are required before a document is claimed,
    because basing a step's protocol on it asserts that it explains how this step
    turns its input into its output: the scan classified it as a **protocol** by content
    (:func:`~builder.tools.document_discovery.classification_of` reads for
    "materials and methods", "procedure", "incubat", …), and its path is about
    **this kind of step** (*cue*) and names this subject. Ambiguity resolves to
    nothing — two candidate documents are evidence for neither (D5).
    """
    from builder.tools.document_discovery import CLASS_PROTOCOL, classification_of

    input_root = state.metadata.input_path or ""
    wanted = re.compile(r"(?<![0-9a-z])" + re.escape(label.casefold()) + r"(?![0-9a-z])")
    hits = []
    for fc in getattr(state, "scanned_files", []) or []:
        haystack = f"{fc.path} {fc.filename}".replace("%20", " ").casefold()
        if not cue.search(haystack) or not wanted.search(haystack):
            continue
        if classification_of(fc, input_root=input_root) != CLASS_PROTOCOL:
            continue
        hits.append(fc)
    if len(hits) != 1:
        return None

    fc = hits[0]
    abspath = Path(fc.path)
    if not abspath.is_absolute() and input_root:
        abspath = Path(input_root) / fc.path
    try:
        abspath = abspath.resolve()
    except OSError:
        return None
    dest = f"data/{fc.filename}"
    if input_root:
        try:
            dest = abspath.relative_to(Path(input_root).resolve()).as_posix()
        except (ValueError, OSError):
            pass

    existing = crate.dereference(dest)
    if existing is not None:
        return existing

    props: dict[str, Any] = {
        "@type": ["File", "LabProtocol"],
        "name": Path(fc.filename).stem,
    }
    if fc.mime_type:
        props["encodingFormat"] = fc.mime_type
    if fc.size:
        props["contentSize"] = str(fc.size)
    source = str(abspath) if (materialize_payload and abspath.is_file()) else None
    return crate.add(File(crate, source, dest_path=dest, properties=props))


def _culture_protocols(
    state: CrateState,
    crate: ROCrate,
    lines: list[Any],
    idx: dict[str, Any],
    *,
    materialize_payload: bool,
) -> list[Any]:
    """The deposited documents a culture of *lines* follows — one per cell line, or
    none at all.

    Culturing a cell line is a study-level activity and the deposit says so:
    S-VHPS22 keeps ``cell_line_protocols/`` beside the assays with exactly one
    document per line — H4, MO3.13, SK-N-AS — and none for any combination. So a
    culture growing two lines is based on two documents, and the SK-N-AS document
    is ONE entity that every assay growing SK-N-AS points at.

    A document already in the crate is preferred; failing that the deposit's scan
    is searched and the real file attached. **Never a stub.** A document the
    deposit does not hold would be a claim about a procedure nobody wrote; with
    none, the culture follows what the drafter named, if anything (D17).
    """
    out: list[Any] = []
    seen: set[Any] = set()
    for node in lines:
        label = str(node.get("name") or "").strip()
        if len(label) < 2:
            continue
        protocol = _protocol_document_for(
            [label], idx, _CULTURE_PROTOCOL_CUE
        ) or _scanned_protocol_document(
            state,
            crate,
            label,
            _CULTURE_PROTOCOL_CUE,
            materialize_payload=materialize_payload,
        )
        if protocol is None:
            continue
        pid = getattr(protocol, "id", None)
        if pid in seen:
            continue
        seen.add(pid)
        out.append(protocol)
    return out


def _study_of(state: CrateState, idx: dict[str, Any], assay_id: Any) -> Any:
    """The built Study node an assay belongs to, or None.

    A process names its assay; the assay names its study. Read from state rather
    than walked back out of the graph, because ``hasPart`` runs Study -> Assay and
    there is no reverse edge to follow.
    """
    if not assay_id:
        return None
    wanted = str(assay_id)
    for assay in state.list_entities("Assay"):
        if assay.entity_id != wanted:
            continue
        return _resolve_one(idx, assay.fields.get("study_id"))
    return None


def _link_to_study(study: Any, protocol: Any) -> None:
    """Hang a culture protocol off the Study it belongs to.

    Reachable through its process either way, but a protocol that governs several
    assays is a study-level document and the backbone should say so. A deposited
    document is ``hasPart`` — it is a real data entity in the payload; a
    synthesized stub is ``mentions``, because claiming the study *contains* a file
    that was never deposited would be a false claim about the payload.
    """
    if study is None or protocol is None:
        return
    prop = "hasPart" if _is_file_node(protocol) else "mentions"
    _append_unique(study, prop, protocol)


def _step_for_protocol(haystack: str) -> str:
    """Which step a protocol document describes, from its path and name.

    Default is :data:`_DEFAULT_PROTOCOL_STEP`; a cue moves it. Cue order matters
    and is fixed in :data:`_STEP_PROTOCOL_CUES`.
    """
    text = haystack.replace("%20", " ").casefold()
    for step, cue in _STEP_PROTOCOL_CUES:
        if cue.search(text):
            return step
    return _DEFAULT_PROTOCOL_STEP


def _assay_protocol_documents(
    state: CrateState, proc: Entity, idx: dict[str, Any], ptype: str
) -> list[Any]:
    """The protocol documents *proc*'s assay ships for a step of kind *ptype*, in deposit order.

    Scoped by the Assay's own ``hasPart`` — which already lists its documents —
    rather than by matching folder names, so an assay never borrows a sibling's
    procedure. Every matching document is returned, not one: each assay in the
    deposit ships two to four (RNA isolation, then DNase, then cDNA/qPCR are
    three steps of one readout), and returning one of four would be a silent
    choice. The single-hit D5 rule still governs :func:`_protocol_document_for`,
    where a *cell line* has to disambiguate between candidates; here there is no
    subject to be ambiguous about.

    A document goes to one step of its kind. Where the assay has several (reads
    counted, then a DESeq2 script, in S-VHPS20), it goes to the step whose
    ``labprotocol`` names it, and to none where none does: two steps a document
    could describe are evidence for neither (D5).

    Nothing is minted: a document is claimed only if it is already a
    LabProtocol-typed node in the crate, which means the deposit shipped the file
    (D17).
    """
    assay_id = proc.fields.get("assay_id")
    if not assay_id:
        return []
    wanted = str(assay_id)
    kin = [
        p
        for p in state.list_entities("LabProcess")
        if str(p.fields.get("assay_id")) == wanted
        and (p.fields.get("process_type") or p.fields.get("additionalType") or "") == ptype
    ]
    named = {n.id for n in _resolve_many(idx, _first_of(proc.fields, _PROTOCOL_ALIASES))}
    parts: list[Any] = []
    for assay in state.list_entities("Assay"):
        if assay.entity_id != wanted:
            continue
        for key in ("hasPart", "has_part"):
            parts.extend(_resolve_many(idx, assay.fields.get(key)))
        break

    out: list[Any] = []
    seen: set[Any] = set()
    for node in parts:
        nid = getattr(node, "id", None)
        if nid is None or nid in seen:
            continue
        types = getattr(node, "type", None)
        types = types if isinstance(types, list) else [types]
        if not any("LabProtocol" in str(t) for t in types if t):
            continue
        haystack = f"{nid} {node.get('name') or ''}"
        # A script is analysis because of what it is, whatever it is called (#786).
        step = "DataAnalysis" if "SoftwareSourceCode" in types else _step_for_protocol(haystack)
        if step != ptype or (len(kin) > 1 and nid not in named):
            continue
        seen.add(nid)
        out.append(node)
    return out


def _protocol_document_for(
    labels: list[str], idx: dict[str, Any], cue: re.Pattern[str]
) -> Any | None:
    """A LabProtocol-typed node in the crate naming exactly one of *labels*.

    Ambiguity resolves to None: a document matching two lines, or two documents
    matching one, is not evidence for either (D5).
    """
    if not labels:
        return None
    wanted = [
        re.compile(r"(?<![0-9a-z])" + re.escape(lbl.casefold()) + r"(?![0-9a-z])") for lbl in labels
    ]
    found: list[Any] = []
    seen: set[Any] = set()
    for node in idx.values():
        nid = getattr(node, "id", None)
        if nid is None or nid in seen:
            continue
        types = getattr(node, "type", None)
        types = types if isinstance(types, list) else [types]
        if not any("LabProtocol" in str(t) for t in types if t):
            continue
        haystack = f"{nid} {node.get('name') or ''}".replace("%20", " ").casefold()
        if not cue.search(haystack):
            continue
        if sum(1 for rx in wanted if rx.search(haystack)) == 1:
            seen.add(nid)
            found.append(node)
    return found[0] if len(found) == 1 else None


def _node_label(node: Any) -> str:
    """A node's own name, falling back to the tail of its ``@id``.

    Used where a label has to be built from an entity rather than read from the
    draft — a split culture is named for the line it grows, and the line is the
    only thing that tells the parts apart (#678).
    """
    if node is None:
        return ""
    name = ""
    try:
        name = str(node.get("name") or "")
    except AttributeError:
        name = ""
    if name:
        return name
    nid = str(getattr(node, "id", "") or "")
    return urllib.parse.unquote(nid.rsplit("/", 1)[-1]).lstrip("#")


def _cultured_line_label(crate: ROCrate, sample: Any) -> str:
    """What to call the material an exposed Sample came from.

    The cell line's own name where the cultured sample derives from exactly one —
    "Exposed (SK-N-AS)" is how the lab says it, where the line's ``@id`` would say
    ``CVCL_1700``. Falls back to the sample's name when the lineage names none or
    several, which is honest rather than a guess. Cells that state what they are
    (a population made from a line) go by their own name: two populations of one
    line would otherwise both be called after it.
    """
    lineage = _child_ids(sample, "derivesFrom") if sample is not None else []
    if len(lineage) == 1 and not _child_ids(sample, "additionalProperty"):
        line = crate.dereference(str(lineage[0]))
        if line is not None:
            label = _node_label(line)
            if label:
                return label
    return _node_label(sample)


def _mark_as_cultured(crate: ROCrate, sample: Any, lines: list[Any]) -> None:
    """Give a drafted cultured sample the type and lineage it arrived without.

    Both are gaps rather than corrections: a ``sampleType`` the drafter stated is
    left alone, and so is a ``derivesFrom``. Only an empty slot is filled — the
    same type-aware rule the rest of the chain follows (#650).
    """
    if sample is None:
        return
    if not _child_ids(sample, "sampleType"):
        sample["sampleType"] = {"@id": _cell_culture_term(crate).id}
    if not _child_ids(sample, "derivesFrom"):
        for line in lines:
            if getattr(line, "id", None) is not None:
                _append_unique(sample, "derivesFrom", line)


def _synth_sample(
    crate: ROCrate,
    sid: str,
    name: str,
    derives_from: Any = None,
    sample_type: Any = None,
) -> Sample:
    props: dict[str, Any] = {}
    if derives_from is not None:
        props["derivesFrom"] = derives_from
    if sample_type is not None:
        props["sampleType"] = sample_type
    ident = sid if sid.startswith("#") else "#" + _slug(sid)
    return Sample(crate, identifier=ident, name=name, properties=props or None)


# Typed CSVW columns for the condition table: each maps a CSV column to an
# ontology property (propertyUrl) with a declared datatype. The cell-line and
# compound columns additionally resolve to in-crate entity ids (valueUrl, filled
# at build time), so the per-well design table is machine-readable rather than a
# header-only placeholder. The 10-column contract mirrors the gold S-VHPS21 crate
# (Issue #180, Lane D — extends the original 5-column schema from #94).
_CONDITION_TABLE_COLUMNS: tuple[dict[str, str], ...] = (
    {
        "titles": "well_id",
        "datatype": "string",
        "propertyUrl": "http://purl.org/dc/terms/identifier",
    },
    {
        "titles": "assay",
        "datatype": "string",
        "propertyUrl": iri("NCIT:C60819"),
    },
    {
        "titles": "cell_line",
        "datatype": "string",
        "propertyUrl": iri("NCIT:C16403"),
    },
    {
        "titles": "compound",
        "datatype": "string",
        "propertyUrl": iri("CHEBI:23367"),
    },
    {
        "titles": "concentration_value",
        "datatype": "double",
        "propertyUrl": iri("PATO:0000033"),
    },
    {
        "titles": "concentration_unit",
        "datatype": "string",
        "propertyUrl": iri("IAO:0000039"),
    },
    {
        "titles": "exposure_duration",
        "datatype": "string",
        "propertyUrl": iri("NCIT:C83280"),
    },
    {
        "titles": "experiment",
        "datatype": "string",
        "propertyUrl": iri("EFO:0002091"),
    },
    {
        "titles": "technical_replicate",
        "datatype": "string",
        "propertyUrl": iri("EFO:0002090"),
    },
    {
        "titles": "control",
        "datatype": "string",
        "propertyUrl": iri("NCIT:C28143"),
    },
)

# Header line (column titles, in order) for the materialised condition-table CSV.
# Derived from _CONDITION_TABLE_COLUMNS so the placeholder header and the typed
# CSVW schema can never drift apart.
_CONDITION_TABLE_HEADER = ",".join(c["titles"] for c in _CONDITION_TABLE_COLUMNS) + "\n"

# The zero-row condition table (#473). `_synth_condition_table` ships a
# header-only CSV typed csvw:Table with the FULL ten-column schema — datatype and
# propertyUrl on every column, valueUrl on cell_line/compound. Over zero rows
# every one of those claims is vacuously true, so a crate-only "is it CSVW-typed"
# check passed tautologically on a deposit whose population had failed. The only
# tell was the AUTOGENERATED name prefix, which is prose, not machine-readable.
#
# The remedy is to say it in `description`, so the difference between "conforms
# because it is populated" and "conforms because it is empty" is legible to a
# consumer rather than inferred from a name. This table keeps its schema where
# the placeholders lost theirs (#589) because its columns are a reading of THIS
# experiment — `valueUrl` resolves to the crate's own Sample / MolecularEntity —
# so it states which compounds at which doses were expected. That is worth
# declaring before a row lands; a constant header is not.
_EMPTY_CONDITION_TABLE_NOTE = (
    "This condition table contains NO rows: the column headers and CSVW schema "
    "below describe the intended per-well design, but no experimental condition "
    "was captured. Any schema-level conformance claim over these columns is "
    "vacuous until rows are populated."
)


# --- generator provenance -------------------------------------------------
# Every export records what produced the crate: the application and version, the
# model that drove it, and what the run cost in tokens, money and wall-clock.
# LLM-assisted metadata cannot be judged without knowing what assisted it, and
# the cost/time figures are the ones nobody can reconstruct once the session is
# gone — so they travel with the crate rather than living only in a log.
#
# Modelled the RO-Crate way: a `SoftwareApplication` for the tool, a second one
# for the model, and a `CreateAction` whose `instrument` is the tool, whose
# `result` is the Root Data Entity and the protocol records the build wrote, and
# whose run metrics hang off it as `PropertyValue`s. The root `mentions` the
# action so it is reachable.
_GENERATOR_METRICS: tuple[tuple[str, str, str | None], ...] = (
    ("input_tokens", "Input tokens", None),
    ("output_tokens", "Output tokens", None),
    ("llm_calls", "LLM calls", None),
    ("duration_seconds", "Run duration", "s"),
    # Wall clock counts the user thinking; this is the machine's own effort.
    ("model_seconds", "Model time", "s"),
    ("cost_usd", "Estimated cost", "USD"),
)


def _is_root_contact(root: Any, value: Any, idx: dict[str, Any]) -> bool:
    """Whether *value* is one contact, and the one the root's ``contactPoint`` names.

    *value* is wired the way :func:`_wire_root_attribution` wires a contact, so an
    entity id, a bare IRI and ``{"@id"}`` compare by the ``@id`` they resolve to,
    whichever source filled the root's contactPoint. A value that resolves to
    nothing (an email, a name, an ORCID without its URL) or names several contacts
    is not it.
    """
    if isinstance(value, list):
        return False
    wired: dict[str, Any] = {}
    _wire_reference(wired, "contactPoint", value, idx)
    ref = wired.get("contactPoint")
    ref_id = ref.get("@id") if isinstance(ref, dict) else getattr(ref, "id", None)
    return ref_id is not None and root.as_jsonld().get("contactPoint") == {"@id": ref_id}


def _wire_root_attribution(state: CrateState, crate: ROCrate, idx: dict[str, Any]) -> None:
    """Put crate-level attribution on the Root Data Entity.

    ``author`` is the people the deposit's record states (``metadata.people``), in
    its order, each the Person :func:`_is_stated` finds for them. It is never
    everyone the crate describes: the co-authors of an article it cites are that
    article's (#936). A deposit without a record states no author.
    ``publisher`` / ``creator`` / ``contactPoint`` say who is responsible for the
    dataset, and a crate without them credits nobody a registry can resolve.

    Each value is an entity id or a resolvable IRI (ORCID / ROR), wired through
    the shared resolver so a bare identifier still emits a proper reference.

    The contact is the metadata slot, or failing that the sole Investigation's
    ``contactPoint`` / ``contact_point`` / ``contact`` — the entity the root stands
    for, and where an agent writes it — so an ORCID the fold copied as a string
    becomes a reference. No context term takes ``contact``, so
    :func:`_preserve_unowned_fields` keeps it as a PropertyValue unless it is the
    contactPoint wired here.
    """
    m = state.metadata
    investigations = state.list_entities("Investigation")
    sole = investigations[0].fields if len(investigations) == 1 else {}
    inv_contact = _first_of(sole, ("contactPoint", "contact_point", "contact"))
    for prop, value in (
        ("publisher", m.publisher),
        ("creator", m.creator),
        ("contactPoint", m.contact or inv_contact),
    ):
        if value:
            _wire_reference(crate.root_dataset, prop, value, idx)
    people = state.list_entities("Person")
    for stated in m.people:
        for person in people:
            if _is_stated(person, stated) and (node := _node_for(idx, person)) is not None:
                _append_unique(crate.root_dataset, "author", node)


def _is_stated(person: Entity, stated: dict[str, str]) -> bool:
    """Whether *person* is the one a deposit's record states as *stated*.

    By the ORCID iD where both have one, else by the name whatever its case and
    spacing: the ORCID record may spell the name otherwise than the deposit does.
    """
    orcids = [_bare_orcid(v) for v in (person.fields.get("orcid"), stated.get("orcid")) if v]
    if len(orcids) == 2:
        return orcids[0] == orcids[1]
    name = " ".join(str(stated.get("name") or "").split()).casefold()
    return bool(name) and name == " ".join(str(person.fields.get("name") or "").split()).casefold()


# Per-vendor documentation-URL patterns. Keyed by LiteLLM's ``litellm_provider``
# — the vendor that actually made the model, which is NOT the configured
# provider (that records the API family, and a DeepSeek model served over an
# OpenAI-compatible endpoint reports "openai"). Only vendors whose per-model
# page follows a stable, verified path belong here; a guessed pattern would mint
# a confidently wrong identifier, which is worse than none (D5).
_MODEL_DOCS_URL_PATTERNS: dict[str, str] = {
    "openai": "https://developers.openai.com/api/docs/models/{model}",
    # Azure AI Foundry serves many vendors' models from one catalogue, and the
    # catalogue page is the right identity for a model accessed that way — it is
    # the deployment the crate was actually produced with.
    "azure_ai": "https://ai.azure.com/catalog/models/{model}",
    "azure": "https://ai.azure.com/catalog/models/{model}",
}


def _model_vendor(model: str) -> str | None:
    """Who served *model*, preferring what the user configured.

    Order matters:

    1. The **configured** ``model_provider`` — chosen explicitly during setup
       (``azure_ai``, ``deepseek``, …). It is a declaration, not a guess, and it
       describes where this crate's model actually ran: a gpt model reached
       through Azure AI belongs to the Azure catalogue, not to openai.com.
    2. LiteLLM's ``litellm_provider`` for the exact model — the vendor that made
       it, for when nothing was configured.

    ``None`` when neither answers, so the caller falls back rather than mislabel.
    """
    try:
        from builder.config import get_model_provider

        configured = get_model_provider()
        if configured:
            return str(configured).strip().lower()
    except Exception:  # noqa: BLE001 — config must never break an export
        logger.debug("configured model provider unavailable", exc_info=True)
    try:
        from builder.pricing import get_model_vendor

        return get_model_vendor(model)
    except Exception:  # noqa: BLE001 — identity lookup is best-effort
        logger.debug("model vendor lookup failed for %r", model, exc_info=True)
        return None


def _model_docs_url(model: str) -> str | None:
    """The authoritative documentation URL for *model*, or ``None`` if unknown.

    BASE requires a ``url`` on every ``SoftwareApplication``, so a model can
    only be modelled as one when a real page exists to point at.

    The vendor comes from the model table rather than from the configured
    provider or a name prefix, so a DeepSeek model served over an
    OpenAI-compatible endpoint is not handed an openai.com URL. A model with no
    known pattern returns ``None`` and is recorded as a plain PropertyValue
    instead — inventing a URL to satisfy a validator is the fabrication D5
    forbids.
    """
    name = (model or "").strip()
    if not name:
        return None
    vendor = _model_vendor(name)
    if vendor is None and name.lower().startswith("gpt-"):
        vendor = "openai"  # offline / unlisted model, but the family is explicit
    pattern = _MODEL_DOCS_URL_PATTERNS.get(vendor or "")
    return pattern.format(model=name) if pattern else None


def _add_generator_provenance(state: CrateState, crate: ROCrate) -> None:
    """Record the generating application, model and run cost on the crate."""
    gen = state.generator
    if not gen or not gen.name:
        return

    app = crate.add(
        ContextEntity(
            crate,
            gen.url or f"#{_slug(gen.name)}",
            properties={
                "@type": "SoftwareApplication",
                "name": gen.name,
                **({"version": gen.version} if gen.version else {}),
                **({"url": gen.url} if gen.url else {}),
            },
        )
    )

    action_props: dict[str, Any] = {
        "@type": "CreateAction",
        "name": f"{gen.name} build",
    }
    if gen.started_at:
        action_props["startTime"] = gen.started_at
    if gen.ended_at:
        action_props["endTime"] = gen.ended_at
    action = crate.add(ContextEntity(crate, f"#{_slug(gen.name)}_run", properties=action_props))
    action.append_to("instrument", app)
    # A step executes a deposited document or a record (D17). The build wrote the
    # records from what the deposit states; a document is the deposit's own file.
    executed = {
        protocol.id: protocol
        for entity in crate.get_entities()
        for protocol in _linked_nodes(entity, "executesLabProtocol")
    }
    records = (i for i, protocol in executed.items() if not _is_file_node(protocol))
    action["result"] = [{"@id": "./"}, *({"@id": i} for i in records)]

    # The model is named as a PropertyValue of the run, NOT as a
    # SoftwareApplication instrument. Naming it is the point of this record — a
    # reader cannot judge LLM-assisted metadata without knowing what assisted it
    # — but BASE requires every SoftwareApplication to carry `url` AND `version`,
    # and a hosted model has neither authoritatively: there is no resolvable URL
    # for "gpt-5.6-luna", and the tool's own URL would name the wrong thing.
    # Typing it as software therefore blocked BASE behind a rule that could only
    # be satisfied by inventing an identifier (D5). A PropertyValue states
    # exactly what is known, which is the model's name and who served it.
    model_url = _model_docs_url(gen.model or "")
    if gen.model and model_url:
        # A real docs page exists, so the model can be a proper instrument of the
        # run: linked, resolvable, and satisfying BASE truthfully. ``version`` is
        # the exact model string the API reported — the most precise version
        # information available (a dated snapshot like gpt-4o-2024-08-06 carries
        # its own).
        model_props: dict[str, Any] = {
            "@type": "SoftwareApplication",
            "name": gen.model,
            "url": model_url,
            "version": gen.model,
        }
        # Name the vendor the URL points at, not the API family: recording
        # "openai" beside an ai.azure.com link describes two different things
        # and neither of them is where this crate's model ran.
        vendor = _model_vendor(gen.model) or gen.provider
        if vendor:
            model_props["provider"] = vendor
        action.append_to(
            "instrument",
            crate.add(ContextEntity(crate, f"#model_{_slug(gen.model)}", properties=model_props)),
        )

    for label, value in (
        # Named as a plain fact when it could not be an entity (no known docs
        # page), so the record still says which model produced the crate.
        ("Model", gen.model if not model_url else None),
        ("Model provider", gen.provider),
        ("Drafter model", gen.drafter_model),
        # Which build made this crate: "react" (the ReAct loop), or absent for a
        # crate exported from tool calls alone. Without it the crate alone cannot
        # say which path wrote it, so comparing runs needs an external record of
        # which run wrote which directory — exactly the unlinked context this
        # tool exists to remove.
        ("Build architecture", gen.architecture),
    ):
        if not value:
            continue
        action.append_to(
            "additionalProperty",
            crate.add(
                ContextEntity(
                    crate,
                    param_id(label, str(value)),
                    properties={"@type": "PropertyValue", "name": label, "value": str(value)},
                )
            ),
        )

    for key, label, unit in _GENERATOR_METRICS:
        value = getattr(gen, key, None)
        if not value:
            continue
        pv_props: dict[str, Any] = {
            "@type": "PropertyValue",
            "name": label,
            "value": str(value),
        }
        if unit:
            pv_props["unitText"] = unit
        action.append_to(
            "additionalProperty",
            crate.add(ContextEntity(crate, param_id(label, str(value)), properties=pv_props)),
        )
    for key, value in (gen.settings or {}).items():
        action.append_to(
            "additionalProperty",
            crate.add(
                ContextEntity(
                    crate,
                    param_id(key, str(value)),
                    properties={
                        "@type": "PropertyValue",
                        "name": key,
                        "value": str(value),
                    },
                )
            ),
        )
    crate.root_dataset.append_to("mentions", action)


def _condition_table_rel(exp_pid: str) -> str:
    """Crate-relative path of an Exposure's condition-table CSV.

    Shared by the build (``_synth_condition_table``) and the row-population tool
    (``populate_condition_table``) so both target the exact same file.
    """
    return f"data/{_slug(exp_pid)}_condition_table.csv"


def _node_id(node: Any) -> str | None:
    """The @id of an ro-crate node (None if it has none)."""
    return getattr(node, "id", None)


def _build_csvw_schema(
    crate: ROCrate,
    *,
    schema_id: str,
    schema_name: str,
    id_prefix: str,
    columns: tuple[dict[str, str], ...],
    value_urls: dict[str, str | None] | None = None,
) -> ContextEntity:
    """Build a ``csvw:Schema`` entity from a tuple of typed column descriptors.

    Each column is emitted as a ``csvw:Column`` graph node (ro-crate-py requires
    nested objects to be referenceable entities, not inline dicts) carrying its
    ``datatype`` and ``propertyUrl``. Columns named in ``value_urls`` additionally
    get a ``valueUrl`` resolving to an in-crate entity id (emitted as an ``{@id}``
    reference). Used by the condition table (Issue #94, #180).
    """
    value_urls = value_urls or {}
    schema = crate.add(
        ContextEntity(
            crate,
            schema_id,
            properties={
                "@type": ["csvw:Schema", "CreativeWork"],
                "name": schema_name,
            },
        )
    )
    for col in columns:
        title = col["titles"]
        # `titles` is the CSVW property; `name` is the schema.org one. These nodes
        # also carry schema:DefinedTerm, which makes them Contextual Entities, and
        # RO-Crate requires those to have a `name` — carrying only `titles` earns
        # findings per column. The column title IS the human-readable name,
        # so this states nothing new, it states it under the term the base profile
        # reads.
        props: dict[str, Any] = {"@type": "csvw:Column", "name": title, **col}
        # propertyUrl stays an {"@id"} reference. Emitting it as a bare URI
        # string reads as the faithful CSVW form — propertyUrl IS typed as a
        # URI — and it is tempting to argue the term is only cited, not
        # described. But some of these terms ARE described here: a
        # CellLineSample materialises NCIT_C16403 as a `cell line` DefinedTerm,
        # and the base profile then flags "references NCIT_C16403 as a string"
        # and fails the whole pass. Making cited vocabulary a string was right
        # for propertyID, whose values (ORCID, PubChem, DTXSID scheme IRIs) the
        # crate never describes; it does not carry over here, and
        # tests/test_csvw_payload.py is what says so.
        if col.get("propertyUrl"):
            props["propertyUrl"] = {"@id": col["propertyUrl"]}
        if value_urls.get(title):
            # Same rule for valueUrl: emit the resolved Sample / MolecularEntity
            # link as an {@id} reference, never a bare string @id.
            props["valueUrl"] = {"@id": value_urls[title]}
        column = crate.add(ContextEntity(crate, f"{id_prefix}_col_{title}", properties=props))
        schema.append_to("columns", column)
    return schema


def _build_condition_table_schema(
    crate: ROCrate,
    exp_slug: str,
    cells: list[Any],
    chems: list[Any],
    *,
    multivalued: set[str] | None = None,
) -> ContextEntity:
    """The csvw:Schema entity describing the condition table's typed columns.

    The cell-line and compound columns resolve their ``valueUrl`` to the in-crate
    Sample / MolecularEntity id, so a row's value maps to its entity (#94, #180).

    That is a claim about the **whole column**: every row maps to that one entity.
    So a column has it only when the step used exactly one Sample or compound; one
    of a step that used several has none, rows or not (#938). *multivalued* names
    the columns the populated CSV shows carrying more than one distinct value
    (:func:`~builder.tools.data_content.condition_table_multivalued_columns`); each
    one drops its ``valueUrl`` too rather than assert an unverified mapping (D5,
    #408). The guard is per-column: a single-valued ``cell_line`` keeps its claim
    even when ``compound`` loses one.
    """
    dropped = multivalued or set()
    value_urls: dict[str, str | None] = {}
    for column, nodes in (("cell_line", cells), ("compound", chems)):
        ids = {_node_id(node) for node in nodes}
        value_urls[column] = ids.pop() if len(ids) == 1 and column not in dropped else None
    return _build_csvw_schema(
        crate,
        schema_id=f"#{exp_slug}_condition_table_schema",
        schema_name="Condition table schema",
        id_prefix=f"#{exp_slug}",
        columns=_CONDITION_TABLE_COLUMNS,
        value_urls=value_urls,
    )


def _synth_condition_table(
    crate: ROCrate,
    output_dir: Path | None,
    exp_pid: str,
    cells: list[Any],
    chems: list[Any],
    *,
    materialize_payload: bool = True,
) -> File:
    """The CSVW condition table of one Exposure: the run's per-well design table.

    A data ``File`` (the in-payload CSV) that is also a ``csvw:Table``, not a
    protocol (#783): the registry of the exposed units, one row per well. It lists
    the compounds it names under ``schema:about``, and the caller adds the exposed
    Samples it describes. A header-only placeholder CSV is materialised so the File
    is valid in-payload, and the table is described by a typed CSVW schema
    (``tableSchema`` + ``conformsTo`` → a ``csvw:Schema`` whose columns carry
    datatype/propertyUrl, with the cell-line/compound column resolving to its entity
    id via ``valueUrl`` where the step used one; #94, #938).
    ``populate_condition_table`` writes the per-well rows.
    """
    rel = _condition_table_rel(exp_pid)
    # Only touch disk when materialising payload for an on-disk export. The
    # in-memory validate path (#87) skips the write; the File node below still
    # carries dest_path=rel so the metadata graph is complete for validation.
    source: str | None = None
    multivalued: set[str] = set()
    row_count: int | None = None
    if materialize_payload and output_dir is not None:
        dest = output_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_text(_CONDITION_TABLE_HEADER, encoding="utf-8")
        # Point source at the file we just wrote so ro-crate-py records it as
        # payload (its _copy_file no-ops when source and dest are the same file)
        # instead of warning "No source for …" (#128).
        source = str(dest)
        # A pre-populated table (#408 (b)) may contradict the column-wide valueUrl
        # the schema is about to assert; read it back and drop the claims it breaks.
        # Local import: data_content already imports from this module.
        from builder.tools.data_content import (
            condition_table_multivalued_columns,
            condition_table_row_count,
        )

        multivalued = condition_table_multivalued_columns(str(dest))
        row_count = condition_table_row_count(str(dest))
    table_props: dict[str, Any] = {
        "@type": ["File", "csvw:Table"],
        "name": _autogenerated_name("Condition table"),
        # We write this CSV ourselves, so its media type is known outright rather
        # than guessed from the extension.
        "encodingFormat": "text/csv",
    }
    # What this table IS, which we know because we generate it. States the
    # structure only — never how many rows it holds, which is the row_count
    # branch's business.
    table_props["description"] = (
        "Per-well experimental conditions for this exposure: one row per well, "
        "typed by the linked CSVW schema."
    )
    # Only a DEFINITE zero earns the note. `row_count` is None on the in-memory
    # validate path, where there is no CSV to consult — and silence there is
    # correct, because "contains no rows" is a positive claim and we have not
    # looked. Once rows land the note is simply not emitted, so a populated
    # table never carries a stale emptiness claim.
    if row_count == 0:
        table_props["description"] = _EMPTY_CONDITION_TABLE_NOTE
    # Size the CONTENT so the in-memory validate path states it too, otherwise
    # the agent is told the file has no contentSize for the whole run and only
    # the written crate disagrees.
    table_props["contentSize"] = str(
        _file_size(output_dir / rel)
        if (source and output_dir is not None)
        else len(_CONDITION_TABLE_HEADER.encode("utf-8"))
    )
    table = crate.add(File(crate, source, dest_path=rel, properties=table_props))
    for chem in chems:
        _append_unique(table, "about", chem)
    # Typed CSVW: a linked schema entity carries the per-column datatype +
    # propertyUrl (and valueUrl resolving the cell-line/compound columns to their
    # entity ids). The table points to it via tableSchema (canonical CSVW) and
    # conformsTo (RO-Crate conformance — not a bare inline tableSchema dict).
    # Issue #94.
    schema = _build_condition_table_schema(
        crate, _slug(exp_pid), cells, chems, multivalued=multivalued
    )
    table["tableSchema"] = {"@id": schema.id}
    table.append_to("conformsTo", schema)
    return table


def _file_size(path: Path) -> int | None:
    """Byte count for *path*, or None when it cannot be read.

    A `contentSize` is a positive claim about a file, so a stat that fails
    produces no property rather than a zero — the base profile asking for the
    size is a smaller problem than the crate asserting the wrong one.
    """
    try:
        return path.stat().st_size
    except OSError:
        logger.debug("Could not size %s for contentSize", path, exc_info=True)
        return None


def _linked_nodes(process_node: Any, *keys: str) -> list[Any]:
    """The entity node(s) a built process links under any of *keys*, de-duped."""
    out: list[Any] = []
    seen: set[Any] = set()
    for key in keys:
        value = process_node.get(key)
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            cid = getattr(item, "id", None)
            if cid is None or cid in seen:
                continue
            seen.add(cid)
            out.append(item)
    return out


def _prepared_samples(cultures: list[Any]) -> list[Any]:
    """Where an assay's preparation ended (#785): the cultured Samples none of its
    cultures consumed. The build widens a step onto these, never onto an
    intermediate; a per-line split (#678) ends once per line."""
    fed = {n.id for c in cultures for n in _linked_nodes(c, "input", "object")}
    return [
        n
        for c in cultures
        for n in _linked_nodes(c, "output", "result")
        if _is_sample_node(n) and n.id not in fed
    ]


def _drafted_exposed_samples(cells: list[Any], drafted: list[Any], named: list[Any]) -> list[Any]:
    """The drafted exposed Sample of each consumed Sample in *cells*, else ``None``.

    A drafted exposed Sample is the exposed sample of the consumed Sample it
    derives from. One deriving from none of them goes to what the step's draft
    *named* as consumed, then to the rest in order. Where it stands in the draft
    says nothing: a split culture's drafted Sample is held by the part growing its
    line (#678), which need not be the first, so pairing by position put the
    drafter's exposed cells on another line's culture.
    """
    mine: list[Any] = [None] * len(cells)
    loose: list[Any] = []
    for sample in drafted:
        lineage = _child_ids(sample, "derivesFrom")
        at = next((i for i, c in enumerate(cells) if mine[i] is None and c.id in lineage), None)
        if at is None:
            loose.append(sample)
        else:
            mine[at] = sample
    stated = {n.id for n in named}
    for at in sorted(range(len(cells)), key=lambda i: cells[i].id not in stated):
        if mine[at] is None and loose:
            mine[at] = loose.pop(0)
    return mine


def _chain_processes(built: list[tuple[Any, str, Any]]) -> None:
    """Make each step consume what the step before it produced (#650).

    Every flavour used to read its inputs straight from the drafter with no link
    to its neighbours — ``samples or obj`` for a readout, ``obj or samples`` for
    an analysis. Handed a chain whose steps all name the cultured sample, the
    crate drew a star: the raw and processed tiers both hung off the culture, and
    the analysis "analysed" a Sample where the profile asks for the raw data.

    Two corrections, both deliberately narrow, applied per assay so a four-assay
    crate does not thread one assay's exposure into another's readout:

    * **A readout that consumes the culture, or what the exposure consumed, while
      an exposure intervened** is redirected to the exposed sample. A readout
      naming anything else is left alone, and so is one in an assay with **no**
      exposure at all — a characterisation run measures the culture, and that is
      the truth rather than the defect. An ``input`` linked beside the drafted
      object is added back afterwards (:func:`_keep_linked_readout_inputs`).
    * **A Sample in an analysis's object** is the wrong KIND for the slot, which
      the profile describes as the raw/condition data being analysed, so it is
      replaced by the files the readout produced. A File the drafter named is the
      right kind and survives untouched.

    The object is never emptied: both flavours carry a REQUIRED ``schema:object``
    under the tox profile, so a correction with nothing to put in its place makes
    no change at all rather than trading a wrong answer for a violation.
    """
    groups: dict[Any, dict[str, list[Any]]] = {}
    for assay, ptype, node in built:
        key = getattr(assay, "id", None)
        groups.setdefault(key, {}).setdefault(ptype, []).append(node)

    # What counts as a cultured sample is a STUDY-level question, not an assay
    # one: culturing is shared, and S-VHPS22's deiodinase assay exposes and
    # measures cells the metabolism assay grew. Scoped to the group, that assay's
    # `cultured_ids` came out empty, the guard below never matched, and its
    # readout kept consuming the culture with an exposure sitting between them —
    # the half of #650 that survived it (#678).
    #
    # Only this lookup widens. `exposed` stays per-assay: one assay's exposure
    # must never become another's readout input.
    cultured_ids = {
        getattr(n, "id", None)
        for _assay, ptype, node in built
        if ptype == "TestSystemPreparation"
        for n in _linked_nodes(node, "output", "result")
    }

    for by_type in groups.values():
        exposed = [
            n
            for proc in by_type.get("Exposure", [])
            for n in _linked_nodes(proc, "output", "result")
            if _is_sample_node(n)
        ]
        upstream = cultured_ids | {
            n.id for p in by_type.get("Exposure", []) for n in _linked_nodes(p, "input", "object")
        }
        for readout in by_type.get("EndpointReadout", []):
            if not exposed:
                continue
            consumed = _linked_nodes(readout, "input", "object")
            consumed_ids = {getattr(n, "id", None) for n in consumed}
            # Only a readout hanging off the culture or what the exposure consumed —
            # or off nothing — is the defect. One naming its own material knows
            # better than we do.
            if consumed_ids and not consumed_ids <= upstream:
                continue
            _set_refs(readout, "input", exposed)

        readout_files = [
            n for proc in by_type.get("EndpointReadout", []) for n in _result_file_nodes(proc)
        ]
        for analysis in by_type.get("DataAnalysis", []):
            consumed = _linked_nodes(analysis, "input", "object")
            kept = [n for n in consumed if not _is_sample_node(n)]
            if len(kept) == len(consumed) and kept:
                continue  # every value is already the right kind
            replacement = kept or readout_files
            if replacement:
                _set_refs(analysis, "input", replacement)


def _set_refs(node: Any, prop: str, entities: list[Any]) -> None:
    """Replace ``node[prop]`` with references to *entities*."""
    node[prop] = [{"@id": getattr(e, "id", e)} for e in entities]


def _keep_linked_readout_inputs(state: CrateState, idx: dict[str, Any]) -> None:
    """Keep what was linked to a readout as its ``input`` beside its drafted object.

    A step reads ``samples``, then ``object``, then ``input``, so an ``input`` linked
    next to the object the chain drafted was read by nothing, and
    :func:`_chain_processes` then redirected the readout to the exposed sample alone.
    Such a link names material the readout measured as well (S-VHPS20 sequenced its
    unexposed day-0 progenitors beside the exposed cultures), so it is added once
    that pass is done: the exposed sample joins it rather than replacing it. A
    readout whose only input is the linked one is corrected like a drafted one.
    """
    for proc in state.list_entities("LabProcess"):
        f = proc.fields
        if (f.get("process_type") or f.get("additionalType")) != "EndpointReadout":
            continue
        if not (_resolve_many(idx, f.get("samples")) or _resolve_many(idx, f.get("object"))):
            continue
        node = _node_for(idx, proc)
        for linked in _resolve_many(idx, f.get("input")) if node is not None else []:
            _append_unique(node, "input", linked)


def _widen_to_every_cultured_line(
    readout: Any,
    consumed: list[Any],
    cultured: list[Any],
    cultured_ids: set[Any],
    *,
    exposed: bool,
) -> None:
    """Let a characterisation readout measure where every line's preparation ended.

    With no Exposure in the assay, :func:`_chain_processes` returns before its
    own "hanging off the culture" rule can fire, and the caller skips any readout
    that already names AN input. Since #678 cultured each line separately, that
    leaves the other lines' samples produced and consumed by nothing — in the
    reference deposit's Deiodinase assay, MO3.13's cultured sample appears in
    ``ro-crate-metadata.json`` exactly twice: as its own node, and as its
    culture's ``output``.

    This asserts nothing the caller does not already assert. Its empty-input
    branch states that a characterisation run measures the cultured material;
    #678 only made "the cultured material" plural, and a line an assay cultured
    but measured with nothing would have no reason to be in the assay at all.

    Bounded by a subset test: a readout naming anything but where this assay's
    preparation ended is stating something the build did not derive, and knows
    better than we do (D5). An assay that exposed material is left alone
    entirely — there the cultured samples are the exposure's to consume.
    """
    if exposed or not cultured:
        return
    consumed_ids = {getattr(n, "id", None) for n in consumed}
    if not consumed_ids <= cultured_ids:
        return
    missing = [n for n in cultured if getattr(n, "id", None) not in consumed_ids]
    if missing:
        _set_refs(readout, "input", consumed + missing)


def _floor_readout_objects(crate: ROCrate, built: list[tuple[Any, str, Any]]) -> None:
    """A readout names what it measured, even with nothing upstream to name.

    ``tox:EndpointReadoutConsumesExposedMaterial``
    (profiles/shapes/tox/4_lab_process_endpoint_readout.ttl, added 282de2d)
    makes ``schema:object`` a Violation. :func:`_chain_processes` wires a readout
    only where its own assay has an Exposure that emitted a Sample, so the
    characterisation run that shape's own comment calls legitimate reaches the
    crate with ``"input": null`` and fails the profile the build asserts.

    The culture comes first and a placeholder only where there is none: a
    characterisation run measures the cultured material, which
    :func:`_chain_processes` already calls the truth rather than the defect.
    Minting a stand-in beside real material would state an input nobody has.

    Runs AFTER the chaining pass, never at construction time. A placeholder
    minted while the process is built makes the readout's consumed set non-empty
    and outside the culture and what the exposure consumed -- the condition
    :func:`_chain_processes` reads as "this readout knows better than we do". So
    an early floor DISPLACES the exposed Sample it exists to stand in for, brings
    back the star graph #650 removed, and leaves that sample consumed by nothing
    (#678). The existing suite cannot see it: ``draft_process_chain`` always
    supplies an object, so the floor never fires there.

    No ``sampleType`` on the placeholder -- it stands for an input nobody stated,
    and typing it as cultured material would assert a lineage never established
    (D5).
    """
    groups: dict[Any, dict[str, list[Any]]] = {}
    for assay, ptype, node in built:
        key = getattr(assay, "id", None)
        groups.setdefault(key, {}).setdefault(ptype, []).append(node)

    for by_type in groups.values():
        cultured = _prepared_samples(by_type.get("TestSystemPreparation", []))
        cultured_ids = {getattr(n, "id", None) for n in cultured}
        # Whether anything in this assay exposed material. Where something did,
        # the readout consumes what the exposure produced and the cultured
        # samples are the exposure's to consume, so nothing below applies.
        exposed = any(
            _is_sample_node(n)
            for proc in by_type.get("Exposure", [])
            for n in _linked_nodes(proc, "output", "result")
        )
        for readout in by_type.get("EndpointReadout", []):
            consumed = _linked_nodes(readout, "input", "object")
            if consumed:
                _widen_to_every_cultured_line(
                    readout, consumed, cultured, cultured_ids, exposed=exposed
                )
                continue
            if cultured:
                _set_refs(readout, "input", cultured)
                continue
            fragment = str(getattr(readout, "id", "")).rsplit("#", 1)[-1]
            label = readout.properties().get("name")
            _set_refs(
                readout,
                "input",
                [_synth_sample(crate, f"#{fragment}_input", f"Measured ({label})")],
            )


def _add_processes(
    state: CrateState,
    crate: ROCrate,
    idx: dict[str, Any],
    output_dir: Path | None,
    *,
    materialize_payload: bool = True,
) -> None:
    # (assay, process_type, built node) for the chaining pass below. A process is
    # built in isolation — it cannot see its neighbours — so making each step
    # consume what the previous one produced has to happen once every step exists.
    built: list[tuple[Any, str, Any]] = []
    # The cultures each assay ran, filled as they are built and read when its
    # exposure is (#678). An exposure consumes where its assay's preparation chain
    # ended, and after the per-line split that is one Sample per line where the
    # draft named only one — so the cultures have to exist first. Ordering the pass
    # is enough; nothing else here depends on the draft's own order.
    cultures_by_assay: dict[Any, list[Any]] = {}
    # document id -> [(assay_id, assay node, document node)], one row per process
    # that follows it. Placement waits for all of them; see `_place_protocols`.
    protocol_use: dict[Any, list[tuple[Any, Any, Any]]] = {}
    # (built node, what the lab stated about its protocol), read once every step
    # exists; see `_execute_documents`.
    followed: list[tuple[Any, dict[str, Any]]] = []
    ordered = sorted(
        state.list_entities("LabProcess"),
        key=lambda p: (
            0
            if (p.fields.get("process_type") or p.fields.get("additionalType"))
            == "TestSystemPreparation"
            else 1
        ),
    )
    # Every id a drafted step mints, so that no protocol record takes one.
    reserved = frozenset(_mint_id(p) for p in ordered)
    # What the lab stated about a step: the protocols the drafter recorded. They are
    # no crate nodes of their own; each fills the record of the step that names it or,
    # where that step executes documents, their empty description and url and an
    # alternateName (see `_execute_documents`).
    stated_idx: dict[str, Any] = {}
    for protocol in state.list_entities("LabProtocol"):
        _idx_add(stated_idx, protocol, protocol)
    for proc in ordered:
        f = proc.fields
        ptype = f.get("process_type") or f.get("additionalType") or ""
        pid = _mint_id(proc)
        name = f.get("name") or ptype or "Process"
        # `protocol` is the word an agent reaches for, and it wrote the real
        # LabProtocol id under it while this read only `labprotocol` — so the
        # link was in state, resolved to nothing, and every process fell through
        # to a synthesised placeholder. The crate then carried TWO protocols: a
        # stub each process pointed at, and the actual SOP nobody referenced.
        # Same failure as `data_processing` / `computational_tool` below; same
        # answer, accept both spellings.
        # The step follows the documents the deposit places on it; a document the
        # drafter named counts only where the deposit places none (D17, #789). It
        # is built with a record based on them and filled with what the lab stated.
        named = _resolve_many(idx, _first_of(f, _PROTOCOL_ALIASES))
        stated = next(
            (p.fields for p in _resolve_many(stated_idx, _first_of(f, _PROTOCOL_ALIASES))), None
        )
        if ptype == "TestSystemPreparation":
            # Culturing is study-level, so documents are keyed on the CELL LINE
            # rather than the assay — every assay growing SK-N-AS follows the one
            # SK-N-AS procedure, and the deposit ships one document per line.
            deposited = _culture_protocols(
                state,
                crate,
                _culture_cell_lines(f, idx, name),
                idx,
                materialize_payload=materialize_payload,
            )
        else:
            # Everything else is assay-scoped: the deposit files an assay's
            # procedures beside its data, and the Assay already lists them under
            # hasPart. A document lands on EndpointReadout unless it is source
            # code or says it is about culturing or analysis, because measuring is
            # what an assay's SOP describes. No cue sends one to the Exposure, and
            # DataAnalysis legitimately comes up empty on the real deposit — no
            # document there covers that step — so those steps follow what was
            # named, or keep a record based on nothing (D17).
            deposited = _assay_protocol_documents(state, proc, idx, ptype)
        assay_key = f.get("assay_id")
        lines = _culture_cell_lines(f, idx, name) if ptype == "TestSystemPreparation" else []
        if ptype == "TestSystemPreparation" and len(lines) > 1 and not f.get("co_culture"):
            # ONE TestSystemPreparation per cell line (#678). A draft naming several lines
            # is several culturing activities: the deposit ships one culture
            # protocol PER LINE, and a single step emitting one Sample from N
            # lines asserts a co-culture that never happened. Only an explicit
            # `co_culture` keeps them together — N lines in one draft is the
            # ambiguity being removed, not evidence of a mixture.
            nodes = []
            # One part claims the drafter's first output Sample: the one growing the
            # line that Sample derives from, so the step and the lineage name the
            # same line, or the first where it derives from none of them. The rest
            # synthesize their own, so it is claimed once; a further output the
            # drafter names is claimed by no part.
            drafted = _resolve_many(idx, f.get("result")) or _resolve_many(idx, f.get("output"))
            lineage = _child_ids(drafted[0], "derivesFrom") if drafted else []
            claim = next((i for i, node in enumerate(lines) if node.id in lineage), 0)
            for index, line in enumerate(lines):
                label = _node_label(line) or f"line {index + 1}"
                sub_pid = f"{pid}_{_slug(label)}"
                per_line = _culture_protocols(
                    state, crate, [line], idx, materialize_payload=materialize_payload
                )
                nodes.append(
                    _build_process(
                        crate,
                        ptype,
                        sub_pid,
                        f"Culture {label}",
                        f,
                        per_line or named,
                        idx,
                        output_dir,
                        materialize_payload=materialize_payload,
                        reserved=reserved,
                        stated=stated,
                        cell_lines=[line],
                        keep_drafted_result=(index == claim),
                    )
                )
        else:
            nodes = [
                _build_process(
                    crate,
                    ptype,
                    pid,
                    name,
                    f,
                    deposited or named,
                    idx,
                    output_dir,
                    materialize_payload=materialize_payload,
                    cultures=cultures_by_assay.get(assay_key),
                    reserved=reserved,
                    stated=stated,
                )
            ]
        if ptype == "TestSystemPreparation":
            cultures_by_assay.setdefault(assay_key, []).extend(nodes)
        for node in nodes:
            followed.append((node, stated or {}))
            _add_named_parameters(crate, node, f.get("parameters"))
            # No constructor takes the step's own description, so it is written here (#934).
            if f.get("description"):
                node["description"] = f["description"]
            _wire_process_node(
                state,
                crate,
                idx,
                proc,
                node,
                f,
                ptype,
                built,
                protocol_use,
                first=(node is nodes[0]),
            )

    _execute_documents(crate, followed)
    _place_protocols(state, idx, protocol_use)
    _chain_processes(built)
    _keep_linked_readout_inputs(state, idx)
    _floor_readout_objects(crate, built)


def _execute_documents(crate: ROCrate, followed: list[tuple[Any, dict[str, Any]]]) -> None:
    """Let each step whose documents are deposited files execute them (D17).

    *followed* pairs every built step with what the lab stated about its protocol.
    A step is built with a record based on its documents, because it cannot see
    its neighbours and a document carries one protocol type and one set of
    reagents. A step therefore executes its documents only where every step that
    would execute one of them agrees: the same ``intendedUse`` term (none is a
    kind of its own), the same reagents, and no second stated description or
    url. It then executes all of them and its record is removed. Where steps
    disagree, each of them keeps its record, as does a step with a document that
    is not a File.

    What the record carried is written on each executed document: the protocol
    type, the reagents, and the description and url the lab stated where the
    document has none, which is the rule of ``draft_protocol``. The document
    keeps its name, and another name the lab stated becomes an ``alternateName``.
    It is typed ``LabProtocol`` if it was not: the export adds an undrafted
    scanned document as a plain File. This runs once every step is built, so
    nothing written here is lost when :func:`_scanned_protocol_document` replaces
    a node.
    """
    candidates: list[tuple[Any, Any, list[Any], dict[str, Any]]] = []
    # document id -> the protocols (type and reagents), descriptions and urls that
    # the steps which would execute it state.
    claims: dict[str, tuple[set[Any], set[str], set[str]]] = {}
    for step, stated in followed:
        records = _linked_nodes(step, "executesLabProtocol")
        documents = _linked_nodes(records[0], "isBasedOn") if records else []
        if not documents or not all(_is_file_node(d) for d in documents):
            continue
        record = records[0]
        candidates.append((step, record, documents, stated))
        protocol = (
            tuple(_child_ids(record, "intendedUse")),
            frozenset(_child_ids(record, "reagent")),
        )
        for document in documents:
            protocols, descriptions, urls = claims.setdefault(document.id, (set(), set(), set()))
            protocols.add(protocol)
            # A statement may be a reference or a list as well as a text, so each
            # is compared by its JSON.
            for key, said in (("description", descriptions), ("url", urls)):
                if stated.get(key):
                    said.add(json.dumps(stated[key], sort_keys=True, default=str))
    agreed = {
        document_id
        for document_id, (protocols, descriptions, urls) in claims.items()
        if len(protocols) == 1 and len(descriptions) <= 1 and len(urls) <= 1
    }

    for step, record, documents, stated in candidates:
        if not all(document.id in agreed for document in documents):
            continue
        for document in documents:
            types = document.type if isinstance(document.type, list) else [document.type]
            if "LabProtocol" not in types:
                # ro-crate-py guards `entity["@type"] = …`, so write the backing JSON-LD.
                document.properties()["@type"] = [*types, "LabProtocol"]
            for key in ("intendedUse", "reagent"):
                if key in record:
                    document[key] = record[key]
            for key in ("description", "url"):
                if stated.get(key) and document.get(key) in (None, ""):
                    document[key] = stated[key]
            names = document.get("alternateName") or []
            names = [document.get("name"), *(names if isinstance(names, list) else [names])]
            if stated.get("name") and stated["name"] not in names:
                document.append_to("alternateName", stated["name"])
        step["executesLabProtocol"] = documents
        crate.delete(record)


def _place_protocols(
    state: CrateState,
    idx: dict[str, Any],
    protocol_use: dict[Any, list[tuple[Any, Any, Any]]],
) -> None:
    """Hang each deposited document a step follows where its use says it belongs
    (#678).

    `_link_to_study`'s own contract is that "a protocol that governs several
    assays is a study-level document and the backbone should say so" — but the
    build keyed on the protocol's KIND, hoisting every culture protocol to the
    Study however many assays actually followed it, and nesting every other one
    under its Assay however many shared it. Reuse decides now:

    * followed by more than one assay -> the Study, once
    * followed by exactly one -> that Assay

    Each is a deposited File (D17), so the #532 reachability rule applies either
    way: nest it, and keep the root's reference.
    """
    for rows in protocol_use.values():
        assays = {key for key, _assay, _protocol in rows if key is not None}
        _key, assay, protocol = rows[0]
        if len(assays) > 1:
            _link_to_study(study := _study_of(state, idx, _key), protocol)
            if study is not None:
                continue
        if assay is not None:
            _append_unique(assay, "hasPart", protocol)


def _wire_process_node(
    state: CrateState,
    crate: ROCrate,
    idx: dict[str, Any],
    proc: Entity,
    node: Any,
    f: dict[str, Any],
    ptype: str,
    built: list[tuple[Any, str, Any]],
    protocol_use: dict[Any, list[tuple[Any, Any, Any]]],
    *,
    first: bool,
) -> None:
    """Register one built process and hang its files and protocols off its Assay.

    Split out of :func:`_add_processes` because a culture of several lines builds
    several nodes and each needs the same wiring (#678). Only the ``first`` is
    registered in ``idx`` under the draft's id: a reference to the draft has to
    resolve to something, and the parts are otherwise indistinguishable to it —
    the chaining pass reaches the rest through what they produced.
    """
    if first:
        _idx_add(idx, proc, node)
        # Wire any additionalProperty references onto the process (gold
        # #report_analysis -> [#pv_repro_score]). Mirrors the root/assay reference
        # wiring: only PropertyValues already present in state (or bare IRIs) are
        # referenced; an unresolvable, non-IRI value is dropped, never fabricated
        # (D5 — the score itself is computed elsewhere, not here).
        _wire_references(node, "additionalProperty", f.get("additionalProperty"), idx)
    # Everything below runs for EVERY part of a split: each is a process of its
    # assay, and each produced its own material.
    assay = _resolve_one(idx, f.get("assay_id"))
    built.append((assay, ptype, node))
    if assay is None:
        return
    assay.append_to("about", node)
    # Result Files are the data of this assay → attach them to the Assay's
    # hasPart (ISA), de-duped, while KEEPING the root's reference (#532).
    # "Reachable transitively via File → Assay → Study → ./" was the
    # premise for dropping it, and it is false: the file tree runs through
    # directory Datasets, and an Assay without a folder is a contextual node.
    for file_node in _result_file_nodes(node):
        _append_unique(assay, "hasPart", file_node)
    # ...and so are the documents it follows, but WHERE they hang depends on how
    # many assays follow them, which is not knowable while one process is being
    # wired. Usage is recorded here and placed once every process exists.
    for protocol_node in _protocol_file_nodes(node):
        protocol_use.setdefault(getattr(protocol_node, "id", None), []).append(
            (f.get("assay_id"), assay, protocol_node)
        )

    _chain_processes(built)


def _add_named_parameters(crate: ROCrate, node: Any, stated: Any) -> None:
    """Write the parameters a step states under their own names.

    A parameter this tool has a field for is already on the node under that
    field's name and is not written a second time. A value that says nothing is
    left out, as it is for every parameter (``_pv``).
    """
    have = {str(p.get("name") or "").casefold() for p in _linked_nodes(node, "parameter")}
    for entry in named_parameters(stated):
        if entry["name"].casefold() in have:
            continue
        parameter = _pv(crate, entry["name"], entry["value"], None, entry.get("unit"))
        if parameter is not None:
            node.append_to("parameter", parameter)
            have.add(entry["name"].casefold())


def _build_process(
    crate: ROCrate,
    ptype: str,
    pid: str,
    name: str,
    f: dict[str, Any],
    documents: list[Any],
    idx: dict[str, Any],
    output_dir: Path | None,
    *,
    materialize_payload: bool = True,
    cell_lines: list[Any] | None = None,
    keep_drafted_result: bool = True,
    cultures: list[Any] | None = None,
    reserved: frozenset[str] = frozenset(),
    stated: dict[str, Any] | None = None,
) -> Any:
    """Build ONE process node, and the protocol record it executes.

    *documents* are what the record is based on: the deposit's documents for the
    step, or the ones the drafter named where it places none
    (:func:`_protocol_record`). Once every step is built, the step may execute
    its documents in place of the record (:func:`_execute_documents`). The keyword
    arguments carry what :func:`_add_processes` knows across nodes: how a culture
    splits (#678), which cultures an Exposure's assay ran (#785), and which ids the
    drafted steps mint:

    ``cell_lines``
        The line(s) this TestSystemPreparation grows, overriding what the draft names. A
        culture of several lines is built once per line, each call receiving one.
    ``keep_drafted_result``
        Whether the drafter's first output Sample is this node's cultured sample.
        One part of a split claims it, the part growing the line it derives from
        or else the first; the rest synthesize their own, so it is claimed once.
    ``cultures``
        The TestSystemPreparations of an Exposure's assay. Where the draft names no Sample
        but their material, the Exposure consumes where they ended.
    ``reserved``
        The ids every drafted step mints, which the record must not take.
    ``stated``
        What the lab stated about the step, which fills its record.
    """
    # input/object/samples are interchangeable aliases for the consumed inputs,
    # result/output for the produced outputs (see PROVENANCE_RELATIONS and the
    # link tool). Read both so a process round-tripped through the crate (which
    # serializes the `output`/`input` aliases) — or wired by the agent via link —
    # keeps its I/O instead of silently dropping it.
    samples = _resolve_many(idx, f.get("samples"))
    obj = _resolve_many(idx, f.get("object")) or _resolve_many(idx, f.get("input"))
    result = _resolve_many(idx, f.get("result")) or _resolve_many(idx, f.get("output"))
    chems = _resolve_many(idx, f.get("chemicals")) if ptype == "Exposure" else []
    # What the step's protocol applied: the compounds an Exposure exposed the
    # cells to, and any other reagent a step names (a readout's substrate).
    reagents = [*chems, *_resolve_many(idx, f.get("reagents"))]
    protocol = _protocol_record(
        crate, pid, ptype, name, documents, reagents, reserved, stated, f.get("preparation_type")
    )

    if ptype == "TestSystemPreparation":
        # TestSystemPreparation MUST take a cell-line Sample as object; synthesize a
        # placeholder input Sample if none was referenced/resolved.
        # EVERY named line, not just the head of the list (#650). `cell_line` is
        # a list field — S-VHPS22 cultured SK-N-AS *and* H4 for thyroid hormone
        # uptake — and reading it with `_resolve_one` dropped the rest, leaving H4
        # cultured by nothing in the whole crate despite having its own entity and
        # its own study-level culture protocol.
        # A culture of several lines is SPLIT by `_add_processes` and each part
        # arrives here with its own single line (#678). Multiple lines still
        # reaching this branch mean the caller asked for a co-culture, which is a
        # positive assertion rather than the default: N lines in one draft is the
        # ambiguity the split removes, not evidence that the cells were mixed.
        split = cell_lines is not None
        cell_lines = (list(cell_lines) if split else _culture_cell_lines(f, idx, name)) or [
            _synth_sample(crate, pid + "_input", f"Input ({name})")
        ]
        cell_line = cell_lines if len(cell_lines) > 1 else cell_lines[0]
        if result and keep_drafted_result:
            # The drafter supplied the cultured sample, which is what happens on
            # every real crate — `draft_process_chain` always does. It arrives as a
            # bare Sample, so it said neither what it is nor where it came from,
            # and the lineage stopped one link short of the cell line (#650).
            # Filled in, never overruled: a value the drafter stated survives.
            out = result[0]
            _mark_as_cultured(crate, out, cell_lines)
        else:
            # A split part is already named for its line, so naming its material
            # after the process would read "Cultured (Culture SK-N-AS)". Name it
            # for the line instead. An unsplit culture keeps the process name,
            # which is the only thing distinguishing it.
            line_label = _node_label(cell_lines[0]) if split else ""
            label = f"Cultured ({line_label})" if line_label else f"Cultured ({name})"
            out = _synth_sample(
                crate,
                pid + "_cultured",
                label,
                cell_line,
                sample_type=_cell_culture_term(crate),
            )
        return LabProcessTestSystemPreparation(
            crate,
            identifier=pid,
            name=name,
            cell_line=cell_line,
            # No default. "Standard medium" was published with propertyID
            # BAO_0000114 for data nobody supplied - a real ontology term on a
            # fabricated value, which the tox pass then called conformant. An
            # unstated medium is passed through as None so `_pv` drops it and
            # the shape's additionalProperty MUST fires as the prompt to go and
            # ask (D5 - never fabricate).
            culture_medium=f.get("culture_medium"),
            result=out,
            labprotocol=protocol,
        )

    if ptype == "Exposure":
        # The Exposure takes the cultured cell Sample(s) as object and emits the
        # EXPOSED Sample as its result (#650). ISA forbids a MolecularEntity as a
        # process object (objects MUST be File/Sample/BioSample — bundled
        # isa-ro-crate shape), so the compounds are the reagents of the protocol the
        # Exposure executes, and the condition table is data about the exposed
        # Samples (#783). A draft naming a culture's input or output, or no
        # Sample, is widened to where the preparation ended (#785), which reaches
        # every line of a split (#678); one naming another Sample knows better
        # (#650).
        cultures, named = cultures or [], samples or obj
        ends = _prepared_samples(cultures)
        chain = {
            n.id for c in cultures for n in _linked_nodes(c, "input", "object", "output", "result")
        }
        cells = ends if ends and {n.id for n in named if _is_sample_node(n)} <= chain else named
        table = _synth_condition_table(
            crate,
            output_dir,
            pid,
            cells,
            chems,
            materialize_payload=materialize_payload,
        )
        # A named placeholder when nothing resolved, so the exposure still says
        # what it exposed. The tox shape makes schema:object a Violation
        # (3_lab_process_exposure.ttl:37-43) where the bundled ISA shape rates
        # the same minCount a Warning, so an exposure whose assay has no culture
        # and no resolvable sample fails the profile the build asserts. "Cells
        # were exposed, and we do not know which" is the honest claim; naming a
        # line, or typing the placeholder as cultured material, would fabricate
        # an identity nobody stated (D5).
        #
        # AFTER the table, never before it: `_synth_condition_table` maps `cells`
        # onto the CSVW `cell_line` column's valueUrl, so flooring earlier would
        # assert column-wide that every well held the placeholder — exactly the
        # unverified mapping `_build_condition_table_schema` warns against. The
        # table keeps an empty cell_line, which is the honest state.
        cells = cells or [_synth_sample(crate, pid + "_input", f"Input ({name})")]
        # The Exposure PRODUCES the exposed cells (#650). Before this, its only
        # result was the condition table, no exposed-sample entity existed
        # anywhere in the crate, and every downstream step consumed the cultured
        # sample instead — the graph drew a star with the culture at its centre.
        # A drafter-supplied Sample is the exposed sample and is kept; anything
        # else it declared is kept alongside, never substituted.
        # ONE exposed Sample per Sample consumed (#678). Emitting a
        # single one for an exposure that took several materials would move the
        # co-culture merge down a hop rather than remove it: the reader would see
        # two lines go in and one material come out.
        drafted = [r for r in result if _is_sample_node(r)]
        rest = [r for r in result if not _is_sample_node(r)]
        mine = _drafted_exposed_samples(cells, drafted, named)
        exposed_samples: list[Any] = []
        for index, cell in enumerate(cells):
            if (sample := mine[index]) is not None:
                # A drafter-supplied Sample is the exposed sample and is kept;
                # its lineage is filled only where it arrived empty.
                if not _child_ids(sample, "derivesFrom"):
                    _append_unique(sample, "derivesFrom", cell)
                exposed_samples.append(sample)
                continue
            label = (
                f"Exposed ({name})"
                if len(cells) == 1
                else f"Exposed ({_cultured_line_label(crate, cell)})"
            )
            sid = pid + "_exposed" if index == 0 else f"{pid}_exposed_{index}"
            exposed_samples.append(
                _synth_sample(crate, sid, label, cell, sample_type=_cell_culture_term(crate))
            )
        out = rest + exposed_samples + [s for s in drafted if all(s is not m for m in mine)]
        # The table is the registry of the exposed units, so it is about them, and
        # it is its assay's data (#532: nested there, and kept in the root's hasPart).
        for sample in filter(_is_sample_node, out):
            table.append_to("about", sample)
        if (assay := _resolve_one(idx, f.get("assay_id"))) is not None:
            _append_unique(assay, "hasPart", table)
        return LabProcessExposure(
            crate,
            identifier=pid,
            name=name,
            duration=f.get("duration"),
            cell_seeding_density=f.get("cell_seeding_density"),
            microplate=f.get("microplate"),
            samples=cells,
            labprotocol=protocol,
            result=out,
            units=f.get("units"),
        )

    if ptype == "EndpointReadout":
        # The readout's result is what it measured. That used to be joined by a
        # synthesized `raw_measurements.csv` — a csvw:Table over three columns
        # from a module constant, emitted whenever the step had any result at all
        # (#180, Lane D). Once the deposit's raw tier became the result (#589)
        # that table's only effect was to bolt an empty, experiment-agnostic
        # stub beside 1048 measured rows, so it is gone rather than left to fire
        # behind the fix.
        return LabProcessEndpointReadout(
            crate,
            identifier=pid,
            name=name,
            samples=(samples or obj or None),
            labprotocol=protocol,
            result=list(result),
            detection_instrument=f.get("detection_instrument"),
            instrument_manufacturer=f.get("instrument_manufacturer"),
            measured_entity=f.get("measured_entity"),
            technical_replicate=f.get("technical_replicate"),
            endpoint=f.get("endpoint"),
            assay_kit=f.get("assay_kit"),
            substrate=f.get("substrate"),
            units=f.get("units"),
        )

    if ptype == "DataAnalysis":
        # Accept the parameter names the agent is TOLD to use. The
        # draft_process_chain tool spec advertises `computational_tool` and
        # `data_calculation_and_statistics` — the labels the tox profile itself
        # names in its violation message — while this branch only ever read
        # `software` and `data_processing`. Values written under the advertised
        # names landed in state and were read by nobody, so the process built
        # with an empty parameter list and failed "DataAnalysis process MUST have
        # at least one schema:additionalProperty" no matter how correctly the
        # agent filled it in. One session spent four attempts and fourteen
        # minutes on that. Both spellings now feed the same PropertyValue.
        return LabProcessDataAnalysis(
            crate,
            identifier=pid,
            name=name,
            object=(obj or samples),
            result=result,
            labprotocol=protocol,
            data_processing=(
                f.get("data_processing") or f.get("data_calculation_and_statistics") or ""
            ),
            software=(f.get("software") or f.get("computational_tool") or ""),
            acceptance_criteria=f.get("acceptance_criteria"),
            evaluation_criteria=f.get("evaluation_criteria"),
            units=f.get("units"),
        )

    # Generic LabProcess (no domain discriminator). Its Sample results derive from
    # its Sample inputs where the drafter left the lineage empty, as a culture's do.
    for out in result:
        if _is_sample_node(out) and not _child_ids(out, "derivesFrom"):
            for src in filter(_is_sample_node, obj or samples):
                _append_unique(out, "derivesFrom", src)
    return LabProcess(
        crate,
        identifier=pid,
        name=name,
        labprotocol=protocol,
        object=(obj or samples or None) or None,
        result=(result or None) or None,
    )


# ---------------------------------------------------------------------------
# Ontology annotations (AOP / Key Event / organism / …) via schema:mentions
# ---------------------------------------------------------------------------


def _wire_reference(
    node: Any, prop: str, value: Any, idx: dict[str, Any], *, keep_literal: bool = False
) -> None:
    """Set ``node[prop]`` to a single entity reference when one can be resolved.

    The value may reference an in-crate entity (resolved via the index), an inline
    ``{"@id": …}`` object, or a bare resolvable IRI / ``#``-fragment — each emitted
    as an ``@id`` reference. A plain free-text value is kept verbatim only when
    ``keep_literal`` is True (e.g. a free-text affiliation is valid schema.org and
    dropping it would lose data); otherwise it is left unset rather than emitted as
    a string on a reference-only property. No-ops on None/empty.
    """
    if value in (None, ""):
        return
    ent = _resolve_one(idx, value)
    if ent is not None:
        node[prop] = ent
    elif isinstance(value, dict) and value.get("@id"):
        node[prop] = {"@id": value["@id"]}
    elif isinstance(value, str) and ("://" in value or value.startswith("#")):
        node[prop] = {"@id": value}
    elif keep_literal and isinstance(value, str):
        node[prop] = value


def _wire_job_title(crate: ROCrate, node: Any, value: Any, idx: dict[str, Any]) -> None:
    """Set a Person's ``jobTitle`` to a ``DefinedTerm`` reference, never a string.

    ORCID states a role as free text ("Postdoc") and the ISA person shape requires
    ``schema:jobTitle`` to be a DefinedTerm (a Violation otherwise, #837). A value
    that already names a term — one the drafter minted, or one read back from a
    crate — is wired as it is. A plain string becomes one term per distinct title,
    at ``#jobTitle_<slug>``, carrying the title as its ``name`` and nothing else:
    no code exists for a free-text role and inventing one would break D5. Every
    Person passes through here, so an ORCID role, a typed-in answer and a ReAct
    ``set_fields`` all come out the same way.
    """
    _wire_reference(node, "jobTitle", value, idx)
    if node.get("jobTitle") is not None or not isinstance(value, str) or not value.strip():
        return
    title = value.strip()
    node["jobTitle"] = crate.add(
        ContextEntity(
            crate, f"#jobTitle_{_slug(title)}", properties={"@type": "DefinedTerm", "name": title}
        )
    )


def _wire_mention(node: Any, prop: str, value: Any, idx: dict[str, Any]) -> None:
    """Append AOP/KeyEvent/organism annotations under an alias of schema:mentions.

    Each value may be a reference to an in-crate entity (resolved via the index),
    an inline ``{"@id": …}`` object, or a bare resolvable IRI (e.g. an AOP-Wiki id).
    """
    for item in value if isinstance(value, list) else [value]:
        if item is None:
            continue
        ent = _resolve_one(idx, item)
        if ent is not None:
            _append_unique(node, prop, ent)
        elif isinstance(item, dict) and item.get("@id"):
            node.append_to(prop, item)
        elif isinstance(item, str) and ("://" in item or item.startswith("#")):
            node.append_to(prop, {"@id": item})


def _node_for(idx: dict[str, Any], entity: Entity) -> Any:
    """Look up the graph node for ``entity`` by its type-qualified index key.

    ``_idx_add`` always registers the ``{type}:{entity_id}`` key but the bare
    ``entity_id`` key only when still free, so two entities of different types
    sharing an ``entity_id`` collide on the bare slot. Resolve via the typed key
    first (bare only as a defensive fallback) so annotations never land on the
    wrong node (Issue #93, same class as #57).
    """
    return idx.get(f"{entity.type}:{entity.entity_id}") or idx.get(entity.entity_id)


def _wire_mentions(state: CrateState, idx: dict[str, Any]) -> None:
    for st in state.list_entities("Study"):
        node = _node_for(idx, st)
        if node is None:
            continue
        for field, prop in _STUDY_MENTION_FIELDS.items():
            if field in st.fields:
                _wire_mention(node, prop, st.fields[field], idx)

    for asy in state.list_entities("Assay"):
        node = _node_for(idx, asy)
        if node is None:
            continue
        for field, prop in _ASSAY_MENTION_FIELDS.items():
            if field in asy.fields:
                _wire_mention(node, prop, asy.fields[field], idx)


# ---------------------------------------------------------------------------
# Reference-wiring for root funder/about + assay aliases (#180 Lane C)
#
# References the build previously dropped, resolved deterministically so they
# round-trip exactly as the gold crate emits them. NEVER fabricates an id (D5):
# every reference is resolved from a field already present in state, and an
# unresolvable, non-IRI value is left off rather than guessed.
# ---------------------------------------------------------------------------

# Assay reference aliases that expand to schema:hasPart (profiles/context.py).
# Resolved File/dataset refs are emitted under their PageTab key AND attached to
# the assay's structural hasPart (un-parented from the root) so containment is
# preserved and a loose data File is never dumped on the root.
_ASSAY_HASPART_ALIASES = ("dataFiles", "resources")


def _wire_references(node: Any, prop: str, value: Any, idx: dict[str, Any]) -> None:
    """Append resolved entity reference(s) under ``node[prop]`` (an array prop).

    Mirrors :func:`_wire_mention`: each item may reference an in-crate entity
    (resolved via the index), an inline ``{"@id": …}`` object, or a bare
    resolvable IRI / ``#``-fragment — each emitted as an ``@id`` reference,
    de-duped by id. A plain free-text value is dropped (never emitted as a string
    on a reference-only property). No-ops on None/empty.
    """
    if value in (None, ""):
        return
    for item in value if isinstance(value, list) else [value]:
        if item in (None, ""):
            continue
        ent = _resolve_one(idx, item)
        if ent is not None:
            _append_unique(node, prop, ent)
        elif isinstance(item, dict) and item.get("@id"):
            _append_unique_ref(node, prop, item["@id"])
        elif isinstance(item, str) and ("://" in item or item.startswith("#")):
            _append_unique_ref(node, prop, item)


def _append_unique_ref(node: Any, prop: str, ref_id: str) -> None:
    """append_to(node, prop, {"@id": ref_id}) but skip if ``ref_id`` already present."""
    if ref_id not in _child_ids(node, prop):
        node.append_to(prop, {"@id": ref_id})


def organizations_named(state: CrateState, name: str) -> list[Entity]:
    """The Organizations whose name, or one of whose other names, is *name*.

    Case aside, because a name is all a funding declaration gives. One that holds
    a ROR ID comes first: where the crate holds an organisation twice, once by
    name alone and once under its ROR ID, the identified one is the one meant.
    """
    wanted = name.strip().casefold()
    found = []
    for org in state.list_entities("Organization"):
        aliases = org.fields.get("alternateName") or []
        names = [org.fields.get("name"), *([aliases] if isinstance(aliases, str) else aliases)]
        if any(str(n or "").strip().casefold() == wanted for n in names):
            found.append(org)
    return sorted(found, key=lambda org: not org.fields.get("ror"))


def _declared_funder(state: CrateState, crate: ROCrate, idx: dict[str, Any], name: str) -> Any:
    """The Organization a declared funder names: the crate's own, when it describes one.

    Matched on the name (:func:`organizations_named`): the Organization's name or
    one of its ``alternateName`` values, which is where
    ``composites.resolve_declared_funders`` puts a declared name ROR registers for
    an Organization the crate holds under another. A funder nothing else describes
    is written as that name and nothing more, and the ISA-Tox shape for an
    Organization then reports that it has no ROR ID.
    """
    for org in organizations_named(state, name):
        if (node := _node_for(idx, org)) is not None:
            return node
    properties = {"@type": "Organization", "name": name}
    return crate.add(ContextEntity(crate, f"#funder_{_slug(name)}", properties=properties))


def _add_declared_funding(state: CrateState, crate: ROCrate, idx: dict[str, Any]) -> None:
    """Write the funding the deposit declares: its funder, and the grant it names.

    The funder is the root's ``funder``, an Organization, as RO-Crate asks. A grant
    number is no property of an organization, so it is a ``Grant`` the root's
    ``funding`` references, and the grant names its funder.

    A grant a lookup confirmed (``metadata.grants``, an EU grant CORDIS holds) is
    written as what the lookup found: at its DOI, else its CORDIS address, with its
    title, acronym and CORDIS page, and the organisation that awarded it as funder
    in place of the programme the deposit named.
    """
    root = crate.root_dataset
    for stated in state.metadata.funding:
        name = str(stated.get("funder") or "").strip()
        number = str(stated.get("identifier") or "").strip()
        found = state.metadata.grants.get(number) if number else None
        if found:
            funder = _organization_at(state, idx, found.get("funder_ror"))
        else:
            funder = _declared_funder(state, crate, idx, name) if name else None
        if funder is not None:
            _append_unique(root, "funder", funder)
        if not number:
            continue
        properties: dict[str, Any] = {
            "@type": "Grant",
            "name": f"{name} grant {number}" if name else f"Grant {number}",
            "identifier": number,
        }
        grant_id = f"#grant_{_slug(number)}"
        if found:
            if found.get("title"):
                properties["name"] = found["title"]
            if found.get("acronym"):
                properties["alternateName"] = found["acronym"]
            if found.get("url"):
                properties["url"] = found["url"]
            doi = _registry_iri("doi", _bare_doi(found.get("doi") or ""))
            grant_id = doi or found.get("url") or grant_id
        if funder is not None:
            properties["funder"] = {"@id": funder.id}
        grant = crate.add(ContextEntity(crate, grant_id, properties=properties))
        _append_unique(root, "funding", grant)


def _organization_at(state: CrateState, idx: dict[str, Any], ror: Any) -> Any:
    """The written node of the Organization the crate holds under the ROR ID *ror*."""
    wanted = str(ror or "").strip().rstrip("/").rsplit("/", 1)[-1].casefold()
    if not wanted:
        return None
    for org in state.list_entities("Organization"):
        held = str(org.fields.get("ror") or "").strip().rstrip("/").rsplit("/", 1)[-1]
        if held.casefold() == wanted and (node := _node_for(idx, org)) is not None:
            return node
    return None


# People/organisation references an ISA dataset can carry. Held here (not in
# _REF_FIELDS) because `affiliation` on a Person is wired separately with
# keep_literal=True — a free-text affiliation is valid schema.org and dropping it
# would lose data — while on a Dataset it is always meant to be an Organization.
_AGENT_REFERENCE_FIELDS: tuple[str, ...] = ("contributor", "affiliation", "publisher", "creator")


def _wire_dataset_aliases(state: CrateState, crate: ROCrate, idx: dict[str, Any]) -> None:
    """Resolve root funder/about + assay measurementMethod/dataFiles/resources.

    Runs after structural datasets and processes are added so every reference
    target (Organization, DataAnalysis LabProcess, DefinedTerm, File) is already
    in the index.

    * Root (the folded single Investigation) ``funder`` -> Organization ref(s)
      and ``about`` -> the LabProcess it reports on (mirrors the Assay
      ``about``->LabProcess wiring, for the Investigation/root).
    * Assay ``measurementMethod`` / ``measurementTechnique`` -> a single DefinedTerm
      reference each.
    * Assay ``dataFiles`` / ``resources`` -> File references, also attached to the
      assay's ``hasPart`` while KEEPING the root's reference (#532) — both expand
      to schema:hasPart, and the root's copy is what keeps the file in the file
      tree, which is walked through directory Datasets, and an ISA node without
      a folder is none.
    """

    # Agent/organisation references on the ISA datasets. These were emitted
    # straight out of `_scalar_props`, i.e. as the raw STATE id — which happens
    # to be right for a Person (keyed by their ORCID, so state id == crate id)
    # and wrong for an Organization (state `org_utrecht_university`, crate
    # `https://ror.org/04pp8hn57`). The reference then pointed at nothing: an
    # undescribed node with no type and no name, tripping three checks each.
    # Resolving them through the index is what `funder` already does.
    for kind in ("Investigation", "Study", "Assay"):
        for entity in state.list_entities(kind):
            node = _node_for(idx, entity)
            if node is None:
                continue
            for field in _AGENT_REFERENCE_FIELDS:
                _wire_references(node, field, entity.fields.get(field), idx)

    for inv in state.list_entities("Investigation"):
        node = _node_for(idx, inv)
        if node is None:
            continue
        _wire_references(node, "funder", inv.fields.get("funder"), idx)
        _wire_references(node, "about", inv.fields.get("about"), idx)

    for asy in state.list_entities("Assay"):
        node = _node_for(idx, asy)
        if node is None:
            continue
        method = _first_of(asy.fields, _MEASUREMENT_METHOD_ALIASES)
        _wire_reference(node, "measurementMethod", method, idx, keep_literal=_is_prose(method))
        # ISA types measurementTechnique as text or a described DefinedTerm (a
        # Violation otherwise), so it references only a term the crate describes;
        # an IRI no term describes stays the string it was, and a single token
        # that resolves to nothing is a broken id, not data.
        technique = _first_of(asy.fields, _MEASUREMENT_TECHNIQUE_ALIASES)
        term = _resolve_one(idx, technique) if technique not in (None, "") else None
        if term is not None:
            node["measurementTechnique"] = term
        elif isinstance(technique, str) and ("://" in technique or _is_prose(technique)):
            node["measurementTechnique"] = technique
        for alias in _ASSAY_HASPART_ALIASES:
            for child in _resolve_many(idx, asy.fields.get(alias)):
                if child is node:
                    continue
                # Emit under the PageTab alias key …
                _append_unique(node, alias, child)
                # … and nest under the assay's hasPart, keeping the root's
                # reference alongside it (#532). Both alias and hasPart expand to
                # schema:hasPart, so the RDF containment is a single edge; the
                # root's copy is what keeps the file inside the crate's file tree.
                _append_unique(node, "hasPart", child)
