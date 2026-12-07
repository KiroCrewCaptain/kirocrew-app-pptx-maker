/**
 * The Styles and Templates lists catch up with what the style agent wrote in chat.
 *
 * The host's per-app query client never marks a read stale on its own
 * (`staleTime: Infinity`) and nothing pushes app data, so a list read once stays
 * on screen until the page reloads unless its query asks to be re-read. The style
 * agent writes new user styles while the person is in chat; the Library must show
 * them when the person comes back (a remount) or returns to the tab (focus). The
 * pptx-maker API is mocked at its boundary; the client carries the host's default.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider, focusManager } from '@tanstack/react-query'

import { pptxMakerApi } from '../src/api'
import LibraryPanel from '../src/LibraryPanel'
import { LIBRARY_STALE_MS } from '../src/lib'

vi.mock('../src/BoardFrame', () => ({
  default: () => null,
  BoardThumb: () => null,
}))

vi.mock('../src/api', async (importOriginal) => {
  const mod = await importOriginal<typeof import('../src/api')>()
  return {
    ...mod,
    pptxMakerApi: {
      ...mod.pptxMakerApi,
      styles: vi.fn(),
      style: vi.fn(),
      templates: vi.fn(),
    },
  }
})

const api = vi.mocked(pptxMakerApi)
const ok = <T,>(value: T) => Promise.resolve(value)

const BEFORE = [{ name: 'my-deck', source: 'user', pinned: false, coverHtml: '' }]
const AFTER = [...BEFORE, { name: 'agent-made', source: 'user', pinned: false, coverHtml: '' }]
const TEMPLATES_BEFORE = [{ name: 'blank-dark', source: 'user' }]
const TEMPLATES_AFTER = [...TEMPLATES_BEFORE, { name: 'agent-template', source: 'user' }]

/** The host's own default: a read is never stale on its own. */
function hostClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  })
}

const PAST_STALE = LIBRARY_STALE_MS + 1

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.resetAllMocks()
  api.style.mockReturnValue(ok({ fullHtml: '<p>preview</p>' }) as never)
  api.styles.mockReturnValue(ok({ styles: BEFORE }) as never)
  api.templates.mockReturnValue(ok({ templates: TEMPLATES_BEFORE }) as never)
})

afterEach(() => {
  focusManager.setFocused(undefined)
  vi.useRealTimers()
})

describe('Library lists after the agent wrote an entry in chat', () => {
  it('shows a style written while the person was away, when the page is opened again', async () => {
    const client = hostClient()
    const first = render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="styles" />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('my-deck')).toBeTruthy()
    first.unmount()

    api.styles.mockReturnValue(ok({ styles: AFTER }) as never)
    vi.setSystemTime(Date.now() + PAST_STALE)
    render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="styles" />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('agent-made')).toBeTruthy()
  })

  it('shows a style written while the page stayed open, when the person returns to the tab', async () => {
    const client = hostClient()
    render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="styles" />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('my-deck')).toBeTruthy()

    api.styles.mockReturnValue(ok({ styles: AFTER }) as never)
    vi.setSystemTime(Date.now() + PAST_STALE)
    await act(async () => {
      focusManager.setFocused(false)
      focusManager.setFocused(true)
    })

    expect(await screen.findByText('agent-made')).toBeTruthy()
  })

  it('shows a template written while the person was away, when the page is opened again', async () => {
    const client = hostClient()
    const first = render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="templates" />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('blank-dark')).toBeTruthy()
    first.unmount()

    api.templates.mockReturnValue(ok({ templates: TEMPLATES_AFTER }) as never)
    vi.setSystemTime(Date.now() + PAST_STALE)
    render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="templates" />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('agent-template')).toBeTruthy()
  })

  it('does not re-read a list the person just looked at', async () => {
    const client = hostClient()
    const first = render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="styles" />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('my-deck')).toBeTruthy()
    first.unmount()

    vi.setSystemTime(Date.now() + LIBRARY_STALE_MS - 1)
    render(
      <QueryClientProvider client={client}>
        <LibraryPanel kind="styles" />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('my-deck')).toBeTruthy()
    expect(api.styles).toHaveBeenCalledTimes(1)
  })
})
