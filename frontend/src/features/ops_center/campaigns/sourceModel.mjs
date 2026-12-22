const allowed = new Set(['DATA', 'STRATEGY', 'ALPHA_LAB', 'TEMPLATE', 'AUTOPILOT', 'LIBRARY'])

export function campaignTransfer(scope, source, account = '') {
  if (!allowed.has(source.kind) || ['EXTERNAL', 'RUNNER'].includes(source.method) ||
      !/^[A-Z][A-Z0-9_]{1,11}$/.test(scope.region) || !scope.universe ||
      !Number.isInteger(scope.delay) || !scope.instrument) return null
  const { region, universe, delay, instrument } = scope
  return { href: '/ops-center/campaigns?' + new URLSearchParams({ region }),
    state: { campaignSource: { ...source, universe, delay, instrument }, account, region } }
}

function transferKey(source) {
  return JSON.stringify({ method: 'SAVED', ...source }, (_key, value) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return value
    return Object.fromEntries(Object.keys(value).sort()
      .filter(key => value[key] != null && (!Array.isArray(value[key]) || value[key].length > 0))
      .map(key => [key, value[key]]))
  })
}

export function mergeTransfers(previous, source) {
  if (!source) return previous
  const signature = transferKey(source)
  return previous.some(item => transferKey(item) === signature) ? previous : [...previous, source]
}

export function sourceEdit(before, proposal) {
  return { ...before, proposal, preview: null }
}

export function sourceWrite(previous, payload, makeId) {
  const signature = JSON.stringify(payload)
  return previous?.signature === signature ? previous : { signature, requestId: makeId() }
}
