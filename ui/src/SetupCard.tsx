/**
 * SetupCard — the one-click setup, step by step.
 *
 * One button runs every install step on the backend (`POST /setup`): the checks,
 * the engine, its test build, the thumbnail tool, the icon packs and the search for
 * LibreOffice. The card lists each step with its state, and a failed step shows its
 * cause (the tool's own words), what to do about it, and a Retry that resumes at
 * that step. Nothing here runs a package manager: where the user has to install
 * something themselves (LibreOffice), the card shows the exact command with a copy
 * button and a Re-check.
 *
 * Shown until setup is done. Once it is, only an open preview step (a missing
 * LibreOffice, a thumbnail tool that failed) keeps a slim version of the card,
 * because decks are still made without them.
 */

import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Circle, CircleCheck, CircleX, Copy, Loader2, RotateCw, Wrench } from 'lucide-react'
import { Btn, Card, ErrorNotice, SendBtn } from '@kirocrew/app-sdk/ui'
import { i18nT } from './i18n'
import { pptxMakerApi, type SetupHint, type SetupStatus, type SetupStep } from './api'
import { POLL_IDLE_MS, POLL_PROVISION_MS } from './lib'

/**
 * Step labels, keyed by step id. FULL literal keys, so the catalog checks can see
 * every one (a key assembled from parts exists nowhere in the source).
 */
const STEP_LABEL_KEY = {
  preflight: 'apps.pptxMaker.setupCard.step_preflight',
  engine: 'apps.pptxMaker.setupCard.step_engine',
  verify: 'apps.pptxMaker.setupCard.step_verify',
  pdftoppm: 'apps.pptxMaker.setupCard.step_pdftoppm',
  icons: 'apps.pptxMaker.setupCard.step_icons',
  soffice: 'apps.pptxMaker.setupCard.step_soffice',
} as const

/** What to do about a step, keyed by the backend's hint code. */
const HINT_KEY = {
  update_kirocrew: 'apps.pptxMaker.setupCard.hint_update_kirocrew',
  sandbox: 'apps.pptxMaker.setupCard.hint_sandbox',
  disk: 'apps.pptxMaker.setupCard.hint_disk',
  network: 'apps.pptxMaker.setupCard.hint_network',
  uv_missing: 'apps.pptxMaker.setupCard.hint_uv_missing',
  retry: 'apps.pptxMaker.setupCard.hint_retry',
  rebuild: 'apps.pptxMaker.setupCard.hint_rebuild',
  in_use: 'apps.pptxMaker.setupCard.hint_in_use',
  long_path: 'apps.pptxMaker.setupCard.hint_long_path',
  soffice_broken: 'apps.pptxMaker.setupCard.hint_soffice_broken',
  soffice_command: 'apps.pptxMaker.setupCard.hint_soffice_command',
  soffice_admin: 'apps.pptxMaker.setupCard.hint_soffice_admin',
  soffice_download: 'apps.pptxMaker.setupCard.hint_soffice_download',
} as const

/** The queries a finished run changes: what the page gates on and lists. */
const AFTER_SETUP = ['engine', 'deps', 'assets', 'styles', 'templates', 'decks'] as const

function hintText(hint: SetupHint): string {
  const key = HINT_KEY[hint.code as keyof typeof HINT_KEY]
  return key ? i18nT(key, { need: hint.need ?? '', url: hint.url ?? '' }) : ''
}

function StepIcon({ step }: { step: SetupStep }) {
  if (step.state === 'running') return <Loader2 className="lucide-inline text-accent animate-spin shrink-0" />
  if (step.state === 'done') return <CircleCheck className="lucide-inline text-ok shrink-0" />
  if (step.state === 'error') return <CircleX className="lucide-inline text-danger shrink-0" />
  if (step.state === 'missing') return <AlertTriangle className="lucide-inline text-warn shrink-0" />
  return <Circle className="lucide-inline text-muted shrink-0" />
}

function stepStatus(step: SetupStep): string {
  switch (step.state) {
    case 'running':
      return i18nT('apps.pptxMaker.setupCard.status_running', { seconds: step.elapsed })
    case 'done':
      return i18nT('apps.pptxMaker.setupCard.status_done')
    case 'error':
      return i18nT('apps.pptxMaker.setupCard.status_error')
    case 'missing':
      return i18nT('apps.pptxMaker.setupCard.status_missing')
    default:
      return i18nT('apps.pptxMaker.setupCard.status_pending')
  }
}

/** A command the user runs themselves, with a copy button. */
function CommandBlock({ command }: { command: string }) {
  const [copied, setCopied] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current)
  }, [])
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command)
      setCopied(true)
      if (timer.current) clearTimeout(timer.current)
      timer.current = setTimeout(() => setCopied(false), 2000)
    } catch {
      // No clipboard here (an insecure origin, a denied permission): the command
      // stays on screen to select by hand.
    }
  }
  return (
    <div className="mt-2 flex items-start gap-2 flex-wrap" data-testid="setup-command">
      <code
        className="flex-1 min-w-[200px] text-[12px] font-mono bg-bg-elevated border border-border rounded-md px-2.5 py-1.5 break-all select-all"
        aria-label={i18nT('apps.pptxMaker.setupCard.command_label')}
      >
        {command}
      </code>
      <Btn onClick={() => void copy()}>
        <Copy className="lucide-inline" />
        {copied ? i18nT('apps.pptxMaker.setupCard.copied') : i18nT('apps.pptxMaker.setupCard.copy')}
      </Btn>
    </div>
  )
}

