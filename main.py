#!/usr/bin/env python3
"""네이버금융 증권사 기업리포트 → 요약 페이지 생성 + 텔레그램 발송.

2026-12-03 고도화:
  * 수집 경로 교체 — 예전 HTML 목록(finance.naver.com/research/company_list.naver)은
    m.stock.naver.com 으로 리다이렉트되며 표가 사라져 0건이었다. JSON API로 교체.
  * PDF 전체 페이지 추출(기존 앞 4쪽 → 전체, 공시·컴플라이언스 문구는 잘라냄).
  * 요약을 '3줄'에서 '핵심 1줄 + 3포인트 + 주제별 사실' 구조로 바꿔
    원문 내용은 유지하면서 같은 사실이 두 번 나오지 않게 함(중복 제거는 코드에서 한 번 더).
  * 텔레그램은 HTML 서식 + 길이 초과 시 태그를 닫아 분할 발송.
"""
from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

# ---------------------------------------------------------------- 설정
LIST_API = "https://m.stock.naver.com/api/research/company"
DETAIL_API = "https://m.stock.naver.com/api/research/company/{rid}"
UA = {"User-Agent": "Mozilla/5.0"}
KST = timezone(timedelta(hours=9))
DB, OUT = "data/db.json", "docs"

SITE = os.getenv("SITE_URL", "").rstrip("/")
ADC = os.getenv("ADSENSE_CLIENT", "")
ADS = os.getenv("ADSENSE_SLOT", "")
TGT = os.getenv("TG_TOKEN", "")
TGC = os.getenv("TG_CHAT", "")
MX = int(os.getenv("MAX_PER_RUN", "12"))
MDL = os.getenv("MODEL", "claude-sonnet-5")
STRICT = os.getenv("QG_STRICT", "") == "1"   # 1이면 품질 게이트 실패 항목은 발행하지 않음

MAX_PAGES = 4          # 목록 수집 페이지 수
PAGE_SIZE = 40
BODY_CHARS = 40000     # 요약 모델에 넘길 본문 상한
MAX_SECS, MAX_FACTS, MAX_FACT = 6, 4, 72
TG_LIMIT = 3800        # 텔레그램 4,096자 제한에 여유를 둔 값
TG_FACTS = int(os.getenv("TG_FACTS", "2"))   # 텔레그램에서 주제당 보여줄 사실 수(1~4)
TG_CHAR_LIMIT = int(os.getenv("TG_CHAR_LIMIT", "1500"))  # 텔레그램 본문 글자 예산

FILLERS = (
    "중요합니다", "중요하다", "주목할 필요가 있습니다", "주목할 필요가 있다", "주목된다",
    "주목됩니다", "흐름입니다", "흐름이다", "부각된 상황입니다", "부각된다", "부각됩니다",
    "판단됩니다", "판단된다", "라고 할 수 있겠습니다", "라고 판단한다", "시사합니다",
    "의미가 있습니다", "전망입니다", "기대됩니다",
)

# ---------------------------------------------------------------- 공통 유틸
def load_db() -> dict:
    if os.path.exists(DB):
        with open(DB, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_db(d: dict) -> None:
    os.makedirs("data", exist_ok=True)
    tmp = DB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB)


def esc(s) -> str:
    return html.escape(str(s or ""))


def squeeze(s: str) -> str:
    """줄바꿈은 살리고 연속 공백만 정리."""
    s = re.sub(r"[ \t\u00a0]+", " ", s or "")
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def cut(s: str, limit: int) -> str:
    """문자 수 상한. 문장·단어 경계에서 자른다."""
    s = (s or "").strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    for sep in (". ", "。", ", ", " "):
        i = head.rfind(sep)
        if i >= limit * 0.6:
            return head[:i].rstrip(" ,·-") + ("…" if sep == " " else ".")
    return head.rstrip() + "…"


def sig(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣%.]", "", s or "")


def nums_of(text: str) -> set[str]:
    """비교용 수치 집합. 쉼표는 제거하고 소수점은 유지."""
    out = set()
    for n in re.findall(r"\d+(?:[.,:]\d+)*", text or ""):
        out.add(n.replace(",", ""))
    return out


