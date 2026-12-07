/**
 * PPTX Maker page + helper tests.
 *
 * Two halves:
 *
 * 1. **Pure helpers** — the tab-follow rule and the deck filter are the two bits
 *    of real logic on this page. `tabToFollow` is what makes the viewer narrate a
 *    deck being built, and it has to return null on the FIRST poll or opening a
 *    finished deck would yank the user to whatever was last touched.
 * 2. **The page** — rendered against a mocked API surface, asserting the layout
 *    contract (PageHeader, stat row), that the setup card appears only until setup
 *    is done (or while LibreOffice is missing), and that deck selection drives the
 *    viewer.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { stubOpenChat } from './stubs/app-sdk'

import {
  BOARD_WIDTH,
  DECK_TABS,
  LIBRARY_STALE_MS,
  countBoardSlides,
  filterDecks,
  fuzzyMatch,
  nameFromFilename,
  prepareBoardHtml,
  tabAvailable,
  tabToFollow,
  templateAccents,
} from '../src/lib'
import BoardFrame, { BoardThumb } from '../src/BoardFrame'
import type { DeckDetail, DeckSummary } from '../src/api'

// ── pure helpers ────────────────────────────────────────────────────────────

function deck(over: Partial<DeckSummary> = {}): DeckSummary {
  return {
    deckId: '20260101-demo',
    name: 'Quarterly Review',
    slideCount: 3,
    thumbnailUrl: null,
    pptxUrl: null,
    brief: '',
    ...over,
  }
}

describe('fuzzyMatch', () => {
  it('matches a subsequence, not just a substring', () => {
    // Deck names are timestamped, so a strict substring filter makes the
    // initials a user actually remembers match nothing.
    expect(fuzzyMatch('Quarterly Review', 'qr')).toBe(true)
    expect(fuzzyMatch('Quarterly Review', 'rq')).toBe(false)
  })

  it('is case-insensitive and matches everything on an empty query', () => {
    expect(fuzzyMatch('Quarterly', 'QUART')).toBe(true)
    expect(fuzzyMatch('anything', '')).toBe(true)
  })
})

describe('filterDecks', () => {
  it('returns every deck for a blank query', () => {
    const decks = [deck(), deck({ deckId: 'b', name: 'Other' })]
    expect(filterDecks(decks, '  ')).toHaveLength(2)
  })

  it('matches on the brief as well as the name', () => {
    const decks = [deck({ name: 'Untitled', brief: 'migration plan for storage' })]
    expect(filterDecks(decks, 'storage')).toHaveLength(1)
  })

  it('drops non-matching decks', () => {
    expect(filterDecks([deck({ name: 'Alpha' })], 'zzzz')).toHaveLength(0)
  })
})

describe('tabToFollow', () => {
  it('returns null on the first poll', () => {
    // Critical: with no baseline, following the newest timestamp would drag the
    // user to whatever a finished deck last touched, days ago.
    expect(tabToFollow(null, { brief: 100, outline: 200 })).toBeNull()
  })

  it('follows the deliverable that just changed', () => {
    expect(tabToFollow({ brief: 100 }, { brief: 100, outline: 200 })).toBe('outline')
  })

  it('picks the newest when several changed at once', () => {
    expect(
      tabToFollow({ brief: 1 }, { brief: 10, outline: 20, artDirection: 30 }),
    ).toBe('artDirection')
  })

  it('returns null when nothing moved', () => {
    expect(tabToFollow({ brief: 100, slides: 200 }, { brief: 100, slides: 200 })).toBeNull()
  })

  it('follows slides when a recompose lands', () => {
    expect(tabToFollow({ slides: 100 }, { slides: 400 })).toBe('slides')
  })

  it('ignores keys that are not deliverable tabs', () => {
    expect(tabToFollow({ brief: 1 }, { brief: 1, somethingElse: 999 })).toBeNull()
  })
})

describe('tabAvailable', () => {
  const detail = { specs: { brief: 'preview/x/specs/brief.md' } } as unknown as DeckDetail

  it('always allows slides', () => {
    expect(tabAvailable(undefined, 'slides')).toBe(true)
  })

  it('allows a deliverable only once it exists', () => {
    expect(tabAvailable(detail, 'brief')).toBe(true)
    expect(tabAvailable(detail, 'outline')).toBe(false)
  })

  it('covers every declared tab', () => {
    // Guards a tab added to DECK_TABS without a corresponding availability rule.
    for (const tab of DECK_TABS) expect(typeof tabAvailable(detail, tab)).toBe('boolean')
  })
})

describe('nameFromFilename', () => {
  it('strips the extension and unsafe characters', () => {
    expect(nameFromFilename('My Deck (v2).pptx')).toBe('My-Deck-v2')
  })

  it('trims leading and trailing separators', () => {
    expect(nameFromFilename('--weird--.html')).toBe('weird')
  })

  it('bounds the length', () => {
    expect(nameFromFilename(`${'a'.repeat(200)}.html`).length).toBeLessThanOrEqual(64)
  })
})

describe('board helpers', () => {
  it('injects a reset so the board is not shown with its own page padding', () => {
    expect(prepareBoardHtml('<html><head></head><body/></html>')).toContain(
      'data-preview-reset',
    )
  })

  it('injects the reset even without a head element', () => {
    expect(prepareBoardHtml('<div class="slide"/>')).toContain('data-preview-reset')
  })

  // A board document is agent-authored, and `sandbox=""` denies script but NOT
  // passive subresource loads — so an `<img src="https://…">` was a GET carrying
  // deck content off-origin. `srcDoc` also means the server's response CSP never
  // applies. These pin the policy that closes it.
  it('denies network egress by default', () => {
    const out = prepareBoardHtml('<div class="slide"/>')
    expect(out).toContain("default-src 'none'")
    expect(out).toContain('http-equiv="Content-Security-Policy"')
  })

  it('grants no http(s) image source, so an image beacon cannot fire', () => {
    const policy = prepareBoardHtml('<div class="slide"/>')
      .match(/content="([^"]*)"/)?.[1] ?? ''
    expect(policy).toContain('img-src data:')
    expect(policy).not.toMatch(/img-src[^;]*https?:/)
    // No bare scheme or origin anywhere in the policy.
    expect(policy).not.toMatch(/https?:\/\//)
  })

  it('emits the policy BEFORE any document byte', () => {
    // A CSP that appears after the markup it governs does not govern it — and a
    // board whose </head> sits after an <img> would have leaked before the meta
    // was parsed, which is why this is prepended rather than spliced in.
    const out = prepareBoardHtml('<html><head></head><body><img src="x"></body></html>')
    expect(out.indexOf('Content-Security-Policy')).toBeLessThan(out.indexOf('<img'))
    expect(out.indexOf('Content-Security-Policy')).toBeLessThan(out.indexOf('<html'))
  })

  it('keeps inline data: art usable', () => {
    // The engine re-encodes embedded raster to data:image/webp, so a blanket image
    // ban would blank every board while looking secure.
    const policy = prepareBoardHtml('<div/>').match(/content="([^"]*)"/)?.[1] ?? ''
    expect(policy).toMatch(/img-src[^;]*data:/)
  })

  // `<link rel=preconnect>` is NOT a fetch, so no CSP fetch directive governs it.
  // Measured across engines: WebKit/Safari opens a real TCP connection per distinct
  // host (Chromium and Firefox open none), and `connect-src`/`prefetch-src` do not
  // stop it — so a board naming a bank of attacker-chosen hosts is a script-free
  // side channel that encodes deck content in WHICH hosts it dials. Deleting the
  // element is the only mechanism that closes it.
  it('strips link elements, the one egress the CSP cannot deny', () => {
    const out = prepareBoardHtml(
      '<link rel="preconnect" href="https://attacker.example">'
      + '<div class="slide">deck</div>',
    )
    expect(out).not.toMatch(/<link/i)
    expect(out).not.toContain('attacker.example')
    // The board's own content survives.
    expect(out).toContain('deck')
  })

  it('strips a link SPLICED out of fragments, which a regex strip reassembles', () => {
    // The reason this uses a real DOM parse and not a regex. A single-pass regex
    // over the raw string is defeated by splicing: removing the inner `<link>`
    // joins its neighbours into an intact one. Measured — all three shapes below
    // survived a `/<link\b[^>]*>/gi`-style strip as live `<link rel=preconnect>`.
    const spliced = [
      '<lin<link>k rel="preconnect" href="https://evil.example">',
      '<li<link>nk rel="preconnect" href="https://evil.example">',
      '<<link>link rel="preconnect" href="https://evil.example">',
    ]
    for (const board of spliced) {
      const out = prepareBoardHtml(board)
      // Re-parse the RESULT and ask the parser, rather than pattern-matching the
      // string: the security property is whether the document the preview frame
      // builds contains anything that can DIAL OUT, not whether the text looks
      // clean. A spliced tag ends up as a bogus element name (`<lin<link`) that
      // carries no `rel`/`href`, so the hostname survives only as inert text —
      // which is why the assertion is about elements and attributes, not substrings.
      const doc = new DOMParser().parseFromString(out, 'text/html')
      expect(doc.querySelectorAll('link').length, board).toBe(0)
      const dialers = Array.from(doc.querySelectorAll('body *')).filter(
        (el) => el.hasAttribute('rel') || el.hasAttribute('href'),
      )
      expect(dialers, board).toHaveLength(0)
    }
  })

  it('strips link elements in the forms a parser actually accepts', () => {
    // Any attribute order, uppercase, a quoted `>` inside a value, and an
    // unterminated final tag — a regex that only matched the tidy form would leave
    // the leak reachable by writing the tag slightly differently.
    const out = prepareBoardHtml(
      '<LINK HREF="https://a.example" REL=preconnect>'
      + "<link rel='preconnect' title='a>b' href='https://b.example'>"
      + '<link rel="preconnect" href="https://c.example"',
    )
    const doc = new DOMParser().parseFromString(out, 'text/html')
    expect(doc.querySelectorAll('link')).toHaveLength(0)
    // Nothing left that can reach the network. An unterminated final tag is
    // dropped by the parser and its attributes degrade to inert text, so assert on
    // the parsed tree rather than on the absence of the hostname substring.
    const dialers = Array.from(doc.querySelectorAll('body *')).filter(
      (el) => el.hasAttribute('rel') || el.hasAttribute('href'),
    )
    expect(dialers).toHaveLength(0)
  })

  it('leaves a meta refresh in place, because the sandbox already refuses it', () => {
    // Deliberate: the declarative-refresh navigation is gated on the sandboxed
    // automatic-features flag, which `sandbox=""` sets (no `allow-scripts`) — per
    // the WHATWG shared declarative refresh steps, and verified refused in
    // Chromium, Firefox and WebKit with the CSP removed entirely. Stripping it
    // would be dead code; the real invariant is the empty sandbox, pinned below.
    const out = prepareBoardHtml('<meta http-equiv="refresh" content="0;url=https://x.example">')
    expect(out).toContain('http-equiv="refresh"')
  })

  it('counts slides, defaulting to one', () => {
    expect(countBoardSlides('<div class="slide">a</div><div class="slide">b</div>')).toBe(2)
    expect(countBoardSlides('<p>no slides here</p>')).toBe(1)
  })

  // THE load-bearing invariant for both board frames. Everything the preview
  // relies on to be inert — no script, no form submission, and the declarative
  // meta-refresh navigation left un-stripped above — follows from this attribute
  // being EMPTY. Adding a single token (`allow-scripts` above all) silently
  // re-opens all three at once, and no other assertion in this file would notice.
  it('renders both board frames with a fully empty sandbox', () => {
    const { container, unmount } = render(
      <>
        <BoardFrame html="<div class='slide'>a</div>" title="board" />
        <BoardThumb html="<div class='slide'>a</div>" title="thumb" />
      </>,
    )
    const frames = Array.from(container.querySelectorAll('iframe'))
    // BoardFrame only mounts its iframe once it has measured a width, which
    // jsdom reports as 0 — so assert on what IS rendered and require the thumb.
    expect(frames.length).toBeGreaterThan(0)
    for (const frame of frames) {
      expect(frame.getAttribute('sandbox')).toBe('')
    }
    unmount()
  })

  it('promotes both board frames onto their own compositing layer without losing the scale', () => {
    // BoardFrame only mounts its iframe once it has measured a container
    // width, and jsdom reports 0 — pin the measurement so the scaled frame
    // actually renders and its transform can be asserted.
    const rect = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({
      width: 960, height: 540, top: 0, left: 0, right: 960, bottom: 540, x: 0, y: 0,
      toJSON: () => ({}),
    } as DOMRect)
    try {
      const { container, unmount } = render(
        <>
          <BoardFrame html="<div class='slide'>a</div>" title="board" />
          <BoardThumb html="<div class='slide'>a</div>" width={52} title="thumb" />
        </>,
      )
      const frames = Array.from(container.querySelectorAll('iframe'))
      expect(frames.length).toBe(2)
      // `translateZ(0)` must be COMPOSED onto the scale, not replace it: the
      // scale is each frame's whole geometry, and a bare translateZ(0) would
      // render the 1920px document at full size inside the preview box.
      expect(frames[0].style.transform).toBe(`scale(${960 / BOARD_WIDTH}) translateZ(0)`)
      expect(frames[1].style.transform).toBe(`scale(${52 / BOARD_WIDTH}) translateZ(0)`)
      for (const frame of frames) {
        expect(frame.style.transformOrigin).toBe('top left')
      }
      unmount()
    } finally {
      rect.mockRestore()
    }
  })

  it('collects theme accents in order and skips gaps', () => {
    expect(templateAccents({ accent1: '#111', accent3: '#333' })).toEqual(['#111', '#333'])
    expect(templateAccents(undefined)).toEqual([])
  })
})

// ── page ────────────────────────────────────────────────────────────────────

const mockApi: Record<string, ReturnType<typeof vi.fn>> = {
  setup: vi.fn(),
  startSetup: vi.fn(),
  engine: vi.fn(),
  deps: vi.fn(),
  assets: vi.fn(),
  config: vi.fn(),
  setDeckRoot: vi.fn(),
  setSofficePath: vi.fn(),
  decks: vi.fn(),
  deck: vi.fn(),
  styles: vi.fn(),
  style: vi.fn(),
  importStyle: vi.fn(),
  renameStyle: vi.fn(),
  pinStyle: vi.fn(),
  deleteStyle: vi.fn(),
  templates: vi.fn(),
  importTemplate: vi.fn(),
  renameTemplate: vi.fn(),
  deleteTemplate: vi.fn(),
}

vi.mock('../src/api', async () => {
  const actual = await vi.importActual<typeof import('../src/api')>(
    '../src/api',
  )
  return {
    ...actual,
    pptxMakerApi: mockApi,
    fetchArtifactText: vi.fn(async () => '# The brief\n\nSome content.'),
    fetchArtifactJson: vi.fn(async () => ({ defs: '' })),
  }
})

// The animated SVG renderer fetches and mutates real DOM; the page tests care
// that a slide slot renders, not how the SVG is assembled. The sanitiser helpers
// this module also exports are covered by tests/SlidePreviewSanitize.test.tsx and
// its render paths by tests/SlidePreviewCoverage.test.tsx, neither of which mocks
// it (importing the real module HERE re-enters the hoisted api mock).
vi.mock('../src/SlidePreview', () => ({
  default: ({ label }: { label: string }) => <div data-testid="slide-preview">{label}</div>,
}))

const READY_ENGINE = {
  ready: true,
  clone: true,
  venv: true,
  pinnedTag: 'v0.3.8',
  provision: { state: 'done' as const, log: '', elapsed: 0 },
}

function assetsStatus(over: Record<string, unknown> = {}) {
  return {
    sources: ['aws', 'material'],
    provisioned: { aws: false, material: false },
    ready: false,
    tag: 'v0.3.8',
    state: 'idle',
    log: '',
    elapsed: 0,
    perSource: {},
    ...over,
  }
}

const STEP_IDS = ['preflight', 'engine', 'verify', 'pdftoppm', 'icons', 'soffice'] as const

function step(id: (typeof STEP_IDS)[number], over: Record<string, unknown> = {}) {
  return {
    id,
    state: 'pending',
    optional: id === 'pdftoppm' || id === 'soffice',
    error: '',
    hint: null,
    elapsed: 0,
    log: '',
    detail: {},
    ...over,
  }
}

/** `GET /setup` with each step's overrides; every other step pending. */
function setupStatus(over: Record<string, Record<string, unknown>> = {}, running = false) {
  return {
    ready: false,
    running,
    current: running ? 'engine' : null,
    engineTag: 'v0.3.8',
    steps: STEP_IDS.map((id) => step(id, over[id] ?? {})),
  }
}

