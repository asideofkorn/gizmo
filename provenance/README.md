# Initial import provenance

`initial-export-manifest.json` records SHA-256 digests for the 91 reviewed files
in the clean dev8 export before repository onboarding edits. The original export
passed its allowlist and private-data inspection. No prior Git history or
workspace data was imported.

Repository onboarding adds contributor instructions and the work-pilot guide,
and adapts README, ignore rules and CI. The historical manifest therefore does
not attest to the current tree. Git commits and CI record subsequent changes.
Do not overwrite the import manifest to make a modified tree look unchanged.

Runtime source and fictional fixtures were copied unchanged from the export.
Native model experiments and real work-account connector acceptance remain
separate from synthetic package validation.
