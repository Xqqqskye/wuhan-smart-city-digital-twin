export const tripModes = {
  transit: '公交 / 地铁', driving: '驾车', walking: '步行', bicycling: '骑行'
};

export const tripPreferences = {
  balanced: '综合推荐', fastest: '尽快到达', 'less-walk': '少走路', cheapest: '最省钱'
};

export function wuhanDate() {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'
  }).formatToParts(new Date());
  const date = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${date.year}-${date.month}-${date.day}`;
}

export function walkingMetres(route) {
  if (route.mode === 'walking') return route.distance;
  if (route.mode === 'transit') return route.meta.walkingDistance;
  return null;
}

const yuan = new Intl.NumberFormat('zh-CN', {
  style: 'currency', currency: 'CNY', minimumFractionDigits: 0, maximumFractionDigits: 2
});

export function parseRoutePrice(value) {
  if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return null;
  const amount = Number(value);
  return Number.isFinite(amount) && amount >= 0 ? amount : null;
}

export function routePriceLabel(route, mode = route.mode) {
  if (mode === 'transit') {
    const fare = parseRoutePrice(route.meta?.fare);
    return fare === null ? '票价暂无' : `票价约 ${yuan.format(fare)}/人`;
  }
  if (mode === 'driving') {
    const tolls = parseRoutePrice(route.meta?.tolls);
    if (tolls === null) return '过路费暂无';
    return `过路费${tolls > 0 ? '约 ' : ' '}${yuan.format(tolls)}`;
  }
  if (mode === 'walking') return '步行免费';
  return '自带单车免费';
}

export function comparableRoutePrice(route) {
  if (route.mode === 'transit') return parseRoutePrice(route.meta?.fare);
  if (route.mode === 'driving') return parseRoutePrice(route.meta?.tolls);
  if (route.mode === 'walking' || route.mode === 'bicycling') return 0;
  return null;
}

export function recommendRoutes(routes, preference) {
  const score = route => {
    if (preference === 'cheapest') return comparableRoutePrice(route) ?? Infinity;
    if (preference === 'fastest') return route.duration;
    if (preference === 'less-walk') {
      // Walking access to a car or parking is not available from the routing API.
      return walkingMetres(route) ?? Infinity;
    }
    return route.duration + (route.meta?.transfers || 0) * 180;
  };
  const ranked = [...routes].sort((a, b) => score(a) - score(b) || a.duration - b.duration);
  if (ranked.length < 2) return ranked;
  const [first, second] = ranked;
  return [first, ranked.find(route => route.mode !== first.mode) || second];
}
