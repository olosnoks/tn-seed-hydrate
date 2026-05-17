# tn-seed-hydrate

Tennessee Secretary of State (SOS) business ETL pipeline.

- `seed_tn/`: brute-force TN SOS control numbers to build an initial dataset of all entities.
- `hydrate/`: enrich TN (and later multi-state) entities using external data sources.

This repo mirrors the working `seed-hydrate` design but targets Tennessee and uses control-number iteration rather than prefix search.
