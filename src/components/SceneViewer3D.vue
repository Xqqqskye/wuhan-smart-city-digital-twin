<template>
  <div class="map-wrapper" :data-city-view="isInCityView">
    <div id="map" class="map-container"></div>
    <SearchBox v-if="showTools" :isInCityView="isInCityView" :currentCity="selectedCity" @search-location="handleSearch"/>
    <div class="controls" v-if="isInCityView" v-show="showTools">
      <div class="controls-title"><strong>路线与绘图</strong><button class="tools-collapse" :aria-label="toolsCollapsed ? '展开工具面板' : '折叠工具面板'" :aria-expanded="!toolsCollapsed" @click="toolsCollapsed = !toolsCollapsed"><AppIcon :name="toolsCollapsed ? 'plus' : 'minus'" :size="18" /></button></div>
      <div v-show="!toolsCollapsed" class="tools-content">
      <div class="tool-tabs" role="tablist" aria-label="地图工具类型">
        <button role="tab" :aria-selected="toolTab === 'route'" :class="{ active: toolTab === 'route' }" @click="toolTab = 'route'"><AppIcon name="route" :size="16" />路径导航</button>
        <button role="tab" :aria-selected="toolTab === 'draw'" :class="{ active: toolTab === 'draw' }" @click="openDrawingTools"><AppIcon name="draw" :size="16" />智能绘图</button>
      </div>
      <div v-show="toolTab === 'route'">
        <TrafficCondition ref="trafficConditionRef" :map="map" />
        <MobilityPoiLayer ref="mobilityPoiRef" :map="map" :active="isInCityView" />
        <RouteNavigator ref="routeNavigatorRef" :map="map" :active="showTools && toolTab === 'route'"
          :show-on-map="!itineraryMapActive" @trip-replaced="emit('trip-replaced')" @route-shown="emit('route-shown')" />
      </div>
      <MapDrawingTools v-if="drawingToolsMounted" v-show="toolTab === 'draw'" :map="map" :active="showTools && toolTab === 'draw'" />
      </div>
    </div>
    
    <!-- 探索武汉按钮 (仅在地球视图中显示) -->
    <div class="start-button" v-if="!isInCityView">
      <button @click="flyToWuhan" class="control-item"><span>WUHAN · CITY INTELLIGENCE</span><b>开始探索城市 <AppIcon name="arrow" :size="18" /></b></button>
    </div>
    
    <!-- 返回地球按钮 (仅在城市视图中显示) -->
    <div class="back-button" v-if="isInCityView && showTools">
      <button @click="backToGlobe" class="control-item"><AppIcon name="globe" :size="16" />返回地球视角</button>
    </div>
    <Marker v-if="map" ref="markerRef" :map="map" />
  </div>
</template>

