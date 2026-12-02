import unittest

from app.material_retrieval import PASSAGE_CHARS, build_passages, select_passages


class MaterialRetrievalTests(unittest.TestCase):
    def test_chinese_query_reaches_the_end_of_a_long_line(self):
        passages = build_passages([
            ({"line": 1}, "排序算法可用于排列数据。"),
            ({"line": 2}, "前置背景" * 180 + "布隆过滤器允许一定概率的误报，但不会漏报。"),
        ])
        matches = select_passages(passages, "布隆过滤器为什么会误报？")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["line"], 2)
        self.assertIn("不会漏报", matches[0]["excerpt"])
        self.assertTrue(all(len(passage["excerpt"]) <= PASSAGE_CHARS for passage in passages))

    def test_overview_samples_the_full_document(self):
        passages = build_passages(({"page": page}, f"Chapter {page}") for page in range(1, 41))
        selected = select_passages(passages, "请总结这份 PDF")
        self.assertEqual(len(selected), 12)
        self.assertEqual(selected[0]["page"], 1)
        self.assertEqual(selected[-1]["page"], 40)
