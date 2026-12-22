# -*- coding: utf-8 -*-
"""CLIP compat API: same endpoints and page choice as web-PaddleOCR's clip_service.py."""
import asyncio
import base64
import io
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

from backend import clip_compat


def _png(color, size=(8, 8)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


POSITIVE_SIZE, NEGATIVE_SIZE = (10, 10), (20, 20)


class _Scenario:
    """Pages are solid-color images; scores are looked up by page color."""

    def __init__(self, scores):
        self.scores = scores  # [(positive, negative), ...] per page
        self.pages = [Image.new("RGB", (4, 4), (i, 0, 0)) for i in range(len(scores))]

    def similarity(self, page, templates):
        positive, negative = self.scores[page.getpixel((0, 0))[0]]
        return positive if templates[0].size == POSITIVE_SIZE else negative

    def patches(self):
        return [
            mock.patch.object(clip_compat, "pdf_to_images", lambda data, dpi=200: self.pages),
            mock.patch.object(clip_compat, "compute_image_similarity", self.similarity),
        ]


class MatchPageTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(clip_compat.create_compat_app())

    def _post(self, scenario, negatives=True, **form):
        files = [
            ("pdf_file", ("doc.pdf", b"%PDF-1.4", "application/pdf")),
            ("positive_templates", ("pos.png", _png("white", POSITIVE_SIZE), "image/png")),
        ]
        if negatives:
            files.append(("negative_templates", ("neg.png", _png("black", NEGATIVE_SIZE), "image/png")))
        patches = scenario.patches()
        for patcher in patches:
            patcher.start()
        try:
            return self.client.post("/match-page", files=files, data={k: str(v) for k, v in form.items()})
        finally:
            for patcher in patches:
                patcher.stop()

    def test_picks_lowest_negative_among_top_five_positive_candidates(self):
        scenario = _Scenario([
            (0.99, 0.50), (0.98, 0.20), (0.97, 0.40), (0.96, 0.10),
            (0.965, 0.30), (0.955, 0.05), (0.90, 0.00),
        ])
        body = self._post(scenario).json()

        # 候選：>=0.95 且 <=0.55 → 第 1–6 頁；依正例排序取前 5（第 1,2,3,5,4 頁），選反例最低的第 4 頁
        self.assertTrue(body["success"])
        self.assertEqual(body["matched_page_number"], 4)
        self.assertAlmostEqual(body["matching_score"], 0.96)
        self.assertEqual(len(body["all_page_scores"]), 7)
        self.assertEqual(body["all_page_scores"][0], {"page": 1, "positive_similarity": 0.99, "negative_similarity": 0.5})
        self.assertIsNone(body["voided_pages_checked"])
        page = Image.open(io.BytesIO(base64.b64decode(body["matched_page_base64"])))
        self.assertEqual(page.getpixel((0, 0))[0], 3)

    def test_without_negatives_negative_scores_are_zero(self):
        body = self._post(_Scenario([(0.96, 0.9), (0.99, 0.9)]), negatives=False).json()
        self.assertEqual(body["matched_page_number"], 2)  # 反例分數都是 0，取正例最高的第 2 頁
        self.assertEqual({s["negative_similarity"] for s in body["all_page_scores"]}, {0})

    def test_reports_why_nothing_matched(self):
        low = self._post(_Scenario([(0.80, 0.1), (0.85, 0.1)])).json()
        self.assertFalse(low["success"])
        self.assertIn("最高: 0.8500", low["error"])
        self.assertIn("請降低正例閾值", low["error"])

        blocked = self._post(_Scenario([(0.99, 0.70), (0.97, 0.60)])).json()
        self.assertIn("有 2 頁達到正例閾值", blocked["error"])
        self.assertIn("最低: 0.6000", blocked["error"])

    def test_thresholds_come_from_the_form(self):
        body = self._post(_Scenario([(0.80, 0.1), (0.70, 0.1)]), positive_threshold=0.75).json()
        self.assertEqual(body["matched_page_number"], 1)

    def test_skip_voided_uses_ocr_and_skips_voided_candidates(self):
        scenario = _Scenario([(0.99, 0.1), (0.98, 0.1), (0.97, 0.1)])
        checked = []

        async def fake_check(page):
            index = page.getpixel((0, 0))[0]
            checked.append(index + 1)
            voided = index == 0
            return voided, {"is_voided": voided, "found_keywords": ["廢止"] if voided else [], "text_snippet": "X"}

        with mock.patch.object(clip_compat, "check_page_voided", fake_check):
            body = self._post(scenario, skip_voided="true").json()

        self.assertEqual(checked, [1, 2])
        self.assertEqual(body["matched_page_number"], 2)
        self.assertEqual(body["voided_pages_checked"][0]["page"], 1)
        self.assertEqual(body["voided_pages_checked"][0]["void_detection"]["found_keywords"], ["廢止"])

    def test_all_checked_candidates_voided(self):
        async def always_void(page):
            return True, {"is_voided": True, "found_keywords": ["VOID"], "text_snippet": ""}

        with mock.patch.object(clip_compat, "check_page_voided", always_void):
            only_two = self._post(_Scenario([(0.99, 0.1), (0.98, 0.1)]), skip_voided="true").json()
            more = self._post(
                _Scenario([(0.99, 0.1), (0.98, 0.3), (0.97, 0.2)]),
                skip_voided="true", top_n_for_void_check=1,
            ).json()

        self.assertFalse(only_two["success"])
        self.assertIn("前 2 個候選頁面都包含廢止關鍵字", only_two["error"])
        self.assertEqual(more["matched_page_number"], 3)  # 剩餘候選中反例最低

    def test_rejects_non_pdf(self):
        files = [
            ("pdf_file", ("doc.png", _png("white"), "image/png")),
            ("positive_templates", ("pos.png", _png("white"), "image/png")),
        ]
        self.assertEqual(self.client.post("/match-page", files=files).status_code, 400)

    def test_rejects_unreadable_positive_template(self):
        files = [
            ("pdf_file", ("doc.pdf", b"%PDF", "application/pdf")),
            ("positive_templates", ("pos.png", b"not an image", "image/png")),
        ]
        response = self.client.post("/match-page", files=files)
        self.assertEqual(response.status_code, 400)
        self.assertIn("無法讀取正例範本", response.json()["detail"])


class VoidCheckTests(unittest.TestCase):
    def test_keywords_found_in_ocr_text(self):
        with mock.patch.object(clip_compat, "ocr_page_text", lambda image: "本合約已作廢 void"):
            voided, info = asyncio.run(clip_compat.check_page_voided(Image.new("RGB", (2, 2))))
        self.assertTrue(voided)
        self.assertEqual(info["found_keywords"], ["作廢", "VOID"])
        self.assertEqual(info["text_snippet"], "本合約已作廢 VOID")

    def test_ocr_failure_counts_as_not_voided(self):
        def broken(image):
            raise RuntimeError("容器啟動失敗")

        with mock.patch.object(clip_compat, "ocr_page_text", broken):
            voided, info = asyncio.run(clip_compat.check_page_voided(Image.new("RGB", (2, 2))))
        self.assertFalse(voided)
        self.assertIn("容器啟動失敗", info["error"])


class ExtractFeatureAndHealthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(clip_compat.create_compat_app())

    def test_extract_feature_accepts_data_uri(self):
        seen = []
        with mock.patch.object(clip_compat, "extract_feature", lambda image: seen.append(image.size) or [0.6, 0.8]):
            body = self.client.post(
                "/api/extract-feature",
                json={"image_base64": "data:image/png;base64," + base64.b64encode(_png("red", (5, 7))).decode()},
            ).json()
        self.assertEqual(body, {"success": True, "vector": [0.6, 0.8], "vector_dimension": 2, "error": None})
        self.assertEqual(seen, [(5, 7)])

    def test_extract_feature_reports_bad_image(self):
        body = self.client.post("/api/extract-feature", json={"image_base64": "aGVsbG8="}).json()
        self.assertFalse(body["success"])
        self.assertTrue(body["error"])

    def test_health(self):
        self.assertEqual(
            self.client.get("/health").json(),
            {"status": "healthy", "message": "CLIP 向量提取服務運行正常"},
        )


class PdfRenderTests(unittest.TestCase):
    def test_renders_every_page_at_200_dpi(self):
        import fitz

        document = fitz.open()
        for _ in range(2):
            document.new_page(width=72, height=36)
        pages = clip_compat.pdf_to_images(document.tobytes())
        self.assertEqual([page.size for page in pages], [(200, 100), (200, 100)])


if __name__ == "__main__":
    unittest.main()