<script setup>
import SearchBox from './SearchBox.vue';
import AppIcon from './AppIcon.vue';
import { defineAsyncComponent, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import mapboxgl from 'mapbox-gl';
import { mapboxToken } from '../utils/token';
import 'mapbox-gl/dist/mapbox-gl.css';
import Marker from './Marker.vue'; // 路径根据实际情况调整
import RouteNavigator from './RouteNavigator.vue';
import { gcj02ToWgs84, searchPOI } from '@/utils/amapAPI';
import { workspaceMapPadding, WUHAN_BOUNDS, WUHAN_CENTER } from '@/utils/mapView';
import { shouldRender3D } from '@/utils/renderPreferences';
import { itineraryGeoJSON, setItineraryLayers } from '@/utils/travelMap';


const props = defineProps({
  mapStyle: {
    type: String,
    default: 'standard'
  },
  enable3D: {
    type: Boolean,
    default: true
  },
  performanceMode: { type: Boolean, default: true },
  showTools: { type: Boolean, default: true },
  itineraryDay: { type: Object, default: null },
  itineraryMapActive: { type: Boolean, default: false },
  startInCity: { type: Boolean, default: false }
});

const emit = defineEmits(['city-changed', 'three-d-ready', 'camera-changed', 'request-detail', 'trip-replaced', 'route-shown']);

// WebGL 实例内部有大量可变对象，不应被 Vue 递归代理。
const map = shallowRef(null);
const selectedCity = ref(''); // 当前选择的城市
const currentStyle = ref(props.mapStyle); // 当前地图样式
const isInCityView = ref(false); // 是否在城市视图中
const markers = [];
const markerRef = ref(null); // 新增
const routeNavigatorRef = ref(null);
const mobilityPoiRef = ref(null);
const trafficConditionRef = ref(null);
const threeDReady = ref(false);
const toolTab = ref('route');
const drawingToolsMounted = ref(false);
const toolsCollapsed = ref(false);
let styleRequestId = 0;
let globeEndHandler = null;
let last3DEnabled = null;
let overviewActive = false;
let viewportObserver;
let itineraryData;
let itineraryKey = '';
function syncItinerary() {
  const day = isInCityView.value ? props.itineraryDay : null;
  itineraryData = itineraryGeoJSON(day);
  setItineraryLayers(map.value, itineraryData);
  const key = day ? [day.date, day.departure?.id || '', ...day.stops.map(stop => stop.id)].join('|') : '';
  const zoomToDay = key !== itineraryKey && day?.stops.length;
  itineraryKey = key;
  if (zoomToDay && map.value) {
    const bounds = new mapboxgl.LngLatBounds();
    for (const feature of itineraryData.features) {
      if (feature.geometry.type === 'Point') bounds.extend(feature.geometry.coordinates);
      else feature.geometry.coordinates.forEach(point => bounds.extend(point));
    }
    map.value.fitBounds(bounds, { maxZoom: 15, pitch: 0, bearing: 0, duration: 600 });
  }
}
watch([() => props.itineraryDay, isInCityView], syncItinerary);
watch(isInCityView, (inCity) => {
  if (inCity) toolsCollapsed.value = false;
});
const MapDrawingTools = defineAsyncComponent(() => import('@/components/MapDrawingTools.vue'));
const MobilityPoiLayer = defineAsyncComponent(() => import('@/components/MobilityPoiLayer.vue'));
import TrafficCondition from '@/components/TrafficCondition.vue';

const openDrawingTools = () => {
  drawingToolsMounted.value = true;
  toolTab.value = 'draw';
};

async function compareTrip(request, signal) {
  if (!map.value) throw new Error('地图正在加载，请稍后重试');
  if (!isInCityView.value) flyToWuhan();
  await nextTick();
  signal?.throwIfAborted();
  if (!routeNavigatorRef.value) throw new Error('导航工具尚未就绪');
  routeNavigatorRef.value.clearRoute({ notifyTrip: false });
  return routeNavigatorRef.value.compareTrip(request, signal);
}

async function showTripRoute(trip, route, signal) {
  if (!map.value) throw new Error('地图正在加载，请稍后重试');
  if (!isInCityView.value) flyToWuhan();
  await nextTick();
  if (!routeNavigatorRef.value) throw new Error('导航工具尚未就绪');
  await routeNavigatorRef.value.showTripRoute(trip, route, signal);
}

function updateViewport() {
  if (!map.value) return;
  const container = map.value.getContainer();
  const padding = workspaceMapPadding(container.clientWidth, container.clientHeight);
  const eventData = { workspaceLayout: true };
  if (map.value.getCanvas().clientWidth !== container.clientWidth || map.value.getCanvas().clientHeight !== container.clientHeight) {
    map.value.resize(eventData);
  }
  const previous = map.value.getPadding();
  if (Object.keys(padding).some(edge => padding[edge] !== previous[edge])) {
    map.value.jumpTo({ padding }, eventData);
  }
  if (overviewActive) fitWuhan(true);
}

// 监听地图样式变化
watch(
  () => props.mapStyle,
  (newStyle) => {
    if (map.value) {
      const requestId = ++styleRequestId;
      threeDRetryTimers.splice(0).forEach(timer => window.clearTimeout(timer));
      last3DEnabled = null;
      currentStyle.value = newStyle;
      threeDReady.value = false;
      map.value.setStyle(resolveStyleUrl(newStyle), {
        config: ['standard', 'standard-satellite'].includes(newStyle)
          ? { basemap: { show3dObjects: false, lightPreset: 'day' } } : undefined
      });

      // 部分 Mapbox 样式使用差量重建，不一定及时触发 style.load。
      // 轮询样式就绪状态，确保每次切换底图后都重新挂载 3D 图层。
      let attempts = 0;
      const refresh3D = () => {
        if (!map.value || requestId !== styleRequestId) return;
        if (map.value.isStyleLoaded?.()) {
          configure3D();
          return;
        }
        if (attempts++ < 12) {
          threeDRetryTimers.push(window.setTimeout(refresh3D, 400));
        }
      };
      threeDRetryTimers.push(window.setTimeout(refresh3D, 250));
    }
  }
);

watch(
  () => props.enable3D,
  (enabled) => {
    if (!map.value) return;
    if (!enabled) map.value.easeTo({ pitch: 0, duration: 400 });
    configure3D();
  }
);

watch(() => props.performanceMode, smooth => {
  if (!map.value) return;
  if (smooth) map.value.easeTo({ pitch: 0, duration: 250 });
  configure3D();
});

const resolveStyleUrl = (styleId) => styleId.startsWith('mapbox://')
  ? styleId
  : `mapbox://styles/mapbox/${styleId}`;

const isStandardStyle = () => ['standard', 'standard-satellite'].includes(currentStyle.value);

const configure3D = () => {
  if (!map.value?.isStyleLoaded?.()) return;
  // 全市总览不加载街区级建筑；放大后按用户的 3D 开关恢复。
  const enabled = shouldRender3D({
    enabled: props.enable3D, performanceMode: props.performanceMode,
    cityMode: isInCityView.value, zoom: map.value.getZoom(), pitch: map.value.getPitch()
  });
  if (last3DEnabled === enabled) return;

  try {
    if (isStandardStyle()) {
      if (last3DEnabled !== enabled) {
        map.value.setConfigProperty('basemap', 'show3dObjects', enabled);
        map.value.setConfigProperty('basemap', 'lightPreset', 'day');
        last3DEnabled = enabled;
      }
      if (threeDReady.value !== enabled) { threeDReady.value = enabled; emit('three-d-ready', enabled); }
      return;
    }

    if (!map.value.isStyleLoaded?.()) return;

    if (map.value.getLayer('3d-buildings')) {
      if (last3DEnabled !== enabled) {
        map.value.setLayoutProperty('3d-buildings', 'visibility', enabled ? 'visible' : 'none');
        last3DEnabled = enabled;
      }
      threeDReady.value = enabled;
      emit('three-d-ready', enabled);
      return;
    }

    if (!map.value.getSource('composite')) {
      threeDReady.value = false;
      emit('three-d-ready', false);
      return;
    }
    if (!enabled) return;

    const labelLayerId = map.value.getStyle().layers?.find(
      layer => layer.type === 'symbol' && layer.layout?.['text-field']
    )?.id;
    map.value.addLayer({
      id: '3d-buildings',
      source: 'composite',
      'source-layer': 'building',
      filter: ['==', 'extrude', 'true'],
      type: 'fill-extrusion',
      minzoom: 14,
      paint: {
        'fill-extrusion-color': [
          'interpolate', ['linear'], ['get', 'height'],
          0, '#6b8994', 80, '#78cfe1', 220, '#d4f7ff'
        ],
        'fill-extrusion-height': ['interpolate', ['linear'], ['zoom'], 14, 0, 14.35, ['get', 'height']],
        'fill-extrusion-base': ['interpolate', ['linear'], ['zoom'], 14, 0, 14.35, ['get', 'min_height']],
        'fill-extrusion-opacity': 0.82
      }
    }, labelLayerId);
    last3DEnabled = enabled;
    threeDReady.value = true;
    emit('three-d-ready', true);
  } catch (error) {
    threeDReady.value = false;
    emit('three-d-ready', false);
    console.warn('3D 建筑图层配置失败:', error?.message || error);
  }
};


// 改变地图样式
const threeDRetryTimers = [];

// 取消尚未结束的视图切换，避免旧 moveend 回调把城市模式改回地球。
const stopCameraTransition = () => {
  if (globeEndHandler) map.value?.off('moveend', globeEndHandler);
  globeEndHandler = null;
  map.value?.stop();
};

const handleVisibilityChange = () => {
  if (document.hidden) map.value?.stop();
};

function fitWuhan(immediate) {
  const camera = map.value.cameraForBounds(WUHAN_BOUNDS, { bearing: 0, pitch: 0, maxZoom: 10 });
  if (!camera) return;
  const eventData = { workspaceLayout: true };
  if (immediate) map.value.jumpTo(camera, eventData);
  else map.value.easeTo({ ...camera, duration: 900 }, eventData);
}

const flyToWuhan = (immediate = false) => {
  if (!map.value) return;
  selectedCity.value = '武汉市';
  isInCityView.value = true;
  stopCameraTransition();
  map.value.setProjection?.('mercator');
  overviewActive = true;
  emit('city-changed', selectedCity.value);
  fitWuhan(immediate === true);
};

// 返回地球视角
const backToGlobe = () => {
  overviewActive = false;
  // 停止之前的移动
  stopCameraTransition();
  
  // 确保map已初始化
  if (!map.value) return;
  map.value.stop();
  map.value.setProjection?.('globe');
  
  // 飞回地球视角
  globeEndHandler = () => {
    if (!map.value) return;
    isInCityView.value = false;
    selectedCity.value = '';
    emit('city-changed', '');
    globeEndHandler = null;
    configure3D();
  };
  map.value.once('moveend', globeEndHandler);
  map.value.flyTo({
    center: [110, 30],
    zoom: 2,
    pitch: 0,
    bearing: 0,
    duration: 1200,
    essential: true
  });
};

const flyTo = (viewConfig) => {
  if (!map.value) return;
  if (viewConfig.preset === 'overview') return flyToWuhan();
  if (viewConfig.pitch > 20) emit('request-detail');
  stopCameraTransition();
  map.value.flyTo({
    center: viewConfig.center,
    zoom: viewConfig.zoom ?? 11,
    pitch: viewConfig.pitch ?? 60,
    bearing: viewConfig.bearing ?? 0,
    duration: 750
  });
};

const agentViewPresets = {
  overview: { preset: 'overview' },
  top: { center: [114.29703, 30.547081], zoom: 13.1, pitch: 0, bearing: 0 },
  skyline: { center: [114.23967, 30.59665], zoom: 15.3, pitch: 72, bearing: -28 }
};

const ensureCityMode = () => {
  if (isInCityView.value) return;
  selectedCity.value = '武汉市';
  isInCityView.value = true;
  stopCameraTransition();
  map.value?.stop();
  map.value?.setProjection?.('mercator');
  emit('city-changed', selectedCity.value);
};

async function focusPlace(query) {
  const keyword = String(query || '').trim();
  if (!keyword) throw new Error('请提供需要定位的地点');
  const results = await searchPOI(keyword, '武汉市');
  const place = results[0];
  if (!place?.location) throw new Error(`未找到“${keyword}”，请尝试更具体的地点名称`);
  ensureCityMode();
  handleSearch(place);
  return { message: `已定位到${place.title}`, data: { place: place.title, address: place.address, location: place.location } };
}

async function searchPlacesForAgent(query, near = '') {
  const queryText = String(query || '').trim();
  const nearText = String(near || '').trim();
  if (!queryText) throw new Error('请提供地点搜索关键词');
  const keyword = [queryText, nearText].filter(Boolean).join(' ');
  const searchVariants = nearText
    ? [`${nearText}附近的${queryText}`, keyword, queryText]
    : [queryText];
  let results = [];
  for (const variant of searchVariants) {
    results = await searchPOI(variant, '武汉市');
    if (results.length) break;
  }
  if (!results.length) throw new Error(`未找到“${keyword}”相关地点`);
  return {
    message: `已找到 ${results.length} 个相关地点`,
    data: {
      query: keyword,
      results: results.slice(0, 5).map(place => ({ title: place.title, address: place.address, location: place.location }))
    }
  };
}

async function setTrafficLayers({ districts, realtime } = {}) {
  ensureCityMode();
  await nextTick();
  const ctrl = trafficConditionRef.value;
  if (!ctrl) return { message: '路况图层组件尚未就绪' };
  const notes = [];
  if (typeof districts === 'boolean') {
    await ctrl.setDistrictsVisible(districts);
    notes.push(`${districts ? '已显示' : '已隐藏'}武汉各区拥堵指数图层`);
  }
  if (typeof realtime === 'boolean') {
    ctrl.setTrafficVisible(realtime);
    notes.push(`${realtime ? '已开启' : '已关闭'}实时交通路况图层`);
  }
  return { message: notes.join('，') || '交通图层状态未变化', data: ctrl.getState() };
}

function clearSpatialOverlayLayers() {
  const m = map.value;
  if (!m) return;
  ['agent-spatial-corridor-line', 'agent-spatial-isochrone-fill', 'agent-spatial-isochrone-line'].forEach(id => {
    if (m.getLayer(id)) m.removeLayer(id);
  });
  ['agent-spatial-corridor', 'agent-spatial-isochrone'].forEach(id => {
    if (m.getSource(id)) m.removeSource(id);
  });
}

async function highlightPlacesOnMap(args = {}) {
  const rawPlaces = Array.isArray(args.places) ? args.places : [];
  const places = rawPlaces
    .map(p => ({
      name: String(p?.name || '').trim(),
      lng: Number(p?.lng),
      lat: Number(p?.lat),
      category: p?.category || 'other',
      summary: String(p?.summary || '').trim()
    }))
    .filter(p => p.name && Number.isFinite(p.lng) && Number.isFinite(p.lat))
    .slice(0, 8);
  if (!places.length || !map.value) throw new Error('没有可标点的有效空间坐标');
  ensureCityMode();
  markers.splice(0).forEach(marker => marker.remove());
  markerRef.value?.clearAllMarkers?.();
  clearSpatialOverlayLayers();

  const catColors = { attraction: '#168ca9', food: '#d97706', hotel: '#6366f1', other: '#0f766e' };
  const bounds = new mapboxgl.LngLatBounds();

  // Optional real road corridor polyline overlay (GCJ-02 -> WGS-84)
  if (Array.isArray(args.corridorCoords) && args.corridorCoords.length >= 2) {
    const wgsLine = args.corridorCoords
      .filter(pt => Array.isArray(pt) && pt.length >= 2)
      .map(([lng, lat]) => gcj02ToWgs84(Number(lng), Number(lat)));
    if (wgsLine.length >= 2) {
      map.value.addSource('agent-spatial-corridor', {
        type: 'geojson',
        data: { type: 'Feature', geometry: { type: 'LineString', coordinates: wgsLine } }
      });
      map.value.addLayer({
        id: 'agent-spatial-corridor-line',
        type: 'line',
        source: 'agent-spatial-corridor',
        paint: { 'line-color': '#0f766e', 'line-width': 4.5, 'line-opacity': 0.85, 'line-dasharray': [2, 1] }
      });
      wgsLine.forEach(pt => bounds.extend(pt));
    }
  }

  // Optional real-road isochrone reachability polygon overlay (GCJ-02 -> WGS-84)
  if (Array.isArray(args.isochronePolygon) && args.isochronePolygon.length >= 4) {
    const wgsRing = args.isochronePolygon
      .filter(pt => Array.isArray(pt) && pt.length >= 2)
      .map(([lng, lat]) => gcj02ToWgs84(Number(lng), Number(lat)));
    if (wgsRing.length >= 4) {
      map.value.addSource('agent-spatial-isochrone', {
        type: 'geojson',
        data: { type: 'Feature', geometry: { type: 'Polygon', coordinates: [wgsRing] } }
      });
      map.value.addLayer({
        id: 'agent-spatial-isochrone-fill',
        type: 'fill',
        source: 'agent-spatial-isochrone',
        paint: { 'fill-color': '#14b8a6', 'fill-opacity': 0.16 }
      });
      map.value.addLayer({
        id: 'agent-spatial-isochrone-line',
        type: 'line',
        source: 'agent-spatial-isochrone',
        paint: { 'line-color': '#0f766e', 'line-width': 2.2, 'line-dasharray': [3, 2] }
      });
      wgsRing.forEach(pt => bounds.extend(pt));
    }
  }

  places.forEach((place, idx) => {
    const [wgsLng, wgsLat] = gcj02ToWgs84(place.lng, place.lat);
    const el = document.createElement('div');
    el.style.cssText = `width:26px;height:26px;border-radius:50%;background:${catColors[place.category] || '#168ca9'};color:#fff;font:700 12px/26px Arial,sans-serif;text-align:center;border:2px solid #fff;box-shadow:0 4px 12px rgba(15,40,60,.35);cursor:pointer;`;
    el.textContent = String(idx + 1);
    const popupHtml = `<div style="font-size:12px;line-height:1.5;max-width:220px"><strong>${idx + 1}. ${place.name}</strong>${place.summary ? `<div style="color:#4b6872;margin-top:3px">${place.summary}</div>` : ''}</div>`;
    const popup = new mapboxgl.Popup({ offset: 18, closeButton: false }).setHTML(popupHtml);
    const marker = new mapboxgl.Marker({ element: el }).setLngLat([wgsLng, wgsLat]).setPopup(popup).addTo(map.value);
    markers.push(marker);
    bounds.extend([wgsLng, wgsLat]);
  });

  if (places.length === 1 && !args.corridorCoords?.length && !args.isochronePolygon?.length) {
    const [wgsLng, wgsLat] = gcj02ToWgs84(places[0].lng, places[0].lat);
    map.value.flyTo({ center: [wgsLng, wgsLat], zoom: 15.2, duration: 800 });
  } else {
    map.value.fitBounds(bounds, { padding: { top: 90, bottom: 90, left: 100, right: 390 }, maxZoom: 14.8, duration: 900 });
  }
  const title = String(args.title || '空间检索点位').trim();
  const extra = args.corridorCoords?.length ? ' + 路线走廊图层' : (args.isochronePolygon?.length ? ' + 等时圈可达多边形' : '');
  return {
    message: `已在地图高亮标出 ${places.length} 个点位（${title}${extra}）`,
    data: { title, count: places.length, places: places.map(p => p.name) }
  };
}

async function executeAgentAction(action) {
  const args = action?.args || {};
  switch (action?.type) {
    case 'enter_city':
      flyToWuhan();
      return { message: '已进入武汉城市视图' };
    case 'show_globe':
      backToGlobe();
      return { message: '已返回地球视图' };
    case 'fly_to':
      return focusPlace(args.query);
    case 'highlight_places':
      return highlightPlacesOnMap(args);
    case 'search_place':
      return searchPlacesForAgent(args.query, args.near);
    case 'set_view': {
      const preset = agentViewPresets[args.preset];
      if (!preset) throw new Error('不支持该视角预设');
      ensureCityMode();
      flyTo(preset);
      const names = { overview: '武汉总览', top: '垂直俯视', skyline: '城市天际线' };
      return { message: `已切换到${names[args.preset]}视角` };
    }
    case 'show_facilities': {
      ensureCityMode();
      toolTab.value = 'route';
      toolsCollapsed.value = false;
      await nextTick();
      return mobilityPoiRef.value?.setFacilities?.(args.kinds) || { message: '设施图层尚未就绪' };
    }
    case 'toggle_traffic_layer': {
      const enabled = args.enabled !== false;
      const layer = args.layer || 'districts';
      return setTrafficLayers({
        ...(layer === 'districts' || layer === 'both' ? { districts: enabled } : {}),
        ...(layer === 'realtime' || layer === 'both' ? { realtime: enabled } : {})
      });
    }
    case 'navigate':
      ensureCityMode();
      toolTab.value = 'route';
      toolsCollapsed.value = false;
      await nextTick();
      if (/^(当前位置|地图中心|这里)$/.test(String(args.origin || '').trim())) {
        const center = map.value?.getCenter?.();
        args.origin = center ? [center.lng, center.lat] : args.origin;
      }
      return routeNavigatorRef.value?.planRoute?.(args) || Promise.reject(new Error('导航工具尚未就绪'));
    case 'open_tool':
      ensureCityMode();
      toolsCollapsed.value = false;
      if (args.tool === 'draw') openDrawingTools();
      else toolTab.value = 'route';
      return { message: `已打开${args.tool === 'draw' ? '智能绘图' : '路径导航'}工具` };
    case 'clear_route':
      toolTab.value = 'route';
      clearSpatialOverlayLayers();
      routeNavigatorRef.value?.clearRoute?.({ notifyTrip: false });
      emit('trip-replaced');
      return { message: '已清除当前路线' };
    default:
      throw new Error('暂不支持该地图操作');
  }
}

function getAgentContext() {
  const center = map.value?.getCenter?.();
  return {
    map: {
      center: center ? [Number(center.lng.toFixed(6)), Number(center.lat.toFixed(6))] : [],
      zoom: map.value ? Number(map.value.getZoom().toFixed(2)) : null,
      pitch: map.value ? Number(map.value.getPitch().toFixed(1)) : null,
      bearing: map.value ? Number(map.value.getBearing().toFixed(1)) : null,
      activeTool: toolTab.value
    },
    route: routeNavigatorRef.value?.getAgentContext?.() || {},
    facilities: mobilityPoiRef.value?.getAgentContext?.() || {}
  };
}

// 处理搜索结果
const handleSearch = (location) => {
  if (location?.location && map.value) {
    // 获取经纬度
    const [lng, lat] = Array.isArray(location.location) 
      ? location.location 
      : location.location.split(',').map(Number);
    if (!Number.isFinite(lng) || !Number.isFinite(lat)) return;
    
    ensureCityMode();
    markers.splice(0).forEach(marker => marker.remove());
    // 飞行到目标位置
    map.value.flyTo({
      center: [lng, lat],
      zoom: 16.2,
      pitch: props.enable3D && !props.performanceMode ? 50 : 0,
      bearing: 0,
      duration: 800
    });
    
    // 可选：添加一个标记
    if (markerRef.value) {
      markerRef.value.clearAllMarkers();
      
      const content = document.createElement('div');
      const title = document.createElement('h3');
      title.textContent = location.title || '地点';
      const address = document.createElement('p');
      address.textContent = location.address || '暂无地址';
      content.append(title, address);
      // 查询结果作为纯文本展示，避免外部 POI 内容被当作 HTML 执行。
      const marker = new mapboxgl.Marker({ color: '#16a8c3', className: 'search-place-marker' })
        .setLngLat([lng, lat])
        .setPopup(new mapboxgl.Popup({ offset: 25 })
          .setDOMContent(content))
        .addTo(map.value);
      
      markers.push(marker);
    }
  }
};

onMounted(() => {
  try {
    mapboxgl.accessToken = mapboxToken;
    map.value = new mapboxgl.Map({
      container: 'map',
      style: resolveStyleUrl(props.mapStyle),
      config: isStandardStyle() ? { basemap: { show3dObjects: false, lightPreset: 'day' } } : undefined,
      center: props.startInCity ? WUHAN_CENTER : [110, 30],
      zoom: props.startInCity ? 8 : 2,
      pitch: 0,
      bearing: 0,
      projection: props.startInCity ? 'mercator' : 'globe',
      renderWorldCopies: false,
      maxTileCacheSize: 256,
      performanceMetricsCollection: false,
      contextCreateOptions: { powerPreference: 'high-performance' },
      language: 'zh-Hans',
      collectResourceTiming: false,
      attributionControl: false,
      antialias: false,
      fadeDuration: 0,
      maxPitch: 75,
      trackResize: false
    });
    window.mapInstance = map.value;

    map.value.addControl(new mapboxgl.ScaleControl({
      maxWidth: 100,
      unit: 'metric'
    }));

    map.value.on('style.load', () => {
      last3DEnabled = null;
      if (!isStandardStyle()) {
        map.value.setFog({
          color: '#9acaf7',
          'high-color': '#1d4f91',
          'space-color': '#06101b',
          'star-intensity': 0.65,
          'horizon-blend': 0.16
        });
      }
      window.mapInstance = map.value;
      configure3D();
    });

    map.value.on('movestart', event => {
      if (!event.workspaceLayout) overviewActive = false;
    });
    map.value.on('moveend', () => {
      configure3D();
      const center = map.value.getCenter();
      emit('camera-changed', [center.lng, center.lat]);
    });
    // Camera movement can end while tiles are still loading. Recheck at idle;
    // configure3D exits immediately when the effective state has not changed.
    map.value.on('idle', configure3D);
    map.value.on('idle', () => {
      if (itineraryData?.features.length && !map.value.getSource('itinerary-day')) {
        setItineraryLayers(map.value, itineraryData);
      }
    });
    map.value.on('click', () => { if (!isInCityView.value) flyToWuhan(); });

    document.addEventListener('visibilitychange', handleVisibilityChange);

    map.value.on('error', (e) => {
      console.error('地图加载错误:', e.error);
    });
    updateViewport();
    if (props.startInCity) flyToWuhan(true);
    viewportObserver = new ResizeObserver(updateViewport);
    viewportObserver.observe(map.value.getContainer());

  } catch (error) {
    console.error('地图初始化错误:', error);
  }
});

// 组件卸载时清理
onUnmounted(() => {
  viewportObserver?.disconnect();
  // 确保停止自转
  stopCameraTransition();
  
  // 清理所有标记
  markerRef.value?.clearAllMarkers();
  markers.splice(0).forEach(marker => marker.remove());
  threeDRetryTimers.forEach(timer => window.clearTimeout(timer));
  document.removeEventListener('visibilitychange', handleVisibilityChange);
  
  // 移除地图
  if (map.value) {
    if (window.mapInstance === map.value) delete window.mapInstance;
    map.value.remove();
    map.value = null;
  }
});

// 暴露方法给父组件
defineExpose({ 
  flyTo,
  backToGlobe,
  flyToWuhan,
  compareTrip,
  showTripRoute,
  setTrafficLayers,
  resize: updateViewport,
  executeAgentAction,
  getAgentContext
});
</script>

<style scoped>
.map-wrapper {
  position: relative;
  width: 100%;
  height: 100%;
}

.map-container {
  width: 100%;
  height: 100%;
  position: absolute;
  top: 0;
  left: 0;
}

/* 标记样式 */
:global(.marker) {
  background-size: cover;
  cursor: pointer;
  width: 32px;
  height: 32px;
  border-radius: 50%;
  box-shadow: 0 0 10px rgba(0, 0, 0, 0.3);
  transition: all 0.3s ease;
}

:global(.marker:hover) {
  transform: scale(1.1);
  box-shadow: 0 0 15px rgba(0, 0, 0, 0.4);
}

:global(.mapboxgl-popup) {
  max-width: 300px;
}

:global(.mapboxgl-popup-content) {
  padding: 15px;
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.1);
}