def similar(a: str, b: str) -> bool:
    """같은 사실을 두 번 쓰지 않기 위한 판정."""
    a, b = sig(a), sig(b)

    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 8 or len(b) < 8:
        return False
    if a in b or b in a:
        return min(len(a), len(b)) / max(len(a), len(b)) > 0.6
    na, nb = nums_of(a), nums_of(b)
    if len(na & nb) >= 2 and na == nb and SequenceMatcher(None, a, b).ratio() >= 0.45:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.82


def strip_filler(s: str) -> str:
    """사실이 없는 마무리 문구를 끝에서 제거."""
    s = squeeze(s).lstrip("•·-▪–*").strip()
    changed = True
    while changed:
        changed = False
        for f in FILLERS:
            for tail in (f + ".", f, f + " "):
                if s.endswith(tail):
                    s = s[: -len(tail)].rstrip(" ,·-–")
                    changed = True
                    break
            if changed:
                break
    return s.strip()


def clean_fact(s: str, limit: int = MAX_FACT) -> str:
    s = strip_filler(s)
    s = re.sub(r"\s*[-–—]\s*$", "", s)
    s = re.sub(r"[。]+$", "", s).strip()
    if len(s) < 8:
        return ""
    return cut(s, limit)


# ---------------------------------------------------------------- 수집
def fetch_list(pages: int = MAX_PAGES, size: int = PAGE_SIZE) -> list[dict]:
    """신규 리포트 목록. (구) company_list.naver HTML 파싱 → JSON API."""
    items, seen = [], set()
    for page in range(1, pages + 1):
        r = requests.get(LIST_API, params={"page": page, "pageSize": size}, headers=UA, timeout=20)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        for x in rows:
            rid = str(x.get("researchId") or "")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            items.append({
                "rid": rid,
                "nm": x.get("itemName", "").strip(),
                "ti": x.get("title", "").strip(),
                "br": x.get("brokerName", "").strip(),
                "dt": x.get("writeDate", "").strip(),
                "cat": x.get("category", "종목분석"),
            })
    return items


def fetch_detail(rid: str) -> dict:
    r = requests.get(DETAIL_API.format(rid=rid), headers=UA, timeout=20)
    r.raise_for_status()
    c = r.json().get("researchContent") or {}
    op = (c.get("opinion") or "").strip()
    if op in ("없음", "-", "N/A"):
        op = ""
    cp_raw = c.get("priceAtWriteDate")
    cp = ""
    if isinstance(cp_raw, (int, float)) and cp_raw:
        cp = f"{int(cp_raw):,}원"
    elif isinstance(cp_raw, str) and re.fullmatch(r"[\d,]+", cp_raw.strip() or ""):
        cp = f"{int(cp_raw.replace(',', '')):,}원"
    return {
        "pdf": c.get("attachUrl", "") or "",
        "op": op,
        "cp": cp,
        "md": BeautifulSoup(c.get("content") or "", "html.parser").get_text(" ", strip=True),
    }


def trim_body(text: str) -> str:
    """컴플라이언스 공시·반복 머리글·쪽번호를 걷어내 본문만 남긴다."""
    for mark in ("[ Compliance Notice ]", "[Compliance Notice]", "[ 투자의견 변동 내역 ]"):
        i = text.find(mark)
        if i > 0:
            text = text[:i]

    lines, count = [], {}
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            lines.append("")
            continue
        if len(s) < 120:
            count[s] = count.get(s, 0) + 1
        lines.append(s)

    kept = []
    for line in lines:
        if not line:
            kept.append("")
            continue
        if count.get(line, 0) >= 3:          # 페이지마다 되풀이되는 머리글
            continue
        if re.fullmatch(r"\d{1,3}", line):   # 쪽번호
            continue
        if line in ("(다음 페이지 계속)", "(다음페이지 계속)"):
            continue
        kept.append(line)
    return squeeze("\n".join(kept))


