<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import AppIcon from './AppIcon.vue';
import { createCityEventMonitor } from '../utils/cityEventMonitor';
import {
  applyProfileMemory, clearAgentConversation, loadAgentMemory, memoryContext,
  normaliseAgentMemory, rememberAction, saveAgentMemory, travelModes
} from '../utils/agentMemory';
import { cloudMemoryTools, getCityConnectorStatus } from '../utils/cityConnectorService';
import { agentActionKey, selectAgentActions } from '../utils/agentActions';

const props = defineProps({
  city: { type: String, default: '武汉市' },
  cityMode: { type: Boolean, default: false },
  contextProvider: { type: Function, default: () => ({}) },
  actionExecutor: { type: Function, default: null },
  queryExecutor: { type: Function, default: null }
});
const emit = defineEmits(['message-sent']);
const configured = ref(false);
const searchConfigured = ref(false);
const statusChecked = ref(false);
const model = ref('qwen-plus');
const input = ref('');
const composerInput = ref(null);
const sending = ref(false);
const agentPhase = ref('');
const streamingDraft = ref(null);
const messageList = ref(null);
let turnCancelled = false;
const memory = ref(loadAgentMemory());
const chatThreadId = ref(`chat-${memory.value.profile.syncId || Date.now()}`);
const welcomeMessage = { role: 'assistant', content: '你好，我是武汉城市智能体。我能记住你的地点与出行偏好，持续巡检城市数据，也可以拆解多步任务并调用地图或外部服务。' };
function dedupeProactiveMessages(items = []) {
  const seen = new Map();
  const result = [];
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const message = items[index];
    if (!message?.proactive) {
      result.push(message);
      continue;
    }
    const previousAt = seen.get(message.content);
    const currentAt = Number(message.ts) || 0;
    if (previousAt && previousAt - currentAt < 30 * 60 * 1000) continue;
    seen.set(message.content, currentAt);
    result.push(message);
  }
  return result.reverse();
}
const restoredMessages = dedupeProactiveMessages(memory.value.messages);
const messages = ref(restoredMessages.length ? restoredMessages : [welcomeMessage]);
const visibleMessages = computed(() => messages.value.slice(-32));
const hasConversation = computed(() => messages.value.some(message => message.role === 'user' || message.proactive || message.error));
if (restoredMessages.length !== memory.value.messages.length) {
  memory.value = saveAgentMemory({ ...memory.value, messages: restoredMessages });
}
const suggestions = ['从黄鹤楼去武汉站，坐公交地铁，尽量少走路', '武汉现在有什么热点', '从黄鹤楼去武汉大学附近充电桩', '今天限行吗'];
const starterCards = [
  { icon: 'bolt', title: '⚡ 新能源超充站空间选址 + ROI 精算', description: '真实竞品排斥 · 10分钟辐射圈 · 湖北分时电价 · HITL审批', prompt: '帮我在光谷软件园、徐东商圈、沌口经开永旺三个板块选一个12枪120kW超充站地址，总预算150万以内，回本不超过30个月，800米内竞品不超过6个。' },
  { icon: 'route', title: '☕ 连锁咖啡门店选址 + 竞品分析', description: '500m竞品密度 · 写字楼/地铁代理 · 坪租敏感性模型', prompt: '我想在光谷软件园、楚河汉街、王家湾开一家45平连锁咖啡店，预算55万以内，要求回本不超过18个月，帮我做空间选址与财务评估。' },
  { icon: 'bus', title: '30分钟公交可达圈探索', description: '真实路网等时圈 · 免预约景点标点', prompt: '从光谷广场出发坐地铁30分钟内可达哪些免预约景点？请在地图标出来。' },
  { icon: 'globe', title: '武汉实时动态城市脉搏', description: '高德 TMC 实时路况 + 天气 + AQI', prompt: '武汉现在实时路况堵不堵？看看跨江拥堵、天气、空气质量和限行。' }
];
const profileOpen = ref(false);
const newPlaceName = ref('');
const newPlaceAddress = ref('');
const connectorStatus = ref({ mcpConfigured: false, tools: [], builtIn: [] });
const syncState = ref('仅保存在当前浏览器');

// —— 主动巡检状态 ——
const lastCheckAt = ref(null);
let monitor = null;
let persistenceTimer = null;
let cloudSyncTimer = null;
let disposed = false;
const pendingRequests = new Set();

const actionName = action => action?.label || ({
  evaluate_site_selection: '空间选址与ROI精算',
  enter_city: '进入武汉', show_globe: '返回地球', fly_to: '定位地点', highlight_places: '地图批量标点高亮',
  set_map_style: '切换底图', toggle_3d: '调整三维建筑', set_view: '切换视角',
  show_facilities: '加载出行设施', toggle_traffic_layer: '切换路况拥堵图层', navigate: '规划路线', plan_trip: '生成出行方案', plan_itinerary: '规划多日行程', open_tool: '打开地图工具', clear_route: '清除路线',
  confirm_itinerary: '确认骨架并校验行程', replace_itinerary_stop: '替换行程地点', delay_itinerary: '重排剩余行程',
  search_place: '搜索地点', update_memory: '更新用户记忆', call_external_tool: '调用城市服务',
  query_weather: '查询天气', query_air_quality: '查询空气质量', query_restriction: '查询限行规则',
  query_traffic: '读取路况图层', query_news: '查询热点新闻', query_city_web: '搜索城市网络情报'
}[action?.type] || '执行地图操作');

const isQueryAction = action => String(action?.type || '').startsWith('query_') || action?.type === 'call_external_tool';
const isParallelSafeAction = action => isQueryAction(action) || action?.type === 'search_place';

