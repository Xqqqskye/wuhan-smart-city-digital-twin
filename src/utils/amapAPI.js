// 高德地图API工具
// Web 服务 Key 由 /api/amap 代理读取，前端不携带密钥。
const AMAP_BASE_URL = '/api/amap';

const PI = Math.PI;
const AXIS = 6378245.0;
const OFFSET_EE = 0.006693421622965943;
const poiRequestQueue = [];
let poiRequestActive = false;
let poiRequestSequence = 0;
let lastPoiRequestAt = 0;
const poiSearchCache = new Map();
const pendingPoiSearches = new Map();
const POI_CACHE_TTL = 45 * 1000;

export async function fetchAmap(url, { signal, timeoutMs = 12000 } = {}) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener('abort', cancel, { once: true });
  const timeout = setTimeout(cancel, timeoutMs);
  try {
    const response = await fetch(url, { signal: controller.signal });
    const data = await response.json();
    if (!response.ok || data.status !== '1') {
      throw new Error(`${data.info || '高德接口请求失败'}${data.infocode ? `（${data.infocode}）` : ''}`);
    }
    return data;
  } catch (error) {
    if (signal?.aborted) throw new DOMException('请求已取消', 'AbortError');
    if (error.name === 'AbortError') throw new Error('高德接口响应超时，请稍后重试');
    if (error instanceof TypeError) throw new Error('高德代理连接失败，请确认本地服务正在运行');
    throw error;
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener('abort', cancel);
  }
}

function transformLat(x, y) {
  let result = -100 + 2 * x + 3 * y + .2 * y * y + .1 * x * y + .2 * Math.sqrt(Math.abs(x));
  result += (20 * Math.sin(6 * x * PI) + 20 * Math.sin(2 * x * PI)) * 2 / 3;
  result += (20 * Math.sin(y * PI) + 40 * Math.sin(y / 3 * PI)) * 2 / 3;
  result += (160 * Math.sin(y / 12 * PI) + 320 * Math.sin(y * PI / 30)) * 2 / 3;
  return result;
}

function transformLng(x, y) {
  let result = 300 + x + 2 * y + .1 * x * x + .1 * x * y + .1 * Math.sqrt(Math.abs(x));
  result += (20 * Math.sin(6 * x * PI) + 20 * Math.sin(2 * x * PI)) * 2 / 3;
  result += (20 * Math.sin(x * PI) + 40 * Math.sin(x / 3 * PI)) * 2 / 3;
  result += (150 * Math.sin(x / 12 * PI) + 300 * Math.sin(x / 30 * PI)) * 2 / 3;
  return result;
}

export function gcj02ToWgs84(lng, lat) {
  if (lng < 72.004 || lng > 137.8347 || lat < .8293 || lat > 55.8271) return [lng, lat];
  let dLat = transformLat(lng - 105, lat - 35);
  let dLng = transformLng(lng - 105, lat - 35);
  const radLat = lat / 180 * PI;
  let magic = Math.sin(radLat);
  magic = 1 - OFFSET_EE * magic * magic;
  const sqrtMagic = Math.sqrt(magic);
  dLat = (dLat * 180) / ((AXIS * (1 - OFFSET_EE)) / (magic * sqrtMagic) * PI);
  dLng = (dLng * 180) / (AXIS / sqrtMagic * Math.cos(radLat) * PI);
  const mappedLat = lat + dLat;
  const mappedLng = lng + dLng;
  return [lng * 2 - mappedLng, lat * 2 - mappedLat];
}

export function wgs84ToGcj02(lng, lat) {
  if (lng < 72.004 || lng > 137.8347 || lat < .8293 || lat > 55.8271) return [lng, lat];
  let dLat = transformLat(lng - 105, lat - 35);
  let dLng = transformLng(lng - 105, lat - 35);
  const radLat = lat / 180 * PI;
  let magic = Math.sin(radLat);
  magic = 1 - OFFSET_EE * magic * magic;
  const sqrtMagic = Math.sqrt(magic);
  dLat = (dLat * 180) / ((AXIS * (1 - OFFSET_EE)) / (magic * sqrtMagic) * PI);
  dLng = (dLng * 180) / (AXIS / sqrtMagic * Math.cos(radLat) * PI);
  return [lng + dLng, lat + dLat];
}

