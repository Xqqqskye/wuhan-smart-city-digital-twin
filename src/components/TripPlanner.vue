<script setup>
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import AppIcon from './AppIcon.vue';
import { queryWeather, queryCityWeb } from '@/utils/cityDataService';
import { comparableRoutePrice, recommendRoutes, routePriceLabel, tripModes, tripPreferences, walkingMetres, wuhanDate } from '@/utils/tripPlanning';

const props = defineProps({
  compare: { type: Function, required: true },
  showRoute: { type: Function, required: true },
  standalone: { type: Boolean, default: false }
});
const emit = defineEmits(['ask-about-trip', 'close', 'trip-ready']);
const trip = shallowRef(null);
const selectedId = ref('');
const results = ref(null);
const pending = ref(false);
const mapError = ref('');
const weather = ref(null);
const weatherState = ref('');
const info = shallowRef(null);
const infoState = ref('');
let controller;
let mapController;

const minutes = seconds => Math.max(1, Math.round(seconds / 60));
const distance = metres => metres < 1000 ? `${Math.round(metres)} 米` : `${(metres / 1000).toFixed(1)} 公里`;
const selected = computed(() => trip.value?.options.find(option => option.id === selectedId.value));
const priceNote = computed(() => {
  const modes = trip.value?.options.map(option => option.mode) || [];
  const notes = [];
  if (modes.includes('driving')) notes.push('驾车仅显示过路费，油费、电费和停车费另计');
  if (modes.includes('bicycling')) notes.push('共享单车费用以运营方为准');
  return notes.join('。');
});
const weatherSummary = computed(() => {
  if (!weather.value) return '';
  const { day, night, dayTemp, nightTemp } = weather.value;
  return `${day === night ? day : `${day}转${night}`} · ${nightTemp}–${dayTemp}°C`;
});
const reason = computed(() => {
  if (!trip.value) return '';
  const { preference, mode } = trip.value.request;
  if (trip.value.options.length === 1) return '当前查询到 1 个可用方案。';
  if (preference === 'fastest') return '按高德预估耗时优先排序。';
  if (preference === 'less-walk') return '按可比较的步行距离优先排序，距离相同时比较耗时。';
  if (preference === 'cheapest') {
    if (trip.value.options.every(route => comparableRoutePrice(route) === null)) return '暂无费用数据，按高德预估耗时排序。';
    if (mode === 'driving') return '按过路费排序，费用相同时比较耗时。';
    if (mode === 'transit') return '按已知票价排序，票价相同时比较耗时。';
    return '按已知费用排序，费用相同时比较耗时。';
  }
  return '综合比较预计耗时和换乘次数。';
});

function getTripContext() {
  const current = trip.value;
  if (!current) return null;
  return {
    origin: current.from.title,
    destination: current.to.title,
    departureDate: current.request.departureDate,
    departureTime: current.request.departureTime,
    preference: tripPreferences[current.request.preference],
    weather: weatherSummary.value,
    options: current.options.map((option, index) => ({
      label: index === 0 ? '推荐' : '备选',
      selected: option.id === selectedId.value,
      mode: tripModes[option.mode],
      durationMinutes: minutes(option.duration),
      walkingMetres: walkingMetres(option),
      transfers: option.meta?.transfers ?? null,
      price: routePriceLabel(option)
    }))
  };
}

function collapseResults() {
  if (results.value) results.value.open = false;
}

function handleResultsToggle(event) {
  if (event.currentTarget.open) event.currentTarget.scrollIntoView({ block: 'start', inline: 'nearest' });
}

defineExpose({ getTripContext, planFromAssistant, collapseResults, clearTrip });

function clearTrip() {
  controller?.abort();
  mapController?.abort();
  pending.value = false;
  mapError.value = '';
  trip.value = null;
  selectedId.value = '';
  weather.value = null;
  weatherState.value = '';
  info.value = null;
  infoState.value = '';
}

async function selectRoute(option) {
  if (!trip.value) return;
  mapController?.abort();
  mapController = new AbortController();
  const { signal } = mapController;
  selectedId.value = option.id;
  mapError.value = '';
  try {
    await props.showRoute(trip.value, option, signal);
  } catch (error) {
    if (!signal.aborted) mapError.value = error.message || '无法在地图上显示路线';
  }
}

