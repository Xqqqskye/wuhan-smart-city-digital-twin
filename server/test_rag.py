import unittest
from datetime import date

from server.rag import (
    CHINATRAVEL_WUHAN_FILE,
    DEFAULT_KNOWLEDGE_FILE,
    LocalHybridRAG,
    infer_wuhan_zone,
    set_rag_engine,
    tokenize_for_fts,
)
from server.travel import (
    Day,
    Place,
    TravelRequest,
    _filter_food_candidates,
    _is_dining_suitable,
    _parse_pois,
    budget_agent,
    opening_windows,
)


async def _mock_embed(_client, texts, **_kwargs):
    out = []
    for t in texts:
        v = [
            1.0 if any(k in t for k in ("免费", "广场", "阅马场", "不花钱")) else 0.0,
            1.0 if any(k in t for k in ("茶言", "奶茶", "饮品", "避坑", "食堂", "喝")) else 0.0,
            1.0 if any(k in t for k in ("黄鹤楼", "70", "门票", "武昌")) else 0.0,
            1.0 if any(k in t for k in ("周一", "闭馆", "博物馆", "省博", "预约")) else 0.0,
            1.0 if any(k in t for k in ("长辈", "老人", "少走路", "轻松")) else 0.0,
        ]
        if sum(v) == 0:
            v = [0.2] * 5
        out.append(v)
    return out


class FiveTableHybridRAGTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rag = LocalHybridRAG(db_path=":memory:", knowledge_files=[DEFAULT_KNOWLEDGE_FILE])
        set_rag_engine(self.rag)

    def tearDown(self):
        set_rag_engine(None)
        self.rag.close()

    def test_tokenize_and_zone_inference(self):
        toks = tokenize_for_fts("阅马场Citywalk周一闭馆").split()
        self.assertIn("阅马", toks)
        self.assertIn("闭馆", toks)
        self.assertIn("citywalk", toks)
        self.assertEqual(infer_wuhan_zone("黄陂区", 114.38, 31.11, "木兰湖旅游度假区"), ("suburb_huangpi", True))
        self.assertEqual(infer_wuhan_zone("武昌区", 114.30, 30.54, "黄鹤楼"), ("wuchang_core", False))
        self.assertEqual(infer_wuhan_zone("江岸区", 114.30, 30.58, "巴公房子"), ("hankou_historic", False))
        self.assertEqual(infer_wuhan_zone("汉阳区", 114.27, 30.55, "晴川阁"), ("hanyang_river", False))

    async def test_incremental_sync_populates_all_tables_and_skips_unchanged(self):
        calls = 0

        async def counting_embed(client, texts, **kwargs):
            nonlocal calls
            calls += 1
            return await _mock_embed(client, texts, **kwargs)

        first = await self.rag.sync_files(client=object(), embed_fn=counting_embed)
        self.assertGreaterEqual(first["places"], 20)
        self.assertGreaterEqual(first["relations"], 10)
        self.assertEqual(first["embedded"], first["chunksTotal"])
        first_calls = calls

        second = await self.rag.sync_files(client=object(), embed_fn=counting_embed)
        self.assertEqual(second["upserted"], 0)
        self.assertEqual(second["embedded"], 0)
        self.assertEqual(calls, first_calls)

    async def test_temporal_prefilter_and_zone_filtering(self):
        await self.rag.sync_files(client=object(), embed_fn=_mock_embed)
        # Ingest an expired notice and an active notice
        await self.rag.ingest_bundle(
            chunks=[
                {
                    "id": "expired-notice",
                    "city": "武汉市",
                    "domain": "policy",
                    "zone": "wuchang_core",
                    "title": "已过期武昌临时管制",
                    "text": "2025年临时管制已失效。",
                    "effectiveStart": "2025-01-01",
                    "effectiveEnd": "2025-01-31",
                },
                {
                    "id": "active-notice",
                    "city": "武汉市",
                    "domain": "policy",
                    "zone": "wuchang_core",
                    "title": "生效中武昌步行街提示",
                    "text": "2026年正常开放。",
                    "effectiveStart": "2026-01-01",
                    "effectiveEnd": "2027-12-31",
                },
            ],
            client=object(),
            embed_fn=_mock_embed,
        )
        hits = await self.rag.search(
            "武昌临时管制", "武汉市", zone="wuchang_core", target_date="2026-12-20", top_k=10,
            client=object(), embed_fn=_mock_embed,
        )
        hit_ids = [h["id"] for h in hits]
        self.assertNotIn("expired-notice", hit_ids)
        self.assertIn("active-notice", hit_ids)

    def test_verified_official_place_facts_and_relations(self):
        raw = {"pois": [
            {"id": "ymc", "name": "阅马场", "address": "武昌区", "location": "114.306,30.540",
             "adname": "武昌区", "typecode": "110000", "type": "地名地址信息", "business": {}},
            {"id": "hhl", "name": "黄鹤楼", "address": "蛇山", "location": "114.302,30.544",
             "adname": "武昌区", "typecode": "110202", "type": "风景名胜", "business": {}},
            {"id": "gd", "name": "古德寺", "address": "工农兵路", "location": "114.316,30.614",
             "adname": "江岸区", "typecode": "110205", "type": "风景名胜", "business": {}},
            {"id": "ml", "name": "木兰湖旅游度假区", "address": "黄陂区", "location": "114.382,31.115",
             "adname": "黄陂区", "typecode": "110202", "type": "风景名胜", "business": {}},
            {"id": "xh_n", "name": "辛亥革命武昌起义纪念馆", "address": "阅马场", "location": "114.306,30.542",
             "adname": "武昌区", "typecode": "110204", "type": "风景名胜", "business": {}},
        ]}
        parsed = {p.id: p for p in _parse_pois(raw, "武汉市", "attraction")}
        self.assertEqual(parsed["ymc"].estimatedCost, 0.0)
        self.assertEqual(parsed["ymc"].zone, "wuchang_core")
        # Verified Yellow Crane Tower: 70 yuan, no reservation required
        self.assertEqual(parsed["hhl"].estimatedCost, 70.0)
        self.assertEqual(parsed["hhl"].reservationPolicy, "none")
        self.assertFalse(parsed["hhl"].reservationRequired)
        # Verified Gude Temple: 13 yuan, advance reservation required
        self.assertEqual(parsed["gd"].estimatedCost, 13.0)
        self.assertEqual(parsed["gd"].reservationPolicy, "required_ahead")
        self.assertTrue(parsed["gd"].reservationRequired)
        # Verified Mulan Lake: suburb_huangpi + isSuburb=True
        self.assertEqual(parsed["ml"].zone, "suburb_huangpi")
        self.assertTrue(parsed["ml"].isSuburb)
        # Verified Xinhai North (Red Building): closed on Tuesday (2026-12-08)
        self.assertEqual(opening_windows(parsed["xh_n"], date(2026, 12, 8)), [])
        self.assertEqual(opening_windows(parsed["xh_n"], date(2026, 12, 7)), [(540, 1020)])

        # Graph relations query works without Neo4j
        rels = self.rag.get_place_relations("wh-poi-yellow-crane")
        self.assertTrue(any(r["type"] == "AVOID_SAME_DAY" and "木兰" in r["srcName"] for r in rels))

        # Budget uses RAG verified prices (0 + 70 + 13 = 83)
        req = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=1, travelers=1)
        budget = budget_agent(req, [Day(date=date(2026, 12, 20), stops=[parsed["ymc"], parsed["hhl"], parsed["gd"]])], [[]], {})
        self.assertEqual(budget["breakdown"]["attraction"], 83.0)

    async def test_user_memory_and_feedback_loop(self):
        await self.rag.add_user_memory("带长辈出行，希望少走路多坐地铁", kind="preference", client=object(), embed_fn=_mock_embed)
        await self.rag.add_user_memory("不要推荐高校食堂和茶饮店", kind="avoid", client=object(), embed_fn=_mock_embed)
        recalled = await self.rag.recall_user_memories("带老人玩怎么走轻松", client=object(), embed_fn=_mock_embed)
        self.assertEqual(len(recalled), 2)
        self.assertIn("长辈", recalled[0]["content"])

        # Feedback downranks repeatedly deleted venue
        self.assertEqual(self.rag.negative_feedback_penalty("某网红踩雷店"), 0)
        self.rag.record_feedback("某网红踩雷店", "delete_stop")
        self.rag.record_feedback("某网红踩雷店", "delete_stop")
        self.assertEqual(self.rag.negative_feedback_penalty("某网红踩雷店"), 700)

        # Non-meal dining blacklist from places_fact catches 茶言梅煎
        req = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=1, travelers=1)
        chayan = Place(id="cy", name="茶言梅煎(黄鹤楼店)", address="", category="food", gcj=(114.30, 30.54), typecode="050100")
        good = Place(id="czg", name="陳掌柜·地道湖北菜武昌鱼(黄鹤楼店)", address="", category="food", gcj=(114.30, 30.54), typecode="050100")
        self.assertFalse(_is_dining_suitable(chayan))
        self.assertEqual([p.id for p in _filter_food_candidates([chayan, good], req)], ["czg"])

    def test_chinatravel_real_dataset_layering_and_geospatial_nearby(self):
        if not CHINATRAVEL_WUHAN_FILE.exists():
            self.skipTest("chinatravel_wuhan.json not generated")
        real_rag = LocalHybridRAG(
            db_path=":memory:",
            knowledge_files=[CHINATRAVEL_WUHAN_FILE, DEFAULT_KNOWLEDGE_FILE],
        )
        try:
            real_rag.ensure_loaded_sync()
            st = real_rag.status()
            self.assertGreaterEqual(st["placesFactCount"], 1150)
            self.assertGreaterEqual(st["relationsCount"], 300)

            # Official override (70 yuan, reservation=none) wins AND merges benchmark dwell time (60 mins)
            hhl = real_rag.lookup_place_fact("黄鹤楼", "武汉市")
            self.assertIsNotNone(hhl)
            self.assertEqual(hhl["ticketPrice"], 70.0)
            self.assertEqual(hhl["reservationPolicy"], "none")
            self.assertEqual(hhl["recommendDurationMins"], 60)
            self.assertEqual(hhl["subType"], "历史古迹")

            # Real ChinaTravel restaurant with signature dishes & Hubei cuisine
            rest = real_rag.lookup_place_fact("青禾餐厅(东湖店)", "武汉市")
            self.assertIsNotNone(rest)
            self.assertEqual(rest["subType"], "湖北菜")
            self.assertEqual(rest["ticketPrice"], 306.0)
            self.assertIn("帝王蟹", rest["signatureItems"])

            # Geospatial Haversine nearby search around Yellow Crane Tower (GCJ-02)
            nearby = real_rag.search_nearby_places(114.3025, 30.5446, category="food", radius_m=2000, limit=5)
            self.assertGreater(len(nearby), 0)
            self.assertTrue(all(item["distanceM"] <= 2000 for item in nearby))
            self.assertTrue(all(item["diningTier"] != "non_meal" for item in nearby))
        finally:
            real_rag.close()


if __name__ == "__main__":
    unittest.main()