function StepRow({ step }: { step: SetupStep }) {
  const label = i18nT(STEP_LABEL_KEY[step.id])
  const found = step.id === 'soffice' && step.state === 'done' ? String(step.detail.path ?? '') : ''
  const advice = step.hint ? hintText(step.hint) : ''
  const showCause = step.state === 'error'
  const showAdvice = (step.state === 'error' || step.state === 'missing') && Boolean(advice)
  return (
    <li className="py-2 border-b border-border last:border-b-0" data-testid={`setup-step-${step.id}`}>
      <div className="flex items-center gap-2.5">
        <StepIcon step={step} />
        <span className="flex-1 min-w-0 text-sm text-text">{label}</span>
        <span className="text-[12px] text-muted shrink-0">{stepStatus(step)}</span>
      </div>
      {found && (
        <div className="pl-7 mt-0.5 text-[12px] text-muted font-mono truncate">
          {i18nT('apps.pptxMaker.setupCard.found_at', { path: found })}
        </div>
      )}
      {(showCause || showAdvice) && (
        <div className="pl-7 mt-1.5">
          {showCause && step.error && (
            <ErrorNotice message={step.error} messageClassName="font-mono text-[12px]" askAgent />
          )}
          {showAdvice && <div className="text-[12px] text-muted mt-1.5">{advice}</div>}
          {step.hint?.command && <CommandBlock command={step.hint.command} />}
        </div>
      )}
    </li>
  )
}

function actionLabel(status: SetupStatus, optionalOnly: boolean): string {
  if (optionalOnly) return i18nT('apps.pptxMaker.setupCard.action_recheck')
  const started = status.steps.some((s) => s.state !== 'pending')
  return started
    ? i18nT('apps.pptxMaker.setupCard.action_retry')
    : i18nT('apps.pptxMaker.setupCard.action_start')
}

export default function SetupCard() {
  const queryClient = useQueryClient()
  const { data, error } = useQuery({
    queryKey: ['pptx-maker', 'setup'],
    queryFn: () => pptxMakerApi.setup(),
    refetchInterval: (query) => (query.state.data?.running ? POLL_PROVISION_MS : POLL_IDLE_MS),
  })
  const start = useMutation({
    mutationFn: () => pptxMakerApi.startSetup(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['pptx-maker', 'setup'] }),
  })

  // A run that just finished changed what the rest of the page shows: the deck
  // buttons wait for the engine, and the library lists what the engine bundles.
  const wasRunning = useRef(false)
  const running = Boolean(data?.running)
  useEffect(() => {
    if (wasRunning.current && !running) {
      for (const key of AFTER_SETUP) void queryClient.invalidateQueries({ queryKey: ['pptx-maker', key] })
    }
    wasRunning.current = running
  }, [running, queryClient])

  if (!data) {
    return error ? (
      <ErrorNotice className="mb-4" message={(error as Error).message} askAgent />
    ) : null
  }

  // The optional steps draw the slide previews; decks are made without them.
  const optionalOpen = data.steps.filter(
    (s) => s.optional && (s.state === 'missing' || s.state === 'error'),
  )
  if (data.ready && optionalOpen.length === 0) return null

  // Ready to make decks, a preview step still open: the slim, optional version.
  const optionalOnly = data.ready
  const steps = optionalOnly ? optionalOpen : data.steps
  const busy = running || start.isPending

  return (
    <Card className="mb-4 animate-rise" data-testid="pptx-setup">
      <div className="flex items-start gap-3 flex-wrap">
        <Wrench className="lucide-inline text-accent shrink-0 mt-0.5" />
        <div className="flex-1 min-w-[240px]">
          <div className="text-sm text-text font-medium">
            {optionalOnly
              ? i18nT('apps.pptxMaker.setupCard.optional_title')
              : i18nT('apps.pptxMaker.setupCard.title')}
          </div>
          <div className="text-[12px] text-muted mt-1">
            {optionalOnly
              ? i18nT('apps.pptxMaker.setupCard.optional_intro')
              : i18nT('apps.pptxMaker.setupCard.intro', { tag: data.engineTag })}
          </div>
        </div>
        <SendBtn onClick={() => start.mutate()} disabled={busy}>
          {busy ? <Loader2 className="lucide-inline animate-spin" /> : <RotateCw className="lucide-inline" />}
          {busy ? i18nT('apps.pptxMaker.setupCard.action_running') : actionLabel(data, optionalOnly)}
        </SendBtn>
      </div>
      <ul className="mt-3 ml-1">
        {steps.map((step) => (
          <StepRow key={step.id} step={step} />
        ))}
      </ul>
      {start.isError && (
        <ErrorNotice className="mt-2" message={(start.error as Error).message} askAgent />
      )}
    </Card>
  )
}
