"""A BioStudies PageTab record is written from a built crate.

The deposit route is crate → PageTab → BioStudies: the record a curator used to
type by hand is generated from what the crate states. Expected values come from
the VHP4Safety PageTab template and from the hand-written S-VHPS21 record
(``VHP4Safety/biostudies-records``: ``template/TEMPLATE.pagetab.json``,
``bs_records/S-VHPS21.json``), never from the writer's own output.

Two crates are read. One is built here, through the real assembly, from the
golden S-VHPS21 state, so a change in what the builder emits reaches these
tests. The other is the metadata of a crate built from the real S-VHPS21
deposit, which carries the breadth the golden state does not.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder.tools.builder import build_crate
from builder.writers.pagetab import VHP4SAFETY, pagetab_from_crate
from main import main
from tests.fixtures.vhps_golden_crates import VHPS_STUDIES, vhps_fixture_state

# One on-disk build with its SHACL passes; same headroom as test_export_smoke.
pytestmark = pytest.mark.timeout(180)

RECORDED = (
    Path(__file__).parent / "fixtures" / "crates" / "svhps21_real_input.ro-crate-metadata.json"
)
SPEC = VHPS_STUDIES["S-VHPS21"]


def _attributes(block: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [a for a in block["attributes"] if a["name"] == name]


def _value(block: dict[str, Any], name: str) -> str:
    found = _attributes(block, name)
    assert len(found) == 1, f"{name}: expected one attribute, found {len(found)}"
    return found[0]["value"]


def _qualifier(attribute: dict[str, Any], name: str) -> str:
    return next(q["value"] for q in attribute["valqual"] if q["name"] == name)


def _subsections(record: dict[str, Any], type_: str) -> list[dict[str, Any]]:
    return [s for s in record["section"]["subsections"] if s["type"] == type_]


def _named(blocks: list[dict[str, Any]], attribute: str, value: str) -> dict[str, Any]:
    found = [b for b in blocks if _attributes(b, attribute) and _value(b, attribute) == value]
    assert len(found) == 1, f"{attribute}={value}: found {len(found)}"
    return found[0]


def _every_attribute(block: dict[str, Any]) -> list[dict[str, Any]]:
    found = list(block.get("attributes", []))
    for link in block.get("links", []):
        found += link.get("attributes", [])
    for sub in block.get("subsections", []):
        found += _every_attribute(sub)
    return found


@pytest.fixture(scope="module")
def built_record(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The record of a crate assembled here from the golden S-VHPS21 state."""
    state = vhps_fixture_state("S-VHPS21")
    out = tmp_path_factory.mktemp("pagetab") / "crate"
    state.metadata.output_path = str(out)
    result = build_crate(state)
    assert result["success"], result["error"]
    metadata = json.loads((out / "ro-crate-metadata.json").read_text(encoding="utf-8"))
    return pagetab_from_crate(metadata)


@pytest.fixture(scope="module")
def recorded_record() -> dict[str, Any]:
    """The record of the crate built from the real S-VHPS21 deposit."""
    return pagetab_from_crate(json.loads(RECORDED.read_text(encoding="utf-8")))


class TestRecordOfACrateBuiltHere:
    """What the template fixes for every record, read from a freshly built crate."""

    def test_the_submission_carries_the_templates_five_attributes(self, built_record):
        assert built_record["accno"] == SPEC.accession
        assert built_record["type"] == "submission"
        # The golden crate states its accession but not its DOI, so the DOI is
        # left out rather than made up from the accession.
        assert [(a["name"], a["value"]) for a in built_record["attributes"]] == [
            ("Template", "VHP4Safety"),
            ("Title", SPEC.title),
            # The study's release date. The crate's own datePublished is the day
            # it was built, which is today.
            ("ReleaseDate", SPEC.release_date),
            ("AttachTo", "VHP4Safety"),
        ]

    def test_the_section_is_the_study(self, built_record):
        section = built_record["section"]
        assert section["type"] == "Study"
        assert _value(section, "Title") == SPEC.title
        assert _value(section, "ReleaseDate") == SPEC.release_date
        assert _value(section, "Description") == SPEC.description

    def test_the_author_has_a_name_and_a_bare_orcid(self, built_record):
        (author,) = _subsections(built_record, "author")
        assert _value(author, "Name") == SPEC.author_name
        assert _value(author, "ORCID") == SPEC.author_orcid

    def test_the_compound_and_the_cell_line_are_listed(self, built_record):
        (chemical,) = _subsections(built_record, "Chemical information")
        assert _value(chemical, "Chemical") == SPEC.compound
        (model,) = _subsections(built_record, "Biological model information")
        assert _value(model, "Cell line") == SPEC.cell_line

    def test_no_attribute_is_blank_or_a_draft_marker(self, built_record):
        attributes = built_record["attributes"] + _every_attribute(built_record["section"])
        assert attributes
        for attribute in attributes:
            assert attribute["value"], attribute
            assert "[DRAFT]" not in attribute["value"], attribute