const eventLevelName = { danger: '紧急', warning: '提醒', info: '情报' };

async function runSingleAction(run, action, completed) {
  if (action.type === 'update_memory') {
    run.status = 'running';
    await nextTick();
    try {
      memory.value = applyProfileMemory(memory.value, action.args || {});
      run.status = 'success';
      run.detail = '已记住你的设置';
      completed.add(agentActionKey(action));
      return { type: action.type, ok: true, data: { profile: memoryContext(memory.value).profile } };
    } catch (error) {
      run.status = 'error';
      run.detail = error?.message || '记忆更新失败';
      return { type: action.type, ok: false, data: { error: run.detail } };
    }
  }
  const executor = isQueryAction(action) ? props.queryExecutor : props.actionExecutor;
  if (!executor) {
    run.status = 'error';
    run.detail = isQueryAction(action) ? '数据查询服务尚未就绪' : '地图执行器尚未就绪';
    return { type: action.type, ok: false, data: { error: run.detail } };
  }
  run.status = 'running';
  await nextTick();
  try {
    const result = await executor(action);
    if (result?.ok === false) throw new Error(result.message || '操作失败');
    run.status = 'success';
    run.detail = result?.message || '操作完成';
    completed.add(agentActionKey(action));
    if (!isQueryAction(action)) {
      memory.value = rememberAction(memory.value, action, result);
    }
    return {
      type: action.type,
      ok: true,
      data: result?.data || { note: result?.message || '操作完成' }
    };
  } catch (error) {
    run.status = 'error';
    run.detail = error?.message || '操作失败';
    return { type: action.type, ok: false, data: { error: run.detail } };
  }
}

async function runActions(message, actions, completed) {
  if (!actions.length) return [];
  const toolResults = new Array(actions.length);
  let index = 0;
  while (index < actions.length) {
    if (turnCancelled || disposed) break;
    if (isParallelSafeAction(actions[index])) {
      const batch = [];
      while (index < actions.length && isParallelSafeAction(actions[index])) {
        batch.push(index);
        index += 1;
      }
      const batchResults = await Promise.all(
        batch.map(itemIndex => runSingleAction(message.actionRuns[itemIndex], actions[itemIndex], completed))
      );
      batch.forEach((itemIndex, offset) => {
        toolResults[itemIndex] = batchResults[offset];
      });
    } else {
      toolResults[index] = await runSingleAction(message.actionRuns[index], actions[index], completed);
      index += 1;
    }
  }
  return toolResults.filter(Boolean);
}

async function checkStatus() {
  try {
    const response = await fetch('/api/qwen/status');
    const data = await response.json();
    configured.value = Boolean(data.configured);
    searchConfigured.value = Boolean(data.citySearchEnabled);
    model.value = data.model || model.value;
  } catch { configured.value = false; }
  statusChecked.value = true;
}

async function postQwen(payload) {
  let lastError;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const controller = new AbortController();
    pendingRequests.add(controller);
    // Idle timeout, re-armed on every received chunk: a stream that keeps progressing is never cut off, while a
    // stalled connection still fails. Must exceed the backend's worst case (stalled LLM call + 1 automatic retry ~ 32s).
    const IDLE_TIMEOUT_MS = 50 * 1000;
    let timeout = window.setTimeout(() => controller.abort(), IDLE_TIMEOUT_MS);
    const rearmTimeout = () => {
      window.clearTimeout(timeout);
      timeout = window.setTimeout(() => controller.abort(), IDLE_TIMEOUT_MS);
    };
    streamingDraft.value = null;
    try {
      const response = await fetch('/api/qwen/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
        body: JSON.stringify(payload),
        signal: controller.signal
      });
      if (!response.ok || !response.body) {
        const raw = await response.text();
        let data = {};
        try { data = JSON.parse(raw || '{}'); } catch { data = { error: raw || '助手返回格式无效' }; }
        throw new Error(data.error || '助手暂不可用');
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let eventName = 'message';
      let donePayload = null;
      const draft = reactive({ content: '', agent: null });

      while (true) {
        const { value, done } = await reader.read();
        rearmTimeout();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split(/\r?\n/);
        buffer = lines.pop() || '';
        for (const line of lines) {
          if (line.startsWith('event:')) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith('data:')) {
            const raw = line.slice(5).trim();
            if (!raw) continue;
            let parsed;
            try { parsed = JSON.parse(raw); } catch { continue; }
            if (eventName === 'route') {
              draft.agent = parsed;
              streamingDraft.value = draft;
              agentPhase.value = `已路由至 ${parsed.label}…`;
            } else if (eventName === 'graph_node' && parsed?.phase === 'node_start') {
              const nodeLabels = {
                supervisor_route: '主管路由分发中…',
                memory_and_rag_enrich: '检索 5 表 RAG 与统一记忆…',
                siting_specialist: '空间选址与投资精算专家勘察中…',
                commute_specialist: '多约束出行决策专家推理中…',
                map_specialist: '空间探索与可视化专家推理中…',
                city_intel_specialist: '武汉知识与情报专家推理中…',
                itinerary_specialist: '多日行程专家推理中…',
                coordinated_specialist: '多专家协同推理中…',
                response_critic_guardrail: '统一接地与安全核验中…'
              };
              if (nodeLabels[parsed.node]) agentPhase.value = nodeLabels[parsed.node];
            } else if (eventName === 'delta' && parsed?.text) {
              draft.content += parsed.text;
              streamingDraft.value = draft;
              scrollToBottom();
            } else if (eventName === 'error') {
              throw new Error(parsed?.error || '助手流式响应失败');
            } else if (eventName === 'done') {
              donePayload = parsed;
            }
          }
        }
      }
      streamingDraft.value = null;
      if (!donePayload) throw new Error('助手流式连接提前中断，请重试');
      return donePayload;
    } catch (error) {
      streamingDraft.value = null;
      lastError = error;
      if (!disposed && !turnCancelled && attempt === 0 && /fetch|network/i.test(error?.message || '')) {
        continue;
      }
      break;
    } finally {
      pendingRequests.delete(controller);
      window.clearTimeout(timeout);
    }
  }
  if (lastError?.name === 'AbortError') throw new Error('智能体响应超时：上游大模型长时间无响应（已自动重试），请稍后再试');
  if (/fetch|network/i.test(lastError?.message || '')) throw new Error('智能体服务连接失败，请确认本地服务仍在运行');
  throw lastError || new Error('助手暂不可用');
}