def pdf_text(url: str, max_chars: int = BODY_CHARS) -> str:
    """PDF 전체 페이지 텍스트. 페이지 표시([p.N])를 남겨 근거 추적이 되게 한다."""
    if not url:
        return ""
    raw = requests.get(url, headers=UA, timeout=60).content
    reader = PdfReader(io.BytesIO(raw))
    raws = []
    for i, page in enumerate(reader.pages):
        try:
            raws.append((i + 1, page.extract_text() or ""))
        except Exception:
            raws.append((i + 1, ""))

    count = {}
    for _, t in raws:
        for line in t.split("\n"):
            s = line.strip()
            if s and len(s) < 120:
                count[s] = count.get(s, 0) + 1

    out = []
    for n, t in raws:
        for mark in ("[ Compliance Notice ]", "[Compliance Notice]", "[ 투자의견 변동 내역 ]"):
            i = t.find(mark)
            if i >= 0:
                t = t[:i]
        kept = []
        for line in t.split("\n"):
            s = line.strip()
            if not s:
                continue
            if count.get(s, 0) >= 3 or re.fullmatch(r"\d{1,3}", s):
                continue
            if s in ("(다음 페이지 계속)", "(다음페이지 계속)"):
                continue
            kept.append(s)
        body = squeeze("\n".join(kept))
        if body:
            out.append(f"[p.{n}]\n{body}")
    return "\n".join(out)[:max_chars]


# ---------------------------------------------------------------- 요약 프롬프트
PROMPT = """증권사 기업분석 리포트를 개인투자자용으로 정리한다. 아래 원문을 읽고 JSON만 출력한다. 설명·코드블록 금지.

[원칙]
- 원문에 있는 내용만 쓴다. 없는 수치·전망·해석을 만들지 않는다. "검토/계획/전망" 단계는 그대로 표기한다.
- 같은 사실(수치·사건·발언)은 한 번만 쓴다. 다른 곳에서 다시 숫자로 반복하지 않는다.
- 핵심 1줄(hl)은 결론만 쓴다. 본문 첫 항목을 그대로 옮겨 쓰지 않는다.
- 원문의 주제 순서를 따르지 말고, 읽는 사람이 이해하기 쉬운 순서로 다시 묶는다.
  (예: 주가 움직임 → 신사업/성장 축 → 본업 → 실적·밸류에이션 → 리스크)
- 컴플라이언스 공시, 투자등급 기준 설명, 애널리스트 연락처, 그림·도표 캡션은 요약하지 않는다.
- 사실이 없는 마무리 문장("중요합니다", "흐름입니다", "부각된 상황입니다", "판단됩니다")을 쓰지 않는다.
- 원문 문장을 그대로 베끼지 말고 본인 표현으로 다시 쓴다. 문장은 40자 안팎, 한 줄에 정보 하나.

[분량]
- secs 3~6개, 각 항목 f 2~4줄, 한 줄 72자 이내. 전체 사실 분량 900~1,500자.
- 원문의 주요 논점과 핵심 수치는 모두 담는다. 세부 잡음(개별 고객사 나열, 각주)은 병합한다.

[형식]
{
 "hl": "한 줄 결론 (60자 이내)",
 "kpi": {"op":"투자의견(예: Buy(유지))","tp":"목표주가","cp":"현재주가","up":"상승여력"},
 "secs": [{"t":"소제목 (18자 이내)","f":["사실 1줄","사실 1줄"]}],
 "rk": "리스크 1줄 (60자 이내)",
 "cav": ["이 요약에만 해당하는 유의사항 (없으면 빈 배열)"],
 "nums": ["본문에서 실제로 사용한 수치를 원문 표기 그대로"]
}

종목: __NM__ / 제목: __TI__ / 증권사: __BR__ / 작성일: __DT__
본문:
__BODY__
"""


def build_prompt(meta: dict, body: str) -> str:
    return (PROMPT.replace("__NM__", meta.get("nm", ""))
                  .replace("__TI__", meta.get("ti", ""))
                  .replace("__BR__", meta.get("br", ""))
                  .replace("__DT__", meta.get("dt", ""))
                  .replace("__BODY__", body))