:global(.mapboxgl-popup-content h3) {
  margin: 0 0 10px 0;
  color: #1e3c72;
  font-size: 16px;
}

:global(.mapboxgl-popup-content p) {
  margin: 5px 0;
  color: #666;
  font-size: 14px;
}

.start-button {
  position: absolute;
  bottom: 11%;
  left: 50%;
  transform: translateX(-50%);
  z-index: 10;
}

.start-button button {
  min-width: 230px;
  padding: 13px 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  background: rgba(30, 202, 235, 0.9);
  color: white;
  border: none;
  border-radius: 3px;
  cursor: pointer;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
  transition: all 0.3s ease;
}

.start-button button:hover {
  background: rgba(93, 229, 255, 1);
  transform: translateY(-2px);
  box-shadow: 0 6px 16px rgba(0, 0, 0, 0.3);
}
.start-button button span { opacity: .62; font-size: 9px; letter-spacing: .18em; }
.start-button button b { font-size: 14px; }

.controls {
  position: absolute;
  top: 168px;
  left: 24px;
  z-index: 25;
  width: 252px;
  max-height: calc(100vh - 222px);
  overflow-y: auto;
  scrollbar-width: none;
  color: rgba(229,247,252,.78);
  background: rgba(4,20,32,.96);
  padding: 12px;
  border: 1px solid rgba(98,225,250,.2);
  border-radius: 4px;
  box-shadow: 0 14px 34px rgba(0,0,0,.28);
}
.controls::-webkit-scrollbar { display: none; }