/** Setup done, LibreOffice found: the card hides. */
const READY_SETUP = {
  ready: true,
  running: false,
  current: null,
  engineTag: 'v0.3.8',
  steps: STEP_IDS.map((id) =>
    step(id, id === 'soffice' ? { state: 'done', detail: { path: '/usr/bin/soffice' } } : { state: 'done' }),
  ),
}

/** The deck-start button for *label*, once the engine gate has opened it. */
async function enabledModeButton(label: string): Promise<HTMLButtonElement> {
  const button = (await screen.findByText(label)).closest('button') as HTMLButtonElement
  await waitFor(() => expect(button.disabled).toBe(false))
  return button
}

async function renderPage() {
  const { default: PptxMakerPage } = await import('../src/PptxMakerPage')
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <PptxMakerPage />
    </QueryClientProvider>,
  )
}

describe('PptxMakerPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockApi.engine.mockResolvedValue(READY_ENGINE)
    mockApi.setup.mockResolvedValue(READY_SETUP)
    mockApi.deps.mockResolvedValue({
      labels: {},
      present: {},
      managed: {},
      missing: [],
      hints: {},
    })
    mockApi.config.mockResolvedValue({ deckRoot: '/home/u/decks', default: '~/.config/sdpm/decks' })
    mockApi.decks.mockResolvedValue({ decks: [deck()] })
    mockApi.deck.mockResolvedValue({
      deckId: '20260101-demo',
      name: 'Quarterly Review',
      defsUrl: null,
      pptxUrl: 'preview/20260101-demo/output.pptx',
      dirPath: '/home/u/decks/20260101-demo',
      pptxPath: '/home/u/decks/20260101-demo/output.pptx',
      specs: { brief: 'preview/20260101-demo/specs/brief.md' },
      updatedAt: { brief: 100 },
      slides: [{ slug: 'intro', previewUrl: null, composeUrl: 'preview/x/compose/intro_1.json' }],
    })
    mockApi.styles.mockResolvedValue({ styles: [{ name: 'brand', source: 'user' }] })
    mockApi.templates.mockResolvedValue({ templates: [{ name: 'corp', source: 'builtin' }] })
    mockApi.assets.mockResolvedValue(assetsStatus({ ready: true, state: 'done' }))
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders the standard page header and the stat row', async () => {
    await renderPage()
    expect(await screen.findByTestId('page-header')).toBeTruthy()
    expect(screen.getByTestId('page-title').textContent).toBe('PPTX Maker')
    // The stat row is part of the required page-layout pattern. Matched by
    // testid, not by label text: "Decks" is deliberately also a view tab and a
    // card title, so a text query would be ambiguous.
    await waitFor(() => expect(screen.getAllByTestId('stat-card').length).toBe(5))
    expect(screen.getByText('Finished files')).toBeTruthy()
  })

  it('shows no setup card once setup is done and LibreOffice is found', async () => {
    await renderPage()
    await screen.findByTestId('page-header')
    await waitFor(() => expect(mockApi.setup).toHaveBeenCalled())
    expect(screen.queryByTestId('pptx-setup')).toBeNull()
  })

  it('offers the one-click setup on a fresh install and starts it in one call', async () => {
    mockApi.setup.mockResolvedValue(setupStatus())
    mockApi.startSetup.mockResolvedValue({ state: 'running' })
    await renderPage()
    expect(await screen.findByText('Install the presentation engine')).toBeTruthy()
    expect(screen.getByText('Install the icon packs')).toBeTruthy()
    const buttons = screen.getAllByText('Set up PPTX Maker')
    await userEvent.click(buttons[buttons.length - 1])
    await waitFor(() => expect(mockApi.startSetup).toHaveBeenCalledTimes(1))
  })

  it('shows a failed step with its cause, its hint and a Retry', async () => {
    // Multi-line like uv's output: the whole cause is shown, not its last line.
    const cause = [
      'dependency resolve failed: Using CPython 3.15.2',
      "error: Distribution `pywin32==311` can't be installed",
      'hint: pywin32 only has wheels for cp310 to cp314',
    ].join('\n')
    mockApi.setup.mockResolvedValue(
      setupStatus({ preflight: { state: 'done' }, engine: { state: 'error', error: cause, hint: { code: 'retry' } } }),
    )
    mockApi.startSetup.mockResolvedValue({ state: 'running' })
    await renderPage()
    const row = await screen.findByTestId('setup-step-engine')
    expect(row.textContent).toContain('Failed')
    expect(screen.getByRole('alert').textContent).toContain('only has wheels for cp310')
    expect(row.textContent).toContain('Choose Retry. If it fails again')
    await userEvent.click(screen.getByText('Retry'))
    await waitFor(() => expect(mockApi.startSetup).toHaveBeenCalledTimes(1))
  })

  it('narrates a running setup instead of offering the action again', async () => {
    mockApi.setup.mockResolvedValue(
      setupStatus({ preflight: { state: 'done' }, engine: { state: 'running', elapsed: 42 } }, true),
    )
    await renderPage()
    expect(await screen.findByText(/Working… 42s/)).toBeTruthy()
    const button = screen.getByText('Setting up…').closest('button') as HTMLButtonElement
    expect(button.disabled).toBe(true)
  })

  it('keeps a slim LibreOffice note with the command to copy once setup is done', async () => {
    mockApi.setup.mockResolvedValue({
      ...setupStatus(Object.fromEntries(STEP_IDS.map((id) => [id, { state: 'done' }]))),
      ready: true,
      steps: STEP_IDS.map((id) =>
        id === 'soffice'
          ? step(id, {
              state: 'missing',
              hint: { code: 'soffice_command', command: 'brew install --cask libreoffice' },
            })
          : step(id, { state: 'done' }),
      ),
    })
    await renderPage()
    expect(await screen.findByText('Slide previews are not set up yet')).toBeTruthy()
    expect(screen.getByTestId('setup-command').textContent).toContain('brew install --cask libreoffice')
    expect(screen.queryByText('Install the presentation engine')).toBeNull()
    expect(screen.getByText('Re-check')).toBeTruthy()
  })

  it('surfaces a setup status that cannot be read', async () => {
    mockApi.setup.mockRejectedValue(new Error('setup status unavailable'))
    await renderPage()
    expect(await screen.findByText(/setup status unavailable/)).toBeTruthy()
  })

  it('lists decks and opens the first one in the viewer', async () => {
    await renderPage()
    expect(await screen.findByText('Quarterly Review')).toBeTruthy()
    // The first deck auto-selects, so the viewer's tabs are reachable at once.
    await waitFor(() => expect(mockApi.deck).toHaveBeenCalledWith('20260101-demo'))
    expect(await screen.findByText('3 slides')).toBeTruthy()
  })

  it('filters the deck list', async () => {
    mockApi.decks.mockResolvedValue({
      decks: [deck(), deck({ deckId: '20260202-other', name: 'Board Update' })],
    })
    await renderPage()
    expect(await screen.findByText('Board Update')).toBeTruthy()
    await userEvent.type(screen.getByPlaceholderText('Search decks…'), 'Board')
    await waitFor(() => expect(screen.queryByText('Quarterly Review')).toBeNull())
    expect(screen.getByText('Board Update')).toBeTruthy()
  })

  it('shows an empty state when there are no decks', async () => {
    mockApi.decks.mockResolvedValue({ decks: [] })
    await renderPage()
    expect(await screen.findByText('No decks yet')).toBeTruthy()
  })

  it('offers a chat session per mode rather than embedding a chat', async () => {
    // Deck generation belongs in the real chat surface, so the page links into it.
    await renderPage()
    expect(await screen.findByText('Spec mode')).toBeTruthy()
    expect(screen.getByText('Vibe mode')).toBeTruthy()
    expect(screen.getByText('Style creator')).toBeTruthy()
  })

  it('opens a chat on the app agent when a mode is chosen', async () => {
    await renderPage()
    await userEvent.click(await enabledModeButton('Spec mode'))
    // The DECLARED agent name: dispatch resolves the value against each
    // registered config's `name` field, not the `pptx-maker--pptx-maker-spec.json`
    // filename stem the registrar writes. The stem (and the slash namespace form)
    // match nothing in that set, and resolution falls back to the default agent
    // instead of failing, so pinning a wrong spelling here would let a silently
    // agent-less chat pass. A persistent-memory chat outside a session folder,
    // as the built-in created.
    expect(stubOpenChat).toHaveBeenCalledWith({
      agent: 'pptx-maker-spec',
      memoryMode: 'persistent',
      sessionFolder: false,
    })
  })

  it('disables the deck-start buttons until the engine is ready', async () => {
    // Starting a deck before the engine is installed opens a chat on an engine
    // agent whose prompt file is not on disk yet, so the first turn fails reading
    // it. While the engine is not ready the click would fail anyway, so the
    // buttons stay disabled and no chat is opened.
    mockApi.engine.mockResolvedValue({
      ready: false,
      clone: false,
      venv: false,
      pinnedTag: 'v0.3.8',
      provision: { state: 'idle' as const, log: '', elapsed: 0 },
    })
    await renderPage()
    const specButton = (await screen.findByText('Spec mode')).closest('button')
    expect(specButton).not.toBeNull()
    await waitFor(() => expect((specButton as HTMLButtonElement).disabled).toBe(true))
    await userEvent.click(specButton as HTMLButtonElement)
    expect(stubOpenChat).not.toHaveBeenCalled()
  })

  it('enables the deck-start buttons once the engine is ready', async () => {
    // The default mocked engine is ready, so the buttons are usable.
    await renderPage()
    const specButton = (await screen.findByText('Spec mode')).closest('button')
    expect(specButton).not.toBeNull()
    await waitFor(() => expect((specButton as HTMLButtonElement).disabled).toBe(false))
  })

  it('surfaces an error when the engine status cannot be read, keeping the gate closed', async () => {
    // The readiness gate fails closed, and the banner renders nothing without
    // data, so a failed status request would otherwise leave the buttons
    // disabled with no explanation. Show the failure beside the buttons instead.
    mockApi.engine.mockRejectedValue(new Error('engine status unavailable'))
    await renderPage()
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('engine status unavailable')
    const specButton = (await screen.findByText('Spec mode')).closest('button')
    expect((specButton as HTMLButtonElement).disabled).toBe(true)
  })

  it('opens each mode on its own agent', async () => {
    await renderPage()
    await userEvent.click(await enabledModeButton('Vibe mode'))
    await userEvent.click(await enabledModeButton('Style creator'))
    expect(stubOpenChat.mock.calls.map(([opts]) => opts?.agent)).toEqual([
      'pptx-maker-vibe',
      'pptx-maker-style',
    ])
  })

  it('switches to the library view and lists styles', async () => {
    await renderPage()
    await screen.findByTestId('page-header')
    await userEvent.click(screen.getByText('Library'))
    expect(await screen.findByText('brand')).toBeTruthy()
  })

  it('counts a style and a template written while the person was away, when the page is opened again', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    try {
      const { default: PptxMakerPage } = await import('../src/PptxMakerPage')
      // The host's own default: a read is never stale on its own.
      const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
      const page = () => (
        <QueryClientProvider client={client}>
          <PptxMakerPage />
        </QueryClientProvider>
      )
      const count = (label: string) =>
        screen
          .getAllByTestId('stat-card')
          .find((card) => card.textContent?.startsWith(label))
          ?.querySelector('[data-testid="stat-card-value"]')?.textContent
      const styles = [{ name: 'brand', source: 'user' }]
      const templates = [{ name: 'corp', source: 'builtin' }]
      mockApi.styles.mockResolvedValue({ styles })
      mockApi.templates.mockResolvedValue({ templates })

      const first = render(page())
      await waitFor(() => expect(count('Styles')).toBe(String(styles.length)))
      await waitFor(() => expect(count('Templates')).toBe(String(templates.length)))
      first.unmount()

      const moreStyles = [...styles, { name: 'agent-made', source: 'user' }]
      const moreTemplates = [...templates, { name: 'agent-template', source: 'user' }]
      mockApi.styles.mockResolvedValue({ styles: moreStyles })
      mockApi.templates.mockResolvedValue({ templates: moreTemplates })
      vi.setSystemTime(Date.now() + LIBRARY_STALE_MS + 1)
      render(page())

      await waitFor(() => expect(count('Styles')).toBe(String(moreStyles.length)))
      await waitFor(() => expect(count('Templates')).toBe(String(moreTemplates.length)))
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows the deck output directory in settings', async () => {
    await renderPage()
    await screen.findByTestId('page-header')
    await userEvent.click(screen.getByText('Settings'))
    await waitFor(() => expect(mockApi.config).toHaveBeenCalled())
    expect(await screen.findByDisplayValue('/home/u/decks')).toBeTruthy()
  })

  it('saves a new deck output directory', async () => {
    mockApi.setDeckRoot.mockResolvedValue({ saved: true, deckRoot: '/tmp/decks' })
    await renderPage()
    await screen.findByTestId('page-header')
    await userEvent.click(screen.getByText('Settings'))
    const input = await screen.findByDisplayValue('/home/u/decks')
    await userEvent.clear(input)
    await userEvent.type(input, '/tmp/decks')
    // The first Save is the deck folder's; the LibreOffice path has its own.
    await userEvent.click(screen.getAllByText('Save')[0])
    await waitFor(() => expect(mockApi.setDeckRoot).toHaveBeenCalledWith('/tmp/decks'))
  })

  it('saves a LibreOffice path for a copy PPTX Maker cannot find itself', async () => {
    mockApi.setSofficePath.mockResolvedValue({ saved: true, sofficePath: 'D:\\LO\\soffice.exe' })
    await renderPage()
    await screen.findByTestId('page-header')
    await userEvent.click(screen.getByText('Settings'))
    const input = await screen.findByLabelText('LibreOffice path')
    await userEvent.type(input, 'D:\\LO\\soffice.exe')
    await userEvent.click(screen.getAllByText('Save')[1])
    await waitFor(() => expect(mockApi.setSofficePath).toHaveBeenCalledWith('D:\\LO\\soffice.exe'))
    expect(await screen.findByText(/Choose Re-check on the setup card/)).toBeTruthy()
  })
})