// Only recent, conversational turns go to the model. Proactive city alerts, errors and tool-progress stubs are noise;
// replaying long past answers makes the model imitate them (slower, costlier). Older context lives in memory/RAG.
const HISTORY_LIMIT = 8;
const HISTORY_ASSISTANT_CHARS = 600;
const historyMessages = () => messages.value
  .filter(message => !message.error && !message.proactive && !message.actionRuns?.length && !/^正在(?:为你|为您|执行[：:]?|查询|规划|生成|搜索)/.test((message.content || '').trim()))
  .slice(-HISTORY_LIMIT)
  .map(({ role, content: text }) => ({
    role,
    content: role === 'assistant' && text.length > HISTORY_ASSISTANT_CHARS ? `${text.slice(0, HISTORY_ASSISTANT_CHARS)}…` : text
  }));

function buildAgentContext() {
  return {
    ...(props.contextProvider?.() || {}),
    memory: memoryContext({ ...memory.value, messages: messages.value }),
    connectors: {
      ...connectorStatus.value,
      tools: (connectorStatus.value.tools || []).filter(tool => !String(tool).startsWith('agent_memory_'))
    }
  };
}

function scrollToBottom() {
  const list = messageList.value;
  if (list) list.scrollTo({ top: hasConversation.value ? list.scrollHeight : 0, behavior: 'auto' });
}

async function preparePrompt(prompt) {
  if (!input.value.trim()) input.value = prompt;
  await nextTick();
  composerInput.value?.focus({ preventScroll: true });
}

defineExpose({ preparePrompt });

function handleComposerEnter(event) {
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  void send();
}

function collectSources(results = []) {
  const seen = new Set();
  return results.flatMap(result => Array.isArray(result?.data?.sources) ? result.data.sources : [])
    .filter(source => {
      if (!source?.url || seen.has(source.url)) return false;
      seen.add(source.url);
      return true;
    })
    .slice(0, 10);
}

function cancelSending() {
  if (!sending.value) return;
  turnCancelled = true;
  pendingRequests.forEach(controller => controller.abort());
  pendingRequests.clear();
  agentPhase.value = '';
}

async function send(preset = '') {
  const content = (preset || input.value).trim();
  if (!content || sending.value) return;
  input.value = '';
  messages.value.push({ role: 'user', content });
  sending.value = true;
  turnCancelled = false;
  agentPhase.value = '正在分析需求…';
  emit('message-sent');
  await nextTick();
  scrollToBottom();
  try {
    let gatheredSources = [];
    const completed = new Set();
    const turnToolResults = [];
    let data = await postQwen({ threadId: chatThreadId.value, messages: historyMessages(), context: buildAgentContext() });
    for (let round = 0; round < 3; round += 1) {
      if (disposed || turnCancelled) return;
      const proposed = Array.isArray(data.actions) ? data.actions : [];
      const actions = selectAgentActions(proposed, completed);
      const replyText = proposed.length && !actions.length
        ? (data.content || '本轮所需操作已执行，结果见上方。')
        : data.content;
      const assistantMessage = reactive({
        role: 'assistant',
        content: replyText,
        agent: data.agent || null,
        grounding: data.grounding || null,
        commuteAudit: data.commuteAudit || null,
        routeCorridor: data.routeCorridor || null,
        isochroneReachable: data.isochroneReachable || null,
        liveCityPulse: data.liveCityPulse || null,
        carriedOverEntities: Array.isArray(data.carriedOverEntities) ? data.carriedOverEntities : [],
        ephemeralTags: Array.isArray(data.ephemeralTags) ? data.ephemeralTags : [],
        graph: data.graph || null,
        plan: Array.isArray(data.plan) ? data.plan : [],
        sources: actions.length ? [] : gatheredSources,
        actionRuns: actions.map(action => ({ label: actionName(action), status: 'pending', detail: '等待执行' }))
      });
      messages.value.push(assistantMessage);
      await nextTick();
      scrollToBottom();
      if (!actions.length) break;
      agentPhase.value = `第 ${round + 1} 轮 · 正在执行工具…`;
      const toolResults = await runActions(assistantMessage, actions, completed);
      if (disposed || turnCancelled) return;
      toolResults.forEach(result => turnToolResults.push({ ...result, round: round + 1 }));
      gatheredSources = [...gatheredSources, ...collectSources(toolResults)]
        .filter((source, index, array) => array.findIndex(item => item.url === source.url) === index)
        .slice(0, 10);
      const isFinalRound = round === 2;
      agentPhase.value = isFinalRound ? '正在汇总最终结果…' : `第 ${round + 1} 轮完成 · 正在推理下一步…`;
      if (isFinalRound) {
        try {
          const summary = await postQwen({
            threadId: chatThreadId.value,
            messages: historyMessages(),
            context: buildAgentContext(),
            toolResults: turnToolResults.slice(-8),
            finalSynthesis: true
          });
          if (disposed || turnCancelled) return;
          messages.value.push({
            role: 'assistant',
            content: summary.content || '已完成本轮工具调用。',
            agent: summary.agent || null,
            grounding: summary.grounding || null,
            commuteAudit: summary.commuteAudit || null,
            graph: summary.graph || null,
            sources: gatheredSources
          });
        } catch {
          if (disposed || turnCancelled) return;
          const allSucceeded = toolResults.every(result => result.ok);
          messages.value.push({
            role: 'assistant',
            content: allSucceeded
              ? '本轮地图操作与数据查询已经完成。为控制工具调用次数已自动收束；如需继续筛选地点或调整路线，可以直接告诉我。'
              : '部分步骤暂未完成，本轮已在安全调用上限处暂停。你可以让我重试失败步骤或换一种方案。',
            sources: gatheredSources
          });
        }
        break;
      }
      data = await postQwen({
        threadId: chatThreadId.value,
        messages: historyMessages(),
        context: buildAgentContext(),
        toolResults: turnToolResults.slice(-8)
      });
    }
  } catch (error) {
    if (!disposed) {
      messages.value.push({
        role: 'assistant',
        error: !turnCancelled,
        content: turnCancelled ? '已停止本次智能体执行。' : error.message
      });
    }
  } finally {
    sending.value = false;
    agentPhase.value = '';
    turnCancelled = false;
    await nextTick();
    scrollToBottom();
  }
}