.controls-title { display: flex; align-items: center; justify-content: space-between; padding: 4px 4px 10px; border-bottom: 1px solid rgba(255,255,255,.08); }
.controls-title span { color: #5ce5ff; font: 8px/1 monospace; letter-spacing: .16em; }.controls-title strong { font-size: 12px; font-weight: 500; }

.tool-tabs { display: grid; grid-template-columns: 1fr 1fr; gap: 5px; margin-top: 9px; padding: 3px; border: 1px solid rgba(98,225,250,.11); border-radius: 6px; background: rgba(2,15,24,.32); }
.tool-tabs button { height: 30px; margin: 0; padding: 0; border: 0; color: rgba(222,243,248,.48); background: transparent; font-size: 10px; }
.tool-tabs button.active { color: #e9fcff; background: rgba(65,201,228,.16); box-shadow: inset 0 0 0 1px rgba(97,226,250,.2); }

.controls select,
.controls button {
  margin: 5px;
  padding: 5px 10px;
  border: 1px solid rgba(98,225,250,.16);
  border-radius: 3px;
  color: rgba(229,247,252,.76);
  background: rgba(72,196,222,.07);
  cursor: pointer;
}

.controls button:hover {
  color: white;
  background: rgba(72,196,222,.16);
}

.city-selector {
  margin-top: 10px;
  display: flex;
  gap: 5px;
  align-items: center;
  padding-top: 5px;
  border-top: 1px solid #eee;
}

/* 搜索标记动画 */
:global(.search-marker-pulse) {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: rgba(255, 0, 0, 0.6);
  box-shadow: 0 0 0 rgba(255, 0, 0, 0.6);
  animation: pulse 1.5s infinite;
}

@keyframes pulse {
  0% {
    box-shadow: 0 0 0 0 rgba(255, 0, 0, 0.6);
  }
  70% {
    box-shadow: 0 0 0 15px rgba(255, 0, 0, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(255, 0, 0, 0);
  }
}

/* 路线信息样式 */
.route-info {
  position: absolute;
  bottom: 20px;
  left: 20px;
  background: white;
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.2);
  width: 250px;
  z-index: 100;
  overflow: hidden;
}

.route-info-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 15px;
  background: #3ec1d3;
  color: white;
}

.route-info-header h3 {
  margin: 0;
  font-size: 16px;
}

.route-info-header button {
  background: none;
  border: none;
  color: white;
  font-size: 20px;
  cursor: pointer;
  padding: 0;
}

.route-info-content {
  padding: 10px 15px;
}

.route-info-content p {
  margin: 5px 0;
  font-size: 14px;
}

.back-button {
  position: absolute;
  left: 24px;
  top: 126px;
  right: auto;
  z-index: 25;
}

.back-button button {
  padding: 10px 20px;
  font-size: 16px;
  background: rgba(4,20,32,.82);
  color: white;
  border: none;
  border: 1px solid rgba(98,225,250,.24);
  border-radius: 3px;
  cursor: pointer;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
  transition: all 0.3s ease;
}

.back-button button:hover {
  background: rgba(38,151,177,.82);
  transform: translateY(-1px);
  box-shadow: 0 6px 16px rgba(0, 0, 0, 0.3);
}

@keyframes status-pulse { 50% { opacity: .35; } }
</style>
