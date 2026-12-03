# D19: A collection record is generated from the crate

A repository record that describes a crate (a BioStudies PageTab record) is written from the
crate, never typed. One generic writer (`builder/writers/pagetab.py`) reads a mapping per
collection (`profiles/pagetab/<collection>.yaml`): each attribute's name and the SPARQL query that
finds its value in the crate. Everything about a collection lives in its mapping.

**Why.** Hand-written records drift from the crate they describe, and a curator types what the crate
already states. A query over the crate's RDF reads its meaning, not its JSON layout, so the builder
can rearrange its JSON without touching the mapping; a change to the crate's vocabulary is a change
to a query in YAML. Another collection is another mapping file, not new code.

**What it requires.**

- A value the crate does not state is left out. The writer never fills, guesses or defaults.
- A record names only the block types, attributes and qualifiers its collection's template uses
  (the mapping names the template); a mapping that strays stops the writer.
- The crate is read offline, with the bundled RO-Crate contexts.
- What the record needs and the crate lacks (a collection's own tags) goes into the crate, not into
  the mapping as a constant.
