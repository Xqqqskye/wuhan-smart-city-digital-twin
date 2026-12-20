<script setup>
import { onMounted, ref } from 'vue';
import AppIcon from './AppIcon.vue';

const emit = defineEmits(['close']);
const loading = ref(false);
const status = ref(null);
const traces = ref({ count: 0, avgDurationMs: 0, spans: [] });
const pulse = ref(null);

async function refreshAll() {
  loading.value = true;
  try {
    const [stRes, trRes, plRes] = await Promise.all([
      fetch('/api/agent/status').then(r => r.ok ? r.json() : null).catch(() => null),
      fetch('/api/agent/traces?limit=24').then(r => r.ok ? r.json() : null).catch(() => null),
      fetch('/api/agent/city/pulse').then(r => r.ok ? r.json() : null).catch(() => null)
    ]);
    if (stRes) status.value = stRes;
    if (trRes) traces.value = trRes;
    if (plRes) pulse.value = plRes;
  } finally {
    loading.value = false;
  }
}

onMounted(refreshAll);
defineExpose({ refreshAll });
</script>

<template>
  <section class="trace-drawer" aria-label="智能体运行追踪与可观测性">
    <header class="drawer-head">
      <div>
        <small>UNIFIED SUPERVISOR · OTel TRACING</small>
        <h3>智能体运行态势</h3>
      </div>
      <div class="head-actions">
        <button type="button" class="icon-btn" :disabled="loading" title="刷新实时状态与追踪" @click="refreshAll">⟳</button>
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">✕</button>
      </div>
    </header>

    <div class="drawer-body">
      <div v-if="status" class="stat-grid">
        <div class="stat-card">
          <small>统一运行时</small>
          <strong>StateGraph 1+4+1</strong>
          <span>{{ status.model }} · {{ status.specialists?.length || 4 }} 专家在线</span>
        </div>
        <div class="stat-card">
          <small>5 表时空混合 RAG</small>
          <strong>{{ status.rag?.placesCount ?? 0 }} 实体</strong>
          <span>{{ status.rag?.embeddedChunks ?? 0 }}/{{ status.rag?.chunksCount ?? 0 }} 向量 · {{ status.rag?.relationsCount ?? 0 }} 走廊</span>
        </div>
      </div>

      <div v-if="pulse?.traffic?.corridors?.length" class="section-block">
        <div class="section-title">
          <strong>高德实时 TMC 通道（{{ pulse.fetchedAt?.slice(11, 16) || '实时' }}）</strong>
          <span>均速 {{ pulse.traffic.cityAvgSpeedKmh }} km/h</span>
        </div>
        <div class="corridor-list">
          <div v-for="c in pulse.traffic.corridors" :key="c.id" class="corridor-item">
            <span class="cor-name">{{ c.name }}</span>
            <em :class="['lvl', c.level === '畅通' ? 'ok' : c.level === '缓行' ? 'mid' : 'busy']">
              {{ c.level || '—' }} · {{ c.liveSpeedKmh || '—' }}km/h
            </em>
          </div>
        </div>
      </div>

      <div class="section-block">
        <div class="section-title">
          <strong>OpenTelemetry 节点追踪（{{ traces.count }} 条）</strong>
          <span>均值 {{ traces.avgDurationMs }} ms</span>
        </div>
        <div v-if="!traces.spans?.length" class="empty-hint">发送一条对话或空间查询，即可在此查看实时状态图 Span 耗时。</div>
        <div v-else class="span-list">
          <div v-for="sp in traces.spans" :key="sp.spanId" class="span-item">
            <i :class="['dot', sp.status]"></i>
            <span class="sp-name" :title="sp.name">{{ sp.name }}</span>
            <small class="sp-ms">{{ sp.durationMs }}ms</small>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.trace-drawer {
  position: absolute; z-index: 26; top: 108px; left: 20px; width: min(360px, calc(100vw - 40px));
  max-height: calc(100vh - 156px); display: flex; flex-direction: column; overflow: hidden;
  border-radius: 14px; border: 1px solid rgba(25,111,139,.22); background: rgba(246,252,254,.97);
  color: #153545; box-shadow: 0 18px 44px rgba(12,42,58,.2); backdrop-filter: blur(12px);
}
.drawer-head { display: flex; align-items: center; justify-content: space-between; padding: 11px 14px; border-bottom: 1px solid #d5e8ee; background: linear-gradient(110deg, #e3f6fb, #f7fcfd); }
.drawer-head small { display: block; color: #168ca9; font: 700 8px/1 monospace; letter-spacing: .12em; }
.drawer-head h3 { margin: 3px 0 0; font-size: 14px; color: #123746; }
.head-actions { display: flex; gap: 6px; }
.icon-btn { width: 26px; height: 26px; border: 1px solid #c9e2ea; border-radius: 7px; background: #fff; color: #365c69; cursor: pointer; font-size: 13px; }
.icon-btn:hover { border-color: #168ca9; color: #168ca9; }
.drawer-body { padding: 12px 14px; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; }
.stat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.stat-card { padding: 9px 10px; border-radius: 10px; border: 1px solid #d4e8ee; background: #fff; display: flex; flex-direction: column; gap: 3px; }
.stat-card small { color: #678590; font-size: 10px; }
.stat-card strong { color: #0f5f58; font-size: 13px; }
.stat-card span { color: #54727d; font-size: 10px; }
.section-block { display: flex; flex-direction: column; gap: 6px; }
.section-title { display: flex; align-items: center; justify-content: space-between; font-size: 11px; color: #244a58; }
.section-title span { color: #66838d; font-size: 10px; }
.corridor-list, .span-list { display: flex; flex-direction: column; gap: 4px; }
.corridor-item, .span-item { display: flex; align-items: center; gap: 7px; padding: 6px 8px; border-radius: 8px; border: 1px solid #dcecf1; background: #fff; font-size: 11px; }
.cor-name, .sp-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #1f4553; }
.lvl { font-style: normal; font-size: 10px; padding: 2px 6px; border-radius: 5px; white-space: nowrap; }
.lvl.ok { background: #e3f7ee; color: #14734d; }
.lvl.mid { background: #fef3dc; color: #9a5b13; }
.lvl.busy { background: #fde9e7; color: #a82a1e; }
.dot { width: 7px; height: 7px; border-radius: 50%; background: #16a34a; flex: 0 0 auto; }
.dot.error { background: #dc2626; }
.sp-ms { color: #5d7b85; font: 600 10px/1 monospace; }
.empty-hint { padding: 10px; border-radius: 8px; border: 1px dashed #bfd9e1; color: #627f89; font-size: 11px; text-align: center; }
</style>