async function loadWeather(date, signal) {
  weatherState.value = 'loading';
  try {
    const { data } = await queryWeather('武汉市');
    if (signal.aborted) return;
    const forecast = data.forecast?.find(day => day.date === date);
    const current = date === wuhanDate() ? data.current : null;
    weather.value = forecast || (current ? {
      day: current.weather, night: current.weather, dayTemp: current.highest, nightTemp: current.lowest
    } : null);
    weatherState.value = weather.value ? 'ready' : 'empty';
  } catch {
    if (!signal.aborted) weatherState.value = 'error';
  }
}

async function loadInfo(result, signal) {
  infoState.value = 'loading';
  const { departureDate, departureTime } = result.request;
  const lines = result.options.find(route => route.mode === 'transit')?.steps
    .filter(step => step.icon !== '步').slice(0, 3).map(step => step.instruction).join('、');
  const query = `${departureDate} ${departureTime || ''} 武汉，从${result.from.title}到${result.to.title}。查生效的改站、管制、运营调整及目的地入口或排队攻略。${lines ? `参考换乘：${lines}` : ''}`;
  try {
    const { data } = await queryCityWeb(query, '武汉市', { signal, kind: 'trip' });
    if (signal.aborted) return;
    const ids = new Set([...String(data.summary).matchAll(/\[(\d+)\]/g)].map(match => Number(match[1])));
    const sources = data.sources?.filter(source => {
      if (!ids.has(source.index)) return false;
      try { return ['https:', 'http:'].includes(new URL(source.url).protocol); }
      catch { return false; }
    }) || [];
    if (data.confidence === '有可核验来源' && sources.length) info.value = { ...data, sources };
    infoState.value = info.value ? 'ready' : 'empty';
  } catch {
    if (!signal.aborted) infoState.value = 'error';
  }
}

async function planFromAssistant({ origin, destination, departureDate, departureTime, mode = 'auto', preference = 'balanced' }) {
  if (pending.value) throw new Error('已有路线正在规划，请稍后再试');
  const today = wuhanDate();
  if (departureDate && departureDate < today) throw new Error('请选择今天或之后的出发日期。');
  const request = {
    origin: origin?.trim(), destination: destination?.trim(), departureDate: departureDate || today, departureTime, mode, preference,
    modes: mode === 'auto'
      ? (['cheapest', 'less-walk'].includes(preference) ? ['transit', 'walking'] : ['transit', 'driving'])
      : [mode]
  };
  if (!request.origin || !request.destination) {
    throw new Error('请提供起点和终点。');
  }
  clearTrip();
  controller = new AbortController();
  const { signal } = controller;
  pending.value = true;
  void loadWeather(request.departureDate, signal);
  try {
    const result = await props.compare(request, signal);
    if (signal.aborted) throw new Error('本次路线规划已取消');
    if (!result.routes.length) {
      throw new Error(result.unavailable.map(item => `${tripModes[item.mode]}：${item.reason}`).join('；') || '暂未找到可用路线。');
    }
    const options = recommendRoutes(result.routes, request.preference);
    trip.value = { ...result, request, options };
    emit('trip-ready');
    void selectRoute(options[0]);
    void loadInfo(trip.value, signal);
    return { message: `已生成 ${options.length} 套出行方案`, data: getTripContext() };
  } finally {
    if (!signal.aborted) pending.value = false;
  }
}

function sourceLabel(url) {
  const host = new URL(url).hostname;
  if (/(^|\.)(xiaohongshu\.com|xhslink\.com)$/.test(host)) return '小红书';
  if (/(^|\.)weibo\.com$/.test(host)) return '微博';
  if (/(^|\.)(wuhan\.gov\.cn|hubei\.gov\.cn)$/.test(host)) return '政府网站';
  return '公开网页';
}

onBeforeUnmount(() => {
  controller?.abort();
  mapController?.abort();
});
</script>

