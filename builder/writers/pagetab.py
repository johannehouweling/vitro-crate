"""Write a BioStudies PageTab record from a crate's metadata.

The record is generated, never typed: a collection's mapping file
(``profiles/pagetab/<collection>.yaml``) names each PageTab attribute and the
SPARQL query that finds its value in the crate. This module knows only
PageTab's shape; everything about a collection is in its mapping, so a change
to the crate's schema is a change to a query there, and another collection is
another file. The mapping's header documents its keys.

PageTab's own rules hold for every collection:

- an attribute has a name and a value; one the crate does not state (an empty
  or unbound value) is left out, never filled in;
- a block with no attributes left is dropped;
- a reference names the accno of a block in the same record, or is dropped.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from rdflib import Graph, URIRef
from rdflib.term import Identifier

from profiles.validator import bundled_context

logger = logging.getLogger(__name__)

MAPPINGS = Path(__file__).resolve().parents[2] / "profiles" / "pagetab"
VHP4SAFETY = MAPPINGS / "vhp4safety.yaml"

# Relative @ids resolve against this. A crate states no base of its own, and
# .invalid never resolves (RFC 2606); urljoin does not join an arcp: base.
BASE = "https://crate.invalid/"

Row = dict[str, Identifier]
Select = Callable[..., list[Row]]


def pagetab_from_crate(metadata: dict[str, Any], mapping: Path = VHP4SAFETY) -> dict[str, Any]:
    """Return the PageTab record a mapping writes for a crate's metadata document."""
    spec = yaml.safe_load(Path(mapping).read_text(encoding="utf-8"))
    graph, root = _crate_graph(metadata)
    header = "".join(f"PREFIX {name}: <{iri}>\n" for name, iri in spec["prefixes"].items())

    def select(query: str, **bound: Identifier) -> list[Row]:
        result = graph.query(header + query, initBindings={"root": root, **bound})
        return [row.asdict() for row in result]

    this: Row = {"this": root}
    record = _block(spec["submission"], this, select)
    section = _block(spec["section"], this, select)
    if "links" in spec["section"]:
        links = _links(spec["section"]["links"], select)
        if links:
            section["links"] = links
    record["section"] = section
    _drop_dangling_references(record)
    strays = names_outside_template(record, Path(mapping).parent / spec["template"])
    if strays:
        raise ValueError(
            f"{Path(mapping).name} writes names its template does not use: {', '.join(strays)}"
        )
    return record


def dumps(record: dict[str, Any]) -> str:
    """The record in the JSON layout every BioStudies record of the collection uses.

    The same layout as ``bsmeta.py``'s ``dumps``, so a generated record diffs
    cleanly against a hand-written one.
    """
    return json.dumps(record, indent=2, separators=(",", " : "), ensure_ascii=False) + "\n"


def names_outside_template(record: dict[str, Any], template: Path) -> list[str]:
    """The block types, attribute and qualifier names the record uses but the template does not.

    A collection's template is its convention: the record may leave parts out but
    names nothing new. A qualifier may be any qualifier the template uses somewhere
    (the hand-written records give a ``URL`` to more attributes than it does).
    """
    allowed = _names(json.loads(template.read_text(encoding="utf-8")))
    qualifiers = {name for kind, *rest in allowed if kind == "valqual" for name in rest[-1:]}
    strays = []
    for kind, *rest in sorted(_names(record)):
        if kind == "valqual":
            if rest[-1] not in qualifiers:
                strays.append(" / ".join(rest))
        elif (kind, *rest) not in allowed:
            strays.append(" / ".join(rest))
    return strays


def _names(record: dict[str, Any]) -> set[tuple[str, ...]]:
    """Every (kind, block type, name…) a PageTab document uses."""
    names: set[tuple[str, ...]] = set()

    def walk(block: dict[str, Any]) -> None:
        names.add(("type", block["type"]))
        for attribute in block.get("attributes", []):
            names.add(("attribute", block["type"], attribute["name"]))
            for qualifier in attribute.get("valqual", []):
                names.add(("valqual", block["type"], attribute["name"], qualifier["name"]))
        for link in block.get("links", []):
            for attribute in link.get("attributes", []):
                names.add(("attribute", "link", attribute["name"]))
        for sub in block.get("subsections", []):
            for each in sub if isinstance(sub, list) else [sub]:
                walk(each)

    walk(record)
    walk(record["section"])
    return names


