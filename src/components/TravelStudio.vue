<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import AppIcon from './AppIcon.vue';
import { wuhanDate } from '@/utils/tripPlanning';
import { categories, costLabels, travelApi, travelStreamApi, unitCosts, yuan, type Category, type Day, type Place, type Plan, type Scope } from '@/utils/travel';
import { downloadTravel, printTravel } from '@/utils/travelExport';

const THREAD_STORAGE_KEY = 'wuhan-travel-thread-id';
const emit = defineEmits<{ close: []; day: [Day | null] }>();
const savedThreadId = ref('');
const defaults = (): Scope => ({ city: '武汉市', startDate: wuhanDate(), days: 2, travelers: 1,
  preferences: '', budget: null, transport: 'walking', transportReserve: 0, origin: '', pace: 'moderate',
  maxWalkingMinutes: null, dailyStart: '09:00', dailyEnd: '21:00', exclusions: [] });
const form = reactive<Scope>(defaults());
const exclusionText = ref('');
const plan = ref<Plan | null>(null);
const scope = ref<Scope | null>(null);
const activeDay = ref(0);
const editingRequest = ref(false);
const busy = ref(false);
const stageLabel = ref('');
const recalculating = ref(false);
const dirty = ref(false);
const error = ref('');
const addOpen = ref(false);
const keyword = ref('');
const category = ref<Category>('attraction');
const candidates = ref<Place[]>([]);
const searching = ref(false);
const searchError = ref('');
const revision = ref(0);
const delayOpen = ref(false);
const delayTime = ref('11:00');
const completed = ref(0);
let planning: AbortController | undefined;
let calculating: AbortController | undefined;
let searchingPlaces: AbortController | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
const currentDay = computed(() => plan.value?.days[activeDay.value] ?? null);
const readyForExport = computed(() => !!plan.value?.budget && !busy.value && !dirty.value && !recalculating.value);
const isDraft = computed(() => plan.value?.phase === 'draft');
const selectedWeather = computed(() => plan.value?.weather.find(item => item.date === currentDay.value?.date));
const visibleIssues = computed(() => plan.value?.issues.filter(issue => issue.day === null || issue.day === activeDay.value + 1) ?? []);
const statusLabels = { draft: '待确认', needs_revision: '存在冲突', needs_confirmation: '部分信息待核实', verified: '当前约束已通过' };
const formatClock = (value: number) => String(Math.floor(value / 60)).padStart(2, '0') + ':' + String(value % 60).padStart(2, '0');
watch(currentDay, day => emit('day', day));

function cleanRequest() {
  if (!form.city.trim() || !form.startDate) throw new Error('请输入目的地和出发日期。');
  return { ...form, city: form.city.trim(), preferences: form.preferences.trim(),
    origin: form.origin.trim(), exclusions: exclusionText.value.split(/[、,，;；]/).map(word => word.trim().slice(0, 30)).filter(Boolean).slice(0, 8),
    maxWalkingMinutes: Number.isFinite(form.maxWalkingMinutes) ? form.maxWalkingMinutes : null,
    budget: Number.isFinite(form.budget) ? form.budget : null, transportReserve: Number(form.transportReserve) || 0 };
}

async function generate() {
  if (busy.value) throw new Error('正在生成，请稍候。');
  busy.value = true;
  error.value = '';
  try {
    const request = cleanRequest();
    cancelRecalculation();
    planning = new AbortController();
    stageLabel.value = '启动多智能体状态图…';
    const result = await travelStreamApi<Plan>(
      'draft/stream',
      request,
      stage => { if (stage.type === 'node_start') stageLabel.value = stage.label; },
      planning.signal,
    );
    dirty.value = false;
    plan.value = result;
    if (result.threadId) {
      savedThreadId.value = result.threadId;
      try { localStorage.setItem(THREAD_STORAGE_KEY, result.threadId); } catch { /* ignore storage quota */ }
    }
    revision.value += 1;
    scope.value = request;
    activeDay.value = 0;
    editingRequest.value = false;
    changeDay(0);
    return result;
  } catch (issue) {
    error.value = issue instanceof Error ? issue.message : '行程生成失败。';
    throw issue;
  } finally {
    busy.value = false;
    stageLabel.value = '';
  }
}

async function generateFromAssistant(request: Partial<Scope>) {
  if (busy.value) throw new Error('已有行程正在生成。');
  Object.assign(form, defaults(), request);
  exclusionText.value = form.exclusions.join('、');
  await generate();
  return { message: '已生成行程骨架，等待确认', data: getContext() };
}

function getContext() {
  if (!plan.value || !scope.value) return null;
  return { revision: revision.value, phase: plan.value.phase, status: plan.value.status, request: scope.value, activeDay: activeDay.value + 1,
    days: plan.value.days.map(day => ({ date: day.date, theme: day.theme, locked: day.locked, startAt: day.startAt,
      stops: day.stops.map(({ id, name, category }) => ({ id, name, category })) })),
    budget: !dirty.value && plan.value.budget ? { total: plan.value.budget.total, difference: plan.value.budget.difference } : null };
}

