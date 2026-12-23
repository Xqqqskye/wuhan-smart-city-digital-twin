import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { createGatewayServer } from '../server/gateway.mjs'
import { classifyApiRequest, createSecurityGuard } from '../server/securityAndMetrics.mjs'

function listen(server) {
  return new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve(server.address().port)))
}

function rawRequest(port, { method = 'GET', reqPath = '/', headers = {}, body = null } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method, path: reqPath, headers }, res => {
      let data = ''
      res.on('data', chunk => { data += chunk })
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: data }))
    })
    req.on('error', reject)
    if (body) req.write(body)
    req.end()
  })
}

async function startStack(envOverrides = {}) {
  const seen = { requests: [], closedBeforeEnd: 0 }
  const upstream = http.createServer((req, res) => {
    seen.requests.push({ url: req.url, headers: req.headers })
    if (req.url === '/api/agent/chat/stream') {
      // Never finishes on its own: lets us observe client-abort propagation.
      res.writeHead(200, { 'Content-Type': 'text/event-stream' })
      res.write('data: start\n\n')
      req.on('close', () => { seen.closedBeforeEnd += 1 })
      res.on('close', () => { seen.closedBeforeEnd += 1 })
      return
    }
    res.writeHead(200, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ ok: true, url: req.url, xff: req.headers['x-forwarded-for'] || null }))
  })
  const upstreamPort = await listen(upstream)

  const distDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gw-dist-'))
  fs.mkdirSync(path.join(distDir, 'assets'))
  fs.writeFileSync(path.join(distDir, 'index.html'), '<html>spa</html>')
  fs.writeFileSync(path.join(distDir, 'assets', 'app-abc123.js'), 'console.log(1)')
  fs.writeFileSync(path.join(distDir, 'logo.png'), 'png')

  const { server } = createGatewayServer(
    {
      TRAVEL_API_URL: `http://127.0.0.1:${upstreamPort}`,
      API_ACCESS_TOKEN: 'tok-123',
      API_RATE_LIMIT_PER_MIN: '2',
      API_DAILY_LLM_QUOTA: '100',
      ...envOverrides
    },
    { distDir }
  )
  const port = await listen(server)
  return {
    port,
    seen,
    async close() {
      server.closeAllConnections?.()
      upstream.closeAllConnections?.()
      await Promise.all([new Promise(r => server.close(r)), new Promise(r => upstream.close(r))])
      fs.rmSync(distDir, { recursive: true, force: true })
    }
  }
}

const AUTH = { authorization: 'Bearer tok-123', 'content-type': 'application/json' }

