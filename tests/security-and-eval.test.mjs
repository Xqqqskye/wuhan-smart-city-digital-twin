import assert from 'node:assert/strict'
import test from 'node:test'
import { routeHybrid, routeToSubAgents } from '../server/agentRouter.mjs'
import { createAgentMetrics, createSecurityGuard } from '../server/securityAndMetrics.mjs'

test('安全层：每 IP 限流、每日额度、Origin 白名单与可选 Token 鉴权生效', () => {
  const guard = createSecurityGuard({
    API_RATE_LIMIT_PER_MIN: '2',
    API_DAILY_LLM_QUOTA: '2',
    API_ACCESS_TOKEN: 'secret-token',
    API_ALLOWED_ORIGINS: 'https://city.example.com'
  })

  // Origin blocked
  const badOrigin = guard.inspect({ headers: { origin: 'https://evil.test', authorization: 'Bearer secret-token' }, socket: { remoteAddress: '1.1.1.1' } })
  assert.equal(badOrigin.ok, false)
  assert.equal(badOrigin.status, 403)

  // Missing token blocked
  const noAuth = guard.inspect({ headers: { origin: 'https://city.example.com' }, socket: { remoteAddress: '1.1.1.1' } })
  assert.equal(noAuth.ok, false)
  assert.equal(noAuth.status, 401)

  // Valid requests consume rate limit & daily quota
  const goodReq = { headers: { origin: 'https://city.example.com', authorization: 'Bearer secret-token' }, socket: { remoteAddress: '1.1.1.1' } }
  assert.equal(guard.inspect(goodReq, { consumeQuota: true }).ok, true)
  assert.equal(guard.inspect(goodReq, { consumeQuota: true }).ok, true)

  // 3rd request hits rate limit (429)
  const limited = guard.inspect(goodReq, { consumeQuota: true })
  assert.equal(limited.ok, false)
  assert.equal(limited.status, 429)
  assert.ok(limited.retryAfterSec >= 1)

  // Another IP still hits daily quota (2/2 exhausted)
  const otherIp = { headers: { origin: 'https://city.example.com', authorization: 'Bearer secret-token' }, socket: { remoteAddress: '2.2.2.2' } }
  const quotaHit = guard.inspect(otherIp, { consumeQuota: true })
  assert.equal(quotaHit.ok, false)
  assert.equal(quotaHit.status, 429)
})

test('混合路由：模糊说法触发小模型分类，明确说法零额外调用直接命中', async () => {
  let llmCalls = 0
  const clear = await routeHybrid('从武汉大学到黄鹤楼怎么走', {}, [], async () => {
    llmCalls += 1
    return ['itinerary_agent']
  })
  assert.equal(llmCalls, 0)
  assert.equal(clear.routeSource, 'fast_rules')
  assert.deepEqual(clear.subAgents, ['commute_agent'])

  const vague = routeToSubAgents('帮我安排一下周末', {})
  assert.equal(vague.confident, false)

  const hybrid = await routeHybrid('帮我安排一下周末', {}, [], async () => {
    llmCalls += 1
    return ['itinerary_agent']
  })
  assert.equal(llmCalls, 1)
  assert.equal(hybrid.routeSource, 'llm_router')
  assert.deepEqual(hybrid.subAgents, ['itinerary_agent'])
})

test('运行指标：统计路由分布、空承诺重试率、Token 与平均耗时', () => {
  const metrics = createAgentMetrics()
  metrics.recordCall({ stream: true, routeSource: 'fast_rules', subAgents: ['commute_agent'], retried: false, latencyMs: 400, usage: { prompt_tokens: 100, completion_tokens: 50 } })
  metrics.recordCall({ stream: true, routeSource: 'llm_router', subAgents: ['itinerary_agent'], retried: true, latencyMs: 600, usage: { prompt_tokens: 200, completion_tokens: 80 } })
  metrics.recordBlocked()

  const snap = metrics.snapshot()
  assert.equal(snap.totalCalls, 2)
  assert.equal(snap.streamCalls, 2)
  assert.equal(snap.avgLatencyMs, 500)
  assert.equal(snap.emptyPromiseRetryRate, 0.5)
  assert.equal(snap.llmRouterRate, 0.5)
  assert.equal(snap.blockedSecurity, 1)
  assert.equal(snap.totalPromptTokens, 300)
})