export async function getAmapRoute(mode, origin, destination, options = {}) {
  const endpoints = {
    driving: 'driving',
    walking: 'walking',
    bicycling: 'bicycling',
    transit: 'transit/integrated'
  };
  const endpoint = endpoints[mode];
  if (!endpoint) throw new Error('暂不支持该出行方式');

  const parameters = new URLSearchParams({
    origin: origin.join(','),
    destination: destination.join(','),
    show_fields: mode === 'transit' ? 'cost,polyline' : 'cost,navi,polyline'
  });
  if (mode === 'driving') parameters.set('strategy', '32');
  if (mode === 'driving' && Array.isArray(options.waypoints) && options.waypoints.length) {
    parameters.set('waypoints', options.waypoints.slice(0, 3).map(point => point.join(',')).join(';'));
  }
  if (mode === 'walking' || mode === 'bicycling') parameters.set('alternative_route', '3');
  if (mode === 'transit') {
    parameters.set('city1', '027');
    parameters.set('city2', '027');
    parameters.set('strategy', options.transitStrategy || '0');
    if (options.departureDate) parameters.set('date', options.departureDate);
    if (options.departureTime) {
      parameters.set('time', options.departureTime.replace(':', '-'));
      parameters.set('nightflag', '1');
    }
  }

  const data = await fetchAmap(`${AMAP_BASE_URL}/v5/direction/${endpoint}?${parameters}`, { signal: options.signal });
  if (!data.route) {
    throw new Error(data.info || '高德路线规划失败');
  }
  return data.route;
}

/**
 * 获取指定城市的天气信息
 * @param {string} city - 城市名称，如：武汉市、北京市
 * @returns {Promise} - 返回天气信息的Promise对象
 */
export const getWeatherByCity = async (city) => {
  try {
    const url = `${AMAP_BASE_URL}/v3/weather/weatherInfo?city=${encodeURIComponent(city)}&extensions=all`;
    const data = await fetchAmap(url);
    
    if (data.status === '1' && data.forecasts && data.forecasts.length > 0) {
      return {
        success: true,
        data: data.forecasts[0]
      };
    } else {
      console.error('获取天气信息失败:', data.info || '未知错误');
      return {
        success: false,
        error: data.info || '未知错误'
      };
    }
  } catch (error) {
    console.error('获取天气信息异常:', error);
    return {
      success: false,
      error: error.message || '网络错误'
    };
  }
};

function normaliseAmapPoi(poi) {
  const gcjLocation = String(poi.location || '').split(',').map(Number);
  if (!Number.isFinite(gcjLocation[0]) || !Number.isFinite(gcjLocation[1])) return null;
  return {
    title: poi.name,
    address: poi.address || `${poi.pname || ''}${poi.cityname || ''}${poi.adname || ''}`,
    location: gcj02ToWgs84(gcjLocation[0], gcjLocation[1]),
    gcjLocation,
    id: poi.id,
    type: poi.type,
    tel: poi.tel,
    cityname: poi.cityname,
    adname: poi.adname
  };
}

function runPoiRequestQueue() {
  if (poiRequestActive || !poiRequestQueue.length) return;
  poiRequestActive = true;
  const request = poiRequestQueue.shift();

  (async () => {
    try {
      if (!request.shouldContinue()) throw Object.assign(new Error('地点检索已取消'), { name: 'AbortError' });
      // 免费 Key 的地点检索 QPS 较低；保持串行，但让用户主动搜索优先于后台设施分页。
      const waitTime = Math.max(0, 420 - (Date.now() - lastPoiRequestAt));
      if (waitTime) await new Promise(resolve => setTimeout(resolve, waitTime));
      if (!request.shouldContinue()) throw Object.assign(new Error('地点检索已取消'), { name: 'AbortError' });
      lastPoiRequestAt = Date.now();
      const data = await fetchAmap(request.url, { signal: request.signal, timeoutMs: request.timeoutMs });
      if (!request.shouldContinue()) throw new DOMException('地点检索已取消', 'AbortError');
      request.resolve(data);
    } catch (error) {
      request.reject(error);
    } finally {
      poiRequestActive = false;
      runPoiRequestQueue();
    }
  })();
}

