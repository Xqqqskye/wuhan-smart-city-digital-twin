<template>
  <div class="traffic-condition-wrapper">
    <button class="glow-button" @click="toggleTrafficModule">
      交通状况
      <span v-if="districtsVisible || trafficVisible" class="active-dot"></span>
    </button>
    <div class="trafficConditionModule" v-show="showDropdown" @click.stop>
      <button class="glow-button" :class="{ active: districtsVisible }" :disabled="loadingDistricts" @click="toggleDistricts">
        {{ loadingDistricts ? '加载行政区数据…' : (districtsVisible ? '隐藏行政区拥堵' : '显示行政区拥堵') }}
      </button>
      <button class="glow-button" :class="{ active: trafficVisible }" :disabled="loadingTraffic" @click="locateAndQueryTraffic">
        {{ loadingTraffic ? '拉取高德实时 TMC…' : (trafficVisible ? '隐藏实时主干道 TMC' : '显示实时主干道 TMC') }}
      </button>
      <p v-if="statusNote" class="traffic-note">{{ statusNote }}</p>
    </div>
  </div>
</template>

<script setup>
import { ref, watch, onBeforeUnmount } from 'vue';
import mapboxgl from 'mapbox-gl';
import { gcj02ToWgs84 } from '@/utils/amapAPI';
import { WUHAN_BOUNDS } from '@/utils/mapView';

const props = defineProps({ map: { type: Object, default: null } });

let districtData = null;
let districtRequest = null;
let liveCorridorsGeoJson = null;
let trafficPopup = null;

const showDropdown = ref(false);
const districtsVisible = ref(false);
const trafficVisible = ref(false);
const loadingDistricts = ref(false);
const loadingTraffic = ref(false);
const statusNote = ref('');

let map = null;
const DISTRICT_SRC = 'wuhan-districts';
const DISTRICT_FILL = 'wuhan-districts-fill';
const DISTRICT_LINE = 'wuhan-districts-line';
const DISTRICT_LABEL = 'wuhan-districts-label';

const LIVE_TMC_SRC = 'wuhan-live-tmc-corridors';
const LIVE_TMC_CASING = 'wuhan-live-tmc-casing';
const LIVE_TMC_LINE = 'wuhan-live-tmc-line';
const LIVE_TMC_LABEL = 'wuhan-live-tmc-label';

const toggleTrafficModule = () => {
  showDropdown.value = !showDropdown.value;
};

function supportsSlot(slotName) {
  try {
    return typeof map?.getSlots === 'function' && map.getSlots().includes(slotName);
  } catch {
    return false;
  }
}

function removeDistrictLayers() {
  if (!map) return;
  [DISTRICT_LABEL, DISTRICT_LINE, DISTRICT_FILL].forEach(id => {
    if (map.getLayer(id)) map.removeLayer(id);
  });
  if (map.getSource(DISTRICT_SRC)) map.removeSource(DISTRICT_SRC);
}

function removeLiveTrafficLayers() {
  if (!map) return;
  [LIVE_TMC_LABEL, LIVE_TMC_LINE, LIVE_TMC_CASING].forEach(id => {
    if (map.getLayer(id)) map.removeLayer(id);
  });
  if (map.getSource(LIVE_TMC_SRC)) map.removeSource(LIVE_TMC_SRC);
  trafficPopup?.remove();
  trafficPopup = null;
}

