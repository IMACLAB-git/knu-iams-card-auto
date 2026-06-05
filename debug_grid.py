"""
IAMS 그리드 DOM 구조 진단 스크립트
- IAMS 카드목록 화면이 열린 상태에서 실행하세요
"""
from playwright.sync_api import sync_playwright

CDP_URL = "http://localhost:9222"
GRID_ID = "mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody"

with sync_playwright() as p:
    try:
        browser = p.chromium.connect_over_cdp(CDP_URL)
    except Exception as e:
        print(f"Chrome 연결 실패: {e}")
        exit()

    ctx = browser.contexts[0] if browser.contexts else None
    iams_page = next((t for t in (ctx.pages if ctx else []) if "iams.knu.ac.kr" in t.url), None)
    if not iams_page:
        print("IAMS 탭이 열려있지 않습니다. IAMS 카드목록 화면을 먼저 열어주세요.")
        exit()

    print("=" * 60)
    print(f"IAMS 탭: {iams_page.url}")
    print("=" * 60)

    result = iams_page.evaluate(f"""
        () => {{
            const out = {{}};

            // 1. GRID_ID 존재 여부
            const tbody = document.getElementById('{GRID_ID}');
            out.gridFound = !!tbody;

            if (!tbody) {{
                // 비슷한 ID 탐색
                const allTbody = [...document.querySelectorAll('tbody[id]')]
                    .map(el => el.id)
                    .filter(id => id.includes('grd') || id.includes('list') || id.includes('tbody'));
                out.similarIds = allTbody.slice(0, 10);
                return out;
            }}

            // 2. 전체 tr 개수
            const allRows = tbody.querySelectorAll('tr');
            out.totalRows = allRows.length;

            // 3. data-tr-id 속성 있는 tr
            const trWithDataId = tbody.querySelectorAll('tr[data-tr-id]');
            out.rowsWithDataTrId = trWithDataId.length;

            // 4. 첫 번째 행의 속성과 자식 td
            if (allRows[0]) {{
                const firstTr = allRows[0];
                out.firstRowAttrs = [...firstTr.attributes].map(a => a.name + '=' + a.value);
                const tds = firstTr.querySelectorAll('td');
                out.tdCount = tds.length;
                if (tds[0]) {{
                    out.firstTdAttrs = [...tds[0].attributes].map(a => a.name + '=' + a.value);
                }}
                // PUCHAS_AMT 컬럼 있는지
                out.hasPuchasAmt = !!firstTr.querySelector('td[col_id="PUCHAS_AMT"]');
                // col_id 속성 있는 td 목록
                const colIds = [...firstTr.querySelectorAll('td[col_id]')].map(td => td.getAttribute('col_id'));
                out.colIds = colIds;
            }}

            // 5. 보이는 행 수 (display:none 제외)
            const visibleRows = tbody.querySelectorAll('tr:not([style*="display: none"])');
            out.visibleRows = visibleRows.length;

            // 6. 첫 번째 보이는 행의 금액/날짜 텍스트 샘플
            if (visibleRows[0]) {{
                const amtCell = visibleRows[0].querySelector('td[col_id="PUCHAS_AMT"] nobr');
                const dateCell = visibleRows[0].querySelector('td[col_id="CONFM_DE"] nobr');
                out.firstVisibleAmt  = amtCell ? amtCell.innerText.trim() : 'NOT FOUND';
                out.firstVisibleDate = dateCell ? dateCell.innerText.trim() : 'NOT FOUND';
            }}

            return out;
        }}
    """)

    print("\n[ 그리드 진단 결과 ]")
    for k, v in result.items():
        print(f"  {k}: {v}")

    if not result.get("gridFound"):
        print("\n⚠ GRID_ID가 DOM에 없습니다!")
        print("  비슷한 tbody ID 목록:", result.get("similarIds", []))
        print("\n  → GRID_ID 상수를 위 목록 중 하나로 수정하거나,")
        print("    IAMS 카드목록 화면에서 F12 → tbody[id] 로 직접 확인하세요.")
    elif result.get("rowsWithDataTrId", 0) == 0:
        print("\n⚠ data-tr-id 속성이 있는 tr이 없습니다!")
        print("  첫 행 속성:", result.get("firstRowAttrs", []))
        print("  → _try_match() 의 tr[data-tr-id] 셀렉터가 맞지 않습니다.")
    elif not result.get("hasPuchasAmt"):
        print("\n⚠ col_id='PUCHAS_AMT' 를 가진 td가 없습니다!")
        print("  실제 col_id 목록:", result.get("colIds", []))
        print("  → td[col_id='PUCHAS_AMT'] 셀렉터를 수정하세요.")
    else:
        print("\n✅ 그리드 구조 정상 — 포커스/스크롤 문제일 가능성이 높습니다.")

    print("\n[ ArrowDown 키보드 포커스 테스트 ]")
    # 그리드 첫 셀 클릭 시도
    click_result = iams_page.evaluate(f"""
        () => {{
            const tbody = document.getElementById('{GRID_ID}');
            if (!tbody) return 'grid_not_found';
            const cell = tbody.querySelector('tr:not([style*="display: none"]) td');
            if (!cell) return 'no_visible_cell';
            cell.click();
            cell.focus();
            return 'clicked: ' + (cell.id || cell.className || cell.tagName);
        }}
    """)
    print(f"  JS 클릭 결과: {click_result}")
    print("  → ArrowDown 3회 전송...")
    for i in range(3):
        import time
        iams_page.keyboard.press("ArrowDown")
        time.sleep(0.3)

    # 이동 후 선택된 행 확인
    after_result = iams_page.evaluate(f"""
        () => {{
            const tbody = document.getElementById('{GRID_ID}');
            if (!tbody) return {{}};
            // 선택/포커스 된 행 찾기
            const selectedRow = tbody.querySelector('tr.selected, tr[selected], tr:focus, tr.active, tr[class*="select"]');
            return {{
                selectedRowClass: selectedRow ? selectedRow.className : 'NONE',
                selectedRowId: selectedRow ? selectedRow.id : 'NONE',
                focusedEl: document.activeElement ? document.activeElement.tagName + '#' + document.activeElement.id : 'none'
            }};
        }}
    """)
    print(f"  ArrowDown 후 상태: {after_result}")
