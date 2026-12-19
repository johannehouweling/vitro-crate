"""A person and an organisation take the ORCID and the ROR id the deposit states.

A BioStudies descriptor names each author and each organisation in a section of its
own, beside the funding:

    {"type": "author",
     "attributes": [{"name": "Name", "value": "Timo Hamers"},
                    {"name": "ORCID", "value": "0000-0002-5733-3290"}]}
    {"type": "organisation",
     "attributes": [{"name": "Name", "value": "VU - Vrije Universiteit Amsterdam"},
                    {"name": "RORID", "value": "https://ror.org/008xxew50"}]}

Nothing read them, so a drafted Person had an ORCID only when a name search found
exactly one, and an Organization a ROR only through an author's ORCID record: the crate
named people and organisations whose identifier the deposit itself states by a local
id made from their name. The reader keeps the name and the identifier and nothing
else, and it drafts nobody.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from builder.engine import AgentEngine, _people_text, _read_declared_people
from builder.state import CrateState, Entity
from builder.tools import drafters
from builder.tools.builder import assemble_crate
from builder.tools.drafters import draft_organization, draft_person
from builder.tools.file_readers import extract_deposit_funding, extract_deposit_people
from lookups._http import TransientLookupError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HAMERS = {"name": "Timo Hamers", "orcid": "0000-0002-5733-3290"}
VU = {"name": "VU - Vrije Universiteit Amsterdam", "ror": "https://ror.org/008xxew50"}
DIERICHS = {"name": "Nathalie Dierichs", "orcid": "0009-0000-5074-6239"}
RIVM = {
    "name": (
        "National Institute for Public Health and the Environment (RIVM), "
        "Centre for Health Protection, Bilthoven"
    ),
    "ror": "https://ror.org/01cesdt21",
}
ERASMUS_MC = {
    "name": "Erasmus MC University Medical Centre, Rotterdam",
    "ror": "https://ror.org/018906e22",
}


def _descriptor(*sections: dict[str, Any]) -> str:
    study = {"type": "Study", "subsections": list(sections)}
    return json.dumps({"accno": "S-TEST1", "type": "submission", "section": study})


def _section(kind: str, **stated: str | None) -> dict[str, Any]:
    return {"type": kind, "attributes": [{"name": k, "value": v} for k, v in stated.items()]}


def _author(**stated: str | None) -> dict[str, Any]:
    return _section("author", **stated)


def _organisation(**stated: str | None) -> dict[str, Any]:
    return _section("organisation", **stated)


class TestExtractDepositPeople:
    def test_reads_the_sections_the_descriptor_declares(self) -> None:
        text = _descriptor(
            _author(Name="Timo Hamers", ORCID="0000-0002-5733-3290"),
            _organisation(Name=VU["name"], RORID=VU["ror"]),
        )
        assert extract_deposit_people(text) == ([HAMERS], [VU])

    def test_keeps_an_author_s_e_mail_and_role_beside_the_identifier(self) -> None:
        """The ISA profile asks a Person for both, and the deposit states them. An
        affiliation is a reference into the record and a country is the ROR
        record's, so neither is kept."""
        author = _author(
            Name="Timo Hamers",
            **{"E-mail": "someone@example.org"},
            ORCID="0000-0002-5733-3290",
            Role="Corresponding author",
        )
        author["attributes"].append({"name": "affiliation", "value": "o2", "reference": True})
        organisation = _organisation(Name=VU["name"], RORID=VU["ror"], Country="Netherlands")
        found = extract_deposit_people(_descriptor(author, organisation))
        contact = {"email": "someone@example.org", "jobTitle": "Corresponding author"}
        assert found == ([{**HAMERS, **contact}], [VU])
        assert "Netherlands" not in json.dumps(found)

    def test_matches_the_names_case_insensitively(self) -> None:
        author = {
            "type": "Author",
            "attributes": [
                {"name": "name", "value": "Timo Hamers"},
                {"name": "orcid", "value": "0000-0002-5733-3290"},
            ],
        }
        organisation = {
            "type": "Organization",
            "attributes": [
                {"name": "NAME", "value": VU["name"]},
                {"name": "RorId", "value": VU["ror"]},
            ],
        }
        assert extract_deposit_people(_descriptor(author, organisation)) == ([HAMERS], [VU])

    def test_reads_the_field_convention_too(self) -> None:
        """DataCite states a creator's identifiers with their scheme beside them, and an
        affiliation's ROR id the same way."""
        record = {
            "creators": [
                {
                    "name": "Timo Hamers",
                    "nameIdentifiers": [
                        {
                            "nameIdentifier": "https://orcid.org/0000-0002-5733-3290",
                            "nameIdentifierScheme": "ORCID",
                        }
                    ],
                    "affiliation": [
                        {
                            "name": VU["name"],
                            "affiliationIdentifier": VU["ror"],
                            "affiliationIdentifierScheme": "ROR",
                        }
                    ],
                }
            ],
            "contributors": [
                {
                    "name": "European Commission",
                    "nameType": "Organizational",
                    "nameIdentifiers": [
                        {
                            "nameIdentifier": "https://ror.org/00k4n6c32",
                            "nameIdentifierScheme": "ROR",
                        }
                    ],
                }
            ],
        }
        assert extract_deposit_people(json.dumps(record)) == (
            [{"name": "Timo Hamers", "orcid": "https://orcid.org/0000-0002-5733-3290"}],
            [VU, {"name": "European Commission", "ror": "https://ror.org/00k4n6c32"}],
        )

    def test_a_name_without_its_identifier_identifies_nobody(self) -> None:
        text = _descriptor(
            _author(Name="Martin Scholze", ORCID=""),
            _author(ORCID="0000-0002-9569-7562"),
            _organisation(Name="Brunel University London"),
            _organisation(Name="Universiteit Utrecht", RORID=None),
        )
        assert extract_deposit_people(text) is None

    def test_an_author_without_an_orcid_keeps_the_e_mail_and_role(self) -> None:
        """S-VHPS20 names three of its eleven authors without an ORCID, each with an
        e-mail address and a role: a person is drafted by that name all the same."""
        author = _author(
            Name="Celina Malyar", **{"E-mail": "someone@example.org"}, Role="Data processor"
        )
        stated = {"name": "Celina Malyar", "email": "someone@example.org", "jobTitle": "Data processor"}
        assert extract_deposit_people(_descriptor(author)) == ([stated], [])

    def test_an_identifier_of_another_scheme_is_not_read(self) -> None:
        record = {
            "creators": [
                {
                    "name": "Timo Hamers",
                    "nameIdentifiers": [
                        {"nameIdentifier": "0000 0001 2345 6789", "nameIdentifierScheme": "ISNI"}
                    ],
                    "affiliation": [{"name": VU["name"]}, "Vrije Universiteit Amsterdam"],
                }
            ]
        }
        assert extract_deposit_people(json.dumps(record)) is None

    def test_a_declared_funder_is_not_read_as_an_organisation(self) -> None:
        """A funder is read as the funding, by its name, and stays as it is declared."""
        record = {
            "fundingReferences": [
                {
                    "funderName": "European Commission",
                    "funderIdentifier": "https://ror.org/00k4n6c32",
                    "funderIdentifierType": "ROR",
                    "awardNumber": "825161",
                }
            ]
        }
        funding = _section("Funding", Agency="EU Horizon 2020", Grant_id="825161")
        assert extract_deposit_people(json.dumps(record)) is None
        assert extract_deposit_people(_descriptor(funding)) is None

    def test_a_contributor_is_read_whatever_its_role(self) -> None:
        """A funder DataCite names among the contributors is an organisation the record
        identifies, and the funding is still read from the funding statements alone."""
        commission = {"name": "European Commission", "ror": "https://ror.org/00k4n6c32"}
        identifier = {"nameIdentifier": commission["ror"], "nameIdentifierScheme": "ROR"}
        record = {
            "contributors": [
                {
                    "name": commission["name"],
                    "contributorType": "Funder",
                    "nameIdentifiers": [identifier],
                }
            ]
        }
        assert extract_deposit_people(json.dumps(record)) == ([], [commission])
        assert extract_deposit_funding(json.dumps(record)) == []

    def test_every_statement_is_kept_once_in_document_order(self) -> None:
        scholze = {"name": "Martin Scholze", "orcid": "0000-0002-9569-7562"}
        text = _descriptor(
            _author(Name="Timo Hamers", ORCID="0000-0002-5733-3290"),
            _author(Name="Martin Scholze", ORCID="0000-0002-9569-7562"),
            _author(Name="Timo Hamers", ORCID="0000-0002-5733-3290"),
        )
        assert extract_deposit_people(text) == ([HAMERS, scholze], [])

    def test_prose_is_not_a_declaration(self) -> None:
        assert extract_deposit_people("Timo Hamers (ORCID 0000-0002-5733-3290)") is None
        assert extract_deposit_people("- ORCID: 0000-0002-5733-3290") is None
        assert extract_deposit_people("not json at all") is None

    def test_every_deposit_on_hand_states_its_identifiers(self) -> None:
        found = {}
        for name in ("svhps21_real_input", "svhps22_real_input", "svhps26_real_input"):
            for path in (FIXTURES / name).glob("*.json"):
                if declared := extract_deposit_people(path.read_text()):
                    people, organisations = declared
                    found[name] = (
                        [p["name"] for p in people],
                        [o["ror"] for o in organisations],
                    )
        assert found == {
            "svhps21_real_input": (
                ["Fabian Wagenaars", "Timo Hamers", "Martin Scholze"],
                ["https://ror.org/008xxew50"],
            ),
            "svhps22_real_input": (
                [
                    "Nathalie Dierichs",
                    "W. Edward Visser",
                    "Max Tio",
                    "Daniëlle Westerbeek",
                    "Aldert Piersma",
                    "Ellen Hessel",
                    "Robin Peeters",
                    "Marcel Erwin Meima",
                ],
                ["https://ror.org/01cesdt21", "https://ror.org/018906e22"],
            ),
            "svhps26_real_input": (["Fabian Wagenaars"], []),
        }


