import assert from 'node:assert/strict';
import test from 'node:test';
import {
  extractJsonObject,
  normaliseAgentAction,
  parseAgentResponse,
  sanitiseToolResults
} from '../server/agentProtocol.mjs';

test('extractJsonObject 容错解析含前后说明文本与 Markdown 代码块的 JSON', () => {
  const raw = '好的，以下是执行计划：\n```json\n{"reply":"已查到天气","plan":["查天气"],"actions":[{"type":"query_weather","label":"查天气","args":{}}]}\n```\n祝出行愉快。';
  const parsed = extractJsonObject(raw);
  assert.equal(parsed.reply, '已查到天气');
  assert.equal(parsed.actions.length, 1);

  const response = parseAgentResponse(raw, '今天天气怎么样', null);
  assert.equal(response.content, '已查到天气');
  assert.equal(response.actions[0].type, 'query_weather');
});

test('finalSynthesis 模式（allowActions=false）强制清空动作列表', () => {
  const raw = JSON.stringify({
    reply: '综合天气与路线结果，推荐乘坐地铁。',
    plan: ['已完成'],
    actions: [{ type: 'query_weather', label: '查天气', args: {} }]
  });
  const response = parseAgentResponse(raw, '总结一下', null, { allowActions: false });
  assert.equal(response.content, '综合天气与路线结果，推荐乘坐地铁。');
  assert.deepEqual(response.actions, []);
});

test('confirm_itinerary 与最省钱 plan_trip 依赖原始用户意图校验', () => {
  const draftItinerary = { revision: 2, phase: 'draft', days: [] };
  assert.deepEqual(
    normaliseAgentAction({ type: 'confirm_itinerary', label: '确认', args: {} }, '可以，按这版开始计算', draftItinerary),
    { type: 'confirm_itinerary', label: '确认', args: { revision: 2 } }
  );
  assert.equal(
    normaliseAgentAction({ type: 'confirm_itinerary', label: '确认', args: {} }, '先别确认，换个景点', draftItinerary),
    null
  );
  const cheapTrip = normaliseAgentAction(
    { type: 'plan_trip', label: '规划', args: { origin: '武汉大学', destination: '黄鹤楼', mode: 'driving', preference: 'balanced' } },
    '武汉大学到黄鹤楼最省钱路线',
    null
  );
  assert.equal(cheapTrip.args.preference, 'cheapest');
  assert.equal(cheapTrip.args.mode, 'auto');
});

test('sanitiseToolResults 保留多轮 round 标记并最多保留 8 条工具结果', () => {
  const items = Array.from({ length: 10 }, (_, i) => ({
    type: 'query_weather',
    ok: true,
    round: (i % 3) + 1,
    data: { idx: i }
  }));
  const cleaned = sanitiseToolResults(items);
  assert.equal(cleaned.length, 8);
  assert.equal(cleaned[0].round, 1);
  assert.equal(cleaned[2].round, 3);
});
