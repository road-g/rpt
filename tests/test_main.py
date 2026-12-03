"""단위 테스트 — 네트워크·LLM 호출 없이 파이프라인 각 단계를 검증한다.

실행: python -m unittest discover -s tests -v
"""
import io
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

import main  # noqa: E402


def fixture(name="hanonsystem.json"):
    with open(os.path.join("tests", "fixtures", name), encoding="utf-8") as f:
        return json.load(f)


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


class TmpDir(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ 정규화
class TestNormalize(unittest.TestCase):
    def test_same_fact_dropped(self):
        raw = {
            "hl": "AI 전력 인프라 기대에 반등",
            "secs": [
                {"t": "주가", "f": ["최근 5거래일 18.4% 상승", "12/2 종가 3,670원"]},
                {"t": "재탕", "f": ["최근 5거래일 18.4% 상승", "새 사실 2,900원 박스권"]},
            ],
        }
        out = main.normalize(raw)
        facts = [f for s in out["secs"] for f in s["f"]]
        self.assertEqual(sum("18.4%" in f for f in facts), 1)
        self.assertIn("새 사실 2,900원 박스권", facts)

    def test_headline_repeated_in_body_dropped(self):
        raw = {"hl": "목표가 5,100원 유지", "secs": [{"t": "요점", "f": ["목표가 5,100원 유지", "2027년 OPM 4.1% 전망"]}]}
        out = main.normalize(raw)
        self.assertEqual([f for s in out["secs"] for f in s["f"]], ["2027년 OPM 4.1% 전망"])

    def test_filler_removed(self):
        out = main.normalize({"hl": "x", "secs": [{"t": "요점", "f": ["신사업 수주가 기대됩니다", "ESS 매출 2027년 가시화 예정"]}]})
        facts = [f for s in out["secs"] for f in s["f"]]
        self.assertNotIn("기대됩니다", " ".join(facts))

    def test_limits(self):
        raw = {"hl": "요약", "secs": [{"t": f"주제{i}", "f": [f"사실 {i}-{j} 수치 {j}.5% 증가" for j in range(10)]} for i in range(9)]}
        out = main.normalize(raw)
        self.assertLessEqual(len(out["secs"]), main.MAX_SECS)
        for s in out["secs"]:
            self.assertLessEqual(len(s["f"]), main.MAX_FACTS)
            for f in s["f"]:
                self.assertLessEqual(len(f), main.MAX_FACT + 1)

    def test_pts_derived_without_model_pts(self):
        out = main.normalize(fixture()["s"])
        self.assertTrue(out["pts"])
        self.assertEqual(out["pts"][0], out["secs"][0]["f"][0])   # 앞 주제의 첫 사실
        self.assertLessEqual(len(out["pts"]), 3)
        out2 = main.normalize({"hl": "결론", "secs": [{"t": "A", "f": ["2027년 매출 11.6조원 전망"]}, {"t": "B", "f": ["PBR 0.9배로 5년 최저"]}]})
        self.assertEqual(len(out2["pts"]), 2)

    def test_empty_sections_falls_back_to_headline(self):
        out = main.normalize({"hl": "핵심 결론 한 줄", "secs": []})
        self.assertEqual(len(out["secs"]), 1)
        self.assertEqual(out["secs"][0]["t"], "요점")

    def test_kpi_and_numbers_kept(self):
        out = main.normalize(fixture()["s"])
        self.assertEqual(out["kpi"]["tp"], "5,100원")
        self.assertIn("18.4", out["nums"])


class TestSimilar(unittest.TestCase):
    def test_near_duplicate(self):
        self.assertTrue(main.similar("최근 5거래일 18.4% 상승, 12/2 종가 3,670원",
                                     "최근 5거래일 동안 18.4% 상승해 12/2 3,670원 마감"))

    def test_different_fact_with_same_numbers(self):
        self.assertFalse(main.similar("LS일렉트릭 30.33% 상승", "효성중공업 28.79% 상승"))

    def test_short_strings_not_merged(self):
        self.assertFalse(main.similar("매출 11.6조", "영업익 4,771억"))


class TestCut(unittest.TestCase):
    def test_short_untouched(self):
        self.assertEqual(main.cut("짧은 문장", 20), "짧은 문장")

    def test_long_cut_at_boundary(self):
        s = "첫 번째 문장입니다. 두 번째 문장이 조금 더 깁니다. 세 번째 문장도 있습니다."
        out = main.cut(s, 30)
        self.assertLessEqual(len(out), 31)
        self.assertFalse(out.endswith(" "))
        self.assertTrue(out.endswith((".", "…")))

    def test_squeeze_keeps_newlines(self):
        self.assertEqual(main.squeeze("가   나\n\n\n다"), "가 나\n\n다")


# ------------------------------------------------------------------ 수집
class TestFetchList(unittest.TestCase):
    def setUp(self):
        self.orig = main.requests.get

    def tearDown(self):
        main.requests.get = self.orig

    def test_uses_json_api_and_dedupes(self):
        rows = [
            {"researchId": 1, "itemName": "가", "title": "t1", "brokerName": "증권", "writeDate": "2026-12-03", "category": "종목분석"},
            {"researchId": 2, "itemName": "나", "title": "t2", "brokerName": "증권", "writeDate": "2026-12-03"},
        ]
        pages = {1: rows, 2: []}
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append(params)
            return FakeResp(pages.get(params["page"], []))

        main.requests.get = fake_get
        out = main.fetch_list(pages=2, size=2)
        self.assertEqual([x["rid"] for x in out], ["1", "2"])
        self.assertTrue(calls[0]["page"] == 1 and calls[0]["pageSize"] == 2)
        self.assertEqual(main.requests.get.__name__, "fake_get")
        self.assertEqual(out[0]["nm"], "가")

    def test_no_rows_returns_empty(self):
        main.requests.get = lambda *a, **k: FakeResp([])
        self.assertEqual(main.fetch_list(pages=3), [])


class FakePage:
    def __init__(self, text):
        self.text = text

    def extract_text(self):
        return self.text


class FakeReader:
    def __init__(self, pages):
        self.pages = [FakePage(t) for t in pages]


class TestPdfText(unittest.TestCase):
    def setUp(self):
        self.orig_get, self.orig_reader = main.requests.get, main.PdfReader

    def tearDown(self):
        main.requests.get, main.PdfReader = self.orig_get, self.orig_reader

    def test_reads_all_pages_not_first_four(self):
        main.requests.get = lambda *a, **k: type("R", (), {"content": b"pdf"})()
        main.PdfReader = lambda s: FakeReader([f"본문 {i}" for i in range(1, 9)])
        txt = main.pdf_text("https://x/y.pdf")
        self.assertIn("[p.8]", txt)
        self.assertIn("본문 8", txt)
        self.assertTrue(txt.startswith("[p.1]"))

    def test_trims_compliance_and_repeated_headers(self):
        body = "한온시스템 (018880) | 제목 [한화리서치]\n실제 본문 1\n한온시스템 (018880) | 제목 [한화리서치]\n실제 본문 2\n한온시스템 (018880) | 제목 [한화리서치]\n[ Compliance Notice ]\n공시 문구입니다"
        out = main.trim_body(body)
        self.assertNotIn("Compliance", out)
        self.assertNotIn("한화리서치", out)
        self.assertIn("실제 본문 2", out)

    def test_truncates_to_budget(self):
        main.requests.get = lambda *a, **k: type("R", (), {"content": b"pdf"})()
        main.PdfReader = lambda s: FakeReader(["가" * 100])
        self.assertLessEqual(len(main.pdf_text("u", max_chars=50)), 50)


# ------------------------------------------------------------------ 프롬프트
class TestPrompt(unittest.TestCase):
    def test_all_tokens_replaced(self):
        p = main.build_prompt({"nm": "한온시스템", "ti": "제목", "br": "한화", "dt": "2026-12-03"}, "본문입니다")
        self.assertNotIn("__", p)
        self.assertIn("한온시스템", p)
        self.assertIn("본문입니다", p)

    def test_prompt_carries_dedup_and_readability_rules(self):
        p = main.PROMPT
        for rule in ("한 번만", "마무리 문장", "72자", "JSON만"):
            self.assertIn(rule, p)

    def test_parse_json_tolerates_code_fence(self):
        out = main.parse_json('```json\n{"hl":"요약"}\n```')
        self.assertEqual(out["hl"], "요약")

    def test_parse_json_rejects_garbage(self):
        with self.assertRaises(ValueError):
            main.parse_json("설명만 있음")


# ------------------------------------------------------------------ 품질 게이트
class TestQualityGate(unittest.TestCase):
    def src(self):
        return ("목표주가 5,100원, 현재가 3,670원, 5거래일 18.4% 상승, 2027년 매출 11.6조원, "
                "영업이익 4,771억원 OPM 4.1%, LS일렉트릭 30.33%, 효성중공업 28.79%, "
                "Bloom Energy 40.82%, BAAJA 11/19 상원 12/1 하원, 8.17% 6.69%, "
                "EU 28만대 61.6%, 221만대 50%, 33.2만대 50.2%, 7.4만대 35.9%, "
                "4,015원 2,900원 3,100원, 1.3배 0.9배, 목표 1.3B 0.7B, 1.5% -1.8%, "
                "상승여력 39.0%, 2027년 2028년, 28만대 7.4만대, OPM 4.1%")

    def test_clean_summary_passes(self):
        s = main.normalize(fixture()["s"])
        issues = main.quality_gate(s, self.src())
        self.assertFalse([i for i in issues if i.startswith("원문에 없는 수치")])

    def test_hallucinated_number_flagged(self):
        s = main.normalize(fixture()["s"])
        s["nums"] = s["nums"] + ["99,999"]
        issues = main.quality_gate(s, self.src())
        self.assertTrue(any("원문에 없는 수치" in i for i in issues))

    def test_filler_flagged(self):
        s = {"hl": "결론", "secs": [{"t": "요점", "f": ["신사업이 주목됩니다", "매출 11.6조원 전망"]}], "nums": []}
        self.assertTrue(any("무정보" in i for i in main.quality_gate(s, self.src())))

    def test_too_short_flagged(self):
        s = {"hl": "결론", "secs": [{"t": "요점", "f": ["짧음"]}], "nums": []}
        self.assertTrue(any("분량 부족" in i for i in main.quality_gate(s, self.src())))


# ------------------------------------------------------------------ 렌더링
class TestRenderPage(TmpDir):
    def item(self):
        d = fixture()
        return {"meta": d["meta"], "key": d["meta"]["rid"]}

    def test_no_placeholder_left_and_blocks_present(self):
        d = fixture()
        item = {**d["meta"], "key": d["meta"]["rid"], "s": main.normalize(d["s"])}
        path = main.render_page(item["key"], item, self.tmp)
        page = open(path, encoding="utf-8").read()
        self.assertNotIn("{{", page)
        self.assertIn("주가 급등 배경", page)
        self.assertIn("Buy(유지)", page)
        self.assertIn("5,100원", page)
        self.assertIn('class="cav"', page)
        self.assertIn('class="sec"', page)

    def test_html_escaped(self):
        d = fixture()
        s = d["s"]
        s["secs"][0]["f"].append("<script>alert(1)</script> 위험 문구")
        item = {**d["meta"], "key": "x", "s": main.normalize(s)}
        page = open(main.render_page("x", item, self.tmp), encoding="utf-8").read()
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_missing_optional_fields(self):
        item = {"nm": "테스트", "ti": "제목", "br": "증권", "dt": "2026-12-03",
                "key": "t", "s": main.normalize({"hl": "결론만 있음"})}
        page = open(main.render_page("t", item, self.tmp), encoding="utf-8").read()
        self.assertNotIn("{{", page)
        self.assertNotIn("리스크 ·", page)


class TestTelegram(TmpDir):
    def test_structure_and_budget(self):
        d = fixture()
        main.SITE = "https://road-g.github.io/rpt"
        item = {**d["meta"], "key": d["meta"]["rid"], "s": main.normalize(d["s"])}
        msg = main.telegram_html(item)
        self.assertLessEqual(len(msg), 1500)
        self.assertIn("<b>한온시스템</b>", msg)
        self.assertIn("리포트 전문 보기", msg)
        self.assertNotIn("<script>", msg)
        self.assertIn("▪", msg)

    def test_reduces_to_one_fact_per_section_when_long(self):
        d = fixture()
        item = {**d["meta"], "key": "k", "s": main.normalize(d["s"])}
        short = main.telegram_html(item, per_sec=2, limit=10 ** 6)
        shorter = main.telegram_html(item, per_sec=2, limit=300)
        self.assertLess(len(shorter), len(short))
        self.assertEqual(shorter.count("▪"), len(item["s"]["secs"]))

    def test_bigger_budget_keeps_more_facts(self):
        d = fixture()
        item = {**d["meta"], "key": "k", "s": main.normalize(d["s"])}
        two = main.telegram_html(item, per_sec=2, limit=1500)
        four = main.telegram_html(item, per_sec=4, limit=1500)
        self.assertGreaterEqual(four.count("▪"), two.count("▪"))
        self.assertLessEqual(len(four), 1500)

    def test_all_facts_escaped(self):
        item = {"nm": "<b>종목</b>", "br": "증권", "key": "k",
                "s": main.normalize({"hl": "a & b", "secs": [{"t": "t", "f": ["사실 & 수치 1.5%"]}]})}
        msg = main.telegram_html(item)
        self.assertIn("&amp;", msg)
        self.assertNotIn("<b>종목</b>", msg)


class TestSplitHtml(unittest.TestCase):
    def test_short_untouched(self):
        self.assertEqual(main.split_html("짧음"), ["짧음"])

    def test_splits_and_balances_tags(self):
        text = "\n".join([f"<b>제목 {i}</b>\n▪ " + "가" * 80 for i in range(10)])
        parts = main.split_html(text, limit=200)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), 260)
            opens = re.findall(r"<(?!/)([a-z]+)>", p)
            closes = re.findall(r"</([a-z]+)>", p)
            self.assertEqual(sorted(opens), sorted(closes), p[:60])
        visible = "".join(re.sub(r"</?[a-z]+>", "", p) for p in parts)
        expect = re.sub(r"</?[a-z]+>", "", text)
        self.assertEqual(visible.replace("\n", ""), expect.replace("\n", ""))

    def test_nested_blockquote(self):
        text = "\n".join(["<blockquote><b>요약</b>\n" + "나" * 60 for _ in range(6)])
        for p in main.split_html(text, limit=120):
            for tag in ("blockquote", "b"):
                self.assertEqual(p.count(f"<{tag}>"), p.count(f"</{tag}>"))