test('classifyApiRequest：健康检查公开，LLM 接口走严格桶并消耗额度，其余走宽松桶', () => {
  assert.deepEqual(classifyApiRequest('GET', '/api/travel/health'), { guarded: false, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('GET', '/api/agent/status'), { guarded: false, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('POST', '/api/agent/chat'), { guarded: true, tier: 'llm', consumeQuota: true })
  assert.deepEqual(classifyApiRequest('POST', '/api/agent/chat/stream'), { guarded: true, tier: 'llm', consumeQuota: true })
  assert.deepEqual(classifyApiRequest('POST', '/api/travel/draft/stream'), { guarded: true, tier: 'llm', consumeQuota: true })
  assert.deepEqual(classifyApiRequest('POST', '/api/travel/rag/ingest'), { guarded: true, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('GET', '/api/agent/city/pulse'), { guarded: true, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('GET', '/api/siting/catalog'), { guarded: false, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('POST', '/api/siting/evaluate'), { guarded: true, tier: 'standard', consumeQuota: false })
  assert.deepEqual(classifyApiRequest('POST', '/api/siting/hitl'), { guarded: true, tier: 'standard', consumeQuota: false })
})

test('限流按真实连接 IP 计数：默认忽略客户端伪造的 X-Forwarded-For，仅 TRUST_PROXY 时取最右侧可信跳', () => {
  const spoofed = i => ({ headers: { 'x-forwarded-for': `10.0.0.${i}` }, socket: { remoteAddress: '9.9.9.9' } })

  const direct = createSecurityGuard({ API_RATE_LIMIT_PER_MIN: '2' })
  assert.equal(direct.inspect(spoofed(1)).ok, true)
  assert.equal(direct.inspect(spoofed(2)).ok, true)
  assert.equal(direct.inspect(spoofed(3)).status, 429, '伪造 XFF 不应绕过限流')

  const behindProxy = createSecurityGuard({ API_RATE_LIMIT_PER_MIN: '2', TRUST_PROXY: '1' })
  const viaProxy = ip => ({ headers: { 'x-forwarded-for': `1.2.3.4, ${ip}` }, socket: { remoteAddress: '172.18.0.2' } })
  assert.equal(behindProxy.inspect(viaProxy('5.5.5.5')).ok, true)
  assert.equal(behindProxy.inspect(viaProxy('5.5.5.5')).ok, true)
  assert.equal(behindProxy.inspect(viaProxy('5.5.5.5')).status, 429)
  assert.equal(behindProxy.inspect(viaProxy('6.6.6.6')).ok, true, '不同真实客户端互不影响')
})

test('网关：/api/agent* 与 /api/travel* 代理同样受 Token 鉴权保护，健康检查保持公开', async () => {
  const stack = await startStack()
  try {
    const noToken = await rawRequest(stack.port, { method: 'POST', reqPath: '/api/agent/chat', headers: { 'content-type': 'application/json' }, body: '{}' })
    assert.equal(noToken.status, 401)
    const ingest = await rawRequest(stack.port, { method: 'POST', reqPath: '/api/travel/rag/ingest', headers: { 'content-type': 'application/json' }, body: '{}' })
    assert.equal(ingest.status, 401)
    assert.equal(stack.seen.requests.length, 0, '被拒绝的请求不应到达 Python 后端')

    const ok = await rawRequest(stack.port, { method: 'POST', reqPath: '/api/agent/chat', headers: AUTH, body: '{}' })
    assert.equal(ok.status, 200)
    assert.equal(JSON.parse(ok.body).url, '/api/agent/chat')

    const health = await rawRequest(stack.port, { reqPath: '/api/travel/health' })
    assert.equal(health.status, 200)
  } finally {
    await stack.close()
  }
})

test('网关：LLM 接口按 IP 严格限流（429 + Retry-After），伪造 X-Forwarded-For 无效且不会透传到后端', async () => {
  const stack = await startStack()
  try {
    const statuses = []
    let last
    for (let i = 1; i <= 3; i += 1) {
      last = await rawRequest(stack.port, {
        method: 'POST',
        reqPath: '/api/agent/chat',
        headers: { ...AUTH, 'x-forwarded-for': `203.0.113.${i}` },
        body: '{}'
      })
      statuses.push(last.status)
    }
    assert.deepEqual(statuses, [200, 200, 429])
    assert.ok(Number(last.headers['retry-after']) >= 1)

    const forwarded = stack.seen.requests[0].headers['x-forwarded-for']
    assert.ok(!String(forwarded).startsWith('203.0.113.'), `后端收到了伪造的 XFF: ${forwarded}`)
  } finally {
    await stack.close()
  }
})

test('网关：畸形 URL 返回 400、路径穿越回退到 SPA，静态资源缓存策略区分哈希资源', async () => {
  const stack = await startStack()
  try {
    const malformed = await rawRequest(stack.port, { reqPath: '/%E0%A4%A' })
    assert.equal(malformed.status, 400)

    const traversal = await rawRequest(stack.port, { reqPath: '/..%2f..%2fpackage.json' })
    assert.equal(traversal.status, 200)
    assert.equal(traversal.body, '<html>spa</html>')

    const html = await rawRequest(stack.port, { reqPath: '/platform' })
    assert.equal(html.headers['cache-control'], 'no-cache, no-store, must-revalidate')

    const hashed = await rawRequest(stack.port, { reqPath: '/assets/app-abc123.js' })
    assert.match(hashed.headers['cache-control'], /immutable/)

    const logo = await rawRequest(stack.port, { reqPath: '/logo.png' })
    assert.doesNotMatch(logo.headers['cache-control'], /immutable/)

    const alive = await rawRequest(stack.port, { reqPath: '/api/travel/health' })
    assert.equal(alive.status, 200, '畸形请求之后网关仍存活')
  } finally {
    await stack.close()
  }
})

test('网关：浏览器中断 SSE 请求时同步取消上游连接，避免继续消耗 LLM Token', async () => {
  const stack = await startStack()
  try {
    await new Promise((resolve, reject) => {
      const req = http.request(
        { host: '127.0.0.1', port: stack.port, method: 'POST', path: '/api/agent/chat/stream', headers: AUTH },
        res => {
          res.once('data', () => {
            req.destroy() // simulate closing the browser tab mid-stream
            resolve()
          })
        }
      )
      req.on('error', () => {})
      req.setTimeout(3000, () => reject(new Error('stream did not start')))
      req.end('{}')
    })
    const deadline = Date.now() + 2000
    while (stack.seen.closedBeforeEnd === 0 && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 25))
    }
    assert.ok(stack.seen.closedBeforeEnd > 0, '上游连接应在客户端断开后被关闭')
  } finally {
    await stack.close()
  }
})