function revisionBody() {
  if (!plan.value || !scope.value) throw new Error('请先生成行程骨架。');
  const days = plan.value.days.map(({ legs, departureLeg, timing, ...day }) => day);
  if (plan.value.threadId) {
    return { threadId: plan.value.threadId, request: scope.value, days };
  }
  return { request: scope.value, candidates: plan.value.candidates, days };
}

function applyResult(result: Partial<Plan>, changesRevision = true) {
  if (!plan.value) return;
  const nextTrace = result.threadId && Array.isArray(result.trace)
    ? result.trace.slice(-18)
    : [...plan.value.trace, ...(result.trace ?? [])].slice(-18);
  plan.value = { ...plan.value, ...result, trace: nextTrace };
  if (result.threadId) {
    savedThreadId.value = result.threadId;
    try { localStorage.setItem(THREAD_STORAGE_KEY, result.threadId); } catch { /* ignore storage quota */ }
  }
  if (changesRevision) revision.value += 1;
  dirty.value = false;
}

async function restoreThread(threadId: string) {
  if (!threadId || busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await travelApi<Plan>('threads/' + encodeURIComponent(threadId));
    plan.value = result;
    if (result.request) {
      Object.assign(form, defaults(), result.request);
      exclusionText.value = form.exclusions.join('、');
      scope.value = result.request;
    }
    revision.value += 1;
    activeDay.value = 0;
    editingRequest.value = false;
    dirty.value = false;
    changeDay(0);
  } catch (issue) {
    savedThreadId.value = '';
    try { localStorage.removeItem(THREAD_STORAGE_KEY); } catch { /* ignore */ }
    error.value = issue instanceof Error ? issue.message : '恢复上次行程失败。';
  } finally {
    busy.value = false;
    stageLabel.value = '';
  }
}

async function rollbackToCheckpoint(checkpointId: string) {
  if (!plan.value?.threadId || busy.value) return;
  busy.value = true;
  error.value = '';
  cancelRecalculation();
  try {
    const result = await travelApi<Plan>('threads/' + encodeURIComponent(plan.value.threadId) + '/rollback', { checkpointId });
    plan.value = result;
    if (result.request) scope.value = result.request;
    revision.value += 1;
    dirty.value = false;
    if (activeDay.value >= result.days.length) activeDay.value = 0;
  } catch (issue) {
    error.value = issue instanceof Error ? issue.message : '回滚历史版本失败。';
  } finally {
    busy.value = false;
    stageLabel.value = '';
  }
}

onMounted(() => {
  try { savedThreadId.value = localStorage.getItem(THREAD_STORAGE_KEY) || ''; } catch { savedThreadId.value = ''; }
});

function cancelRecalculation() {
  clearTimeout(timer);
  calculating?.abort();
  recalculating.value = false;
}

async function runWorkflow(endpoint: 'confirm' | 'replace' | 'delay', args = {}) {
  if (busy.value) throw new Error('正在处理其他行程操作。');
  if (endpoint === 'confirm' && !isDraft.value) throw new Error('当前行程已经确认。');
  if (endpoint === 'delay' && isDraft.value) throw new Error('请先确认行程骨架。');
  busy.value = true;
  error.value = '';
  cancelRecalculation();
  planning = new AbortController();
  try {
    const payload = { ...revisionBody(), ...args };
    const result = endpoint === 'confirm'
      ? await travelStreamApi<Partial<Plan>>(
          'confirm/stream',
          payload,
          stage => { if (stage.type === 'node_start') stageLabel.value = stage.label; },
          planning.signal,
        )
      : await travelApi<Partial<Plan>>(endpoint, payload, planning.signal);
    applyResult(result);
    return {
      message: endpoint === 'confirm' ? '已计算路线并完成校验' : '已更新所选行程',
      data: {
        ...getContext(),
        metrics: result.metrics ?? null,
        repairs: result.repairs?.slice(0, 6) ?? [],
        issues: result.issues?.filter(issue => issue.severity === 'blocking').slice(0, 6).map(issue => issue.message) ?? [],
        unverified: result.issues?.filter(issue => issue.severity === 'unverified').slice(0, 6).map(issue => issue.message) ?? []
      }
    };
  } catch (issue) {
    error.value = issue instanceof Error ? issue.message : '行程操作失败。';
    throw issue;
  } finally {
    busy.value = false;
    stageLabel.value = '';
  }
}

