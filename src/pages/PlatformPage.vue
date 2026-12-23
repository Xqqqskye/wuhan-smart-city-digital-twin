<script setup>
import { computed, defineAsyncComponent, onMounted, ref } from 'vue';
import AppIcon from '@/components/AppIcon.vue';
import BannerBar from '@/components/BannerBar.vue';
import SceneViewer3D from '@/components/SceneViewer3D.vue';
import TopButtons from '@/components/TopButtons.vue';
import TripPlanner from '@/components/TripPlanner.vue';
import TravelStudio from '@/components/TravelStudio.vue';
import SitingStudio from '@/components/SitingStudio.vue';
import ViewControl from '@/components/ViewControl.vue';
import { loadPerformanceMode, savePerformanceMode } from '@/utils/renderPreferences';
import { executeCityQuery } from '@/utils/cityDataService';
import '@/assets/platform.css';
import '@/assets/trip.css';

const QwenAssistant = defineAsyncComponent(() => import('@/components/QwenAssistant.vue'));

const mapViewerRef = ref(null);
const tripPlannerRef = ref(null);
const assistantRef = ref(null);
const itineraryRef = ref(null);
const sitingRef = ref(null);

const canvasMode = ref('none'); // 'none' | 'trip' | 'itinerary' | 'tools' | 'siting'
const itineraryDay = ref(null);
const itineraryMapActive = ref(false);

const currentMapStyle = ref('standard');
const enable3D = ref(true);
const currentCity = ref('武汉市');
const cityMode = ref(true);
const performanceMode = ref(loadPerformanceMode());
const coordinates = ref([114.3, 30.55]);
const livePulse = ref(null);

const mapToolsOpen = computed(() => canvasMode.value === 'tools');
const itineraryOpen = computed(() => canvasMode.value === 'itinerary');
const tripOpen = computed(() => canvasMode.value === 'trip');
const sitingOpen = computed(() => canvasMode.value === 'siting');

async function loadLivePulse(refresh = false) {
  try {
    const resp = await fetch(`/api/agent/city/pulse${refresh ? '?refresh=true' : ''}`);
    if (resp.ok) livePulse.value = await resp.json();
  } catch { /* 离线时保持默认标题 */ }
}

onMounted(() => {
  loadLivePulse(false);
});

function compareTrip(request, signal) {
  return mapViewerRef.value.compareTrip(request, signal);
}

function showTripRoute(trip, route, signal) {
  return mapViewerRef.value.showTripRoute(trip, route, signal);
}

function askAboutTrip() {
  assistantRef.value?.preparePrompt('请根据当前出行方案，比较耗时、费用和步行距离，帮我选一条。');
}

function togglePerformanceMode() {
  performanceMode.value = !performanceMode.value;
  savePerformanceMode(performanceMode.value);
}

const styleNames = {
  'standard-satellite': '新卫星', standard: '标准城市', 'streets-v12': '街道',
  'outdoors-v12': '户外', 'dark-v11': '暗夜', 'light-v11': '浅色',
  'navigation-day-v1': '导航日间', 'navigation-night-v1': '导航夜间'
};
const currentStyleName = computed(() => styleNames[currentMapStyle.value] || '自定义');

function handleChangeMapStyle(styleId) {
  currentMapStyle.value = styleId;
}

function handleToggle3D(enabled) {
  enable3D.value = enabled;
  if (enabled && performanceMode.value) {
    performanceMode.value = false;
    savePerformanceMode(false);
  }
}

function handleCityChanged(city) {
  cityMode.value = Boolean(city);
  if (city) currentCity.value = city;
}

function handleViewControl(config) {
  if (config.pitch > 20 && performanceMode.value) {
    performanceMode.value = false;
    savePerformanceMode(false);
  }
  mapViewerRef.value?.flyTo?.(config);
}

function getAgentContext() {
  return {
    city: currentCity.value,
    cityMode: cityMode.value,
    mapStyle: currentMapStyle.value,
    mapStyleName: currentStyleName.value,
    enable3D: enable3D.value && !performanceMode.value,
    performanceMode: performanceMode.value,
    ...(mapViewerRef.value?.getAgentContext?.() || {}),
    trip: tripPlannerRef.value?.getTripContext(),
    itinerary: itineraryRef.value?.getContext(),
    siting: sitingRef.value?.getContext()
  };
}

