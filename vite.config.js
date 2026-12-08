import { fileURLToPath, URL } from 'node:url'

import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import {
  CITY_AGENT_SYSTEM_PROMPT,
  CONTINUATION_SYSTEM_PROMPT,
  DEFAULT_EXTERNAL_TOOLS,
  FINAL_SYNTHESIS_SYSTEM_PROMPT,
  clampText,
  parseAgentResponse,
  sanitiseAgentContext,
  sanitiseToolResults,
  tripMetric
} from './server/agentProtocol.mjs'

async function fetchWithTimeout(url, options, timeoutMs = 30000) {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fetch(url, { ...options, signal: controller.signal })
  } finally {
    clearTimeout(timeout)
  }
}

function qwenProxy(env) {
  const apiKey = env.DASHSCOPE_API_KEY || env.QWEN_API_KEY || ''
  const apiBase = (env.QWEN_API_BASE || 'https://dashscope.aliyuncs.com/compatible-mode/v1').replace(/\/$/, '')
  const model = env.QWEN_MODEL || 'qwen-plus'
  const nativeApiBase = (env.DASHSCOPE_NATIVE_API_BASE || 'https://dashscope.aliyuncs.com/api/v1').replace(/\/$/, '')
  const searchModel = env.QWEN_SEARCH_MODEL || 'qwen-plus'
  const citySearchEnabled = env.QWEN_CITY_SEARCH_ENABLED !== 'false'
  const configuredSearchStrategy = ['turbo', 'max'].includes(env.QWEN_SEARCH_STRATEGY) ? env.QWEN_SEARCH_STRATEGY : 'turbo'
  const citySearchSites = String(env.QWEN_CITY_SEARCH_SITES || 'wuhan.gov.cn,cjn.cn,weibo.com,hubei.gov.cn')
    .split(',').map(value => value.trim()).filter(Boolean).slice(0, 25)
  const searchCache = new Map()

  const sendJson = (res, status, body) => {
    res.statusCode = status
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.end(JSON.stringify(body))
  }

  const readJson = req => new Promise((resolve, reject) => {
    let raw = ''
    req.on('data', chunk => {
      raw += chunk
      if (raw.length > 100_000) reject(new Error('请求内容过大'))
    })
    req.on('end', () => {
      try { resolve(JSON.parse(raw || '{}')) } catch { reject(new Error('请求格式无效')) }
    })
    req.on('error', reject)
  })

  const searchCityWeb = async body => {
    if (!citySearchEnabled) throw new Error('城市联网搜索已在服务端关闭')
    const city = clampText(body.city, 30) || '武汉市'
    const query = clampText(body.query, 240)
    if (!query) throw new Error('请输入要搜索的城市信息')
    const isTrip = body.kind === 'trip'
    const cacheKey = `${isTrip ? 'trip' : 'city'}:${city}:${query}`
    const cached = searchCache.get(cacheKey)
    if (cached && Date.now() - cached.at < 2 * 60 * 1000) return { ...cached.data, cached: true }

    const searchScope = isTrip
      ? '只查与这趟武汉行程直接有关的交通运营公告、临时改站或管制，以及目的地入口、排队等公开游记。优先引用官方原文。最多给 3 条，每条一到两句话，以“官方提醒”或“网友经验”开头，附生效日期和引用序号。省略无关线路或无法确认仍适用的公告。不使用 Markdown 标题和加粗。如果未发现相关公告，仅说明本次未查到，不代表没有管制。'
      : '重点覆盖最近的本地新闻、政务通报、交通突发和能被搜索引擎收录的社交媒体公开页。'
    const searchPrompt = `当前时间是 ${new Date().toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}。请联网检索与${city}相关的公开信息。${searchScope}用户问题：${query}。请给出简洁事实摘要，每一条具体事实后都必须标注对应的 [来源序号]；明确区分事件发生时间与网页发布时间。没有可引用来源时只回答“暂无足够可核验的公开信息”，不得生成网友、时间、地点或官方机构未提供的细节。`
    const requestOptions = {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: searchModel,
        input: { messages: [
          { role: 'system', content: '你是城市公开网络情报分析员，只根据本次联网检索结果回答，不补造信息。' },
          { role: 'user', content: searchPrompt }
        ] },
        parameters: {
          result_format: 'message',
          enable_search: true,
          search_options: {
            forced_search: true,
            enable_source: true,
            enable_citation: true,
            citation_format: '[<number>]',
            search_strategy: configuredSearchStrategy,
            ...(configuredSearchStrategy === 'turbo' && !isTrip ? { freshness: 7 } : {}),
            ...(configuredSearchStrategy === 'turbo' && citySearchSites.length
              ? { assigned_site_list: isTrip ? [...new Set([...citySearchSites, 'xiaohongshu.com', 'xhslink.com', 'weibo.com'])] : citySearchSites }
              : {}),
            intention_options: { prompt_intervene: `只检索与${city}直接相关的近期公开信息` }
          }
        }
      })
    }
    let upstream
    let lastNetworkError
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        upstream = await fetchWithTimeout(`${nativeApiBase}/services/aigc/text-generation/generation`, requestOptions, 30000)
        break
      } catch (error) {
        lastNetworkError = error
        if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 300 * (attempt + 1)))
      }
    }
    if (!upstream) throw new Error(`联网搜索连接失败：${lastNetworkError?.cause?.code || lastNetworkError?.message || '网络不可用'}`)
    const data = await upstream.json()
    if (!upstream.ok || data?.code) throw new Error(data?.message || data?.error?.message || '联网搜索服务暂不可用')
    const rawSources = data?.output?.search_info?.search_results || []
    const allSources = rawSources.slice(0, 20).map(source => ({
      index: Number(source.index) || 0,
      title: clampText(source.title, 180),
      url: /^https?:\/\//i.test(source.url || '') ? clampText(source.url, 800) : '',
      siteName: clampText(source.site_name, 80)
    })).filter(source => source.title && source.url)
    const cityName = city.replace(/[市县区]$/, '')
    const cityTerms = cityName === '武汉' ? ['武汉', '湖北', 'wuhan', 'hubei'] : [cityName, cityName.toLowerCase()]
    const trustedLocalHosts = ['wuhan.gov.cn', 'cjn.cn', 'hubei.gov.cn']
    const sources = allSources.filter(source => {
      const searchable = `${source.title} ${source.siteName} ${source.url}`.toLowerCase()
      let hostname = ''
      try { hostname = new URL(source.url).hostname.toLowerCase() } catch { /* URL 已在上游校验 */ }
      return (isTrip && ['xiaohongshu.com', 'xhslink.com', 'weibo.com'].some(host => hostname === host || hostname.endsWith(`.${host}`)))
        || cityTerms.some(term => term && searchable.includes(term.toLowerCase()))
        || trustedLocalHosts.some(host => hostname === host || hostname.endsWith(`.${host}`))
    }).slice(0, 10)
    const rawSummary = clampText(data?.output?.choices?.[0]?.message?.content, 8000)
    const relevantIndexes = new Set(sources.map(source => source.index))
    const citedIndexes = [...rawSummary.matchAll(/\[(\d+)\]/g)].map(match => Number(match[1]))
    const citationsValid = citedIndexes.length > 0 && citedIndexes.every(index => relevantIndexes.has(index))
    const trusted = sources.length > 0 && citationsValid
    const result = {
      source: 'Qwen 联网搜索',
      scope: '公开网页与可被搜索引擎收录的社交媒体公开页，非平台官方全量实时流',
      city,
      query,
      searchedAt: new Date().toISOString(),
      summary: trusted
        ? rawSummary
        : '联网检索已完成，但未找到带有有效来源角标且与武汉/湖北直接相关的足够信息。为避免生成未核实的城市舆情，本次不输出具体事件结论。',
      sources,
      confidence: trusted ? '有可核验来源' : '来源不足',
      cached: false
    }
    searchCache.set(cacheKey, { at: Date.now(), data: result })
    if (searchCache.size > 30) searchCache.delete(searchCache.keys().next().value)
    return result
  }

  async function tripAdvice(body) {
    const instructions = '你是武汉城市智能体。只输出 JSON，字段 advice 是一段不超过 100 字的中文。解释首选路线适合用户的原因，可与备选对比。费用沿用传入的标签，不能把过路费当成驾车总价。不能更改推荐顺序或编造信息。'
    const context = {
      preference: clampText(body.preference, 20),
      weather: clampText(body.weather, 100),
      options: Array.isArray(body.options) ? body.options.slice(0, 2).map(option => ({
        mode: clampText(option?.mode, 16),
        minutes: tripMetric(option?.minutes),
        walkingMetres: tripMetric(option?.walkingMetres),
        transfers: tripMetric(option?.transfers),
        price: clampText(option?.price, 64)
      })) : []
    }
    if (!context.options.length) throw new Error('缺少行程信息')
    const upstream = await fetchWithTimeout(`${apiBase}/chat/completions`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model, messages: [{ role: 'system', content: instructions }, { role: 'user', content: JSON.stringify(context) }],
        temperature: 0.15, max_tokens: 450, response_format: { type: 'json_object' }
      })
    }, 14000)
    if (!upstream.ok) throw new Error('AI 服务暂不可用')
    const data = await upstream.json()
    const result = JSON.parse(data?.choices?.[0]?.message?.content || '{}')
    return { advice: clampText(result.advice, 160) }
  }

  const middleware = async (req, res, next) => {
    const pathname = new URL(req.url, 'http://localhost').pathname
    if (!pathname.startsWith('/api/qwen')) return next()

    if (req.method === 'GET' && pathname === '/api/qwen/status') {
      return sendJson(res, 200, { configured: Boolean(apiKey), model, citySearchEnabled: Boolean(apiKey && citySearchEnabled), searchModel })
    }
    if (req.method === 'POST' && pathname === '/api/qwen/search') {
      if (!apiKey) return sendJson(res, 503, { error: 'Qwen 尚未配置，无法联网搜索' })
      try {
        const body = await readJson(req)
        return sendJson(res, 200, await searchCityWeb(body))
      } catch (error) {
        return sendJson(res, 502, { error: error?.message || '城市联网搜索失败' })
      }
    }
    if (req.method === 'POST' && pathname === '/api/qwen/trip') {
      if (!apiKey) return sendJson(res, 503, { error: 'AI 助手暂不可用' })
      try {
        const body = await readJson(req)
        if (body.task !== 'advice') return sendJson(res, 400, { error: '不支持的行程请求' })
        return sendJson(res, 200, await tripAdvice(body))
      } catch {
        return sendJson(res, 502, { error: 'AI 助手暂未返回结果' })
      }
    }
    if (req.method !== 'POST' || pathname !== '/api/qwen') {
      return sendJson(res, 404, { error: '接口不存在' })
    }
    if (!apiKey) {
      return sendJson(res, 503, { error: 'Qwen 尚未配置，请在 .env.local 中设置 DASHSCOPE_API_KEY' })
    }

    try {
      const body = await readJson(req)
      const messages = Array.isArray(body.messages)
        ? body.messages.slice(-16).filter(item => ['user', 'assistant'].includes(item?.role) && typeof item?.content === 'string').map(item => ({ role: item.role, content: item.content.slice(0, 5000) }))
        : []
      if (!messages.length) return sendJson(res, 400, { error: '请输入问题' })
      // Capture original user intent BEFORE appending synthetic tool result messages.
      const userRequest = messages.findLast(message => message.role === 'user')?.content || ''
      const agentContext = sanitiseAgentContext(body.context)
      const toolResults = sanitiseToolResults(body.toolResults)
      const finalSynthesis = Boolean(body.finalSynthesis)

      const systemMessages = [
        { role: 'system', content: CITY_AGENT_SYSTEM_PROMPT },
        { role: 'system', content: `当前北京时间：${new Date().toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}` },
        { role: 'system', content: `当前页面状态与长期记忆（只读）：${JSON.stringify(agentContext)}` },
        ...(toolResults.length ? [{ role: 'system', content: finalSynthesis ? FINAL_SYNTHESIS_SYSTEM_PROMPT : CONTINUATION_SYSTEM_PROMPT }] : [])
      ]
      if (toolResults.length) {
        messages.push({
          role: 'user',
          content: `本轮已执行的工具结果（JSON）：${JSON.stringify(toolResults)}`
        })
      }

      const startedAt = Date.now()
      const upstream = await fetchWithTimeout(`${apiBase}/chat/completions`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          model,
          messages: [
            ...systemMessages,
            ...messages
          ],
          temperature: finalSynthesis ? 0.2 : 0.35,
          max_tokens: 1200,
          response_format: { type: 'json_object' },
          ...(env.QWEN_ENABLE_SEARCH === 'true' ? { enable_search: true } : {})
        })
      }, 30000)
      const rawBody = await upstream.text()
      let data = {}
      try { data = JSON.parse(rawBody || '{}') } catch { data = { error: { message: 'Qwen 返回了非 JSON 响应' } } }
      if (!upstream.ok) {
        return sendJson(res, 502, { error: data?.error?.message || 'Qwen 服务暂不可用' })
      }
      const rawContent = data?.choices?.[0]?.message?.content
      const agentResponse = parseAgentResponse(rawContent, userRequest, agentContext.itinerary, {
        allowActions: !finalSynthesis
      })
      return sendJson(res, 200, {
        ...agentResponse,
        model,
        latencyMs: Date.now() - startedAt,
        ...(data?.usage ? { usage: data.usage } : {})
      })
    } catch (error) {
      return sendJson(res, 500, { error: error?.message || '助手请求失败' })
    }
  }

  return {
    name: 'qwen-local-proxy',
    configureServer(server) { server.middlewares.use(middleware) },
    configurePreviewServer(server) { server.middlewares.use(middleware) }
  }
}