type EditAction = { revision: number; day?: number; placeId?: string; keyword?: string; startAt?: string; completed?: number };
function executeFromAssistant(type: string, args: EditAction) {
  if (!plan.value || args.revision !== revision.value) throw new Error('行程版本已变化，请依据当前版本重新执行。');
  if (args.day && args.day <= plan.value.days.length) changeDay(args.day - 1);
  if (type === 'confirm_itinerary') return runWorkflow('confirm');
  if (type === 'replace_itinerary_stop') return runWorkflow('replace', {
    day: args.day, placeId: args.placeId, keyword: args.keyword, confirmed: !isDraft.value,
  });
  return runWorkflow('delay', { day: args.day, startAt: args.startAt, completed: args.completed });
}

defineExpose({ generateFromAssistant, getContext, executeFromAssistant });

function changeDay(index: number) {
  activeDay.value = index;
  delayOpen.value = false;
  completed.value = currentDay.value?.locked ?? 0;
  delayTime.value = currentDay.value?.startAt?.slice(0, 5) || '11:00';
  addOpen.value = false;
  searchingPlaces?.abort();
  searching.value = false;
  candidates.value = [];
}

async function calculateEdits() {
  if (!plan.value || !scope.value || busy.value) return;
  calculating?.abort();
  calculating = new AbortController();
  const signal = calculating.signal;
  const editRevision = revision.value;
  recalculating.value = true;
  error.value = '';
  try {
    const result = await travelApi<Partial<Plan>>('recalculate', revisionBody(), signal);
    if (signal.aborted || editRevision !== revision.value) return;
    applyResult(result, false);
  } catch (issue) {
    if (!signal.aborted) error.value = issue instanceof Error ? issue.message : '预算或路线更新失败。';
  } finally {
    if (!signal.aborted) recalculating.value = false;
  }
}

function revise(stops: Place[], sequenceChanged = true, preserve: string[] = []) {
  if (!plan.value || !currentDay.value || busy.value) return;
  error.value = '';
  const days = [...plan.value.days];
  if (currentDay.value.stops.slice(0, currentDay.value.locked).some((stop, index) => stops[index]?.id !== stop.id)) return;
  const ids = new Set(stops.map(stop => stop.id));
  const pinned = [...new Set([...(currentDay.value.pinned ?? []), ...preserve])].filter(id => ids.has(id));
  days[activeDay.value] = { ...currentDay.value, stops, pinned, legs: sequenceChanged ? [] : currentDay.value.legs,
    timing: sequenceChanged ? undefined : currentDay.value.timing, departureLeg: sequenceChanged ? null : currentDay.value.departureLeg };
  plan.value = { ...plan.value, days };
  revision.value += 1;
  if (isDraft.value) return;
  dirty.value = true;
  calculating?.abort();
  recalculating.value = true;
  clearTimeout(timer);
  timer = setTimeout(calculateEdits, 400);
}

function moveStop(index: number, direction: number) {
  const stops = [...(currentDay.value?.stops ?? [])];
  const target = index + direction;
  if (index < (currentDay.value?.locked ?? 0) || target < (currentDay.value?.locked ?? 0) || target >= stops.length) return;
  [stops[index], stops[target]] = [stops[target], stops[index]];
  revise(stops, true, [stops[index].id, stops[target].id]);
}

function removeStop(index: number, stop: Place) {
  if (!currentDay.value) return;
  revise(currentDay.value.stops.filter((_, i) => i !== index));
  travelApi('rag/feedback', {
    poiName: stop.name,
    poiId: stop.id,
    action: 'delete_stop',
    city: scope.value?.city || form.city || '武汉市',
    payload: { category: stop.category },
  }).catch(() => {});
}

function switchTransportStrategy(mode: 'walking' | 'transit' | 'driving') {
  if (!plan.value || busy.value) return;
  form.transport = mode;
  if (scope.value) scope.value = { ...scope.value, transport: mode };
  if (isDraft.value) return;
  calculateEdits();
}

function changeCost(index: number, event: Event) {
  const input = event.target as HTMLInputElement;
  const cost = input.value === '' ? null : input.valueAsNumber;
  if (!input.validity.valid || (cost !== null && !Number.isFinite(cost))) {
    input.reportValidity();
    return;
  }
  const stop = currentDay.value?.stops[index];
  if (stop && currentDay.value && stop.cost !== cost) {
    revise(currentDay.value.stops.map((item, i) => i === index ? { ...item, cost } : item), false, [stop.id]);
  }
}

async function findPlaces() {
  if (!scope.value || !keyword.value.trim()) return;
  searchingPlaces?.abort();
  searchingPlaces = new AbortController();
  const signal = searchingPlaces.signal;
  const query = new URLSearchParams({ city: scope.value.city, category: category.value, keyword: keyword.value.trim() });
  searching.value = true;
  searchError.value = '';
  candidates.value = [];
  try {
    const places = await travelApi<Place[]>('places?' + query, undefined, signal);
    if (signal.aborted) return;
    candidates.value = places;
    if (!candidates.value.length) searchError.value = '未找到地点，请更换关键词。';
  } catch (issue) {
    if (!signal.aborted) searchError.value = issue instanceof Error ? issue.message : '地点检索失败。';
  } finally {
    if (!signal.aborted) searching.value = false;
  }
}

