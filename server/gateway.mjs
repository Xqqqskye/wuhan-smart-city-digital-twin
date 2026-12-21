/**
 * Thin Edge Gateway Server (`pnpm start`).
 * Serves the built Vue SPA (`dist/`), enforces Origin/IP rate-limit/quota guardrails,
 * proxies `/api/travel*`, `/api/agent*`, and unified `/api/qwen` chat/stream/status
 * to the single Python Supervisor StateGraph Runtime (`:8002`), and handles `/api/amap*`
 * key isolation + `/api/city-connectors*` MCP bridge + `/api/qwen/search`.
 */

import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createCityGateway, sendJson } from './cityGateway.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(__dirname, '..')
const DIST_DIR = path.join(ROOT, 'dist')

function loadEnvFile(filePath) {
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

const env = {
  ...loadEnvFile(path.join(ROOT, '.env')),
  ...loadEnvFile(path.join(ROOT, '.env.local')),
  ...process.env
}

const PORT = Number(env.GATEWAY_PORT || env.PORT || 4173)
const HOST = env.GATEWAY_HOST || '127.0.0.1'
const TRAVEL_API_URL = (env.TRAVEL_API_URL || 'http://127.0.0.1:8002').replace(/\/$/, '')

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

function proxyToTravel(req, res) {
  const target = new URL(req.url, TRAVEL_API_URL)
  const upstreamReq = http.request(
    {
      hostname: target.hostname,
      port: target.port || (target.protocol === 'https:' ? 443 : 80),
      path: target.pathname + target.search,
      method: req.method,
      headers: { ...req.headers, host: target.host }
    },
    upstreamRes => {
      res.writeHead(upstreamRes.statusCode || 502, upstreamRes.headers)
      upstreamRes.pipe(res)
    }
  )
  upstreamReq.on('error', () => {
    sendJson(res, 502, { detail: '行程后端服务未启动或不可达，请检查 TRAVEL_API_URL。' })
  })
  req.pipe(upstreamReq)
}

function serveStatic(req, res) {
  if (!fs.existsSync(DIST_DIR)) {
    return sendJson(res, 503, { error: '尚未构建前端产物，请先运行 pnpm build。' })
  }
  const urlPath = decodeURIComponent(new URL(req.url, 'http://localhost').pathname)
  const safePath = path.normalize(urlPath).replace(/^(\.\.[/\\])+/, '')
  let filePath = path.join(DIST_DIR, safePath === '/' ? 'index.html' : safePath)
  if (!filePath.startsWith(DIST_DIR) || !fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
    filePath = path.join(DIST_DIR, 'index.html')
  }
  const ext = path.extname(filePath).toLowerCase()
  const cacheControl = ext === '.html' ? 'no-cache, no-store, must-revalidate' : 'public, max-age=31536000, immutable'
  res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream', 'Cache-Control': cacheControl })
  fs.createReadStream(filePath).pipe(res)
}

const gateway = createCityGateway({ ...env, UNIFIED_AGENT_URL: TRAVEL_API_URL })

const server = http.createServer((req, res) => {
  const pathname = new URL(req.url, 'http://localhost').pathname
  if (pathname.startsWith('/api/travel') || pathname.startsWith('/api/agent')) {
    return proxyToTravel(req, res)
  }

  let index = 0
  const next = () => {
    const mw = gateway.middlewares[index++]
    if (mw) {
      Promise.resolve(mw(req, res, next)).catch(err => {
        sendJson(res, 500, { error: err?.message || '网关内部错误' })
      })
    } else {
      serveStatic(req, res)
    }
  }
  next()
})

server.listen(PORT, HOST, () => {
  console.log(`[city-gateway] listening on http://${HOST}:${PORT} -> travel backend ${TRAVEL_API_URL}`)
})
