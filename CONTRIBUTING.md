# Contributing

## Checks

CI (`.github/workflows/ci.yml`) runs on every PR and push to `master`.
Branch protection requires the single stable **`CI Gate`** check to be green
before merge. Merges are manual (squash) once CI is green and reviews are read.

Run them locally before pushing:

    npm test

Note: `test/pi-integration.test.mjs` loads a globally installed Pi
(`npm i -g @earendil-works/pi-coding-agent @earendil-works/pi-ai`).
Without it that one file fails to load; the rest of the suite still runs.
