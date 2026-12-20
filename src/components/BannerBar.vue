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
      <span v-if="pulse.weather?.weather">{{ pulse.weather.weather }} {{ pulse.weather.temperatureC }}°C</span>
      <span v-if="pulse.airQuality?.usAqi" class="sep">AQI {{ pulse.airQuality.usAqi }} ({{ pulse.airQuality.level }})</span>
      <span v-if="pulse.traffic?.cityAvgSpeedKmh" class="sep">主干道 {{ pulse.traffic.cityAvgSpeedKmh }}km/h · 指数 {{ pulse.traffic.cityAvgCongestionIndex }}</span>
      <span v-if="pulse.restriction?.rule" class="sep restrict">{{ pulse.restriction.rule.includes('不限行') ? '桥面不限行' : '桥面单双号限行' }}</span>
    </button>
    <div v-else class="view-label"><i></i>{{ viewLabel }}</div>
  </header>
</template>

<style scoped>
.banner-bar { position: absolute; z-index: 30; inset: 0 0 auto 0; height: 52px; display: flex; align-items: center; padding: 0 24px; border-bottom: 1px solid rgba(101,218,242,.16); background: linear-gradient(90deg,rgba(3,15,25,.98),rgba(6,26,40,.94),rgba(3,15,25,.97)); }
.brand { display: flex; align-items: center; gap: 12px; border: 0; color: white; background: transparent; cursor: pointer; text-align: left; }
.brand > span:last-child { display: flex; flex-direction: column; gap: 2px; }.brand strong { font-size: 15px; letter-spacing: .12em; }
.brand-icon { display: flex; align-items: end; gap: 2px; width: 20px; height: 20px; }
.live-pulse-bar { margin-left: 24px; display: flex; align-items: center; gap: 10px; padding: 5px 12px; border-radius: 999px; border: 1px solid rgba(98,231,255,.22); background: rgba(14,52,72,.58); color: rgba(226,247,252,.92); font-size: 11px; cursor: pointer; white-space: nowrap; transition: .2s ease; }
.live-pulse-bar:hover { border-color: rgba(98,231,255,.5); background: rgba(18,70,96,.72); }
.pulse-dot { width: 7px; height: 7px; border-radius: 50%; background: #94a3b8; }
.pulse-dot.live { background: #34d399; box-shadow: 0 0 8px rgba(52,211,153,.85); }
.sep { padding-left: 10px; border-left: 1px solid rgba(148,215,232,.25); }
.restrict { color: #fde68a; }
.view-label { margin-left: 24px; color: rgba(220,243,249,.6); font-size: 11px; letter-spacing: .08em; white-space: nowrap; }
.view-label i { display: inline-block; width: 6px; height: 6px; margin-right: 8px; border-radius: 50%; background: #62e7ff; box-shadow: 0 0 8px #62e7ff; }
@media (max-width: 1120px) { .live-pulse-bar, .view-label { display: none; } }
@media (max-width: 600px) { .banner-bar { padding-inline: 14px; }.brand strong { font-size: 13px; } }
</style>
