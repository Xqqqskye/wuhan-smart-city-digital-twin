export type Category = 'attraction' | 'food' | 'hotel';
export type Point = [number, number];
export type Scope = {
  city: string; startDate: string; days: number; travelers: number; preferences: string;
  budget: number | null; transport: 'walking' | 'driving' | 'transit'; transportReserve: number;
  origin: string; pace: 'relaxed' | 'moderate' | 'busy'; maxWalkingMinutes: number | null;
  dailyStart: string; dailyEnd: string; exclusions: string[];
};
export type Place = { id: string; name: string; address: string; category: Category; gcj: Point; cost: number | null };
export type Leg = { line: Point[]; source: '高德路线' | '直线示意' | '同一地点'; minutes: number | null; metres: number | null; toll: number | null;
  lines?: string[]; transfers?: number | null };
export type Timing = { id: string; start?: number | null; end?: number | null; completed?: boolean; quote?: number | null; provider?: string | null };
export type Day = { date: string; theme: string; locked: number; pinned?: string[]; startAt?: string | null; stops: Place[]; legs: Leg[];
  departure?: Place | null; departureLeg?: Leg | null; timing?: Timing[] };
export type Check = { code: string; severity: 'blocking' | 'unverified' | 'advisory'; message: string; day: number | null; stopId: string | null };
export type Plan = {
  days: Day[]; method: string; phase: 'draft' | 'confirmed'; status: 'draft' | 'needs_revision' | 'needs_confirmation' | 'verified';
  candidates: Place[]; issues: Check[]; weather: { date: string; label: string; source: string; alerts?: { title: string; url: string }[] }[];
  guides: { title: string; url: string }[]; trace: { role: string; detail: string }[];
  repairs: { day: number; reason: string; removed: string[]; added: string[] }[];
  metrics?: { days: number; daysWithoutKnownConflict: number; verifiedDays: number; legsWithDuration: number; legs: number };
  budget: {
    breakdown: Record<Category | 'toll' | 'reserve', number>; total: number; daily: number[];
    perPerson: number; unknownTolls: number; difference: number | null; provenance: Record<string, number>;
  } | null;
};

export const categories = { attraction: '景点', food: '餐饮', hotel: '住宿' } as const;
export const unitCosts = { attraction: 60, food: 50, hotel: 180 };
export const costLabels = { attraction: '门票', food: '餐饮', hotel: '住宿', toll: '团队交通费', reserve: '交通预留' };
export const yuan = new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY', maximumFractionDigits: 2 });

export async function travelApi<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const options = body === undefined ? { signal } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  };
  const response = await fetch('/api/travel/' + path, options);
  const result = await response.json().catch(() => null);
  if (!result) throw new Error('行程服务尚未启动，请检查 FastAPI 后端。');
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '行程参数无效，请检查日期、人数、时间范围与预算。');
  return result as T;
}
