const STORAGE_KEY = 'wuhan-map-performance';

export function loadPerformanceMode() {
  try { return localStorage.getItem(STORAGE_KEY) !== 'detail'; }
  catch { return true; }
}

export function savePerformanceMode(enabled) {
  try { localStorage.setItem(STORAGE_KEY, enabled ? 'smooth' : 'detail'); } catch { /* Storage may be disabled. */ }
}

// Models and shadows are useful at street level with a tilted camera, not in a flat city overview.
export function shouldRender3D({ enabled, performanceMode, cityMode, zoom, pitch }) {
  return Boolean(enabled && !performanceMode && cityMode && zoom >= 14 && pitch >= 20);
}