def _crate_graph(metadata: dict[str, Any]) -> tuple[Graph, URIRef]:
    """The crate as RDF, read offline, and its root dataset."""
    document = dict(metadata)
    contexts = document.get("@context", [])
    contexts = contexts if isinstance(contexts, list) else [contexts]
    resolved = []
    for context in contexts:
        if isinstance(context, str):
            bundled = bundled_context(context)
            if bundled is None:
                raise ValueError(f"no bundled copy of the context {context}; read offline only")
            context = bundled["@context"]
        resolved.append(context)
    document["@context"] = resolved
    graph = Graph().parse(data=json.dumps(document), format="json-ld", base=BASE)
    root = graph.value(URIRef(BASE + "ro-crate-metadata.json"), URIRef("http://schema.org/about"))
    if not isinstance(root, URIRef):
        raise ValueError("the crate's metadata descriptor names no root dataset")
    return graph, root


def _block(spec: dict[str, Any], row: Row, select: Select) -> dict[str, Any]:
    """One block written from its row: accno, type, attributes, subsections."""
    block: dict[str, Any] = {}
    accno = _values(spec["accno"], row, select) if "accno" in spec else []
    if accno:
        block["accno"] = accno[0][0]
    block["type"] = spec["type"]
    block["attributes"] = [
        a for item in spec.get("attributes", []) for a in _attributes(item, row, select)
    ]
    subsections = [b for kind in spec.get("subsections", []) for b in _blocks(kind, select)]
    if subsections:
        block["subsections"] = subsections
    return block


def _blocks(spec: dict[str, Any], select: Select) -> list[dict[str, Any]]:
    """One block per row of the kind's query; a block left without attributes is dropped."""
    blocks = [_block(spec, row, select) for row in select(spec["rows"])]
    return [b for b in blocks if b["attributes"]]


def _attributes(spec: dict[str, Any], row: Row, select: Select) -> list[dict[str, Any]]:
    """The attributes one mapping entry writes: one per value the crate states."""
    attributes = []
    for value, source in _values(spec, row, select):
        attribute: dict[str, Any] = {"name": spec["name"], "value": value}
        valqual = [
            {"name": name, "value": qualifier}
            for name, text in spec.get("valqual", {}).items()
            if (qualifier := _text(text, source))
        ]
        if valqual:
            attribute["valqual"] = valqual
        if spec.get("reference"):
            attribute["reference"] = True
        attributes.append(attribute)
    return attributes


def _values(spec: Any, row: Row, select: Select) -> list[tuple[str, Row]]:
    """Each stated value of an entry with the row it came from, in order, once."""
    if isinstance(spec, dict) and "query" in spec:
        # The block's columns stay in reach of the qualifiers.
        found = [{**row, **r} for r in select(spec["query"], this=row["this"])]
        pairs = [(_text("?value", r), r) for r in found]
    else:
        text = spec["value"] if isinstance(spec, dict) else spec
        pairs = [(_text(text, row), row)]
    seen: set[str] = set()
    stated = []
    for value, source in pairs:
        if value and value not in seen:
            seen.add(value)
            stated.append((value, source))
    return stated


def _links(spec: dict[str, Any], select: Select) -> list[dict[str, Any]]:
    """The section's links: one per row, with its own attributes."""
    links = []
    for row in select(spec["rows"]):
        url = _text(spec["url"], row)
        if url:
            attributes = [
                a for item in spec.get("attributes", []) for a in _attributes(item, row, select)
            ]
            links.append({"url": url, "attributes": attributes})
    return links


def _text(text: Any, row: Row) -> str:
    """A fixed text, or the value of a ``?column`` in the row ("" when unbound)."""
    if isinstance(text, str) and text.startswith("?"):
        value = row.get(text[1:])
        return "" if value is None else str(value)
    return str(text)


def _drop_dangling_references(record: dict[str, Any]) -> None:
    """Remove a reference to an accno no block in the record carries."""
    blocks = [record["section"]]
    for block in blocks:
        blocks.extend(block.get("subsections", []))
    known = {b["accno"] for b in blocks if "accno" in b}
    for block in blocks:
        kept = []
        for attribute in block["attributes"]:
            if attribute.get("reference") and attribute["value"] not in known:
                logger.warning(
                    "PageTab: %s refers to %s, which no block carries",
                    block["type"],
                    attribute["value"],
                )
                continue
            kept.append(attribute)
        block["attributes"] = kept