// —— 主动情报推送 ——
function pushProactiveEvent(event) {
  const text = [event.title, event.detail, event.suggestion].filter(Boolean).join('\n');
  const duplicated = messages.value.slice(-20).some(message =>
    message.proactive && message.content === text && Date.now() - Number(message.ts || 0) < 30 * 60 * 1000
  );
  if (duplicated) {
    lastCheckAt.value = event.ts;
    return;
  }
  messages.value.push({
    role: 'assistant',
    proactive: true,
    level: event.level,
    content: text,
    ts: event.ts
  });
  lastCheckAt.value = event.ts;
}

function formatCheckTime(ts) {
  if (!ts) return '—';
  const time = new Date(ts);
  return `${String(time.getHours()).padStart(2, '0')}:${String(time.getMinutes()).padStart(2, '0')}`;
}

async function manualPoll() {
  if (!monitor) return;
  await monitor.pollNow();
  lastCheckAt.value = monitor.lastCheckAt;
}

function persistMemory() {
  saveAgentMemory({ ...memory.value, messages: messages.value });
}

function scheduleCloudSave() {
  clearTimeout(cloudSyncTimer);
  if (!memory.value.profile.syncEnabled || !connectorStatus.value.mcpConfigured) return;
  syncState.value = '等待同步…';
  cloudSyncTimer = setTimeout(async () => {
    try {
      const snapshot = normaliseAgentMemory({ ...memory.value, messages: messages.value, updatedAt: Date.now() });
      await cloudMemoryTools.save(snapshot.profile.syncId, snapshot);
      syncState.value = '已同步到城市连接器';
    } catch (error) {
      syncState.value = `云同步失败：${error?.message || '服务不可用'}`;
    }
  }, 1500);
}

async function refreshConnectorStatus() {
  try {
    connectorStatus.value = await getCityConnectorStatus();
    syncState.value = connectorStatus.value.mcpConfigured ? '可开启跨设备同步' : '仅保存在当前浏览器';
  } catch (error) {
    syncState.value = `连接器不可用：${error?.message || '未知错误'}`;
  }
}

async function loadCloudMemory() {
  if (!memory.value.profile.syncEnabled || !connectorStatus.value.mcpConfigured) return;
  syncState.value = '正在读取云端记忆…';
  try {
    const response = await cloudMemoryTools.load(memory.value.profile.syncId);
    const remote = response?.data?.memory || response?.data;
    if (remote?.profile && Number(remote.updatedAt) > Number(memory.value.updatedAt)) {
      memory.value = saveAgentMemory(remote);
      messages.value = memory.value.messages.length ? memory.value.messages : [welcomeMessage];
    }
    syncState.value = '云端记忆已连接';
  } catch (error) {
    syncState.value = `云端读取失败：${error?.message || '服务不可用'}`;
  }
}

function addFrequentPlace() {
  if (!newPlaceName.value.trim() || !newPlaceAddress.value.trim()) return;
  memory.value = applyProfileMemory(memory.value, {
    placeName: newPlaceName.value,
    placeAddress: newPlaceAddress.value
  });
  newPlaceName.value = '';
  newPlaceAddress.value = '';
}

function removeFrequentPlace(name) {
  memory.value.profile.frequentPlaces = memory.value.profile.frequentPlaces.filter(place => place.name !== name);
}

function clearHistory() {
  memory.value = clearAgentConversation(memory.value);
  chatThreadId.value = `chat-${Date.now()}`;
  messages.value = [welcomeMessage];
  nextTick(scrollToBottom);
}

async function handleSyncToggle() {
  if (memory.value.profile.syncEnabled) await loadCloudMemory();
  else syncState.value = '仅保存在当前浏览器';
}

watch(messages, () => {
  clearTimeout(persistenceTimer);
  persistenceTimer = setTimeout(() => {
    persistMemory();
    scheduleCloudSave();
  }, 400);
}, { deep: true });

function syncUnifiedProfileMemory() {
  const profile = memory.value?.profile;
  if (!profile) return;
  fetch('/api/agent/memory/sync', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ userId: profile.syncId || 'default', city: props.city || '武汉市', profile })
  }).catch(() => {});
}

