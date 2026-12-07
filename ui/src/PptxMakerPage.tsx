/**
 * PptxMakerPage — the PPTX Maker studio.
 *
 * An installed app's page, mounted by the dashboard's AppHost from this
 * repository's bundle. Every call to the app's in-gateway routes goes through the
 * host's permission-scoped client (see `api.ts`).
 *
 * Three views behind one segmented control:
 * - **Decks** — the deck list beside the tabbed deliverable viewer. This is where
 *   a deck being built is watched: the viewer follows whichever deliverable the
 *   agent just wrote.
 * - **Library** — styles and .pptx templates (import, rename, pin, delete).
 * - **Settings** — the deck output directory and, when it cannot be found, LibreOffice.
 *
 * Deck GENERATION happens in chat, not here: the app ships four agents
 * (`pptx-maker-spec`, `pptx-maker-vibe`, `pptx-maker-composer`, `pptx-maker-style`) and the page links
 * into a chat session on one of them. Keeping generation in the real chat surface
 * means the user gets the full native chat (follow-up chips, question cards, tool
 * groups, steer-send) rather than a reduced embed.
 */

import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useChatLauncher } from '@kirocrew/app-sdk'
import { Layers, MessageSquarePlus, Presentation, Sparkles } from 'lucide-react'
import {
  Btn,
  Card,
  CardTitle,
  Clickable,
  EmptyState,
  ErrorNotice,
  InfoTip,
  Input,
  PageHeader,
  SearchInput,
  SegmentedControl,
  SendBtn,
  StatCard,
} from '@kirocrew/app-sdk/ui'
import { i18nT } from './i18n'
import { pptxMakerApi } from './api'
import DeckViewer from './DeckViewer'
import LibraryPanel from './LibraryPanel'
import SetupCard from './SetupCard'
import { LIBRARY_STALE_MS, POLL_DECKS_MS, POLL_IDLE_MS, filterDecks } from './lib'

type MainView = 'decks' | 'library' | 'settings'
type LibraryKind = 'styles' | 'templates'

/**
 * The agents this app ships, in the order they are offered.
 *
 * The catalog keys are FULL literals rather than a suffix interpolated at the call
 * site: a key assembled from parts exists nowhere in the source, so the extractor
 * and the unused-key tooling cannot see it and it renders as the raw dotted string
 * if it ever goes missing (`dynamicKeys.test.ts`).
 */
const CHAT_AGENT_LABEL_KEY = {
  'pptx-maker-spec': 'apps.pptxMaker.pptxMakerPage.mode_spec',
  'pptx-maker-vibe': 'apps.pptxMaker.pptxMakerPage.mode_vibe',
  'pptx-maker-style': 'apps.pptxMaker.pptxMakerPage.mode_style',
} as const

const CHAT_AGENT_HINT_KEY = {
  'pptx-maker-spec': 'apps.pptxMaker.pptxMakerPage.mode_spec_hint',
  'pptx-maker-vibe': 'apps.pptxMaker.pptxMakerPage.mode_vibe_hint',
  'pptx-maker-style': 'apps.pptxMaker.pptxMakerPage.mode_style_hint',
} as const

/**
 * Display order. Keyed MAPS above rather than a list of `{agent, labelKey}` records,
 * because `check-i18n-keys.mjs` resolves an index into an object literal but not a
 * field read off an array element — so the record form left both keys unverifiable
 * (`i18nT(entry.labelKey)` widens to `string`) and exempted them from every catalog
 * check. Indexing a keyed map is the pattern that gate names.
 */
/**
 * The DECLARED agent name is the dispatchable identifier.
 *
 * These values reach the host's chat launcher (`openChat({ agent })`), which
 * creates the session on that agent, and from there dispatch runs
 * `config.loader.resolve_agent_bindings` -> `_materialized_kiro_agent`, whose
 * snapshot is built by `_scan_materialized_agents` from each registered config's
 * `name` field. `bridges._register_agents` writes the FILE as
 * `{app}--{agent}.json`, but that double-hyphen stem is only the on-disk
 * filename — it is not in the dispatchable set (the stem is used only when a
 * config declares no name), so sending it makes resolution fall through to the
 * default agent silently. Same for the slash namespace form.
 * `tests/test_agents.py` pins these to the declared names in the app's
 * shipped agent JSONs so the two cannot drift.
 */
const CHAT_AGENTS = [
  'pptx-maker-spec',
  'pptx-maker-vibe',
  'pptx-maker-style',
] as const