function syncDistricts(fitView = false) {
  if (!map || !districtData) return;
  if (!map.isStyleLoaded()) {
    map.once('idle', () => syncDistricts(fitView));
    return;
  }
  if (!districtsVisible.value) {
    removeDistrictLayers();
    if (!trafficVisible.value) statusNote.value = '';
    return;
  }
  if (!map.getSource(DISTRICT_SRC)) {
    map.addSource(DISTRICT_SRC, { type: 'geojson', data: districtData });
  }
  const midSlot = supportsSlot('middle') ? { slot: 'middle' } : {};
  const topSlot = supportsSlot('top') ? { slot: 'top' } : {};
  if (!map.getLayer(DISTRICT_FILL)) {
    map.addLayer({
      id: DISTRICT_FILL,
      type: 'fill',
      source: DISTRICT_SRC,
      ...midSlot,
      paint: {
        'fill-color': [
          'interpolate',
          ['linear'],
          ['coalesce', ['get', 'congestionIndex'], 1.4],
          1.2, '#22c55e',
          1.55, '#84cc16',
          1.8, '#f59e0b',
          2.05, '#ef4444',
          2.6, '#991b1b'
        ],
        'fill-opacity': 0.42
      }
    });
  }
  if (!map.getLayer(DISTRICT_LINE)) {
    map.addLayer({
      id: DISTRICT_LINE,
      type: 'line',
      source: DISTRICT_SRC,
      ...midSlot,
      paint: { 'line-color': '#0f5f58', 'line-width': 1.4, 'line-opacity': 0.75 }
    });
  }
  if (!map.getLayer(DISTRICT_LABEL)) {
    map.addLayer({
      id: DISTRICT_LABEL,
      type: 'symbol',
      source: DISTRICT_SRC,
      ...topSlot,
      layout: {
        'text-field': [
          'concat',
          ['coalesce', ['get', 'name'], ''],
          '\n指数 ', ['to-string', ['coalesce', ['get', 'congestionIndex'], '-']],
          ' · ', ['to-string', ['round', ['coalesce', ['get', 'meanSpeed'], 0]]], 'km/h'
        ],
        'text-size': 11,
        'text-anchor': 'center',
        'text-allow-overlap': false
      },
      paint: {
        'text-color': '#102a36',
        'text-halo-color': '#ffffff',
        'text-halo-width': 1.4
      }
    });
  }
  statusNote.value = `已加载武汉 ${districtData.features?.length || 13} 个行政区拥堵图层（样例）`;
  if (fitView) {
    map.fitBounds(WUHAN_BOUNDS, { padding: { top: 90, bottom: 60, left: 340, right: 380 }, maxZoom: 10.6, duration: 750 });
  }
}

async function ensureDistrictData() {
  if (districtData) return true;
  if (loadingDistricts.value) return false;
  loadingDistricts.value = true;
  try {
    districtRequest ||= import('../../mock/Wuhan_districts.json');
    districtData = (await districtRequest).default;
    return Boolean(districtData);
  } catch {
    districtRequest = null;
    statusNote.value = '行政区图层加载失败';
    return false;
  } finally {
    loadingDistricts.value = false;
  }
}

const toggleDistricts = async () => {
  if (!map || loadingDistricts.value) return;
  const ok = await ensureDistrictData();
  if (!ok) return;
  districtsVisible.value = !districtsVisible.value;
  syncDistricts(districtsVisible.value);
};

async function fetchLiveCorridorsGeoJson() {
  loadingTraffic.value = true;
  try {
    const resp = await fetch('/api/agent/city/pulse?refresh=true');
    if (!resp.ok) throw new Error('实时路况接口不可用');
    const pulse = await resp.json();
    const corridors = (pulse?.traffic?.corridors || []).filter(c => Array.isArray(c.polyline) && c.polyline.length >= 2);
    if (!corridors.length) throw new Error('未获取到实时主干道几何');

    const features = corridors.map(c => ({
      type: 'Feature',
      properties: {
        id: c.id,
        name: c.name,
        zone: c.zone,
        level: c.level || '离线参考',
        speed: c.liveSpeedKmh ?? '—',
        durationMins: c.liveDurationMins ?? '—',
        congestionIndex: c.congestionIndex ?? '—',
        realtime: c.source === 'amap_live_tmcs',
        label: c.source === 'amap_live_tmcs'
          ? `${c.name.split('（')[0]} · ${c.level} ${c.liveSpeedKmh}km/h`
          : `${c.name.split('（')[0]} · 通道示意`
      },
      geometry: {
        type: 'LineString',
        coordinates: c.polyline.map(([lng, lat]) => gcj02ToWgs84(Number(lng), Number(lat)))
      }
    }));
    liveCorridorsGeoJson = {
      type: 'FeatureCollection',
      features,
      meta: {
        realtime: Boolean(pulse?.realtime),
        avgSpeed: pulse?.traffic?.cityAvgSpeedKmh,
        avgIdx: pulse?.traffic?.cityAvgCongestionIndex,
        fetchedAt: pulse?.fetchedAt
      }
    };
    return true;
  } catch (err) {
    statusNote.value = `实时 TMC 加载失败：${err?.message || '请稍后重试'}`;
    return false;
  } finally {
    loadingTraffic.value = false;
  }
}

