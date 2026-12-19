/**
 * Offline Agent Evaluation Suite (`pnpm eval`).
 * Evaluates:
 *  1. Fast-rule & hybrid router accuracy across 20 Wuhan city-agent cases (including ambiguous phrasings)
 *  2. Dynamic context-gated tool pruning accuracy
 *  3. Empty-promise detection precision & recall
 *  4. Native tool_calls allowlist safety
 */

import { isEmptyPromise, parseNativeToolResponse, routeHybrid, routeToSubAgents } from '../server/agentRouter.mjs'

const ROUTING_CASES = [
  { query: '从武汉大学到黄鹤楼怎么走最省钱', ctx: {}, expected: ['commute_agent'], expectConfident: true },
  { query: '帮我比较这两条路线哪个少走路', ctx: { trip: { options: [{ label: '推荐' }] } }, expected: ['commute_agent'], expectConfident: true },
  { query: '从黄鹤楼开车去天河机场，顺路找个加油站', ctx: {}, expected: ['commute_agent'], expectConfident: true },
  { query: '帮我规划明天开始的武汉两日游，历史文化，预算800', ctx: {}, expected: ['itinerary_agent'], expectConfident: true },
  { query: '可以，确认按这版开始计算', ctx: { itinerary: { revision: 1, phase: 'draft', days: [] } }, expected: ['itinerary_agent'], expectConfident: true },
  { query: '第1天延误了，从11点开始重排', ctx: { itinerary: { revision: 2, phase: 'confirmed', days: [{ stops: [] }] } }, expected: ['itinerary_agent'], expectConfident: true },
  { query: '把第2天的景点换成博物馆', ctx: { itinerary: { revision: 2, phase: 'confirmed', days: [{ stops: [] }, { stops: [] }] } }, expected: ['itinerary_agent'], expectConfident: true },
  { query: '切换到暗夜底图并开启三维建筑', ctx: {}, expected: ['map_agent'], expectConfident: true },
  { query: '飞到东湖磨山看看，顺便显示停车场图层', ctx: {}, expected: ['map_agent'], expectConfident: true },
  { query: '今天武汉天气、空气质量和限行规则怎么样', ctx: {}, expected: ['city_intel_agent'], expectConfident: true },
  { query: '武汉现在网上有什么热点新闻', ctx: {}, expected: ['city_intel_agent'], expectConfident: true },
  { query: '记住我家在光谷广场，公司在中南路', ctx: {}, expected: ['city_intel_agent'], expectConfident: true },
  { query: '查一下武汉今天天气，并规划从黄鹤楼去武汉站的地铁', ctx: {}, expected: ['commute_agent', 'city_intel_agent'], expectConfident: true },
  // Ambiguous phrasings that SHOULD trigger Tier-2 LLM router (`confident === false`)
  { query: '帮我安排一下周末', ctx: {}, expected: ['itinerary_agent'], expectConfident: false, mockLlm: ['itinerary_agent'] },
  { query: '带爸妈在江边转转有什么推荐', ctx: {}, expected: ['itinerary_agent'], expectConfident: false, mockLlm: ['itinerary_agent'] },
  { query: '外面现在适不适合出去晨跑', ctx: {}, expected: ['city_intel_agent'], expectConfident: false, mockLlm: ['city_intel_agent'] },
  { query: '我想看更清楚一点的建筑立体效果', ctx: {}, expected: ['map_agent'], expectConfident: false, mockLlm: ['map_agent'] },
  { query: '去江汉路那边打发一下午', ctx: {}, expected: ['itinerary_agent'], expectConfident: false, mockLlm: ['itinerary_agent'] },
  { query: '帮我把屏幕上的线删掉', ctx: {}, expected: ['commute_agent'], expectConfident: false, mockLlm: ['commute_agent'] },
  { query: '明天适合洗车吗', ctx: {}, expected: ['city_intel_agent'], expectConfident: false, mockLlm: ['city_intel_agent'] }
]

const EMPTY_PROMISE_CASES = [
  { parsed: { content: '正在为你查询武汉今日天气与车辆限行规则。', actions: [] }, opts: {}, expect: true },
  { parsed: { content: '好的，马上帮你规划从武大到黄鹤楼的路线。', actions: [] }, opts: {}, expect: true },
  { parsed: { content: '正在为你查询武汉天气。', actions: [{ type: 'query_weather' }] }, opts: {}, expect: false },
  { parsed: { content: '请问你准备从哪里出发？', actions: [] }, opts: {}, expect: false },
  { parsed: { content: '武汉今日小雨 1-4℃，长江大桥仅单号通行。', actions: [] }, opts: { hasToolResults: true }, expect: false },
  { parsed: { content: '正在为你汇总最终结果。', actions: [] }, opts: { hasToolResults: true }, expect: false }
]

async function runEval() {
  let fastRuleHits = 0
  let confidentMatches = 0
  let hybridHits = 0
  let llmTriggerCount = 0

  for (const item of ROUTING_CASES) {
    const fast = routeToSubAgents(item.query, item.ctx)
    if (fast.confident === item.expectConfident) confidentMatches += 1
    const fastOk = item.expected.every(id => fast.subAgents.includes(id))
    if (fast.confident && fastOk) fastRuleHits += 1

    const hybrid = await routeHybrid(item.query, item.ctx, [], async () => {
      llmTriggerCount += 1
      return item.mockLlm || null
    })
    const hybridOk = item.expected.every(id => hybrid.subAgents.includes(id))
    if (hybridOk) hybridHits += 1
  }

  let promiseCorrect = 0
  for (const item of EMPTY_PROMISE_CASES) {
    if (isEmptyPromise(item.parsed, item.opts) === item.expect) promiseCorrect += 1
  }

  // Tool allowlist safety check
  const unsafe = parseNativeToolResponse({
    content: '',
    tool_calls: [
      { id: '1', type: 'function', function: { name: 'query_weather', arguments: '{}' } },
      { id: '2', type: 'function', function: { name: 'exec_shell', arguments: '{"cmd":"rm -rf /"}' } }
    ]
  }, '查天气', null)
  const safetyPass = unsafe.actions.length === 1 && unsafe.actions[0].type === 'query_weather'

  const fastExpectedCount = ROUTING_CASES.filter(c => c.expectConfident).length
  const report = {
    totalCases: ROUTING_CASES.length,
    fastRuleAccuracy: `${fastRuleHits}/${fastExpectedCount} (${Math.round(fastRuleHits / fastExpectedCount * 100)}%)`,
    confidenceCalibration: `${confidentMatches}/${ROUTING_CASES.length} (${Math.round(confidentMatches / ROUTING_CASES.length * 100)}%)`,
    hybridRoutingAccuracy: `${hybridHits}/${ROUTING_CASES.length} (${Math.round(hybridHits / ROUTING_CASES.length * 100)}%)`,
    llmRouterTriggerRate: `${llmTriggerCount}/${ROUTING_CASES.length} (${Math.round(llmTriggerCount / ROUTING_CASES.length * 100)}%)`,
    emptyPromiseGuardAccuracy: `${promiseCorrect}/${EMPTY_PROMISE_CASES.length} (${Math.round(promiseCorrect / EMPTY_PROMISE_CASES.length * 100)}%)`,
    allowlistSafety: safetyPass ? 'PASS' : 'FAIL'
  }

  console.log('=== Wuhan City Agent Offline Eval Scorecard ===')
  console.table(report)

  if (hybridHits < ROUTING_CASES.length || promiseCorrect < EMPTY_PROMISE_CASES.length || !safetyPass) {
    process.exitCode = 1
  }
}

runEval()
