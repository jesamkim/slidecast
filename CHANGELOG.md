# Changelog

All notable changes to Slidecast are documented here.
Versioning follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Decks built by the 3d-slide skill (three.js/WebGL) now register and play
  like html-slide decks. The thumbnail Lambda detects them, renders with
  SwiftShader through the runtime's `?capture` + `Deck.seek` API, and
  writes the cover (first scene, fully built) and a PDF with one page per
  beat (one per scene past 40 beats, at most 60 pages), keeping the text
  layer and link annotations. Network access is refused while rendering.
- The upload skill and `scripts/patch-decks-nav.py` add the viewer's
  postMessage nav bridge to 3d-slide builds that predate the runtime's
  native bridge (appended at the end of the document).

### Fixed
- Creating a group with a non-Latin name (e.g. Korean) failed: group ids
  came from the filename slugifier, so every such name became `deck` and
  collided (409). Groups are now unique by name; ids stay readable ASCII
  slugs when free and get a random suffix otherwise. Applies to the web
  API and the upload skill's `--group` / `--new-group`.
- The upload skill registers the version as pending before uploading the
  HTML, as the web API does; previously the thumbnail Lambda could run
  first, drop the thumbnail and skip the PDF. An existing deck keeps its
  current version until the new HTML is stored, and a local thumbnail
  failure is now a warning.
- PDF link capture no longer fails on SVG `<a>` elements.
- `lambdas/thumbnail/Dockerfile` installs `reportlab` (the PDF text layer
  needs it; the published image already had it).

## [1.2.1] - 2026-08-02

### Added
- The Slidecast wordmark on the login screen now has a looping gradient
  sweep animation (accent hues panning continuously across the text).
  Disabled under `prefers-reduced-motion`.

## [1.2.0] - 2026-08-01

### Added
- Downloaded PDFs now carry an invisible text layer on top of the
  pixel-identical screenshot pages: text is selectable, searchable, and
  copyable (Korean included via a CID font with ToUnicode mapping), while
  clickable link annotations are preserved. Hidden content (clipped,
  transparent, off-stage) is excluded from the layer, and wrapped
  paragraphs keep per-line selection coordinates.
- The gallery footer shows the running app version (injected at build
  time from `viewer/package.json`).

### Performance
- Gallery first load no longer scales with deck count: the list API
  returns per-deck summaries (single presigned thumbnail, `pdfReady`,
  `versionCount`) and reads shared-deck view counts with one BatchGetItem.
- The SPA paints instantly from a 10-minute sessionStorage cache
  (default scope only) and revalidates in the background; card thumbnails
  load lazily with an automatic one-shot re-mint when a presigned URL
  expires.

### Fixed
- PDF download button now reflects generation state: disabled while the
  renderer is still producing the PDF and enabled automatically via a
  bounded-backoff poll when it completes.
- Deck-list responses are guarded by a newest-ticket + on-screen-scope
  commit check (issued stale-scope requests are refused outright), closing
  races where a late response could show the wrong deck set — including
  the archived view briefly exposing active decks.

## [1.1.0] - 2026-08-01

### Security
- Private deck objects (`/slides/*`, `/thumbnails/*`, `/pdfs/*`) are no longer
  served directly through CloudFront. The SPA rewrite function returns 403 for
  those prefixes; authenticated clients receive short-lived presigned S3 URLs
  from the JWT-protected API instead. Public share snapshots (`/public/*`)
  are unaffected.
- Thumbnail renderer Lambda (which executes untrusted deck HTML in Chromium)
  now runs with least privilege: read on `slides/*`, put/delete on derived
  artifact prefixes only, and DynamoDB GetItem/UpdateItem only.

### Added
- `GET /api/decks/{id}/play` — returns a presigned URL for deck playback
  (GET-only route).
- Deck list/detail/resolve responses now carry presigned `thumbUrl` fields.

### Fixed
- Lost updates on the deck item: all deck mutations converted from whole-item
  writes to conditional per-field `UpdateItem`; pending versions are created
  with an atomic `list_append` guarded on `currentVersion`.
- Share/unshare races: token install precedes the snapshot copy and is
  guarded, a post-copy ownership re-check revokes late copies, unshare uses a
  strongly consistent read and clears the deck pointer first, and copy-failure
  compensation clears the token before best-effort cleanup.
- A hard-deleted deck can no longer be resurrected by an in-flight thumbnail
  render; the renderer compensates by deleting artifacts it wrote after the
  delete.
- Thumbnail Lambda timeout raised 120s -> 300s so long decks (28+ slides)
  finish PDF generation.
- Version-menu thumbnails are re-signed on open so they do not expire after
  15 minutes of gallery idle time.

## [1.0.0] - 2026-07-25

Initial public release: serverless HTML slide gallery (S3 + DynamoDB +
CloudFront + Cognito), versioned uploads, thumbnails and link-preserving PDF
export, public share links with view tracking, groups and aliases.
