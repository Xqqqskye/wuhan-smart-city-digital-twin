import {
  DEFAULT_EXTERNAL_TOOLS,
  clampText,
  extractJsonObject,
  sanitiseAgentContext,
  sanitiseToolResults,
  tripMetric
} from './agentProtocol.mjs'
import {
  NATIVE_CONTINUATION_PROMPT,
  NATIVE_FINAL_SYNTHESIS_PROMPT,
  ROUTER_CLASSIFIER_PROMPT,
  isEmptyPromise,
  parseNativeToolResponse,
  routeHybrid
} from './agentRouter.mjs'
import { createAgentMetrics, createSecurityGuard } from './securityAndMetrics.mjs'

export async function fetchWithTimeout(url, options, timeoutMs = 30000) {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fetch(url, { ...options, signal: controller.signal })
  } finally {
    clearTimeout(timeout)
  }
}

export function sendJson(res, status, body, extraHeaders = {}) {
  if (res.writableEnded || res.destroyed) return
  res.statusCode = status
  res.setHeader('Content-Type', 'application/json; charset=utf-8')
  for (const [key, value] of Object.entries(extraHeaders)) res.setHeader(key, value)
  res.end(JSON.stringify(body))
}

export function readJson(req, maxBytes = 100_000) {
  return new Promise((resolve, reject) => {
    let raw = ''
    req.on('data', chunk => {
      raw += chunk
      if (raw.length > maxBytes) reject(new Error('请求内容过大'))
    })
    req.on('end', () => {
      try { resolve(JSON.parse(raw || '{}')) } catch { reject(new Error('请求格式无效')) }
    })
    req.on('error', reject)
  })
}

function writeSse(res, event, data) {
  if (res.writableEnded || res.destroyed) return
  res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
}

/**
 * Shared middleware bundle used by both Vite dev/preview and standalone `server/gateway.mjs`.
 */
