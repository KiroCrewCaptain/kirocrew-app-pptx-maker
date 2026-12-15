# Attribution

## Original app

**PPTX Maker** was written by **sktok**, as a standalone KiroCrew-family app
(`app-pptx-maker`, MIT-0). This directory is that app ported into the KiroCrew
open-source repository as a first-party builtin. The design is the original
author's: the Spec / Vibe / Style agent split, the deck-plus-library studio
layout, the animated SVG slide preview, the tabbed deliverable viewer that
follows whichever artifact the agent just wrote, and the style-versus-template
distinction all come from the upstream app.

What changed in the port is the plumbing, not the product:

- the standalone HTTP backend became in-gateway aiohttp routes under
  `/api/apps/pptx-maker/*`;
- the hand-written ESM UI became a normal React + TypeScript page using the
  dashboard's shared components and i18n catalog;
- the install-time patch of the engine's own prompt file was dropped in favour of
  an app-owned prompt resource, so the engine checkout stays unmodified.

`"author": "sktok"` in `app.json` reflects the original authorship and should
stay as it is.

## Presentation engine

Slide composition and `.pptx` writing are done by
[**spec-driven-presentation-maker**](https://github.com/aws-samples/sample-spec-driven-presentation-maker),
a public open-source project (AWS Samples, MIT-0). It is **not** vendored into
this repository: it is downloaded as a sha256-pinned source tarball into the app's
data directory on first use, unmodified, and driven through its own documented MCP
tools and Python API. The pin lives in `backend/engine_source.py`
(`ENGINE_TAG` / `ENGINE_COMMIT` / `ENGINE_TARBALL_SHA256` / `ENGINE_LOCK_SHA256`,
bumped together), which is the single place an engine upgrade is made.
`ENGINE_PYTHON_VERSION` alongside them records the compatible CPython version
(3.12), reviewed with each engine upgrade. Provisioning reuses the gateway's
interpreter by path when it matches, otherwise asks uv for CPython 3.12 under
the existing Python download policy. Editable installs use the engine venv's
own interpreter.

The engine's two icon scripts (`sdpm/scripts/download_aws_icons.py` and
`download_material_icons.py`), the installer they wrap
(`sdpm/sdpm/knowledge/assets/download.py`) and the two package `__init__.py`
files on its import path, all MIT-0, are copied byte for byte from the pinned
commit into `tests/fixtures/engine-scripts/`, as test fixtures only: the setup
runs the installed engine's own copies, and the tests run these to prove the
fixed snippets in `backend/icon_packs.py` still fit them. The two modules the
installer imports and the tests do not need (`sdpm.config` and the
`sdpm.knowledge.assets` package) are stand-ins written for the tests, in
`tests/fixtures/engine-stubs/`, not copies. An engine upgrade updates the
fixtures with the pin.

## Icon sets

The engine's icon installer names two icon sets, each pinned by sha256 and size in
`backend/icon_packs.py`:

- Google's Material Symbols ship in this repository, in
  `bundled/material-symbols/`. The archive is the `@material-symbols/svg-400`
  0.49.0 package as the `marella/material-symbols` project published it, byte for
  byte, under the Apache License 2.0. Its `LICENSE` and a `NOTICE` saying where it
  came from sit beside it.
- The AWS Architecture Icons are not redistributed here. The setup downloads them
  from AWS's own host (`d1.awsstatic.com`), under AWS's terms for those icons. The
  zip carries no license, and AWS offers the set for drawing architecture diagrams
  with no grant to redistribute it.