function addPlace(place: Place) {
  if (!currentDay.value || currentDay.value.stops.length >= 7 || currentDay.value.stops.some(stop => stop.id === place.id)) return;
  revise([...currentDay.value.stops, place], true, [place.id]);
  addOpen.value = false;
}

function exportPlan(format: 'pdf' | 'png') {
  if (!scope.value || !plan.value || !readyForExport.value) return;
  try {
    if (format === 'pdf') printTravel(scope.value, plan.value);
    else downloadTravel(scope.value, plan.value);
  } catch (issue) {
    error.value = issue instanceof Error ? issue.message : '导出失败。';
  }
}

onBeforeUnmount(() => {
  clearTimeout(timer);
  planning?.abort();
  calculating?.abort();
  searchingPlaces?.abort();
});
</script>

<template>
  <section class="itinerary-studio" aria-label="多日行程">
    <header class="itinerary-header">
      <div class="itinerary-icon"><AppIcon name="route" :size="20" /></div>
      <div><h2>多日行程</h2><p v-if="scope">{{ scope.city }} · {{ scope.days }} 天 · {{ scope.travelers }} 人</p></div>
      <button type="button" class="outline icon" aria-label="收起多日行程" @click="emit('close')"><AppIcon name="close" :size="18" /></button>
    </header>
    <div class="itinerary-content">
      <div v-if="!plan && !editingRequest" class="draft-card">
        <strong>对话式多日行程画布</strong>
        <p>推荐直接在右侧对话说明需求（例如「规划明天开始的武汉两日游，预算800，历史文化」），智能体会自动在此画布渲染逐日路线与检查点。</p>
        <div class="draft-days">
          <button v-if="savedThreadId" class="primary" type="button" :disabled="busy" @click="restoreThread(savedThreadId)">恢复上次保存的行程会话</button>
          <button class="outline" type="button" :disabled="busy" @click="editingRequest = true">展开手动规划条件表单</button>
        </div>
      </div>
      <form v-else-if="editingRequest" class="itinerary-form" @submit.prevent="generate().catch(() => {})">
        <label>目的地<input v-model="form.city" placeholder="例如武汉市" required minlength="2" maxlength="40"></label>
        <label>出发日期<input v-model="form.startDate" type="date" required></label>
        <label>天数<input v-model.number="form.days" type="number" required min="1" max="5"></label>
        <label>人数<input v-model.number="form.travelers" type="number" required min="1" max="12"></label>
        <label>团队预算（元）<input v-model.number="form.budget" type="number" min="0" max="100000" step=".01" placeholder="留空表示不限"></label>
        <label>交通方式<select v-model="form.transport"><option value="walking">步行</option><option value="transit">公交 / 地铁</option><option value="driving">驾车</option></select></label>
        <label class="wide">首日市内出发地<input v-model="form.origin" maxlength="70" placeholder="例如武汉站，留空从首个景点开始"></label>
        <label>旅行节奏<select v-model="form.pace"><option value="relaxed">轻松</option><option value="moderate">适中</option><option value="busy">紧凑</option></select></label>
        <label>每日步行上限（分钟）<input v-model.number="form.maxWalkingMinutes" type="number" min="10" max="960" placeholder="按节奏设置"></label>
        <label>每日开始<input v-model="form.dailyStart" type="time" required></label>
        <label>每日结束<input v-model="form.dailyEnd" type="time" required></label>
        <label class="wide">交通预留（元 / 天 / 团队）<input v-model.number="form.transportReserve" type="number" min="0" max="100000" step=".01"></label>
        <label class="wide">旅行偏好<textarea v-model="form.preferences" rows="2" maxlength="240" placeholder="历史文化、亲子、少走路等"></textarea></label>
        <label class="wide">排除的地点关键词<input v-model="exclusionText" placeholder="用顿号分隔，例如商场、主题乐园"></label>
        <button class="primary wide" type="submit" :disabled="busy">{{ busy ? '正在生成骨架…' : '生成行程骨架' }}</button>
        <button v-if="!plan && savedThreadId" class="outline wide" type="button" :disabled="busy" @click="restoreThread(savedThreadId)">恢复上次保存的行程会话</button>
      </form>
      <button v-else type="button" class="outline" @click="editingRequest = true">修改规划条件</button>
      <p v-if="error" class="itinerary-error" role="alert">{{ error }}</p>
      <p v-if="busy" class="itinerary-note" role="status">{{ stageLabel || '智能体正在处理当前任务。' }}</p>

      <template v-if="plan && currentDay">
        <div v-if="isDraft" class="draft-card">
          <strong>行程骨架 · 待确认</strong>
          <p>可先检查每日主题和核心地点。确认后生成道路路线、预算与校验结果。</p>
          <div class="draft-days">
            <button v-for="(day, index) in plan.days" :key="day.date" class="outline draft-day" type="button"
              :aria-pressed="activeDay === index" @click="changeDay(index)">
              <strong>第 {{ index + 1 }} 天 · {{ day.theme || day.date }}</strong>
              <small>{{ day.stops.filter(stop => stop.category === 'attraction').map(stop => stop.name).join('、') || '待添加景点' }}</small>
            </button>
          </div>
          <p class="draft-hint">点击下方「确认骨架并计算」即可生成真实路网与预算。</p>
        </div>
        <div v-else-if="plan.budget" class="budget-card">
          <div><span>团队参考预算</span><strong>{{ dirty ? '更新中' : yuan.format(plan.budget.total) }}</strong></div>
          <span v-if="!dirty">人均 {{ yuan.format(plan.budget.perPerson) }}</span>
          <details v-if="!dirty">
            <summary>预算明细</summary>
            <dl><template v-for="(amount, key) in plan.budget.breakdown" :key="key"><dt>{{ costLabels[key] }}</dt><dd>{{ yuan.format(amount) }}</dd></template></dl>
            <p v-if="plan.budget.difference !== null">{{ plan.budget.difference >= 0 ? '剩余预算' : '超出预算' }} {{ yuan.format(Math.abs(plan.budget.difference)) }}</p>
            <p v-for="(amount, label) in plan.budget.provenance" :key="label">{{ label }} {{ yuan.format(amount) }}</p>
            <p v-if="plan.budget.rooms && (scope?.travelers ?? form.travelers) > 1">住宿按 {{ plan.budget.rooms }} 间房/晚估算（2 人/间）。</p>
            <p v-if="plan.budget.unknownTolls">{{ plan.budget.unknownTolls }} 段交通费用待核实。</p>
          </details>
          <button v-if="dirty && !recalculating" type="button" class="outline" @click="calculateEdits">重新计算</button>
        </div>
        <details v-if="!isDraft && !dirty" class="review-panel" :open="plan.status === 'needs_revision'">
          <summary>行程校验 · {{ statusLabels[plan.status] }}</summary>
          <p v-if="plan.repairs.length">自动修订 {{ plan.repairs.length }} 次。</p>
          <p v-if="plan.metrics">通过校验 {{ plan.metrics.verifiedDays }}/{{ plan.metrics.days }} 天 · 已知路段耗时 {{ plan.metrics.legsWithDuration }}/{{ plan.metrics.legs }}</p>
          <ul v-if="plan.repairs.length"><li v-for="(repair, i) in plan.repairs" :key="i">
            第 {{ repair.day }} 天<span v-if="repair.removed.length"> · 移除 {{ repair.removed.join('、') }}</span><span v-if="repair.added.length"> · 加入 {{ repair.added.join('、') }}</span><span v-if="!repair.removed.length && !repair.added.length"> · 调整地点顺序</span>
          </li></ul>
          <ul v-if="visibleIssues.length"><li v-for="(issue, i) in visibleIssues" :key="i" :data-severity="issue.severity">{{ issue.message }}</li></ul>
          <p v-else>当前日期无待处理项。</p>
        </details>
        <div v-if="plan.metacognition?.strategyAdvice?.length" class="metacog-card">
          <strong>元认知策略建议</strong>
          <div v-for="(adv, i) in plan.metacognition.strategyAdvice" :key="i" class="metacog-item">
            <p>{{ adv.message }}</p>
            <button v-if="adv.kind === 'switch_transport' && adv.to" type="button" class="outline" :disabled="busy"
              @click="switchTransportStrategy(adv.to as 'transit')">{{ adv.actionLabel }}</button>
          </div>
        </div>
        <details v-if="plan.critic" class="review-panel">
          <summary>Critic 质量评审 · {{ plan.critic.overall }}/10<template v-if="plan.grounding"> · 接地率 {{ plan.grounding.groundingScore }}%</template></summary>
          <p v-if="plan.critic.reflexionApplied">已触发 1 轮 Reflexion 反思优化并采纳更优方案。</p>
          <ul class="rubric-list">
            <li>片区聚合度：{{ plan.critic.dimensions.zone_coherence }}/10</li>
            <li>预算契合度：{{ plan.critic.dimensions.budget_alignment }}/10</li>
            <li>节奏舒适度：{{ plan.critic.dimensions.pace_and_rhythm }}/10</li>
            <li>天气与闭馆：{{ plan.critic.dimensions.weather_and_hours }}/10</li>
            <li>餐饮多样性：{{ plan.critic.dimensions.dining_quality }}/10</li>
          </ul>
          <ul v-if="plan.critic.critiques.length"><li v-for="(c, i) in plan.critic.critiques" :key="i">{{ c.message }}</li></ul>
        </details>
        <details class="review-panel">
          <summary>智能体执行记录</summary>
          <ul><li v-for="(step, i) in plan.trace" :key="i"><strong>{{ step.role }}</strong> {{ step.detail }}</li></ul>
          <ul v-if="plan.guides.length"><li v-for="guide in plan.guides" :key="guide.url + guide.title">
            <a v-if="guide.url" :href="guide.url" target="_blank" rel="noopener noreferrer">{{ guide.title }}</a>
            <span v-else>{{ guide.title }}</span>
            <small v-if="guide.mode" class="guide-badge">{{ guide.mode === 'hybrid' ? '混合检索' : 'BM25' }}</small>
          </li></ul>
        </details>
        <details v-if="plan.checkpoints?.length" class="review-panel">
          <summary>状态图检查点 · {{ plan.checkpoints.length }} 个快照</summary>
          <ul class="checkpoint-list">
            <li v-for="cp in plan.checkpoints" :key="cp.checkpointId">
              <span>#{{ cp.step }} {{ cp.label }}</span>
              <button
                v-if="cp.checkpointId !== plan.checkpointId"
                type="button"
                class="outline cp-rollback"
                :disabled="busy"
                @click="rollbackToCheckpoint(cp.checkpointId)"
              >回滚</button>
              <small v-else>当前</small>
            </li>
          </ul>
        </details>
        <div class="day-tabs" aria-label="行程日期">
          <button v-for="(day, index) in plan.days" :key="day.date" type="button" :aria-pressed="activeDay === index" @click="changeDay(index)">
            <b>第 {{ index + 1 }} 天</b><small>{{ day.date.slice(5) }}</small>
          </button>
        </div>
        <h3 class="day-title">{{ currentDay.theme || '当日行程' }}</h3>
        <p class="itinerary-note">
          <span>{{ selectedWeather?.label ? selectedWeather.label + ' · ' + selectedWeather.source : '当日预报待更新' }}</span>
          <span v-if="plan.budget && !dirty">当日 {{ yuan.format(plan.budget.daily[activeDay]) }}</span>
        </p>
        <ul v-if="selectedWeather?.alerts?.length" class="review-panel"><li v-for="alert in selectedWeather.alerts" :key="alert.url"><a :href="alert.url" target="_blank" rel="noopener noreferrer">{{ alert.title }}</a></li></ul>
        <p v-if="currentDay.departure" class="itinerary-note">从 {{ currentDay.departure.name }} 出发<span v-if="currentDay.departureLeg?.minutes != null">约 {{ currentDay.departureLeg.minutes }} 分钟至首站</span></p>
        <button v-if="!isDraft" class="outline" type="button" :disabled="busy" @click="delayOpen = !delayOpen">延误后重排</button>
        <form v-if="delayOpen" class="delay-form" @submit.prevent="runWorkflow('delay', { day: activeDay + 1, startAt: delayTime, completed }).catch(() => {})">
          <label>剩余行程开始<input v-model="delayTime" type="time" required></label>
          <label>已完成前几站<input v-model.number="completed" type="number" :min="currentDay.locked" :max="currentDay.stops.length" required></label>
          <button class="primary wide" type="submit" :disabled="busy">锁定已完成站点并重排</button>
        </form>
        <ol class="stop-list">
          <li v-for="(stop, index) in currentDay.stops" :key="stop.id">
            <span class="stop-number">{{ index + 1 }}</span>
            <div class="stop-body">
              <span class="stop-category">{{ categories[stop.category] }}<template v-if="stop.subType"> · {{ stop.subType }}</template><template v-if="stop.zoneLabel"> · {{ stop.zoneLabel }}</template><template v-if="index < currentDay.locked"> · 已完成</template><template v-else-if="currentDay.pinned?.includes(stop.id)"> · 手动保留</template></span>
              <strong>{{ stop.name }}</strong><small v-if="stop.address">{{ stop.address }}</small>
              <small v-if="stop.signatureItems" class="rag-tip">{{ stop.category === 'food' ? '招牌：' : '特色：' }}{{ stop.signatureItems.slice(0, 60) }}</small>
              <small v-if="stop.reservationPolicy === 'required_ahead' || stop.reservationRequired" class="rag-tip">须提前预约<template v-if="stop.knowledgeUrl"> · <a :href="stop.knowledgeUrl" target="_blank" rel="noopener noreferrer">官方参考</a></template></small>
              <small v-else-if="stop.reservationPolicy === 'recommended'" class="rag-tip">建议预约<template v-if="stop.knowledgeUrl"> · <a :href="stop.knowledgeUrl" target="_blank" rel="noopener noreferrer">参考来源</a></template></small>
              <small v-if="currentDay.timing?.[index]?.start != null">计划 {{ formatClock(currentDay.timing[index].start!) }}–{{ formatClock(currentDay.timing[index].end!) }}</small>
              <label>{{ stop.category === 'hotel' ? '每晚房价' : '单人费用' }}
                <input :value="stop.cost" :placeholder="String(currentDay.timing?.[index]?.quote ?? stop.estimatedCost ?? (stop.category === 'hotel' && plan.budget?.hotelTierCost ? plan.budget.hotelTierCost : unitCosts[stop.category]))" type="number" min="0" max="100000" step=".01" :disabled="busy" :aria-label="stop.name + (stop.category === 'hotel' ? '每晚房价' : '单人费用')" @change="changeCost(index, $event)"> 元
              </label>
              <span v-if="currentDay.legs[index]" class="leg-note">{{ currentDay.legs[index].minutes !== null
                ? '至下一站约 ' + currentDay.legs[index].minutes + ' 分钟' : '道路耗时暂无' }}
                <template v-if="currentDay.legs[index].source === '直线示意'"> · 直线示意</template>
                <template v-if="currentDay.legs[index].lines?.length"> · {{ currentDay.legs[index].lines!.join(' → ') }}</template>
              </span>
            </div>
            <div class="stop-actions">
              <button type="button" class="outline icon" :disabled="busy || index <= currentDay.locked" :aria-label="'上移 ' + stop.name" @click="moveStop(index, -1)">↑</button>
              <button type="button" class="outline icon" :disabled="busy || index < currentDay.locked || index === currentDay.stops.length - 1" :aria-label="'下移 ' + stop.name" @click="moveStop(index, 1)">↓</button>
              <button type="button" class="outline icon" :disabled="busy || index < currentDay.locked" :aria-label="'删除 ' + stop.name" @click="removeStop(index, stop)"><AppIcon name="close" :size="14" /></button>
            </div>
          </li>
        </ol>
        <button class="outline" type="button" :disabled="busy || currentDay.stops.length >= 7" @click="addOpen = !addOpen"><AppIcon name="plus" :size="15" />添加地点</button>
        <form v-if="addOpen" class="place-search" @submit.prevent="findPlaces">
          <select v-model="category" aria-label="地点类型"><option v-for="(label, key) in categories" :key="key" :value="key">{{ label }}</option></select>
          <input v-model="keyword" placeholder="搜索地点" aria-label="地点关键词" maxlength="80" required>
          <button type="submit" class="primary" :disabled="searching">{{ searching ? '搜索中' : '搜索' }}</button>
          <p v-if="searchError" class="itinerary-error" role="status">{{ searchError }}</p>
          <button v-for="place in candidates" :key="place.id" class="outline candidate" type="button" :disabled="currentDay.stops.some(stop => stop.id === place.id)" @click="addPlace(place)">
            {{ place.name }}<small>{{ place.address }}</small>
          </button>
        </form>
      </template>
    </div>
    <footer v-if="plan" class="itinerary-footer">
      <button v-if="isDraft" class="primary footer-confirm" type="button" :disabled="busy" @click="runWorkflow('confirm').catch(() => {})">确认骨架并计算</button>
      <template v-else>
        <button class="outline" type="button" :disabled="!readyForExport" @click="exportPlan('pdf')">导出 PDF</button>
        <button class="outline" type="button" :disabled="!readyForExport" @click="exportPlan('png')">下载图片</button>
      </template>
    </footer>
  </section>