async function handleAgentAction(action) {
  if (action?.type === 'evaluate_site_selection') {
    openSitingCanvas();
    return sitingRef.value.runFromAssistant(action.args || {});
  }
  if (action?.type === 'plan_itinerary') {
    openItinerary();
    return itineraryRef.value.generateFromAssistant(action.args);
  }
  if (['confirm_itinerary', 'replace_itinerary_stop', 'delay_itinerary'].includes(action?.type)) {
    openItinerary();
    return itineraryRef.value.executeFromAssistant(action.type, action.args);
  }
  if (action?.type === 'plan_trip') {
    openTripCanvas();
    return tripPlannerRef.value.planFromAssistant(action.args);
  }
  if (action?.type === 'open_tool') {
    itineraryMapActive.value = false;
    canvasMode.value = 'tools';
  }
  if (action?.type === 'set_map_style') {
    const styleId = action.args?.styleId;
    if (!Object.prototype.hasOwnProperty.call(styleNames, styleId)) throw new Error('不支持该底图样式');
    handleChangeMapStyle(styleId);
    return { message: `已切换到${styleNames[styleId]}底图` };
  }
  if (action?.type === 'toggle_3d') {
    handleToggle3D(Boolean(action.args?.enabled));
    return { message: `已${action.args?.enabled ? '开启' : '关闭'}三维建筑` };
  }
  return mapViewerRef.value?.executeAgentAction?.(action) || Promise.reject(new Error('地图尚未就绪'));
}

async function handleAgentQuery(action) {
  if (action?.type === 'query_traffic') {
    await mapViewerRef.value?.setTrafficLayers?.({ districts: true });
  }
  return executeCityQuery(action, currentCity.value);
}

function locateWuhan() {
  mapViewerRef.value?.flyToWuhan();
}

function openItinerary() {
  if (!cityMode.value) locateWuhan();
  itineraryMapActive.value = true;
  canvasMode.value = 'itinerary';
}

function openTripCanvas() {
  if (!cityMode.value) locateWuhan();
  itineraryMapActive.value = false;
  canvasMode.value = 'trip';
}

function openSitingCanvas() {
  if (!cityMode.value) locateWuhan();
  itineraryMapActive.value = false;
  canvasMode.value = 'siting';
}

async function handleFocusSitingCandidate(cand) {
  if (!cand || !mapViewerRef.value) return;
  const places = [
    {
      name: `【候选 #${cand.rank}】${cand.name}`,
      lng: cand.gcj[0],
      lat: cand.gcj[1],
      category: 'candidate',
      summary: `综合 ${cand.compositeScore} 分 · 中性回本 ${cand.financial?.tiers?.neutral?.paybackMonths ?? '不可行'} 个月 · 总投 ¥${cand.financial?.totalCapexWan} 万`
    },
    ...(cand.topCompetitors || []).slice(0, 6).map(c => ({
      name: `竞品 · ${c.name}`,
      lng: c.gcj[0],
      lat: c.gcj[1],
      category: 'competitor',
      summary: `距候选点 ${c.distanceM}m · ${c.address || ''}`
    })),
    ...(cand.topHosts || []).slice(0, 3).map(h => ({
      name: `载体 · ${h.name}`,
      lng: h.gcj[0],
      lat: h.gcj[1],
      category: 'host',
      summary: `可落地场地 · 距中心 ${h.distanceM}m`
    })),
    ...(cand.demandPins || []).slice(0, 3).map(d => ({
      name: `${d.layerTag || '需求'} · ${d.name}`,
      lng: d.gcj[0],
      lat: d.gcj[1],
      category: 'food',
      summary: `客流/需求锚点 · 距中心 ${d.distanceM}m`
    }))
  ];
  try {
    await mapViewerRef.value.executeAgentAction({
      type: 'highlight_places',
      args: {
        title: `选址勘察：${cand.name}（${cand.spatialMetrics?.isochroneMinutes || 10}分钟辐射圈）`,
        places,
        isochronePolygon: cand.coveragePolygon
      }
    });
  } catch { /* ignore map transition races */ }
}

function askAboutSiting(prompt) {
  assistantRef.value?.preparePrompt(prompt);
}

function activateRouteMap() {
  itineraryMapActive.value = false;
  if (canvasMode.value === 'itinerary') canvasMode.value = 'none';
}

function toggleCanvas(mode) {
  if (canvasMode.value === mode) {
    canvasMode.value = 'none';
    return;
  }
  if (mode === 'trip') return openTripCanvas();
  if (mode === 'siting') return openSitingCanvas();
  if (!cityMode.value) locateWuhan();
  itineraryMapActive.value = false;
  canvasMode.value = 'tools';
}
</script>

