/**
 * Thin Edge Gateway Server (`pnpm start`).
 * Serves the built Vue SPA (`dist/`), enforces Origin/IP rate-limit/quota guardrails on EVERY
 * API surface (`/api/qwen*`, `/api/agent*`, `/api/travel*`), proxies `/api/travel*` and
 * `/api/agent*` to the single Python Supervisor StateGraph Runtime (`:8002`), and handles
 * `/api/amap*` / `/api/tianapi*` key isolation + `/api/city-connectors*` MCP bridge.
 */

import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { createCityGateway, sendJson } from './cityGateway.mjs'
import { classifyApiRequest } from './securityAndMetrics.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(__dirname, '..')

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2'
}

// Hop-by-hop / spoofable headers that must not be blindly forwarded to the Python backend.
const STRIPPED_REQUEST_HEADERS = new Set([
  'host', 'connection', 'keep-alive', 'proxy-authorization', 'te', 'trailer',
  'transfer-encoding', 'upgrade', 'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto'
])
const UPSTREAM_TIMEOUT_MS = 180_000

export function loadEnvFile(filePath) {
  const vars = {}
  if (!fs.existsSync(filePath)) return vars
  for (const line of fs.readFileSync(filePath, 'utf-8').split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eq = trimmed.indexOf('=')
    if (eq === -1) continue
    const key = trimmed.slice(0, eq).trim()
    const val = trimmed.slice(eq + 1).trim().replace(/^["']|["']$/g, '')
    if (key) vars[key] = val
  }
  return vars
}

function isLoopbackHost(host) {
  return host === '127.0.0.1' || host === 'localhost' || host === '::1'
}

/**
 * Build (but do not start) the gateway HTTP server. Exported so the security behaviour can be
 * covered by integration tests on an ephemeral port.
 */
export function createGatewayServer(env, { distDir: distDirOption = path.join(ROOT, 'dist') } = {}) {
  const distDir = path.resolve(distDirOption)
  const travelApiUrl = (env.TRAVEL_API_URL || 'http://127.0.0.1:8002').replace(/\/$/, '')
  const gateway = createCityGateway({ ...env, UNIFIED_AGENT_URL: travelApiUrl })
  const trustProxy = gateway.security.config.trustProxy

  /** Apply the shared edge guard to a proxied backend route. Returns false when the request was rejected. */
  function enforceGuard(req, res, pathname) {
    const cls = classifyApiRequest(req.method, pathname)
    if (!cls.guarded) return true
    const verdict = gateway.security.inspect(req, { consumeQuota: cls.consumeQuota, tier: cls.tier })
    if (verdict.ok) return true
    gateway.metrics.recordBlocked()
    sendJson(
      res,
      verdict.status || 429,
      { error: verdict.error },
      verdict.retryAfterSec ? { 'Retry-After': String(verdict.retryAfterSec) } : {}
    )
    return false
  }

  function proxyToTravel(req, res) {
    const target = new URL(req.url, travelApiUrl)
    const headers = {}
    for (const [key, value] of Object.entries(req.headers)) {
      if (!STRIPPED_REQUEST_HEADERS.has(key.toLowerCase())) headers[key] = value
    }
    headers.host = target.host
    headers['x-forwarded-for'] = req.socket?.remoteAddress || '127.0.0.1'

    const upstreamReq = http.request(
      {
        hostname: target.hostname,
        port: target.port || (target.protocol === 'https:' ? 443 : 80),
        path: target.pathname + target.search,
        method: req.method,
        headers
      },
      upstreamRes => {
        res.writeHead(upstreamRes.statusCode || 502, upstreamRes.headers)
        upstreamRes.pipe(res)
      }
    )
    upstreamReq.setTimeout(UPSTREAM_TIMEOUT_MS, () => {
      upstreamReq.destroy(new Error('upstream timeout'))
    })
    upstreamReq.on('error', error => {
      gateway.metrics.recordError()
      const timedOut = error?.message === 'upstream timeout'
      sendJson(res, timedOut ? 504 : 502, {
        detail: timedOut ? '行程后端响应超时，请稍后重试。' : '行程后端服务未启动或不可达，请检查 TRAVEL_API_URL。'
      })
    })
    // Browser closed the tab / aborted: stop the upstream (LLM streams keep burning tokens otherwise).
    res.on('close', () => {
      if (!res.writableFinished) upstreamReq.destroy()
    })
    req.pipe(upstreamReq)
  }

  function serveStatic(req, res, pathname) {
    if (!fs.existsSync(distDir)) {
      return sendJson(res, 503, { error: '尚未构建前端产物，请先运行 pnpm build。' })
    }
    let urlPath
    try {
      urlPath = decodeURIComponent(pathname)
    } catch {
      return sendJson(res, 400, { error: '请求路径编码无效' })
    }
    const resolved = path.resolve(distDir, `.${path.posix.normalize(`/${urlPath}`)}`)
    const insideDist = resolved === distDir || resolved.startsWith(distDir + path.sep)
    let filePath = resolved
    if (!insideDist || !fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
      filePath = path.join(distDir, 'index.html') // SPA fallback
    }
    const ext = path.extname(filePath).toLowerCase()
    const isHashedAsset = filePath.startsWith(path.join(distDir, 'assets') + path.sep)
    const cacheControl = ext === '.html'
      ? 'no-cache, no-store, must-revalidate'
      : isHashedAsset ? 'public, max-age=31536000, immutable' : 'public, max-age=3600'
    res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream', 'Cache-Control': cacheControl })
    fs.createReadStream(filePath).pipe(res)
  }

  const server = http.createServer((req, res) => {
    let pathname
    try {
      pathname = new URL(req.url, 'http://localhost').pathname
    } catch {
      return sendJson(res, 400, { error: '请求地址无效' })
    }

    if (pathname.startsWith('/api/travel') || pathname.startsWith('/api/agent') || pathname.startsWith('/api/siting')) {
      if (!enforceGuard(req, res, pathname)) return
      return proxyToTravel(req, res)
    }

    let index = 0
    const next = () => {
      const mw = gateway.middlewares[index++]
      if (!mw) return serveStatic(req, res, pathname)
      Promise.resolve(mw(req, res, next)).catch(err => {
        sendJson(res, 500, { error: err?.message || '网关内部错误' })
      })
    }
    next()
  })
  server.on('clientError', (_err, socket) => {
    if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\n\r\n')
  })

  return { server, gateway, trustProxy, travelApiUrl }
}

function main() {
  const env = {
    ...loadEnvFile(path.join(ROOT, '.env')),
    ...loadEnvFile(path.join(ROOT, '.env.local')),
    ...process.env
  }
  const port = Number(env.GATEWAY_PORT || env.PORT || 4173)
  const host = env.GATEWAY_HOST || '127.0.0.1'
  const { server, travelApiUrl } = createGatewayServer(env)

  if (!isLoopbackHost(host) && !String(env.API_ACCESS_TOKEN || '').trim()) {
    console.warn('[city-gateway] WARNING: listening on a non-loopback interface without API_ACCESS_TOKEN; ' +
      'LLM/RAG/memory endpoints are protected only by rate limits. Set API_ACCESS_TOKEN (and TRUST_PROXY=1 behind a reverse proxy).')
  }

  server.listen(port, host, () => {
    console.log(`[city-gateway] listening on http://${host}:${port} -> travel backend ${travelApiUrl}`)
  })

  const shutdown = signal => {
    console.log(`[city-gateway] ${signal} received, shutting down`)
    server.close(() => process.exit(0))
    setTimeout(() => process.exit(1), 10_000).unref()
  }
  process.on('SIGTERM', () => shutdown('SIGTERM'))
  process.on('SIGINT', () => shutdown('SIGINT'))
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) main()