function cityConnectorProxy(env) {
  const mcpUrl = String(env.CITY_MCP_SERVER_URL || '').trim()
  const mcpToken = String(env.CITY_MCP_AUTH_TOKEN || '').trim()
  const allowedTools = new Set(
    String(env.CITY_MCP_ALLOWED_TOOLS || DEFAULT_EXTERNAL_TOOLS.join(','))
      .split(',').map(value => value.trim()).filter(Boolean)
  )
  let mcpSessionId = ''
  let sessionInitPromise = null
  let rpcId = 0

  const sendJson = (res, status, body) => {
    res.statusCode = status
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.end(JSON.stringify(body))
  }

  const readJson = req => new Promise((resolve, reject) => {
    let raw = ''
    req.on('data', chunk => {
      raw += chunk
      if (raw.length > 200_000) reject(new Error('连接器请求内容过大'))
    })
    req.on('end', () => {
      try { resolve(JSON.parse(raw || '{}')) } catch { reject(new Error('连接器请求格式无效')) }
    })
    req.on('error', reject)
  })

  const decodeMcpResponse = async response => {
    const body = await response.text()
    if (!body) return {}
    if (response.headers.get('content-type')?.includes('text/event-stream')) {
      const payloads = body.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trim())
      for (const payload of payloads.reverse()) {
        try { return JSON.parse(payload) } catch { /* 继续寻找有效事件 */ }
      }
    }
    try { return JSON.parse(body) } catch { return { result: { content: [{ type: 'text', text: body.slice(0, 20_000) }] } } }
  }

  const rpcRequest = async (method, params = {}, notification = false) => {
    const headers = {
      'Content-Type': 'application/json',
      Accept: 'application/json, text/event-stream',
      ...(mcpToken ? { Authorization: `Bearer ${mcpToken}` } : {}),
      ...(mcpSessionId ? { 'Mcp-Session-Id': mcpSessionId } : {})
    }
    const payload = { jsonrpc: '2.0', method, params, ...(!notification ? { id: ++rpcId } : {}) }
    const response = await fetchWithTimeout(mcpUrl, { method: 'POST', headers, body: JSON.stringify(payload) }, 15000)
    const incomingSessionId = response.headers.get('mcp-session-id')
    if (incomingSessionId) mcpSessionId = incomingSessionId
    if (!response.ok) {
      const err = new Error(`MCP 服务返回 ${response.status}`)
      err.status = response.status
      throw err
    }
    return decodeMcpResponse(response)
  }

  const ensureMcpSession = async () => {
    if (mcpSessionId) return
    if (!sessionInitPromise) {
      sessionInitPromise = (async () => {
        const initialised = await rpcRequest('initialize', {
          protocolVersion: '2025-06-18',
          capabilities: {},
          clientInfo: { name: 'wuhan-city-agent', version: '1.0.0' }
        })
        if (initialised?.error) throw new Error(initialised.error.message || 'MCP 初始化失败')
        await rpcRequest('notifications/initialized', {}, true)
      })().finally(() => {
        sessionInitPromise = null
      })
    }
    await sessionInitPromise
  }

  const extractToolData = result => {
    const structured = result?.result?.structuredContent ?? result?.structuredContent
    if (structured !== undefined) return structured
    const content = result?.result?.content || result?.content || []
    if (!Array.isArray(content)) return result?.result ?? result
    const texts = content.filter(item => item?.type === 'text').map(item => item.text)
    if (texts.length === 1) {
      try { return JSON.parse(texts[0]) } catch { return { text: texts[0] } }
    }
    return { content }
  }

  const callMcpTool = async (tool, args) => {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        await ensureMcpSession()
        const result = await rpcRequest('tools/call', { name: tool, arguments: args })
        if (result?.error) throw new Error(result.error.message || 'MCP 工具执行失败')
        return result
      } catch (error) {
        const sessionExpired = error?.status === 404 || error?.status === 401 || /session/i.test(error?.message || '')
        if (sessionExpired && attempt === 0) {
          mcpSessionId = ''
          continue
        }
        throw error
      }
    }
  }

  const middleware = async (req, res, next) => {
    const pathname = new URL(req.url, 'http://localhost').pathname
    if (!pathname.startsWith('/api/city-connectors')) return next()
    if (req.method === 'GET' && pathname === '/api/city-connectors/status') {
      return sendJson(res, 200, {
        mcpConfigured: Boolean(mcpUrl),
        tools: mcpUrl ? [...allowedTools] : [],
        toolCatalog: [...allowedTools],
        builtIn: ['amap_route', 'amap_poi', 'amap_weather', 'open_meteo_air', 'local_traffic_sample', 'local_restriction'],
        note: mcpUrl ? 'MCP 网关已配置' : '未配置 CITY_MCP_SERVER_URL，外部实时服务保持离线'
      })
    }
    if (req.method !== 'POST' || pathname !== '/api/city-connectors/execute') {
      return sendJson(res, 404, { error: '连接器接口不存在' })
    }
    try {
      const body = await readJson(req)
      const tool = clampText(body.tool, 80).replace(/[^a-zA-Z0-9_.-]/g, '')
      if (!tool || !allowedTools.has(tool)) return sendJson(res, 403, { error: '该外部工具未加入服务端白名单' })
      if (!mcpUrl) return sendJson(res, 503, { error: 'MCP 服务尚未配置，无法获取该实时数据' })
      const args = body.arguments && typeof body.arguments === 'object' ? body.arguments : {}
      const result = await callMcpTool(tool, args)
      return sendJson(res, 200, { message: `外部工具 ${tool} 调用完成`, data: extractToolData(result) })
    } catch (error) {
      if (/session/i.test(error?.message || '')) mcpSessionId = ''
      return sendJson(res, 502, { error: error?.message || '外部城市服务调用失败' })
    }
  }

  return {
    name: 'city-connector-proxy',
    configureServer(server) { server.middlewares.use(middleware) },
    configurePreviewServer(server) { server.middlewares.use(middleware) }
  }
}

