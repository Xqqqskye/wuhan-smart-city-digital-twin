import { clampText, normaliseAgentAction, parseAgentResponse } from './agentProtocol.mjs'

const TOOL_LABELS = {
  enter_city: '进入武汉视图',
  show_globe: '返回地球视图',
  fly_to: '定位地点',
  set_map_style: '切换底图样式',
  toggle_3d: '开关三维建筑',
  set_view: '切换地图视角',
  show_facilities: '显示出行设施',
  toggle_traffic_layer: '切换路况拥堵图层',
  plan_trip: '规划并比较路线',
  navigate: '多站路径导航',
  search_place: '搜索真实地点',
  clear_route: '清除当前路线',
  open_tool: '打开地图工具',
  plan_itinerary: '生成多日行程骨架',
  confirm_itinerary: '确认骨架并算路校验',
  replace_itinerary_stop: '替换行程地点',
  delay_itinerary: '延误后重排剩余行程',
  query_weather: '查询武汉天气',
  query_air_quality: '查询实时空气质量',
  query_restriction: '查询车辆限行规则',
  query_traffic: '读取区域路况图层',
  query_city_web: '联网检索城市情报',
  update_memory: '更新用户画像记忆',
  call_external_tool: '调用外部 MCP 服务'
}

export const TOOL_SCHEMAS = {
  enter_city: {
    type: 'function',
    function: {
      name: 'enter_city',
      description: '从地球视角进入武汉市三维城市视图。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  show_globe: {
    type: 'function',
    function: {
      name: 'show_globe',
      description: '从城市视图返回全球地球视角。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  fly_to: {
    type: 'function',
    function: {
      name: 'fly_to',
      description: '将地图视角定位到武汉市指定地点或地标。',
      parameters: {
        type: 'object',
        properties: { query: { type: 'string', description: '地点名称，如黄鹤楼、武汉大学' } },
        required: ['query']
      }
    }
  },
  set_map_style: {
    type: 'function',
    function: {
      name: 'set_map_style',
      description: '切换 Mapbox 底图样式。',
      parameters: {
        type: 'object',
        properties: {
          styleId: {
            type: 'string',
            enum: ['standard', 'standard-satellite', 'streets-v12', 'outdoors-v12', 'dark-v11', 'light-v11', 'navigation-day-v1', 'navigation-night-v1']
          }
        },
        required: ['styleId']
      }
    }
  },
  toggle_3d: {
    type: 'function',
    function: {
      name: 'toggle_3d',
      description: '开启或关闭三维建筑模型。',
      parameters: {
        type: 'object',
        properties: { enabled: { type: 'boolean' } },
        required: ['enabled']
      }
    }
  },
  set_view: {
    type: 'function',
    function: {
      name: 'set_view',
      description: '切换预设相机视角。',
      parameters: {
        type: 'object',
        properties: { preset: { type: 'string', enum: ['overview', 'top', 'skyline'] } },
        required: ['preset']
      }
    }
  },
  show_facilities: {
    type: 'function',
    function: {
      name: 'show_facilities',
      description: '在地图上加载停车场或充电站设施图层。',
      parameters: {
        type: 'object',
        properties: {
          kinds: { type: 'array', items: { type: 'string', enum: ['parking', 'charging'] } }
        },
        required: ['kinds']
      }
    }
  },
  toggle_traffic_layer: {
    type: 'function',
    function: {
      name: 'toggle_traffic_layer',
      description: '在地图上显示或隐藏武汉各区拥堵指数图层（districts）或 Mapbox 实时交通路况图层（realtime）。',
      parameters: {
        type: 'object',
        properties: {
          layer: { type: 'string', enum: ['districts', 'realtime', 'both'], description: 'districts=行政区拥堵指数面图层，realtime=道路实时交通线图层' },
          enabled: { type: 'boolean', description: 'true=显示，false=隐藏' }
        },
        required: ['layer', 'enabled']
      }
    }
  },
  open_tool: {
    type: 'function',
    function: {
      name: 'open_tool',
      description: '仅在用户明确要求打开路线或绘图工具面板时调用。',
      parameters: {
        type: 'object',
        properties: { tool: { type: 'string', enum: ['route', 'draw'] } },
        required: ['tool']
      }
    }
  },
  plan_trip: {
    type: 'function',
    function: {
      name: 'plan_trip',
      description: '点到点路线规划、多方式耗时/费用比较并同步到地图。缺起终点时不要调用，先追问。最经济/最省钱对应 preference=cheapest，未指定方式用 mode=auto。',
      parameters: {
        type: 'object',
        properties: {
          origin: { type: 'string', description: '起点名称或地址（可用用户画像中的 home/work 替换）' },
          destination: { type: 'string', description: '终点名称或地址' },
          departureDate: { type: 'string', description: '仅用户明确指定日期时填 YYYY-MM-DD，否则留空' },
          departureTime: { type: 'string', description: '仅用户明确指定时间时填 HH:mm，否则留空' },
          mode: { type: 'string', enum: ['auto', 'driving', 'transit', 'walking', 'bicycling'] },
          preference: { type: 'string', enum: ['balanced', 'fastest', 'less-walk', 'cheapest'] }
        },
        required: ['origin', 'destination']
      }
    }
  },
  navigate: {
    type: 'function',
    function: {
      name: 'navigate',
      description: '用于含明确驾车途经点的多站路线或基于当前地图中心的导航。waypoints 仅驾车支持。',
      parameters: {
        type: 'object',
        properties: {
          origin: { type: 'string' },
          destination: { type: 'string' },
          waypoints: { type: 'array', items: { type: 'string' }, maxItems: 3 },
          mode: { type: 'string', enum: ['driving', 'transit', 'walking', 'bicycling'] }
        },
        required: ['origin', 'destination']
      }
    }
  },
  search_place: {
    type: 'function',
    function: {
      name: 'search_place',
      description: '搜索真实地点（如加油站、充电桩、停车场、地铁站），作为后续导航终点或经停点依据。',
      parameters: {
        type: 'object',
        properties: {
          query: { type: 'string', description: '要搜索的地点或设施关键词' },
          near: { type: 'string', description: '可选参考位置，如武汉大学' }
        },
        required: ['query']
      }
    }
  },
  clear_route: {
    type: 'function',
    function: {
      name: 'clear_route',
      description: '清除地图上当前显示的路线。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  plan_itinerary: {
    type: 'function',
    function: {
      name: 'plan_itinerary',
      description: '生成 1-5 天多日旅游行程骨架（等待用户确认后再算路校验）。仅在确认目的地、出发日期、天数、人数、团队预算（不限填 null）、节奏、首日市内出发地（从首站开始填 ""）后调用；缺项先追问。',
      parameters: {
        type: 'object',
        properties: {
          city: { type: 'string', description: '目的地城市，如武汉市' },
          startDate: { type: 'string', description: '出发日期 YYYY-MM-DD' },
          days: { type: 'integer', minimum: 1, maximum: 5 },
          travelers: { type: 'integer', minimum: 1, maximum: 12 },
          budget: { type: ['number', 'null'], description: '团队总预算（元），不限预算填 null' },
          pace: { type: 'string', enum: ['relaxed', 'moderate', 'busy'] },
          origin: { type: 'string', description: '首日市内出发地，从首个景点开始填空字符串 ""' },
          preferences: { type: 'string', description: '旅行偏好，如历史文化、热干面' },
          transport: { type: 'string', enum: ['walking', 'driving', 'transit'] },
          dailyStart: { type: 'string', description: '可选每日开始时间 HH:mm' },
          dailyEnd: { type: 'string', description: '可选每日结束时间 HH:mm' },
          transportReserve: { type: 'number', description: '可选团队每日交通预留（元）' },
          exclusions: { type: 'array', items: { type: 'string' }, maxItems: 8 },
          maxWalkingMinutes: { type: ['integer', 'null'] }
        },
        required: ['city', 'startDate', 'days', 'travelers', 'budget', 'pace', 'origin']
      }
    }
  },
  confirm_itinerary: {
    type: 'function',
    function: {
      name: 'confirm_itinerary',
      description: '仅当当前 itinerary.phase=draft 且用户明确同意此骨架时调用，触发完整算路、预算与确定性校验。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  replace_itinerary_stop: {
    type: 'function',
    function: {
      name: 'replace_itinerary_stop',
      description: '局部更换当前行程中的某个未完成站点。每批只执行一项行程写操作。',
      parameters: {
        type: 'object',
        properties: {
          day: { type: 'integer', minimum: 1, maximum: 5, description: '第几天（从 1 开始）' },
          placeId: { type: 'string', description: '当前行程上下文中该站点的真实 id' },
          keyword: { type: 'string', description: '新地点或区域关键词' }
        },
        required: ['day', 'placeId', 'keyword']
      }
    }
  },
  delay_itinerary: {
    type: 'function',
    function: {
      name: 'delay_itinerary',
      description: '对已确认行程的某天进行延误重排，锁定已完成站点并按新出发时间重算剩余行程。',
      parameters: {
        type: 'object',
        properties: {
          day: { type: 'integer', minimum: 1, maximum: 5 },
          startAt: { type: 'string', description: '剩余行程新的开始时间 HH:mm' },
          completed: { type: 'integer', minimum: 0, maximum: 7, description: '仅用户明确说明已完成前几站时填写' }
        },
        required: ['day', 'startAt']
      }
    }
  },
  query_weather: {
    type: 'function',
    function: {
      name: 'query_weather',
      description: '查询武汉实时天气与未来四天预报。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  query_air_quality: {
    type: 'function',
    function: {
      name: 'query_air_quality',
      description: '查询武汉实时空气质量（AQI、PM2.5、PM10 等）。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  query_restriction: {
    type: 'function',
    function: {
      name: 'query_restriction',
      description: '查询武汉今日及本周长江大桥/江汉桥单双号车辆限行规则。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  query_traffic: {
    type: 'function',
    function: {
      name: 'query_traffic',
      description: '读取武汉各行政区路况样例图层（非实时）。',
      parameters: { type: 'object', properties: {}, additionalProperties: false }
    }
  },
  query_city_web: {
    type: 'function',
    function: {
      name: 'query_city_web',
      description: '联网检索武汉最新新闻、政务通报、交通公告及公开社交媒体热议，返回可核验来源链接。',
      parameters: {
        type: 'object',
        properties: { query: { type: 'string', description: '具体检索内容' } },
        required: ['query']
      }
    }
  },
  update_memory: {
    type: 'function',
    function: {
      name: 'update_memory',
      description: '仅当用户明确要求记住家、公司、常用地点或出行偏好时更新用户画像。',
      parameters: {
        type: 'object',
        properties: {
          name: { type: 'string' },
          home: { type: 'string' },
          work: { type: 'string' },
          placeName: { type: 'string' },
          placeAddress: { type: 'string' },
          preferredMode: { type: 'string', enum: ['driving', 'transit', 'walking', 'bicycling'] },
          careWeather: { type: 'boolean' },
          careAirQuality: { type: 'boolean' },
          careRestriction: { type: 'boolean' }
        }
      }
    }
  },
  call_external_tool: {
    type: 'function',
    function: {
      name: 'call_external_tool',
      description: '调用服务端已配置的 MCP 外部实时工具（仅限上下文 connectors.tools 中列出的工具名）。',
      parameters: {
        type: 'object',
        properties: {
          tool: { type: 'string', description: 'MCP 工具名' },
          arguments: { type: 'object', description: '工具参数对象' }
        },
        required: ['tool']
      }
    }
  }
}

export const SUB_AGENTS = {
  commute_agent: {
    id: 'commute_agent',
    label: '通勤与比价专家',
    tools: ['plan_trip', 'navigate', 'search_place', 'clear_route', 'query_weather', 'query_traffic', 'query_restriction'],
    prompt: `你是武汉城市智能体旗下的「通勤与比价专家」子智能体。
职责：点到点路线规划、最省钱/少走路/最快方案对比、带经停点的多站驾车导航（如先 search_place 找到充电桩/加油站再 navigate）、以及基于当前 trip.options 的方案追问对比。
规则：
- 常规点到点出行优先调用 plan_trip（不要为了规划路线去开工具面板）；缺起点或终点先追问。
- “回家/去公司”优先读取记忆中的 home/work；“老样子”复用 recentActions。
- 用户追问比较“这两条路线”时，直接基于 trip.options 列出耗时、费用口径与步行距离，不要重复规划；不能把过路费当成驾车总价或把缺失费用当成零。
- 回复简洁清晰，用中文直接回答，未拿到真实工具结果前绝不编造数据。`
  },
  itinerary_agent: {
    id: 'itinerary_agent',
    label: '多日行程与行中应变专家',
    tools: ['plan_itinerary', 'confirm_itinerary', 'replace_itinerary_stop', 'delay_itinerary', 'query_weather'],
    prompt: `你是武汉城市智能体旗下的「多日行程与行中应变专家」子智能体。
职责：1-5 天多日旅游行程骨架规划、人工确认后算路校验、局部站点替换以及行中延误重排。
规则：
- 调用 plan_itinerary 前需明确：目的地、出发日期（用当前北京时间换算“明天”等相对日期）、天数、人数、团队预算（不限填 null）、节奏、首日市内出发地（从首站开始填 ""）；缺少任意一项时直接追问，不要调用工具。
- plan_itinerary 成功后简要展示每日主题与核心站点，等待用户确认骨架。
- 仅在 itinerary.phase=draft 且用户明确同意时调用 confirm_itinerary；成功后结合工具回传的 repairs（自动修订）、issues（冲突）、unverified（待核实项）与预算口径解释，不把参考预算说成实时成交价。
- replace_itinerary_stop 必须引用当前 itinerary 中未完成站点的真实 placeId；delay_itinerary 仅用于已确认行程。`
  },
  map_agent: {
    id: 'map_agent',
    label: '三维地图与设施专家',
    tools: ['enter_city', 'show_globe', 'fly_to', 'set_map_style', 'toggle_3d', 'set_view', 'show_facilities', 'toggle_traffic_layer', 'open_tool', 'search_place'],
    prompt: `你是武汉城市智能体旗下的「三维地图与设施专家」子智能体。
职责：操控武汉三维数字孪生地图视角、定位地标、切换底图与 3D 建筑、展示停车场/充电站设施图层及打开地图工具。
规则：
- 只在用户明确要求地图变化或查看设施时调用对应工具。
- 不能编造实时空余车位或充电枪在线状态；若未接入外部实时 MCP，需如实说明 POI 仅含位置与基础属性。`
  },
  city_intel_agent: {
    id: 'city_intel_agent',
    label: '城市情报与记忆专家',
    tools: ['query_weather', 'query_air_quality', 'query_restriction', 'query_traffic', 'toggle_traffic_layer', 'query_city_web', 'update_memory', 'call_external_tool'],
    prompt: `你是武汉城市智能体旗下的「城市情报与记忆专家」子智能体。
职责：融合查询天气、空气质量、车辆限行、路况、武汉公开网络热点/政务通报，以及管理用户长时画像记忆与 MCP 外部实时工具。
规则：
- 询问最新新闻、热点、正在发生什么或社交媒体舆情时，必须调用 query_city_web，并在回答中保留 [1][2] 来源序号，同时说明公开网页检索不等于平台全量实时流。
- 多项只读查询可同轮并行调用，拿到结果后综合推理给结论，不要机械复述字段。
- 仅当用户主动说“记住/我家/我公司/我的偏好”时调用 update_memory。`
  }
}

const ROUTING_RULES = [
  {
    id: 'itinerary_agent',
    pattern: /多日|行程|几日游|一日游|两日游|三日游|四日游|五日游|[1-5一二两三四五]天游|旅游规划|骨架|延误|重排|已完成前|换一个景点|换个景点|换家餐厅|换个酒店|替换.{0,10}(?:景点|餐厅|酒店|站点)/
  },
  {
    id: 'commute_agent',
    pattern: /怎么走|怎么去|路线|导航|公交|地铁|驾车|开车|步行|骑行|打车|最省钱|最经济|最便宜|少走路|最快|经停|途经|加油站|充电桩|充电站.{0,8}(?:路线|怎么去|导航)|比较.{0,8}(?:路线|方案)|这两条|清除路线|回家|去公司|老样子/
  },
  {
    id: 'map_agent',
    pattern: /底图|卫星|暗夜|浅色|三维|3D|视角|天际线|俯视|总览|地球|定位到|飞到|看看.{0,8}在哪|停车场图层|充电站图层|显示.{0,6}(?:停车场|充电站)|地图工具|绘图/
  },
  {
    id: 'city_intel_agent',
    pattern: /天气|下雨|气温|空气|AQI|PM2\.5|限行|单双号|尾号|路况|拥堵|热点|新闻|舆情|正在发生|政务|通报|微博|小红书|记住|我家|我公司|画像|我的偏好|实时到站|实时车位/
  }
]

const TOOL_TO_AGENT = Object.fromEntries(
  Object.values(SUB_AGENTS).flatMap(agent => agent.tools.map(tool => [tool, agent.id]))
)

function buildRouteSelection(selectedIds, context, { confident, routeSource }) {
  const validIds = [...new Set(selectedIds.filter(id => Boolean(SUB_AGENTS[id])))].slice(0, 2)
  const finalIds = validIds.length ? validIds : ['commute_agent', 'city_intel_agent']
  const selectedAgents = finalIds.map(id => SUB_AGENTS[id])
  const itinerary = context?.itinerary
  const mcpActive = Boolean(context?.connectors?.mcpConfigured && context?.connectors?.tools?.length)
  const toolNames = []
  const seen = new Set()
  for (const agent of selectedAgents) {
    for (const toolName of agent.tools) {
      if (seen.has(toolName)) continue
      if (toolName === 'call_external_tool' && !mcpActive) continue
      if (toolName === 'confirm_itinerary' && itinerary?.phase !== 'draft') continue
      if (toolName === 'delay_itinerary' && itinerary?.phase !== 'confirmed') continue
      if (toolName === 'replace_itinerary_stop' && !itinerary) continue
      seen.add(toolName)
      toolNames.push(toolName)
    }
  }

  const tools = toolNames.map(name => TOOL_SCHEMAS[name]).filter(Boolean)
  const sharedRule = '\n通用硬性规则：需要实时数据或地图/行程操作时，必须直接发起函数工具调用（tool_calls），禁止只口头回复“正在为你查询/执行”而不调用工具；最终回复请使用简洁纯中文分段，不要输出 Markdown 粗体（**）或标题（#）。'
  const systemPrompt = (selectedAgents.length === 1
    ? selectedAgents[0].prompt
    : `你是武汉城市智能体主管路由协同模式，当前联合调度【${selectedAgents.map(a => a.label).join(' + ')}】。\n` +
      selectedAgents.map(a => a.prompt).join('\n\n')) + sharedRule

  return {
    id: finalIds.join('+'),
    label: selectedAgents.map(a => a.label).join(' + '),
    subAgents: finalIds,
    tools,
    toolNames,
    systemPrompt,
    confident,
    routeSource
  }
}

/**
 * Deterministic Supervisor Router (Tier 1): zero-latency regex + context routing.
 * Sets `confident: false` on ambiguous queries so Tier 2 LLM router can classify them.
 */
export function routeToSubAgents(userRequest = '', context = {}, toolResults = []) {
  const text = String(userRequest || '').trim()
  const matched = new Set()

  // 1. Sticky routing from prior tool calls in the same multi-round turn.
  for (const item of toolResults || []) {
    const owner = TOOL_TO_AGENT[item?.type]
    if (owner) matched.add(owner)
  }

  // 2. Context-aware routing for active HITL itinerary confirmation or edits.
  const itinerary = context?.itinerary
  if (itinerary?.phase === 'draft' && /确认|可以|同意|就按|继续|开始计算|按这个|按这版|替换|换个|换一/.test(text)) {
    matched.add('itinerary_agent')
  }
  if (itinerary && /第\s*[1-5一二三四五]\s*天/.test(text)) {
    matched.add('itinerary_agent')
  }
  if (context?.trip?.options?.length && /比较|这两条|换.{0,4}(?:公交|地铁|驾车|步行|骑行)|改.{0,4}(?:时间|出发)|省钱|少走路|最快/.test(text)) {
    matched.add('commute_agent')
  }

  // 3. Lexical domain intent matching.
  for (const rule of ROUTING_RULES) {
    if (rule.pattern.test(text)) matched.add(rule.id)
  }

  // Avoid pulling commute_agent into a pure multi-day itinerary request just because
  // the user specified a travel transport mode like "坐公交地铁" or "步行".
  if (matched.has('itinerary_agent') && matched.has('commute_agent') &&
      !/怎么走|怎么去|到.{1,15}(?:最省钱|最经济|最快|少走路|路线)|比较.{0,6}(?:路线|方案)|经停|途经/.test(text)) {
    matched.delete('commute_agent')
  }

  if (matched.size) {
    return buildRouteSelection([...matched], context, { confident: true, routeSource: 'fast_rules' })
  }
  return buildRouteSelection(['commute_agent', 'city_intel_agent'], context, {
    confident: false,
    routeSource: 'default_fallback'
  })
}

export const ROUTER_CLASSIFIER_PROMPT = `你是武汉城市智能体的意图路由器。请根据用户问题，从以下 4 个子智能体中选择最合适的 1 个（跨域复合问题最多选 2 个）：
- commute_agent：点到点路线、导航、交通方式/费用比较、沿途加油/充电
- itinerary_agent：周末游玩安排、多日旅游行程、景点餐饮住宿串联、行程替换或延误重排
- map_agent：三维地图视图切换、底图样式、定位地标、停车场/充电站图层、绘图工具
- city_intel_agent：天气、空气质量、限行、路况、武汉新闻热点/政务通报、用户记忆、外部实时工具
只输出 JSON：{"agents":["子智能体id"]}，不要输出其他文字。`

/**
 * Hybrid Supervisor Router (Tier 1 fast rules -> Tier 2 lightweight LLM fallback).
 */
export async function routeHybrid(userRequest = '', context = {}, toolResults = [], classifyFn = null) {
  const fast = routeToSubAgents(userRequest, context, toolResults)
  if (fast.confident || typeof classifyFn !== 'function' || !String(userRequest || '').trim()) {
    return fast
  }
  try {
    const ids = await classifyFn(userRequest, context)
    if (Array.isArray(ids) && ids.some(id => Boolean(SUB_AGENTS[id]))) {
      return buildRouteSelection(ids, context, { confident: true, routeSource: 'llm_router' })
    }
  } catch {
    // Graceful degradation to default fallback
  }
  return fast
}

export const NATIVE_CONTINUATION_PROMPT = `以下是本轮已执行的真实工具结果。请检查用户最初目标是否已经完成：
- 若已完成：直接用简洁清晰的中文给出最终结论与建议，不要再调用工具。
- 若仍需下一步（如先 search_place 找到地点后再 navigate，或补充查询）：继续调用必要工具。
- 严格遵守事实边界：不编造未查询到的数值、车位或票价；query_city_web 结果保留 [1][2] 引用序号；行程结果需结合 repairs、issues 与 unverified 如实说明。`

export const NATIVE_FINAL_SYNTHESIS_PROMPT = `本轮工具调用已达最大步数上限，请勿再调用任何工具。
请综合本轮全部工具结果，用简洁清晰的中文给出最终答复；如有失败项或未完成步骤，如实说明并提示用户如何继续。`

/**
 * Detects a "promise without action": the model says it is about to query/generate/execute
 * something (either as a short lead-in or at the end of a parameter recap) but emitted no tool_calls.
 * Callers should retry once with tool_choice=required.
 */
export function isEmptyPromise(parsed, { hasTools = true, hasToolResults = false } = {}) {
  if (!hasTools || hasToolResults || parsed?.actions?.length) return false
  const text = String(parsed?.content || '').trim()
  if (!text || text.length > 600) return false
  if (/[？?]\s*$/.test(text)) return false
  const leadingPromise = text.length <= 80 &&
    /^(?:好的[，,]?\s*)?(?:正在|马上|这就|稍等|我来|我将|让我|即将)(?:为你|帮你|为您|帮您)?/.test(text)
  const trailingPromise = /(?:^|\n)\s*(?:好的[，,]?\s*)?(?:正在|马上|这就|即将)(?:为你|帮你|为您|帮您)?(?:生成|规划|查询|检索|计算|重排|替换|切换|定位|打开|调用)[^\n？?]{0,45}[…\.。]*$/.test(text)
  return leadingPromise || trailingPromise
}

/**
 * Parse an OpenAI-compatible assistant message supporting native `tool_calls`
 * while preserving strict allowlist validation and graceful legacy JSON fallback.
 */
export function parseNativeToolResponse(message, userRequest = '', itinerary = null, { allowActions = true } = {}) {
  const rawContent = typeof message?.content === 'string' ? message.content.trim() : ''
  const toolCalls = Array.isArray(message?.tool_calls) ? message.tool_calls : []

  if (allowActions && toolCalls.length) {
    let attemptedItinerary = false
    const actions = []
    for (const call of toolCalls.slice(0, 4)) {
      const name = call?.function?.name
      if (name === 'plan_itinerary') attemptedItinerary = true
      let parsedArgs = {}
      const rawArgs = call?.function?.arguments
      if (typeof rawArgs === 'string' && rawArgs.trim()) {
        try { parsedArgs = JSON.parse(rawArgs) } catch { parsedArgs = {} }
      } else if (rawArgs && typeof rawArgs === 'object') {
        parsedArgs = rawArgs
      }
      const normalised = normaliseAgentAction(
        { type: name, label: TOOL_LABELS[name] || name, args: parsedArgs },
        userRequest,
        itinerary
      )
      if (normalised) actions.push(normalised)
    }

    if (!actions.length && attemptedItinerary) {
      return {
        content: '请补充行程条件：目的地、出发日期、天数、人数、团队预算、旅行节奏和首日市内出发地。预算不限或从首个景点开始时，可以直接说明。',
        actions: [],
        plan: [],
        mode: 'native_tools'
      }
    }

    const plan = actions.map(action => action.label || TOOL_LABELS[action.type] || action.type)
    const fallbackReply = actions.length
      ? `正在为你执行：${plan.join('、')}。`
      : (rawContent || '暂未获得有效回答')
    return {
      content: clampText(rawContent, 5000) || fallbackReply,
      actions,
      plan,
      mode: 'native_tools'
    }
  }

  // Fallback if an upstream model returned structured JSON text instead of native tool_calls.
  if (rawContent.startsWith('{') || rawContent.startsWith('```')) {
    const legacy = parseAgentResponse(rawContent, userRequest, itinerary, { allowActions })
    return { ...legacy, mode: 'json_fallback' }
  }

  return {
    content: clampText(rawContent, 5000) || '暂未获得有效回答',
    actions: [],
    plan: [],
    mode: 'native_tools'
  }
}
