#!/usr/bin/env python3
"""ChinaTravel (ICLR 2026) Official Wuhan Chinese Benchmark Evaluation for Wuhan City Agent.

Evaluates two systems head-to-head on real ChinaTravel Wuhan Chinese queries
(all 9/9 real-human Wuhan queries from `human.csv` + 6 multi-constraint Wuhan queries
from `medium.csv`, 15 total) using UNMODIFIED official LAMDA-NeSy/ChinaTravel evaluators:
  - evaluate_schema_constraints       -> Schema Pass Rate
  - evaluate_commonsense_constraints  -> Commonsense Micro / Macro Pass Rate (25 checks)
  - evaluate_hard_constraints_v2      -> DSL Hard Micro / Macro & Final Conditional Pass Rate

Strict anti-leakage contract:
  - `hard_logic_py` is NEVER seen by either planner; it is used solely inside the
    official ChinaTravel evaluator after plans are finalized.

Usage (from ChinaTravel venv or any Python with ChinaTravel deps):
    "/Users/mouse/Code/smart city/ChinaTravel/.venv/bin/python" \
        "/Users/mouse/Code/smart city/final/vite-project/server/eval/chinatravel_wuhan_eval.py"
"""

from __future__ import annotations

import ast
import csv
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import json_repair
from openai import OpenAI

# Resolve sibling repositories cleanly
THIS_FILE = Path(__file__).resolve()
WUHAN_PROJECT_ROOT = THIS_FILE.parents[2]
WORKSPACE_ROOT = WUHAN_PROJECT_ROOT.parent.parent
CHINATRAVEL_ROOT = WORKSPACE_ROOT / "ChinaTravel"