function requestAmapPoi(url, options = {}) {
  const priority = Number(options.priority) || 0;
  const timeoutMs = Math.max(3000, Number(options.timeoutMs) || 8000);
  const shouldContinue = () => !options.signal?.aborted && (options.shouldContinue?.() ?? true);
  return new Promise((resolve, reject) => {
    poiRequestQueue.push({ url, priority, timeoutMs, signal: options.signal, sequence: poiRequestSequence++, shouldContinue, resolve, reject });
    poiRequestQueue.sort((left, right) => right.priority - left.priority || left.sequence - right.sequence);
    runPoiRequestQueue();
  });
}

// 高德地图关键词搜索 API
export const searchPOI = async (keyword, city = '全国', options = {}) => {
    const rawKeyword = String(keyword || '').trim();
    if (!rawKeyword) return [];
    const cacheKey = `${city}:${rawKeyword}`;
    const cached = poiSearchCache.get(cacheKey);
    if (cached && Date.now() - cached.at < POI_CACHE_TTL) return cached.items;
    const pendingKey = options.signal ? null : cacheKey;
    if (pendingKey && pendingPoiSearches.has(pendingKey)) return pendingPoiSearches.get(pendingKey);
    const search = (async () => {

    const cleanedKeyword = rawKeyword.replace(/^(搜索|查找|查询|帮我找)\s*/u, '');
    const nearbyMatch = cleanedKeyword.match(/^(.+?)(?:附近|周边|旁边)(?:的)?(.+)$/u);
    const semanticKeyword = nearbyMatch
      ? `${nearbyMatch[2].replace(/充电桩/gu, '充电站').trim()} ${nearbyMatch[1].trim()}`
      : cleanedKeyword;
    const firstTerm = cleanedKeyword.split(/\s+/u)[0];
    const variants = [...new Set([semanticKeyword, cleanedKeyword, firstTerm])].filter(Boolean).slice(0, 3);
    for (const variant of variants) {
      const parameters = new URLSearchParams({
        keywords: variant, city, citylimit: 'true', offset: '20', page: '1', extensions: 'base'
      });
      const data = await requestAmapPoi(`${AMAP_BASE_URL}/v3/place/text?${parameters}`, {
        priority: 10,
        timeoutMs: 12000,
        signal: options.signal
      });
      const items = (data.pois || []).map(normaliseAmapPoi).filter(Boolean);
      if (items.length) {
        poiSearchCache.set(cacheKey, { at: Date.now(), items });
        if (poiSearchCache.size > 80) poiSearchCache.delete(poiSearchCache.keys().next().value);
        return items;
      }
    }
    poiSearchCache.set(cacheKey, { at: Date.now(), items: [] });
    return [];
    })();
    if (pendingKey) pendingPoiSearches.set(pendingKey, search);
    try { return await search; }
    finally { if (pendingKey) pendingPoiSearches.delete(pendingKey); }
};

/**
 * 读取当前地图视野内的全部可分页 POI，并转换为 Mapbox 使用的 WGS84 坐标。
 * 高德单次区域检索最多可返回 1000 条，因此调用方应在地图移动后按视野重新请求。
 */
