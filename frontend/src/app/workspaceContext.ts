type Market = {
  region?: string
  universe?: string
  delay?: number
  instrument?: string
  neutralization?: string
}

type SessionState = 'verified' | 'unverified' | 'expired'

export function syntheticWorkspace() {
  return typeof document !== 'undefined' &&
    document.querySelector('meta[name="ace-environment"]')?.getAttribute('content') === 'synthetic'
}

export function workspaceContext({ accountKey, market, sessionState, synthetic = syntheticWorkspace() }: {
  accountKey?: string | null
  market?: Market
  sessionState: SessionState
  synthetic?: boolean
}) {
  return {
    accountKey: sessionState === 'verified' ? accountKey || null : null,
    market,
    sessionState,
    environment: synthetic ? 'synthetic' : sessionState === 'verified' ? 'workspace' : 'unknown',
  } as const
}

export function workspaceScopeLabel(market?: Market) {
  const delay = typeof market?.delay === 'number' && Number.isFinite(market.delay) ? 'D' + market.delay : undefined
  return [market?.region, market?.universe, delay, market?.neutralization, market?.instrument]
    .filter(Boolean).join(' · ') || 'Phạm vi chưa xác minh'
}
