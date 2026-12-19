<script setup>
import { computed, defineAsyncComponent, ref } from 'vue';
import AppIcon from '@/components/AppIcon.vue';
import BannerBar from '@/components/BannerBar.vue';
import SceneViewer3D from '@/components/SceneViewer3D.vue';
import TopButtons from '@/components/TopButtons.vue';
import TripPlanner from '@/components/TripPlanner.vue';
import TravelStudio from '@/components/TravelStudio.vue';
import ViewControl from '@/components/ViewControl.vue';
import { loadPerformanceMode, savePerformanceMode } from '@/utils/renderPreferences';
import { executeCityQuery } from '@/utils/cityDataService';
import '@/assets/platform.css';
import '@/assets/trip.css';

const EnvironmentPanel = defineAsyncComponent(() => import('@/components/EnvironmentPanel.vue'));
const TrafficRestriction = defineAsyncComponent(() => import('@/components/TrafficRestriction.vue'));
const QwenAssistant = defineAsyncComponent(() => import('@/components/QwenAssistant.vue'));

const mapViewerRef = ref(null);
const tripPlannerRef = ref(null);
const assistantRef = ref(null);
const itineraryRef = ref(null);
const canvasMode = ref('none'); // 'none' | 'trip' | 'itinerary' | 'tools'
const itineraryDay = ref(null);
const itineraryMapActive = ref(false);

const currentMapStyle = ref('standard');
const enable3D = ref(true);
const currentCity = ref('武汉市');
const cityMode = ref(false);
const panelsVisible = ref(true);
const performanceMode = ref(loadPerformanceMode());
const coordinates = ref([114.3, 30.55]);
const mapToolsOpen = computed(() => canvasMode.value === 'tools');
const itineraryOpen = computed(() => canvasMode.value === 'itinerary');
const tripOpen = computed(() => canvasMode.value === 'trip');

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

const viewLabel = computed(() => cityMode.value ? `${currentCity.value} · 城市视图` : '全球态势 · 地球视图');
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
  const inCity = Boolean(city);
  cityMode.value = inCity;
  if (city) currentCity.value = city;
  else {
    itineraryMapActive.value = false;
    canvasMode.value = 'none';
  }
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
    itinerary: itineraryRef.value?.getContext()
  };
}

async function handleAgentAction(action) {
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

function activateRouteMap() {
  itineraryMapActive.value = false;
  if (canvasMode.value === 'itinerary') canvasMode.value = 'none';
}

function toggleCanvas(mode) {
  if (canvasMode.value === mode) {
    canvasMode.value = 'none';
    return;
  }
  if (mode === 'itinerary') return openItinerary();
  if (mode === 'trip') return openTripCanvas();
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

    <BannerBar :view-label="viewLabel" @home="locateWuhan" />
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
      <button type="button" class="map-tools-toggle" :class="{ active: tripOpen }" :aria-expanded="tripOpen" @click="toggleCanvas('trip')">
        <AppIcon name="route" :size="15" />单次出行
      </button>
      <button type="button" class="map-tools-toggle" :class="{ active: itineraryOpen }" :aria-expanded="itineraryOpen" @click="toggleCanvas('itinerary')">
        <AppIcon name="spark" :size="15" />多日行程
      </button>
      <button type="button" class="map-tools-toggle" :class="{ active: mapToolsOpen }" :aria-expanded="mapToolsOpen" @click="toggleCanvas('tools')">
        <AppIcon name="layers" :size="15" />地图工具
      </button>
    </div>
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

    <div v-if="!cityMode && mapToolsOpen" class="panel-switch">
      <button @click="panelsVisible = !panelsVisible">
        <span class="switch-dot"></span>{{ panelsVisible ? '隐藏数据面板' : '显示数据面板' }}
      </button>
    </div>

    <aside v-if="!cityMode && panelsVisible && mapToolsOpen" class="right-panels globe-data-panels">
      <EnvironmentPanel :city="currentCity" class="data-panel" />
      <TrafficRestriction class="data-panel" />
    </aside>

    <div class="system-bar">
      <span><i class="online"></i> 城市服务已连接</span>
      <span>{{ currentStyleName }} · {{ performanceMode ? '流畅模式' : '精细模式' }}</span>
      <span class="coordinates">{{ coordinates[0].toFixed(4) }}° E&nbsp; {{ coordinates[1].toFixed(4) }}° N</span>
      <span>WUHAN · 城市智能体</span>
    </div>
  </main>
</template>

<style scoped>
.platform-page { position: relative; width: 100vw; height: 100vh; overflow: hidden; color: #ecfaff; background: #06111d; }
.map-tools-toggle.active { background: #08715f !important; color: #fff !important; border-color: #08715f !important; }
.right-panels { position: absolute; z-index: 20; top: 78px; right: 20px; width: min(340px,calc(100vw - 40px)); max-height: calc(100vh - 132px); display: flex; flex-direction: column; gap: 10px; overflow-y: auto; scrollbar-width: none; transition: opacity .25s ease; }.right-panels::-webkit-scrollbar { display: none; }
.data-panel { min-height: 0; width: 100%; }
.panel-switch { position: absolute; z-index: 40; right: 24px; top: 52px; }
.panel-switch button { border: 0; color: rgba(226,245,250,.66); background: transparent; font-size: 11px; letter-spacing: .08em; cursor: pointer; }
.switch-dot { display: inline-block; width: 6px; height: 6px; margin-right: 7px; border-radius: 50%; background: #62e7ff; box-shadow: 0 0 9px #62e7ff; }
.system-bar { position: absolute; z-index: 30; left: 0; right: 0; bottom: 0; height: 32px; padding: 0 24px; display: flex; align-items: center; gap: 28px; border-top: 1px solid rgba(101,218,242,.16); color: rgba(212,240,247,.45); background: rgba(3,13,22,.96); font: 8px/1 monospace; letter-spacing: .12em; }
.system-bar .coordinates { margin-left: auto; }.online { display: inline-block; width: 6px; height: 6px; margin-right: 7px; border-radius: 50%; background: #5df0ac; box-shadow: 0 0 8px #5df0ac; }
@media (max-width: 900px) { .right-panels { display: none; }.panel-switch { display: none; }.system-bar span:nth-child(2),.system-bar span:nth-child(3),.system-bar span:nth-child(4) { display: none; }.system-bar span:last-child { margin-left: auto; } }
@media (max-width: 600px) { .system-bar { padding-inline: 14px; } }
</style>