/** The deck output directory, and where LibreOffice is when it cannot be found. */
function SettingsView() {
  const queryClient = useQueryClient()
  const [draft, setDraft] = useState<string | null>(null)
  const [sofficeDraft, setSofficeDraft] = useState<string | null>(null)
  const { data, isLoading } = useQuery({
    queryKey: ['pptx-maker', 'config'],
    queryFn: () => pptxMakerApi.config(),
  })
  const saveMutation = useMutation({
    mutationFn: (value: string) => pptxMakerApi.setDeckRoot(value),
    onSuccess: () => {
      setDraft(null)
      void queryClient.invalidateQueries({ queryKey: ['pptx-maker', 'config'] })
      void queryClient.invalidateQueries({ queryKey: ['pptx-maker', 'decks'] })
    },
  })
  const sofficeMutation = useMutation({
    mutationFn: (value: string) => pptxMakerApi.setSofficePath(value),
    onSuccess: () => {
      setSofficeDraft(null)
      void queryClient.invalidateQueries({ queryKey: ['pptx-maker', 'config'] })
    },
  })

  if (isLoading || !data) {
    return (
      <Card>
        <div className="text-sm text-muted">{i18nT('apps.pptxMaker.pptxMakerPage.loading')}</div>
      </Card>
    )
  }

  const value = draft ?? data.deckRoot
  const savedSoffice = data.sofficePath ?? ''
  const sofficeValue = sofficeDraft ?? savedSoffice

  return (
    <>
      <Card className="mb-4">
        <CardTitle>
          {i18nT('apps.pptxMaker.pptxMakerPage.deck_output_directory')}{' '}
          <InfoTip text={i18nT('apps.pptxMaker.pptxMakerPage.deck_output_directory_tip')} />
        </CardTitle>
        <div className="flex items-center gap-2 flex-wrap max-w-2xl">
          <Input
            value={value}
            aria-label={i18nT('apps.pptxMaker.pptxMakerPage.deck_output_directory')}
            placeholder={data.default}
            onChange={(event) => setDraft(event.target.value)}
            className="flex-1 min-w-[220px]"
          />
          <SendBtn
            onClick={() => saveMutation.mutate(value.trim())}
            disabled={saveMutation.isPending || !value.trim() || value === data.deckRoot}
          >
            {i18nT('apps.pptxMaker.pptxMakerPage.save')}
          </SendBtn>
          {draft !== null && <Btn onClick={() => setDraft(null)}>{i18nT('apps.pptxMaker.pptxMakerPage.reset')}</Btn>}
        </div>
        {/* The hand-off is offered only while no directory is typed above: `draft`
            is that unsaved value, and Save failing is exactly when it is still here. */}
        {saveMutation.isError && (
          <ErrorNotice
            className="mt-3"
            message={(saveMutation.error as Error).message}
            askAgent={draft === null}
          />
        )}
        {saveMutation.isSuccess && (
          <div className="mt-3 text-[13px] text-ok">
            {i18nT('apps.pptxMaker.pptxMakerPage.saved')}
          </div>
        )}
      </Card>
      <Card>
        <CardTitle>
          {i18nT('apps.pptxMaker.pptxMakerPage.soffice_path')}{' '}
          <InfoTip text={i18nT('apps.pptxMaker.pptxMakerPage.soffice_path_tip')} />
        </CardTitle>
        <div className="flex items-center gap-2 flex-wrap max-w-2xl">
          <Input
            value={sofficeValue}
            aria-label={i18nT('apps.pptxMaker.pptxMakerPage.soffice_path')}
            placeholder={i18nT('apps.pptxMaker.pptxMakerPage.soffice_path_placeholder')}
            onChange={(event) => setSofficeDraft(event.target.value)}
            className="flex-1 min-w-[220px]"
          />
          <SendBtn
            onClick={() => sofficeMutation.mutate(sofficeValue.trim())}
            disabled={sofficeMutation.isPending || sofficeValue.trim() === savedSoffice}
          >
            {i18nT('apps.pptxMaker.pptxMakerPage.save')}
          </SendBtn>
          {sofficeDraft !== null && (
            <Btn onClick={() => setSofficeDraft(null)}>{i18nT('apps.pptxMaker.pptxMakerPage.reset')}</Btn>
          )}
        </div>
        {sofficeMutation.isError && (
          <ErrorNotice className="mt-3" message={(sofficeMutation.error as Error).message} />
        )}
        {sofficeMutation.isSuccess && (
          <div className="mt-3 text-[13px] text-ok">
            {i18nT('apps.pptxMaker.pptxMakerPage.soffice_path_saved')}
          </div>
        )}
      </Card>
    </>
  )
}