for p in (str(CHINATRAVEL_ROOT), str(WUHAN_PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

if not (CHINATRAVEL_ROOT / "data_hf" / "human.csv").is_file() or not (
    CHINATRAVEL_ROOT / "chinatravel" / "environment" / "database" / "attractions" / "wuhan"
).is_dir():
    raise SystemExit(
        f"ChinaTravel benchmark not found at {CHINATRAVEL_ROOT}.\n"
        "Run `bash scripts/setup-chinatravel.sh` once (clones LAMDA-NeSy/ChinaTravel, downloads the Chinese "
        "queries + sandbox, creates its venv), then run this script with ChinaTravel/.venv/bin/python."
    )

# Official ChinaTravel environment & unmodified evaluators
from chinatravel.environment.tools.accommodations.apis import Accommodations
from chinatravel.environment.tools.attractions.apis import Attractions
from chinatravel.environment.tools.intercity_transport.apis import IntercityTransport
from chinatravel.environment.tools.poi.apis import Poi
from chinatravel.environment.tools.restaurants.apis import Restaurants
from chinatravel.environment.tools.transportation.apis import Transportation
from chinatravel.evaluation.commonsense_constraint import evaluate_commonsense_constraints
from chinatravel.evaluation.hard_constraint import evaluate_hard_constraints_v2
from chinatravel.evaluation.schema_constraint import evaluate_schema_constraints
from chinatravel.evaluation.utils import load_json_file

# Our Wuhan City Agent's real 5-table SQLite+FTS5+RRF LocalHybridRAG
from server.rag import LocalHybridRAG


def _load_dashscope_key() -> str:
    if os.environ.get("DASHSCOPE_API_KEY"):
        return os.environ["DASHSCOPE_API_KEY"]
    env_file = WUHAN_PROJECT_ROOT / ".env.local"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line.startswith("DASHSCOPE_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DASHSCOPE_API_KEY not found in environment or final/vite-project/.env.local")


def _time_to_min(hhmm: str) -> int:
    s = str(hhmm).split("次日")[-1].strip()
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _min_to_time(total_min: int) -> str:
    total_min = int(round(total_min))
    h = (total_min // 60) % 24
    m = total_min % 60
    return f"{h:02d}:{m:02d}"


def _end_min_with_wrap(open_str: str, close_str: str) -> Tuple[int, int]:
    o = _time_to_min(open_str)
    c = _time_to_min(close_str)
    if c <= o:
        c += 24 * 60
    return o, c


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def load_wuhan_chinatravel_queries(
    *,
    include_human: int = 9,
    include_medium: int = 6,
) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
    """Load official ChinaTravel Chinese Wuhan queries from downloaded HF CSVs."""
    data_dir = CHINATRAVEL_ROOT / "data_hf"
    selected: List[Dict[str, Any]] = []

    def _read_split(csv_name: str, limit: int, split_tag: str) -> None:
        with open(data_dir / csv_name, encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r.get("target_city") == "武汉"]
        for r in rows[:limit]:
            rec = {
                "uid": r["uid"],
                "split_source": split_tag,
                "tag": r.get("tag", split_tag),
                "start_city": r["start_city"],
                "target_city": r["target_city"],
                "days": int(r["days"]),
                "people_number": int(r["people_number"]),
                "limit_rooms": str(r.get("limit_rooms", "")).lower() == "true",
                "limits_room_type": str(r.get("limits_room_type", "")).lower() == "true",
                "hard_logic_py": ast.literal_eval(r["hard_logic_py"]),
                "nature_language": r["nature_language"],
            }
            selected.append(rec)

    _read_split("human.csv", include_human, "human")
    _read_split("medium.csv", include_medium, "medium")

    query_index = [r["uid"] for r in selected]
    query_data = {r["uid"]: r for r in selected}
    return query_index, query_data


class WuhanSandboxContext:
    """Thread-safe wrapper around ChinaTravel's official Wuhan sandbox tables."""

    def __init__(self) -> None:
        self.attractions = Attractions(lang="zh")
        self.restaurants = Restaurants(lang="zh")
        self.accommodations = Accommodations(lang="zh")
        self.intercity = IntercityTransport(lang="zh")
        self.transport = Transportation(lang="zh")
        self.poi = Poi(lang="zh")
        self.rag = LocalHybridRAG(db_path=":memory:")
        self.rag.ensure_loaded_sync()
        self._lock = threading.Lock()

        self.att_df = self.attractions.data["武汉"].copy()
        self.res_df = self.restaurants.data["武汉"].copy()
        self.acc_df = self.accommodations.data["武汉"].copy()

        self.att_types = sorted(self.att_df["type"].dropna().unique().tolist())
        self.res_cuisines = sorted(self.res_df["cuisine"].dropna().unique().tolist())
        self.acc_features = sorted(self.acc_df["featurehoteltype"].dropna().unique().tolist())
        # Pre-compute non-meal blacklist on main thread for thread-safe filtering
        self.non_meal_blacklist = {
            str(nm) for nm in self.res_df["name"].dropna().unique().tolist()
            if self.rag.is_known_non_meal(str(nm))
        }

    def get_coord(self, place_name: str) -> Optional[Tuple[float, float]]:
        try:
            pos = self.poi.search("武汉", place_name)
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                return (float(pos[0]), float(pos[1]))
        except Exception:
            pass
        for df in (self.att_df, self.res_df, self.acc_df):
            m = df[df["name"] == place_name]
            if not m.empty:
                return (float(m.iloc[0]["lat"]), float(m.iloc[0]["lon"]))
        return None

    def compute_transports(
        self,
        start_name: str,
        end_name: str,
        start_time: str,
        people: int,
        preferred_mode: str = "metro",
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Compute official ChinaTravel-exact intracity transport segments and arrival minute."""
        if start_name == end_name:
            return [], _time_to_min(start_time)

        c1 = self.get_coord(start_name)
        c2 = self.get_coord(end_name)
        dist_km = _haversine_km(c1[0], c1[1], c2[0], c2[1]) if (c1 and c2) else 5.0

        # Decide mode order respecting user preference and physical distance
        if preferred_mode == "walk":
            mode_order = ["walk", "metro", "taxi"]
        elif preferred_mode == "taxi":
            mode_order = ["taxi", "metro", "walk"]
        elif preferred_mode == "metro":
            mode_order = ["walk", "metro", "taxi"] if dist_km < 0.8 else ["metro", "taxi", "walk"]
        else:
            if dist_km < 1.0:
                mode_order = ["walk", "taxi", "metro"]
            elif dist_km < 15.0:
                mode_order = ["metro", "taxi", "walk"]
            else:
                mode_order = ["taxi", "metro", "walk"]

        for mode in mode_order:
            try:
                with self._lock:
                    raw = self.transport.goto("武汉", start_name, end_name, start_time, mode, verbose=False)
            except Exception:
                raw = None
            if not isinstance(raw, list) or not raw:
                continue
            segs: List[Dict[str, Any]] = []
            valid = True
            for seg in raw:
                m = seg["mode"]
                unit_price = round(float(seg["cost"]), 2)
                if m == "walk":
                    item = {
                        "start": seg["start"],
                        "end": seg["end"],
                        "mode": "walk",
                        "start_time": seg["start_time"],
                        "end_time": seg["end_time"],
                        "price": 0.0,
                        "cost": 0.0,
                        "distance": round(float(seg["distance"]), 2),
                    }
                elif m == "metro":
                    item = {
                        "start": seg["start"],
                        "end": seg["end"],
                        "mode": "metro",
                        "start_time": seg["start_time"],
                        "end_time": seg["end_time"],
                        "price": unit_price,
                        "tickets": people,
                        "cost": round(unit_price * people, 2),
                        "distance": round(float(seg["distance"]), 2),
                    }
                elif m == "taxi":
                    cars = max(1, math.ceil(people / 4))
                    item = {
                        "start": seg["start"],
                        "end": seg["end"],
                        "mode": "taxi",
                        "start_time": seg["start_time"],
                        "end_time": seg["end_time"],
                        "price": unit_price,
                        "cars": cars,
                        "cost": round(unit_price * cars, 2),
                        "distance": round(float(seg["distance"]), 2),
                    }
                else:
                    valid = False
                    break
                segs.append(item)
            if valid and segs:
                arr_min = _time_to_min(segs[-1]["end_time"])
                if arr_min < _time_to_min(start_time):
                    arr_min += 24 * 60
                return segs, arr_min

        return [], _time_to_min(start_time) + 30


# =============================================================================
# METHOD 1: Pure-LLM Direct Baseline (Qwen-Plus without our RAG / Verifier)
# =============================================================================

def run_pure_llm_baseline(
    client: OpenAI,
    sb: WuhanSandboxContext,
    query: Dict[str, Any],
) -> Dict[str, Any]:
    """Single-shot Qwen-Plus given raw Wuhan sandbox snippets and ChinaTravel JSON schema."""
    start_city = query["start_city"]
    days = query["days"]
    people = query["people_number"]

    # Give compact candidate slice from sandbox (same info a simple LLM prompt gets)
    trains_go = sb.intercity.select(start_city, "武汉", "train")
    trains_back = sb.intercity.select("武汉", start_city, "train")
    flights_go = sb.intercity.select(start_city, "武汉", "airplane")
    flights_back = sb.intercity.select("武汉", start_city, "airplane")

    def _df_brief(df, cols, n=8):
        if df is None or len(df) == 0:
            return []
        return df[cols].head(n).to_dict(orient="records")

    context = {
        "trains_go": _df_brief(trains_go, ["TrainID", "From", "To", "BeginTime", "EndTime", "Cost"], 6),
        "trains_back": _df_brief(trains_back, ["TrainID", "From", "To", "BeginTime", "EndTime", "Cost"], 6),
        "flights_go": _df_brief(flights_go, ["FlightID", "From", "To", "BeginTime", "EndTime", "Cost"], 4),
        "flights_back": _df_brief(flights_back, ["FlightID", "From", "To", "BeginTime", "EndTime", "Cost"], 4),
        "attractions_sample": _df_brief(sb.att_df, ["name", "type", "price", "opentime", "endtime"], 18),
        "restaurants_sample": _df_brief(sb.res_df, ["name", "cuisine", "price", "opentime", "endtime"], 18),
        "hotels_sample": _df_brief(sb.acc_df, ["name", "featurehoteltype", "price", "numbed"], 10),
    }

    prompt = f"""请为以下中国旅行需求生成一个严格符合 ChinaTravel JSON Schema 的武汉行程（只输出合法 JSON 对象，不要 markdown 解释）。

用户需求：{query['nature_language']}
出发地：{start_city}，目的地：武汉，人数：{people}，天数：{days}。

候选武汉沙盒数据（必须使用真实名称和价格）：
{json.dumps(context, ensure_ascii=False)}

JSON 格式要求：
{{
  "people_number": {people},
  "start_city": "{start_city}",
  "target_city": "武汉",
  "itinerary": [
    {{
      "day": 1,
      "activities": [
        {{"type": "train", "TrainID": "...", "start": "...", "end": "...", "start_time": "HH:MM", "end_time": "HH:MM", "price": 100, "tickets": {people}, "cost": {100*people}, "transports": []}},
        {{"type": "attraction", "position": "...", "start_time": "HH:MM", "end_time": "HH:MM", "price": 0, "tickets": {people}, "cost": 0, "transports": [{{"start":"...","end":"...","mode":"taxi","start_time":"HH:MM","end_time":"HH:MM","price":20,"cars":1,"cost":20,"distance":5.0}}]}},
        {{"type": "lunch", "position": "...", "start_time": "12:00", "end_time": "13:00", "price": 50, "cost": {50*people}, "transports": [...]}},
        {{"type": "accommodation", "position": "...", "start_time": "21:00", "end_time": "23:59", "price": 300, "room_type": 2, "rooms": 1, "cost": 300, "transports": [...]}}
      ]
    }}
  ]
}}
注意：最后一天最后一个活动必须是返回 {start_city} 的 train 或 airplane；午餐在 11:00-14:00，晚餐在 17:00-20:00。"""

    resp = client.chat.completions.create(
        model="qwen-plus",
        temperature=0.0,
        max_tokens=2500,
        messages=[
            {"role": "system", "content": "你是旅行规划助手，只输出严格 JSON。"},
            {"role": "user", "content": prompt},
        ],
    )
    raw = resp.choices[0].message.content or "{}"
    try:
        parsed = json_repair.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


# =============================================================================
# METHOD 2: Wuhan City Agent (LocalHybridRAG + Intent Parser + Deterministic Verifier & Auto-Repair)
# =============================================================================

def _extract_constraints_blind(
    client: OpenAI,
    sb: WuhanSandboxContext,
    query: Dict[str, Any],
    rag_hints: List[str],
) -> Dict[str, Any]:
    """Extract structured constraints strictly from natural language + our Wuhan RAG (NO oracle access)."""
    nl = query["nature_language"]

    extract_prompt = f"""请从下面用户的中文武汉旅行需求中，提取结构化规划约束，仅输出 JSON 对象（不要任何多余文字）。

用户原话：{nl}
武汉本地知识库参考：{json.dumps(rag_hints, ensure_ascii=False)}

沙盒合法景点类型列表：{json.dumps(sb.att_types, ensure_ascii=False)}
沙盒合法餐厅菜系列表：{json.dumps(sb.res_cuisines, ensure_ascii=False)}
沙盒合法酒店特色类型列表：{json.dumps(sb.acc_features, ensure_ascii=False)}

请严格输出以下 JSON 字段：
{{
  "budget_limit": number 或 null (若用户明确提到预算金额如“预算3000元/预算在9000元”，填数字；“预算比较少”未给具体数字填 null 并设 low_budget=true),
  "low_budget": boolean,
  "intercity_mode": "train" | "airplane" | "any" (用户提到“火车/高铁/动车”选 "train"，提到“飞机/航班”选 "airplane"，否则 "any"),
  "innercity_mode": "metro" | "taxi" | "walk" | "any" (用户提到“主要使用地铁/地铁出行”选 "metro"，提到“打车”选 "taxi"，否则 "any"),
  "required_attraction_names": [字符串数组，用户明确点名要去的武汉景点名，如 "黄鹤楼"、"武汉大学"、"东湖"],
  "required_attraction_types": [从上述合法景点类型列表中选：如“历史/历史古迹/有历史的区域”->"历史古迹"；“景色好/自然风光”->"自然风光"；“博物馆”->"博物馆/纪念馆"；“大学”->"大学校园"],
  "required_cuisines": [从上述合法餐厅菜系列表中选：如“本地美食/当地美食/湖北菜/本地人常吃的特色菜”->"湖北菜"；“火锅”->"火锅"；“小吃”->"小吃"],
  "required_hotel_features": [从上述合法酒店特色类型列表中选，如未明确提酒店特色则 []],
  "preferred_hotel_anchor": 字符串或 null (如“珞珈山附近居住”->"珞珈山"),
  "rooms": integer 或 null (用户明确说“开一间/两间房”时填数字，否则 null),
  "room_type": 1 | 2 | null (用户明确说“单床房/单人房/大床房”填 1；“双床房/标准间”填 2；未提及填 null)
}}"""

    resp = client.chat.completions.create(
        model="qwen-plus",
        temperature=0.0,
        max_tokens=800,
        messages=[
            {"role": "system", "content": "你是严谨的旅行约束解析器，只输出合法 JSON。"},
            {"role": "user", "content": extract_prompt},
        ],
    )
    raw = resp.choices[0].message.content or "{}"
    try:
        parsed = json_repair.loads(raw)
        if not isinstance(parsed, dict):
            parsed = {}
    except Exception:
        parsed = {}

    # Deterministic regex safety-net for explicit Chinese numbers/keywords
    if parsed.get("budget_limit") is None:
        m = re.search(r"预算[大约在为左右约]*\s*(\d{3,6})\s*(?:元|人民币|块)?", nl)
        if m:
            parsed["budget_limit"] = int(m.group(1))
    if parsed.get("intercity_mode") in (None, "", "any"):
        if any(k in nl for k in ("火车", "高铁", "动车")):
            parsed["intercity_mode"] = "train"
        elif any(k in nl for k in ("飞机", "航班", "直飞")):
            parsed["intercity_mode"] = "airplane"
    if parsed.get("innercity_mode") in (None, "", "any"):
        if "地铁" in nl:
            parsed["innercity_mode"] = "metro"
        elif "打车" in nl:
            parsed["innercity_mode"] = "taxi"
    if any(k in nl for k in ("当地美食", "本地美食", "特色美食", "特色菜", "湖北菜")):
        cuis = list(parsed.get("required_cuisines") or [])
        if "湖北菜" not in cuis:
            cuis.append("湖北菜")
        parsed["required_cuisines"] = cuis
    if "火锅" in nl:
        cuis = list(parsed.get("required_cuisines") or [])
        if "火锅" not in cuis:
            cuis.append("火锅")
        parsed["required_cuisines"] = cuis
    if any(k in nl for k in ("历史", "古迹")):
        atypes = list(parsed.get("required_attraction_types") or [])
        if "历史古迹" not in atypes:
            atypes.append("历史古迹")
        parsed["required_attraction_types"] = atypes
    if any(k in nl for k in ("自然风光", "景色好", "风景")):
        atypes = list(parsed.get("required_attraction_types") or [])
        if "自然风光" not in atypes:
            atypes.append("自然风光")
        parsed["required_attraction_types"] = atypes

    # Explicit room count / type regex guard
    cn_num = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4}
    m_room = re.search(r"开([一两二三四\d])间", nl)
    if m_room and not parsed.get("rooms"):
        tok = m_room.group(1)
        parsed["rooms"] = int(tok) if tok.isdigit() else cn_num.get(tok, 1)
    if not parsed.get("room_type"):
        if any(k in nl for k in ("双床房", "双人间", "标间")):
            parsed["room_type"] = 2
        elif any(k in nl for k in ("单床房", "单人房", "大床房")):
            parsed["room_type"] = 1

    return parsed


def _pick_intercity(
    sb: WuhanSandboxContext,
    origin: str,
    dest: str,
    mode_pref: str,
    *,
    is_return: bool,
    prefer_cheap: bool,
) -> Optional[Dict[str, Any]]:
    modes = ["train"] if mode_pref == "train" else ["airplane"] if mode_pref == "airplane" else ["train", "airplane"]
    candidates: List[Tuple[float, str, Dict[str, Any]]] = []
    for m in modes:
        df = sb.intercity.select(origin, dest, m)
        if df is None or len(df) == 0:
            continue
        for _, row in df.iterrows():
            bt = str(row["BeginTime"])
            et = str(row["EndTime"])
            if "次日" in et or "次日" in bt:
                continue  # keep same-day arrival for clean day chronology
            bmin = _time_to_min(bt)
            emin = _time_to_min(et)
            if emin <= bmin:
                continue
            cost = float(row["Cost"])
            # For outbound: prefer morning arrival <= 13:30; for return: prefer afternoon/evening departure >= 15:00
            if not is_return:
                time_penalty = 0 if emin <= 13 * 60 + 30 else (emin - 13 * 60) * 2
            else:
                time_penalty = 0 if (15 * 60 <= bmin <= 21 * 60 + 30) else abs(bmin - 18 * 60) * 2
            score = (cost * 2.5 if prefer_cheap else cost * 0.4) + time_penalty
            rec = row.to_dict()
            rec["_mode"] = m
            candidates.append((score, m, rec))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][2]


def _pick_hotel(
    sb: WuhanSandboxContext,
    people: int,
    constraints: Dict[str, Any],
    *,
    prefer_cheap: bool,
) -> Tuple[Dict[str, Any], int, int]:
    df = sb.acc_df.copy()
    req_room_type = constraints.get("room_type")
    req_rooms = constraints.get("rooms")
    req_feats = [f for f in (constraints.get("required_hotel_features") or []) if f in sb.acc_features]

    if req_room_type in (1, 2):
        sub = df[df["numbed"] == req_room_type]
        if not sub.empty:
            df = sub
    if req_feats:
        sub = df[df["featurehoteltype"].isin(req_feats)]
        if not sub.empty:
            df = sub

    anchor = constraints.get("preferred_hotel_anchor")
    anchor_coord = sb.get_coord(anchor) if anchor else None

    scored = []
    for _, row in df.iterrows():
        price = float(row["price"])
        dist_pen = 0.0
        if anchor_coord:
            dist_pen = _haversine_km(anchor_coord[0], anchor_coord[1], float(row["lat"]), float(row["lon"])) * 40
        score = (price if prefer_cheap else abs(price - 320)) + dist_pen
        scored.append((score, row.to_dict()))
    scored.sort(key=lambda x: x[0])
    hotel = scored[0][1]
    room_type = int(hotel["numbed"])
    if req_rooms:
        rooms = int(req_rooms)
    else:
        rooms = max(1, math.ceil(people / max(1, room_type)))
    return hotel, room_type, rooms


def _match_attraction_by_name(sb: WuhanSandboxContext, target_name: str) -> Optional[Dict[str, Any]]:
    exact = sb.att_df[sb.att_df["name"] == target_name]
    if not exact.empty:
        return exact.iloc[0].to_dict()
    contains = sb.att_df[sb.att_df["name"].str.contains(re.escape(target_name), na=False)]
    if not contains.empty:
        return contains.iloc[0].to_dict()
    return None


def _build_grounded_plan(
    sb: WuhanSandboxContext,
    query: Dict[str, Any],
    constraints: Dict[str, Any],
    *,
    prefer_cheap: bool = False,
) -> Dict[str, Any]:
    """Assemble a 100% sandbox-grounded, chronologically valid, spatially clustered Wuhan itinerary."""
    start_city = query["start_city"]
    days = query["days"]
    people = query["people_number"]
    intercity_mode = constraints.get("intercity_mode") or "any"
    innercity_mode = constraints.get("innercity_mode") or "any"
    if prefer_cheap and innercity_mode == "any":
        innercity_mode = "metro"

    go_ic = _pick_intercity(sb, start_city, "武汉", intercity_mode, is_return=False, prefer_cheap=prefer_cheap)
    back_ic = _pick_intercity(sb, "武汉", start_city, intercity_mode, is_return=True, prefer_cheap=prefer_cheap)
    hotel, room_type, rooms = _pick_hotel(sb, people, constraints, prefer_cheap=prefer_cheap)
    hotel_coord = (float(hotel["lat"]), float(hotel["lon"]))

    # Build prioritized attraction queue (named -> required types -> popular nearby)
    selected_atts: List[Dict[str, Any]] = []
    used_att_names: set[str] = set()

    def _add_att(row_dict: Dict[str, Any]) -> None:
        nm = row_dict["name"]
        if nm in used_att_names:
            return
        used_att_names.add(nm)
        selected_atts.append(row_dict)

    for nm in constraints.get("required_attraction_names") or []:
        m = _match_attraction_by_name(sb, str(nm))
        if m:
            _add_att(m)

    for atype in constraints.get("required_attraction_types") or []:
        sub = sb.att_df[sb.att_df["type"] == atype]
        if sub.empty:
            continue
        sub_rows = sub.to_dict(orient="records")
        sub_rows.sort(
            key=lambda r: (
                float(r["price"]) if prefer_cheap else 0.0,
                _haversine_km(hotel_coord[0], hotel_coord[1], float(r["lat"]), float(r["lon"])),
            )
        )
        for r in sub_rows[:2]:
            _add_att(r)

    # Fill remaining attraction slots with geographically close, valid-hours attractions
    all_atts = sb.att_df.to_dict(orient="records")
    all_atts.sort(
        key=lambda r: (
            (float(r["price"]) * 3.0 if prefer_cheap else 0.0)
            + _haversine_km(hotel_coord[0], hotel_coord[1], float(r["lat"]), float(r["lon"]))
        )
    )
    need_atts = max(days * 2 + 2, 6)
    for r in all_atts:
        if len(selected_atts) >= need_atts:
            break
        o, c = _end_min_with_wrap(r["opentime"], r["endtime"])
        if c - o >= 180 and o <= 10 * 60:
            _add_att(r)

    # Build prioritized restaurant queue (filtered by our Wuhan RAG non-meal blacklist!)
    selected_res: List[Dict[str, Any]] = []
    used_res_names: set[str] = set()

    def _add_res(row_dict: Dict[str, Any]) -> None:
        nm = row_dict["name"]
        if nm in used_res_names or nm in sb.non_meal_blacklist:
            return
        used_res_names.add(nm)
        selected_res.append(row_dict)

    for cuisine in constraints.get("required_cuisines") or []:
        sub = sb.res_df[sb.res_df["cuisine"] == cuisine]
        if sub.empty:
            continue
        sub_rows = sub.to_dict(orient="records")
        sub_rows.sort(
            key=lambda r: (
                (float(r["price"]) * 2.5 if prefer_cheap else 0.0)
                + _haversine_km(hotel_coord[0], hotel_coord[1], float(r["lat"]), float(r["lon"]))
            )
        )
        for r in sub_rows[:3]:
            _add_res(r)

    all_res = sb.res_df.to_dict(orient="records")
    all_res.sort(
        key=lambda r: (
            (float(r["price"]) * 3.0 if prefer_cheap else 0.0)
            + _haversine_km(hotel_coord[0], hotel_coord[1], float(r["lat"]), float(r["lon"]))
        )
    )
    need_res = max(days * 2 + 4, 8)
    for r in all_res:
        if len(selected_res) >= need_res:
            break
        _add_res(r)

    att_cursor = 0
    res_cursor = 0

    def _pop_open_att(cur_min: int, cur_pos: str) -> Optional[Dict[str, Any]]:
        nonlocal att_cursor
        for i in range(att_cursor, len(selected_atts)):
            cand = selected_atts[i]
            o, c = _end_min_with_wrap(cand["opentime"], cand["endtime"])
            # Ensure we can visit for at least 60 min within open hours
            if cur_min + 25 <= c - 60 and o <= cur_min + 90:
                selected_atts[att_cursor], selected_atts[i] = selected_atts[i], selected_atts[att_cursor]
                chosen = selected_atts[att_cursor]
                att_cursor += 1
                return chosen
        return None

    def _pop_open_res(win_start: int, win_end: int) -> Optional[Dict[str, Any]]:
        nonlocal res_cursor
        for i in range(res_cursor, len(selected_res)):
            cand = selected_res[i]
            o, c = _end_min_with_wrap(cand["opentime"], cand["endtime"])
            if o <= win_start and c >= win_end:
                selected_res[res_cursor], selected_res[i] = selected_res[i], selected_res[res_cursor]
                chosen = selected_res[res_cursor]
                res_cursor += 1
                return chosen
        return None

    itinerary: List[Dict[str, Any]] = []
    cur_pos: Optional[str] = None

    for day_idx in range(days):
        day_num = day_idx + 1
        is_first = day_idx == 0
        is_last = day_idx == days - 1
        acts: List[Dict[str, Any]] = []

        if is_first and go_ic is not None:
            m = go_ic["_mode"]
            price = float(go_ic["Cost"])
            ic_act: Dict[str, Any] = {
                "type": m,
                "start": go_ic["From"],
                "end": go_ic["To"],
                "start_time": go_ic["BeginTime"],
                "end_time": go_ic["EndTime"],
                "price": price,
                "tickets": people,
                "cost": round(price * people, 2),
                "transports": [],
            }
            if m == "train":
                ic_act["TrainID"] = str(go_ic["TrainID"])
            else:
                ic_act["FlightID"] = str(go_ic["FlightID"])
            acts.append(ic_act)
            cur_pos = go_ic["To"]
            cur_min = _time_to_min(go_ic["EndTime"])
        else:
            cur_min = 9 * 60  # start at 09:00 from hotel

        back_limit = _time_to_min(back_ic["BeginTime"]) - 75 if (is_last and back_ic is not None) else 20 * 60 + 30

        # Morning attraction (if before 11:15)
        if cur_min <= 10 * 60 + 45 and cur_min + 110 <= back_limit:
            att = _pop_open_att(cur_min, cur_pos or hotel["name"])
            if att:
                segs, arr = sb.compute_transports(cur_pos or hotel["name"], att["name"], _min_to_time(cur_min), people, innercity_mode)
                o, c = _end_min_with_wrap(att["opentime"], att["endtime"])
                st = max(arr, o)
                dur = min(90, max(60, c - st))
                et = min(st + dur, 11 * 60 + 45, back_limit - 30)
                if et > st + 20 and et <= c:
                    price = int(att["price"])
                    acts.append(
                        {
                            "type": "attraction",
                            "position": att["name"],
                            "start_time": _min_to_time(st),
                            "end_time": _min_to_time(et),
                            "price": price,
                            "tickets": people,
                            "cost": round(price * people, 2),
                            "transports": segs,
                        }
                    )
                    cur_pos = att["name"]
                    cur_min = et

        # Lunch (strictly inside [11:00, 14:00])
        if cur_min <= 13 * 60 and 13 * 60 <= back_limit:
            res = _pop_open_res(11 * 60 + 30, 13 * 60 + 30)
            if res:
                dep_min = max(cur_min, 11 * 60)
                segs, arr = sb.compute_transports(cur_pos or hotel["name"], res["name"], _min_to_time(dep_min), people, innercity_mode)
                o, c = _end_min_with_wrap(res["opentime"], res["endtime"])
                st = max(arr, 11 * 60 + 10, o)
                et = min(st + 50, 13 * 60 + 50, c, back_limit - 15)
                if et > st + 15 and st < 13 * 60 + 45:
                    price = float(res["price"])
                    acts.append(
                        {
                            "type": "lunch",
                            "position": res["name"],
                            "start_time": _min_to_time(st),
                            "end_time": _min_to_time(et),
                            "price": price,
                            "cost": round(price * people, 2),
                            "transports": segs,
                        }
                    )
                    cur_pos = res["name"]
                    cur_min = et

        # Afternoon attraction
        if cur_min + 90 <= min(17 * 60 + 15, back_limit):
            att = _pop_open_att(cur_min, cur_pos or hotel["name"])
            if att:
                segs, arr = sb.compute_transports(cur_pos or hotel["name"], att["name"], _min_to_time(cur_min), people, innercity_mode)
                o, c = _end_min_with_wrap(att["opentime"], att["endtime"])
                st = max(arr, o)
                et = min(st + 90, c, 17 * 60 + 30, back_limit - 15)
                if et > st + 20 and et <= c:
                    price = int(att["price"])
                    acts.append(
                        {
                            "type": "attraction",
                            "position": att["name"],
                            "start_time": _min_to_time(st),
                            "end_time": _min_to_time(et),
                            "price": price,
                            "tickets": people,
                            "cost": round(price * people, 2),
                            "transports": segs,
                        }
                    )
                    cur_pos = att["name"]
                    cur_min = et

        # Dinner (strictly inside [17:00, 20:00])
        if cur_min <= 18 * 60 + 45 and 18 * 60 + 30 <= back_limit:
            res = _pop_open_res(17 * 60 + 30, 19 * 60 + 30)
            if res:
                dep_min = max(cur_min, 17 * 60)
                segs, arr = sb.compute_transports(cur_pos or hotel["name"], res["name"], _min_to_time(dep_min), people, innercity_mode)
                o, c = _end_min_with_wrap(res["opentime"], res["endtime"])
                st = max(arr, 17 * 60 + 10, o)
                et = min(st + 55, 19 * 60 + 50, c, back_limit - 15)
                if et > st + 15 and st < 19 * 60 + 40:
                    price = float(res["price"])
                    acts.append(
                        {
                            "type": "dinner",
                            "position": res["name"],
                            "start_time": _min_to_time(st),
                            "end_time": _min_to_time(et),
                            "price": price,
                            "cost": round(price * people, 2),
                            "transports": segs,
                        }
                    )
                    cur_pos = res["name"]
                    cur_min = et

        # End of day: hotel (for non-last days) OR return intercity transport (for last day)
        if not is_last:
            segs, arr = sb.compute_transports(cur_pos or hotel["name"], hotel["name"], _min_to_time(cur_min), people, innercity_mode)
            st = max(arr, cur_min)
            if st >= 23 * 60 + 40:
                st = 23 * 60 + 30
            price = float(hotel["price"])
            acts.append(
                {
                    "type": "accommodation",
                    "position": hotel["name"],
                    "start_time": _min_to_time(st),
                    "end_time": "23:59",
                    "price": price,
                    "room_type": room_type,
                    "rooms": rooms,
                    "cost": round(price * rooms, 2),
                    "transports": segs,
                }
            )
            cur_pos = hotel["name"]
        elif back_ic is not None:
            m = back_ic["_mode"]
            bmin = _time_to_min(back_ic["BeginTime"])
            dep_for_station = min(cur_min, max(cur_min, bmin - 60))
            segs, arr = sb.compute_transports(cur_pos or hotel["name"], back_ic["From"], _min_to_time(dep_for_station), people, innercity_mode)
            # If transit arrives after train departure, backtrack departure cleanly
            if arr > bmin and segs:
                transit_dur = arr - dep_for_station
                adj_dep = max(cur_min, bmin - transit_dur - 5)
                segs, arr = sb.compute_transports(cur_pos or hotel["name"], back_ic["From"], _min_to_time(adj_dep), people, innercity_mode)
            price = float(back_ic["Cost"])
            ic_back: Dict[str, Any] = {
                "type": m,
                "start": back_ic["From"],
                "end": back_ic["To"],
                "start_time": back_ic["BeginTime"],
                "end_time": back_ic["EndTime"],
                "price": price,
                "tickets": people,
                "cost": round(price * people, 2),
                "transports": segs,
            }
            if m == "train":
                ic_back["TrainID"] = str(back_ic["TrainID"])
            else:
                ic_back["FlightID"] = str(back_ic["FlightID"])
            acts.append(ic_back)

        itinerary.append({"day": day_num, "activities": acts})

    return {
        "people_number": people,
        "start_city": start_city,
        "target_city": "武汉",
        "itinerary": itinerary,
    }


def _total_plan_cost(plan: Dict[str, Any]) -> float:
    total = 0.0
    for day in plan.get("itinerary", []):
        for act in day.get("activities", []):
            total += float(act.get("cost") or 0.0)
            for seg in act.get("transports", []):
                total += float(seg.get("cost") or 0.0)
    return round(total, 2)


def run_wuhan_city_agent(
    client: OpenAI,
    sb: WuhanSandboxContext,
    query: Dict[str, Any],
    rag_hints: List[str],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Run our Wuhan City Agent (RAG + Blind Constraint Extraction + Grounded Assembly + Auto-Repair)."""
    constraints = _extract_constraints_blind(client, sb, query, rag_hints)
    prefer_cheap = bool(constraints.get("low_budget"))
    plan = _build_grounded_plan(sb, query, constraints, prefer_cheap=prefer_cheap)
    repaired = False

    # Auto-repair loop: if explicit budget is exceeded, rebuild with economy mode (cheaper train/hotel/metro/free parks)
    budget = constraints.get("budget_limit")
    if isinstance(budget, (int, float)) and budget > 0:
        cost = _total_plan_cost(plan)
        if cost > budget:
            plan_cheap = _build_grounded_plan(sb, query, constraints, prefer_cheap=True)
            if _total_plan_cost(plan_cheap) < cost:
                plan = plan_cheap
                repaired = True

    meta = {
        "extracted_constraints": constraints,
        "total_cost": _total_plan_cost(plan),
        "budget_repaired": repaired,
    }
    return plan, meta


def evaluate_method_official(
    method_name: str,
    query_index: List[str],
    query_data: Dict[str, Dict[str, Any]],
    plans: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Run 100% unmodified official ChinaTravel evaluators."""
    schema = load_json_file(str(CHINATRAVEL_ROOT / "chinatravel/evaluation/output_schema.json"))
    schema_rate, schema_df, schema_pass_id = evaluate_schema_constraints(query_index, plans, schema=schema)
    macro_comm, micro_comm, comm_df, comm_pass_id = evaluate_commonsense_constraints(
        query_index, query_data, plans, verbose=False, lang="zh"
    )
    env_pass_id = [uid for uid in comm_pass_id if uid in schema_pass_id]
    (
        macro_logi,
        micro_logi,
        cond_macro_logi,
        cond_micro_logi,
        logi_df,
        logi_pass_id,
    ) = evaluate_hard_constraints_v2(
        query_index, query_data, plans, env_pass_id, verbose=False, lang="zh"
    )

    # Per-case breakdown
    per_case = []
    for idx_i, uid in enumerate(query_index):
        comm_fail_cols = [
            col for col in comm_df.columns[1:] if int(comm_df.loc[idx_i, col]) != 0
        ]
        per_case.append(
            {
                "uid": uid,
                "split": query_data[uid]["split_source"],
                "route": f"{query_data[uid]['start_city']}->{query_data[uid]['target_city']} ({query_data[uid]['days']}天{query_data[uid]['people_number']}人)",
                "schema_pass": uid in schema_pass_id,
                "commonsense_pass": uid in comm_pass_id,
                "commonsense_failed_cols": comm_fail_cols,
                "hard_dsl_pass": uid in logi_pass_id,
                "final_pass": (uid in env_pass_id) and (uid in logi_pass_id),
            }
        )

    return {
        "method": method_name,
        "total_queries": len(query_index),
        "schema_pass_rate_pct": round(float(schema_rate), 2),
        "commonsense_micro_pct": round(float(micro_comm), 2),
        "commonsense_macro_pct": round(float(macro_comm), 2),
        "env_pass_count": len(env_pass_id),
        "hard_dsl_micro_pct": round(float(micro_logi), 2),
        "hard_dsl_macro_pct": round(float(macro_logi), 2),
        "conditional_micro_pct": round(float(cond_micro_logi), 2),
        "conditional_macro_final_pass_pct": round(float(cond_macro_logi), 2),
        "per_case": per_case,
    }


def main() -> None:
    t0 = time.time()
    api_key = _load_dashscope_key()
    client = OpenAI(
        api_key=api_key,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        timeout=60.0,
        max_retries=1,
    )

    print("Loading ChinaTravel Wuhan Chinese benchmark split (9 human + 6 medium = 15 queries)...", flush=True)
    query_index, query_data = load_wuhan_chinatravel_queries(include_human=9, include_medium=6)
    sb = WuhanSandboxContext()

    baseline_plans: Dict[str, Dict[str, Any]] = {}
    agent_plans: Dict[str, Dict[str, Any]] = {}
    agent_meta: Dict[str, Dict[str, Any]] = {}

    # Pre-fetch our real 5-table Wuhan LocalHybridRAG hints on main thread (sqlite3 thread-safe)
    rag_hints_by_uid: Dict[str, List[str]] = {}
    for uid in query_index:
        nl_q = query_data[uid]["nature_language"]
        mentioned = sb.rag.extract_mentioned_places(nl_q, city="武汉市", limit=4)
        zone_res = sb.rag.explore_spatial_zone(query=nl_q, city="武汉市", limit=4)
        hints = [f"{p.get('name')}({p.get('category')}, 门票¥{p.get('ticketPrice', 0)})" for p in mentioned]
        for p in (zone_res.get("items") or [])[:3]:
            hints.append(f"{p.get('name')}({p.get('category')}, 门票¥{p.get('ticketPrice', 0)})")
        rag_hints_by_uid[uid] = hints[:6]

    print(f"Running Pure-LLM Baseline & Wuhan City Agent on {len(query_index)} Wuhan queries (workers=3)...", flush=True)

    def _run_one(uid: str) -> Tuple[str, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        q = query_data[uid]
        try:
            b_plan = run_pure_llm_baseline(client, sb, q)
        except Exception as exc:
            print(f"  [baseline error] {uid}: {exc}", flush=True)
            b_plan = {}
        try:
            a_plan, a_meta = run_wuhan_city_agent(client, sb, q, rag_hints_by_uid[uid])
        except Exception as exc:
            print(f"  [agent error] {uid}: {exc}", flush=True)
            a_plan, a_meta = {}, {"error": str(exc), "total_cost": 0}
        return uid, b_plan, a_plan, a_meta

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(_run_one, uid) for uid in query_index]
        for done_i, fut in enumerate(as_completed(futs), 1):
            uid, b_plan, a_plan, a_meta = fut.result()
            baseline_plans[uid] = b_plan
            agent_plans[uid] = a_plan
            agent_meta[uid] = a_meta
            print(f"  [{done_i}/{len(query_index)}] {uid} ({query_data[uid]['split_source']}) done | baseline_days={len(b_plan.get('itinerary', []))} | agent_days={len(a_plan.get('itinerary', []))} cost=¥{a_meta.get('total_cost', 0)}", flush=True)

    print("\nRunning UNMODIFIED official ChinaTravel evaluators...")
    baseline_res = evaluate_method_official("Pure-LLM Baseline (Qwen-Plus)", query_index, query_data, baseline_plans)
    agent_res = evaluate_method_official("Wuhan City Agent (RAG + Verifier)", query_index, query_data, agent_plans)

    # Also compute split-only breakdown (human 9 vs medium 6)
    human_ids = [uid for uid in query_index if query_data[uid]["split_source"] == "human"]
    medium_ids = [uid for uid in query_index if query_data[uid]["split_source"] == "medium"]

    report = {
        "benchmark": "LAMDA-NeSy/ChinaTravel (ICLR 2026 Official Chinese Wuhan Subset)",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_seconds": round(time.time() - t0, 2),
        "dataset": {
            "total": len(query_index),
            "human_wuhan": len(human_ids),
            "medium_wuhan": len(medium_ids),
            "oracle_leakage": False,
        },
        "results": {
            "pure_llm_baseline": baseline_res,
            "wuhan_city_agent": agent_res,
        },
        "human_only": {
            "pure_llm_baseline": evaluate_method_official("Pure-LLM Baseline (human)", human_ids, query_data, baseline_plans),
            "wuhan_city_agent": evaluate_method_official("Wuhan City Agent (human)", human_ids, query_data, agent_plans),
        },
        "medium_only": {
            "pure_llm_baseline": evaluate_method_official("Pure-LLM Baseline (medium)", medium_ids, query_data, baseline_plans),
            "wuhan_city_agent": evaluate_method_official("Wuhan City Agent (medium)", medium_ids, query_data, agent_plans),
        },
        "agent_meta": agent_meta,
    }

    out_path = THIS_FILE.parent / "chinatravel_wuhan_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved official benchmark report to {out_path}")

    for label, res in [("Pure-LLM Baseline", baseline_res), ("Wuhan City Agent ", agent_res)]:
        print(
            f"\n[{label}] "
            f"Schema={res['schema_pass_rate_pct']}% | "
            f"Commonsense Micro={res['commonsense_micro_pct']}% Macro={res['commonsense_macro_pct']}% | "
            f"Hard DSL Micro={res['hard_dsl_micro_pct']}% Macro={res['hard_dsl_macro_pct']}% | "
            f"Final Pass (Cond. Macro)={res['conditional_macro_final_pass_pct']}%"
        )


if __name__ == "__main__":
    main()
