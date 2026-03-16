from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
    context = browser.contexts[0]
    
    for i, tab in enumerate(context.pages):
        print(f"[{i}] {tab.url}")
    
    # IAMS 탭 찾기
    page = None
    for tab in context.pages:
        if "iacportal.knu.ac.kr" in tab.url or "iams.knu.ac.kr" in tab.url:
            page = tab
            break
    
    print(f"\n선택된 탭: {page.url}")
    
    # 테이블 확인
    result = page.evaluate("""
        () => {
            const rows = document.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
            return Array.from(rows).map(r => {
                const cell = r.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                return cell ? cell.innerText.trim() : 'N/A';
            });
        }
    """)
    print(f"금액 목록: {result}")