function bindLiveTrafficPopup() {
  if (!map || !map.getLayer(LIVE_TMC_LINE)) return;
  map.off('click', LIVE_TMC_LINE, handleCorridorClick);
  map.on('click', LIVE_TMC_LINE, handleCorridorClick);
}

function handleCorridorClick(event) {
  const feat = event.features?.[0];
  if (!feat || !map) return;
  const p = feat.properties || {};
  trafficPopup?.remove();
  trafficPopup = new mapboxgl.Popup({ closeButton: true, maxWidth: '240px' })
    .setLngLat(event.lngLat)
    .setHTML(
      `<div style="font-size:12px;line-height:1.55;color:#153545">`
      + `<strong>${p.name}</strong>`
      + `<div>实时状态：<b>${p.level}</b>（指数 ${p.congestionIndex}）</div>`
      + `<div>实测均速：${p.speed} km/h · 预计 ${p.durationMins} 分钟</div>`
      + `<div style="color:#6c8690;font-size:10px;margin-top:3px">来源：高德实时 TMC 探针</div>`
      + `</div>`
    )
    .addTo(map);
}

function syncTraffic(fitView = false) {
  if (!map) return;
  if (!map.isStyleLoaded()) {
    map.once('idle', () => syncTraffic(fitView));
    return;
  }
  if (!trafficVisible.value) {
    removeLiveTrafficLayers();
    if (!districtsVisible.value) statusNote.value = '';
    return;
  }
  if (!liveCorridorsGeoJson?.features?.length) return;

  const topSlot = supportsSlot('top') ? { slot: 'top' } : {};
  if (!map.getSource(LIVE_TMC_SRC)) {
    map.addSource(LIVE_TMC_SRC, { type: 'geojson', data: liveCorridorsGeoJson });
  } else {
    map.getSource(LIVE_TMC_SRC).setData(liveCorridorsGeoJson);
  }
  if (!map.getLayer(LIVE_TMC_CASING)) {
    map.addLayer({
      id: LIVE_TMC_CASING,
      type: 'line',
      source: LIVE_TMC_SRC,
      ...topSlot,
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': '#ffffff', 'line-width': 8.5, 'line-opacity': 0.9 }
    });
  }
  if (!map.getLayer(LIVE_TMC_LINE)) {
    map.addLayer({
      id: LIVE_TMC_LINE,
      type: 'line',
      source: LIVE_TMC_SRC,
      ...topSlot,
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': [
          'match', ['get', 'level'],
          '畅通', '#16a34a',
          '缓行', '#f59e0b',
          '拥堵', '#ef4444',
          '严重拥堵', '#991b1b',
          '#0891b2'
        ],
        'line-width': 5.2,
        'line-opacity': 0.95
      }
    });
  }
  if (!map.getLayer(LIVE_TMC_LABEL)) {
    map.addLayer({
      id: LIVE_TMC_LABEL,
      type: 'symbol',
      source: LIVE_TMC_SRC,
      ...topSlot,
      layout: {
        'symbol-placement': 'line-center',
        'text-field': ['get', 'label'],
        'text-size': 11,
        'text-allow-overlap': true
      },
      paint: {
        'text-color': '#102a36',
        'text-halo-color': '#ffffff',
        'text-halo-width': 1.6
      }
    });
  }
  bindLiveTrafficPopup();
  const meta = liveCorridorsGeoJson.meta || {};
  statusNote.value = meta.realtime
    ? `高德实时 TMC：${liveCorridorsGeoJson.features.length} 条主干道 · 均速 ${meta.avgSpeed || '-'}km/h`
    : `已显示 ${liveCorridorsGeoJson.features.length} 条武汉核心通道示意（当前高德实时接口网络受限）`;

  if (fitView) {
    const bounds = new mapboxgl.LngLatBounds();
    liveCorridorsGeoJson.features.forEach(f => f.geometry.coordinates.forEach(pt => bounds.extend(pt)));
    map.fitBounds(bounds, { padding: { top: 90, bottom: 70, left: 340, right: 410 }, maxZoom: 12.6, duration: 800 });
  }
}

