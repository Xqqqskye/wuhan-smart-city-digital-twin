// 天行数据 API 客户端
// 密钥只保存在网关服务端（TIANAPI_KEY，兼容旧的 VITE_TIANAPI_KEY），浏览器通过
// 同源 `/api/tianapi/*` 代理访问，避免第三方 Key 被打包进前端产物。

const TIANAPI_PROXY = '/api/tianapi';

async function callTianApi(path, params = {}) {
  const query = new URLSearchParams(params).toString();
  const response = await fetch(`${TIANAPI_PROXY}${path}${query ? `?${query}` : ''}`);
  return response.json();
}

/**
 * 获取指定城市的空气质量指数(AQI)信息
 * @param {string} city - 城市名称，如：武汉市、北京市
 */
export const getAirQualityByCity = async (city) => {
  try {
    const formattedCity = city.replace(/市$/, '');
    const data = await callTianApi('/aqi/index', { area: formattedCity });
    if (data.code === 200) {
      return { success: true, data: data.result };
    }
    return { success: false, error: data.msg || '未知错误' };
  } catch (error) {
    console.error('获取空气质量信息异常:', error);
    return { success: false, error: error.message || '网络错误' };
  }
};

// 空气质量等级判断
export const getAQILevel = (aqi) => {
  if (aqi <= 50) {
    return { level: '优', color: '#00e400', description: '空气质量令人满意，基本无空气污染' };
  } else if (aqi <= 100) {
    return { level: '良', color: '#ffff00', description: '空气质量可接受，但某些污染物可能对极少数异常敏感人群健康有较弱影响' };
  } else if (aqi <= 150) {
    return { level: '轻度污染', color: '#ff7e00', description: '敏感人群症状有轻度加剧，健康人群出现刺激症状' };
  } else if (aqi <= 200) {
    return { level: '中度污染', color: '#ff0000', description: '进一步加剧敏感人群症状，可能对健康人群心脏、呼吸系统有影响' };
  } else if (aqi <= 300) {
    return { level: '重度污染', color: '#99004c', description: '心脏病和肺病患者症状显著加剧，运动耐受力降低，健康人群普遍出现症状' };
  }
  return { level: '严重污染', color: '#7e0023', description: '健康人群运动耐受力降低，有明显强烈症状，提前出现某些疾病' };
};

// 获取天气信息
export async function getWeather(city) {
  try {
    return await callTianApi('/tianqi/index', { city });
  } catch (error) {
    console.error('获取天气信息失败:', error);
    return null;
  }
}

// 获取新闻头条
export async function getHotNews() {
  try {
    return await callTianApi('/topnews/index', { num: '10' });
  } catch (error) {
    console.error('获取新闻头条失败:', error);
    return null;
  }
}

// 获取景区详情
export async function getScenicSpots(keyword = '') {
  try {
    return await callTianApi('/scenic/index', { word: keyword });
  } catch (error) {
    console.error('获取景区信息失败:', error);
    return null;
  }
}

export default {
  getWeather,
  getHotNews,
  getScenicSpots
};