export default function PptxMakerPage() {
  const { openChat } = useChatLauncher()
  const [view, setView] = useState<MainView>('decks')
  const [libraryKind, setLibraryKind] = useState<LibraryKind>('styles')
  const [query, setQuery] = useState('')
  const [selectedDeck, setSelectedDeck] = useState<string | null>(null)

  const decksQuery = useQuery({
    queryKey: ['pptx-maker', 'decks'],
    queryFn: () => pptxMakerApi.decks(),
    refetchInterval: POLL_DECKS_MS,
  })
  // Memoized so the `?? []` fallback is not a fresh array on every render, which
  // would invalidate the derived memos below on each poll.
  const decks = useMemo(() => decksQuery.data?.decks ?? [], [decksQuery.data])

  const stylesQuery = useQuery({
    queryKey: ['pptx-maker', 'styles'],
    queryFn: () => pptxMakerApi.styles(),
    staleTime: LIBRARY_STALE_MS,
  })
  const templatesQuery = useQuery({
    queryKey: ['pptx-maker', 'templates'],
    queryFn: () => pptxMakerApi.templates(),
    staleTime: LIBRARY_STALE_MS,
  })
  // Starting a deck before the engine is ready opens a chat on an engine agent
  // whose prompt file is not on disk yet, so the first turn fails; the deck buttons
  // below stay disabled until `ready`, which needs the setup's test build to have
  // passed on this engine. The setup card refreshes this when a run finishes.
  const engineQuery = useQuery({
    queryKey: ['pptx-maker', 'engine'],
    queryFn: () => pptxMakerApi.engine(),
    refetchInterval: POLL_IDLE_MS,
  })
  // Undefined while the first status response is in flight: treat that as
  // not-ready so a deck cannot start before the engine is confirmed usable.
  const engineReady = engineQuery.data?.ready ?? false

  const filtered = useMemo(() => filterDecks(decks, query), [decks, query])
  const slideTotal = useMemo(
    () => decks.reduce((sum, deck) => sum + deck.slideCount, 0),
    [decks],
  )
  const finishedCount = useMemo(
    () => decks.filter((deck) => Boolean(deck.pptxUrl)).length,
    [decks],
  )

  // Deck generation is a chat activity, so "New deck" opens a session on one of
  // this app's agents rather than embedding a reduced chat here: a new
  // persistent-memory chat outside a session folder, as the built-in created.
  const startChat = (agent: (typeof CHAT_AGENTS)[number]) =>
    openChat({ agent, memoryMode: 'persistent', sessionFolder: false })

  const activeDeck = selectedDeck ?? filtered[0]?.deckId ?? null

  return (
    <>
      <PageHeader
        title={i18nT('apps.pptxMaker.pptxMakerPage.title')}
        subtitle={i18nT('apps.pptxMaker.pptxMakerPage.subtitle')}
        actions={
          <SegmentedControl
            segments={[
              { key: 'decks', label: i18nT('apps.pptxMaker.pptxMakerPage.view_decks') },
              { key: 'library', label: i18nT('apps.pptxMaker.pptxMakerPage.view_library') },
              { key: 'settings', label: i18nT('apps.pptxMaker.pptxMakerPage.view_settings') },
            ]}
            value={view}
            onChange={(next) => setView(next as MainView)}
            layoutId="pptx-view"
            collapse={false}
          />
        }
      />
      <div className="px-4 md:px-6 pb-8 overflow-y-auto flex-1 min-h-0">
        <SetupCard />

        <div className="grid gap-3.5 grid-cols-[repeat(auto-fit,minmax(150px,1fr))] mb-6">
          <StatCard
            label={i18nT('apps.pptxMaker.pptxMakerPage.stat_decks')}
            value={decks.length}
            accent
          />
          <StatCard
            label={i18nT('apps.pptxMaker.pptxMakerPage.stat_slides')}
            value={slideTotal}
          />
          <StatCard
            label={i18nT('apps.pptxMaker.pptxMakerPage.stat_finished')}
            value={finishedCount}
          />
          <StatCard
            label={i18nT('apps.pptxMaker.pptxMakerPage.stat_styles')}
            value={stylesQuery.data?.styles.length ?? 0}
          />
          <StatCard
            label={i18nT('apps.pptxMaker.pptxMakerPage.stat_templates')}
            value={templatesQuery.data?.templates.length ?? 0}
          />
        </div>

        {view === 'decks' && (
          <>
            <Card className="mb-4">
              <CardTitle>
                {i18nT('apps.pptxMaker.pptxMakerPage.start_a_deck')}{' '}
                <InfoTip text={i18nT('apps.pptxMaker.pptxMakerPage.start_a_deck_tip')} />
              </CardTitle>
              <div className="flex items-start gap-3 flex-wrap">
                {CHAT_AGENTS.map((agent) => (
                  <div key={agent} className="flex flex-col gap-1 max-w-[230px]">
                    <SendBtn onClick={() => startChat(agent)} disabled={!engineReady}>
                      {agent === 'pptx-maker-style' ? (
                        <Sparkles className="lucide-inline" />
                      ) : (
                        <MessageSquarePlus className="lucide-inline" />
                      )}
                      {i18nT(CHAT_AGENT_LABEL_KEY[agent])}
                    </SendBtn>
                    <span className="text-[12px] text-muted">
                      {i18nT(CHAT_AGENT_HINT_KEY[agent])}
                    </span>
                  </div>
                ))}
              </div>
              {/* The buttons fail closed on an engine-status error, so surface the
                  failure here (the banner renders nothing without data) with a
                  handoff, rather than leaving them disabled with no explanation. */}
              {engineQuery.isError && (
                <ErrorNotice
                  className="mt-3"
                  message={(engineQuery.error as Error).message}
                  askAgent
                />
              )}
            </Card>

            <Card className="flex flex-col min-h-0">
              <CardTitle>
                {i18nT('apps.pptxMaker.pptxMakerPage.decks')}{' '}
                <InfoTip text={i18nT('apps.pptxMaker.pptxMakerPage.decks_tip')} />
              </CardTitle>
              <SearchInput
                value={query}
                aria-label={i18nT('apps.pptxMaker.pptxMakerPage.search_decks')}
                placeholder={i18nT('apps.pptxMaker.pptxMakerPage.search_decks')}
                onChange={(event) => setQuery(event.target.value)}
                className="mb-3"
              />
              {decksQuery.isLoading && (
                <div className="text-sm text-muted">
                  {i18nT('apps.pptxMaker.pptxMakerPage.loading')}
                </div>
              )}
              {!decksQuery.isLoading && decks.length === 0 && (
                <EmptyState
                  icon={<Presentation className="lucide-inline" />}
                  title={i18nT('apps.pptxMaker.pptxMakerPage.no_decks_yet')}
                  subtitle={i18nT('apps.pptxMaker.pptxMakerPage.no_decks_yet_hint')}
                />
              )}
              {decks.length > 0 && filtered.length === 0 && (
                <EmptyState
                  icon={<Layers className="lucide-inline" />}
                  title={i18nT('apps.pptxMaker.pptxMakerPage.no_matching_decks')}
                />
              )}
              {filtered.length > 0 && (
                <div className="flex flex-col sm:flex-row gap-4 flex-1 min-h-0">
                  {/* Stacked while narrow: a 240px deck list beside the viewer left
                      it 86px of a 390px viewport -- 44px once the surrounding Card
                      padding is counted. The list is bounded when stacked, or its
                      `shrink-0` natural height would push the viewer out. */}
                  <div className="w-full sm:w-60 shrink-0 max-h-[40vh] sm:max-h-none overflow-y-auto border-b sm:border-b-0 sm:border-r border-border pb-3 sm:pb-0 sm:pr-3">
                    {filtered.map((deck) => (
                      <Clickable
                        key={deck.deckId}
                        onClick={() => setSelectedDeck(deck.deckId)}
                        className={`w-full text-left px-2.5 py-2 rounded-md mb-1 text-sm cursor-pointer transition-colors hover:bg-bg-elevated ${
                          activeDeck === deck.deckId ? 'bg-bg-elevated text-accent' : 'text-text'
                        }`}
                      >
                        <div className="truncate font-medium">{deck.name}</div>
                        <div className="text-[12px] text-muted">
                          {i18nT('apps.pptxMaker.pptxMakerPage.slide_count', {
                            count: deck.slideCount,
                          })}
                        </div>
                      </Clickable>
                    ))}
                  </div>
                  <div className="flex-1 min-w-0 flex flex-col min-h-0">
                    {activeDeck ? (
                      <DeckViewer deckId={activeDeck} />
                    ) : (
                      <div className="text-sm text-muted">
                        {i18nT('apps.pptxMaker.pptxMakerPage.select_a_deck')}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </Card>
          </>
        )}

        {view === 'library' && (
          <>
            <div className="mb-4">
              <SegmentedControl
                segments={[
                  { key: 'styles', label: i18nT('apps.pptxMaker.pptxMakerPage.view_styles') },
                  {
                    key: 'templates',
                    label: i18nT('apps.pptxMaker.pptxMakerPage.view_templates'),
                  },
                ]}
                value={libraryKind}
                onChange={(next) => setLibraryKind(next as LibraryKind)}
                layoutId="pptx-library"
                collapse={false}
              />
            </div>
            <LibraryPanel kind={libraryKind} />
          </>
        )}

        {view === 'settings' && <SettingsView />}
      </div>
    </>
  )
}