def _initialised(tmp_path: Path) -> AgentEngine:
    deposit = tmp_path / "deposit"
    shutil.copytree(FIXTURES / "svhps22_real_input", deposit)
    engine = AgentEngine()
    engine.initialize(str(deposit))
    return engine


class TestTheSessionKeepsThem:
    def test_they_are_read_at_initialize_beside_the_funding(self, tmp_path: Path) -> None:
        state = _initialised(tmp_path).state
        assert len(state.metadata.people) == 8
        contact = {"email": "nathalie.dierichs@rivm.nl", "jobTitle": "Data producer"}
        assert state.metadata.people[0] == {**DIERICHS, **contact}
        assert state.metadata.organizations == [RIVM, ERASMUS_MC]
        assert state.metadata.funding, "the funding reader still runs beside it"

    def test_reading_them_asks_no_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The identifiers are confirmed when someone drafts a person or an organisation
        of that name, never while the deposit is read."""
        import lookups._http as http

        def refuse() -> None:
            raise AssertionError("reading what a deposit states must not reach the network")

        monkeypatch.setattr(http, "get_session", refuse)
        state = _initialised(tmp_path).state
        assert state.metadata.people and state.metadata.organizations

    def test_the_reader_drafts_nobody(self, tmp_path: Path) -> None:
        state = _initialised(tmp_path).state
        assert state.list_entities("Person") == []
        assert state.list_entities("Organization") == []

    def test_what_a_session_already_holds_is_left_alone(self, tmp_path: Path) -> None:
        engine = _initialised(tmp_path)
        engine.state.metadata.people = [HAMERS]
        engine.state.metadata.organizations = []
        _read_declared_people(engine)
        assert engine.state.metadata.people == [HAMERS]
        assert engine.state.metadata.organizations == []

    def test_they_survive_a_session_round_trip(self, tmp_path: Path) -> None:
        state = _initialised(tmp_path).state
        kept = CrateState.from_json(state.to_json()).metadata
        assert kept.people == state.metadata.people
        assert kept.organizations == state.metadata.organizations

    def test_a_session_saved_before_the_fields_existed_still_loads(self) -> None:
        saved = json.loads(CrateState().to_json())
        saved["metadata"].pop("people", None)
        saved["metadata"].pop("organizations", None)
        loaded = CrateState.from_json(json.dumps(saved)).metadata
        assert (loaded.people, loaded.organizations) == ([], [])

    def test_a_session_that_holds_none_saves_none(self) -> None:
        assert not {"people", "organizations"} & set(CrateState().metadata.to_dict())

    def test_the_notice_counts_only_the_orcids_stated(self) -> None:
        malyar = {"name": "Celina Malyar", "email": "someone@example.org"}
        assert _people_text(([HAMERS, malyar], [VU])) == (
            "the identifiers of its people (1 ORCID, 1 ROR)"
        )


def _graph(state: CrateState) -> list[dict[str, Any]]:
    crate = assemble_crate(state, output_dir=None, materialize_payload=False)
    return crate.metadata.generate()["@graph"]


def _typed(graph: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [n for n in graph if n.get("@type") == kind]


class _Orcid:
    """ORCID as the drafter asks it: a record by iD, and a search by name."""

    def __init__(self, records: dict[str, tuple[str, str]], found: list[dict[str, str]]) -> None:
        self.records = records
        self.found = found
        self.asked: list[str] = []

    def record(self, orcid_id: str) -> dict[str, str]:
        self.asked.append(orcid_id)
        given, family = self.records.get(orcid_id, ("", ""))
        return (
            {"givenName": given, "familyName": family, "name": f"{given} {family}"}
            if family
            else {}
        )

    def search(self, given: str, family: str, affiliation: str | None = None) -> list[dict]:
        self.asked.append(f"search {given} {family}")
        return self.found


def _orcid(
    monkeypatch: pytest.MonkeyPatch,
    records: dict[str, tuple[str, str]],
    found: list[dict[str, str]] | None = None,
) -> _Orcid:
    orcid = _Orcid(records, found or [])
    monkeypatch.setattr(drafters, "lookup_orcid", orcid.record)
    monkeypatch.setattr(drafters, "lookup_orcid_by_name", orcid.search)
    return orcid


def _stating(*people: dict[str, str]) -> CrateState:
    state = CrateState()
    state.metadata.people = list(people)
    return state


HAMERS_RECORD = {HAMERS["orcid"]: ("Timo", "Hamers")}
HAMERS_ADDRESS = "https://orcid.org/0000-0002-5733-3290"


class TestADraftedPersonTakesTheOrcidTheDepositStates:
    def test_the_stated_orcid_is_the_person_s_once_orcid_confirms_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orcid = _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        person = draft_person(state, "Timo Hamers", {})
        assert person.entity_id == HAMERS_ADDRESS
        assert person.fields["orcid"] == HAMERS["orcid"]
        status = person.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")
        assert orcid.asked == [HAMERS["orcid"]], "no name search once the stated one holds"

    def test_the_crate_names_the_person_by_that_orcid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        draft_person(state, "Timo Hamers", {})
        (node,) = _typed(_graph(state), "Person")
        assert node["@id"] == HAMERS_ADDRESS

    def test_the_name_is_compared_whatever_its_case_and_spacing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        assert draft_person(state, "  timo   HAMERS ", {}).fields.get("orcid") == HAMERS["orcid"]

    def test_the_person_takes_the_e_mail_and_role_the_deposit_states(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating({**HAMERS, "email": "timo@example.org", "jobTitle": "Associate Professor"})
        draft_person(state, "Timo Hamers", {})
        (node,) = _typed(_graph(state), "Person")
        graph = {n["@id"]: n for n in _graph(state)}
        assert graph[node["contactPoint"]["@id"]]["email"] == "timo@example.org"
        assert graph[node["jobTitle"]["@id"]]["name"] == "Associate Professor"

    def test_an_e_mail_handed_in_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating({**HAMERS, "email": "timo@example.org"})
        person = draft_person(state, "Timo Hamers", {"email": "hamers@example.org"})
        assert person.fields["email"] == "hamers@example.org"

    def test_another_name_takes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orcid = _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        person = draft_person(state, "T. Hamers", {})
        assert not person.fields.get("orcid")
        assert HAMERS["orcid"] not in orcid.asked

    def test_a_record_of_another_family_name_does_not_confirm_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, {HAMERS["orcid"]: ("Martin", "Scholze")})
        state = _stating(HAMERS)
        person = draft_person(state, "Timo Hamers", {})
        assert not person.fields.get("orcid")
        assert person.entity_id == "person_timo_hamers"

    def test_a_record_that_does_not_resolve_does_not_confirm_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, {})
        person = draft_person(_stating(HAMERS), "Timo Hamers", {})
        assert not person.fields.get("orcid")

    def test_an_unreachable_orcid_confirms_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreachable(*args: Any, **kwargs: Any) -> Any:
            raise TransientLookupError("ORCID could not be reached")

        monkeypatch.setattr(drafters, "lookup_orcid", unreachable)
        monkeypatch.setattr(drafters, "lookup_orcid_by_name", unreachable)
        person = draft_person(_stating(HAMERS), "Timo Hamers", {})
        assert not person.fields.get("orcid")
        assert person.entity_id == "person_timo_hamers"

    def test_the_stated_orcid_is_tried_before_the_name_search(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stated ORCID that is not confirmed leaves the name search as it was."""
        found = [{"orcid": "0000-0001-0000-0002", "given": "Timo", "family": "Hamers"}]
        records = {
            HAMERS["orcid"]: ("Martin", "Scholze"),
            "0000-0001-0000-0002": ("Timo", "Hamers"),
        }
        orcid = _orcid(monkeypatch, records, found)
        person = draft_person(_stating(HAMERS), "Timo Hamers", {})
        assert orcid.asked == [HAMERS["orcid"], "search Timo Hamers", "0000-0001-0000-0002"]
        assert person.fields["orcid"] == "0000-0001-0000-0002"

    def test_an_orcid_handed_in_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orcid = _orcid(monkeypatch, HAMERS_RECORD)
        person = draft_person(_stating(HAMERS), "Timo Hamers", {"orcid": "0000-0001-0000-0002"})
        assert person.fields["orcid"] == "0000-0001-0000-0002"
        assert orcid.asked == []

    def test_a_name_the_deposit_gives_two_orcids_takes_neither(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orcid = _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS, {"name": "Timo Hamers", "orcid": "0000-0001-0000-0002"})
        person = draft_person(state, "Timo Hamers", {})
        assert not person.fields.get("orcid")
        assert HAMERS["orcid"] not in orcid.asked

    @pytest.mark.parametrize(
        "hints", [{}, {"givenName": "Daniëlle", "familyName": "Westerbeek"}], ids=["split", "given"]
    )
    def test_the_person_keeps_the_name_the_deposit_states(
        self, monkeypatch: pytest.MonkeyPatch, hints: dict[str, str]
    ) -> None:
        """Only the iD is taken. ORCID may spell the name otherwise, and the crate states the
        name as the deposit does."""
        stated = {"name": "Daniëlle Westerbeek", "orcid": "0000-0001-6004-8653"}
        _orcid(monkeypatch, {stated["orcid"]: ("Danielle", "Westerbeek")})
        person = draft_person(_stating(stated), stated["name"], dict(hints))
        assert person.entity_id == "https://orcid.org/0000-0001-6004-8653"
        names = (person.fields["name"], person.fields["givenName"], person.fields["familyName"])
        assert names == ("Daniëlle Westerbeek", "Daniëlle", "Westerbeek")

    def test_one_orcid_written_two_ways_is_one_orcid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The record may give a person's ORCID bare in one place and as its address in
        another: that is one ORCID, not two."""
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS, {"name": "Timo Hamers", "orcid": HAMERS_ADDRESS + "/"})
        assert draft_person(state, "Timo Hamers", {}).entity_id == HAMERS_ADDRESS

    def test_a_person_the_crate_holds_under_that_orcid_is_amended(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        held = draft_person(state, "T. Hamers", {"orcid": HAMERS["orcid"]})
        assert draft_person(state, "Timo Hamers", {}) is held
        assert len(state.list_entities("Person")) == 1
        assert [n["@id"] for n in _typed(_graph(state), "Person")] == [HAMERS_ADDRESS]

    def test_a_citation_author_of_that_name_is_that_person(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the ORCID confirmed, the publication's author is the drafted person, not a
        ``#CitationAuthor_`` stub beside them."""
        from builder.tools import composites

        def no_search(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the person the crate holds is the author")

        article = {
            "identifier": "https://doi.org/10.1234/example",
            "name": "An uptake study",
            "author": [{"givenName": "Timo", "familyName": "Hamers"}],
        }
        _orcid(monkeypatch, HAMERS_RECORD)
        monkeypatch.setattr(composites, "lookup_doi", lambda doi: {"found": True, "data": article})
        monkeypatch.setattr(composites, "lookup_orcid_by_name", no_search)
        state = _stating(HAMERS)
        draft_person(state, "Timo Hamers", {})
        result = composites.draft_publication_with_authors(state, "10.1234/example")
        assert [a["person_id"] for a in result["authors"]] == [HAMERS_ADDRESS]
        assert [p.entity_id for p in state.list_entities("Person")] == [HAMERS_ADDRESS]


class TestNoTwoPeopleTakeOneOrcid:
    """Two entities at one address would leave the crate only one of them."""

    def test_the_person_who_holds_the_orcid_is_amended_before_a_namesake(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        namesake = Entity(entity_id="person_timo_hamers", type="Person")
        namesake.fields["name"] = "Timo Hamers"
        holder = Entity(entity_id=HAMERS_ADDRESS, type="Person")
        holder.fields.update({"name": "T. Hamers", "orcid": HAMERS["orcid"]})
        state.add_entity(namesake)
        state.add_entity(holder)
        assert draft_person(state, "Timo Hamers", {}) is holder
        assert not namesake.fields.get("orcid")
        ids = sorted(n["@id"] for n in _typed(_graph(state), "Person"))
        assert ids == ["#Person_person_timo_hamers", HAMERS_ADDRESS]

    def test_a_namesake_who_holds_another_orcid_is_another_person(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two people can share a name, and their ORCIDs tell them apart: the person drafted
        takes the ORCID the deposit states, and the namesake keeps theirs unconfirmed."""
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        namesake = draft_person(state, "Timo Hamers", {"orcid": "0000-0001-0000-0002"})
        person = draft_person(state, "Timo Hamers", {})
        assert person is not namesake
        assert person.entity_id == HAMERS_ADDRESS
        assert namesake.fields["orcid"] == "0000-0001-0000-0002"
        status = namesake.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("filled", "llm")
        ids = sorted(n["@id"] for n in _typed(_graph(state), "Person"))
        assert ids == ["https://orcid.org/0000-0001-0000-0002", HAMERS_ADDRESS]

    @pytest.mark.parametrize("hinted", ["0000-0001-0000-0003", "not known"])
    def test_an_orcid_no_registry_confirmed_does_not_part_namesakes(
        self, monkeypatch: pytest.MonkeyPatch, hinted: str
    ) -> None:
        """A person drafted again with an ORCID handed in, or a value that is no ORCID, is
        still the namesake the crate holds: kept apart, the two would share one local id."""
        _orcid(monkeypatch, {})
        state = CrateState()
        held = draft_person(state, "Timo Hamers", {"orcid": "0000-0001-0000-0002"})
        assert draft_person(state, "Timo Hamers", {"orcid": hinted}) is held
        assert held.fields["orcid"] == "0000-0001-0000-0002"
        assert state.list_entities("Person") == [held]

    def test_only_the_orcid_the_record_confirms_is_marked_verified(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A person drafted with a value that is no ORCID keeps it as it was given, and the
        confirmation of the ORCID the deposit states does not pass for a confirmation of it."""
        _orcid(monkeypatch, HAMERS_RECORD)
        state = _stating(HAMERS)
        held = draft_person(state, "Timo Hamers", {"orcid": "not known"})
        draft_person(state, "Timo Hamers", {})
        status = held.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("filled", "llm")

    def test_an_author_whose_orcid_a_person_already_holds_is_that_person(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A citation stub that took the deposit's ORCID keeps its id, and the next article
        that gives its author that ORCID names the stub."""
        from builder.tools import composites

        article = {
            "identifier": "https://doi.org/10.1234/example",
            "name": "An uptake study",
            "author": [
                {"givenName": "Timo", "familyName": "Hamers", "identifier": HAMERS["orcid"]}
            ],
        }
        record = {"givenName": "Timo", "familyName": "Hamers", "name": "Timo Hamers"}
        _orcid(monkeypatch, HAMERS_RECORD)
        monkeypatch.setattr(composites, "lookup_doi", lambda doi: {"found": True, "data": article})
        monkeypatch.setattr(
            composites, "lookup_orcid", lambda bare: {"found": True, "data": record}
        )
        monkeypatch.setattr(composites, "cached_affiliation_from_works", lambda orcid, family: "")
        state = _stating(HAMERS)
        stub = composites._synthesize_citation_author(state, "Timo", "Hamers")
        assert draft_person(state, "Timo Hamers", {}) is stub
        composites.draft_publication_with_authors(state, "10.1234/example")
        assert state.list_entities("Person") == [stub]
        assert [n["@id"] for n in _typed(_graph(state), "Person")] == [HAMERS_ADDRESS]


# What the S-VHPS21 record states for Martin Scholze and Fabian Wagenaars, and the article
# it states.
SVHPS21 = FIXTURES / "svhps21_real_input" / "S-VHPS21.json"
SCHOLZE = {"name": "Martin Scholze", "orcid": "0000-0002-9569-7562"}
SCHOLZE_RECORD = {SCHOLZE["orcid"]: ("Martin", "Scholze")}
SCHOLZE_ADDRESS = "https://orcid.org/0000-0002-9569-7562"
SCHOLZE_AUTHOR = {"givenName": "Martin", "familyName": "Scholze"}
WAGENAARS = {"name": "Fabian Wagenaars", "orcid": "0000-0003-4766-7358"}
WAGENAARS_ADDRESS = "https://orcid.org/0000-0003-4766-7358"
MCT8_ARTICLE = "10.1016/j.tiv.2023.105770"


def _svhps21() -> CrateState:
    """A session that holds what the S-VHPS21 record states for its people."""
    declared = extract_deposit_people(SVHPS21.read_text(encoding="utf-8"))
    scholze = {**SCHOLZE, "email": "martin.scholze@brunel.ac.uk"}
    assert declared is not None and scholze in declared[0]
    return _stating(*declared[0])


def _publishing(monkeypatch: pytest.MonkeyPatch, orcid: _Orcid, *authors: dict[str, str]) -> None:
    """Crossref answers for the article S-VHPS21 states with *authors*, each with an ORCID only
    where one is given.

    The author cascade searches ORCID and resolves an iD through names of its own, and
    those ask *orcid* too, so ``orcid.asked`` holds every question ORCID is asked.
    """
    from builder.tools import composites

    article = {
        "identifier": f"https://doi.org/{MCT8_ARTICLE}",
        "name": "Screening for endocrine disrupting chemicals inhibiting monocarboxylate 8 "
        "(MCT8) transporter facilitated thyroid hormone transport using a modified "
        "nonradioactive assay.",
        "author": list(authors),
    }

    def resolve(orcid_id: str) -> dict[str, Any]:
        record = orcid.record(orcid_id)
        return {"found": bool(record), "data": record}

    monkeypatch.setattr(composites, "lookup_doi", lambda doi: {"found": True, "data": article})
    monkeypatch.setattr(composites, "lookup_orcid", resolve)
    monkeypatch.setattr(composites, "lookup_orcid_by_name", orcid.search)
    monkeypatch.setattr(composites, "cached_affiliation_from_works", lambda orcid_id, family: "")


class TestACitationAuthorTakesTheOrcidTheDepositStates:
    """Crossref may give an author no ORCID where the deposit's own record states one. The
    author takes it by ``draft_person``'s rule, for exactly the name the record writes and
    once the ORCID record confirms it, after the person the crate holds and before the
    search."""

    def test_martin_scholze_takes_the_orcid_s_vhps21_states(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """He was ``#CitationAuthor_Martin_Scholze`` though the record states his ORCID."""
        from builder.tools import composites

        orcid = _orcid(monkeypatch, SCHOLZE_RECORD)
        _publishing(monkeypatch, orcid, SCHOLZE_AUTHOR)
        state = _svhps21()
        result = composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        assert result["authors"] == [
            {
                "name": "Martin Scholze",
                "person_id": SCHOLZE_ADDRESS,
                "orcid": SCHOLZE["orcid"],
                "resolution": "deposit_orcid",
            }
        ]
        assert orcid.asked == [SCHOLZE["orcid"]], "no name search once the stated one holds"
        (person,) = state.list_entities("Person")
        status = person.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")
        assert [n["@id"] for n in _typed(_graph(state), "Person")] == [SCHOLZE_ADDRESS]

    def test_a_citation_author_takes_the_e_mail_the_record_states(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from builder.tools import composites

        orcid = _orcid(monkeypatch, SCHOLZE_RECORD)
        _publishing(monkeypatch, orcid, SCHOLZE_AUTHOR)
        state = _svhps21()
        composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        (person,) = state.list_entities("Person")
        assert person.fields["email"] == "martin.scholze@brunel.ac.uk"

    def test_the_name_is_compared_whatever_its_case_and_spacing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from builder.tools import composites

        orcid = _orcid(monkeypatch, SCHOLZE_RECORD)
        _publishing(monkeypatch, orcid, {"givenName": " martin ", "familyName": "SCHOLZE"})
        result = composites.draft_publication_with_authors(_svhps21(), MCT8_ARTICLE)
        assert [a["person_id"] for a in result["authors"]] == [SCHOLZE_ADDRESS]

    @pytest.mark.parametrize("answer", ["another family name", "no record", "unreachable"])
    def test_an_unconfirmed_stated_orcid_leaves_the_search_and_the_placeholder(
        self, monkeypatch: pytest.MonkeyPatch, answer: str
    ) -> None:
        """A stated ORCID that ORCID does not confirm is not used: the author is searched for
        by name as before, and is the ``#CitationAuthor_`` placeholder when nobody is found."""
        from builder.tools import composites

        records = {SCHOLZE["orcid"]: ("Timo", "Hamers")} if answer == "another family name" else {}
        orcid = _orcid(monkeypatch, records)
        _publishing(monkeypatch, orcid, SCHOLZE_AUTHOR)
        if answer == "unreachable":

            def unreachable(orcid_id: str) -> dict[str, str]:
                orcid.asked.append(orcid_id)
                raise TransientLookupError("ORCID could not be reached")

            monkeypatch.setattr(drafters, "lookup_orcid", unreachable)
        state = _svhps21()
        result = composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        (author,) = result["authors"]
        assert (author["person_id"], author["orcid"], author["resolution"]) == (
            "#CitationAuthor_Martin_Scholze",
            None,
            "synthesized",
        )
        assert orcid.asked == [SCHOLZE["orcid"], "search Martin Scholze"]

    @pytest.mark.parametrize(("given", "family"), [("M.", "Scholze"), ("Martina", "Scholze")])
    def test_an_author_of_another_name_takes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, given: str, family: str
    ) -> None:
        """The record states the ORCID for the name it writes, and an initial or another given
        name is another name: ORCID is not asked for the stated ORCID."""
        from builder.tools import composites

        orcid = _orcid(monkeypatch, SCHOLZE_RECORD)
        _publishing(monkeypatch, orcid, {"givenName": given, "familyName": family})
        result = composites.draft_publication_with_authors(_svhps21(), MCT8_ARTICLE)
        (author,) = result["authors"]
        assert (author["orcid"], author["resolution"]) == (None, "synthesized")
        assert orcid.asked == [f"search {given} {family}"]

    def test_a_person_the_crate_holds_at_that_orcid_is_the_author(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whoever holds the ORCID is the author, as for an ORCID Crossref gives: two people at
        one address would leave the crate only one of them."""
        from builder.tools import composites

        orcid = _orcid(monkeypatch, SCHOLZE_RECORD)
        _publishing(monkeypatch, orcid, SCHOLZE_AUTHOR)
        state = _svhps21()
        held = draft_person(state, "M. Scholze", {"orcid": SCHOLZE["orcid"]})
        result = composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        assert [a["person_id"] for a in result["authors"]] == [held.entity_id]
        assert state.list_entities("Person") == [held]
        status = held.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")
        assert [n["@id"] for n in _typed(_graph(state), "Person")] == [SCHOLZE_ADDRESS]

    def test_an_orcid_crossref_gives_comes_before_the_one_the_record_states(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ORCID Crossref gives the author is theirs once ORCID confirms it, and the cascade
        stops there: the ORCID the record states is not asked, and nobody is drafted at it."""
        from builder.tools import composites

        crossref = "0000-0001-5000-0007"
        orcid = _orcid(monkeypatch, {**SCHOLZE_RECORD, crossref: ("Martin", "Scholze")})
        _publishing(monkeypatch, orcid, {**SCHOLZE_AUTHOR, "identifier": crossref})
        state = _svhps21()
        result = composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        address = f"https://orcid.org/{crossref}"
        assert [(a["person_id"], a["resolution"]) for a in result["authors"]] == [
            (address, "crossref_orcid")
        ]
        assert orcid.asked == [crossref]
        assert [p.entity_id for p in state.list_entities("Person")] == [address]

    def test_a_person_the_crate_holds_with_a_verified_orcid_comes_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Citation 'Fabian Wagenaars' is root 'F.M.A. Wagenaars', whose ORCID the crate holds
        verified, before the ORCID S-VHPS21 states for 'Fabian Wagenaars' is asked: the root is
        the author and keeps the name the crate gives him."""
        from builder.tools import composites

        orcid = _orcid(monkeypatch, {WAGENAARS["orcid"]: ("Fabian", "Wagenaars")})
        _publishing(monkeypatch, orcid, {"givenName": "Fabian", "familyName": "Wagenaars"})
        state = _svhps21()
        assert any(WAGENAARS.items() <= p.items() for p in state.metadata.people)
        root = Entity(entity_id=WAGENAARS_ADDRESS, type="Person")
        root.set_fields_from_dict(
            {
                "name": "F.M.A. Wagenaars",
                "givenName": "F.M.A.",
                "familyName": "Wagenaars",
                "orcid": WAGENAARS["orcid"],
            },
            source="lookup",
        )
        root.set_field_status("orcid", "verified", "lookup")
        state.add_entity(root)
        result = composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        assert [(a["person_id"], a["resolution"]) for a in result["authors"]] == [
            (WAGENAARS_ADDRESS, "in_crate")
        ]
        assert orcid.asked == []
        assert (root.fields["name"], root.fields["givenName"]) == ("F.M.A. Wagenaars", "F.M.A.")

    @pytest.mark.parametrize("person_first", [False, True], ids=["article first", "person first"])
    def test_the_author_keeps_the_spelling_the_deposit_gives_the_name(
        self, monkeypatch: pytest.MonkeyPatch, person_first: bool
    ) -> None:
        """ORCID's record may spell a name otherwise ('Danielle' for 'Daniëlle'). The author
        keeps the spelling the deposit and the article give the name, as a person drafted by
        that name does, whichever of the two is drafted first."""
        from builder.tools import composites

        stated = {"name": "Daniëlle Westerbeek", "orcid": "0000-0001-6004-8653"}
        orcid = _orcid(monkeypatch, {stated["orcid"]: ("Danielle", "Westerbeek")})
        _publishing(monkeypatch, orcid, {"givenName": "Daniëlle", "familyName": "Westerbeek"})
        state = _stating(stated)
        if person_first:
            draft_person(state, "Daniëlle Westerbeek", {})
        composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        (person,) = state.list_entities("Person")
        assert person.entity_id == "https://orcid.org/0000-0001-6004-8653"
        assert (
            person.fields["name"],
            person.fields["givenName"],
            person.fields["familyName"],
        ) == ("Daniëlle Westerbeek", "Daniëlle", "Westerbeek")

    def test_the_author_is_attached_as_for_an_orcid_crossref_gives(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The person is named, and has the role and the employer the confirmed ORCID record
        states, as an author whose ORCID Crossref gives has them."""
        from builder.tools import composites

        record = {
            "givenName": "Martin",
            "familyName": "Scholze",
            "name": "Martin Scholze",
            "job_title": "Senior Lecturer",
            "affiliation_name": "Brunel University London",
            "affiliation_ror": "",
        }

        def lookup(orcid_id: str) -> dict[str, str]:
            return record if orcid_id == SCHOLZE["orcid"] else {}

        orcid = _orcid(monkeypatch, {})
        _publishing(monkeypatch, orcid, SCHOLZE_AUTHOR)
        monkeypatch.setattr(drafters, "lookup_orcid", lookup)
        state = _svhps21()
        composites.draft_publication_with_authors(state, MCT8_ARTICLE)
        (person,) = state.list_entities("Person")
        carried = ("name", "givenName", "familyName", "jobTitle")
        assert {key: person.fields.get(key) for key in carried} == {
            "name": "Martin Scholze",
            "givenName": "Martin",
            "familyName": "Scholze",
            "jobTitle": "Senior Lecturer",
        }
        (employer,) = state.list_entities("Organization")
        assert employer.fields["name"] == "Brunel University London"
        assert person.fields.get("affiliation") == {"@id": employer.entity_id}


# What ``fetch_ror_by_id`` returned for the ROR id S-VHPS21 states, asked live.
VU_RECORD = {
    "@id": "https://ror.org/008xxew50",
    "@type": "Organization",
    "name": "Vrije Universiteit Amsterdam",
    "url": "https://vu.nl/",
    "identifier": "https://ror.org/008xxew50",
    "addressCountry": "NL",
    "countryName": "The Netherlands",
}


class _Ror:
    """ROR as the drafter asks it: one record by its id."""

    def __init__(self, records: dict[str, dict[str, str]]) -> None:
        self.records = records
        self.asked: list[str] = []

    def record(self, ror_id: str) -> dict[str, str]:
        self.asked.append(ror_id)
        return dict(self.records.get(ror_id, {}))


def _ror(monkeypatch: pytest.MonkeyPatch, records: dict[str, dict[str, str]]) -> _Ror:
    ror = _Ror(records)
    monkeypatch.setattr(drafters, "fetch_ror_by_id", ror.record)
    return ror


def _stating_organisations(*organisations: dict[str, str]) -> CrateState:
    state = CrateState()
    state.metadata.organizations = list(organisations)
    return state


def _ids(node: dict[str, Any], key: str) -> list[str]:
    value = node.get(key) or []
    return [ref["@id"] for ref in (value if isinstance(value, list) else [value])]


class TestADraftedOrganisationTakesTheRorIdTheDepositStates:
    def test_the_stated_ror_id_is_the_organisation_s_once_ror_returns_its_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ror = _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        organisation = draft_organization(_stating_organisations(VU), VU["name"], {})
        assert organisation.fields["ror"] == VU["ror"]
        assert organisation.fields["name"] == VU["name"], "it keeps the name it was drafted by"
        assert organisation.fields["url"] == "https://vu.nl/"
        assert organisation.fields["addressCountry"] == "NL"
        status = organisation.get_field_status("ror")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")
        assert ror.asked == [VU["ror"]]

    @pytest.mark.parametrize("path", ["drafted", "amended"])
    def test_what_the_ror_record_states_is_recorded_as_looked_up(
        self, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        """The website and the country come from ROR's record, not from the model."""
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        if path == "amended":
            draft_organization(state, "Vrije Universiteit Amsterdam", {"ror": VU["ror"]})
        organisation = draft_organization(state, VU["name"], {})
        for key in ("url", "addressCountry", "countryName"):
            assert organisation.fields[key] == VU_RECORD[key]
            status = organisation.get_field_status(key)
            assert status is not None and (status.status, status.source) == ("filled", "lookup")

    def test_the_crate_names_the_organisation_by_that_ror_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        draft_organization(state, VU["name"], {})
        (node,) = _typed(_graph(state), "Organization")
        assert (node["@id"], node["name"]) == (VU["ror"], VU["name"])

    def test_the_name_is_compared_whatever_its_case_and_spacing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        organisation = draft_organization(state, "  vu - VRIJE universiteit   amsterdam ", {})
        assert organisation.fields.get("ror") == VU["ror"]

    def test_no_ror_id_is_taken_from_a_name_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The name ROR registers is not the name the deposit states, and no name is
        searched for."""
        ror = _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        organisation = draft_organization(state, "Vrije Universiteit Amsterdam", {})
        assert not organisation.fields.get("ror")
        assert ror.asked == []

    def test_an_id_ror_does_not_return_is_not_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _ror(monkeypatch, {})
        organisation = draft_organization(_stating_organisations(VU), VU["name"], {})
        assert not organisation.fields.get("ror")
        assert not organisation.fields.get("url")

    def test_a_record_of_another_id_is_not_that_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {VU["ror"]: {**VU_RECORD, "@id": "https://ror.org/04dkp9463"}})
        organisation = draft_organization(_stating_organisations(VU), VU["name"], {})
        assert not organisation.fields.get("ror")

    def test_an_unreachable_ror_confirms_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreachable(ror_id: str) -> dict[str, str]:
            raise TransientLookupError("ROR could not be reached")

        monkeypatch.setattr(drafters, "fetch_ror_by_id", unreachable)
        state = _stating_organisations(VU)
        draft_organization(state, VU["name"], {})
        (node,) = _typed(_graph(state), "Organization")
        assert node["@id"].startswith("#Organization_")

    def test_a_ror_id_handed_in_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ror = _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        organisation = draft_organization(state, VU["name"], {"ror": "https://ror.org/04dkp9463"})
        assert organisation.fields["ror"] == "https://ror.org/04dkp9463"
        assert ror.asked == []

    def test_a_name_the_deposit_gives_two_ror_ids_takes_neither(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ror = _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        other = {"name": VU["name"], "ror": "https://ror.org/04dkp9463"}
        organisation = draft_organization(_stating_organisations(VU, other), VU["name"], {})
        assert not organisation.fields.get("ror")
        assert ror.asked == []

    def test_one_ror_id_written_two_ways_is_one_ror_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {VU["ror"]: VU_RECORD, "008xxew50": VU_RECORD})
        state = _stating_organisations(VU, {"name": VU["name"], "ror": "008xxew50"})
        assert draft_organization(state, VU["name"], {}).fields.get("ror") == VU["ror"]

    @pytest.mark.parametrize(
        "written", ["https://ror.org/008xxew50/", "https://ror.org/008XXEW50", "008XXEW50"]
    )
    def test_the_stated_ror_id_is_asked_for_as_ror_answers_it(
        self, monkeypatch: pytest.MonkeyPatch, written: str
    ) -> None:
        """ROR answers a ROR id as its address or bare, in lower case and without a
        trailing slash, and answers nothing for the other ways a record may write it."""
        _ror(monkeypatch, {VU["ror"]: VU_RECORD, "008xxew50": VU_RECORD})
        state = _stating_organisations({"name": VU["name"], "ror": written})
        assert draft_organization(state, VU["name"], {}).fields.get("ror") == VU["ror"]

    def test_an_organisation_the_crate_holds_under_that_ror_id_is_amended(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two entities at one address would leave the crate only one of them."""
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        state = _stating_organisations(VU)
        held = draft_organization(state, "Vrije Universiteit Amsterdam", {"ror": VU["ror"]})
        assert draft_organization(state, VU["name"], {}) is held
        assert len(state.list_entities("Organization")) == 1
        assert [n["@id"] for n in _typed(_graph(state), "Organization")] == [VU["ror"]]

    @pytest.mark.parametrize("path", ["drafter", "tool", "composite"])
    def test_every_path_that_creates_an_organisation_takes_it(
        self, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        from builder.tools import composites

        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        engine = AgentEngine(state=_stating_organisations(VU))
        engine.initialize()
        create = {
            "drafter": lambda: draft_organization(engine.state, VU["name"], {}).entity_id,
            "tool": lambda: (
                engine.run_tool("draft_organization", name=VU["name"], hints={}).entity_id
            ),
            "composite": lambda: composites._find_or_draft_organization(engine.state, VU["name"]),
        }[path]
        organisation = engine.state.get_entity(str(create()))
        assert organisation is not None
        assert organisation.fields.get("ror") == VU["ror"]

    def test_a_declared_funder_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The funder is written as the deposit declares it, even where the deposit gives an
        organisation of that name a ROR id: the reader drafts nobody."""
        ror = _ror(monkeypatch, {ERASMUS_MC["ror"]: {"@id": ERASMUS_MC["ror"]}})
        state = _stating_organisations(ERASMUS_MC)
        state.metadata.funding = [{"funder": ERASMUS_MC["name"], "identifier": "1"}]
        (funder,) = _typed(_graph(state), "Organization")
        assert funder["@id"].startswith("#funder_")
        assert ror.asked == []


# The ROR id the model handed `draft_organization` for NWO in an S-VHPS18 build. ROR
# answers "ROR ID 'https://ror.org/0305c8g47' does not exist".
INVENTED_ROR = "https://ror.org/0305c8g47"
NWO_RECORD = {
    "@id": "https://ror.org/04jsz6e67",
    "@type": "Organization",
    "name": "Dutch Research Council",
    "url": "https://www.nwo.nl",
}


class TestAnIdentifierTheModelHandsInIsKeptOnceItsRegistryConfirmsIt:
    """An ORCID or ROR id the model hands a drafting tool becomes the entity's @id, so it
    gets the check a stated one gets.

    The model handed `draft_organization` a ROR id that ROR does not have, and the crate
    named NWO by it (S-VHPS18): a hint skipped the check. The drafters still take what
    their other callers pass, which comes from a lookup.
    """

    def test_a_ror_id_ror_does_not_return_is_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {})
        state = CrateState()
        organisation = drafters.draft_organization_tool(
            state, "Dutch Research Council (NWO)", {"ror": INVENTED_ROR}
        )
        assert not organisation.fields.get("ror")
        (node,) = _typed(_graph(state), "Organization")
        assert not node["@id"].startswith("https://ror.org/")

    def test_a_ror_id_ror_returns_is_kept_as_looked_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {NWO_RECORD["@id"]: NWO_RECORD})
        organisation = drafters.draft_organization_tool(
            CrateState(), "Dutch Research Council (NWO)", {"ror": NWO_RECORD["@id"]}
        )
        assert organisation.fields["ror"] == NWO_RECORD["@id"]
        assert organisation.fields["url"] == NWO_RECORD["url"]
        status = organisation.get_field_status("ror")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")

    def test_a_ror_id_ror_does_not_return_gives_way_to_the_stated_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        organisation = drafters.draft_organization_tool(
            _stating_organisations(VU), VU["name"], {"ror": INVENTED_ROR}
        )
        assert organisation.fields["ror"] == VU["ror"]

    def test_an_orcid_its_record_does_not_confirm_is_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, {HAMERS["orcid"]: ("Martin", "Scholze")})
        state = CrateState()
        person = drafters.draft_person_tool(state, "Timo Hamers", {"orcid": HAMERS["orcid"]})
        assert not person.fields.get("orcid")
        (node,) = _typed(_graph(state), "Person")
        assert not node["@id"].startswith("https://orcid.org/")

    def test_an_orcid_its_record_confirms_is_kept_as_looked_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, HAMERS_RECORD)
        state = CrateState()
        person = drafters.draft_person_tool(state, "Timo Hamers", {"orcid": HAMERS["orcid"]})
        status = person.get_field_status("orcid")
        assert status is not None and (status.status, status.source) == ("verified", "lookup")
        (node,) = _typed(_graph(state), "Person")
        assert node["@id"] == HAMERS_ADDRESS

    def test_the_tools_the_model_calls_are_these(self) -> None:
        from builder.tools.registry import TOOL_REGISTRY

        assert TOOL_REGISTRY.get("draft_person") is drafters.draft_person_tool
        assert TOOL_REGISTRY.get("draft_organization") is drafters.draft_organization_tool


class TestNoTwoOrganisationsTakeOneRorId:
    """Two entities at one address would leave the crate only one of them."""

    def test_a_namesake_is_not_given_the_ror_id_an_organisation_holds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An author's ORCID record may name the organisation the deposit states in ROR's
        words: the Organization that holds the ROR id is the one meant, and its namesake
        takes no ROR id."""
        from builder.tools import composites

        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        monkeypatch.setattr(composites, "fetch_ror_by_id", lambda ror_id: dict(VU_RECORD))
        state = _stating_organisations(VU)
        holder = draft_organization(state, VU["name"], {})
        namesake = draft_organization(state, VU_RECORD["name"], {})
        found = composites._find_or_draft_organization(state, VU_RECORD["name"], VU["ror"])
        assert found == holder.entity_id
        assert not namesake.fields.get("ror")
        nodes = _typed(_graph(state), "Organization")
        assert sorted(n["name"] for n in nodes) == sorted([VU["name"], VU_RECORD["name"]])
        assert [n["name"] for n in nodes if n["@id"] == VU["ror"]] == [VU["name"]]

    def test_an_author_whose_record_gives_the_ror_id_is_affiliated_to_its_holder(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two co-authors' ORCID records name one institution in ROR's words, the first without
        its ROR id and the second with it. The second is affiliated to the Organization the
        deposit gave that id, and neither Organization is lost from the crate."""
        from builder.tools import composites

        article = {
            "identifier": "https://doi.org/10.1234/example",
            "name": "An uptake study",
            "author": [
                {"givenName": "Ann", "familyName": "One", "identifier": "0000-0001-0000-0001"},
                {"givenName": "Bob", "familyName": "Two", "identifier": "0000-0001-0000-0002"},
            ],
        }
        records = {
            "0000-0001-0000-0001": {"givenName": "Ann", "familyName": "One", "affiliation_ror": ""},
            "0000-0001-0000-0002": {"givenName": "Bob", "familyName": "Two"},
        }
        records["0000-0001-0000-0002"]["affiliation_ror"] = VU["ror"]
        for record in records.values():
            record["affiliation_name"] = VU_RECORD["name"]
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        monkeypatch.setattr(composites, "fetch_ror_by_id", lambda ror_id: dict(VU_RECORD))
        monkeypatch.setattr(composites, "lookup_doi", lambda doi: {"found": True, "data": article})
        monkeypatch.setattr(
            composites, "lookup_orcid", lambda bare: {"found": True, "data": records[bare]}
        )
        monkeypatch.setattr(composites, "cached_affiliation_from_works", lambda orcid, family: "")
        state = _stating_organisations(VU)
        holder = draft_organization(state, VU["name"], {})
        composites.draft_publication_with_authors(state, "10.1234/example")
        people = {p.fields["familyName"]: p for p in state.list_entities("Person")}
        assert people["Two"].fields["affiliation"] == {"@id": holder.entity_id}
        assert people["One"].fields["affiliation"] != {"@id": holder.entity_id}
        held = [o for o in state.list_entities("Organization") if o.fields.get("ror")]
        assert held == [holder]
        nodes = _typed(_graph(state), "Organization")
        assert sorted(n["name"] for n in nodes) == sorted([VU["name"], VU_RECORD["name"]])


class TestAnAmendWritesWhatADraftWrites:
    def test_the_reserved_handles_never_become_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``@id``, ``@type``, ``entity_id`` and ``type`` are the entity's own handles, not
        properties (#286), on the path that amends a person or an organisation the crate
        already holds as on the one that drafts them."""
        _orcid(monkeypatch, HAMERS_RECORD)
        _ror(monkeypatch, {VU["ror"]: VU_RECORD})
        reserved = {"@id": "#x", "@type": "Thing", "entity_id": "x", "type": "Thing"}
        state = _stating(HAMERS)
        state.metadata.organizations = [VU]
        person = draft_person(state, "T. Hamers", {"orcid": HAMERS["orcid"]})
        organisation = draft_organization(state, VU_RECORD["name"], {"ror": VU["ror"]})
        assert draft_person(state, "Timo Hamers", dict(reserved)) is person
        assert draft_organization(state, VU["name"], dict(reserved)) is organisation
        for entity in (person, organisation):
            assert not set(reserved) & set(entity.fields), entity.fields
        additional = [n for n in _graph(state) if n.get("additionalProperty")]
        assert additional == []


class TestTheCrateSaysWhatTheDepositStates:
    def test_the_tools_name_people_and_their_organisations_by_the_stated_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S-VHPS22 states an ORCID for every author and a ROR id for both organisations.
        The agent drafts each person and organisation by name, as the tools let it; ROR
        answers as recorded for those two ids, and stand-ins answer for the ORCID
        records, since no test asks a registry."""
        import responses

        from lookups import ror
        from lookups._http import reset_circuit_breaker, reset_host_throttle

        engine = _initialised(tmp_path)
        records = {
            "0009-0000-5074-6239": ("Nathalie", "Dierichs"),
            "0000-0001-7732-9371": ("Robin", "Peeters"),
        }
        _orcid(monkeypatch, records)
        monkeypatch.setattr(drafters, "fetch_ror_by_id", ror.fetch_ror_by_id)
        ror.fetch_ror_by_id.cache_clear()
        reset_circuit_breaker()
        reset_host_throttle()
        with responses.RequestsMock() as answers:
            for bare, recorded in (
                ("01cesdt21", "ror_rivm.json"),
                ("018906e22", "ror_erasmus_mc.json"),
            ):
                body = json.loads((FIXTURES / recorded).read_text(encoding="utf-8"))
                answers.get(f"https://api.ror.org/organizations/{bare}", json=body)
            engine.run_tool(
                "scaffold_isa_backbone",
                investigation={"name": "Investigation"},
                study={"name": "Study"},
                assay={"name": "Assay"},
            )
            for name, organisation in (
                ("Nathalie Dierichs", RIVM),
                ("Robin Peeters", ERASMUS_MC),
            ):
                person = engine.run_tool("draft_person", name=name, hints={})
                drafted = engine.run_tool(
                    "draft_organization", name=organisation["name"], hints={}
                )
                engine.run_tool(
                    "set_fields",
                    entity_id=person.entity_id,
                    fields={"affiliation": drafted.entity_id},
                )

        graph = _graph(engine.state)
        people = {n["name"]: n for n in _typed(graph, "Person")}
        organisations = {n["@id"]: n for n in _typed(graph, "Organization")}
        assert people["Nathalie Dierichs"]["@id"] == "https://orcid.org/0009-0000-5074-6239"
        assert people["Robin Peeters"]["@id"] == "https://orcid.org/0000-0001-7732-9371"
        assert _ids(people["Nathalie Dierichs"], "affiliation") == [RIVM["ror"]]
        assert _ids(people["Robin Peeters"], "affiliation") == [ERASMUS_MC["ror"]]
        assert organisations[RIVM["ror"]]["name"] == RIVM["name"]
        assert organisations[RIVM["ror"]]["url"] == "https://www.rivm.nl"
        assert organisations[ERASMUS_MC["ror"]]["url"] == "https://www.erasmusmc.nl"
        named = [
            n["@id"] for n in graph if str(n["@id"]).startswith(("#Person_", "#Organization_"))
        ]
        assert named == []


# What the S-VHPS17 record states for its contact person; her ORCID record names her
# Lenya of the family "de Brouwer".
LENYA = {"name": "Lenya de Brouwer", "orcid": "0009-0006-4058-5842"}


class TestASurnameParticleBelongsToTheFamilyName:
    """'Lenya de Brouwer' is Lenya of the de Brouwer family, as her ORCID record says.

    Taking the last word as the family name made her 'Lenya de' / 'Brouwer', and the
    check that an iD is this person's then cleared her own: the family name it
    compared, 'Brouwer', is not the record's 'de Brouwer' (S-VHPS17).
    """

    @pytest.mark.parametrize(
        ("name", "split"),
        [
            ("Lenya de Brouwer", ("Lenya", "de Brouwer")),
            ("Kitty van Summeren", ("Kitty", "van Summeren")),
            ("Jan van der Berg", ("Jan", "van der Berg")),
            ("A. de Vries", ("A.", "de Vries")),
            ("lenya de brouwer", ("lenya", "de brouwer")),
            ("Ada Lovelace", ("Ada", "Lovelace")),
            ("Fabian Marinus Wagenaars", ("Fabian Marinus", "Wagenaars")),
            ("Wagenaars, J.", ("J.", "Wagenaars")),
            ("Wagenaars", ("", "Wagenaars")),
        ],
    )
    def test_the_lowercase_words_before_the_surname_are_part_of_it(
        self, name: str, split: tuple[str, str]
    ) -> None:
        assert drafters.split_person_name(name) == split

    def test_the_orcid_the_deposit_states_for_her_is_confirmed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _orcid(monkeypatch, {LENYA["orcid"]: ("Lenya", "de Brouwer")})
        person = draft_person(_stating(LENYA), LENYA["name"], {})
        assert person.entity_id == f"https://orcid.org/{LENYA['orcid']}"
        names = (person.fields["givenName"], person.fields["familyName"])
        assert names == ("Lenya", "de Brouwer")

    def test_verifying_her_orcid_keeps_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from builder.tools import verification

        record = {"givenName": "Lenya", "familyName": "de Brouwer"}
        monkeypatch.setattr(
            verification, "lookup_orcid", lambda orcid_id: {"found": True, "data": record}
        )
        state = CrateState()
        person = draft_person(state, LENYA["name"], {"orcid": LENYA["orcid"]})
        result = verification.verify_identifier(state, person.entity_id, "orcid")
        assert result["verified"] is True
        assert person.fields["orcid"] == LENYA["orcid"]


class TestTheDatasetSAuthorsAreThePeopleItsRecordStates:
    """S-VHPS26's record names one author, and its crate named six: every Person became
    an author of the dataset, the co-authors of the article it cites too."""

    def test_a_cited_article_s_co_author_is_not_an_author_of_the_dataset(self) -> None:
        state = CrateState()
        state.metadata.people = [
            {"name": "Fabian Wagenaars", "orcid": "0000-0003-4766-7358"},
            {"name": "Conny van Oostrom", "email": "conny.van.oostrom@rivm.nl"},
        ]
        for entity_id, fields in (
            # His ORCID record names him otherwise: the iD is what makes him the one stated.
            ("person_wagenaars", {"name": "F.M.A. Wagenaars", "orcid": "0000-0003-4766-7358"}),
            ("person_van_oostrom", {"name": "Conny van Oostrom"}),
            ("person_hamers", {"name": "Timo Hamers", "orcid": "0000-0002-5733-3290"}),
        ):
            state.add_entity(Entity(entity_id=entity_id, type="Person", fields=fields))
        article = {"name": "Two novel in vitro assays", "author": ["person_wagenaars", "person_hamers"]}
        state.add_entity(Entity(entity_id="pub_oatp1c1", type="Publication", fields=article))

        graph = _graph(state)
        people = {n["name"]: n["@id"] for n in _typed(graph, "Person")}
        root = next(n for n in graph if n["@id"] == "./")
        stated = {people["F.M.A. Wagenaars"], people["Conny van Oostrom"]}
        assert set(_ids(root, "author")) == stated
        cited = next(n for n in graph if n.get("@type") == "ScholarlyArticle")
        assert people["Timo Hamers"] in _ids(cited, "author")
