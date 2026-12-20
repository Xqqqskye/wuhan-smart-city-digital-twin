<script setup>
import AppIcon from './AppIcon.vue';

defineProps({
  viewLabel: { type: String, default: '武汉市 · 统一多智能体' },
  productName: { type: String, default: '城市智能体' },
  pulse: { type: Object, default: null }
});
defineEmits(['home', 'refresh-pulse']);
</script>

<template>
  <header class="banner-bar">
    <button class="brand" aria-label="定位武汉" @click="$emit('home')">
      <span class="brand-icon"><AppIcon name="city" :size="23" /></span>
      <span><strong>武汉 <em>{{ productName }}</em></strong></span>
    </button>

    <button
      v-if="pulse"
      type="button"
      class="live-pulse-bar"
      title="点击刷新高德实时 TMC 路况、实时天气与 Open-Meteo AQI"
      @click="$emit('refresh-pulse')"
    >
      <span class="pulse-dot" :class="{ live: pulse.realtime }"></span>
      <span v-if="pulse.weather?.weather" class="item">{{ pulse.weather.weather }} {{ Math.round(Number(pulse.weather.temperatureC)) }}°C</span>
      <span v-if="pulse.airQuality?.usAqi" class="item sep">AQI {{ pulse.airQuality.usAqi }}</span>
      <span v-if="pulse.traffic?.cityAvgSpeedKmh" class="item sep hide-md">主干道 {{ pulse.traffic.cityAvgSpeedKmh }}km/h</span>
      <span v-if="pulse.restriction?.rule" class="item sep restrict hide-lg">{{ pulse.restriction.rule.includes('不限行') ? '桥面不限行' : '桥面限行' }}</span>
    </button>
    <div v-else class="view-label"><i></i>{{ viewLabel }}</div>
  </header>
</template>

<style scoped>
.banner-bar { position: absolute; z-index: 30; inset: 0 0 auto 0; height: 64px; display: flex; align-items: center; padding: 0 24px; border-bottom: 1px solid #e1e9ed; background: #fff; }
.brand { display: flex; align-items: center; gap: 12px; border: 0; color: #203a47; background: transparent; cursor: pointer; text-align: left; flex: 0 0 auto; }
.brand > span:last-child { display: flex; flex-direction: column; gap: 2px; }
.brand strong { font-size: 16px; letter-spacing: .04em; }
.brand-icon { display: flex; align-items: end; gap: 2px; width: 20px; height: 20px; }
.live-pulse-bar {
  margin-left: 18px; max-width: calc(100vw - 560px); display: inline-flex; align-items: center; gap: 8px;
  height: 34px; padding: 0 12px; border-radius: 999px; border: 1px solid #d5e6e1;
  background: #f3f9f7; color: #1d4a45; font-size: 11px; font-weight: 500; cursor: pointer;
  white-space: nowrap; overflow: hidden; transition: .18s ease;
}
.live-pulse-bar:hover { border-color: #9ed0c6; background: #e8f5f1; }
.pulse-dot { width: 7px; height: 7px; flex: 0 0 auto; border-radius: 50%; background: #94a3b8; }
.pulse-dot.live { background: #10b981; box-shadow: 0 0 0 3px rgba(16,185,129,.16); }
.item { flex: 0 0 auto; }
.sep { padding-left: 8px; border-left: 1px solid #cde1dc; }
.restrict { color: #056452; font-weight: 600; }
.view-label { margin-left: 20px; color: #69818c; font-size: 11px; white-space: nowrap; }
.view-label i { display: inline-block; width: 6px; height: 6px; margin-right: 7px; border-radius: 50%; background: #159d84; }
@media (max-width: 1260px) { .hide-lg { display: none; } }
@media (max-width: 1080px) { .hide-md { display: none; } }
@media (max-width: 920px) { .live-pulse-bar, .view-label { display: none; } }
@media (max-width: 600px) { .banner-bar { padding-inline: 14px; }.brand strong { font-size: 14px; } }
</style>
