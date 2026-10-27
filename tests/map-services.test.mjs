import test from 'node:test';
import assert from 'node:assert/strict';
import { fetchAmap, gcj02ToWgs84, getAmapRoute, searchPOI, searchPOIsInBounds, wgs84ToGcj02 } from '../src/utils/amapAPI.js';
import { WUHAN_BOUNDS, overviewOptions } from '../src/utils/mapView.js';
import { loadPerformanceMode, shouldRender3D } from '../src/utils/renderPreferences.js';

const reply = data => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } });
const poi = { id: 'test-poi', name: '武汉大学测试充电站', location: '114.363,30.539' };

test('流畅模式默认开启，只有精细模式的倾斜街区视角渲染三维模型', () => {
  assert.equal(loadPerformanceMode(), true);
  const view = { enabled: true, performanceMode: false, cityMode: true, zoom: 16, pitch: 50 };
  assert.equal(shouldRender3D(view), true);
  for (const change of [{ performanceMode: true }, { cityMode: false }, { enabled: false }, { pitch: 0 }, { zoom: 10 }]) {
    assert.equal(shouldRender3D({ ...view, ...change }), false);
  }
});

test('坐标转换往返误差小于两米', () => {
  const point = [114.363, 30.539];
  const restored = gcj02ToWgs84(...wgs84ToGcj02(...point));
  assert.ok(Math.abs(restored[0] - point[0]) < .00002);
  assert.ok(Math.abs(restored[1] - point[1]) < .00002);
});

test('全市视角覆盖十三个行政区，窄屏不会产生负的可视区域', () => {
  assert.ok(WUHAN_BOUNDS[0][0] < 114 && WUHAN_BOUNDS[1][0] > 115);
  assert.ok(WUHAN_BOUNDS[0][1] < 30 && WUHAN_BOUNDS[1][1] > 31);
  for (const [width, height] of [[390, 700], [1024, 600], [1920, 1080]]) {
    const view = overviewOptions(width, height);
    assert.ok(view.padding.left + view.padding.right < width);
    assert.ok(view.padding.top + view.padding.bottom < height);
    assert.equal(view.pitch, 0);
  }
});

test('取消请求会终止实际网络请求', async t => {
  t.mock.method(globalThis, 'fetch', (_url, { signal }) => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
  }));
  const controller = new AbortController();
  const request = fetchAmap('/api/amap/test', { signal: controller.signal });
  controller.abort();
  await assert.rejects(request, { name: 'AbortError' });
});

test('请求超时会返回清晰错误', async t => {
  t.mock.method(globalThis, 'fetch', (_url, { signal }) => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
  }));
  await assert.rejects(fetchAmap('/api/amap/test', { timeoutMs: 15 }), /超时/);
});

test('同一关键词的同时检索合并请求，缓存不再发送网络请求', async t => {
  let calls = 0;
  t.mock.method(globalThis, 'fetch', async url => {
    calls += 1;
    assert.ok(url.startsWith('/api/amap/'));
    assert.ok(!url.includes('key='));
    return reply({ status: '1', pois: [poi] });
  });
  const [a, b] = await Promise.all([searchPOI('测试去重地点'), searchPOI('测试去重地点')]);
  assert.deepEqual(a, b);
  assert.equal(calls, 1);
  assert.equal((await searchPOI('测试去重地点')).length, 1);
  assert.equal(calls, 1);
});

test('密钥无效不会伪装成没有找到地点', async t => {
  t.mock.method(globalThis, 'fetch', async () => reply({ status: '0', info: 'INVALID_USER_KEY', infocode: '10001' }));
  await assert.rejects(searchPOI('测试无效密钥地点'), /INVALID_USER_KEY.*10001/);
});

test('设施第一页返回后立刻报告点位，取消后不再请求下一页', async t => {
  const controller = new AbortController();
  let calls = 0;
  let firstItems;
  t.mock.method(globalThis, 'fetch', async () => {
    calls += 1;
    return reply({ status: '1', count: '100', pois: [poi] });
  });
  await searchPOIsInBounds('充电站', { west: 114.3, south: 30.5, east: 114.4, north: 30.6 }, '武汉市', progress => {
    firstItems = progress.items;
    controller.abort();
  }, { maxItems: 100, signal: controller.signal, shouldContinue: () => !controller.signal.aborted });
  assert.equal(calls, 1);
  assert.equal(firstItems[0].title, poi.name);
});

test('路线规划传递取消信号，使用同源代理并保留经停点', async t => {
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const parsed = new URL(url, 'http://localhost');
    assert.equal(parsed.pathname, '/api/amap/v5/direction/driving');
    assert.equal(parsed.searchParams.get('waypoints'), '114.35,30.54');
    assert.equal(parsed.searchParams.has('key'), false);
    assert.ok(options.signal instanceof AbortSignal);
    return reply({ status: '1', route: { paths: [] } });
  });
  await getAmapRoute('driving', [114.3, 30.5], [114.4, 30.6], { waypoints: [[114.35, 30.54]], signal: new AbortController().signal });
});
