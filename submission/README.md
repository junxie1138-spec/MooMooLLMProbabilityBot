# Submission bundle

This folder holds the evidence and deck that accompany the code package. The
top-level [SUBMISSION.md](../SUBMISSION.md) is the judge-facing index.

```
submission/
  README.md                 this file
  evidence/
    summary.md              digest-by-digest reading and trade detail
    digests/                five weekly digests (2026-10-30 .. 2026-11-27)
    screenshots/            desktop screenshots of the demo report
  deck/
    README.md               where the presentation deck goes
```

The demo-site source is the repository-root `page/` folder; its zips and the
code zip are built into the gitignored `dist/`. The QCA skill upload bundle is
`qoder-agents/dist/qca-agent-skills.zip`.

## Final upload checklist

1. Copy the presentation deck into `submission/deck/` as
   `3HornedBull-deck.pdf` (and `.pptx` if available).
2. Build the code zip from the repository root:

   ```bash
   mkdir -p dist
   zip -r -X dist/3HornedBull-submission-2026-11-30.zip . \
     -x ".git/*" ".venv/*" ".uv/*" ".pytest_cache/*" \
        "__pycache__/*" "*/__pycache__/*" "*.pyc" \
        "data/*" "page/*" "graphify-out/*" "dist/*" \
        "config/secrets.yaml" ".DS_Store" "*/.DS_Store"
   ```

3. Build the demo-site zip separately (it is 30+ MB and mostly images; the
   gitignored `page/shots/` QA screenshots are excluded):

   ```bash
   (cd page && zip -r -X ../dist/3HornedBull-demo-site-2026-11-30.zip . \
     -x ".taste-skill/*" "shots/*" ".DS_Store" "*/.DS_Store")
   ```

4. Verify the code zip from a clean directory:

   ```bash
   cd /tmp && rm -rf pkg-check && mkdir pkg-check && cd pkg-check
   unzip -q /path/to/3HornedBull-submission-2026-11-30.zip
   uv sync
   uv run pytest -m 'not slow'
   uv run python -m moomoo_bot.runtime --help
   ```

The evidence store (`data/evidence.sqlite3`) is intentionally not shipped: it is
operator-local, gitignored, and contains broker account state. The digests in
`submission/evidence/digests/` are the exported decision and P&L log.