class TestRecordOfTheRealDeposit:
    """The generated record states what the hand-written S-VHPS21 record states."""

    def test_the_licence_links_its_legal_text(self, recorded_record):
        (licence,) = _attributes(recorded_record["section"], "License")
        assert _qualifier(licence, "URL") == "https://creativecommons.org/licenses/by/4.0/legalcode"

    def test_the_pathway_and_its_key_event_link_aop_wiki(self, recorded_record):
        section = recorded_record["section"]
        (aop,) = _attributes(section, "AOP")
        assert aop["value"].startswith("Decreased thyroid hormone levels in the brain")
        assert _qualifier(aop, "URL") == "https://aopwiki.org/aops/610"
        (event,) = _attributes(section, "AOP event")
        assert event["value"] == "Inhibition, monocarboxylate transporter 8 (MCT8)"
        assert _qualifier(event, "URL") == "https://aopwiki.org/events/2258"

    def test_a_pathway_the_crate_links_but_does_not_describe_is_listed(self):
        # A crate may point at AOP-Wiki without describing the pathway or event.
        document = json.loads(RECORDED.read_text(encoding="utf-8"))
        linked_only = {"https://aopwiki.org/aops/610", "https://aopwiki.org/events/2258"}
        document["@graph"] = [e for e in document["@graph"] if e["@id"] not in linked_only]
        section = pagetab_from_crate(document)["section"]
        (aop,) = _attributes(section, "AOP")
        assert _qualifier(aop, "URL") == "https://aopwiki.org/aops/610"
        (event,) = _attributes(section, "AOP event")
        assert _qualifier(event, "URL") == "https://aopwiki.org/events/2258"

    def test_the_bioassay_is_what_the_assay_measures_not_how(self):
        # measurementMethod is what an assay measures, measurementTechnique how,
        # e.g. the detection instrument (isa_tox.md, Assay - Key Event).
        document = json.loads(RECORDED.read_text(encoding="utf-8"))
        bao = "http://www.bioassayontology.org/bao#BAO_0010196"
        for entity in document["@graph"]:
            if entity.get("additionalType") == "Assay":
                entity["measurementMethod"] = {"@id": bao}
                entity["measurementTechnique"] = "Spectramax M2 microplate reader"
        term = {"@id": bao, "@type": "DefinedTerm", "name": "uptake transporter inhibition assay"}
        document["@graph"].append(term)
        (bioassay,) = _attributes(pagetab_from_crate(document)["section"], "Bioassay")
        assert bioassay["value"] == "uptake transporter inhibition assay"
        assert _qualifier(bioassay, "URL") == bao
        assert _qualifier(bioassay, "Ontology") == "BAO"
        assert _qualifier(bioassay, "TermId") == "BAO_0010196"

    def test_the_bioassay_is_named(self, recorded_record):
        assert (
            _value(recorded_record["section"], "Bioassay") == "Uptake transporter inhibition assay"
        )

    def test_an_organ_and_an_organism_carry_their_ontology_term(self, recorded_record):
        section = recorded_record["section"]
        (organ,) = _attributes(section, "Organ")
        assert organ["value"] == "Kidney"
        assert _qualifier(organ, "Ontology") == "UBERON"
        assert _qualifier(organ, "TermId") == "UBERON_0002113"
        (organism,) = _attributes(section, "Organism")
        assert _qualifier(organism, "Ontology") == "NCBITaxon"
        assert _qualifier(organism, "TermId") == "NCBITaxon_9615"

    def test_the_case_study_page_is_linked(self, recorded_record):
        assert [link["url"] for link in recorded_record["section"]["links"]] == [
            "https://platform.vhp4safety.nl/casestudies/thyroid"
        ]

    def test_all_seven_authors_are_listed_the_corresponding_author_first(self, recorded_record):
        # JSON-LD keeps no order among a crate's authors; the creator leads.
        authors = _subsections(recorded_record, "author")
        assert len(authors) == 7
        first = authors[0]
        assert _value(first, "Name") == "Fabian Wagenaars"
        assert _value(first, "E-mail") == "F.M.A.Wagenaars@uu.nl"
        assert _value(first, "ORCID") == "0000-0003-4766-7358"
        assert _value(first, "Role") == "Corresponding author"

    def test_an_affiliation_refers_to_its_organisation(self, recorded_record):
        first = _subsections(recorded_record, "author")[0]
        (affiliation,) = _attributes(first, "affiliation")
        assert affiliation["reference"] is True
        organisation = next(
            o
            for o in _subsections(recorded_record, "organisation")
            if o["accno"] == affiliation["value"]
        )
        assert _value(organisation, "Name") == "Utrecht University"
        assert _value(organisation, "RORID") == "04pp8hn57"
        assert _value(organisation, "Country") == "The Netherlands"

    def test_an_author_without_an_affiliation_refers_to_none(self, recorded_record):
        renko = _named(_subsections(recorded_record, "author"), "Name", "Kostja Renko")
        assert _attributes(renko, "affiliation") == []

    def test_only_the_authors_organisations_are_listed(self, recorded_record):
        organisations = _subsections(recorded_record, "organisation")
        names = sorted(_value(o, "Name") for o in organisations)
        # The funder is an Agency under Funding, not an organisation of its own.
        assert names == [
            "Brunel University of London",
            "Charité – Universitätsmedizin Berlin",
            "Utrecht University",
            "Vrije Universiteit Amsterdam",
        ]
        assert len({o["accno"] for o in organisations}) == len(organisations)

    def test_the_grant_names_its_agency(self, recorded_record):
        (funding,) = _subsections(recorded_record, "Funding")
        assert _value(funding, "Agency") == "European Commission"
        assert _value(funding, "Grant_id") == "825161"

    def test_the_cell_line_is_the_only_biological_model(self, recorded_record):
        # The samples a step produces are not models of their own.
        (model,) = _subsections(recorded_record, "Biological model information")
        assert _value(model, "Cell line") == "MDCK1-MCT8"
        (rrid,) = _attributes(model, "RRID")
        assert rrid["value"] == "CVCL_0592"
        assert _qualifier(rrid, "URL") == "https://www.cellosaurus.org/CVCL_0592"

    def test_a_chemical_carries_its_identifiers(self, recorded_record):
        chemicals = _subsections(recorded_record, "Chemical information")
        assert len(chemicals) == 15
        silychristin = _named(chemicals, "Chemical", "Silychristin A")
        assert _value(silychristin, "CAS") == "33889-69-9"
        (cid,) = _attributes(silychristin, "CID")
        assert cid["value"] == "441764"
        assert _qualifier(cid, "URL") == "https://pubchem.ncbi.nlm.nih.gov/compound/441764"
        (cloud,) = _attributes(silychristin, "CompoundCloudID")
        assert cloud["value"] == "Q1881"
        assert _qualifier(cloud, "URL") == "https://compoundcloud.wikibase.cloud/entity/Q1881"
        assert _value(silychristin, "SMILES")

    def test_the_publication_is_cited_by_its_bare_doi(self, recorded_record):
        (publication,) = _subsections(recorded_record, "Publication")
        assert _value(publication, "DOI") == "10.1016/j.tiv.2023.105770"
        assert _value(publication, "Title").startswith("Screening for endocrine disrupting")
        assert _value(publication, "Year") == "2024"
        assert _value(publication, "Volume") == "96"
        assert _value(publication, "Issn") == "0887-2333"

    def test_what_the_crate_does_not_state_is_left_out(self, recorded_record):
        section = recorded_record["section"]
        # Platform tags come from the RO tracker, and the crate zip is listed by
        # `bsmeta attach`: neither is in the crate, so neither is made up.
        for name in ("Case study", "Regulatory Question", "Process Flow Step"):
            assert _attributes(section, name) == []
        assert "files" not in section