<template>
  <section v-if="standalone" class="trip-canvas" aria-label="单次出行画布">
    <header class="trip-canvas-header">
      <div class="trip-canvas-icon"><AppIcon name="route" :size="18" /></div>
      <div>
        <h2>单次出行方案</h2>
        <p v-if="trip">{{ trip.from.title }} → {{ trip.to.title }}</p>
        <p v-else>在右侧对话输入起终点即可生成比价方案</p>
      </div>
      <button type="button" class="trip-canvas-close" aria-label="收起单次出行画布" @click="emit('close')"><AppIcon name="close" :size="16" /></button>
    </header>
    <div v-if="trip" class="trip-results trip-canvas-body">
      <p class="trip-meta">{{ trip.request.departureDate }} {{ trip.request.departureTime || '未指定时间' }} · 北京时间</p>
      <div class="trip-options">
        <button v-for="(option, index) in trip.options" :key="option.id" type="button" class="route-option" :aria-pressed="selectedId === option.id" @click="selectRoute(option)">
          <span class="option-head"><span>{{ index === 0 ? '推荐' : '备选' }} · {{ tripModes[option.mode] }}</span><AppIcon name="pin" :size="16" /></span>
          <span class="option-metrics">
            <strong>{{ minutes(option.duration) }}<small>分钟</small></strong>
            <span class="option-price">{{ routePriceLabel(option) }}</span>
          </span>
          <span>{{ distance(option.distance) }}<template v-if="option.mode === 'transit'"> · 步行 {{ distance(walkingMetres(option)) }} · 换乘 {{ option.meta.transfers }} 次</template></span>
        </button>
      </div>
      <button v-if="trip.options.length > 1" type="button" class="trip-ask" @click="emit('ask-about-trip')"><AppIcon name="spark" :size="16" /> 问 AI 比较这两条路线</button>
      <p v-if="priceNote" class="trip-meta">{{ priceNote }}。</p>
      <p v-if="mapError" class="trip-error" role="status">{{ mapError }}</p>
      <p class="trip-meta">{{ reason }} 耗时为高德预估。</p>
      <p v-if="trip.request.departureTime && trip.options.some(option => option.mode === 'driving')" class="trip-meta">驾车耗时按查询时的路况估算，实际以出发时为准。</p>
      <p v-if="trip.unavailable.length" class="trip-meta">本次未获得{{ trip.unavailable.map(item => tripModes[item.mode]).join('、') }}方案。</p>
      <details v-if="selected?.steps.length" class="trip-details" open>
        <summary>查看{{ tripModes[selected.mode] }}路线详情</summary>
        <ol><li v-for="(step, index) in selected.steps" :key="index">{{ step.instruction }}<small v-if="step.detail">{{ step.detail }}</small></li></ol>
      </details>

      <article class="trip-note advice-note">
        <h3><AppIcon name="spark" :size="15" /> 出发天气</h3>
        <p class="trip-meta"><strong>武汉天气</strong> · {{ weatherSummary || (weatherState === 'loading' ? '正在同步' : weatherState === 'empty' ? '该日期暂无预报' : '暂不可用') }}</p>
      </article>

      <article class="trip-note" aria-live="polite">
        <h3>沿途消息与攻略</h3>
        <template v-if="info">
          <p class="info-summary">{{ info.summary }}</p>
          <ul class="trip-sources">
            <li v-for="source in info.sources" :key="source.index"><a :href="source.url" target="_blank" rel="noopener noreferrer"><span>[{{ source.index }}] {{ sourceLabel(source.url) }}</span>{{ source.title }} ↗</a></li>
          </ul>
        </template>
        <p v-else-if="infoState === 'loading'">正在查找沿途公告和目的地攻略…</p>
        <p v-else>{{ infoState === 'error' ? '公开消息暂时无法获取。' : '本次未找到足够可核验的相关公告或攻略。' }}</p>
      </article>
    </div>
    <div v-else class="trip-canvas-empty">
      <p>还没有单次出行方案。</p>
      <small>你可以直接在右侧对智能体说：「从武汉大学到黄鹤楼怎么走最省钱」或「从黄鹤楼去武汉站，少走路」。</small>
    </div>
  </section>
  <details
    v-else-if="trip"
    ref="results"
    class="trip-result-card"
    aria-label="出行方案"
    @toggle="handleResultsToggle"
  >
    <summary>
      <AppIcon name="route" :size="16" />
      <span class="trip-result-label">
        <strong>查看路线方案</strong>
        <small>{{ trip.from.title }} → {{ trip.to.title }}</small>
      </span>
      <span class="trip-result-count">{{ trip.options.length }} 条路线</span>
    </summary>
    <div class="trip-results">
      <h2>{{ trip.from.title }} → {{ trip.to.title }}</h2>
      <p class="trip-meta">{{ trip.request.departureDate }} {{ trip.request.departureTime || '未指定时间' }} · 北京时间</p>
      <div class="trip-options">
        <button v-for="(option, index) in trip.options" :key="option.id" type="button" class="route-option" :aria-pressed="selectedId === option.id" @click="selectRoute(option)">
          <span class="option-head"><span>{{ index === 0 ? '推荐' : '备选' }} · {{ tripModes[option.mode] }}</span><AppIcon name="pin" :size="16" /></span>
          <span class="option-metrics">
            <strong>{{ minutes(option.duration) }}<small>分钟</small></strong>
            <span class="option-price">{{ routePriceLabel(option) }}</span>
          </span>
          <span>{{ distance(option.distance) }}<template v-if="option.mode === 'transit'"> · 步行 {{ distance(walkingMetres(option)) }} · 换乘 {{ option.meta.transfers }} 次</template></span>
        </button>
      </div>
      <button v-if="trip.options.length > 1" type="button" class="trip-ask" @click="emit('ask-about-trip')"><AppIcon name="spark" :size="16" /> 问 AI 比较这两条路线</button>
      <p v-if="priceNote" class="trip-meta">{{ priceNote }}。</p>
      <p v-if="mapError" class="trip-error" role="status">{{ mapError }}</p>
      <p class="trip-meta">{{ reason }} 耗时为高德预估。</p>
      <p v-if="trip.request.departureTime && trip.options.some(option => option.mode === 'driving')" class="trip-meta">驾车耗时按查询时的路况估算，实际以出发时为准。</p>
      <p v-if="trip.unavailable.length" class="trip-meta">本次未获得{{ trip.unavailable.map(item => tripModes[item.mode]).join('、') }}方案。</p>
      <details v-if="selected?.steps.length" class="trip-details">
        <summary>查看{{ tripModes[selected.mode] }}路线详情</summary>
        <ol><li v-for="(step, index) in selected.steps" :key="index">{{ step.instruction }}<small v-if="step.detail">{{ step.detail }}</small></li></ol>
      </details>

      <article class="trip-note advice-note">
        <h3><AppIcon name="spark" :size="15" /> 出发天气</h3>
        <p class="trip-meta"><strong>武汉天气</strong> · {{ weatherSummary || (weatherState === 'loading' ? '正在同步' : weatherState === 'empty' ? '该日期暂无预报' : '暂不可用') }}</p>
      </article>

      <article class="trip-note" aria-live="polite">
        <h3>沿途消息与攻略</h3>
        <template v-if="info">
          <p class="info-summary">{{ info.summary }}</p>
          <ul class="trip-sources">
            <li v-for="source in info.sources" :key="source.index"><a :href="source.url" target="_blank" rel="noopener noreferrer"><span>[{{ source.index }}] {{ sourceLabel(source.url) }}</span>{{ source.title }} ↗</a></li>
          </ul>
        </template>
        <p v-else-if="infoState === 'loading'">正在查找沿途公告和目的地攻略…</p>
        <p v-else>{{ infoState === 'error' ? '公开消息暂时无法获取。' : '本次未找到足够可核验的相关公告或攻略。' }}</p>
      </article>
    </div>
  </details>
