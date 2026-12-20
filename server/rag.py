"""5-Table Spatial-Temporal Hybrid RAG Engine for Wuhan City Agent (v3).

Powered by real open-source data (`LAMDA-NeSy/ChinaTravel-Sandbox`, CC-BY-4.0:
334 Wuhan attractions, 457 restaurants with signature dishes, 368 hotels) layered
underneath 2026 official verified venue rules (`server/data/wuhan_knowledge.json`).

Tables stored in a single cross-platform SQLite database (`server/rag_knowledge.db`):
1. `places_fact`        — Structured entity truth table (ticket/avg price, open hours,
                          closed weekdays, recommended dwell minutes, reservation policy,
                          Wuhan 6 functional zones, suburb flag, sub-type/cuisine,
                          signature dishes/features, dining tier, source tier, verified_at).
2. `place_relations`    — Lightweight spatial/transit/corridor graph edges (SAME_ZONE_CORRIDOR,
                          SUBWAY_LINK, NEARBY_DINING, AVOID_SAME_DAY).
3. `knowledge_chunks`   — Unstructured guides, policies, transit notices & projected entity
   + `chunks_fts`         chunks paired with FTS5 Chinese-bigram BM25 + DashScope
                          `text-embedding-v3` 512-dim float32 vectors fused via RRF +
                          source-tier / temporal / zone reranking.
4. `user_memory_items`  — Cross-session semantic episodic memory (`preference`, `avoid`, `trip_note`).
5. `retrieval_feedback` — Implicit user corrections (`delete_stop`, `edit_price`, `replace_stop`)
                          used to downrank repeatedly removed venues.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("travel.rag")

CHINATRAVEL_WUHAN_FILE = Path(__file__).resolve().parent / "data" / "chinatravel_wuhan.json"
DEFAULT_KNOWLEDGE_FILE = Path(__file__).resolve().parent / "data" / "wuhan_knowledge.json"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "rag_knowledge.db"
DEFAULT_EMBEDDING_MODEL = "text-embedding-v3"
DEFAULT_EMBEDDING_DIM = 512
SCHEMA_VERSION = 3
_RRF_K = 60
_BRANCH_SUFFIX_RE = re.compile(r"[\(（][^\)）]*[\)）]")

ZONE_LABELS = {
    "wuchang_core": "武昌古城",
    "east_lake": "东湖文博",
    "hankou_historic": "汉口江岸",
    "hanyang_river": "汉阳江滩",
    "optics_valley": "光谷高新",
    "suburb_huangpi": "黄陂远郊",
    "suburb_other": "远郊片区",
}

_SOURCE_TIER_PRIORITY = {
    "official": 4,
    "curated": 3,
    "benchmark": 2,
    "ugc": 1,
}

_SOURCE_TIER_MULTIPLIER = {
    "official": 1.18,
    "benchmark": 1.08,
    "curated": 1.05,
    "ugc": 1.0,
}

_SUBURB_DISTRICTS = {"黄陂区", "新洲区", "江夏区", "蔡甸区", "汉南区", "东西湖区"}
_SUBURB_NAME_RE = re.compile(r"木兰|黄陂|新洲|问津|花博汇|野村谷|紫薇都市|凤娃古寨|金龙水寨|清凉寨|锦里沟|盘龙城|梁子湖")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_iso() -> str:
    return date.today().isoformat()


def _metres(a: tuple[float, float], b: tuple[float, float]) -> int:
    lon = (b[0] - a[0]) * math.cos(math.radians((a[1] + b[1]) / 2))
    return round(111_195 * math.sqrt(lon * lon + (b[1] - a[1]) ** 2))


def tokenize_for_fts(text: str) -> str:
    """Tokenize mixed Chinese/English text into space-separated Chinese bigrams + ASCII words."""
    raw = (text or "").lower()
    tokens: list[str] = []
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i:i + 2])
    tokens.extend(re.findall(r"[a-z0-9]{2,}", raw))
    return " ".join(tokens)


def _fts_query(text: str) -> str:
    toks = list(dict.fromkeys(tokenize_for_fts(text).split()))
    if not toks:
        return ""
    return " OR ".join(f'"{t}"' for t in toks[:32])


def _normalize_name(name: str) -> str:
    cleaned = _BRANCH_SUFFIX_RE.sub("", name or "")
    return re.sub(r"[\s·•\-_]+", "", cleaned).lower()


def _pack_vector(vec: list[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        vec = [x / norm for x in vec]
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_vector(blob: bytes) -> tuple[float, ...]:
    count = len(blob) // 4
    return struct.unpack(f"<{count}f", blob)


def _dot(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _content_hash(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _stable_id(prefix: str, *parts: str) -> str:
    return f"{prefix}-" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def infer_wuhan_zone(
    district: str = "",
    lng: float | None = None,
    lat: float | None = None,
    name: str = "",
) -> tuple[str, bool]:
    """Classify any Wuhan POI into one of 6 functional travel zones + suburb flag."""
    d = (district or "").strip()
    n = (name or "").strip()
    if d == "黄陂区" or _SUBURB_NAME_RE.search(n):
        return ("suburb_huangpi" if (d == "黄陂区" or "木兰" in n or "盘龙城" in n) else "suburb_other"), True
    if d in _SUBURB_DISTRICTS:
        return "suburb_other", True
    if d == "汉阳区" or any(k in n for k in ("汉阳", "归元", "晴川阁", "古琴台", "琴台", "龟山")):
        return "hanyang_river", False
    if d in {"江岸区", "江汉区", "硚口区"} or any(k in n for k in ("汉口", "江汉路", "黎黄陂", "巴公", "咸安坊", "古德寺", "詹天佑")):
        return "hankou_historic", False
    if any(k in n for k in ("光谷", "湖北省科技馆", "东湖高新")):
        return "optics_valley", False
    if any(k in n for k in ("东湖", "湖北省博物馆", "湖北省美术馆", "武汉大学", "磨山", "植物园", "欢乐谷")):
        return "east_lake", False
    if lng is not None and lat is not None:
        if lat > 30.72 or lat < 30.38 or lng < 114.12 or lng > 114.56:
            return ("suburb_huangpi" if lat > 30.72 else "suburb_other"), True
        if lng >= 114.44:
            return "optics_valley", False
        if lng >= 114.345 and 30.52 <= lat <= 30.61:
            return "east_lake", False
        if lng <= 114.285 and lat <= 30.568:
            return "hanyang_river", False
        if lat >= 30.572 and lng <= 114.335:
            return "hankou_historic", False
    if d in {"武昌区", "青山区", "洪山区"}:
        return ("east_lake" if d == "洪山区" and (lng or 0) >= 114.35 else "wuchang_core"), False
    return "wuchang_core", False


def _season_for_date(iso_date: str | None) -> str | None:
    if not iso_date:
        return None
    try:
        month = int(iso_date.split("-")[1])
    except (IndexError, ValueError):
        return None
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "autumn"
    return "winter"


async def fetch_embeddings(
    client: httpx.AsyncClient,
    texts: list[str],
    *,
    api_key: str | None = None,
    api_base: str | None = None,
    model: str | None = None,
    dimensions: int = DEFAULT_EMBEDDING_DIM,
    concurrency: int = 5,
) -> list[list[float]] | None:
    """Call DashScope OpenAI-compatible embeddings API in concurrent batches of 10."""
    if not texts:
        return []
    key = api_key if api_key is not None else (os.getenv("DASHSCOPE_API_KEY") or os.getenv("QWEN_API_KEY") or "")
    if not key:
        return None
    base = (api_base or os.getenv("QWEN_API_BASE") or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    emb_model = model or os.getenv("RAG_EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
    batch_size = 10
    batches = [
        (idx, [t[:2000] for t in texts[start:start + batch_size]])
        for idx, start in enumerate(range(0, len(texts), batch_size))
    ]
    sem = asyncio.Semaphore(max(1, concurrency))

    async def run_batch(batch_idx: int, batch_texts: list[str]):
        async with sem:
            for attempt in range(3):
                try:
                    resp = await client.post(
                        f"{base}/embeddings",
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": emb_model, "input": batch_texts, "dimensions": dimensions},
                        timeout=25,
                    )
                    if resp.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    data = sorted(resp.json()["data"], key=lambda item: item["index"])
                    return batch_idx, [item["embedding"] for item in data]
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                    if attempt < 2:
                        await asyncio.sleep(0.4 * (attempt + 1))
                        continue
                    raise exc
        raise RuntimeError("Embedding batch exhausted retries")

    try:
        completed = await asyncio.gather(*(run_batch(i, b) for i, b in batches))
        completed.sort(key=lambda pair: pair[0])
        return [vec for _, vecs in completed for vec in vecs]
    except Exception as exc:
        logger.warning("RAG embedding call failed; falling back to BM25 keyword mode: %r", exc)
        return None


class LocalHybridRAG:
    """5-Table Spatial-Temporal Hybrid RAG Engine backed by SQLite."""

    def __init__(self, db_path: str | Path | None = None, knowledge_files: list[Path] | None = None):
        env_db = os.getenv("TRAVEL_RAG_DB")
        self.db_path = str(db_path if db_path is not None else (env_db or DEFAULT_DB_PATH))
        self.knowledge_files = list(knowledge_files) if knowledge_files is not None else self._default_files()
        self.embedding_model = os.getenv("RAG_EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
        self.embedding_dim = int(os.getenv("RAG_EMBEDDING_DIM") or DEFAULT_EMBEDDING_DIM)
        self._lock = threading.RLock()
        self._conn = self._open_db()
        self._synced_once = False
        # Fast read caches rebuilt from SQLite tables
        self._exact_place_index: dict[tuple[str, str], dict[str, Any]] = {}
        self._places_by_city: dict[str, list[dict[str, Any]]] = {}
        self._non_meal_keywords: list[str] = []
        self._recommended_dining_keywords: list[str] = []
        self._negative_feedback_counts: dict[str, int] = {}

    def _default_files(self) -> list[Path]:
        # Load ChinaTravel real benchmark base FIRST, then official verified rules on top!
        files = []
        if CHINATRAVEL_WUHAN_FILE.exists():
            files.append(CHINATRAVEL_WUHAN_FILE)
        if DEFAULT_KNOWLEDGE_FILE.exists():
            files.append(DEFAULT_KNOWLEDGE_FILE)
        extra = os.getenv("TRAVEL_GUIDE_FILE")
        if extra:
            extra_path = Path(extra)
            if extra_path.exists():
                files.append(extra_path)
        return files

    def _open_db(self) -> sqlite3.Connection:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with self._lock:
            conn.execute("PRAGMA journal_mode=WAL;")
            ver = conn.execute("PRAGMA user_version;").fetchone()[0]
            if ver < SCHEMA_VERSION:
                for tbl in ("chunks", "chunks_fts", "knowledge_chunks", "places_fact", "place_relations"):
                    conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS places_fact (
                    id TEXT PRIMARY KEY,
                    city TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL,
                    category TEXT NOT NULL,
                    sub_type TEXT NOT NULL DEFAULT '',
                    district TEXT NOT NULL DEFAULT '',
                    zone TEXT NOT NULL DEFAULT '',
                    is_suburb INTEGER NOT NULL DEFAULT 0,
                    lng REAL,
                    lat REAL,
                    venue TEXT NOT NULL DEFAULT 'unknown',
                    ticket_price REAL,
                    open_hours TEXT NOT NULL DEFAULT '',
                    closed_weekdays_json TEXT NOT NULL DEFAULT '[]',
                    last_admission_mins INTEGER,
                    recommend_duration_mins INTEGER,
                    reservation_policy TEXT NOT NULL DEFAULT 'unknown',
                    dining_tier TEXT NOT NULL DEFAULT 'normal',
                    signature_items TEXT NOT NULL DEFAULT '',
                    source_tier TEXT NOT NULL DEFAULT 'curated',
                    source_url TEXT NOT NULL DEFAULT '',
                    verified_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT,
                    summary TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_places_city_zone ON places_fact (city, zone, category);

                CREATE TABLE IF NOT EXISTS place_relations (
                    src_id TEXT NOT NULL,
                    dst_id TEXT NOT NULL,
                    relation_type TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    note TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (src_id, dst_id, relation_type)
                );

                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id TEXT PRIMARY KEY,
                    parent_doc_id TEXT NOT NULL,
                    poi_id TEXT,
                    city TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    zone TEXT NOT NULL DEFAULT '',
                    season TEXT NOT NULL DEFAULT 'all',
                    audience_json TEXT NOT NULL DEFAULT '[]',
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source_tier TEXT NOT NULL DEFAULT 'curated',
                    source_url TEXT NOT NULL DEFAULT '',
                    verified_at TEXT NOT NULL DEFAULT '',
                    effective_start TEXT,
                    effective_end TEXT,
                    content_hash TEXT NOT NULL,
                    embedding BLOB,
                    embedding_model TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_city_domain_zone ON knowledge_chunks (city, domain, zone);

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    id UNINDEXED,
                    city UNINDEXED,
                    domain UNINDEXED,
                    zone UNINDEXED,
                    title,
                    text,
                    tags
                );

                CREATE TABLE IF NOT EXISTS user_memory_items (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    city TEXT NOT NULL DEFAULT '武汉市',
                    kind TEXT NOT NULL DEFAULT 'preference',
                    content TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'stable',
                    thread_id TEXT NOT NULL DEFAULT '',
                    expires_at TEXT,
                    embedding BLOB,
                    embedding_model TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memory_user_city ON user_memory_items (user_id, city);

                CREATE TABLE IF NOT EXISTS retrieval_feedback (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    city TEXT NOT NULL DEFAULT '武汉市',
                    poi_id TEXT NOT NULL DEFAULT '',
                    poi_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_feedback_poi ON retrieval_feedback (city, poi_name, action);
                """
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            conn.commit()
        # Non-destructive column upgrade for existing DB files without dropping embeddings
        existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(user_memory_items)").fetchall()}
        if "scope" not in existing_cols:
            conn.execute("ALTER TABLE user_memory_items ADD COLUMN scope TEXT NOT NULL DEFAULT 'stable';")
        if "thread_id" not in existing_cols:
            conn.execute("ALTER TABLE user_memory_items ADD COLUMN thread_id TEXT NOT NULL DEFAULT '';")
        if "expires_at" not in existing_cols:
            conn.execute("ALTER TABLE user_memory_items ADD COLUMN expires_at TEXT;")
        conn.commit()
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _merge_place_entries(self, primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
        """Merge higher-priority official row with missing structured fields from benchmark row."""
        merged = dict(primary)
        for key in ("subType", "recommendDurationMins", "signatureItems", "openHours", "lng", "lat", "district"):
            if not merged.get(key) and secondary.get(key):
                merged[key] = secondary[key]
        if merged.get("ticketPrice") is None and secondary.get("ticketPrice") is not None:
            merged["ticketPrice"] = secondary["ticketPrice"]
        if merged.get("venue") == "unknown" and secondary.get("venue") not in (None, "", "unknown"):
            merged["venue"] = secondary["venue"]
        return merged

    def _rebuild_caches(self) -> None:
        places_by_city: dict[str, list[dict[str, Any]]] = {}
        exact_index: dict[tuple[str, str], dict[str, Any]] = {}
        non_meal: list[str] = []
        recommended: list[str] = []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM places_fact").fetchall()
            fb_rows = self._conn.execute(
                "SELECT poi_name, COUNT(*) AS cnt FROM retrieval_feedback "
                "WHERE action IN ('delete_stop', 'replace_stop') GROUP BY poi_name"
            ).fetchall()

        # Sort by source_tier priority descending so `official` beats `benchmark`
        sorted_rows = sorted(rows, key=lambda r: -_SOURCE_TIER_PRIORITY.get(r["source_tier"], 0))
        for row in sorted_rows:
            aliases = json.loads(row["aliases_json"] or "[]")
            is_rule_row = row["id"].startswith("wh-dining-")
            if is_rule_row and row["dining_tier"] == "non_meal":
                non_meal.extend(a.strip().lower() for a in aliases if isinstance(a, str) and a.strip())
                continue
            if is_rule_row and row["dining_tier"] == "recommended":
                recommended.extend(a.strip().lower() for a in aliases if isinstance(a, str) and a.strip())
                continue

            city_key = row["city"].removesuffix("市")
            norm_aliases = list(dict.fromkeys(
                _normalize_name(a) for a in [row["canonical_name"], *aliases] if isinstance(a, str) and a.strip()
            ))
            entry = {
                "id": row["id"],
                "canonicalName": row["canonical_name"],
                "normAliases": norm_aliases,
                "category": row["category"],
                "subType": row["sub_type"],
                "district": row["district"],
                "zone": row["zone"],
                "zoneLabel": ZONE_LABELS.get(row["zone"], row["zone"]),
                "isSuburb": bool(row["is_suburb"]),
                "lng": row["lng"],
                "lat": row["lat"],
                "venue": row["venue"],
                "ticketPrice": row["ticket_price"],
                "openHours": row["open_hours"],
                "closedWeekdays": json.loads(row["closed_weekdays_json"] or "[]"),
                "lastAdmissionMins": row["last_admission_mins"],
                "recommendDurationMins": row["recommend_duration_mins"],
                "reservationPolicy": row["reservation_policy"],
                "reservationRequired": row["reservation_policy"] == "required_ahead",
                "diningTier": row["dining_tier"],
                "signatureItems": row["signature_items"],
                "sourceTier": row["source_tier"],
                "sourceUrl": row["source_url"],
                "verifiedAt": row["verified_at"],
                "expiresAt": row["expires_at"],
                "summary": row["summary"],
            }
            places_by_city.setdefault(city_key, []).append(entry)
            for alias in norm_aliases:
                key = (city_key, alias)
                if key not in exact_index:
                    exact_index[key] = entry
                else:
                    # Merge missing fields from lower-priority benchmark row into higher-priority official row
                    exact_index[key] = self._merge_place_entries(exact_index[key], entry)

        self._places_by_city = places_by_city
        self._exact_place_index = exact_index
        self._non_meal_keywords = list(dict.fromkeys(non_meal))
        self._recommended_dining_keywords = list(dict.fromkeys(recommended))
        self._negative_feedback_counts = {_normalize_name(r["poi_name"]): r["cnt"] for r in fb_rows if r["poi_name"]}

    def _load_bundle_from_files(self) -> tuple[list[dict], list[dict], list[dict]]:
        places: list[dict] = []
        relations: list[dict] = []
        chunks: list[dict] = []
        for path in self.knowledge_files:
            try:
                if not path.exists() or path.stat().st_size > 20_000_000:
                    continue
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("Failed to load RAG file %s: %r", path, exc)
                continue
            if isinstance(raw, dict):
                places.extend(p for p in (raw.get("places") or []) if isinstance(p, dict))
                relations.extend(r for r in (raw.get("relations") or []) if isinstance(r, dict))
                chunks.extend(c for c in (raw.get("chunks") or []) if isinstance(c, dict))
            elif isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict):
                        chunks.append(item)
        return places, relations, chunks

    def _place_to_chunk(self, p: dict[str, Any]) -> dict[str, Any] | None:
        """Project a structured `places_fact` row into a searchable semantic chunk."""
        summary = str(p.get("summary") or "").strip()
        name = str(p.get("canonicalName") or "").strip()
        if not name or not summary:
            return None
        zone = str(p.get("zone") or "")
        zone_label = ZONE_LABELS.get(zone, zone)
        sub_type = str(p.get("subType") or "")
        price = p.get("ticketPrice")
        cat = p.get("category") or "attraction"
        if cat == "attraction":
            price_str = "免费" if price == 0 else (f"门票 {price:g} 元" if price is not None else "")
        elif cat == "food":
            price_str = f"人均 {price:g} 元" if price is not None and price > 0 else ""
        else:
            price_str = f"{price:g} 元/晚" if price is not None and price > 0 else ""
        bits = [b for b in (zone_label, sub_type, price_str) if b]
        title = f"{name}（{' · '.join(bits[:2])}）" if bits else name
        aliases = [str(a) for a in (p.get("aliases") or []) if str(a).strip()]
        tags = list(dict.fromkeys([t for t in (name, zone_label, sub_type, str(p.get("district") or ""), *aliases[:6]) if t]))
        domain = "dining" if cat == "food" else ("hotel" if cat == "hotel" else "attraction")
        return {
            "id": f"chunk-{p['id']}",
            "parentDocId": p["id"],
            "poiId": p["id"],
            "city": str(p.get("city") or "武汉市"),
            "domain": domain,
            "zone": zone,
            "season": "all",
            "audience": [],
            "title": title[:120],
            "text": summary[:2000],
            "tags": tags,
            "sourceTier": str(p.get("sourceTier") or "curated"),
            "sourceUrl": str(p.get("sourceUrl") or ""),
            "verifiedAt": str(p.get("verifiedAt") or ""),
            "effectiveStart": None,
            "effectiveEnd": p.get("expiresAt"),
        }

    def _normalise_chunk(self, item: dict[str, Any]) -> dict[str, Any] | None:
        city = str(item.get("city") or "武汉市").strip()
        title = str(item.get("title") or "").strip()[:120]
        text = str(item.get("text") or "").strip()[:2000]
        if not title or not text:
            return None
        url = str(item.get("sourceUrl") or item.get("url") or "").strip()[:500]
        if url and not url.startswith("https://"):
            url = ""
        domain = str(item.get("domain") or item.get("category") or "guide").strip()[:30]
        zone = str(item.get("zone") or "").strip()[:40]
        season = str(item.get("season") or "all").strip()[:20]
        audience = [str(a).strip()[:24] for a in (item.get("audience") or []) if str(a).strip()][:10]
        tags = [str(t).strip()[:30] for t in (item.get("tags") or []) if str(t).strip()][:20]
        source_tier = str(item.get("sourceTier") or "curated")
        if source_tier not in _SOURCE_TIER_MULTIPLIER:
            source_tier = "curated"
        verified_at = str(item.get("verifiedAt") or "")[:20]
        doc_id = str(item.get("id") or _stable_id("chunk", city, title, url))[:80]
        parent_id = str(item.get("parentDocId") or doc_id)[:80]
        poi_id = str(item.get("poiId") or "")[:80] or None
        zone_label = ZONE_LABELS.get(zone, zone or "全市")
        embed_text = f"[城市:{city} | 片区:{zone_label} | 领域:{domain}] {title}\n{text}\n关键词：{'、'.join(tags)}"
        return {
            "id": doc_id,
            "parentDocId": parent_id,
            "poiId": poi_id,
            "city": city,
            "domain": domain,
            "zone": zone,
            "season": season,
            "audience": audience,
            "title": title,
            "text": text,
            "tags": tags,
            "sourceTier": source_tier,
            "sourceUrl": url,
            "verifiedAt": verified_at,
            "effectiveStart": item.get("effectiveStart") or None,
            "effectiveEnd": item.get("effectiveEnd") or None,
            "contentHash": _content_hash(embed_text, source_tier, str(item.get("effectiveEnd") or "")),
            "embedText": embed_text,
        }

    def _upsert_places_and_relations_sync(self, places: list[dict], relations: list[dict]) -> tuple[int, int]:
        now = _utc_now()
        p_count = 0
        r_count = 0
        with self._lock:
            for raw in places:
                name = str(raw.get("canonicalName") or raw.get("name") or "").strip()
                if not name:
                    continue
                city = str(raw.get("city") or "武汉市").strip()
                pid = str(raw.get("id") or _stable_id("poi", city, name))[:80]
                district = str(raw.get("district") or "").strip()[:40]
                lng = raw.get("lng")
                lat = raw.get("lat")
                zone = str(raw.get("zone") or "").strip()
                is_suburb = raw.get("isSuburb")
                if not zone and raw.get("category", "attraction") == "attraction":
                    inferred_zone, inferred_suburb = infer_wuhan_zone(district, lng, lat, name)
                    zone = inferred_zone
                    if is_suburb is None:
                        is_suburb = inferred_suburb
                aliases = [str(a).strip() for a in (raw.get("aliases") or [name]) if str(a).strip()]
                url = str(raw.get("sourceUrl") or raw.get("url") or "").strip()[:500]
                if url and not url.startswith("https://"):
                    url = ""
                self._conn.execute(
                    """
                    INSERT INTO places_fact (
                        id, city, canonical_name, aliases_json, category, sub_type, district, zone, is_suburb,
                        lng, lat, venue, ticket_price, open_hours, closed_weekdays_json, last_admission_mins,
                        recommend_duration_mins, reservation_policy, dining_tier, signature_items,
                        source_tier, source_url, verified_at, expires_at, summary, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        city=excluded.city, canonical_name=excluded.canonical_name, aliases_json=excluded.aliases_json,
                        category=excluded.category, sub_type=excluded.sub_type, district=excluded.district,
                        zone=excluded.zone, is_suburb=excluded.is_suburb, lng=excluded.lng, lat=excluded.lat,
                        venue=excluded.venue, ticket_price=excluded.ticket_price, open_hours=excluded.open_hours,
                        closed_weekdays_json=excluded.closed_weekdays_json,
                        last_admission_mins=excluded.last_admission_mins,
                        recommend_duration_mins=excluded.recommend_duration_mins,
                        reservation_policy=excluded.reservation_policy, dining_tier=excluded.dining_tier,
                        signature_items=excluded.signature_items, source_tier=excluded.source_tier,
                        source_url=excluded.source_url, verified_at=excluded.verified_at,
                        expires_at=excluded.expires_at, summary=excluded.summary, updated_at=excluded.updated_at
                    """,
                    (
                        pid, city, name[:120], json.dumps(aliases, ensure_ascii=False),
                        str(raw.get("category") or "attraction")[:24], str(raw.get("subType") or "")[:40],
                        district, zone[:40], 1 if is_suburb else 0, lng, lat,
                        str(raw.get("venue") or "unknown")[:20], raw.get("ticketPrice"),
                        str(raw.get("openHours") or "")[:240], json.dumps(raw.get("closedWeekdays") or []),
                        raw.get("lastAdmissionMins"), raw.get("recommendDurationMins"),
                        str(raw.get("reservationPolicy") or "unknown")[:24],
                        str(raw.get("diningTier") or "normal")[:24],
                        str(raw.get("signatureItems") or "")[:240],
                        str(raw.get("sourceTier") or "curated")[:20], url,
                        str(raw.get("verifiedAt") or "")[:20], raw.get("expiresAt"),
                        str(raw.get("summary") or "")[:400], now,
                    ),
                )
                p_count += 1
            for rel in relations:
                src = str(rel.get("src") or rel.get("srcId") or "").strip()[:80]
                dst = str(rel.get("dst") or rel.get("dstId") or "").strip()[:80]
                rtype = str(rel.get("type") or rel.get("relationType") or "").strip()[:40]
                if not (src and dst and rtype):
                    continue
                self._conn.execute(
                    """
                    INSERT INTO place_relations (src_id, dst_id, relation_type, weight, note)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(src_id, dst_id, relation_type) DO UPDATE SET
                        weight=excluded.weight, note=excluded.note
                    """,
                    (src, dst, rtype, float(rel.get("weight", 1.0)), str(rel.get("note") or "")[:200]),
                )
                r_count += 1
            self._conn.commit()
        return p_count, r_count

    async def ingest_bundle(
        self,
        *,
        places: list[dict] | None = None,
        relations: list[dict] | None = None,
        chunks: list[dict] | None = None,
        client: httpx.AsyncClient | None = None,
        embed_fn=fetch_embeddings,
        force_embed: bool = False,
    ) -> dict[str, int]:
        """Incrementally upsert places_fact, place_relations, and knowledge_chunks."""
        places_list = places or []
        relations_list = relations or []
        p_count, r_count = self._upsert_places_and_relations_sync(places_list, relations_list)

        all_chunks = list(chunks or [])
        for p in places_list:
            projected = self._place_to_chunk(p)
            if projected:
                all_chunks.append(projected)

        normalised = [c for item in all_chunks if (c := self._normalise_chunk(item)) is not None]
        if not normalised:
            self._rebuild_caches()
            return {"places": p_count, "relations": r_count, "chunksTotal": 0, "upserted": 0, "embedded": 0}

        with self._lock:
            existing = {
                row["id"]: (row["content_hash"], row["embedding"] is not None, row["embedding_model"])
                for row in self._conn.execute(
                    "SELECT id, content_hash, embedding, embedding_model FROM knowledge_chunks"
                ).fetchall()
            }

        to_upsert: list[dict[str, Any]] = []
        to_embed: list[dict[str, Any]] = []
        for rec in normalised:
            prev = existing.get(rec["id"])
            changed = prev is None or prev[0] != rec["contentHash"]
            needs_emb = force_embed or changed or not prev[1] or prev[2] != self.embedding_model
            if changed:
                to_upsert.append(rec)
            if needs_emb:
                to_embed.append(rec)

        emb_map: dict[str, bytes] = {}
        if to_embed and client is not None:
            vectors = await embed_fn(
                client, [r["embedText"] for r in to_embed], model=self.embedding_model, dimensions=self.embedding_dim
            )
            if vectors and len(vectors) == len(to_embed):
                for rec, vec in zip(to_embed, vectors):
                    emb_map[rec["id"]] = _pack_vector(vec)

        now = _utc_now()
        with self._lock:
            for rec in normalised:
                prev = existing.get(rec["id"])
                emb_blob = emb_map.get(rec["id"])
                changed = prev is None or prev[0] != rec["contentHash"]
                if not changed and emb_blob is None:
                    continue
                if changed:
                    self._conn.execute(
                        """
                        INSERT INTO knowledge_chunks (
                            id, parent_doc_id, poi_id, city, domain, zone, season, audience_json,
                            title, text, tags_json, source_tier, source_url, verified_at,
                            effective_start, effective_end, content_hash, embedding, embedding_model, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            parent_doc_id=excluded.parent_doc_id, poi_id=excluded.poi_id,
                            city=excluded.city, domain=excluded.domain, zone=excluded.zone,
                            season=excluded.season, audience_json=excluded.audience_json,
                            title=excluded.title, text=excluded.text, tags_json=excluded.tags_json,
                            source_tier=excluded.source_tier, source_url=excluded.source_url,
                            verified_at=excluded.verified_at, effective_start=excluded.effective_start,
                            effective_end=excluded.effective_end, content_hash=excluded.content_hash,
                            embedding=COALESCE(excluded.embedding, knowledge_chunks.embedding),
                            embedding_model=CASE WHEN excluded.embedding IS NOT NULL
                                THEN excluded.embedding_model ELSE knowledge_chunks.embedding_model END,
                            updated_at=excluded.updated_at
                        """,
                        (
                            rec["id"], rec["parentDocId"], rec["poiId"], rec["city"], rec["domain"],
                            rec["zone"], rec["season"], json.dumps(rec["audience"], ensure_ascii=False),
                            rec["title"], rec["text"], json.dumps(rec["tags"], ensure_ascii=False),
                            rec["sourceTier"], rec["sourceUrl"], rec["verifiedAt"],
                            rec["effectiveStart"], rec["effectiveEnd"], rec["contentHash"],
                            emb_blob, self.embedding_model if emb_blob else None, now,
                        ),
                    )
                    self._conn.execute("DELETE FROM chunks_fts WHERE id = ?", (rec["id"],))
                    self._conn.execute(
                        "INSERT INTO chunks_fts (id, city, domain, zone, title, text, tags) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            rec["id"], rec["city"].removesuffix("市"), rec["domain"], rec["zone"],
                            tokenize_for_fts(rec["title"]),
                            tokenize_for_fts(rec["text"]),
                            tokenize_for_fts(" ".join([*rec["tags"], ZONE_LABELS.get(rec["zone"], "")])),
                        ),
                    )
                elif emb_blob is not None:
                    self._conn.execute(
                        "UPDATE knowledge_chunks SET embedding = ?, embedding_model = ?, updated_at = ? WHERE id = ?",
                        (emb_blob, self.embedding_model, now, rec["id"]),
                    )
            self._conn.commit()
        self._rebuild_caches()
        return {
            "places": p_count,
            "relations": r_count,
            "chunksTotal": len(normalised),
            "upserted": len(to_upsert),
            "embedded": len(emb_map),
        }

    async def ingest_records(self, records: list[dict[str, Any]], client: httpx.AsyncClient | None = None, **kwargs):
        return await self.ingest_bundle(chunks=records, client=client, **kwargs)

    async def sync_files(self, client: httpx.AsyncClient | None = None, *, embed_fn=fetch_embeddings) -> dict[str, int]:
        places, relations, chunks = self._load_bundle_from_files()
        res = await self.ingest_bundle(places=places, relations=relations, chunks=chunks, client=client, embed_fn=embed_fn)
        self._synced_once = True
        return res

    def ensure_loaded_sync(self) -> None:
        if self._synced_once:
            return
        with self._lock:
            p_cnt = self._conn.execute("SELECT COUNT(*) FROM places_fact").fetchone()[0]
            c_cnt = self._conn.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()[0]
        if p_cnt == 0 or c_cnt == 0:
            places, relations, chunks = self._load_bundle_from_files()
            self._upsert_places_and_relations_sync(places, relations)
            all_chunks = list(chunks)
            for p in places:
                projected = self._place_to_chunk(p)
                if projected:
                    all_chunks.append(projected)
            normalised = [c for item in all_chunks if (c := self._normalise_chunk(item)) is not None]
            now = _utc_now()
            with self._lock:
                for rec in normalised:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO knowledge_chunks (
                            id, parent_doc_id, poi_id, city, domain, zone, season, audience_json,
                            title, text, tags_json, source_tier, source_url, verified_at,
                            effective_start, effective_end, content_hash, embedding, embedding_model, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                        """,
                        (
                            rec["id"], rec["parentDocId"], rec["poiId"], rec["city"], rec["domain"],
                            rec["zone"], rec["season"], json.dumps(rec["audience"], ensure_ascii=False),
                            rec["title"], rec["text"], json.dumps(rec["tags"], ensure_ascii=False),
                            rec["sourceTier"], rec["sourceUrl"], rec["verifiedAt"],
                            rec["effectiveStart"], rec["effectiveEnd"], rec["contentHash"], now,
                        ),
                    )
                    self._conn.execute("DELETE FROM chunks_fts WHERE id = ?", (rec["id"],))
                    self._conn.execute(
                        "INSERT INTO chunks_fts (id, city, domain, zone, title, text, tags) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            rec["id"], rec["city"].removesuffix("市"), rec["domain"], rec["zone"],
                            tokenize_for_fts(rec["title"]),
                            tokenize_for_fts(rec["text"]),
                            tokenize_for_fts(" ".join([*rec["tags"], ZONE_LABELS.get(rec["zone"], "")])),
                        ),
                    )
                self._conn.commit()
        self._rebuild_caches()
        self._synced_once = True

    def status(self) -> dict[str, Any]:
        self.ensure_loaded_sync()
        with self._lock:
            places_cnt = self._conn.execute("SELECT COUNT(*) FROM places_fact").fetchone()[0]
            rel_cnt = self._conn.execute("SELECT COUNT(*) FROM place_relations").fetchone()[0]
            chunks_cnt = self._conn.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()[0]
            emb_cnt = self._conn.execute("SELECT COUNT(*) FROM knowledge_chunks WHERE embedding IS NOT NULL").fetchone()[0]
            mem_cnt = self._conn.execute("SELECT COUNT(*) FROM user_memory_items").fetchone()[0]
            fb_cnt = self._conn.execute("SELECT COUNT(*) FROM retrieval_feedback").fetchone()[0]
            domains = {
                row["domain"]: row["cnt"]
                for row in self._conn.execute("SELECT domain, COUNT(*) AS cnt FROM knowledge_chunks GROUP BY domain").fetchall()
            }
            zones = {
                row["zone"]: row["cnt"]
                for row in self._conn.execute("SELECT zone, COUNT(*) AS cnt FROM places_fact WHERE zone != '' GROUP BY zone").fetchall()
            }
            tiers = {
                row["source_tier"]: row["cnt"]
                for row in self._conn.execute("SELECT source_tier, COUNT(*) AS cnt FROM places_fact GROUP BY source_tier").fetchall()
            }
            cats = {
                row["category"]: row["cnt"]
                for row in self._conn.execute("SELECT category, COUNT(*) AS cnt FROM places_fact GROUP BY category").fetchall()
            }
        return {
            "engine": "sqlite_5table_spatial_temporal_hybrid",
            "schemaVersion": SCHEMA_VERSION,
            "datasets": ["LAMDA-NeSy/ChinaTravel-Sandbox (CC-BY-4.0)", "Wuhan Official Verified Overrides (2026-12)"],
            "dbPath": self.db_path,
            "placesFactCount": places_cnt,
            "placesByCategory": cats,
            "placesBySourceTier": tiers,
            "relationsCount": rel_cnt,
            "totalChunks": chunks_cnt,
            "embeddedChunks": emb_cnt,
            "userMemoriesCount": mem_cnt,
            "feedbackCount": fb_cnt,
            "embeddingModel": self.embedding_model,
            "embeddingDim": self.embedding_dim,
            "domains": domains,
            "zones": zones,
        }

    def _is_temporally_valid(self, eff_start: str | None, eff_end: str | None, target_date: str | None) -> bool:
        check_day = target_date or _today_iso()
        if eff_start and check_day < eff_start:
            return False
        if eff_end and check_day > eff_end:
            return False
        return True

    def _bm25_search(self, query: str, city_key: str, domain: str | None, zone: str | None, limit: int = 30) -> list[str]:
        match_expr = _fts_query(query)
        if not match_expr:
            return []
        sql = "SELECT id, bm25(chunks_fts, 2.5, 1.0, 1.8) AS score FROM chunks_fts WHERE chunks_fts MATCH ? AND city = ?"
        params: list[Any] = [match_expr, city_key]
        if domain:
            sql += " AND domain = ?"
            params.append(domain)
        if zone:
            sql += " AND (zone = ? OR zone = '')"
            params.append(zone)
        sql += " ORDER BY score LIMIT ?"
        params.append(limit)
        with self._lock:
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return []
        return [row["id"] for row in rows]

    def _vector_search(
        self, query_vec: list[float], city_key: str, domain: str | None, zone: str | None,
        target_date: str | None, limit: int = 30
    ) -> list[tuple[str, float]]:
        norm = math.sqrt(sum(x * x for x in query_vec))
        if norm <= 0:
            return []
        q_norm = [x / norm for x in query_vec]
        sql = "SELECT id, city, zone, effective_start, effective_end, embedding FROM knowledge_chunks WHERE embedding IS NOT NULL"
        params: list[Any] = []
        if domain:
            sql += " AND domain = ?"
            params.append(domain)
        if zone:
            sql += " AND (zone = ? OR zone = '')"
            params.append(zone)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        scored: list[tuple[str, float]] = []
        for row in rows:
            if row["city"].removesuffix("市") != city_key:
                continue
            if not self._is_temporally_valid(row["effective_start"], row["effective_end"], target_date):
                continue
            sim = _dot(q_norm, _unpack_vector(row["embedding"]))
            scored.append((row["id"], sim))
        scored.sort(key=lambda item: -item[1])
        return scored[:limit]

    async def search(
        self,
        query: str,
        city: str = "武汉市",
        *,
        domain: str | None = None,
        category: str | None = None,
        zone: str | None = None,
        target_date: str | None = None,
        top_k: int = 5,
        client: httpx.AsyncClient | None = None,
        embed_fn=fetch_embeddings,
    ) -> list[dict[str, Any]]:
        """Spatial-Temporal Pre-filtered Hybrid BM25 + Vector Search with RRF + Source-Tier Rerank."""
        self.ensure_loaded_sync()
        eff_domain = domain or category
        city_key = (city or "武汉市").removesuffix("市")
        cleaned_query = (query or "").strip() or f"{city} 景点 美食 路线 预约"
        season = _season_for_date(target_date)

        bm25_ids = self._bm25_search(cleaned_query, city_key, eff_domain, zone, limit=max(25, top_k * 5))
        vec_hits: list[tuple[str, float]] = []
        mode = "keyword_only"

        if client is not None:
            with self._lock:
                has_emb = self._conn.execute("SELECT 1 FROM knowledge_chunks WHERE embedding IS NOT NULL LIMIT 1").fetchone() is not None
            if has_emb:
                vectors = await embed_fn(client, [cleaned_query], model=self.embedding_model, dimensions=self.embedding_dim)
                if vectors and len(vectors) == 1:
                    vec_hits = self._vector_search(
                        vectors[0], city_key, eff_domain, zone, target_date, limit=max(25, top_k * 5)
                    )
                    if vec_hits:
                        mode = "hybrid"

        bm25_ranks = {doc_id: rank for rank, doc_id in enumerate(bm25_ids, 1)}
        vec_ranks = {doc_id: rank for rank, (doc_id, _) in enumerate(vec_hits, 1)}
        vec_scores = dict(vec_hits)
        candidate_ids = list(set(bm25_ranks) | set(vec_ranks))

        if not candidate_ids:
            sql = "SELECT id FROM knowledge_chunks WHERE city LIKE ?"
            params: list[Any] = [f"{city_key}%"]
            if eff_domain:
                sql += " AND domain = ?"
                params.append(eff_domain)
            if zone:
                sql += " AND (zone = ? OR zone = '')"
                params.append(zone)
            sql += " LIMIT ?"
            params.append(top_k * 2)
            with self._lock:
                candidate_ids = [row["id"] for row in self._conn.execute(sql, params).fetchall()]

        if not candidate_ids:
            return []

        placeholders = ",".join("?" for _ in candidate_ids)
        with self._lock:
            rows = {
                row["id"]: row
                for row in self._conn.execute(
                    f"SELECT * FROM knowledge_chunks WHERE id IN ({placeholders})", candidate_ids
                ).fetchall()
            }

        ranked = []
        for doc_id in candidate_ids:
            row = rows.get(doc_id)
            if not row:
                continue
            if not self._is_temporally_valid(row["effective_start"], row["effective_end"], target_date):
                continue
            rrf = 0.0
            if doc_id in bm25_ranks:
                rrf += 1.0 / (_RRF_K + bm25_ranks[doc_id])
            if doc_id in vec_ranks:
                rrf += 1.2 / (_RRF_K + vec_ranks[doc_id])
            if rrf == 0.0:
                rrf = 0.005
            tier_mult = _SOURCE_TIER_MULTIPLIER.get(row["source_tier"], 1.0)
            season_mult = 1.08 if (season and row["season"] == season) else (
                0.75 if (season and row["season"] != "all" and row["season"] != season) else 1.0
            )
            zone_mult = 1.12 if (zone and row["zone"] == zone) else 1.0
            final_score = rrf * tier_mult * season_mult * zone_mult
            ranked.append((final_score, row))

        ranked.sort(key=lambda pair: -pair[0])
        results = []
        for score, row in ranked[:top_k]:
            doc_id = row["id"]
            results.append({
                "id": doc_id,
                "poiId": row["poi_id"],
                "title": row["title"][:120],
                "text": row["text"][:320],
                "url": row["source_url"][:500],
                "domain": row["domain"],
                "category": row["domain"],
                "zone": row["zone"],
                "zoneLabel": ZONE_LABELS.get(row["zone"], ""),
                "sourceTier": row["source_tier"],
                "verifiedAt": row["verified_at"],
                "tags": json.loads(row["tags_json"] or "[]"),
                "score": round(score, 5),
                "bm25Rank": bm25_ranks.get(doc_id),
                "vecScore": round(vec_scores[doc_id], 4) if doc_id in vec_scores else None,
                "mode": mode,
            })
        return results

    # --- Structured Entity, Spatial & Graph Queries (Table 1 & Table 2) ---

    def lookup_place_fact(self, name: str, city: str = "武汉市") -> dict[str, Any] | None:
        """Fast O(1) exact alias lookup + substring fallback against `places_fact`."""
        self.ensure_loaded_sync()
        city_key = (city or "武汉市").removesuffix("市")
        norm = _normalize_name(name)
        if not norm:
            return None
        exact = self._exact_place_index.get((city_key, norm))
        if exact is not None:
            stale = bool(exact.get("expiresAt") and _today_iso() > exact["expiresAt"])
            return {**exact, "stale": stale}
        for entry in self._places_by_city.get(city_key, []):
            for alias in entry["normAliases"]:
                if len(alias) >= 3 and (alias in norm or (len(norm) >= 4 and norm in alias)):
                    stale = bool(entry.get("expiresAt") and _today_iso() > entry["expiresAt"])
                    return {**entry, "stale": stale}
        return None

    def search_nearby_places(
        self,
        lng: float,
        lat: float,
        *,
        city: str = "武汉市",
        category: str = "food",
        radius_m: int = 2000,
        zone: str | None = None,
        query: str = "",
        exclude_non_meal: bool = True,
        exclude_suburb: bool = False,
        min_price: float | None = None,
        max_price: float | None = None,
        target_price: float | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Geospatial Haversine + price-band pre-filter over real `places_fact` entities."""
        self.ensure_loaded_sync()
        city_key = (city or "武汉市").removesuffix("市")
        anchor = (lng, lat)
        q_lower = (query or "").strip().lower()
        hits = []
        for entry in self._places_by_city.get(city_key, []):
            if category and entry["category"] != category:
                continue
            if zone and entry["zone"] != zone:
                continue
            if exclude_suburb and entry["isSuburb"]:
                continue
            if entry["lng"] is None or entry["lat"] is None:
                continue
            if exclude_non_meal and category == "food" and entry["diningTier"] == "non_meal":
                continue
            dist = _metres(anchor, (entry["lng"], entry["lat"]))
            if dist > radius_m:
                continue
            price = entry["ticketPrice"]
            if (min_price is not None or max_price is not None) and (price is None or price <= 0):
                continue
            if min_price is not None and price is not None and price < min_price:
                continue
            if max_price is not None and price is not None and price > max_price:
                continue
            if q_lower:
                hay = f"{entry['canonicalName']} {entry['subType']} {entry['signatureItems']} {entry['summary']}".lower()
                if q_lower not in hay:
                    continue
            bonus = 200 if entry["diningTier"] == "recommended" else 0
            fb_pen = self.negative_feedback_penalty(entry["canonicalName"])
            price_pen = abs(price - target_price) * 8 if (target_price is not None and price is not None) else 0
            hits.append((dist + price_pen + fb_pen - bonus, dist, entry))
        hits.sort(key=lambda item: item[0])
        return [
            {
                "id": e["id"],
                "name": e["canonicalName"],
                "category": e["category"],
                "subType": e["subType"],
                "zone": e["zone"],
                "zoneLabel": e["zoneLabel"],
                "isSuburb": e["isSuburb"],
                "gcj": [e["lng"], e["lat"]],
                "distanceM": dist,
                "price": e["ticketPrice"],
                "openHours": e["openHours"],
                "recommendDurationMins": e["recommendDurationMins"],
                "signatureItems": e["signatureItems"],
                "diningTier": e["diningTier"],
                "sourceTier": e["sourceTier"],
                "sourceUrl": e["sourceUrl"],
                "verifiedAt": e["verifiedAt"],
                "summary": e["summary"],
            }
            for _, dist, e in hits[:limit]
        ]

    def get_place_relations(self, poi_id: str) -> list[dict[str, Any]]:
        self.ensure_loaded_sync()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT r.src_id, r.dst_id, r.relation_type, r.weight, r.note,
                       p1.canonical_name AS src_name, p2.canonical_name AS dst_name
                FROM place_relations r
                LEFT JOIN places_fact p1 ON p1.id = r.src_id
                LEFT JOIN places_fact p2 ON p2.id = r.dst_id
                WHERE r.src_id = ? OR r.dst_id = ?
                """,
                (poi_id, poi_id),
            ).fetchall()
        return [
            {
                "srcId": row["src_id"],
                "srcName": row["src_name"] or row["src_id"],
                "dstId": row["dst_id"],
                "dstName": row["dst_name"] or row["dst_id"],
                "type": row["relation_type"],
                "weight": row["weight"],
                "note": row["note"],
            }
            for row in rows
        ]

    def is_known_non_meal(self, name: str, city: str = "武汉市") -> bool:
        self.ensure_loaded_sync()
        lowered = (name or "").lower()
        if any(kw in lowered for kw in self._non_meal_keywords):
            return True
        fact = self.lookup_place_fact(name, city)
        return bool(fact and fact.get("category") == "food" and fact.get("diningTier") == "non_meal")

    def is_recommended_dining(self, name: str, city: str = "武汉市") -> bool:
        self.ensure_loaded_sync()
        lowered = (name or "").lower()
        if any(kw in lowered for kw in self._recommended_dining_keywords):
            return True
        fact = self.lookup_place_fact(name, city)
        return bool(fact and fact.get("category") == "food" and fact.get("diningTier") == "recommended")

    def negative_feedback_penalty(self, name: str) -> int:
        self.ensure_loaded_sync()
        count = self._negative_feedback_counts.get(_normalize_name(name), 0)
        return min(count * 350, 1400)

    def extract_mentioned_places(
        self,
        text: str,
        *,
        city: str = "武汉市",
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Deterministically detect Wuhan places mentioned in free text for cross-agent grounding."""
        self.ensure_loaded_sync()
        raw = (text or "").strip()
        if not raw:
            return []
        norm_text = _normalize_name(raw)
        if not norm_text:
            return []
        city_key = (city or "武汉市").removesuffix("市")
        matches: list[tuple[int, int, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        for entry in self._places_by_city.get(city_key, []):
            if entry["id"] in seen_ids:
                continue
            best_len = 0
            for alias in entry["normAliases"]:
                if len(alias) >= 3 and alias in norm_text:
                    best_len = max(best_len, len(alias))
            if best_len:
                seen_ids.add(entry["id"])
                tier_rank = 2 if entry["sourceTier"] == "official" else (1 if entry["category"] == "attraction" else 0)
                matches.append((best_len, tier_rank, entry))
        matches.sort(key=lambda item: (-item[0], -item[1]))
        deduped: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for _, _, e in matches:
            cname = e["canonicalName"]
            if cname in seen_names:
                continue
            seen_names.add(cname)
            deduped.append({
                "id": e["id"],
                "name": cname,
                "category": e["category"],
                "zone": e["zone"],
                "zoneLabel": e["zoneLabel"],
                "isSuburb": e["isSuburb"],
                "gcj": [e["lng"], e["lat"]] if e["lng"] is not None and e["lat"] is not None else None,
                "ticketPrice": e["ticketPrice"],
                "closedWeekdays": e["closedWeekdays"],
                "reservationPolicy": e["reservationPolicy"],
                "openHours": e["openHours"],
                "signatureItems": e["signatureItems"],
                "sourceTier": e["sourceTier"],
                "sourceUrl": e["sourceUrl"],
                "summary": e["summary"],
            })
            if len(deduped) >= limit:
                break
        return deduped

    def explore_spatial_zone(
        self,
        *,
        zone: str | None = None,
        category: str | None = None,
        max_price: float | None = None,
        reservation_free_only: bool = False,
        query: str = "",
        city: str = "武汉市",
        limit: int = 8,
    ) -> dict[str, Any]:
        """Spatial zone & corridor exploration over `places_fact` + `place_relations` for Map Agent."""
        self.ensure_loaded_sync()
        city_key = (city or "武汉市").removesuffix("市")
        q_lower = (query or "").strip().lower()
        zone_map = {
            "武昌": "wuchang_core",
            "黄鹤楼": "wuchang_core",
            "户部巷": "wuchang_core",
            "东湖": "east_lake",
            "武大": "east_lake",
            "武汉大学": "east_lake",
            "省博": "east_lake",
            "汉口": "hankou_river",
            "江汉路": "hankou_river",
            "黎黄陂路": "hankou_river",
            "古德寺": "hankou_river",
            "汉阳": "hanyang_guishan",
            "归元寺": "hanyang_guishan",
            "晴川阁": "hanyang_guishan",
            "光谷": "optics_valley",
            "远郊": "suburb",
            "木兰": "suburb",
        }
        resolved_zone = zone
        if not resolved_zone and q_lower:
            for kw, zcode in zone_map.items():
                if kw in q_lower:
                    resolved_zone = zcode
                    break

        rows = []
        for e in self._places_by_city.get(city_key, []):
            if e["lng"] is None or e["lat"] is None:
                continue
            if resolved_zone and e["zone"] != resolved_zone:
                continue
            if category and e["category"] != category:
                continue
            if e["category"] == "food" and e["diningTier"] == "non_meal":
                continue
            if reservation_free_only and e["reservationPolicy"] == "required_ahead":
                continue
            if max_price is not None and e["ticketPrice"] is not None and e["ticketPrice"] > max_price:
                continue
            if q_lower and not resolved_zone:
                hay = f"{e['canonicalName']} {e['zoneLabel']} {e['subType']} {e['signatureItems']} {e['summary']}".lower()
                if q_lower not in hay:
                    continue
            score = (
                (3 if e["sourceTier"] == "official" else 1)
                + (2 if e["diningTier"] == "recommended" else 0)
                + (1 if e["category"] == "attraction" else 0)
            )
            rows.append((score, e))
        rows.sort(key=lambda item: (-item[0], item[1]["ticketPrice"] if item[1]["ticketPrice"] is not None else 9999))
        selected = [e for _, e in rows[:limit]]

        # Gather spatial corridor relations connecting selected places
        selected_ids = {e["id"] for e in selected}
        corridors: list[dict[str, Any]] = []
        seen_rel: set[tuple[str, str, str]] = set()
        for e in selected[:5]:
            for rel in self.get_place_relations(e["id"]):
                key = (rel["srcId"], rel["dstId"], rel["type"])
                if key in seen_rel:
                    continue
                if rel["srcId"] in selected_ids or rel["dstId"] in selected_ids:
                    seen_rel.add(key)
                    corridors.append(rel)

        # Zone summary counts
        zone_counts: dict[str, dict[str, Any]] = {}
        for e in self._places_by_city.get(city_key, []):
            z = e["zone"] or "other"
            bucket = zone_counts.setdefault(z, {"zone": z, "label": e["zoneLabel"] or z, "attractions": 0, "foods": 0, "hotels": 0})
            if e["category"] == "attraction":
                bucket["attractions"] += 1
            elif e["category"] == "food" and e["diningTier"] != "non_meal":
                bucket["foods"] += 1
            elif e["category"] == "hotel":
                bucket["hotels"] += 1

        return {
            "zone": resolved_zone,
            "count": len(selected),
            "places": [
                {
                    "id": e["id"],
                    "name": e["canonicalName"],
                    "category": e["category"],
                    "zone": e["zone"],
                    "zoneLabel": e["zoneLabel"],
                    "gcj": [e["lng"], e["lat"]],
                    "price": e["ticketPrice"],
                    "reservationPolicy": e["reservationPolicy"],
                    "closedWeekdays": e["closedWeekdays"],
                    "openHours": e["openHours"],
                    "signatureItems": e["signatureItems"],
                    "sourceTier": e["sourceTier"],
                    "summary": e["summary"],
                }
                for e in selected
            ],
            "corridors": corridors[:6],
            "zoneOverview": list(zone_counts.values()),
        }

    def sync_profile_memory(
        self,
        profile: dict[str, Any],
        *,
        user_id: str = "default",
        city: str = "武汉市",
    ) -> list[dict[str, Any]]:
        """Unify frontend profile settings (home/work/mode/places) into SQLite `user_memory_items`."""
        self.ensure_loaded_sync()
        if not isinstance(profile, dict):
            return []
        entries: list[tuple[str, str]] = []
        home = str(profile.get("home") or "").strip()
        work = str(profile.get("work") or "").strip()
        mode = str(profile.get("preferredMode") or "").strip()
        if home:
            entries.append(("profile:home", f"用户家庭住址：{home}"))
        if work:
            entries.append(("profile:work", f"用户公司/学校地址：{work}"))
        if mode:
            mode_label = {"driving": "驾车", "transit": "公交地铁", "walking": "步行", "bicycling": "骑行"}.get(mode, mode)
            entries.append(("profile:mode", f"用户日常偏好出行方式：{mode_label}"))
        for idx, place in enumerate((profile.get("frequentPlaces") or [])[:6]):
            if isinstance(place, dict) and place.get("name") and place.get("address"):
                entries.append((f"profile:place:{idx}", f"用户常去地点「{place['name']}」：{place['address']}"))

        saved: list[dict[str, Any]] = []
        now = _utc_now()
        with self._lock:
            for key_tag, content in entries:
                mem_id = f"prof-{_stable_id('u', user_id, key_tag)}"
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO user_memory_items
                    (id, user_id, city, kind, content, embedding, embedding_model, created_at)
                    VALUES (?, ?, ?, 'preference', ?, NULL, NULL, ?)
                    """,
                    (mem_id, user_id[:64], city[:40], content[:300], now),
                )
                saved.append({"id": mem_id, "kind": "preference", "content": content, "createdAt": now})
            self._conn.commit()
        return saved

    # --- Episodic User Memory (Table 4: Stable Profile vs. Ephemeral Session Context) ---

    EPHEMERAL_TAGS = (
        "带宝宝", "带小孩", "带娃", "推婴儿车", "带老人", "陪老人", "扶老人", "和老人", "和宝宝",
        "带行李", "拉行李", "赶时间", "今天下雨", "这一趟", "临时", "今天一个人",
    )
    COMPANION_EPHEMERAL_TAGS = ("带宝宝", "带小孩", "带娃", "推婴儿车", "带老人", "陪老人", "扶老人", "和老人", "和宝宝")
    SOLO_OVERRIDE_RE = re.compile(r"一个人|独自|单人|自己出门|不带(?:老人|小孩|宝宝|娃)")

    @classmethod
    def classify_memory_scope(cls, content: str, explicit_scope: str | None = None) -> str:
        if explicit_scope in {"stable", "ephemeral"}:
            return explicit_scope
        text = (content or "").strip()
        if any(tag in text for tag in cls.EPHEMERAL_TAGS):
            return "ephemeral"
        return "stable"

    @classmethod
    def extract_ephemeral_tags(cls, text: str) -> list[str]:
        raw = (text or "").strip()
        return [tag for tag in cls.EPHEMERAL_TAGS if tag in raw]

    async def add_user_memory(
        self,
        content: str,
        *,
        user_id: str = "default",
        city: str = "武汉市",
        kind: str = "preference",
        scope: str | None = None,
        thread_id: str = "",
        ttl_hours: float | None = None,
        client: httpx.AsyncClient | None = None,
        embed_fn=fetch_embeddings,
    ) -> dict[str, Any]:
        cleaned = (content or "").strip()[:300]
        if not cleaned:
            raise ValueError("记忆内容不能为空")
        kind_clean = kind if kind in {"preference", "avoid", "trip_note"} else "preference"
        resolved_scope = self.classify_memory_scope(cleaned, explicit_scope=scope)
        mem_id = f"mem-{uuid.uuid4().hex[:12]}"
        emb_blob = None
        if client is not None:
            vecs = await embed_fn(client, [f"[{city}][{kind_clean}] {cleaned}"], model=self.embedding_model, dimensions=self.embedding_dim)
            if vecs and len(vecs) == 1:
                emb_blob = _pack_vector(vecs[0])
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_at = None
        if resolved_scope == "ephemeral":
            hours = ttl_hours if ttl_hours is not None else 6.0
            expires_at = (now_dt + timedelta(hours=max(0.1, float(hours)))).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO user_memory_items (
                    id, user_id, city, kind, content, scope, thread_id, expires_at,
                    embedding, embedding_model, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mem_id, user_id[:64], city[:40], kind_clean, cleaned, resolved_scope,
                    (thread_id or "")[:64], expires_at, emb_blob,
                    self.embedding_model if emb_blob else None, now,
                ),
            )
            self._conn.commit()
        return {
            "id": mem_id, "userId": user_id, "city": city, "kind": kind_clean,
            "scope": resolved_scope, "threadId": thread_id or "", "expiresAt": expires_at,
            "content": cleaned, "createdAt": now,
        }

    def clear_ephemeral_memories(
        self,
        *,
        user_id: str = "default",
        thread_id: str | None = None,
        companion_only: bool = False,
    ) -> int:
        """Clear expired or conflicting ephemeral session memories without touching stable profile."""
        with self._lock:
            if companion_only:
                rows = self._conn.execute(
                    "SELECT id, content FROM user_memory_items WHERE user_id = ? AND scope = 'ephemeral'",
                    (user_id[:64],),
                ).fetchall()
                to_del = [r["id"] for r in rows if any(t in (r["content"] or "") for t in self.COMPANION_EPHEMERAL_TAGS)]
                for mid in to_del:
                    self._conn.execute("DELETE FROM user_memory_items WHERE id = ?", (mid,))
                self._conn.commit()
                return len(to_del)
            if thread_id is not None:
                cur = self._conn.execute(
                    "DELETE FROM user_memory_items WHERE user_id = ? AND scope = 'ephemeral' AND thread_id = ?",
                    (user_id[:64], thread_id[:64]),
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM user_memory_items WHERE user_id = ? AND scope = 'ephemeral'",
                    (user_id[:64],),
                )
            self._conn.commit()
            return int(cur.rowcount or 0)

    async def recall_user_memories(
        self,
        query: str,
        *,
        user_id: str = "default",
        city: str = "武汉市",
        thread_id: str = "",
        current_query: str = "",
        top_k: int = 5,
        client: httpx.AsyncClient | None = None,
        embed_fn=fetch_embeddings,
    ) -> list[dict[str, Any]]:
        city_key = (city or "武汉市").removesuffix("市")
        now_iso = _utc_now()
        effective_q = current_query or query or ""
        solo_override = bool(self.SOLO_OVERRIDE_RE.search(effective_q))
        if solo_override:
            self.clear_ephemeral_memories(user_id=user_id, companion_only=True)

        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM user_memory_items WHERE user_id = ? ORDER BY created_at DESC LIMIT 80",
                (user_id[:64],),
            ).fetchall()

        matching = []
        for r in rows:
            if r["city"].removesuffix("市") not in (city_key, ""):
                continue
            row_scope = r["scope"] if "scope" in r.keys() else "stable"
            row_tid = r["thread_id"] if "thread_id" in r.keys() else ""
            row_exp = r["expires_at"] if "expires_at" in r.keys() else None
            if row_scope == "ephemeral":
                if row_exp and now_iso > row_exp:
                    continue
                if thread_id and row_tid and row_tid != thread_id:
                    continue
                if solo_override and any(t in (r["content"] or "") for t in self.COMPANION_EPHEMERAL_TAGS):
                    continue
            matching.append(r)

        if not matching:
            return []
        q_vec = None
        if client is not None and any(r["embedding"] is not None for r in matching):
            vecs = await embed_fn(client, [query or city], model=self.embedding_model, dimensions=self.embedding_dim)
            if vecs and len(vecs) == 1:
                norm = math.sqrt(sum(x * x for x in vecs[0]))
                q_vec = [x / norm for x in vecs[0]] if norm > 0 else None
        q_toks = set(tokenize_for_fts(query or "").split())
        scored = []
        for r in matching:
            score = 0.2 if r["kind"] == "avoid" else 0.1
            if q_vec is not None and r["embedding"] is not None:
                score += max(0.0, _dot(q_vec, _unpack_vector(r["embedding"])))
            if q_toks:
                c_toks = set(tokenize_for_fts(r["content"]).split())
                overlap = len(q_toks & c_toks)
                if overlap:
                    score += min(0.5, overlap * 0.12)
            scored.append((score, r))
        scored.sort(key=lambda pair: -pair[0])
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "scope": r["scope"] if "scope" in r.keys() else "stable",
                "content": r["content"],
                "score": round(sc, 4),
                "createdAt": r["created_at"],
            }
            for sc, r in scored[:top_k]
        ]

    # --- Implicit Correction Feedback (Table 5) ---

    def record_feedback(
        self,
        poi_name: str,
        action: str,
        *,
        poi_id: str = "",
        city: str = "武汉市",
        user_id: str = "default",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_action = action if action in {"delete_stop", "edit_price", "replace_stop", "keep_stop"} else "edit_price"
        fid = f"fb-{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO retrieval_feedback (id, user_id, city, poi_id, poi_name, action, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (fid, user_id[:64], city[:40], poi_id[:80], poi_name[:120], clean_action,
                 json.dumps(payload or {}, ensure_ascii=False), now),
            )
            self._conn.commit()
        self._rebuild_caches()
        return {"id": fid, "poiName": poi_name, "action": clean_action, "createdAt": now}


_rag_instance: LocalHybridRAG | None = None


def get_rag_engine() -> LocalHybridRAG:
    global _rag_instance
    if _rag_instance is None:
        _rag_instance = LocalHybridRAG()
        _rag_instance.ensure_loaded_sync()
    return _rag_instance


def set_rag_engine(instance: LocalHybridRAG | None) -> None:
    """Allow tests to inject an isolated in-memory RAG engine."""
    global _rag_instance
    _rag_instance = instance
