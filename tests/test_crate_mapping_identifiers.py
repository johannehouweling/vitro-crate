"""Looked-up identifiers round-trip into the crate as PropertyValue nodes (#180).

The deterministic build path (`populate_crate`) turns identifier-bearing fields
on Person / MolecularEntity into `schema:PropertyValue` identifier nodes whose
shapes match the gold crate
(`crates_out/S-VHPS21_rocrate/ro-crate-metadata.json`):

* Person.orcid -> a single ORCID PropertyValue ref, propertyID an `@id` IRI node.
* MolecularEntity cas + pubchem_cid -> `[CAS, PubChem CID]` PropertyValue refs.
* Person.affiliation -> an `{@id}` reference to its Organization (ROR), not a literal.
* ScholarlyArticle.author -> an array of Person references.

Entity ids mirror rocrate-wizard's `param_id` scheme
(`#param_<slug(name)>_<sha1("name|value")[:10]>`) so the output matches the gold
crate byte-for-byte at the id level. All assertions read the assembled JSON-LD
graph; no network and no SHACL (no `build_and_validate`) so the module is fast.
"""

from __future__ import annotations

import re

from rocrate.rocrate import ROCrate

from builder.state import CrateState, Entity, EntityProvenance
from profiles.ontology_iris import iri
from builder.tools._crate_mapping import _mint_id, populate_crate
from profiles.context import ISA_TOX_CONTEXT

# RO-Crate 1.2 absolute-URI regex (rocrate_validator should/4_data_entity_metadata.py):
# a cited Data Entity's @id MUST match this, so a "#"-fragment fails.
_ABSOLUTE_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _graph(state: CrateState) -> list[dict]:
    crate = ROCrate()
    crate.metadata.extra_contexts = ISA_TOX_CONTEXT
    populate_crate(state, crate, None, materialize_payload=False, include_all_scanned=False)
    return crate.metadata.generate()["@graph"]


def _by_id(graph: list[dict], node_id: str) -> dict | None:
    return next((n for n in graph if n.get("@id") == node_id), None)


def _node_of_type(graph: list[dict], type_name: str) -> dict | None:
    for n in graph:
        t = n.get("@type")
        if t == type_name or (isinstance(t, list) and type_name in t):
            return n
    return None


def _ref_ids(value: object) -> list[str]:
    """The list of @id strings referenced by an identifier/author property value."""
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for it in items:
        if isinstance(it, dict):
            ref = it.get("@id")
            if isinstance(ref, str):
                out.append(ref)
    return out


def _person_state() -> CrateState:
    state = CrateState()
    state.metadata.title = "Person crate"
    person = Entity(
        entity_id="person_wagenaars",
        type="Person",
        fields={"name": "F.M.A. Wagenaars", "orcid": "0000-0003-4766-7358"},
        _provenance=EntityProvenance(created_by="llm"),
    )
    state.add_entity(person)
    return state


