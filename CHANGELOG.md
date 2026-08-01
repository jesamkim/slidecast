# Changelog

All notable changes to Slidecast are documented here.
Versioning follows [Semantic Versioning](https://semver.org/).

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
