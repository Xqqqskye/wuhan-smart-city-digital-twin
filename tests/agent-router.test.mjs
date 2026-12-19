import assert from 'node:assert/strict';
import test from 'node:test';
import { isEmptyPromise, parseNativeToolResponse, routeToSubAgents } from '../server/agentRouter.mjs';

test('isEmptyPromise 识别短句与长清单末尾的空头承诺，并放过已有动作/追问/最终总结', () => {
  const promise = { content: '正在为你查询武汉今日天气与车辆限行规则。', actions: [] };
  const longRecapPromise = {
    content: '已明确您的需求：\n- 目的地：武汉市\n- 天数：2天\n- 预算：800元\n\n正在为您生成两日历史文化行程骨架……',
    actions: []
  };
  assert.equal(isEmptyPromise(promise), true);
  assert.equal(isEmptyPromise(longRecapPromise), true);
  assert.equal(isEmptyPromise({ ...promise, actions: [{ type: 'query_weather' }] }), false);
  assert.equal(isEmptyPromise(promise, { hasToolResults: true }), false);
  assert.equal(isEmptyPromise(promise, { hasTools: false }), false);
  assert.equal(isEmptyPromise({ content: '请问你从哪里出发？', actions: [] }), false);
  assert.equal(isEmptyPromise({ content: '武汉今日小雨，气温 1～4℃，建议带伞。', actions: [] }), false);
});

test('多日行程中提到坐公交地铁时只路由到 itinerary_agent，不误拉入 commute_agent', () => {
  const route = routeToSubAgents('请规划从明天开始的武汉两日游，一个人，偏好历史文化，预算800元，节奏适中，坐公交地铁。', {});
  assert.deepEqual(route.subAgents, ['itinerary_agent']);
  assert.ok(route.toolNames.includes('plan_itinerary'));
  assert.ok(!route.toolNames.includes('plan_trip'));
});

test('主管路由将通勤比价定向到 commute_agent，不暴露无关行程或地图样式工具', () => {
  const route = routeToSubAgents('从武汉大学到黄鹤楼最省钱的路线', {});
  assert.deepEqual(route.subAgents, ['commute_agent']);
  assert.ok(route.toolNames.includes('plan_trip'));
  assert.ok(!route.toolNames.includes('plan_itinerary'));
  assert.ok(!route.toolNames.includes('set_map_style'));
});

test('主管路由按行程阶段动态裁剪 confirm_itinerary 与 delay_itinerary', () => {
  const noPlan = routeToSubAgents('帮我规划武汉两日游', {});
  assert.deepEqual(noPlan.subAgents, ['itinerary_agent']);
  assert.ok(noPlan.toolNames.includes('plan_itinerary'));
  assert.ok(!noPlan.toolNames.includes('confirm_itinerary'));
  assert.ok(!noPlan.toolNames.includes('delay_itinerary'));

  const draft = routeToSubAgents('可以，确认按这版开始计算', { itinerary: { revision: 1, phase: 'draft', days: [] } });
  assert.deepEqual(draft.subAgents, ['itinerary_agent']);
  assert.ok(draft.toolNames.includes('confirm_itinerary'));
  assert.ok(!draft.toolNames.includes('delay_itinerary'));

  const confirmed = routeToSubAgents('第1天延误了，从11点重排', { itinerary: { revision: 2, phase: 'confirmed', days: [{ stops: [] }] } });
  assert.ok(confirmed.toolNames.includes('delay_itinerary'));
  assert.ok(!confirmed.toolNames.includes('confirm_itinerary'));
});

test('MCP 未配置时不注入 call_external_tool，配置后动态注入', () => {
  const offline = routeToSubAgents('今天武汉空气质量和限行怎么样', { connectors: { mcpConfigured: false, tools: [] } });
  assert.deepEqual(offline.subAgents, ['city_intel_agent']);
  assert.ok(!offline.toolNames.includes('call_external_tool'));

  const online = routeToSubAgents('查一下实时路况和天气', { connectors: { mcpConfigured: true, tools: ['realtime_traffic'] } });
  assert.ok(online.toolNames.includes('call_external_tool'));
});

test('跨域复合请求可联合路由两个子智能体', () => {
  const route = routeToSubAgents('查一下武汉今天天气，并规划从黄鹤楼去武汉站的公交路线', {});
  assert.equal(route.subAgents.length, 2);
  assert.ok(route.subAgents.includes('commute_agent'));
  assert.ok(route.subAgents.includes('city_intel_agent'));
  assert.ok(route.toolNames.includes('query_weather'));
  assert.ok(route.toolNames.includes('plan_trip'));
});

test('parseNativeToolResponse 解析并行原生 tool_calls 并经过白名单校验', () => {
  const message = {
    content: '',
    tool_calls: [
      { id: 'c1', type: 'function', function: { name: 'query_weather', arguments: '{}' } },
      { id: 'c2', type: 'function', function: { name: 'query_air_quality', arguments: '{}' } },
      { id: 'c3', type: 'function', function: { name: 'evil_shell_exec', arguments: '{}' } }
    ]
  };
  const parsed = parseNativeToolResponse(message, '查天气和空气质量', null);
  assert.equal(parsed.mode, 'native_tools');
  assert.equal(parsed.actions.length, 2);
  assert.deepEqual(parsed.actions.map(a => a.type), ['query_weather', 'query_air_quality']);
  assert.ok(parsed.content.includes('查询武汉天气'));

  const synthesis = parseNativeToolResponse(
    { content: '武汉今日小雨，AQI 63 良，建议带伞。', tool_calls: message.tool_calls },
    '查天气和空气质量',
    null,
    { allowActions: false }
  );
  assert.deepEqual(synthesis.actions, []);
  assert.equal(synthesis.content, '武汉今日小雨，AQI 63 良，建议带伞。');
});