def ask_llm(client, prompt: str) -> dict:
    m = client.messages.create(model=MDL, max_tokens=2000,
                               messages=[{"role": "user", "content": prompt}])
    raw = "".join(x.text for x in m.content if getattr(x, "type", "") == "text")
    return parse_json(raw)


def parse_json(raw: str) -> dict:
    s = re.sub(r"```(?:json)?|```", "", raw or "").strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("JSON 없음")
    return json.loads(s[i:j + 1])


def summarize(client, item: dict, body: str) -> dict:
    """1회 재시도 포함. 실패하면 예외."""
    fallback = item.get("md", "") or body[:800]
    if not body.strip():
        body = fallback
    last = None
    for attempt in range(2):
        try:
            raw = ask_llm(client, build_prompt(item, body))
            out = normalize(raw)
            if not out["hl"]:
                raise ValueError("hl 비어 있음")
            issues = quality_gate(out, body)
            blocking = [x for x in issues if x.startswith("원문에 없는 수치")]
            if blocking and attempt == 0:
                raise ValueError("; ".join(blocking))
            out["issues"] = issues
            return out
        except Exception as ex:      # noqa: BLE001 - 재시도 후 상위에서 skip
            last = ex
            time.sleep(2)
    raise RuntimeError(f"요약 실패: {last}")


# ---------------------------------------------------------------- 정규화(중복 제거)
def normalize(raw: dict) -> dict:
    hl = cut(strip_filler(str(raw.get("hl", ""))), 60)
    seen = [hl] if hl else []

    secs = []
    for sec in raw.get("secs") or []:
        title = cut(squeeze(str(sec.get("t", ""))), 20) or "요점"
        facts = []
        for f in sec.get("f") or []:
            f = clean_fact(str(f))
            if not f or any(similar(f, s) for s in seen):
                continue
            facts.append(f)
            seen.append(f)
            if len(facts) >= MAX_FACTS:
                break
        if facts:
            same = next((x for x in secs if similar(x["t"], title) and
                         SequenceMatcher(None, sig(x["t"]), sig(title)).ratio() > 0.9), None)
            if same:
                same["f"].extend(x for x in facts if not any(similar(x, y) for y in same["f"]))
            else:
                secs.append({"t": title, "f": facts})
        if len(secs) >= MAX_SECS:
            break

    if not secs and hl:                       # 구조가 깨져도 최소한의 페이지는 만든다
        secs = [{"t": "요점", "f": [hl]}]

    pts, pseen = [], [hl] if hl else []
    for p in raw.get("pts") or []:
        p = clean_fact(str(p), 60)
        if p and not any(similar(p, s) for s in pseen):
            pts.append(p)
            pseen.append(p)
        if len(pts) >= 3:
            break
    if not pts:
        pts = [f for sec in secs[:3] for f in sec["f"][:1]][:3]

    rk = cut(strip_filler(str(raw.get("rk", ""))), 60)
    if rk and any(similar(rk, s) for s in seen):
        rk = ""
    cav = []
    for c in raw.get("cav") or []:
        c = clean_fact(str(c), 70)
        if c and not any(similar(c, s) for s in cav):
            cav.append(c)

    kpi = raw.get("kpi") or {}
    return {
        "hl": hl,
        "kpi": {k: cut(squeeze(str(kpi.get(k, ""))), 20) for k in ("op", "tp", "cp", "up")},
        "pts": pts,
        "secs": secs,
        "rk": rk,
        "cav": cav[:3],
        "nums": [str(n) for n in (raw.get("nums") or [])][:60],
    }


