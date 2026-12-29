# thump Handoff

- This project publishes a GHCR container. The PyPI project named `thump` is
  unrelated and must not be modified.
- Scheduled and manual CI verify builds only. Publishing and signing stay push-only.
- thump ships as tagged releases (Bisina, 2026-12-29). Users and Thump Cloud's
  connectors get a change only once it is released: see "Releasing" in README.md.
  Every change that users can notice adds a line under `[Unreleased]` in
  CHANGELOG.md. Thump Cloud uses a release, never a commit in between.
