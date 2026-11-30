/**
 * The one-click setup card: one button, every step's state, a failed step's cause
 * and hint, the LibreOffice command to copy, and the refresh when a run ends.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { CATALOGS } from '../src/i18n'

const mockApi = {
  setup: vi.fn(),
  startSetup: vi.fn(),
}

vi.mock('../src/api', async () => {
  const actual = await vi.importActual<typeof import('../src/api')>('../src/api')
  return { ...actual, pptxMakerApi: mockApi }
})

const STEP_IDS = ['preflight', 'engine', 'verify', 'pdftoppm', 'icons', 'soffice'] as const
type StepId = (typeof STEP_IDS)[number]

function step(id: StepId, over: Record<string, unknown> = {}) {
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

function status(over: Partial<Record<StepId, Record<string, unknown>>> = {}, extra: Record<string, unknown> = {}) {
  return {
    ready: false,
    running: false,
    current: null,
    engineTag: 'v0.3.8',
    steps: STEP_IDS.map((id) => step(id, over[id] ?? {})),
    ...extra,
  }
}

const allDone = Object.fromEntries(STEP_IDS.map((id) => [id, { state: 'done' }])) as Record<
  StepId,
  Record<string, unknown>
>

async function renderCard(client = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } })) {
  const { default: SetupCard } = await import('../src/SetupCard')
  render(
    <QueryClientProvider client={client}>
      <SetupCard />
    </QueryClientProvider>,
  )
  return client
}

beforeEach(() => {
  vi.clearAllMocks()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('SetupCard', () => {
  it('lists every step, waiting, before the first run', async () => {
    mockApi.setup.mockResolvedValue(status())
    await renderCard()
    for (const label of [
      'Check this computer',
      'Install the presentation engine',
      'Test the engine with a sample deck',
      'Set up slide thumbnails',
      'Install the icon packs',
      'Find LibreOffice (optional)',
    ]) {
      expect(await screen.findByText(label)).toBeTruthy()
    }
    expect(screen.getAllByText('Waiting')).toHaveLength(6)
    expect(screen.getByText(/verified copy of the presentation engine \(v0\.3\.8\)/)).toBeTruthy()
  })

  it('starts one run and refreshes the status', async () => {
    mockApi.setup.mockResolvedValue(status())
    mockApi.startSetup.mockResolvedValue({ state: 'running' })
    await renderCard()
    const button = (await screen.findAllByText('Set up PPTX Maker')).at(-1)!.closest('button')!
    await userEvent.click(button)
    await waitFor(() => expect(mockApi.startSetup).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(mockApi.setup).toHaveBeenCalledTimes(2))
  })

  it('words each hint code, with its value', async () => {
    mockApi.setup.mockResolvedValue(
      status({
        preflight: { state: 'error', error: 'only 10 MB is free', hint: { code: 'disk', need: '1024 MB' } },
      }),
    )
    await renderCard()
    expect(await screen.findByText(/Free up at least 1024 MB on that disk/)).toBeTruthy()
  })

  it('tells the user to close the program holding the icon pack', async () => {
    mockApi.setup.mockResolvedValue(
      status({
        ...Object.fromEntries(['preflight', 'engine', 'verify', 'pdftoppm'].map((id) => [id, { state: 'done' }])),
        icons: {
          state: 'error',
          error: 'the aws icon pack could not be replaced: the previous pack is in use',
          hint: { code: 'in_use' },
        },
      }),
    )
    await renderCard()
    expect(await screen.findByText(/Another program has these files open/)).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toContain('is in use')
    expect(screen.getByText('Retry')).toBeTruthy()
  })

  it('offers the long paths switch for a path past the Windows limit', async () => {
    mockApi.setup.mockResolvedValue(
      status({
        preflight: { state: 'done' },
        engine: {
          state: 'error',
          error: '[WinError 206] The filename or extension is too long',
          hint: { code: 'long_path', command: 'reg add "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem" /v LongPathsEnabled /t REG_DWORD /d 1 /f' },
        },
      }),
    )
    await renderCard()
    expect(await screen.findByText(/longer than Windows allows by default/)).toBeTruthy()
    expect(screen.getByTestId('setup-command').textContent).toContain('LongPathsEnabled')
  })

  it('copies the LibreOffice command', async () => {
    // user-event swaps in its own clipboard stub when it clicks, so the copy is read
    // back from whichever clipboard the page wrote to.
    let held = ''
    Object.defineProperty(navigator, 'clipboard', {
      value: {
        writeText: async (text: string) => {
          held = text
        },
        readText: async () => held,
      },
      configurable: true,
    })
    mockApi.setup.mockResolvedValue({
      ...status({ ...allDone, soffice: { state: 'missing', hint: { code: 'soffice_command', command: 'sudo apt install -y libreoffice-impress' } } }),
      ready: true,
    })
    await renderCard()
    expect(await screen.findByText('Install it with this command, then choose Re-check:')).toBeTruthy()
    await userEvent.click(screen.getByText('Copy'))
    expect(await screen.findByText('Copied')).toBeTruthy()
    expect(await navigator.clipboard.readText()).toBe('sudo apt install -y libreoffice-impress')
  })

  it('asks for an administrator when this user cannot install it', async () => {
    mockApi.setup.mockResolvedValue({
      ...status({ ...allDone, soffice: { state: 'missing', hint: { code: 'soffice_admin', command: 'sudo dnf install -y libreoffice' } } }),
      ready: true,
    })
    await renderCard()
    expect(await screen.findByText(/needs an administrator of this computer/)).toBeTruthy()
    expect(screen.getByTestId('setup-command').textContent).toContain('sudo dnf install -y libreoffice')
  })

  it('points at the download page when no command fits', async () => {
    mockApi.setup.mockResolvedValue({
      ...status({ ...allDone, soffice: { state: 'missing', hint: { code: 'soffice_download', url: 'https://www.libreoffice.org/download/' } } }),
      ready: true,
    })
    await renderCard()
    expect(await screen.findByText(/Download LibreOffice from https:\/\/www\.libreoffice\.org\/download\//)).toBeTruthy()
    expect(screen.queryByTestId('setup-command')).toBeNull()
    expect(screen.getByText('Re-check')).toBeTruthy()
  })

  it('shows where a found LibreOffice is while setup is still going', async () => {
    mockApi.setup.mockResolvedValue(
      status({ ...allDone, icons: { state: 'error', error: 'x', hint: { code: 'network' } }, soffice: { state: 'done', detail: { path: '/Applications/LibreOffice.app/Contents/MacOS/soffice' } } }),
    )
    await renderCard()
    expect(await screen.findByText('Found at /Applications/LibreOffice.app/Contents/MacOS/soffice')).toBeTruthy()
    expect(screen.getByText(/codeload\.github\.com, pypi\.org and d1\.awsstatic\.com, then/)).toBeTruthy()
    expect(screen.queryByText(/npmjs/)).toBeNull()
  })

  it('keeps a failed thumbnail step visible once the rest is ready', async () => {
    mockApi.setup.mockResolvedValue({
      ...status({
        ...allDone,
        pdftoppm: { state: 'error', error: 'pdftoppm.exe cannot be built', hint: { code: 'retry' } },
        soffice: { state: 'done', detail: { path: '/usr/bin/soffice' } },
      }),
      ready: true,
    })
    await renderCard()
    expect(await screen.findByText('Slide previews are not set up yet')).toBeTruthy()
    expect(screen.getByText('Set up slide thumbnails')).toBeTruthy()
    expect(screen.queryByText('Install the presentation engine')).toBeNull()
    expect(screen.getByRole('alert').textContent).toContain('pdftoppm.exe cannot be built')
  })

  it('hides once setup is done and LibreOffice is found', async () => {
    mockApi.setup.mockResolvedValue({ ...status(allDone), ready: true })
    await renderCard()
    await waitFor(() => expect(mockApi.setup).toHaveBeenCalled())
    expect(screen.queryByTestId('pptx-setup')).toBeNull()
  })

  it('refreshes the page once a run finishes', async () => {
    mockApi.setup.mockResolvedValue(status({ engine: { state: 'running', elapsed: 3 } }, { running: true }))
    const client = await renderCard()
    expect(await screen.findByText(/Working… 3s/)).toBeTruthy()
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    mockApi.setup.mockResolvedValue({ ...status(allDone), ready: true })
    await act(async () => {
      await client.refetchQueries({ queryKey: ['pptx-maker', 'setup'] })
    })
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ['pptx-maker', 'engine'] }),
    )
  })

  it('has every hint and step string in every locale', () => {
    const card = (CATALOGS.en as Record<string, Record<string, Record<string, string>>>).apps.pptxMaker.setupCard
    for (const [locale, catalog] of Object.entries(CATALOGS)) {
      const strings = (catalog as Record<string, Record<string, Record<string, string>>>).apps.pptxMaker.setupCard
      expect([locale, Object.keys(strings).sort()]).toEqual([locale, Object.keys(card).sort()])
      for (const [key, english] of Object.entries(card)) {
        for (const placeholder of english.match(/\{\{\w+\}\}/g) ?? []) {
          expect([locale, key, strings[key].includes(placeholder)]).toEqual([locale, key, true])
        }
      }
    }
  })
})
