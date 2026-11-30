# -*- coding: utf-8 -*-
r"""
네이버 쇼핑 검색 — 01_candidates 만들기

검색 방식은 .env 의 SEARCH_MODE 로 고른다 (기본 browser).
 - browser : Playwright로 실제 네이버쇼핑 화면(창이 보이는 headful)을 띄워 상품 카드 추출.
             로그인 세션은 data/naver_session.json 에 저장해 다음 실행 때 재사용.
             요청 간격 3초 이상, 한 번에 최대 3페이지.
             차단·캡차가 뜨면 우회하지 않고 멈춘 뒤 "사람 확인 필요"로 표시(종료코드 2).
 - api     : 네이버 공식 검색 API(shop.json). NAVER_CLIENT_ID/SECRET 필요.
 - mock    : 네트워크 없이 tests/fixtures/candidates_sample.json 사용.
 - both    : browser + api 둘 다 (CLI 에서만, 비교용)

결과는 _workspace/poc_result.json, _workspace/01_candidates.json 에 저장된다.
이 스크립트는 검색만 한다. 결제/구매 버튼은 어디에서도 누르지 않는다.

사용 (Windows PowerShell):
  python scripts\naver_poc.py "무선청소기"                 # .env 의 SEARCH_MODE (기본 browser)
  python scripts\naver_poc.py "무선청소기" --mode api
  python scripts\naver_poc.py "무선청소기" --pages 2
"""
import os
import re
import sys
import json
import time
import argparse
import urllib.request
import urllib.parse

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from dotenv import load_dotenv

from naver_common import (
    ROOT, SESSION_FILE, now, save, detect_block,
    launch_browser, new_naver_context,
)

load_dotenv(os.path.join(ROOT, ".env"))

SEARCH_MODES = ("browser", "api", "mock")
DEFAULT_MODE = "browser"
MAX_PAGES = 3            # 한 번에 최대 3페이지
MIN_INTERVAL_SEC = 3.0   # 요청 간격 3초 이상
NEEDS_HUMAN_LABEL = "사람 확인 필요"
MOCK_FILE = os.path.join(ROOT, "tests", "fixtures", "candidates_sample.json")


def strip_tags(s):
    return re.sub("<.*?>", "", s or "")


def get_search_mode():
    """.env 의 SEARCH_MODE. 비었거나 잘못된 값이면 browser."""
    mode = (os.environ.get("SEARCH_MODE") or DEFAULT_MODE).strip().lower()
    return mode if mode in SEARCH_MODES else DEFAULT_MODE


def run_api(query, display=10):
    """네이버 공식 검색 API(쇼핑). 키 없으면 건너뛴다."""
    cid = os.environ.get("NAVER_CLIENT_ID")
    secret = os.environ.get("NAVER_CLIENT_SECRET")
    if not cid or not secret:
        return {"ok": False, "reason": "NAVER_CLIENT_ID/SECRET 환경변수 없음 -> API 모드 건너뜀"}
    url = "https://openapi.naver.com/v1/search/shop.json?" + urllib.parse.urlencode(
        {"query": query, "display": display, "sort": "asc"}
    )
    req = urllib.request.Request(
        url,
        headers={"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": secret},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "reason": f"API 호출 실패: {e}"}
    items = []
    for it in data.get("items", []):
        items.append({
            "title": strip_tags(it.get("title", "")),
            "lprice": it.get("lprice"),       # 최저가(표시가, 참고용)
            "hprice": it.get("hprice"),
            "mall": it.get("mallName"),
            "link": it.get("link"),
            "productId": it.get("productId"),
            "brand": it.get("brand"),
            "maker": it.get("maker"),
            "category": it.get("category3") or it.get("category2"),
        })
    return {"ok": len(items) > 0, "count": len(items), "items": items}