const locateAndQueryTraffic = async () => {
  if (!map || loadingTraffic.value) return;
  const next = !trafficVisible.value;
  if (next) {
    const ok = await fetchLiveCorridorsGeoJson();
    if (!ok) return;
  }
  trafficVisible.value = next;
  syncTraffic(next);
};

function restoreOverlays() {
  if (districtsVisible.value) syncDistricts(false);
  if (trafficVisible.value) syncTraffic(false);
}

function detachMap() {
  if (map) {
    map.off('style.load', restoreOverlays);
    map.off('click', LIVE_TMC_LINE, handleCorridorClick);
  }
  trafficPopup?.remove();
  trafficPopup = null;
  map = null;
}

watch(() => props.map, nextMap => {
  detachMap();
  map = nextMap;
  map?.on('style.load', restoreOverlays);
  restoreOverlays();
}, { immediate: true });

const setDistrictsVisible = async (visible = true) => {
  if (!map) return false;
  if (visible) {
    const ok = await ensureDistrictData();
    if (!ok) return false;
  }
  districtsVisible.value = Boolean(visible);
  syncDistricts(districtsVisible.value);
  return districtsVisible.value;
};

const setTrafficVisible = async (visible = true) => {
  if (!map) return false;
  if (visible && !liveCorridorsGeoJson) {
    const ok = await fetchLiveCorridorsGeoJson();
    if (!ok) return false;
  }
  trafficVisible.value = Boolean(visible);
  syncTraffic(trafficVisible.value);
  return trafficVisible.value;
};

defineExpose({
  setDistrictsVisible,
  setTrafficVisible,
  getState: () => ({ districts: districtsVisible.value, realtime: trafficVisible.value })
});

onBeforeUnmount(detachMap);
</script>

<style scoped>
.traffic-condition-wrapper { position: relative; }
.traffic-condition-wrapper > .glow-button {
  width: 100%; min-height: 32px; margin: 10px 0 0; padding: 6px 10px;
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  border: 1px solid #e1eaed; border-radius: 8px; background: #fafcfc; color: #3d5d6a;
  font-size: 11px; font-weight: 600; cursor: pointer;
}
.traffic-condition-wrapper > .glow-button:hover { border-color: #bee2df; color: #087f83; background: #edf8f5; }
.active-dot { width: 6px; height: 6px; border-radius: 50%; background: #10b981; }
.trafficConditionModule {
  margin: 6px 0 0; padding: 6px; display: flex; flex-direction: column; gap: 5px;
  border: 1px solid #e1e9ed; border-radius: 9px; background: #f4f8f9;
}
.trafficConditionModule .glow-button {
  width: 100%; margin: 0; padding: 7px 10px; border: 1px solid #e1eaed; border-radius: 7px;
  background: #fff; color: #466572; font-size: 11px; text-align: left; cursor: pointer;
}
.trafficConditionModule .glow-button:hover { border-color: #bee2df; color: #087f83; background: #edf8f5; }
.trafficConditionModule .glow-button.active { border-color: #087f83; color: #087f83; background: #e8f6f4; font-weight: 600; }
.trafficConditionModule .glow-button:disabled { opacity: .6; cursor: wait; }
.traffic-note { margin: 2px 2px 0; font-size: 10px; line-height: 1.45; color: #53717c; }
</style>
