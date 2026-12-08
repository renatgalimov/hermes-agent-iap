// agent-iap approvals in Hermes: what the local proxies are holding for a human,
// answerable from the app. The admin tokens live in the Python half
// (dashboard/plugin_api.py); this half only sees questions.
import {
  Badge,
  Button,
  EmptyState,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  atom,
  coarseElapsed,
  haptic,
  host,
  useValue
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const PAGE_PATH = '/agent-iap'
const POLL_INTERVAL_MS = 2000

// { proxies: [{ name, error, questions: [PendingView] }] } | null before the first answer.
const $pending = atom(null)
const $backendError = atom(null)

function countQuestions(pending) {
  return (pending?.proxies ?? []).reduce((total, proxy) => total + proxy.questions.length, 0)
}

function describeRequest(request) {
  return `${request.method} ${request.target} ${request.path}`
}

function QuestionRow({ ctx, proxyName, question, refresh }) {
  const answer = async (verdict, remember) => {
    haptic('tap')
    try {
      await ctx.rest('/decide', {
        method: 'POST',
        body: { proxy: proxyName, id: question.id, verdict, remember }
      })
    } catch (error) {
      host.notifyError(error, `${proxyName} did not take the answer`)
    }
    refresh()
  }

  return jsxs('div', {
    className: 'flex flex-col gap-1.5 rounded-md p-3 shadow-[inset_0_0_0_1px_var(--ui-stroke-secondary)]',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-2 text-sm',
        children: [
          jsx('span', { className: 'font-medium', children: question.agent_name }),
          jsx(Badge, { children: question.request.kind }),
          question.waiting > 1 && jsx(Badge, { children: `×${question.waiting}` }),
          jsx('span', {
            className: 'ml-auto text-xs text-(--ui-text-tertiary)',
            children: `waiting ${coarseElapsed(question.waited_ms)}`
          })
        ]
      }),
      jsx('code', { className: 'break-all text-xs', children: describeRequest(question.request) }),
      question.asked_by &&
        jsx('div', {
          className: 'text-xs text-(--ui-text-tertiary)',
          children: `asked by rule ${question.asked_by.label}`
        }),
      jsxs('div', {
        className: 'flex flex-wrap gap-1.5 pt-1',
        children: [
          jsx(Button, { size: 'sm', onClick: () => answer('allow', false), children: 'Allow once' }),
          jsx(Button, {
            size: 'sm',
            variant: 'secondary',
            onClick: () => answer('allow', true),
            children: 'Allow until quit'
          }),
          jsx(Button, { size: 'sm', variant: 'destructive', onClick: () => answer('deny', false), children: 'Deny' }),
          jsx(Button, {
            size: 'sm',
            variant: 'outline',
            onClick: () => answer('deny', true),
            children: 'Deny until quit'
          })
        ]
      })
    ]
  })
}

function ProxySection({ ctx, proxy, refresh }) {
  return jsxs('section', {
    className: 'flex flex-col gap-2',
    children: [
      jsxs('h2', {
        className: 'flex items-center gap-2 text-sm font-medium',
        children: [
          proxy.name,
          jsx('span', {
            className: 'text-xs font-normal text-(--ui-text-tertiary)',
            children: proxy.error ?? `${proxy.questions.length} waiting`
          })
        ]
      }),
      ...proxy.questions.map(question =>
        jsx(QuestionRow, { ctx, proxyName: proxy.name, question, refresh }, question.id)
      )
    ]
  })
}

function ApprovalsPage({ ctx, refresh }) {
  const pending = useValue($pending)
  const backendError = useValue($backendError)

  if (backendError && !pending) {
    return jsx(EmptyState, {
      title: 'The agent-iap backend is not answering',
      description: `${backendError} — is "agent-iap" in plugins.enabled, and was the gateway restarted?`
    })
  }

  return jsxs('div', {
    className: 'flex h-full flex-col gap-5 overflow-y-auto p-4',
    children: [
      jsx('h1', { className: 'text-base font-medium', children: 'agent-iap approvals' }),
      ...(pending?.proxies ?? []).map(proxy => jsx(ProxySection, { ctx, proxy, refresh }, proxy.name))
    ]
  })
}

function StatusChip() {
  const count = countQuestions(useValue($pending))

  return jsx('button', {
    type: 'button',
    title: 'agent-iap approvals',
    className:
      count > 0
        ? 'px-1.5 text-[0.6875rem] font-medium text-(--ui-accent)'
        : 'px-1.5 text-[0.6875rem] text-(--ui-text-tertiary)',
    onClick: () => host.navigate(PAGE_PATH),
    children: count > 0 ? `iap ${count} waiting` : 'iap'
  })
}

export default {
  id: 'agent-iap',
  name: 'agent-iap approvals',
  register(ctx) {
    const announcedQuestionIds = new Set()

    const announceNewQuestions = pending => {
      for (const proxy of pending.proxies) {
        for (const question of proxy.questions) {
          const key = `${proxy.name}:${question.id}`
          if (announcedQuestionIds.has(key)) continue
          announcedQuestionIds.add(key)
          ctx.os.notify({
            title: `${question.agent_name} asks (${proxy.name})`,
            body: describeRequest(question.request),
            activate: PAGE_PATH
          })
        }
      }
    }

    const refresh = async () => {
      try {
        const pending = await ctx.rest('/pending', { timeoutMs: 8000 })
        $pending.set(pending)
        $backendError.set(null)
        announceNewQuestions(pending)
      } catch (error) {
        $backendError.set(error instanceof Error ? error.message : String(error))
      }
    }

    refresh()
    ctx.setInterval(refresh, POLL_INTERVAL_MS)
    ctx.onDispose(() => $pending.set(null))

    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: PAGE_PATH },
        render: () => jsx(ApprovalsPage, { ctx, refresh })
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        data: { path: PAGE_PATH, label: 'Approvals', codicon: 'shield' }
      },
      {
        id: 'status',
        area: STATUSBAR_AREAS.right,
        order: 125,
        render: () => jsx(StatusChip, {})
      }
    ])
  }
}
