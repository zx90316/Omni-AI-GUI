# -*- coding: utf-8 -*-
"""BGE compat API: same endpoints and results as the VSCC AI FAQ BGE service."""
import asyncio
import os
import socket
import threading
import time
import unittest
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient

from backend import bge_compat, compat_server
from backend.model_lifecycle import ModelIdleManager
from backend.routers import semantic


def _fake_process_request(vectors=None, rerank_scores=None, calls=None):
    async def fake(model_name, data, timeout=None):
        if calls is not None:
            calls.append((model_name, data))
        if model_name == "embedding":
            return [list(vectors[text]) for text in data["sentences"]]
        return rerank_scores(data["pairs"])
    return fake


VECTORS = {
    "熊貓": np.array([1.0, 0.0]),
    "天氣": np.array([0.0, 2.0]),          # 相似度 0
    "大熊貓": np.array([3.0, 0.3]),        # 最相似（未正規化也要算對）
    "竹子": np.array([1.0, 1.0]),          # 約 0.707
}


class SemanticSearchTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(semantic, "require_models", lambda keys: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _search(self, **body):
        request = semantic.SemanticSearchRequest(**body)
        semantic.validate_semantic_search(request)
        return asyncio.run(semantic.run_semantic_search(request))

    def test_embed_scores_are_cosine_similarity_sorted_descending(self):
        with mock.patch.object(semantic, "process_request", _fake_process_request(VECTORS)):
            results = self._search(query="熊貓", references=["天氣", "大熊貓", "竹子"])

        self.assertEqual([r["index"] for r in results], [1, 2, 0])
        self.assertEqual([r["reference"] for r in results], ["大熊貓", "竹子", "天氣"])
        self.assertAlmostEqual(results[0]["embed_score"], 3 / np.hypot(3, 0.3), places=5)
        self.assertAlmostEqual(results[1]["embed_score"], 1 / np.sqrt(2), places=5)
        self.assertAlmostEqual(results[2]["embed_score"], 0.0, places=5)
        self.assertNotIn("rerank_score", results[0])

    def test_rerank_scores_follow_embed_order_then_resort(self):
        calls = []
        scores = {"大熊貓": 0.2, "竹子": 0.9, "天氣": 0.1}
        fake = _fake_process_request(
            VECTORS, rerank_scores=lambda pairs: [scores[doc] for _, doc in pairs], calls=calls,
        )
        with mock.patch.object(semantic, "process_request", fake):
            results = self._search(query="熊貓", references=["天氣", "大熊貓", "竹子"], rerank=True, top_n=2)

        rerank_call = calls[-1]
        self.assertEqual(rerank_call[0], "reranker")
        self.assertTrue(rerank_call[1]["normalize"])
        self.assertEqual([doc for _, doc in rerank_call[1]["pairs"]], ["大熊貓", "竹子", "天氣"])
        self.assertEqual([r["reference"] for r in results], ["竹子", "大熊貓"])
        self.assertEqual(results[0]["rerank_score"], 0.9)
        self.assertIn("embed_score", results[0])

    def test_rerank_only_with_single_reference_accepts_scalar_score(self):
        fake = _fake_process_request(rerank_scores=lambda pairs: 0.75)
        with mock.patch.object(semantic, "process_request", fake):
            results = self._search(query="q", references=["only"], embed=False, rerank=True)

        self.assertEqual(results, [{"index": 0, "reference": "only", "rerank_score": 0.75}])

    def test_rejects_requests_the_faq_service_rejects(self):
        for body in (
            {"query": "  ", "references": ["a"]},
            {"query": "q", "references": []},
            {"query": "q", "references": ["a"], "embed": False, "rerank": False},
        ):
            with self.subTest(body=body):
                with self.assertRaises(semantic.HTTPException) as caught:
                    semantic.validate_semantic_search(semantic.SemanticSearchRequest(**body))
                self.assertEqual(caught.exception.status_code, 400)


class CompatAppTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(semantic, "require_models", lambda keys: None),
            mock.patch.object(
                semantic, "process_request",
                _fake_process_request(VECTORS, rerank_scores=lambda pairs: [0.5] * len(pairs)),
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(bge_compat.create_compat_app())

    def test_endpoints_match_faq_paths_and_need_no_login(self):
        embed = self.client.post("/embed", json={"sentences": ["熊貓", "竹子"]})
        self.assertEqual(embed.status_code, 200)
        self.assertEqual(embed.json(), {"embeddings": [[1.0, 0.0], [1.0, 1.0]]})

        rerank = self.client.post("/rerank", json={"pairs": [["q", "a"], ["q", "b"]]})
        self.assertEqual(rerank.json(), {"scores": [0.5, 0.5]})

        search = self.client.post(
            "/semantic_search", json={"query": "熊貓", "references": ["天氣", "大熊貓"], "top_n": 1},
        ).json()
        self.assertEqual(search["query"], "熊貓")
        self.assertEqual(search["total_matches"], 1)
        self.assertEqual(search["results"][0]["reference"], "大熊貓")
        self.assertEqual((search["embed_enabled"], search["rerank_enabled"]), (True, False))

        self.assertIn("/semantic_search", self.client.get("/").json()["endpoints"])

    def test_bad_pair_is_rejected(self):
        response = self.client.post("/rerank", json={"pairs": [["only one"]]})
        self.assertEqual(response.status_code, 400)

    def test_health_reports_503_until_both_models_are_loaded(self):
        container = mock.Mock(reranker=None, embedding_model=object())
        with mock.patch.object(bge_compat, "model_container", container):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["models"]["all_models_ready"])

        container = mock.Mock(reranker=object(), embedding_model=object())
        with mock.patch.object(bge_compat, "model_container", container):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["service"], "BGE M3 API")