class TestDetail(unittest.TestCase):
    def setUp(self):
        self.orig = main.requests.get

    def tearDown(self):
        main.requests.get = self.orig

    def test_sanitises_opinion_and_price(self):
        payload = {"researchContent": {"attachUrl": "https://x/a.pdf", "opinion": "없음",
                                       "priceAtWriteDate": 3275, "content": "<p>본문</p>"}}
        main.requests.get = lambda *a, **k: FakeResp(payload)
        d = main.fetch_detail("1")
        self.assertEqual(d["op"], "")
        self.assertEqual(d["cp"], "3,275원")
        self.assertEqual(d["md"], "본문")

    def test_keeps_real_opinion(self):
        payload = {"researchContent": {"opinion": "Buy(유지)", "priceAtWriteDate": "3,670"}}
        main.requests.get = lambda *a, **k: FakeResp(payload)
        d = main.fetch_detail("1")
        self.assertEqual(d["op"], "Buy(유지)")
        self.assertEqual(d["cp"], "3,670원")


class TestSendTelegram(unittest.TestCase):
    def setUp(self):
        self.orig = main.requests.post
        self.orig_sleep = main.time.sleep
        main.time.sleep = lambda s: None
        self.calls = []

    def tearDown(self):
        main.requests.post = self.orig
        main.time.sleep = self.orig_sleep

    def fake(self, ok=True, text="x"):
        def post(url, json=None, timeout=None):
            self.calls.append(json)
            return type("R", (), {"json": lambda s: {"ok": ok, "result": {"message_id": 7}}})()
        return post

    def test_sends_html_without_splitting(self):
        main.requests.post = self.fake()
        out = main.send_telegram("<b>요약</b>", token="t", chat="c")
        self.assertEqual(len(out), 1)
        self.assertEqual(self.calls[0]["parse_mode"], "HTML")
        self.assertEqual(self.calls[0]["chat_id"], "c")
        self.assertTrue(out[0]["ok"])

    def test_splits_long_message(self):
        main.requests.post = self.fake()
        text = "\n".join(["<b>" + "가" * 100 + "</b>" for _ in range(60)])
        out = main.send_telegram(text, token="t", chat="c")
        self.assertGreater(len(out), 1)
        for c in self.calls:
            self.assertLessEqual(len(c["text"]), main.TG_LIMIT + 200)

    def test_missing_credentials_is_noop(self):
        out = main.send_telegram("텍스트", token="", chat="")
        self.assertEqual(out, [])


class TestIndex(TmpDir):
    def test_index_and_files(self):
        d = fixture()
        db = {d["meta"]["rid"]: {**d["meta"], "ts": 1, "s": main.normalize(d["s"])}}
        main.SITE = "https://road-g.github.io/rpt"
        main.render_index(db, self.tmp)
        idx = open(os.path.join(self.tmp, "index.html"), encoding="utf-8").read()
        self.assertIn("한온시스템", idx)
        self.assertNotIn("{{", idx)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "sitemap.xml")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, ".nojekyll")))


class TestPreview(TmpDir):
    def test_preview_writes_page_and_text(self):
        main.SITE = "https://road-g.github.io/rpt"
        main.preview(os.path.join("tests", "fixtures", "hanonsystem.json"), self.tmp)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "r", "98628.html")))
        msg = open(os.path.join(self.tmp, "telegram.txt"), encoding="utf-8").read()
        self.assertIn("한온시스템", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