def quality_gate(s: dict, src: str = "") -> list[str]:
    """발송 전 자동 점검. 치명적 항목은 '원문에 없는 수치'뿐(엄격 모드에서 차단)."""
    issues = []
    facts = [f for sec in s.get("secs", []) for f in sec.get("f", [])]
    body = " ".join([s.get("hl", "")] + facts + s.get("pts", []) + [s.get("rk", "")])
    size = len(re.sub(r"\s", "", body))

    if size < 300:
        issues.append(f"분량 부족 {size}자 — 원문 내용 누락 의심")
    if size > 2600:
        issues.append(f"분량 초과 {size}자 — 중복 또는 장황")

    src_nums = nums_of(src)
    halluc = [n for n in s.get("nums", []) if n.replace(",", "") not in src_nums]
    if halluc:
        issues.append("원문에 없는 수치: " + ", ".join(halluc[:8]))

    if src_nums and s.get("nums"):
        miss = [n for n in s.get("nums", []) if n.replace(",", "") in src_nums]
        if not miss:
            issues.append("수치 인용 0건 — 원문 수치 반영 실패")

    worst = 0.0
    for i, a in enumerate(facts):
        for b in facts[i + 1:]:
            if similar(a, b):
                worst = max(worst, SequenceMatcher(None, sig(a), sig(b)).ratio())
    if worst >= 0.86:
        issues.append(f"중복 의심 문장 유사도 {worst:.2f}")

    filler = [f for f in facts if any(x in f for x in FILLERS)]
    if filler:
        issues.append(f"무정보 문장 {len(filler)}건: " + filler[0][:30])

    for sec in s.get("secs", []):
        if not sec.get("t"):
            issues.append("소제목 없음")
    return issues


# ---------------------------------------------------------------- 렌더링
def tpl(name: str) -> str:
    with open(name, encoding="utf-8") as f:
        return f.read()


def ad() -> str:
    if not ADC:
        return '<div class="adph">광고 영역</div>'
    return (f'<ins class="adsbygoogle" style="display:block" data-ad-client="{esc(ADC)}" '
            f'data-ad-slot="{esc(ADS)}" data-ad-format="auto" data-full-width-responsive="true"></ins>'
            '<script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>')


def ad_head() -> str:
    return (f'<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js'
            f'?client={esc(ADC)}" crossorigin="anonymous"></script>') if ADC else ""


def kpi_html(kpi: dict) -> str:
    labels = (("op", "투자의견"), ("tp", "목표주가"), ("cp", "현재주가"), ("up", "상승여력"))
    return "".join(f'<div class="kv"><span>{lab}</span><b>{esc(kpi.get(k))}</b></div>'
                   for k, lab in labels if kpi.get(k))


def secs_html(secs: list[dict]) -> str:
    out = []
    for i, sec in enumerate(secs, 1):
        lis = "".join(f"<li>{esc(f)}</li>" for f in sec["f"])
        out.append(f'<section class="sec"><h2><i>{i}</i>{esc(sec["t"])}</h2>'
                   f'<ul class="fs">{lis}</ul></section>')
    return "".join(out)


def render_page(key: str, item: dict, out_dir: str = OUT) -> str:
    s = item["s"]
    kpi = s.get("kpi") or {}
    secs = s.get("secs") or [{"t": "요점", "f": s.get("pts", [])}]
    cav = "".join(f"<li>{esc(c)}</li>" for c in s.get("cav", []))
    desc = cut(" ".join(s.get("pts", []) or [f for x in secs for f in x["f"]]), 150)

    repl = {
        "{{T}}": esc(f'{item["nm"]} | {s.get("hl", "")} - {item["br"]}'),
        "{{D}}": esc(desc),
        "{{NM}}": esc(item["nm"]),
        "{{BR}}": esc(item["br"]),
        "{{DT}}": esc(item["dt"]),
        "{{TI}}": esc(item["ti"]),
        "{{CAT}}": (f' · {esc(item["cat"])}' if item.get("cat") else ""),
        "{{HL}}": esc(s.get("hl", "")),
        "{{MT}}": kpi_html(kpi),
        "{{SEC}}": secs_html(secs),
        "{{RK}}": (f'<p class="rk">리스크 · {esc(s["rk"])}</p>' if s.get("rk") else ""),
        "{{CAV}}": (f'<aside class="cav"><b>유의</b><ul>{cav}</ul></aside>' if cav else ""),
        "{{PDF}}": esc(item.get("pdf", "")),
        "{{AD}}": ad(),
        "{{ADH}}": ad_head(),
        "{{CAN}}": esc(f'{SITE}/r/{key}.html') if SITE else "",
    }
    page = tpl("tpl.html")
    for a, b in repl.items():
        page = page.replace(a, b)
    os.makedirs(f"{out_dir}/r", exist_ok=True)
    path = f"{out_dir}/r/{key}.html"
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    return path