def run_mock(query):
    """네트워크 없이 픽스처 후보를 돌려준다 (검색어만 바꿔 끼움)."""
    if not os.path.exists(MOCK_FILE):
        return {"ok": False, "reason": f"mock 픽스처 없음: {MOCK_FILE}"}
    with open(MOCK_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    items = [{k: v for k, v in it.items() if k != "rank"} for it in data.get("items", [])]
    return {"ok": len(items) > 0, "count": len(items), "items": items,
            "notes": [f"mock 데이터 (검색어 '{query}' 와 무관한 샘플)"]}


# 상품 카드 셀렉터 (네이버 개편 시 수선 필요)
_CARD_SELECTORS = [
    'div[class*=product_item]',
    'div[class*=basicList_item]',
    'div[class*=adProduct_item]',
    'li[class*=product]',
]


def _search_url(query, page_no):
    return ("https://search.shopping.naver.com/search/all?"
            + urllib.parse.urlencode({"query": query, "pagingIndex": page_no}))


def _wait_interval(last_ts):
    """직전 요청으로부터 최소 MIN_INTERVAL_SEC 가 지나도록 대기."""
    if last_ts is None:
        return
    gap = time.monotonic() - last_ts
    if gap < MIN_INTERVAL_SEC:
        time.sleep(MIN_INTERVAL_SEC - gap)


def _extract_cards(page, limit):
    cards, matched = [], None
    for sel in _CARD_SELECTORS:
        cards = page.query_selector_all(sel)
        if cards:
            matched = sel
            break
    items = []
    for c in cards[:limit]:
        txt = (c.inner_text() or "")[:300]
        link_el = c.query_selector("a")
        href = link_el.get_attribute("href") if link_el else None
        price = None
        m = re.search(r"([0-9][0-9,]{3,})\s*원", txt)
        if m:
            price = m.group(1).replace(",", "")
        items.append({"text": txt, "price_guess": price, "link": href})
    return items, matched, len(cards)


def run_browser(query, limit=10, pages=1):
    """Playwright(headful)로 네이버쇼핑 검색결과 1~3페이지에서 상품 카드를 추출한다.

    - 창은 항상 보이게 연다 (naver_common.launch_browser).
    - 세션: data/naver_session.json 로드 → 끝나면 다시 저장(로그인 유지).
    - 페이지 이동마다 최소 3초 간격.
    - 차단·캡차 감지 시 즉시 멈추고 needs_human=True, reason="사람 확인 필요".
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        return {"ok": False, "reason": f"playwright 미설치: {e}"}

    pages = max(1, min(int(pages or 1), MAX_PAGES))
    result = {"ok": False, "items": [], "notes": [], "pages_read": 0}
    with sync_playwright() as p:
        try:
            browser = launch_browser(p)
        except Exception as e:
            return {"ok": False, "reason": f"브라우저 실행 불가(내장/시스템 크롬 모두 실패): {e}"}
        ctx = new_naver_context(browser)
        if os.path.exists(SESSION_FILE):
            result["notes"].append("세션 파일 로드됨 (로그인 유지)")
        page = ctx.new_page()
        last_ts = None
        try:
            for page_no in range(1, pages + 1):
                _wait_interval(last_ts)
                last_ts = time.monotonic()
                page.goto(_search_url(query, page_no), timeout=30000,
                          wait_until="domcontentloaded")
                page.wait_for_timeout(3500)
                title = page.title()
                body = (page.inner_text("body") or "")[:800]
                result["notes"].append(f"p{page_no} page_title: {title}")

                # 차단/캡차 -> 우회하지 않고 멈춤
                if detect_block(body, title):
                    result["needs_human"] = True
                    result["reason"] = f"{NEEDS_HUMAN_LABEL}: {page_no}페이지에서 차단/보안확인 화면"
                    result["sample_body"] = body
                    break

                room = limit * pages - len(result["items"])
                items, matched, total = _extract_cards(page, min(limit, room))
                result["pages_read"] = page_no
                if matched:
                    result["notes"].append(f"p{page_no} matched_selector: {matched} ({total})")
                if not items:
                    if page_no == 1:
                        result["reason"] = "상품 카드 셀렉터 매칭 0개 -> 셀렉터 수선 필요"
                        result["sample_body"] = body
                    break
                result["items"].extend(items)
            result["ok"] = len(result["items"]) > 0 and not result.get("needs_human")
            # 로그인 세션 저장 (다음 실행 때 재사용). 비밀번호는 저장되지 않는다.
            try:
                os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
                ctx.storage_state(path=SESSION_FILE)
                result["notes"].append("세션 저장됨")
            except Exception as e:
                result["notes"].append(f"세션 저장 실패: {e}")
        except Exception as e:
            result["reason"] = f"브라우저 실행/이동 실패: {e}"
        finally:
            browser.close()
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="네이버 쇼핑 검색 (01_candidates)")
    ap.add_argument("query", help="검색어 (예: 무선청소기)")
    ap.add_argument("--mode", choices=list(SEARCH_MODES) + ["both"], default=None,
                    help="검색 방식 (생략하면 .env 의 SEARCH_MODE, 기본 browser)")
    ap.add_argument("--pages", type=int, default=1,
                    help=f"브라우저로 읽을 페이지 수 (최대 {MAX_PAGES})")
    args = ap.parse_args(argv)
    mode = args.mode or get_search_mode()

    out = {"query": args.query, "ts": now(), "mode": mode}
    if mode in ("api", "both"):
        out["api"] = run_api(args.query)
    if mode in ("browser", "both"):
        out["browser"] = run_browser(args.query, pages=args.pages)
    if mode == "mock":
        out["mock"] = run_mock(args.query)

    path = save(out, "poc_result.json")

    # 01_candidates.json 저장 (상품 상세 크롤러 입력용)
    items_for_cands, src = [], None
    for key in ("browser", "api", "mock"):
        if key in out and out[key].get("ok"):
            items_for_cands, src = out[key].get("items", []), key
            break
    if items_for_cands:
        cands = {
            "query": out["query"],
            "ts": out["ts"],
            "source": src,
            "items": [dict(it, rank=i + 1) for i, it in enumerate(items_for_cands)],
        }
        cands_path = save(cands, "01_candidates.json")
        print(f"[후보 저장] {cands_path}  ({len(items_for_cands)}건)")

    # 콘솔 요약
    print("=" * 50)
    print(f"검색어: {args.query}  ({out['ts']})  mode={mode}")
    for key in ("api", "browser", "mock"):
        if key not in out:
            continue
        r = out[key]
        print(f"[{key.upper():<7}] ok={r.get('ok')}  items={len(r.get('items', []))}"
              f"  {r.get('reason', '')}")
        for note in r.get("notes", []):
            print(f"          - {note}")
    print(f"[저장됨] {path}")
    print("=" * 50)

    if out.get("browser", {}).get("needs_human"):
        print(f"[{NEEDS_HUMAN_LABEL}] 열린 브라우저에서 직접 보안확인을 끝낸 뒤 다시 실행하세요.")
        return 2
    return 0 if items_for_cands else 1


if __name__ == "__main__":
    sys.exit(main())
