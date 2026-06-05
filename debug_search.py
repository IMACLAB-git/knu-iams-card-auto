"""
IAMS 그리드 탐색 디버그 스크립트
- Chrome이 이미 실행 중이고 IAMS 카드목록 화면이 열려 있어야 함
- 그리드 구조 확인 → 행 스캔 → 마우스 휠 스크롤 테스트
"""
import time
from playwright.sync_api import sync_playwright

CDP_URL       = "http://localhost:9222"
GRID_ID       = "mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody"
GRID_OUTER_ID = "mf_tac_layout_contents_MRG0201_body_grd_list"


def connect():
    p = sync_playwright().start()
    browser = p.chromium.connect_over_cdp(CDP_URL)
    ctx = browser.contexts[0]
    page = next((t for t in ctx.pages if "iams.knu.ac.kr" in t.url), None)
    if not page:
        print("IAMS 탭을 찾지 못했습니다. 현재 열린 탭:")
        for t in ctx.pages:
            print(f"  {t.url}")
        p.stop()
        return None, None, None
    print(f"IAMS 탭: {page.url}\n")
    return p, browser, page


def step1_grid_check(page):
    print("=" * 50)
    print("STEP 1: 그리드 기본 확인")
    print("=" * 50)

    # 바깥 div bounding_box
    bbox = page.locator(f"#{GRID_OUTER_ID}").bounding_box()
    print(f"  바깥 div bounding_box : {bbox}")

    # tbody bounding_box
    bbox_tbody = page.locator(f"#{GRID_ID}").bounding_box()
    print(f"  tbody   bounding_box  : {bbox_tbody}")

    # JS로 존재 여부 & 행 수
    info = page.evaluate(f"""
        () => {{
            const outer = document.getElementById('{GRID_OUTER_ID}');
            const tbody = document.getElementById('{GRID_ID}');
            if (!tbody) return {{outerFound: !!outer, tbodyFound: false}};
            const allRows    = tbody.querySelectorAll('tr[data-tr-id]');
            const visRows    = tbody.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
            const sample = [];
            visRows.forEach((row, i) => {{
                if (i >= 5) return;
                const dt  = row.querySelector('td[col_id="CONFM_DE"] nobr');
                const amt = row.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                sample.push((dt?.innerText||'?') + ' / ' + (amt?.innerText||'?'));
            }});
            return {{
                outerFound: !!outer,
                tbodyFound: true,
                totalRows: allRows.length,
                visibleRows: visRows.length,
                sample: sample
            }};
        }}
    """)
    print(f"  JS 분석 결과         : {info}")
    return bbox


def step2_scroll_test(page, bbox):
    print("\n" + "=" * 50)
    print("STEP 2: 마우스 휠 스크롤 테스트")
    print("=" * 50)

    if not bbox:
        print("  바깥 div bbox 없음 → 스크롤 테스트 불가")
        return

    cx = bbox["x"] + bbox["width"]  / 2
    cy = bbox["y"] + bbox["height"] / 2
    print(f"  그리드 중앙: ({cx:.0f}, {cy:.0f})")

    def get_visible_rows():
        return page.evaluate(f"""
            () => {{
                const tbody = document.getElementById('{GRID_ID}');
                if (!tbody) return [];
                const rows = tbody.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
                return Array.from(rows).map(r => {{
                    const dt  = r.querySelector('td[col_id="CONFM_DE"] nobr');
                    const amt = r.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                    return (dt?.innerText||'?') + ' / ' + (amt?.innerText||'?');
                }});
            }}
        """)

    before = get_visible_rows()
    print(f"  스크롤 전 행 ({len(before)}개): {before[:3]}{'...' if len(before) > 3 else ''}")

    # 맨 위로
    page.mouse.move(cx, cy)
    page.mouse.wheel(0, -99999)
    time.sleep(0.8)
    top = get_visible_rows()
    print(f"  맨위 리셋 후  ({len(top)}개): {top[:3]}{'...' if len(top) > 3 else ''}")

    # 아래로 3번
    for i in range(3):
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, 300)
        time.sleep(0.3)
        rows = get_visible_rows()
        print(f"  휠 {i+1}회 후  ({len(rows)}개): {rows[:3]}{'...' if len(rows) > 3 else ''}")

    after = get_visible_rows()
    changed = after != top
    status = "OK - 작동함" if changed else "FAIL - 변화 없음 (스크롤 안 됨)"
    print(f"\n  스크롤 동작 여부: {status}")


def step3_find_row(page, amount_str: str, purchase_date: str):
    print("\n" + "=" * 50)
    print(f"STEP 3: 행 매칭 테스트 ({purchase_date} / {amount_str})")
    print("=" * 50)

    result = page.evaluate(f"""
        () => {{
            const normDate = s => s ? s.trim().replace(/[.]/g, '-') : '';
            const tbody = document.getElementById('{GRID_ID}');
            if (!tbody) return {{found: false, reason: 'no_tbody'}};
            const rows = tbody.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
            for (const row of rows) {{
                const amtCell  = row.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                const dateCell = row.querySelector('td[col_id="CONFM_DE"] nobr');
                if (amtCell && amtCell.innerText.trim() === '{amount_str}' &&
                    dateCell && normDate(dateCell.innerText) === '{purchase_date}') {{
                    return {{found: true, amt: amtCell.innerText.trim(), dt: dateCell.innerText.trim()}};
                }}
            }}
            return {{found: false, rows: rows.length}};
        }}
    """)
    print(f"  결과: {result}")


def step4_list_all_rows(page):
    """전체 가시 행 목록 출력"""
    print("\n" + "=" * 50)
    print("STEP 4: 현재 가시 행 전체 목록")
    print("=" * 50)
    rows = page.evaluate(f"""
        () => {{
            const tbody = document.getElementById('{GRID_ID}');
            if (!tbody) return [];
            const rows = tbody.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
            return Array.from(rows).map(r => {{
                const dt  = r.querySelector('td[col_id="CONFM_DE"] nobr');
                const amt = r.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                return (dt?.innerText||'?') + ' / ' + (amt?.innerText||'?');
            }});
        }}
    """)
    for i, r in enumerate(rows):
        print(f"  [{i+1:2d}] {r}")
    if not rows:
        print("  (행 없음)")


if __name__ == "__main__":
    p, browser, page = connect()
    if not page:
        exit(1)

    try:
        bbox = step1_grid_check(page)
        step4_list_all_rows(page)
        step2_scroll_test(page, bbox)

        # ── 첫 번째 행 데이터로 매칭 테스트 ──────────────────
        first = page.evaluate(f"""
            () => {{
                const tbody = document.getElementById('{GRID_ID}');
                if (!tbody) return null;
                const row = tbody.querySelector('tr[data-tr-id]:not([style*="display: none"])');
                if (!row) return null;
                const dt  = row.querySelector('td[col_id="CONFM_DE"] nobr');
                const amt = row.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                return {{dt: dt?.innerText?.trim(), amt: amt?.innerText?.trim()}};
            }}
        """)
        if first and first.get("dt") and first.get("amt"):
            step3_find_row(page, first["amt"], first["dt"])
        else:
            print("\n  첫 번째 행 데이터를 읽지 못했습니다.")

    finally:
        p.stop()
        print("\n완료.")