</template>

<style scoped>
.itinerary-studio{position:absolute;z-index:28;inset:130px auto 47px 20px;width:300px;display:grid;grid-template-rows:auto minmax(0,1fr) auto;background:#fff;color:#153a35;border:1px solid #d5e4df;border-radius:15px;box-shadow:0 12px 32px #213d3429;overflow:hidden;font-size:12px;color-scheme:light}
.itinerary-header{display:flex;align-items:center;gap:9px;padding:12px;border-bottom:1px solid #e2ece7}
.itinerary-header h2{margin:0;font-size:17px}.itinerary-header p{margin:3px 0 0;color:#57736c}.itinerary-icon{display:grid;place-items:center;width:32px;height:32px;border-radius:9px;background:#e2f1e9;color:#056452}.itinerary-header button{margin-left:auto}
.itinerary-content{overflow:auto;overscroll-behavior:contain;padding:12px;scrollbar-width:thin}
.itinerary-form,.place-search{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
.itinerary-studio label{display:grid;gap:5px;min-width:0;font-weight:600;color:#43635b}.itinerary-form .wide{grid-column:1/-1}
.itinerary-studio input,.itinerary-studio select,.itinerary-studio textarea{min-width:0;width:100%;padding:7px;border:1px solid #d3e2dc;border-radius:7px;background:#fafdfb;color:#183e37;font:inherit;box-sizing:border-box}.itinerary-studio textarea{resize:vertical}
.primary,.outline{display:inline-flex;align-items:center;justify-content:center;gap:5px;border:1px solid #d3e2dc;border-radius:7px;padding:7px 9px;background:#f7fbf9;color:#075747;font:inherit;font-weight:600;cursor:pointer}.primary{min-height:34px;background:#08715f;color:#fff;border-color:#08715f;font-weight:bold}.outline:hover{background:#e9f5ef}.outline.icon{min-width:25px;padding:3px}.itinerary-studio button:disabled{opacity:.45;cursor:default}
.budget-card{display:grid;grid-template-columns:1fr auto;align-items:center;gap:8px;margin:11px 0;padding:10px;border-radius:9px;background:#eaf5ee;color:#23594c}.budget-card div{display:grid;gap:4px}.budget-card strong{font-size:21px}.budget-card details{grid-column:1/-1}.budget-card summary{cursor:pointer;font-weight:bold}.budget-card dl{display:grid;grid-template-columns:1fr auto;gap:4px;margin:6px 0}.budget-card dd{margin:0}.budget-card p{margin:6px 0;line-height:1.5}
.day-tabs{display:flex;gap:5px;overflow-x:auto}.day-tabs button{flex:1 0 auto;display:grid;gap:2px;padding:5px 7px;border:1px solid #dbe7df;border-radius:7px;color:#45685e;background:#fff;cursor:pointer}.day-tabs button[aria-pressed=true]{border-color:#82baaa;background:#e5f4ec;color:#075747}
.itinerary-note{display:flex;justify-content:space-between;gap:5px;margin:8px 0;color:#59766d;font-size:11px}.itinerary-error{color:#a13f2a;line-height:1.5}
.stop-list{padding:0;margin:0 0 9px;list-style:none}.stop-list li{display:grid;grid-template-columns:21px minmax(0,1fr) 24px;gap:7px;padding:9px 0;border-bottom:1px solid #e3ede7}.stop-number{display:grid;place-items:center;width:20px;height:20px;border-radius:50%;background:#08715f;color:#fff;font-weight:bold}
.stop-body{display:grid;gap:4px;overflow-wrap:anywhere}.stop-body small,.leg-note{color:#5a7970;font-size:10px}.stop-category{color:#08715f;font-size:10px}.stop-body label{display:flex;align-items:center;gap:4px;font-size:10px}.stop-body input{width:62px;padding:3px}.stop-actions{display:grid;align-content:start;gap:3px}
.place-search{grid-template-columns:63px minmax(0,1fr) auto;margin-top:8px;gap:5px}.place-search .candidate,.place-search p{grid-column:1/-1}.candidate{display:grid;text-align:left;justify-content:start}.candidate small{color:#58726c}
.itinerary-footer{display:flex;gap:7px;justify-content:flex-end;padding:9px 12px;border-top:1px solid #dce8e2;background:#fff}
.footer-confirm{flex:1}
.draft-hint{margin:4px 0 0;color:#58726c;font-size:11px}
.draft-card,.review-panel,.delay-form{margin:10px 0;padding:9px;border:1px solid #dce8e2;border-radius:8px;background:#f7fbf9}.draft-card p{margin:6px 0 8px;line-height:1.5}.review-panel summary{font-weight:600;cursor:pointer}.review-panel ul{padding-left:16px;margin:7px 0}.review-panel li{margin:4px 0;line-height:1.5;color:#536e69}.review-panel li[data-severity=blocking]{color:#a13f2a}.review-panel a{color:#08715f}.day-title{margin:10px 0 4px;font-size:14px}.delay-form{display:grid;grid-template-columns:1fr 1fr;gap:7px}.delay-form .wide{grid-column:1/-1}
.draft-days{display:grid;gap:6px;margin-bottom:9px}.draft-day{display:grid;justify-content:start;text-align:left;gap:3px;overflow-wrap:anywhere}.draft-day small{color:#58726c}.draft-day[aria-pressed=true]{background:#e5f4ec;border-color:#82baaa}
.checkpoint-list{padding-left:0 !important;list-style:none;display:grid;gap:5px}.checkpoint-list li{display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:11px}.checkpoint-list small{color:#08715f;font-weight:600}.cp-rollback{padding:2px 7px !important;font-size:10px}
.guide-badge{margin-left:5px;padding:1px 4px;border-radius:4px;background:#e5f4ec;color:#075747;font-size:9px}
.rag-tip{color:#08715f !important}.rag-tip a{color:#08715f}
.metacog-card{margin:10px 0;padding:9px;border:1px solid #e7cfa8;border-radius:8px;background:#fff9ef;color:#5c3f12}.metacog-card p{margin:5px 0 7px;line-height:1.5}
.rubric-list{display:grid;grid-template-columns:1fr 1fr;gap:3px 8px;padding-left:0 !important;list-style:none}
@media(max-width:1150px){.itinerary-studio{left:14px;width:280px}}
@media(max-width:900px){.itinerary-studio{inset:110px 12px 32px;width:auto}}
</style>
