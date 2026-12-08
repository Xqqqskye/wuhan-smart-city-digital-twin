import assert from 'node:assert/strict';
import test from 'node:test';
import { agentActionKey, selectAgentActions } from '../src/utils/agentActions.js';

test('同一轮复用规范化后的工具结果，不重复执行', () => {
  const first = { type: 'query_weather', label: '查天气', args: { options: { city: '武汉市', days: 2 } } };
  const repeated = { type: 'query_weather', label: '再查天气', args: { options: { days: 2, city: '武汉市' } } };
  assert.deepEqual(selectAgentActions([first, repeated], new Set()), [first]);
  assert.deepEqual(selectAgentActions([repeated], new Set([agentActionKey(first)])), []);
});

test('行程写操作分批执行，天气等查询可以同批执行', () => {
  const swap = { type: 'replace_itinerary_stop', args: { revision: 3, day: 1, placeId: 'stop', keyword: '餐厅' } };
  const delay = { type: 'delay_itinerary', args: { revision: 3, day: 2, startAt: '11:00' } };
  const route = { type: 'plan_trip', args: { origin: 'A', destination: 'B' } };
  const weather = { type: 'query_weather', args: {} };
  assert.deepEqual(selectAgentActions([route, swap, delay, weather], new Set()), [swap, weather]);
  assert.equal(agentActionKey(swap), agentActionKey({ ...swap, args: { ...swap.args, revision: 4 } }));
  assert.deepEqual(selectAgentActions([delay], new Set([agentActionKey(swap)])), [delay]);
});

test('同批点对点路线使用一个规划工具，有经停点时保留导航动作', () => {
  const trip = { type: 'plan_trip', args: { origin: 'A', destination: 'B' } };
  const nav = { type: 'navigate', args: { origin: 'A', destination: 'B', waypoints: ['C'] } };
  assert.deepEqual(selectAgentActions([trip, nav], new Set()), [nav]);
});