def telegram_html(item: dict, per_sec: int = 2, limit: int = 1500) -> str:
    """텔레그램 1건. 주제별 핵심을 압축해 담고 전문은 링크로 보낸다.

    같은 사실을 페이지와 똑같이 반복하지 않도록, 각 주제에서 앞선 1~2줄만 쓴다.
    길이 예산(1,500자)을 넘으면 주제당 1줄로 줄인다(총량은 그대로, 중복만 감소).
    """
    s, kpi = item["s"], item["s"].get("kpi") or {}
    head = f'<b>{esc(item["nm"])}</b> · {esc(item["br"])}'
    meta = " · ".join(x for x in (
        esc(kpi.get("op", "")),
        f'목표 {esc(kpi["tp"])}' if kpi.get("tp") else "",
        f'현재 {esc(kpi["cp"])}' if kpi.get("cp") else "",
        f'({esc(kpi["up"])})' if kpi.get("up") else "",
    ) if x)

    def build(n: int) -> str:
        lines = [head]
        if meta:
            lines.append(meta)
        lines += ["", f'<b>{esc(s.get("hl", ""))}</b>', ""]
        for sec in s.get("secs", []):
            lines.append(f'<b>{esc(sec["t"])}</b>')
            lines += [f"▪ {esc(f)}" for f in sec["f"][:n]]
            lines.append("")
        if s.get("rk"):
            lines.append(f'리스크 · {esc(s["rk"])}')
        if SITE:
            lines += ["", f'<a href="{esc(f"{SITE}/r/{item["key"]}.html")}">리포트 전문 보기 →</a>']
        return "\n".join(lines).strip()

    msg = build(per_sec)
    n = per_sec
    while len(msg) > limit and n > 1:      # 예산에 맞는 가장 큰 n을 찾는다
        n -= 1
        msg = build(n)
    return msg


TAG_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9]*)[^>]*>")


def split_html(text: str, limit: int = TG_LIMIT) -> list[str]:
    """길이 초과 시 줄 단위로 나누되, 열린 태그를 닫고 다음 조각에서 다시 연다."""
    if len(text) <= limit:
        return [text]
    parts, cur, stack = [], "", []
    for line in text.split("\n"):
        add = ("\n" if cur else "") + line
        if len(cur) + len(add) > limit and cur:
            parts.append(cur + "".join(f"</{t}>" for t in reversed(stack)))
            cur = "".join(f"<{t}>" for t in stack) + line
        else:
            cur += add
        for m in TAG_RE.finditer(line):
            name = m.group(1).lower()
            if m.group(0).startswith("</"):
                if name in stack:
                    stack.remove(name)
            elif name not in ("br", "hr", "img"):
                stack.append(name)
    if cur:
        parts.append(cur + "".join(f"</{t}>" for t in reversed(stack)))
    return parts


def send_telegram(text: str, token: str = "", chat: str = "") -> list[dict]:
    token, chat = token or TGT, chat or TGC
    if not (token and chat):
        return []
    sent = []
    for chunk in split_html(text):
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": chunk, "parse_mode": "HTML",
                                "disable_web_page_preview": False}, timeout=20)
        try:
            payload = r.json()
        except Exception:                       # noqa: BLE001
            payload = {}
        sent.append({"ok": payload.get("ok"), "id": payload.get("result", {}).get("message_id"),
                     "chars": len(chunk)})
        if not payload.get("ok"):
            print("telegram-fail", payload.get("description"), len(chunk))
        time.sleep(3)
    return sent


