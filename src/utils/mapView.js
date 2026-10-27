// 武汉十三个行政区的整体范围；进入城市和“武汉总览”共用同一视角。
export const WUHAN_BOUNDS = [[113.702281, 29.969132], [115.082378, 31.36126]];

export function overviewOptions(width = 1280, height = 800) {
  const wide = width >= 1000;
  return {
    padding: {
      top: Math.min(90, height * 0.12),
      bottom: Math.min(55, height * 0.08),
      left: wide ? 310 : 24,
      right: wide ? 360 : 24
    },
    pitch: 0,
    bearing: 0,
    maxZoom: 10,
    retainPadding: false,
    duration: 900
  };
}