watch(() => memory.value.profile, () => {
  persistMemory();
  syncUnifiedProfileMemory();
  scheduleCloudSave();
}, { deep: true });

watch(() => props.cityMode, active => {
  if (active) monitor?.start();
  else monitor?.stop();
});

onMounted(async () => {
  checkStatus();
  await refreshConnectorStatus();
  await loadCloudMemory();
  if (disposed) return;
  // 主动巡检：不依赖对话密钥，数据接口本身可用即可运行
  monitor = createCityEventMonitor({
    city: props.city,
    hasRealtimeTraffic: () => connectorStatus.value.tools.includes('realtime_traffic'),
    onEvent: pushProactiveEvent,
    onPollEnd: ts => { lastCheckAt.value = ts; }
  });
  if (props.cityMode) monitor.start();
});

onBeforeUnmount(() => {
  disposed = true;
  pendingRequests.forEach(controller => controller.abort());
  monitor?.stop();
  clearTimeout(persistenceTimer);
  clearTimeout(cloudSyncTimer);
});
</script>

<template>
  <section class="agent-panel" aria-label="武汉城市智能体">
    <header>
      <div class="agent-logo"><AppIcon name="spark" :size="21" /></div>
      <div class="header-title">
        <h1>武汉城市智能体</h1>
        <small>规划行程、比价、查沿途消息</small>
      </div>
      <span class="monitor-state" :class="{ online: lastCheckAt }">
        <i></i>{{ lastCheckAt ? `巡检 ${formatCheckTime(lastCheckAt)}` : '待首次巡检' }}
      </span>
      <button class="profile-toggle" :class="{ active: profileOpen }" :aria-expanded="profileOpen" aria-label="用户画像与记忆" title="用户画像与记忆" @click="profileOpen = !profileOpen"><AppIcon name="settings" :size="17" /></button>
    </header>

    <div class="content">
      <section v-if="profileOpen" class="profile-editor" aria-label="用户画像与长时记忆">
        <div class="profile-heading"><div><small>LONG-TERM MEMORY</small><strong>我的城市档案</strong></div><span>自动保存</span></div>
        <div class="profile-grid">
          <label><span>称呼</span><input v-model.trim="memory.profile.name" maxlength="30" placeholder="例：小林"></label>
          <label><span>默认出行</span><select v-model="memory.profile.preferredMode"><option v-for="modeItem in travelModes" :key="modeItem.id" :value="modeItem.id">{{ modeItem.label }}</option></select></label>
          <label class="wide"><span>家</span><input v-model.trim="memory.profile.home" maxlength="120" placeholder="例：武汉大学西门"></label>
          <label class="wide"><span>公司 / 学校</span><input v-model.trim="memory.profile.work" maxlength="120" placeholder="例：武汉市民之家"></label>
        </div>
        <div class="preference-row">
          <label><input v-model="memory.profile.careWeather" type="checkbox">天气</label>
          <label><input v-model="memory.profile.careAirQuality" type="checkbox">空气</label>
          <label><input v-model="memory.profile.careRestriction" type="checkbox">限行</label>
        </div>
        <div class="places">
          <div v-for="place in memory.profile.frequentPlaces" :key="place.name" class="place-chip"><span><b>{{ place.name }}</b>{{ place.address }}</span><button aria-label="删除常用地点" @click="removeFrequentPlace(place.name)">×</button></div>
          <div class="place-form"><input v-model.trim="newPlaceName" maxlength="30" placeholder="别名，如健身房"><input v-model.trim="newPlaceAddress" maxlength="120" placeholder="地点或地址"><button :disabled="!newPlaceName || !newPlaceAddress" @click="addFrequentPlace">添加</button></div>
        </div>
        <label class="sync-row" :class="{ disabled: !connectorStatus.mcpConfigured }"><input v-model="memory.profile.syncEnabled" type="checkbox" :disabled="!connectorStatus.mcpConfigured" @change="handleSyncToggle"><span><b>跨设备记忆</b><small>{{ syncState }}</small></span></label>
        <div class="profile-actions"><span>对话时画像会作为上下文发送给 Qwen</span><button @click="clearHistory">清空对话</button></div>
      </section>

      <div ref="messageList" class="messages">
        <div role="log" aria-label="出行对话">
        <div v-if="!hasConversation" class="agent-welcome">
          <p>告诉我从哪里出发、要去哪里，想更快还是少走路。</p>
          <div class="starter-cards"><button v-for="card in starterCards" :key="card.title" :disabled="sending" @click="send(card.prompt)"><span class="starter-icon"><AppIcon :name="card.icon" :size="18" /></span><span><b>{{ card.title }}</b><small>{{ card.description }}</small></span><AppIcon name="arrow" :size="14" /></button></div>
        </div>
        <div v-for="(message,index) in (hasConversation ? visibleMessages : [])" :key="`${messages.length - visibleMessages.length + index}-${message.ts || ''}`" class="message" :class="[message.role,{ error:message.error, proactive:message.proactive }]">
          <span class="avatar">{{ message.proactive ? '⚡' : (message.role === 'assistant' ? 'Q' : '你') }}</span>
          <div class="message-body">
            <em v-if="message.proactive" class="proactive-tag" :class="message.level">{{ eventLevelName[message.level] || '情报' }} · 主动推送</em>
            <div v-else-if="message.agent?.label" class="agent-meta-row">
              <em class="agent-route-tag" :title="`运行时：${message.agent.runtime || 'supervisor'} · 工具数：${message.agent.toolCount ?? 0}`">{{ message.agent.label }}</em>
              <em v-if="message.grounding" class="grounding-tag" :class="{ warn: !message.grounding.passed }" :title="`RAG 证据：${message.grounding.ragHitsCount ?? 0} · 实体事实：${message.grounding.mentionedPlacesCount ?? 0}`">接地 {{ message.grounding.groundingScore }}%</em>
              <em v-if="message.routeCorridor" class="spatial-tag">路线走廊 · {{ message.routeCorridor.bufferM }}m</em>
              <em v-if="message.isochroneReachable" class="spatial-tag">等时圈 · {{ message.isochroneReachable.maxMinutes }}分</em>
              <em v-if="message.liveCityPulse?.realtime" class="pulse-tag">实时 TMC 脉搏</em>
              <em v-if="message.carriedOverEntities?.length" class="coref-tag">指代承接 · {{ message.carriedOverEntities[0] }}</em>
              <em v-if="message.ephemeralTags?.length" class="ephemeral-tag">临时场景 · {{ message.ephemeralTags[0] }}</em>
              <em v-if="message.commuteAudit?.warnings?.length" class="audit-tag" :class="{ blocking: message.commuteAudit.blockingCount > 0 }">约束核验 {{ message.commuteAudit.warnings.length }}</em>
            </div>
            <p>{{ message.content }}</p>
            <ol v-if="message.plan?.length" class="task-plan">
              <li v-for="(step,stepIndex) in message.plan" :key="stepIndex"><i>{{ stepIndex + 1 }}</i><span>{{ step }}</span></li>
            </ol>
            <div v-if="message.sources?.length" class="web-sources">
              <div class="source-heading"><span>WEB INTELLIGENCE</span><small>公开网络来源 · 非平台全量流</small></div>
              <a v-for="(source,sourceIndex) in message.sources" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer">
                <i>{{ sourceIndex + 1 }}</i><span><b>{{ source.title }}</b><small>{{ source.siteName || '网络来源' }}</small></span><em>↗</em>
              </a>
            </div>
            <div v-if="message.actionRuns?.length" class="action-runs">
              <div v-for="(run,actionIndex) in message.actionRuns" :key="actionIndex" :class="['action-run',run.status]">
                <i></i><span>{{ run.label }}</span><small>{{ run.detail }}</small>
              </div>
            </div>
          </div>
        </div>
        <div v-if="sending && streamingDraft?.content" class="message assistant">
          <span class="avatar">Q</span>
          <div class="message-body">
            <em v-if="streamingDraft.agent?.label" class="agent-route-tag">路由 · {{ streamingDraft.agent.label }}</em>
            <p>{{ streamingDraft.content }}<span class="stream-cursor">▍</span></p>
          </div>
        </div>
        <div v-else-if="sending" class="message assistant"><span class="avatar">Q</span><p class="thinking"><i></i><i></i><i></i><span v-if="agentPhase">{{ agentPhase }}</span></p></div>
        <div v-if="statusChecked && !configured" class="setup-note">AI 对话接口待配置：请在 <b>.env.local</b> 中补充 <b>DASHSCOPE_API_KEY</b>。主动巡检不依赖该密钥，仍会推送城市情报。</div>
          <slot name="trip" />
        </div>
      </div>

      <div class="composer">
        <textarea ref="composerInput" v-model="input" rows="2" aria-label="向城市智能体提问" placeholder="例如，武汉大学到黄鹤楼最经济的路线" @keydown.enter.exact="handleComposerEnter"></textarea>
        <button v-if="sending" type="button" class="stop-btn" aria-label="停止执行" title="停止当前智能体执行" @click="cancelSending">■</button>
        <button v-else :disabled="!input.trim()" aria-label="发送消息" @click="send()">↑</button>
      </div>
      <footer>
        <button class="refresh" title="立即巡检一次" aria-label="立即巡检" @click.stop="manualPoll">⟳ 立即巡检</button>
        <span>{{ model }} · {{ searchConfigured ? '联网搜索已开启' : '联网搜索未开启' }}</span>
      </footer>
    </div>
  </section>