<template>
  <main class="platform-page travel-workspace">
    <SceneViewer3D
      ref="mapViewerRef"
      :map-style="currentMapStyle"
      :enable3-d="enable3D"
      :performance-mode="performanceMode"
      :show-tools="mapToolsOpen && !itineraryOpen"
      :itinerary-day="itineraryMapActive ? itineraryDay : null"
      :itinerary-map-active="itineraryMapActive"
      start-in-city
      @city-changed="handleCityChanged"
      @camera-changed="coordinates = $event"
      @trip-replaced="tripPlannerRef?.clearTrip()"
      @route-shown="activateRouteMap"
      @request-detail="performanceMode = false; savePerformanceMode(false)"
    />

    <BannerBar :pulse="livePulse" @home="locateWuhan" @refresh-pulse="loadLivePulse(true)" />
    <TopButtons
      :map-style="currentMapStyle"
      :enable3-d="enable3D"
      :performance-mode="performanceMode"
      @change-map-style="handleChangeMapStyle"
      @toggle-3d="handleToggle3D"
      @toggle-performance="togglePerformanceMode"
    />
    <ViewControl v-if="cityMode" @view-control="handleViewControl" />

    <div class="map-workspace-buttons">
      <button type="button" class="map-tools-toggle" :class="{ active: sitingOpen }" :aria-expanded="sitingOpen" @click="toggleCanvas('siting')">
        <AppIcon name="bolt" :size="15" />空间选址决策
      </button>
      <button type="button" class="map-tools-toggle" :class="{ active: tripOpen }" :aria-expanded="tripOpen" @click="toggleCanvas('trip')">
        <AppIcon name="route" :size="15" />出行规划
      </button>
      <button type="button" class="map-tools-toggle" :class="{ active: mapToolsOpen }" :aria-expanded="mapToolsOpen" @click="toggleCanvas('tools')">
        <AppIcon name="layers" :size="15" />空间图层
      </button>
    </div>

    <SitingStudio
      v-show="sitingOpen"
      ref="sitingRef"
      @close="canvasMode = 'none'"
      @focus-candidate="handleFocusSitingCandidate"
      @ask-about-siting="askAboutSiting"
    />
    <TripPlanner
      v-show="tripOpen"
      ref="tripPlannerRef"
      standalone
      :compare="compareTrip"
      :show-route="showTripRoute"
      @ask-about-trip="askAboutTrip"
      @trip-ready="openTripCanvas"
      @close="canvasMode = 'none'"
    />
    <TravelStudio v-show="itineraryOpen" ref="itineraryRef" @day="itineraryDay = $event" @close="canvasMode = 'none'" />

    <QwenAssistant
      ref="assistantRef"
      class="trip-panel"
      :city="currentCity"
      :city-mode="cityMode"
      :context-provider="getAgentContext"
      :action-executor="handleAgentAction"
      :query-executor="handleAgentQuery"
    />

    <div class="system-bar">
      <span><i class="online"></i> Supervisor 1+4+1 · 5表 RAG · MCP 在线</span>
      <span>{{ currentStyleName }} · {{ performanceMode ? '流畅模式' : '精细模式' }}</span>
      <span class="coordinates">{{ coordinates[0].toFixed(4) }}° E&nbsp; {{ coordinates[1].toFixed(4) }}° N</span>
    </div>
  </main>
</template>

<style scoped>
.platform-page { position: relative; width: 100vw; height: 100vh; overflow: hidden; color: #ecfaff; background: #06111d; }
.map-tools-toggle.active { background: #08715f !important; color: #fff !important; border-color: #08715f !important; }
.system-bar { position: absolute; z-index: 30; left: 0; right: 0; bottom: 0; height: 32px; padding: 0 24px; display: flex; align-items: center; gap: 28px; border-top: 1px solid rgba(101,218,242,.16); color: rgba(212,240,247,.55); background: rgba(3,13,22,.96); font: 9px/1 monospace; letter-spacing: .1em; }
.system-bar .coordinates { margin-left: auto; }.online { display: inline-block; width: 6px; height: 6px; margin-right: 7px; border-radius: 50%; background: #5df0ac; box-shadow: 0 0 8px #5df0ac; }
@media (max-width: 900px) { .system-bar span:nth-child(2),.system-bar span:nth-child(3) { display: none; } }
@media (max-width: 600px) { .system-bar { padding-inline: 14px; } }
</style>
