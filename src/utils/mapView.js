// 武汉十三个行政区的整体范围；进入城市和“武汉总览”共用同一视角。
export const WUHAN_BOUNDS = [[113.702281, 29.969132], [115.082378, 31.36126]];
export const WUHAN_CENTER = WUHAN_BOUNDS[0].map((min, axis) => (min + WUHAN_BOUNDS[1][axis]) / 2);

export function workspaceMapPadding(width, height) {
  const stacked = width <= 900;
  const assistantWidth = Math.min(420, Math.max(300, width * .32));
  return {
    top: Math.min(stacked ? 110 : 80, height * .32),
    bottom: Math.min(stacked ? 12 : 48, height * .12),
    // Keep the same camera inset when the tools panel is opened.
    left: stacked ? 14 : width <= 1150 ? 308 : 334,
    right: stacked ? 14 : Math.ceil(assistantWidth) + 34
  };
}