class TestTheTemplateIsTheConvention:
    """A record names only what the collection's template names."""

    def test_a_mapping_that_names_something_new_is_refused(self, tmp_path):
        mapping = tmp_path / "vhp4safety.yaml"
        text = VHP4SAFETY.read_text(encoding="utf-8")
        assert "- name: Grant_id\n" in text
        mapping.write_text(
            text.replace("- name: Grant_id\n", "- name: Grant ID\n"), encoding="utf-8"
        )
        (tmp_path / "vhp4safety.template.json").write_text(
            (VHP4SAFETY.parent / "vhp4safety.template.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Funding / Grant ID"):
            pagetab_from_crate(json.loads(RECORDED.read_text(encoding="utf-8")), mapping)


class TestCommandLine:
    def test_pagetab_writes_the_record_of_a_crate(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        assert main(["--pagetab", "--input", str(RECORDED)]) == 0
        written = tmp_path / "S-VHPS21.pagetab.json"
        text = written.read_text(encoding="utf-8")
        assert json.loads(text) == pagetab_from_crate(
            json.loads(RECORDED.read_text(encoding="utf-8"))
        )
        # The layout bsmeta.py writes every record in, so the two diff cleanly.
        assert '"name" : "Template"' in text
        assert str(written.name) in capsys.readouterr().err

    def test_pagetab_without_a_crate_fails(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert main(["--pagetab", "--input", str(tmp_path / "missing")]) == 1