# ---------------------------------------------------------------- 목록 페이지
def render_index(d: dict, out_dir: str = OUT) -> None:
    its = sorted(d.items(), key=lambda x: x[1].get("ts", 0), reverse=True)[:150]
    rows = "".join(
        f'<a class="row" href="r/{k}.html"><span class="nm">{esc(v["nm"])}</span>'
        f'<span class="hl">{esc(v["s"].get("hl", ""))}</span>'
        f'<span class="mu">{esc(v["br"])} {esc(v["dt"])}</span></a>' for k, v in its)
    page = (tpl("idx.html").replace("{{ROWS}}", rows).replace("{{ADH}}", ad_head())
            .replace("{{AD}}", ad()).replace("{{UP}}", datetime.now(KST).strftime("%Y-%m-%d %H:%M")))
    os.makedirs(out_dir, exist_ok=True)
    with open(f"{out_dir}/index.html", "w", encoding="utf-8") as f:
        f.write(page)
    with open(f"{out_dir}/sitemap.xml", "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + (f"<url><loc>{SITE}/</loc></url>" if SITE else "")
                + "".join(f"<url><loc>{SITE}/r/{k}.html</loc></url>" for k, _ in its) + "</urlset>")
    with open(f"{out_dir}/robots.txt", "w", encoding="utf-8") as f:
        f.write(f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n")
    if ADC:
        with open(f"{out_dir}/ads.txt", "w", encoding="utf-8") as f:
            f.write(f"google.com, {ADC.replace('ca-', '')}, DIRECT, f08c47fec0942fa0\n")
    open(f"{out_dir}/.nojekyll", "w").close()


# ---------------------------------------------------------------- 실행
def build_item(meta: dict) -> dict:
    """목록 1건 → 상세·PDF·요약까지. 요약은 호출부에서."""
    det = fetch_detail(meta["rid"])
    body = pdf_text(det["pdf"]) or det["md"]
    return {**meta, **det, "body": body}


def run(limit: int | None = None) -> dict:
    import anthropic

    d = load_db()
    client = anthropic.Anthropic()
    done, stats = [], {"new": 0, "skip": 0, "fail": 0, "warn": 0}

    for meta in fetch_list():
        if len(done) >= (limit or MX):
            break
        key = meta["rid"]
        if key in d:
            continue
        try:
            item = build_item(meta)
            if not item["body"].strip():
                raise ValueError("본문 추출 실패")
            item["s"] = summarize(client, item, item["body"])
        except Exception as ex:                      # noqa: BLE001
            print("skip", meta["nm"], ex)
            stats["skip" if "요약 실패" in str(ex) else "fail"] += 1
            continue

        issues = item["s"].pop("issues", [])
        if issues:
            stats["warn"] += 1
            print("gate", key, "|", " / ".join(issues))
        if STRICT and any(x.startswith("원문에 없는 수치") for x in issues):
            print("strict-skip", key, meta["nm"])
            stats["skip"] += 1
            continue

        item["key"] = key
        item["ts"] = time.time()
        item.pop("body", None)
        render_page(key, item)
        d[key] = item
        done.append(key)
        stats["new"] += 1
        print("ok", key, meta["nm"], stats)

    for key in reversed(done):
        send_telegram(telegram_html(d[key], per_sec=TG_FACTS, limit=TG_CHAR_LIMIT))
    save_db(d)
    render_index(d)
    print("done", stats)
    return stats


def preview(path: str, out_dir: str = "preview") -> None:
    """LLM 없이 요약 JSON만으로 페이지·텔레그램 문안을 미리 본다."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    item = {**data["meta"], "s": normalize(data["s"]), "key": data["meta"].get("rid", "preview")}
    p = render_page(item["key"], item, out_dir)
    msg = telegram_html(item)
    os.makedirs(out_dir, exist_ok=True)
    with open(f"{out_dir}/telegram.txt", "w", encoding="utf-8") as f:
        f.write(msg)
    print("page:", p)
    print("telegram chars:", len(msg), "parts:", len(split_html(msg)))
    print("-" * 40)
    print(msg)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="증권사 리포트 요약 봇")
    ap.add_argument("--limit", type=int, help="이번 실행에서 처리할 최대 건수")
    ap.add_argument("--preview", help="요약 JSON 파일로 페이지·텔레그램 문안 미리보기")
    ap.add_argument("--out", default="preview", help="미리보기 출력 폴더")
    a = ap.parse_args(argv)
    if a.preview:
        preview(a.preview, a.out)
        return 0
    run(a.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