export async function searchPOIsInBounds(
  keyword,
  bounds,
  city = '武汉市',
  onProgress = () => {},
  options = {}
) {
  const { west, south, east, north } = bounds || {};
  if (![west, south, east, north].every(Number.isFinite)) throw new Error('地图视野坐标无效');
  const maxItems = Math.max(25, Math.min(1000, Number(options.maxItems) || 1000));
  const shouldContinue = typeof options.shouldContinue === 'function'
    ? options.shouldContinue
    : () => true;

  const polygon = [
    [west, south], [east, south], [east, north], [west, north]
  ].map(([lng, lat]) => wgs84ToGcj02(lng, lat).join(',')).join('|');
  const makeUrl = page => {
    const parameters = new URLSearchParams({
      keywords: keyword,
      polygon,
      city,
      offset: '25',
      page: String(page),
      extensions: 'base'
    });
    return `${AMAP_BASE_URL}/v3/place/polygon?${parameters}`;
  };

  const requestOptions = {
    priority: Number(options.priority) || 0,
    timeoutMs: Number(options.timeoutMs) || 10000,
    signal: options.signal,
    shouldContinue
  };
  const firstPage = await requestAmapPoi(makeUrl(1), requestOptions);
  const reportedTotal = Number(firstPage.count || 0);
  const retrievableTotal = Math.min(reportedTotal, maxItems);
  const totalPages = Math.max(1, Math.ceil(retrievableTotal / 25));
  const allPois = [...(firstPage.pois || [])].slice(0, maxItems);
  const reportProgress = () => onProgress({ loaded: allPois.length, total: retrievableTotal, available: reportedTotal, capped: reportedTotal > maxItems, items: allPois.map(normaliseAmapPoi).filter(Boolean) });
  reportProgress();

  // 区域检索在免费 Key 下存在 QPS 限制，顺序请求比并发请求更稳定。
  for (let page = 2; page <= totalPages; page += 1) {
    if (!shouldContinue()) break;
    const data = await requestAmapPoi(makeUrl(page), requestOptions);
    if (!data.pois?.length) break;
    allPois.push(...(data.pois || []).slice(0, maxItems - allPois.length));
    reportProgress();
  }

  const uniquePois = new Map();
  allPois.map(normaliseAmapPoi).filter(Boolean).forEach(poi => {
    uniquePois.set(poi.id || `${poi.title}-${poi.gcjLocation.join(',')}`, poi);
  });
  return {
    items: [...uniquePois.values()],
    total: retrievableTotal,
    available: reportedTotal,
    capped: reportedTotal > maxItems
  };
}

// 高德地图地理编码API (地址转坐标)
export const geocode = async (address) => {
  try {
    const url = `${AMAP_BASE_URL}/v3/geocode/geo?address=${encodeURIComponent(address)}`;
    const data = await fetchAmap(url);
    
    if (data.status === '1' && data.geocodes.length > 0) {
      const location = data.geocodes[0].location.split(',');
      return {
        lng: parseFloat(location[0]),
        lat: parseFloat(location[1]),
        formatted_address: data.geocodes[0].formatted_address,
        province: data.geocodes[0].province,
        city: data.geocodes[0].city,
        district: data.geocodes[0].district
      };
    } else {
      console.error('高德地图地理编码API错误:', data.info);
      return null;
    }
  } catch (error) {
    console.error('调用高德地图地理编码API失败:', error);
    return null;
  }
};

// 高德地图逆地理编码API (坐标转地址)
export const reverseGeocode = async (lng, lat) => {
  try {
    const url = `${AMAP_BASE_URL}/v3/geocode/regeo?location=${lng},${lat}&extensions=all`;
    const data = await fetchAmap(url);
    
    if (data.status === '1') {
      return {
        formatted_address: data.regeocode.formatted_address,
        address_component: data.regeocode.addressComponent,
        pois: data.regeocode.pois
      };
    } else {
      console.error('高德地图逆地理编码API错误:', data.info);
      return null;
    }
  } catch (error) {
    console.error('调用高德地图逆地理编码API失败:', error);
    return null;
  }
};

// 获取行车路线规划
export const getDrivingRoute = async (origin, destination) => {
  try {
    const originStr = `${origin[0]},${origin[1]}`;
    const destinationStr = `${destination[0]},${destination[1]}`;
    const url = `${AMAP_BASE_URL}/v3/direction/driving?origin=${originStr}&destination=${destinationStr}&extensions=all`;
    const data = await fetchAmap(url);
    
    if (data.status === '1') {
      return data.route;
    } else {
      console.error('获取行车路线失败:', data.info);
      return null;
    }
  } catch (error) {
    console.error('调用高德地图路线规划API失败:', error);
    return null;
  }
};

/**
 * 获取当前位置的天气信息（基于IP定位）
 * @returns {Promise} - 返回天气信息的Promise对象
 */
export const getCurrentLocationWeather = async () => {
  try {
    // 先使用高德IP定位获取当前城市
    const ipUrl = `${AMAP_BASE_URL}/v3/ip`;
    const ipData = await fetchAmap(ipUrl);
    
    if (ipData.status === '1' && ipData.city) {
      // 获取到城市后查询天气
      return await getWeatherByCity(ipData.city);
    } else {
      console.error('IP定位失败:', ipData.info || '未知错误');
      return {
        success: false,
        error: ipData.info || 'IP定位失败'
      };
    }
  } catch (error) {
    console.error('获取当前位置天气异常:', error);
    return {
      success: false,
      error: error.message || '网络错误'
    };
  }
}; 