function amapProxy(env) {
  const amapKey = String(env.AMAP_WEB_SERVICE_KEY || env.VITE_AMAP_KEY || '').trim()
  const amapBase = String(env.AMAP_API_BASE || 'https://restapi.amap.com').replace(/\/$/, '')
  const cache = new Map()
  const allowedPaths = new Set([
    '/v3/ip',
    '/v3/place/text', '/v3/place/polygon', '/v5/place/text',
    '/v3/weather/weatherInfo',
    '/v3/geocode/geo', '/v3/geocode/regeo',
    '/v3/direction/driving',
    '/v5/direction/driving', '/v5/direction/walking',
    '/v5/direction/bicycling', '/v5/direction/transit/integrated'
  ])

  const sendJson = (res, status, body) => {
    res.statusCode = status
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.setHeader('Cache-Control', 'no-store')
    res.end(JSON.stringify(body))
  }

  const middleware = async (req, res, next) => {
    const requestUrl = new URL(req.url, 'http://localhost')
    const pathname = requestUrl.pathname
    if (pathname !== '/api/amap' && !pathname.startsWith('/api/amap/')) return next()
    if (req.method !== 'GET') return sendJson(res, 405, { status: '0', info: '高德代理仅支持 GET 请求', infocode: '405' })
    if (!amapKey) return sendJson(res, 503, { status: '0', info: '高德 Web 服务 Key 未配置', infocode: '10001' })

    const upstreamPath = pathname.slice('/api/amap'.length) || '/'
    if (!allowedPaths.has(upstreamPath)) {
      return sendJson(res, 404, { status: '0', info: '高德接口不在代理白名单中', infocode: '404' })
    }

    const query = new URLSearchParams(requestUrl.search)
    query.set('key', amapKey)
    query.sort()
    const targetUrl = `${amapBase}${upstreamPath}?${query.toString()}`
    const ttl = /^\/v[35]\/place\//.test(upstreamPath) ? 120000 : upstreamPath.startsWith('/v3/weather/') ? 300000 : 0
    const cached = cache.get(targetUrl)
    if (ttl && cached && Date.now() - cached.at < ttl) return sendJson(res, 200, cached.data)
    const controller = new AbortController()
    const cancel = () => { if (!res.writableEnded) controller.abort() }
    res.on('close', cancel)
    const timeout = setTimeout(() => controller.abort(), 12000)
    try {
      const upstream = await fetch(targetUrl, {
        headers: { Accept: 'application/json' },
        signal: controller.signal
      })
      const body = await upstream.text()
      let parsed
      try { parsed = JSON.parse(body) } catch { parsed = { status: '0', info: '高德返回了无法解析的数据' } }
      if (ttl && upstream.ok && parsed.status === '1') {
        cache.set(targetUrl, { at: Date.now(), data: parsed })
        if (cache.size > 150) cache.delete(cache.keys().next().value)
      }
      if (res.destroyed) return
      return sendJson(res, upstream.ok ? 200 : 502, parsed)
    } catch (error) {
      if (res.destroyed) return
      const timedOut = error?.name === 'AbortError'
      return sendJson(res, 502, {
        status: '0',
        info: timedOut ? '高德接口请求超时，请稍后重试' : '高德接口连接失败，请检查服务端网络',
        infocode: timedOut ? '408' : '502'
      })
    } finally {
      clearTimeout(timeout)
      res.off('close', cancel)
    }
  }

  return {
    name: 'amap-local-proxy',
    configureServer(server) { server.middlewares.use(middleware) },
    configurePreviewServer(server) { server.middlewares.use(middleware) }
  }
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const proxy = { '/api/travel': env.TRAVEL_API_URL || 'http://127.0.0.1:8002' }
  return {
  plugins: [vue(), qwenProxy(env), cityConnectorProxy(env), amapProxy(env)],
  server: { proxy },
  preview: { proxy },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url))
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks: {
          mapbox: ['mapbox-gl'],
          element: ['element-plus'],
          vendor: ['vue', 'vue-router', 'axios'],
        },
      },
    },
  },
  }
})