class KeepAliveTests(unittest.TestCase):
    def test_keep_alive_resource_is_not_unloaded_when_idle(self):
        unloaded = threading.Event()
        manager = ModelIdleManager(timeout_seconds=0.04)
        manager.register("bge", unloaded.set)
        manager.set_keep_alive("bge", True)
        manager.mark_loaded("bge")
        with manager.activity("bge"):
            pass

        self.assertFalse(unloaded.wait(0.2))
        self.assertTrue(manager.status()["bge"]["keep_alive"])

        manager.set_keep_alive("bge", False)
        self.assertTrue(unloaded.wait(0.5))

    def test_explicit_unload_still_works(self):
        unloaded = threading.Event()
        manager = ModelIdleManager(timeout_seconds=60)
        manager.register("bge", unloaded.set)
        manager.set_keep_alive("bge", True)
        manager.mark_loaded("bge")

        self.assertTrue(manager.unload_now("bge"))
        self.assertTrue(unloaded.is_set())

    def test_vram_unloader_skips_keep_alive_models(self):
        from backend import moss_service

        manager = ModelIdleManager(timeout_seconds=60)
        kept, freed = threading.Event(), threading.Event()
        manager.register("bge", kept.set)
        manager.register("ocr", freed.set)
        manager.set_keep_alive("bge", True)
        manager.mark_loaded("bge")
        manager.mark_loaded("ocr")

        with mock.patch("backend.model_lifecycle.model_idle_manager", manager):
            moss_service._unload_idle_models()

        self.assertTrue(freed.is_set())
        self.assertFalse(kept.is_set())


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class CompatServiceTests(unittest.TestCase):
    def test_port_setting(self):
        for raw, expected in (("", None), ("80", 80), ("x", None), ("70000", None)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"BGE_COMPAT_PORT": raw}):
                self.assertEqual(bge_compat.get_compat_port(), expected)

    def test_disabled_without_port(self):
        async def scenario():
            service = bge_compat.BGECompatService()
            with mock.patch.dict(os.environ, {"BGE_COMPAT_PORT": ""}):
                self.assertFalse(service.start())
            await service.stop()
        asyncio.run(scenario())

    def test_waits_for_busy_port_then_serves_and_stops(self):
        import httpx

        port = _free_port()
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)

        manager = ModelIdleManager(timeout_seconds=60)
        for name in bge_compat.BGE_RESOURCES:
            manager.register(name, lambda: None)

        async def scenario():
            service = bge_compat.BGECompatService(retry_seconds=0.05)
            with mock.patch.object(compat_server, "model_idle_manager", manager):
                self.assertTrue(service.start(port=port, host="127.0.0.1"))
                self.assertTrue(manager.status()["bge_reranker"]["keep_alive"])
                await asyncio.sleep(0.2)
                self.assertFalse(service.listening)

                blocker.close()
                deadline = time.monotonic() + 5
                while not service.listening and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertTrue(service.listening)

                async with httpx.AsyncClient(trust_env=False) as client:
                    root = await client.get(f"http://127.0.0.1:{port}/")
                self.assertEqual(root.status_code, 200)
                self.assertEqual(service.status(), {"enabled": True, "port": port, "listening": True})

                await service.stop()
                self.assertFalse(service.listening)
                self.assertFalse(manager.status()["bge_reranker"]["keep_alive"])

        try:
            asyncio.run(scenario())
        finally:
            blocker.close()

        with socket.socket() as again:  # 埠已釋放
            again.bind(("127.0.0.1", port))


if __name__ == "__main__":
    unittest.main()
