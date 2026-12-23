/**
 * Security guardrails (per-IP rate limiting, daily LLM quota, Origin allowlist,
 * optional API access token) and in-memory runtime telemetry for the City Agent gateway.
 */

const LLM_ROUTE_PATTERNS = [
  /^\/api\/agent\/chat(\/stream)?$/,
  /^\/api\/travel\/(draft|generate|confirm)(\/stream)?$/
]
const PUBLIC_GET_PATTERNS = [
  /^\/api\/agent\/status$/,
  /^\/api\/qwen\/status$/,
  /^\/api\/travel\/health$/,
  /^\/api\/siting\/catalog$/
]

/**
 * Decide how the edge guard treats a proxied Python-backend API request.
 * - health/status probes are public;
 * - LLM-backed POSTs use the strict per-minute bucket and consume the daily quota;
 * - every other `/api/agent*` / `/api/travel*` call is guarded (origin/token) with a looser bucket.
 */
export function classifyApiRequest(method, pathname) {
  const m = String(method || 'GET').toUpperCase()
  if (m === 'GET' && PUBLIC_GET_PATTERNS.some(re => re.test(pathname))) {
    return { guarded: false, tier: 'standard', consumeQuota: false }
  }
  if (m === 'POST' && LLM_ROUTE_PATTERNS.some(re => re.test(pathname))) {
    return { guarded: true, tier: 'llm', consumeQuota: true }
  }
  return { guarded: true, tier: 'standard', consumeQuota: false }
}

export function createSecurityGuard(env = {}) {
  const rateLimitPerMin = Math.max(1, Number(env.API_RATE_LIMIT_PER_MIN) || 30)
  const standardRateLimitPerMin = rateLimitPerMin * 10
  // X-Forwarded-For is attacker-controlled unless a trusted reverse proxy appends it.
  const trustProxy = /^(1|true|yes)$/i.test(String(env.TRUST_PROXY || ''))
  const proxyHops = Math.max(1, Number(env.TRUSTED_PROXY_HOPS) || 1)
  const dailyQuota = Math.max(1, Number(env.API_DAILY_LLM_QUOTA) || 500)
  const accessToken = String(env.API_ACCESS_TOKEN || '').trim()
  const allowedOrigins = String(env.API_ALLOWED_ORIGINS || '')
    .split(',')
    .map(v => v.trim().replace(/\/$/, ''))
    .filter(Boolean)

  const ipHits = { llm: new Map(), standard: new Map() } // tier -> ip -> number[] timestamps (ms)
  let quotaDay = new Date().toISOString().slice(0, 10)
  let quotaUsed = 0

  const clientIp = req => {
    const xff = req.headers?.['x-forwarded-for']
    if (trustProxy && typeof xff === 'string' && xff.trim()) {
      // Use the entry appended by our own trusted proxy (rightmost), never the client-supplied first one.
      const hops = xff.split(',').map(part => part.trim()).filter(Boolean)
      if (hops.length) return hops[Math.max(0, hops.length - proxyHops)]
    }
    return req.socket?.remoteAddress || '127.0.0.1'
  }

  const checkOrigin = req => {
    if (!allowedOrigins.length) return { ok: true }
    const origin = String(req.headers?.origin || '').replace(/\/$/, '')
    if (!origin) return { ok: true } // Same-origin non-CORS or server-to-server
    if (allowedOrigins.includes(origin) || allowedOrigins.includes('*')) return { ok: true }
    return { ok: false, status: 403, error: '请求来源未在服务端白名单中' }
  }

  const checkAuth = req => {
    if (!accessToken) return { ok: true }
    const auth = String(req.headers?.authorization || '')
    const headerToken = String(req.headers?.['x-api-token'] || '')
    const bearer = auth.startsWith('Bearer ') ? auth.slice(7).trim() : ''
    if (bearer === accessToken || headerToken === accessToken) return { ok: true }
    return { ok: false, status: 401, error: '未提供有效的 API 访问令牌' }
  }

  const checkRateLimit = (req, now = Date.now(), tier = 'llm') => {
    const bucket = tier === 'standard' ? ipHits.standard : ipHits.llm
    const limit = tier === 'standard' ? standardRateLimitPerMin : rateLimitPerMin
    const ip = clientIp(req)
    const cutoff = now - 60_000
    const recent = (bucket.get(ip) || []).filter(ts => ts > cutoff)
    if (recent.length >= limit) {
      const retryAfterSec = Math.max(1, Math.ceil((recent[0] + 60_000 - now) / 1000))
      bucket.set(ip, recent)
      return { ok: false, status: 429, retryAfterSec, error: `请求过于频繁，请 ${retryAfterSec} 秒后重试` }
    }
    recent.push(now)
    bucket.set(ip, recent)
    if (bucket.size > 1000) bucket.delete(bucket.keys().next().value)
    return { ok: true, remaining: limit - recent.length }
  }

  const checkDailyQuota = (now = new Date()) => {
    const today = now.toISOString().slice(0, 10)
    if (today !== quotaDay) {
      quotaDay = today
      quotaUsed = 0
    }
    if (quotaUsed >= dailyQuota) {
      return { ok: false, status: 429, error: '今日智能体调用额度已达上限，请明日再试或调高 API_DAILY_LLM_QUOTA' }
    }
    quotaUsed += 1
    return { ok: true, used: quotaUsed, limit: dailyQuota }
  }

  return {
    config: { rateLimitPerMin, standardRateLimitPerMin, dailyQuota, tokenProtected: Boolean(accessToken), allowedOrigins, trustProxy },
    checkOrigin,
    checkAuth,
    checkRateLimit,
    checkDailyQuota,
    inspect(req, { consumeQuota = false, tier = 'llm' } = {}) {
      const originRes = checkOrigin(req)
      if (!originRes.ok) return originRes
      const authRes = checkAuth(req)
      if (!authRes.ok) return authRes
      const rateRes = checkRateLimit(req, Date.now(), tier)
      if (!rateRes.ok) return rateRes
      if (consumeQuota) {
        const quotaRes = checkDailyQuota()
        if (!quotaRes.ok) return quotaRes
      }
      return { ok: true }
    },
    snapshot() {
      return {
        quotaDay,
        quotaUsed,
        dailyQuota,
        rateLimitPerMin,
        tokenProtected: Boolean(accessToken),
        originRestricted: allowedOrigins.length > 0
      }
    }
  }
}