export function createCityGateway(env = {}) {
  const security = createSecurityGuard(env)
  const metrics = createAgentMetrics()
  const unifiedAgentUrl = env.UNIFIED_AGENT_PROXY === 'false'
    ? ''
    : String(env.UNIFIED_AGENT_URL || '').trim().replace(/\/$/, '')

  async function proxyToUnifiedAgent(req, res, pathname, body = null) {
    const targetUrl = `${unifiedAgentUrl}${pathname}`
    const isStream = pathname.endsWith('/stream')
    const upstream = await fetchWithTimeout(targetUrl, {
      method: req.method,
      headers: {
        ...(req.method !== 'GET' ? { 'Content-Type': 'application/json' } : {}),
        Accept: isStream ? 'text/event-stream' : 'application/json'
      },
      ...(req.method !== 'GET' && body !== null ? { body: JSON.stringify(body) } : {})
    }, isStream ? 40000 : 30000)

    if (isStream && upstream.ok && upstream.body) {
      res.statusCode = 200
      res.setHeader('Content-Type', 'text/event-stream; charset=utf-8')
      res.setHeader('Cache-Control', 'no-cache, no-transform')
      res.setHeader('Connection', 'keep-alive')
      const reader = upstream.body.getReader()
      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        if (!res.writableEnded && !res.destroyed) res.write(Buffer.from(value))
      }
      if (!res.writableEnded && !res.destroyed) res.end()
      return true
    }

    const raw = await upstream.text()
    if (!res.writableEnded && !res.destroyed) {
      res.statusCode = upstream.status || 502
      res.setHeader('Content-Type', upstream.headers.get('content-type') || 'application/json; charset=utf-8')
      res.end(raw)
    }
    return true
  }

  const apiKey = env.DASHSCOPE_API_KEY || env.QWEN_API_KEY || ''
  const apiBase = (env.QWEN_API_BASE || 'https://dashscope.aliyuncs.com/compatible-mode/v1').replace(/\/$/, '')
  const model = env.QWEN_MODEL || 'qwen-plus'
  const routerModel = env.QWEN_ROUTER_MODEL || model
  const nativeApiBase = (env.DASHSCOPE_NATIVE_API_BASE || 'https://dashscope.aliyuncs.com/api/v1').replace(/\/$/, '')
  const searchModel = env.QWEN_SEARCH_MODEL || 'qwen-plus'
  const citySearchEnabled = env.QWEN_CITY_SEARCH_ENABLED !== 'false'
  const configuredSearchStrategy = ['turbo', 'max'].includes(env.QWEN_SEARCH_STRATEGY) ? env.QWEN_SEARCH_STRATEGY : 'turbo'
  const citySearchSites = String(env.QWEN_CITY_SEARCH_SITES || 'wuhan.gov.cn,cjn.cn,weibo.com,hubei.gov.cn')
    .split(',').map(value => value.trim()).filter(Boolean).slice(0, 25)
  const searchCache = new Map()

  // Tier-2 lightweight LLM intent classifier for ambiguous requests
  const classifyIntentWithLLM = async (userRequest, agentContext) => {
    if (!apiKey) return null
    const upstream = await fetchWithTimeout(`${apiBase}/chat/completions`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: routerModel,
        temperature: 0,
        max_tokens: 80,
        response_format: { type: 'json_object' },
        messages: [
          { role: 'system', content: ROUTER_CLASSIFIER_PROMPT },
          {
            role: 'user',
            content: JSON.stringify({
              query: clampText(userRequest, 240),
              hasTrip: Boolean(agentContext?.trip),
              itineraryPhase: agentContext?.itinerary?.phase || null
            })
          }
        ]
      })
    }, 8000)
    if (!upstream.ok) return null
    const data = await upstream.json()
    const parsed = extractJsonObject(data?.choices?.[0]?.message?.content || '')
    return Array.isArray(parsed?.agents) ? parsed.agents : null
  }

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
        input: {
          messages: [
            { role: 'system', content: '你是城市公开网络情报分析员，只根据本次联网检索结果回答，不补造信息。' },
            { role: 'user', content: searchPrompt }
          ]
        },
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
      try { hostname = new URL(source.url).hostname.toLowerCase() } catch { /* ignore */ }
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
        model,
        messages: [{ role: 'system', content: instructions }, { role: 'user', content: JSON.stringify(context) }],
        temperature: 0.15,
        max_tokens: 450,
        response_format: { type: 'json_object' }
      })
    }, 14000)
    if (!upstream.ok) throw new Error('AI 服务暂不可用')
    const data = await upstream.json()
    const result = JSON.parse(data?.choices?.[0]?.message?.content || '{}')
    return { advice: clampText(result.advice, 160) }
  }

  const prepareChatTurn = async body => {
    const messages = Array.isArray(body.messages)
      ? body.messages.slice(-16)
          .filter(item => ['user', 'assistant'].includes(item?.role) && typeof item?.content === 'string')
          .map(item => ({ role: item.role, content: item.content.slice(0, 5000) }))
      : []
    if (!messages.length) return { error: { status: 400, message: '请输入问题' } }
    const userRequest = messages.findLast(message => message.role === 'user')?.content || ''
    const agentContext = sanitiseAgentContext(body.context)
    const toolResults = sanitiseToolResults(body.toolResults)
    const finalSynthesis = Boolean(body.finalSynthesis)

    const route = await routeHybrid(userRequest, agentContext, toolResults, classifyIntentWithLLM)

    const systemMessages = [
      { role: 'system', content: route.systemPrompt },
      { role: 'system', content: `当前北京时间：${new Date().toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}` },
      { role: 'system', content: `当前页面状态与长期记忆（只读）：${JSON.stringify(agentContext)}` },
      ...(toolResults.length ? [{ role: 'system', content: finalSynthesis ? NATIVE_FINAL_SYNTHESIS_PROMPT : NATIVE_CONTINUATION_PROMPT }] : [])
    ]
    if (toolResults.length) {
      messages.push({
        role: 'user',
        content: `本轮已执行的工具结果（JSON）：${JSON.stringify(toolResults)}`
      })
    }
    return { messages, systemMessages, userRequest, agentContext, toolResults, finalSynthesis, route }
  }

  const callQwenOnce = async ({ systemMessages, messages, route, finalSynthesis, toolChoice = 'auto' }) => {
    const useTools = !finalSynthesis && route.tools.length > 0
    const upstream = await fetchWithTimeout(`${apiBase}/chat/completions`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        messages: [...systemMessages, ...messages],
        temperature: finalSynthesis ? 0.2 : 0.3,
        max_tokens: 1200,
        ...(useTools ? { tools: route.tools, tool_choice: toolChoice, parallel_tool_calls: true } : {}),
        ...(env.QWEN_ENABLE_SEARCH === 'true' ? { enable_search: true } : {})
      })
    }, 30000)
    const rawBody = await upstream.text()
    let parsedBody = {}
    try { parsedBody = JSON.parse(rawBody || '{}') } catch { parsedBody = { error: { message: 'Qwen 返回了非 JSON 响应' } } }
    return { ok: upstream.ok, data: parsedBody }
  }

  const callQwenStream = async ({ systemMessages, messages, route, finalSynthesis, onDelta }) => {
    const useTools = !finalSynthesis && route.tools.length > 0
    const upstream = await fetchWithTimeout(`${apiBase}/chat/completions`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        stream: true,
        stream_options: { include_usage: true },
        messages: [...systemMessages, ...messages],
        temperature: finalSynthesis ? 0.2 : 0.3,
        max_tokens: 1200,
        ...(useTools ? { tools: route.tools, tool_choice: 'auto', parallel_tool_calls: true } : {}),
        ...(env.QWEN_ENABLE_SEARCH === 'true' ? { enable_search: true } : {})
      })
    }, 30000)
    if (!upstream.ok) {
      const rawErr = await upstream.text().catch(() => '')
      let errMsg = 'Qwen 流式服务暂不可用'
      try { errMsg = JSON.parse(rawErr)?.error?.message || errMsg } catch { /* ignore */ }
      return { ok: false, error: errMsg }
    }
    const reader = upstream.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let fullContent = ''
    const toolMap = new Map()
    let usage = null

    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split(/\r?\n/)
      buffer = lines.pop() || ''
      for (const line of lines) {
        const trimmed = line.trim()
        if (!trimmed.startsWith('data:')) continue
        const payload = trimmed.slice(5).trim()
        if (!payload || payload === '[DONE]') continue
        let chunk
        try { chunk = JSON.parse(payload) } catch { continue }
        if (chunk.usage) usage = chunk.usage
        const delta = chunk.choices?.[0]?.delta
        if (!delta) continue
        if (typeof delta.content === 'string' && delta.content) {
          fullContent += delta.content
          onDelta(delta.content)
        }
        if (Array.isArray(delta.tool_calls)) {
          for (const tc of delta.tool_calls) {
            const idx = tc.index ?? 0
            if (!toolMap.has(idx)) {
              toolMap.set(idx, { id: tc.id || `call_${idx}`, type: 'function', function: { name: '', arguments: '' } })
            }
            const entry = toolMap.get(idx)
            if (tc.id) entry.id = tc.id
            if (tc.function?.name) entry.function.name += tc.function.name
            if (tc.function?.arguments) entry.function.arguments += tc.function.arguments
          }
        }
      }
    }
    const tool_calls = [...toolMap.entries()].sort((a, b) => a[0] - b[0]).map(([, entry]) => entry)
    return { ok: true, message: { content: fullContent, ...(tool_calls.length ? { tool_calls } : {}) }, usage }
  }

  const qwenMiddleware = async (req, res, next) => {
    const pathname = new URL(req.url, 'http://localhost').pathname
    if (pathname === '/api/metrics' && req.method === 'GET') {
      return sendJson(res, 200, metrics.snapshot(security.snapshot()))
    }
    if (!pathname.startsWith('/api/qwen')) return next()

    if (req.method === 'GET' && pathname === '/api/qwen/status') {
      if (unifiedAgentUrl) {
        try {
          const upstream = await fetchWithTimeout(`${unifiedAgentUrl}/api/agent/status`, { method: 'GET' }, 5000)
          if (upstream.ok) {
            const data = await upstream.json()
            return sendJson(res, 200, { ...data, security: security.snapshot() })
          }
        } catch { /* fallback to local status below */ }
      }
      return sendJson(res, 200, {
        configured: Boolean(apiKey),
        runtime: unifiedAgentUrl ? 'python_supervisor_stategraph' : 'node_gateway',
        model,
        routerModel,
        citySearchEnabled: Boolean(apiKey && citySearchEnabled),
        searchModel,
        streaming: true,
        security: security.snapshot()
      })
    }

    // Enforce security guard on all POST /api/qwen* endpoints
    const guard = security.inspect(req, { consumeQuota: pathname === '/api/qwen' || pathname === '/api/qwen/stream' })
    if (!guard.ok) {
      metrics.recordBlocked()
      return sendJson(res, guard.status, { error: guard.error }, guard.retryAfterSec ? { 'Retry-After': String(guard.retryAfterSec) } : {})
    }

    if (req.method === 'POST' && pathname === '/api/qwen/search') {
      if (!apiKey) return sendJson(res, 503, { error: 'Qwen 尚未配置，无法联网搜索' })
      try {
        const body = await readJson(req)
        return sendJson(res, 200, await searchCityWeb(body))
      } catch (error) {
        metrics.recordError()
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
        metrics.recordError()
        return sendJson(res, 502, { error: 'AI 助手暂未返回结果' })
      }
    }
    if (req.method !== 'POST' || (pathname !== '/api/qwen' && pathname !== '/api/qwen/stream')) {
      return sendJson(res, 404, { error: '接口不存在' })
    }
    if (!apiKey) {
      return sendJson(res, 503, { error: 'Qwen 尚未配置，请在 .env.local 中设置 DASHSCOPE_API_KEY' })
    }

    const isStream = pathname === '/api/qwen/stream'
    try {
      const body = await readJson(req)
      if (unifiedAgentUrl) {
        const startedAt = Date.now()
        const targetPath = isStream ? '/api/agent/chat/stream' : '/api/agent/chat'
        await proxyToUnifiedAgent(req, res, targetPath, body)
        metrics.recordCall({
          stream: isStream,
          routeSource: 'python_supervisor',
          subAgents: ['unified_supervisor'],
          mode: 'proxied',
          retried: false,
          latencyMs: Date.now() - startedAt,
          usage: null
        })
        return
      }
      const prepared = await prepareChatTurn(body)
      if (prepared.error) return sendJson(res, prepared.error.status, { error: prepared.error.message })
      const { systemMessages, messages, userRequest, agentContext, toolResults, finalSynthesis, route } = prepared
      const useTools = !finalSynthesis && route.tools.length > 0
      const startedAt = Date.now()

      if (isStream) {
        res.statusCode = 200
        res.setHeader('Content-Type', 'text/event-stream; charset=utf-8')
        res.setHeader('Cache-Control', 'no-cache, no-transform')
        res.setHeader('Connection', 'keep-alive')
        writeSse(res, 'route', {
          id: route.id,
          label: route.label,
          subAgents: route.subAgents,
          routeSource: route.routeSource,
          toolCount: route.tools.length
        })
        const streamed = await callQwenStream({
          systemMessages,
          messages,
          route,
          finalSynthesis,
          onDelta: text => writeSse(res, 'delta', { text })
        })
        if (!streamed.ok) {
          metrics.recordError()
          writeSse(res, 'error', { error: streamed.error })
          return res.end()
        }
        let agentResponse = parseNativeToolResponse(streamed.message, userRequest, agentContext.itinerary, {
          allowActions: !finalSynthesis
        })
        let usage = streamed.usage
        let retried = false
        if (isEmptyPromise(agentResponse, { hasTools: useTools, hasToolResults: toolResults.length > 0 })) {
          retried = true
          const second = await callQwenOnce({ systemMessages, messages, route, finalSynthesis: false, toolChoice: 'required' })
          if (second.ok) {
            const retryResponse = parseNativeToolResponse(second.data?.choices?.[0]?.message || {}, userRequest, agentContext.itinerary, {
              allowActions: true
            })
            if (retryResponse.actions.length) {
              agentResponse = retryResponse
              usage = second.data?.usage || usage
            }
          }
        }
        const latencyMs = Date.now() - startedAt
        metrics.recordCall({
          stream: true,
          routeSource: route.routeSource,
          subAgents: route.subAgents,
          mode: agentResponse.mode,
          retried,
          latencyMs,
          usage
        })
        writeSse(res, 'done', {
          ...agentResponse,
          agent: {
            id: route.id,
            label: route.label,
            subAgents: route.subAgents,
            routeSource: route.routeSource,
            toolCount: route.tools.length,
            mode: agentResponse.mode,
            retried
          },
          model,
          latencyMs,
          ...(usage ? { usage } : {})
        })
        return res.end()
      }

      let { ok, data } = await callQwenOnce({ systemMessages, messages, route, finalSynthesis, toolChoice: 'auto' })
      if (!ok) {
        metrics.recordError()
        return sendJson(res, 502, { error: data?.error?.message || 'Qwen 服务暂不可用' })
      }
      let agentResponse = parseNativeToolResponse(data?.choices?.[0]?.message || {}, userRequest, agentContext.itinerary, {
        allowActions: !finalSynthesis
      })
      let retried = false
      if (isEmptyPromise(agentResponse, { hasTools: useTools, hasToolResults: toolResults.length > 0 })) {
        retried = true
        const second = await callQwenOnce({ systemMessages, messages, route, finalSynthesis: false, toolChoice: 'required' })
        if (second.ok) {
          const retryResponse = parseNativeToolResponse(second.data?.choices?.[0]?.message || {}, userRequest, agentContext.itinerary, {
            allowActions: true
          })
          if (retryResponse.actions.length) {
            agentResponse = retryResponse
            data = second.data
          }
        }
      }
      const latencyMs = Date.now() - startedAt
      metrics.recordCall({
        stream: false,
        routeSource: route.routeSource,
        subAgents: route.subAgents,
        mode: agentResponse.mode,
        retried,
        latencyMs,
        usage: data?.usage || null
      })
      return sendJson(res, 200, {
        ...agentResponse,
        agent: {
          id: route.id,
          label: route.label,
          subAgents: route.subAgents,
          routeSource: route.routeSource,
          toolCount: route.tools.length,
          mode: agentResponse.mode,
          retried
        },
        model,
        latencyMs,
        ...(data?.usage ? { usage: data.usage } : {})
      })
    } catch (error) {
      metrics.recordError()
      if (isStream && res.headersSent) {
        writeSse(res, 'error', { error: error?.message || '助手请求失败' })
        return res.end()
      }
      return sendJson(res, 500, { error: error?.message || '助手请求失败' })
    }
  }

  // --- MCP City Connector Middleware ---
  const mcpUrl = String(env.CITY_MCP_SERVER_URL || '').trim()
  const mcpToken = String(env.CITY_MCP_AUTH_TOKEN || '').trim()
  const allowedTools = new Set(
    String(env.CITY_MCP_ALLOWED_TOOLS || DEFAULT_EXTERNAL_TOOLS.join(','))
      .split(',').map(value => value.trim()).filter(Boolean)
  )
  let mcpSessionId = ''
  let sessionInitPromise = null
  let rpcId = 0

  const decodeMcpResponse = async response => {
    const body = await response.text()
    if (!body) return {}
    if (response.headers.get('content-type')?.includes('text/event-stream')) {
      const payloads = body.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trim())
      for (const payload of payloads.reverse()) {
        try { return JSON.parse(payload) } catch { /* ignore */ }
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
      })().finally(() => { sessionInitPromise = null })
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

  const connectorMiddleware = async (req, res, next) => {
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
      const body = await readJson(req, 200_000)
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

  // --- Amap Proxy Middleware ---
  const amapKey = String(env.AMAP_WEB_SERVICE_KEY || env.VITE_AMAP_KEY || '').trim()
  const amapBase = String(env.AMAP_API_BASE || 'https://restapi.amap.com').replace(/\/$/, '')
  const amapCache = new Map()
  const allowedPaths = new Set([
    '/v3/ip',
    '/v3/place/text', '/v3/place/polygon', '/v5/place/text', '/v5/place/around',
    '/v3/weather/weatherInfo',
    '/v3/geocode/geo', '/v3/geocode/regeo',
    '/v3/direction/driving',
    '/v5/direction/driving', '/v5/direction/walking',
    '/v5/direction/bicycling', '/v5/direction/transit/integrated'
  ])

  const amapMiddleware = async (req, res, next) => {
    const requestUrl = new URL(req.url, 'http://localhost')
    const pathname = requestUrl.pathname
    if (pathname !== '/api/amap' && !pathname.startsWith('/api/amap/')) return next()
    if (req.method !== 'GET') return sendJson(res, 405, { status: '0', info: '高德代理仅支持 GET 请求', infocode: '405' })
    // The proxy spends our Amap quota: apply origin allowlist + (loose) per-IP rate limit.
    const amapGuard = security.inspect(req, { tier: 'standard' })
    if (!amapGuard.ok) {
      metrics.recordBlocked()
      return sendJson(res, amapGuard.status, { status: '0', info: amapGuard.error, infocode: String(amapGuard.status) },
        amapGuard.retryAfterSec ? { 'Retry-After': String(amapGuard.retryAfterSec) } : {})
    }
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
    const cached = amapCache.get(targetUrl)
    if (ttl && cached && Date.now() - cached.at < ttl) return sendJson(res, 200, cached.data, { 'Cache-Control': 'no-store' })
    const controller = new AbortController()
    const cancel = () => { if (!res.writableEnded) controller.abort() }
    res.on('close', cancel)
    const timeout = setTimeout(() => controller.abort(), 12000)
    try {
      const upstream = await fetch(targetUrl, { headers: { Accept: 'application/json' }, signal: controller.signal })
      const body = await upstream.text()
      let parsed
      try { parsed = JSON.parse(body) } catch { parsed = { status: '0', info: '高德返回了无法解析的数据' } }
      if (ttl && upstream.ok && parsed.status === '1') {
        amapCache.set(targetUrl, { at: Date.now(), data: parsed })
        if (amapCache.size > 150) amapCache.delete(amapCache.keys().next().value)
      }
      if (res.destroyed) return
      return sendJson(res, upstream.ok ? 200 : 502, parsed, { 'Cache-Control': 'no-store' })
    } catch (error) {
      if (res.destroyed) return
      const timedOut = error?.name === 'AbortError'
      return sendJson(res, 502, {
        status: '0',
        info: timedOut ? '高德接口请求超时，请稍后重试' : '高德接口连接失败，请检查服务端网络',
        infocode: timedOut ? '408' : '502'
      }, { 'Cache-Control': 'no-store' })
    } finally {
      clearTimeout(timeout)
      res.off('close', cancel)
    }
  }

  // --- TianAPI Proxy Middleware (keeps the third-party key out of the browser bundle) ---
  // `VITE_TIANAPI_KEY` is accepted as a legacy fallback so existing `.env.local` files keep working.
  const tianapiKey = String(env.TIANAPI_KEY || env.VITE_TIANAPI_KEY || '').trim()
  const tianapiBase = String(env.TIANAPI_API_BASE || 'https://apis.tianapi.com').replace(/\/$/, '')
  const tianapiCache = new Map()
  const tianapiAllowedPaths = new Set(['/tianqi/index', '/aqi/index', '/scenic/index', '/topnews/index'])

  const tianapiMiddleware = async (req, res, next) => {
    const requestUrl = new URL(req.url, 'http://localhost')
    const pathname = requestUrl.pathname
    if (pathname !== '/api/tianapi' && !pathname.startsWith('/api/tianapi/')) return next()
    if (req.method !== 'GET') return sendJson(res, 405, { code: 405, msg: '天行代理仅支持 GET 请求' })
    const guard = security.inspect(req, { tier: 'standard' })
    if (!guard.ok) {
      metrics.recordBlocked()
      return sendJson(res, guard.status, { code: guard.status, msg: guard.error },
        guard.retryAfterSec ? { 'Retry-After': String(guard.retryAfterSec) } : {})
    }
    if (!tianapiKey) return sendJson(res, 503, { code: 503, msg: '天行数据 Key 未配置' })
    const upstreamPath = pathname.slice('/api/tianapi'.length) || '/'
    if (!tianapiAllowedPaths.has(upstreamPath)) return sendJson(res, 404, { code: 404, msg: '天行接口不在代理白名单中' })

    const query = new URLSearchParams(requestUrl.search)
    query.set('key', tianapiKey)
    query.sort()
    const targetUrl = `${tianapiBase}${upstreamPath}?${query.toString()}`
    const cached = tianapiCache.get(targetUrl)
    if (cached && Date.now() - cached.at < 5 * 60 * 1000) return sendJson(res, 200, cached.data, { 'Cache-Control': 'no-store' })
    try {
      const upstream = await fetchWithTimeout(targetUrl, { headers: { Accept: 'application/json' } }, 10000)
      let parsed
      try { parsed = JSON.parse(await upstream.text()) } catch { parsed = { code: 502, msg: '天行返回了无法解析的数据' } }
      if (upstream.ok && parsed.code === 200) {
        tianapiCache.set(targetUrl, { at: Date.now(), data: parsed })
        if (tianapiCache.size > 100) tianapiCache.delete(tianapiCache.keys().next().value)
      }
      return sendJson(res, upstream.ok ? 200 : 502, parsed, { 'Cache-Control': 'no-store' })
    } catch (error) {
      const timedOut = error?.name === 'AbortError'
      return sendJson(res, 502, { code: timedOut ? 408 : 502, msg: timedOut ? '天行接口请求超时' : '天行接口连接失败' })
    }
  }

  const middlewares = [qwenMiddleware, connectorMiddleware, amapMiddleware, tianapiMiddleware]

  return {
    security,
    metrics,
    middlewares,
    vitePlugin() {
      return {
        name: 'wuhan-city-gateway',
        configureServer(server) {
          for (const mw of middlewares) server.middlewares.use(mw)
        },
        configurePreviewServer(server) {
          for (const mw of middlewares) server.middlewares.use(mw)
        }
      }
    }
  }
}