class TestPersonOrcidIdentifier:
    def test_person_carries_orcid_property_value_ref(self):
        graph = _graph(_person_state())
        person = _by_id(graph, "https://orcid.org/0000-0003-4766-7358")
        assert person is not None, "Person @id must be its ORCID URL"
        ids = _ref_ids(person.get("identifier"))
        assert ids == ["#param_ORCID_241def7f8f"], (
            f"Person.identifier must reference the ORCID PropertyValue, got {ids}"
        )

    def test_orcid_property_value_node_matches_gold(self):
        graph = _graph(_person_state())
        pv = _by_id(graph, "#param_ORCID_241def7f8f")
        assert pv is not None, "ORCID PropertyValue node must be in the graph"
        assert pv.get("@type") == "PropertyValue"
        assert pv.get("name") == "ORCID"
        assert pv.get("value") == "0000-0003-4766-7358"
        # propertyID MUST be an @id IRI node, not a string literal.
        assert pv.get("propertyID") == {"@id": "https://orcid.org"}

    def test_person_without_orcid_has_no_identifier(self):
        state = CrateState()
        state.add_entity(
            Entity(
                entity_id="p_noid",
                type="Person",
                fields={"name": "Jane Doe"},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        graph = _graph(state)
        person = _node_of_type(graph, "Person")
        assert person is not None
        assert "identifier" not in person, "No fabricated identifier without an ORCID (D5)"


def _molecular_state() -> CrateState:
    state = CrateState()
    state.metadata.title = "Compound crate"
    chem = Entity(
        entity_id="chem_silychristin",
        type="MolecularEntity",
        fields={
            "name": "Silychristin A",
            "cas": "33889-69-9",
            "pubchem_cid": "441764",
        },
        _provenance=EntityProvenance(created_by="llm"),
    )
    state.add_entity(chem)
    return state


class TestMolecularEntityIdentifiers:
    def test_entity_id_is_pubchem_compound_url(self):
        graph = _graph(_molecular_state())
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/441764")
        assert chem is not None, "MolecularEntity @id must be the PubChem compound URL"

    def test_identifier_array_order_cas_then_cid(self):
        graph = _graph(_molecular_state())
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/441764")
        assert chem is not None
        ids = _ref_ids(chem.get("identifier"))
        assert ids == [
            "#param_CAS_27336af8c7",
            "#param_PubChem_CID_bc4c668bae",
        ], f"identifier must be [CAS, PubChem CID] refs, got {ids}"

    def test_cas_property_value_has_no_property_id(self):
        graph = _graph(_molecular_state())
        cas = _by_id(graph, "#param_CAS_27336af8c7")
        assert cas is not None
        assert cas.get("@type") == "PropertyValue"
        assert cas.get("name") == "CAS"
        assert cas.get("value") == "33889-69-9"
        assert "propertyID" not in cas, "CAS PropertyValue carries no propertyID (gold)"

    def test_pubchem_cid_property_value_has_property_id_node(self):
        graph = _graph(_molecular_state())
        cid = _by_id(graph, "#param_PubChem_CID_bc4c668bae")
        assert cid is not None
        assert cid.get("@type") == "PropertyValue"
        assert cid.get("name") == "PubChem CID"
        assert cid.get("value") == "441764"
        assert cid.get("propertyID") == {
            "@id": "https://pubchem.ncbi.nlm.nih.gov/compound"
        }

    def test_no_raw_cas_literal_on_node(self):
        graph = _graph(_molecular_state())
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/441764")
        assert chem is not None
        # cas/casrn must not leak onto the node as a bare literal; it lives in the PV.
        assert "cas" not in chem and "casrn" not in chem


def _molecular_state_with_dtxsid() -> CrateState:
    state = CrateState()
    state.metadata.title = "Compound crate"
    chem = Entity(
        entity_id="chem_bpa",
        type="MolecularEntity",
        fields={
            "name": "Bisphenol A",
            "cas": "80-05-7",
            "pubchem_cid": "6623",
            "dtxsid": "DTXSID7020182",
        },
        _provenance=EntityProvenance(created_by="llm"),
    )
    state.add_entity(chem)
    return state


class TestMolecularEntityDtxsid:
    """A MolecularEntity carrying `dtxsid` emits a DTXSID identifier PV (#179).

    DTXSID (the EPA CompTox/DSSTox substance id) is a first-class ISA-Tox chemical
    identifier. It rounds-trips through the same ``_identifier_pv`` path as CAS /
    PubChem CID — appended AFTER them so the existing order/ids are stable — with
    its ``propertyID`` an ``@id`` node pointing at the CompTox Dashboard.
    """

    def _dtxsid_pv(self, graph: list[dict]) -> dict | None:
        return next(
            (
                n
                for n in graph
                if n.get("@type") == "PropertyValue" and n.get("name") == "DTXSID"
            ),
            None,
        )

    def test_dtxsid_property_value_emitted(self):
        graph = _graph(_molecular_state_with_dtxsid())
        pv = self._dtxsid_pv(graph)
        assert pv is not None, "a DTXSID PropertyValue node must be in the graph"
        assert pv.get("value") == "DTXSID7020182"
        assert pv.get("propertyID") == {
            "@id": "https://comptox.epa.gov/dashboard/chemical/details"
        }

    def test_identifier_order_cas_cid_then_dtxsid(self):
        graph = _graph(_molecular_state_with_dtxsid())
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/6623")
        assert chem is not None
        ids = _ref_ids(chem.get("identifier"))
        pv = self._dtxsid_pv(graph)
        assert pv is not None
        # CAS + PubChem CID + DTXSID, DTXSID appended last.
        assert len(ids) == 3
        assert ids[-1] == pv.get("@id")

    def test_no_raw_dtxsid_literal_on_node(self):
        graph = _graph(_molecular_state_with_dtxsid())
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/6623")
        assert chem is not None
        # dtxsid must live in the PropertyValue, not as a bare literal on the node.
        assert "dtxsid" not in chem


class TestPersonAffiliation:
    def test_affiliation_resolves_to_org_reference(self):
        state = CrateState()
        state.metadata.title = "Affiliation crate"
        state.add_entity(
            Entity(
                entity_id="org_vu",
                type="Organization",
                fields={"name": "VU Amsterdam", "ror": "008xxew50"},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        state.add_entity(
            Entity(
                entity_id="person_hamers",
                type="Person",
                fields={
                    "name": "Timo Hamers",
                    "orcid": "0000-0002-5733-3290",
                    "affiliation": "org_vu",
                },
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        graph = _graph(state)
        person = _by_id(graph, "https://orcid.org/0000-0002-5733-3290")
        assert person is not None
        assert person.get("affiliation") == {"@id": "https://ror.org/008xxew50"}, (
            "affiliation must be an {@id} reference to the Organization node"
        )

    def test_freetext_affiliation_kept_as_literal(self):
        """A free-text affiliation (no resolvable org / IRI) is valid schema.org and kept."""
        state = CrateState()
        state.metadata.title = "Affiliation crate"
        state.add_entity(
            Entity(
                entity_id="p_lit",
                type="Person",
                fields={"name": "Jane Doe", "affiliation": "Some University"},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        graph = _graph(state)
        person = _node_of_type(graph, "Person")
        assert person is not None
        assert person.get("affiliation") == "Some University"

    def test_every_affiliation_is_referenced(self):
        """An author with two affiliations references both Organizations, not only the first."""
        state = CrateState()
        state.metadata.title = "Affiliation crate"
        for org_id, name, ror in (
            ("org_rivm", "RIVM", "01cesdt21"),
            ("org_uu", "Utrecht University", "04pp8hn57"),
        ):
            state.add_entity(
                Entity(
                    entity_id=org_id,
                    type="Organization",
                    fields={"name": name, "ror": ror},
                    _provenance=EntityProvenance(created_by="llm"),
                )
            )
        state.add_entity(
            Entity(
                entity_id="person_piersma",
                type="Person",
                fields={"name": "Aldert H Piersma", "affiliation": ["org_rivm", "org_uu"]},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        graph = _graph(state)
        person = _node_of_type(graph, "Person")
        assert person is not None
        assert person.get("affiliation") == [
            {"@id": "https://ror.org/01cesdt21"},
            {"@id": "https://ror.org/04pp8hn57"},
        ]


class TestPublicationAuthors:
    def test_scholarly_article_author_references_persons(self):
        state = CrateState()
        state.metadata.title = "Publication crate"
        state.add_entity(
            Entity(
                entity_id="person_a",
                type="Person",
                fields={"name": "Martin Scholze", "orcid": "0000-0002-9569-7562"},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        state.add_entity(
            Entity(
                entity_id="pub_mct8",
                type="Publication",
                fields={
                    "name": "MCT8 screening",
                    "doi": "10.1016/j.tiv.2023.105770",
                    "author": ["person_a"],
                },
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        graph = _graph(state)
        article = _by_id(graph, "https://doi.org/10.1016/j.tiv.2023.105770")
        assert article is not None
        assert article.get("@type") == "ScholarlyArticle"
        ids = _ref_ids(article.get("author"))
        assert ids == ["https://orcid.org/0000-0002-9569-7562"], (
            f"author must be an array of Person references, got {ids}"
        )


class TestPublicationRealPipelineDoiId:
    """The Publication @id must be the DOI URL on the REAL drafting path (#179).

    The real drafting path (``draft_publication`` via ``_ensure_publication`` /
    Crossref) never sets a ``doi`` FIELD — it stores the DOI on ``identifier`` in
    the FULL URL form Crossref returns (``https://doi.org/10....``). Because that
    value does not start with the literal ``"10."``, the old ``_mint_id``
    Publication branch fell through to a ``#Publication_...`` local fragment, so
    the auto-wired root ``citation`` referenced a fragment @id and the base
    validator check ``ro-crate-1.2_19.1`` failed ("Citation for Data Entity './'
    must be an absolute URI"). The @id must be the absolute DOI URL instead.
    """

    def _state_with_url_identifier(self) -> CrateState:
        state = CrateState()
        state.metadata.title = "Publication crate"
        # Mirror the real drafting path: ONLY identifier (full URL form), NO doi field.
        state.add_entity(
            Entity(
                entity_id="pub_real",
                type="Publication",
                fields={
                    "name": "A real publication",
                    "identifier": "https://doi.org/10.1016/j.tiv.2023.105770",
                },
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        return state

    def test_url_form_identifier_mints_doi_url_id(self):
        pub = self._state_with_url_identifier().list_entities("Publication")[0]
        assert (
            _mint_id(pub) == "https://doi.org/10.1016/j.tiv.2023.105770"
        ), "DOI in URL form on `identifier` must mint the absolute DOI URL @id"

    def test_minted_id_is_absolute_uri(self):
        pub = self._state_with_url_identifier().list_entities("Publication")[0]
        minted = _mint_id(pub)
        assert _ABSOLUTE_URI.match(minted), (
            f"@id {minted!r} must be an absolute URI (base check ro-crate-1.2_19.1)"
        )

    def test_node_and_root_citation_use_doi_url(self):
        graph = _graph(self._state_with_url_identifier())
        article = _by_id(graph, "https://doi.org/10.1016/j.tiv.2023.105770")
        assert article is not None, "Publication node @id must be the DOI URL"
        assert article.get("@type") == "ScholarlyArticle"
        root = _by_id(graph, "./")
        assert root is not None
        citation_ids = _ref_ids(root.get("citation"))
        assert "https://doi.org/10.1016/j.tiv.2023.105770" in citation_ids, (
            "root citation must reference the absolute DOI URL @id, "
            f"got {citation_ids}"
        )

    def test_bare_doi_prefixed_identifier_mints_doi_url(self):
        """A ``doi:`` CURIE-prefixed identifier (no doi field) also mints the URL."""
        state = CrateState()
        state.add_entity(
            Entity(
                entity_id="pub_curie",
                type="Publication",
                fields={"name": "p", "identifier": "doi:10.1234/abc"},
                _provenance=EntityProvenance(created_by="llm"),
            )
        )
        pub = state.list_entities("Publication")[0]
        assert _mint_id(pub) == "https://doi.org/10.1234/abc"


class TestChebiOnlyMolecularEntityId:
    """A ChEBI-fallback MolecularEntity gets the resolvable ChEBI PURL @id (#179).

    ``lookup_compound``'s ChEBI fallback returns a ``chebiId`` CURIE (the OLS
    ``short_form``, e.g. ``CHEBI_1378``) and a ``sameAs`` ``{"@id": <PURL>}`` but
    NO ``pubchem_cid``. The old ``_mint_id`` only promoted ``pubchem_cid`` to a
    clean external @id, so a ChEBI-only compound fell through to a
    ``#MolecularEntity_<eid>`` fragment even though it carries a resolvable PURL.
    Prefer the external resolvable @id when present (D5: only ids the lookup
    produced — never fabricated).
    """

    def _chebi_state(self, *, with_sameas: bool = True, with_chebi_id: bool = True) -> CrateState:
        state = CrateState()
        state.metadata.title = "ChEBI compound crate"
        fields: dict = {"name": "some flavonolignan", "iupac_name": "x"}
        if with_chebi_id:
            fields["chebiId"] = "CHEBI_1378"
        if with_sameas:
            fields["sameAs"] = {"@id": "http://purl.obolibrary.org/obo/CHEBI_1378"}
        chem = Entity(
            entity_id="chem_chebi",
            type="MolecularEntity",
            fields=fields,
            _provenance=EntityProvenance(created_by="llm"),
        )
        state.add_entity(chem)
        return state

    def test_mint_id_prefers_chebi_purl(self):
        chem = self._chebi_state().list_entities("MolecularEntity")[0]
        assert (
            _mint_id(chem) == "http://purl.obolibrary.org/obo/CHEBI_1378"
        ), "ChEBI-only MolecularEntity @id must be the resolvable ChEBI PURL"

    def test_mint_id_not_a_fragment(self):
        chem = self._chebi_state().list_entities("MolecularEntity")[0]
        assert not _mint_id(chem).startswith("#"), "must not fall through to a #fragment"

    def test_node_built_under_chebi_purl(self):
        graph = _graph(self._chebi_state())
        chem = _by_id(graph, "http://purl.obolibrary.org/obo/CHEBI_1378")
        assert chem is not None, "MolecularEntity node @id must be the ChEBI PURL"
        assert chem.get("@type") == "MolecularEntity"

    def test_chebi_id_curie_alone_resolves_purl(self):
        """With only the `chebiId` CURIE (no sameAs) the PURL is still derived."""
        chem = self._chebi_state(with_sameas=False).list_entities("MolecularEntity")[0]
        assert _mint_id(chem) == "http://purl.obolibrary.org/obo/CHEBI_1378"

    def test_colon_form_chebi_id_resolves_purl(self):
        """A `CHEBI:1378` CURIE (colon form) also derives the underscore PURL."""
        state = CrateState()
        chem = Entity(
            entity_id="chem_colon",
            type="MolecularEntity",
            fields={"name": "c", "chebiId": "CHEBI:1378"},
            _provenance=EntityProvenance(created_by="llm"),
        )
        state.add_entity(chem)
        assert _mint_id(chem) == "http://purl.obolibrary.org/obo/CHEBI_1378"

    def test_pubchem_cid_still_wins_over_chebi(self):
        """A compound carrying both still prefers the PubChem compound URL."""
        state = CrateState()
        chem = Entity(
            entity_id="chem_both",
            type="MolecularEntity",
            fields={
                "name": "c",
                "pubchem_cid": "441764",
                "sameAs": {"@id": "http://purl.obolibrary.org/obo/CHEBI_1378"},
            },
            _provenance=EntityProvenance(created_by="llm"),
        )
        state.add_entity(chem)
        assert _mint_id(chem) == "https://pubchem.ncbi.nlm.nih.gov/compound/441764"

    def test_no_chebi_no_pubchem_falls_back_to_fragment(self):
        """D5: no resolvable id present -> the local fragment, never fabricated."""
        state = CrateState()
        chem = Entity(
            entity_id="chem_plain",
            type="MolecularEntity",
            fields={"name": "mystery compound"},
            _provenance=EntityProvenance(created_by="llm"),
        )
        state.add_entity(chem)
        assert _mint_id(chem) == "#MolecularEntity_chem_plain"


class TestCellLineSampleCellosaurusId:
    """A resolved CellLineSample gets the resolvable Cellosaurus IRI @id (#372).

    The Cellosaurus accession IS the cell line's identifier and it dereferences.
    Minting ``#CellLineSample_cell_cho_k1`` next to a field holding CVCL_0214
    published a private handle for something the world already has a public name
    for: the crate would not merge with anyone else's and a reader could not
    follow it. Person/ORCID, Organization/ROR, MolecularEntity/PubChem and
    Publication/DOI already work this way — the cell line was the gap, and the
    branch shipped in ``_mint_id`` untested until ``resolve_cell_line`` gave the
    build a way to produce an accession at all.
    """

    def _cell_state(self, **fields) -> CrateState:
        state = CrateState()
        state.metadata.title = "Cell line crate"
        cell = Entity(
            entity_id="cell_frtl_5",
            type="CellLineSample",
            fields={"name": "FRTL-5", **fields},
            _provenance=EntityProvenance(created_by="lookup"),
        )
        state.add_entity(cell)
        return state

    def _cell(self, **fields) -> Entity:
        return self._cell_state(**fields).list_entities("CellLineSample")[0]

    def test_mint_id_is_the_cellosaurus_iri(self):
        assert _mint_id(self._cell(accession="CVCL_0265")) == (
            "https://www.cellosaurus.org/CVCL_0265"
        )

    def test_mint_id_not_a_fragment(self):
        assert not _mint_id(self._cell(accession="CVCL_0265")).startswith("#")

    def test_minted_id_is_absolute_uri(self):
        assert _ABSOLUTE_URI.match(_mint_id(self._cell(accession="CVCL_0265")))

    def test_node_built_under_the_cellosaurus_iri(self):
        graph = _graph(self._cell_state(accession="CVCL_0265"))
        cell = _by_id(graph, "https://www.cellosaurus.org/CVCL_0265")
        assert cell is not None, "CellLineSample node @id must be the Cellosaurus IRI"
        assert cell.get("sampleType") == {"@id": iri("NCIT:C16403")}

    def test_accession_is_promoted_to_schema_identifier(self):
        """The profile model derives ``identifier`` from ``accession``.

        This is why ``resolve_cell_line`` persists the accession ONLY: a state
        ``identifier`` field would arrive through ``_scalar_props`` and override
        the model's own value (``default_properties | properties``), putting the
        node's identifier under a second field that ``verify_identifier`` can pop
        independently of the one the @id is minted from.
        """
        graph = _graph(self._cell_state(accession="CVCL_0265"))
        cell = _by_id(graph, "https://www.cellosaurus.org/CVCL_0265")
        assert cell is not None
        assert cell.get("identifier") == "CVCL_0265"
        assert cell.get("name") == "FRTL-5"

    def test_rrid_prefixed_accession_resolves_the_same_iri(self):
        """An ``RRID:CVCL_…`` / ``CVCL:…`` spelling is normalised, not fragmented."""
        assert _mint_id(self._cell(rrid="RRID:CVCL_0265")) == (
            "https://www.cellosaurus.org/CVCL_0265"
        )

    def test_a_full_url_accession_is_used_verbatim(self):
        assert _mint_id(self._cell(accession="https://www.cellosaurus.org/CVCL_0265")) == (
            "https://www.cellosaurus.org/CVCL_0265"
        )

    def test_no_accession_falls_back_to_the_fragment(self):
        """D5 + the miss contract: a name-only cell line still builds, locally keyed.

        ``resolve_cell_line`` deliberately mints a Sample when Cellosaurus has
        nothing, so this fallback is the common case, not an edge case.
        """
        assert _mint_id(self._cell()) == "#CellLineSample_cell_frtl_5"


class TestCellLineCharacteristicTerms:
    """Each characteristic the builder stamps is the term the spec names for it.

    A wrong IRI that still resolves passes every existence check: BAO:0002648
    is a real term — "one cell type" — and stood in for the growth conditions
    in both the spec and the builder until #856.
    """

    def test_growth_conditions_are_efo_growth_condition(self):
        from builder.tools._crate_mapping import _CELL_LINE_CHARACTERISTICS

        growth = next(c for c in _CELL_LINE_CHARACTERISTICS if c.name == "growth")
        assert growth.property_id == "http://www.ebi.ac.uk/efo/EFO_0000523"

    def test_every_characteristic_matches_its_spec_row(self):
        import re
        from pathlib import Path

        from builder.tools._crate_mapping import _CELL_LINE_CHARACTERISTICS

        spec = (Path(__file__).parents[1] / "profiles" / "docs" / "isa_tox.md").read_text()
        rows = dict(re.findall(r"^\|([^|]+)\|[^|]*\|`([^`]+)`\|", spec, re.M))
        for c in _CELL_LINE_CHARACTERISTICS:
            assert rows.get(c.name) == c.property_id, (c.name, rows.get(c.name), c.property_id)


class TestMolecularEntityCompoundWikiId:
    """A MolecularEntity carrying `compoundwiki_id` emits a Compound Wiki identifier."""

    def _state(self) -> CrateState:
        state = _molecular_state_with_dtxsid()
        chem = state.get_entity("chem_bpa")
        assert chem is not None
        chem.fields["compoundwiki_id"] = "Q2026"
        return state

    def test_it_is_the_last_identifier(self):
        graph = _graph(self._state())
        pv = next(n for n in graph if n.get("name") == "Compound Wiki")
        assert pv["@type"] == "PropertyValue"
        assert pv["value"] == "Q2026"
        assert pv["propertyID"] == {"@id": "https://compoundcloud.wikibase.cloud/entity"}
        chem = _by_id(graph, "https://pubchem.ncbi.nlm.nih.gov/compound/6623")
        assert chem is not None
        ids = _ref_ids(chem.get("identifier"))
        assert len(ids) == 4
        assert ids[-1] == pv["@id"]

    def test_no_raw_literal_on_the_node(self):
        chem = _by_id(_graph(self._state()), "https://pubchem.ncbi.nlm.nih.gov/compound/6623")
        assert chem is not None
        assert "compoundwiki_id" not in chem