</template>

<style scoped>
.agent-panel{position:relative;width:100%;overflow:hidden;border:1px solid rgba(25,111,139,.2);border-radius:14px;color:#153545;background:rgba(244,251,253,.98);box-shadow:0 18px 46px rgba(16,48,64,.18);font-family:'Microsoft YaHei',Arial,sans-serif}
.agent-panel header{min-height:58px;padding:0 13px;display:flex;align-items:center;gap:10px;border-bottom:1px solid rgba(25,111,139,.12);cursor:pointer;background:linear-gradient(110deg,rgba(224,246,252,.98),rgba(247,252,253,.96))}
.agent-logo{width:28px;height:28px;flex:0 0 auto;display:grid;place-items:center;border-radius:9px;color:#fff;background:linear-gradient(145deg,#16a9ca,#2375df);font:bold 13px/1 Arial;box-shadow:0 5px 12px rgba(27,137,188,.28)}
.header-title{display:flex;flex-direction:column;gap:3px}
.header-title small{color:#168ca9;font:8px/1 monospace;letter-spacing:.16em}
.header-title strong{font-size:14px;letter-spacing:.04em}
.monitor-state{margin-left:auto;display:flex;align-items:center;gap:5px;color:#80969e;font-size:9px;white-space:nowrap}
.monitor-state i{width:6px;height:6px;border-radius:50%;background:#9aaeb5}
.monitor-state.online i{background:#25c989;box-shadow:0 0 8px rgba(37,201,137,.7);animation:blink 2s infinite}
.monitor-state b{min-width:16px;height:16px;padding:0 4px;display:grid;place-items:center;border-radius:8px;color:#fff;background:#ef5c46;font-size:9px}
@keyframes blink{50%{opacity:.4}}
.agent-panel header button{width:24px;height:24px;margin-left:2px;border:0;color:#53727e;background:transparent;font-size:17px;cursor:pointer}
.agent-panel header .profile-toggle{margin-left:0;border:1px solid transparent;border-radius:7px;font-size:13px}
.agent-panel header .profile-toggle:hover,.agent-panel header .profile-toggle.active{border-color:#b9dce5;color:#168ca9;background:#edf9fc}

.content{padding:12px 13px 11px}
.profile-editor{margin-bottom:11px;padding:11px;border:1px solid #cce4ea;border-radius:11px;background:linear-gradient(155deg,#f7fcfd,#eaf7fa);box-shadow:inset 0 1px rgba(255,255,255,.85)}
.profile-heading{display:flex;align-items:center;justify-content:space-between;margin-bottom:9px}
.profile-heading>div{display:flex;flex-direction:column;gap:3px}.profile-heading small{color:#1990ab;font:7px/1 monospace;letter-spacing:.16em}.profile-heading strong{color:#193f4e;font-size:12px}
.profile-heading>span{padding:3px 6px;border-radius:8px;color:#248763;background:#e2f8ef;font-size:8px}
.profile-grid{display:grid;grid-template-columns:1fr 1fr;gap:7px}
.profile-grid label{display:flex;flex-direction:column;gap:4px;color:#64808b;font-size:8px}.profile-grid label.wide{grid-column:1/-1}
.profile-grid input,.profile-grid select,.place-form input{min-width:0;height:29px;padding:0 8px;border:1px solid #cfe3e9;border-radius:7px;color:#204553;background:#fff;font-size:10px;outline:none}
.profile-grid input:focus,.profile-grid select:focus,.place-form input:focus{border-color:#28aac9;box-shadow:0 0 0 2px rgba(40,170,201,.09)}
.preference-row{margin:9px 0 7px;display:flex;align-items:center;gap:13px;color:#466773;font-size:9px}.preference-row label{display:flex;align-items:center;gap:4px}.preference-row input,.sync-row input{accent-color:#1aa7c7}
.places{display:grid;gap:5px}.place-chip{display:flex;align-items:center;gap:6px;padding:5px 7px;border-radius:7px;color:#6a8189;background:rgba(255,255,255,.82);font-size:8px}.place-chip span{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.place-chip b{margin-right:5px;color:#245260}.place-chip button{border:0;color:#8ba0a7;background:transparent;cursor:pointer}
.place-form{display:grid;grid-template-columns:.7fr 1.3fr 38px;gap:4px}.place-form input{height:27px;font-size:8px}.place-form button{border:0;border-radius:7px;color:#fff;background:#219fbc;font-size:8px;cursor:pointer}.place-form button:disabled{opacity:.45;cursor:not-allowed}
.sync-row{margin-top:9px;padding:7px;display:flex;align-items:center;gap:7px;border:1px solid #cfe5eb;border-radius:8px;color:#285260;background:rgba(255,255,255,.7);font-size:9px}.sync-row>span{display:flex;flex-direction:column;gap:2px}.sync-row small{color:#78919a;font-size:8px}.sync-row.disabled{opacity:.65}
.profile-actions{margin-top:8px;display:flex;align-items:center;justify-content:space-between;color:#81959c;font-size:8px}.profile-actions button{padding:3px 7px;border:1px solid #e5cfc8;border-radius:7px;color:#af654e;background:#fff8f5;font-size:8px;cursor:pointer}
.messages{max-height:300px;overflow-y:auto;margin-bottom:9px}
.messages::-webkit-scrollbar{width:4px}.messages::-webkit-scrollbar-thumb{background:#cfe3e9;border-radius:4px}
.message{margin-bottom:11px;display:flex;align-items:flex-start;gap:7px}
.avatar{flex:0 0 24px;width:24px;height:24px;display:grid;place-items:center;border-radius:7px;color:#fff;background:#7d99a4;font:bold 9px/1 Arial}
.message.assistant .avatar{background:linear-gradient(145deg,#16a9ca,#2375df)}
.message.proactive .avatar{background:linear-gradient(145deg,#f59e2d,#ef5c46)}
.message.user .avatar{background:#218eaa}
.message-body{max-width:88%;min-width:0}
.message-body>p{margin:0;padding:8px 11px;border-radius:4px 11px 11px 11px;color:#1c4250;background:#eef7fa;font-size:11px;line-height:1.7;white-space:pre-wrap;word-break:break-word}
.message.user .message-body>p{border-radius:11px 4px 11px 11px;color:#fff;background:#218eaa}
.message.error .message-body>p{color:#a45a35;background:#fff1e8}
.message.proactive .message-body>p{border:1px solid rgba(245,158,45,.28);background:linear-gradient(160deg,#fff8ef,#f2fafc)}
.proactive-tag{display:inline-block;margin-bottom:3px;padding:2px 6px;border-radius:5px;font:8px/1.4 monospace;letter-spacing:.08em;font-style:normal;color:#a06a1c;background:#fdeecd}
.proactive-tag.danger{color:#b23f24;background:#fadbd2}
.agent-meta-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px;margin-bottom:3px}
.agent-route-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#116b82;background:#dff3f8;border:1px solid #c3e6ef}
.grounding-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#1b7352;background:#e4f7ef;border:1px solid #bde8d6}
.grounding-tag.warn{color:#9a5b13;background:#fef3df;border-color:#f4d7a1}
.audit-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#8a4f0e;background:#fff4e2;border:1px solid #f2d39c}
.audit-tag.blocking{color:#a82a1e;background:#fde9e7;border-color:#f3bab4}
.spatial-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#0f5f58;background:#dff7f4;border:1px solid #b5e6df}
.pulse-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#5b21b6;background:#efe9fe;border:1px solid #d5c4fb}
.coref-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#1d4ed8;background:#e8f0fe;border:1px solid #bfdbfe}
.ephemeral-tag{display:inline-block;padding:2px 6px;border-radius:5px;font:8px/1.4 sans-serif;font-style:normal;color:#92400e;background:#fef3c7;border:1px solid #fde68a}
.task-plan{margin:5px 0 0;padding:7px 8px;display:grid;gap:5px;border:1px solid #d4e9ee;border-radius:8px;background:#f8fcfd;list-style:none}.task-plan li{display:flex;align-items:flex-start;gap:6px;color:#52717c;font-size:9px;line-height:1.45}.task-plan i{width:15px;height:15px;flex:0 0 15px;display:grid;place-items:center;border-radius:50%;color:#fff;background:#25a8c6;font:normal 8px/1 Arial}
.web-sources{margin-top:6px;padding:7px;border:1px solid #cde5eb;border-radius:9px;background:#f8fcfd}.source-heading{margin-bottom:5px;display:flex;align-items:center;justify-content:space-between;gap:6px}.source-heading>span{color:#178da8;font:7px/1 monospace;letter-spacing:.13em}.source-heading>small{color:#8a9da4;font-size:7px}.web-sources>a{padding:5px 4px;display:grid;grid-template-columns:16px 1fr 10px;align-items:center;gap:5px;color:#335d6c;text-decoration:none;border-top:1px solid #e5f0f3}.web-sources>a:first-of-type{border-top:0}.web-sources>a>i{width:15px;height:15px;display:grid;place-items:center;border-radius:50%;color:#fff;background:#29a8c8;font:normal 7px/1 Arial}.web-sources>a>span{min-width:0;display:flex;flex-direction:column;gap:2px}.web-sources a b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:8px}.web-sources a small{color:#8a9da4;font-size:7px}.web-sources a em{color:#28a4c2;font-size:9px;font-style:normal}.web-sources>a:hover b{color:#168ca9}
.thinking{display:flex;align-items:center;gap:4px;padding:10px !important}
.thinking span{margin-left:5px;color:#4f7380;font-size:10px}
.stream-cursor{display:inline-block;margin-left:2px;color:#168ca9;animation:blink 1s infinite}
.thinking i{width:6px;height:6px;border-radius:50%;background:#8fb3c0;animation:pulse 1s infinite}
.thinking i:nth-child(2){animation-delay:.15s}.thinking i:nth-child(3){animation-delay:.3s}
.setup-note{padding:9px 11px;border:1px dashed #b9d6de;border-radius:9px;color:#5a7681;font-size:10px;line-height:1.7;background:#f4fafc}
.action-runs{margin-top:5px;display:grid;gap:4px}
.action-run{padding:6px 8px;display:grid;grid-template-columns:8px 1fr auto;align-items:center;gap:6px;border:1px solid #d7e8ec;border-radius:7px;color:#4b6872;background:#f8fbfc;font-size:9px}
.action-run i{width:7px;height:7px;border-radius:50%;background:#a8b9bf}
.action-run small{color:#82969d;font-size:8px}
.action-run.running i{background:#29a8c8;box-shadow:0 0 0 3px rgba(41,168,200,.12);animation:pulse 1s infinite}
.action-run.success{border-color:#cce9dc;background:#f1fbf6}
.action-run.success i{background:#2cc48a}
.action-run.error{border-color:#f1d8ce;background:#fff7f2}
.action-run.error i{background:#ef795c}
.action-run.error small{color:#bf624d}
.suggestions{margin-bottom:9px;display:flex;flex-wrap:wrap;gap:5px}
.suggestions button{padding:4px 9px;border:1px solid #cfe4ea;border-radius:12px;color:#2d6a7d;background:#fff;font-size:10px;cursor:pointer;transition:.2s}
.suggestions button:hover{border-color:#29a8c8;color:#168ca9;background:#f0fafd}
.composer{display:flex;align-items:flex-end;gap:7px}
.composer textarea{flex:1;max-height:64px;padding:9px 11px;resize:none;border:1px solid #cfe4ea;border-radius:10px;color:#193b48;background:#fff;font-size:11px;line-height:1.6;outline:none}
.composer textarea:focus{border-color:#29a8c8;box-shadow:0 0 0 3px rgba(41,168,200,.1)}
.composer button{width:34px;height:34px;border:0;border-radius:10px;color:#fff;background:linear-gradient(145deg,#19b8dc,#2563eb);font-size:14px;cursor:pointer;box-shadow:0 5px 14px rgba(24,140,190,.3)}
.composer button.stop-btn{background:linear-gradient(145deg,#ef6b52,#d9483b);font-size:11px;box-shadow:0 5px 14px rgba(217,72,59,.28)}
.composer button:disabled{opacity:.45;cursor:not-allowed}
footer{display:flex;align-items:center;justify-content:space-between;margin-top:9px;padding-top:8px;border-top:1px solid #e3f0f4;color:#8aa0a9;font-size:8px;letter-spacing:.03em}
footer .refresh{border:1px solid #cfe4ea;border-radius:12px;color:#2d6a7d;background:#fff;font-size:9px;padding:3px 8px;cursor:pointer}
footer .refresh:hover{border-color:#29a8c8;color:#168ca9}
@keyframes pulse{50%{opacity:.45}}
</style>