export function createAgentMetrics() {
  const startedAt = Date.now()
  const state = {
    totalCalls: 0,
    streamCalls: 0,
    retriedEmptyPromises: 0,
    blockedSecurity: 0,
    upstreamErrors: 0,
    routeSources: { fast_rules: 0, llm_router: 0, default_fallback: 0 },
    subAgentCounts: {},
    modes: { native_tools: 0, json_fallback: 0 },
    totalLatencyMs: 0,
    totalPromptTokens: 0,
    totalCompletionTokens: 0
  }

  return {
    recordBlocked() {
      state.blockedSecurity += 1
    },
    recordError() {
      state.upstreamErrors += 1
    },
    recordCall({ stream = false, routeSource = 'fast_rules', subAgents = [], mode = 'native_tools', retried = false, latencyMs = 0, usage = null }) {
      state.totalCalls += 1
      if (stream) state.streamCalls += 1
      if (retried) state.retriedEmptyPromises += 1
      if (state.routeSources[routeSource] !== undefined) state.routeSources[routeSource] += 1
      for (const id of subAgents) state.subAgentCounts[id] = (state.subAgentCounts[id] || 0) + 1
      if (state.modes[mode] !== undefined) state.modes[mode] += 1
      state.totalLatencyMs += Number(latencyMs) || 0
      if (usage) {
        state.totalPromptTokens += Number(usage.prompt_tokens) || 0
        state.totalCompletionTokens += Number(usage.completion_tokens) || 0
      }
    },
    snapshot(securitySnapshot = null) {
      const avgLatencyMs = state.totalCalls ? Math.round(state.totalLatencyMs / state.totalCalls) : 0
      const emptyPromiseRetryRate = state.totalCalls
        ? Number((state.retriedEmptyPromises / state.totalCalls).toFixed(4))
        : 0
      const llmRouterRate = state.totalCalls
        ? Number((state.routeSources.llm_router / state.totalCalls).toFixed(4))
        : 0
      return {
        uptimeSeconds: Math.round((Date.now() - startedAt) / 1000),
        ...state,
        avgLatencyMs,
        emptyPromiseRetryRate,
        llmRouterRate,
        ...(securitySnapshot ? { security: securitySnapshot } : {})
      }
    }
  }
}