</template>

<style scoped>
.trip-canvas{position:absolute;z-index:28;inset:130px auto 47px 20px;width:316px;display:grid;grid-template-rows:auto minmax(0,1fr);background:#fff;color:#153a35;border:1px solid #d5e4df;border-radius:15px;box-shadow:0 12px 32px #213d3429;overflow:hidden;font-size:12px;color-scheme:light}
.trip-canvas-header{display:flex;align-items:center;gap:9px;padding:12px;border-bottom:1px solid #e2ece7}
.trip-canvas-header h2{margin:0;font-size:16px}.trip-canvas-header p{margin:3px 0 0;color:#57736c;font-size:11px}
.trip-canvas-icon{display:grid;place-items:center;width:32px;height:32px;border-radius:9px;background:#e2f1e9;color:#056452;flex:0 0 auto}
.trip-canvas-close{margin-left:auto;border:1px solid #d3e2dc;border-radius:7px;padding:4px 6px;background:#f7fbf9;color:#075747;cursor:pointer}
.trip-canvas-body{overflow:auto;overscroll-behavior:contain;padding:12px;scrollbar-width:thin}
.trip-canvas-empty{padding:18px 14px;color:#536e69;line-height:1.6}.trip-canvas-empty p{margin:0 0 6px;font-weight:600;color:#153a35}
@media(max-width:1150px){.trip-canvas{left:14px;width:290px}}
@media(max-width:900px){.trip-canvas{inset:110px 12px 32px;width:auto}}
</style>
