# Issue tracker: Local Markdown

- Keep each feature in `.scratch/<feature-slug>/`, with its spec in `spec.md`.
- Keep one implementation ticket per file in `issues/<NN>-<slug>.md`, starting at `01`.
- Record the ticket status near the top as `Status:` and append discussion under `## Comments`.
- Publishing a spec or ticket means writing a local file. Read tickets by path or by number within the feature.
- For wayfinding, use `map.md` in the same feature directory. Record dependencies
  as `Blocked by: NN, NN`. Mark tickets `claimed` before starting and `resolved`
  after adding the result under `## Answer`.
