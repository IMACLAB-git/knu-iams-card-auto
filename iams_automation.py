"""
경북대 IAMS 카드사용 자동 등록 스크립트
- 네이버페이 PDF에서 품목 추출
- IAMS 카드목록과 금액+날짜로 매칭
- 1페이지(기본정보) + 2페이지(품목등록) 자동 작성
"""

import pdfplumber
import re
import time
import os
import pyperclip
from pathlib import Path
from playwright.sync_api import sync_playwright


# ─────────────────────────────────────────
# 1. PDF 파싱
# ─────────────────────────────────────────

def _normalize_name(name: str) -> str:
    """품명 정규화: 대소괄호+내용, 국산/국내생산 제거"""
    name = re.sub(r'\[.*?\]', '', name)
    name = re.sub(r'\(.*?\)', '', name)
    name = re.sub(r'국내생산|국산', '', name)
    return re.sub(r'\s{2,}', ' ', name).strip()


def parse_naver_pdf(pdf_path: str) -> dict:
    """
    네이버페이 영수증 PDF에서 구매 정보 추출
    - 품목명 + 옵션(규격) + 금액 파싱
    - 배송비 추출 → 첫 번째 품목 단가에 합산
    - 총액 = 상품금액 합계 + 배송비
    """
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)

    lines = [l.strip() for l in text.split("\n") if l.strip()]
    items = []
    shipping_fee = 0

    # ── 배송비 추출 ─────────────────────────────
    for line in lines:
        ship_match = re.search(r'배송비\s*(무료|0원|[\d,]+원)', line)
        if ship_match:
            val = ship_match.group(1)
            if val not in ("무료", "0원"):
                shipping_fee = int(val.replace("원", "").replace(",", ""))
            break

    # ── 품목 추출 ─────────────────────────────
    # 형식 A (영수증): 품명 → 옵션 → 금액원
    # 형식 B (주문상세): 품명 → 옵션 N개 (+금액원) → 금액원 → N개
    skip_keywords = ["카드영수증", "현금영수증", "배송비", "신용카드", "네이버페이", "영수증",
                     "배송조회", "구매확정", "반품요청", "교환요청", "배송준비중", "주문번호",
                     "결제정보", "포인트", "스마트런", "더 알아보기"]
    i = 0
    while i < len(lines):
        line = lines[i]

        # 금액 라인 감지: "32,500원" 또는 "847,800원"
        amount_match = re.match(r'^([\d,]+)원$', line)
        if amount_match:
            amount = int(amount_match.group(1).replace(",", ""))
            if amount == 0:
                i += 1
                continue

            name = ""
            spec = ""
            quantity = 1

            # 다음 줄에 "N개" 수량 있는지 확인 (형식 B)
            if i + 1 < len(lines):
                qty_match = re.match(r'^(\d+)개$', lines[i + 1])
                if qty_match:
                    quantity = int(qty_match.group(1))

            if i >= 2:
                prev1 = lines[i - 1]  # 바로 위
                prev2 = lines[i - 2]  # 두 줄 위

                # 결제완료 형식: "수량 N개" 줄이 바로 위
                qty_line = re.match(r'^수량\s*(\d+)개$', prev1)
                # 네이버페이 영수증 형식: "N개" 단독 줄이 바로 위 (품명 → N개 → 금액원)
                qty_only_line = re.match(r'^(\d+)개$', prev1)

                if qty_line:
                    quantity = int(qty_line.group(1))
                    # 수량 줄 위에서 품명 찾기 (결제확인번호 등 노이즈 건너뜀)
                    noise_pat = re.compile(r'^결제\s*확인\s*번호|^수량\s*\d+개$')
                    for j in range(i - 2, max(i - 7, -1), -1):
                        cand = lines[j]
                        if noise_pat.search(cand) or any(kw in cand for kw in skip_keywords):
                            continue
                        name = cand
                        break

                elif qty_only_line:
                    # "N개" 단독 줄이 금액 바로 위 → prev2가 품명
                    quantity = int(qty_only_line.group(1))
                    name = prev2

                else:
                    # 옵션 패턴 감지
                    is_spec = bool(re.search(
                        r'^옵션\s|선택\d*[:：]|[:：].{1,30}$|mm|\(\+[\d,]+원\)|[A-Z]{2,}-\d',
                        prev1
                    ))

                    if is_spec:
                        # 옵션 줄에서 수량 추출: "2개" 패턴
                        qty_in_spec = re.search(r'(\d+)개', prev1)
                        if qty_in_spec:
                            quantity = int(qty_in_spec.group(1))

                        # 옵션 줄에서 핵심 규격값만 추출
                        spec_clean = re.sub(r'^옵션\s*', '', prev1)
                        spec_clean = re.sub(r'\d+개\s*\(\+[\d,]+원\)', '', spec_clean).strip()
                        spec_clean = re.sub(r'\(\+[\d,]+원\)', '', spec_clean).strip()
                        spec = spec_clean
                        name = prev2
                    elif not _normalize_name(prev1):
                        # 정규화 후 빈 줄(조건부무료 등) → 위 줄이 품명
                        name = prev2
                    else:
                        name = prev1

            elif i >= 1:
                name = lines[i - 1]

            name = _normalize_name(name)

            # 노이즈 필터
            if name and not any(kw in name for kw in skip_keywords) and amount > 0:
                items.append({
                    "name": name,
                    "spec": spec,
                    "quantity": quantity,
                    "unit_price": amount // quantity if quantity > 1 else amount,
                    "amount": amount,
                    "unit": "EA"
                })
        i += 1

    # ── 배송비 → 수량 1개 중 가장 비싼 품목에 합산 ──
    if shipping_fee > 0 and items:
        # 수량 1개인 품목 중 가장 비싼 것 찾기
        qty1_items = [item for item in items if item["quantity"] == 1]
        if qty1_items:
            target = max(qty1_items, key=lambda x: x["unit_price"])
        else:
            target = items[0]  # 수량 1개인 게 없으면 첫 번째에 합산
        target["unit_price"] += shipping_fee
        target["amount"]     += shipping_fee

    # ── 총액 계산 ──────────────────────────────
    total_amount = sum(item["amount"] for item in items)

    # ── 날짜 추출 ──────────────────────────────
    # 1순위: 주문번호에서 추출 (YYYYMMDD + 숫자)
    purchase_date = ""

    # 같은 줄: "주문번호 2026031165569440"
    order_match = re.search(r'주문번호\s*(\d{8})\d+', text)
    if order_match:
        d8 = order_match.group(1)
        purchase_date = f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"

    # 별도 줄: "주문번호\n구매영수증\n2026030578774280"
    if not purchase_date:
        for i, line in enumerate(lines):
            if line.strip() == "주문번호":
                # 이후 몇 줄 안에서 16자리 숫자 찾기
                for j in range(i+1, min(i+4, len(lines))):
                    num_match = re.match(r'^(\d{8})\d+$', lines[j].strip())
                    if num_match:
                        d8 = num_match.group(1)
                        purchase_date = f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"
                        break
                break

    # 2순위: 날짜 패턴으로 추출
    if not purchase_date:
        date_match = re.search(r'(\d{2,4})[.\-]\s*(\d{1,2})[.\-]\s*(\d{1,2})', text)
        if date_match:
            y, m, d = date_match.group(1), date_match.group(2), date_match.group(3)
            if len(y) == 2:
                y = "20" + y
            purchase_date = f"{y}-{m.zfill(2)}-{d.zfill(2)}"

    # ── 적요는 LLMWorker에서 처리 ──────────────
    return {
        "purchase_date": purchase_date,
        "total_amount": total_amount,
        "shipping_fee": shipping_fee,
        "items": items,
        "summary": "",
        "pdf_path": pdf_path
    }


def _summarize_text(text: str, max_len: int = 15, mode: str = "name", context: str = "") -> str:
    """
    Ollama로 텍스트를 max_len자 이내로 변환
    mode = "name" : 품명 (일반 명사 위주)
    mode = "spec" : 규격 (수치/모델ID 위주)
    Ollama 미실행 시 앞 max_len자로 fallback
    """
    # spec 모드: "레이블: 값" 단일 패턴이면 레이블만 규칙으로 제거 (복합 spec은 LLM으로)
    if mode == "spec" and '/' not in text:
        m = re.match(r'^[^:：]{1,10}[:：]\s*(.+)$', text)
        if m:
            text = m.group(1).strip()

    if len(text) <= max_len:
        return text

    import urllib.request, json

    if mode == "name":
        # 따옴표 없는 형식으로 stop="\n" 만 사용 (따옴표 stop과 충돌 방지)
        prompt = (
            '무조건 한글 또는 영어로 최대 명사 두개로 작성'
            '상품명에서 핵심 일반명사만 추출 (브랜드·모델번호·수치·재질·수식어 제거):\n'
            '규칙: 특정 기기(로봇, 드론, RC카)용 부품이면 "[기기]용 [부품명]" 형식으로 출력한다.\n'
            '카본 쿼드콥터 프레임 → 드론용 프레임\n'
            'ESC 변속기 500Hz OPTO → 변속기\n'
            '알루미늄 프로파일 3030 블랙 100mm 절단가공 → 알루미늄프로파일\n'
            '리튬폴리머 배터리 2200mAh 3S → 배터리\n'
            '스테인리스 육각볼트 너트 세트 50개입 → 볼트너트\n'
            '알루미늄 L형 브라켓 → 브라켓\n'
            '컬러 점퍼선 assorted 140pcs → 점퍼선\n'
            f'{text} →'
        )
    else:  # spec
        # 입력·출력을 줄바꿈으로 분리 → 모델이 단일 값만 생성
        # context(품명)가 있으면 함께 제공해 품명 내 규격 정보도 활용
        ctx_line = f'품명: {context}\n' if context else ''
        prompt = (
            '규격 텍스트(+품명 참고)에서 핵심 수치/코드만 한 줄로 추출:\n\n'
            '품명: 알루미늄 프로파일 3030 블랙 100mm\n규격: 절단치수: 250 / 규격: 3030블랙 / 길이: 100mm\n→ 3030블랙/100mm\n\n'
            '품명: M3 스테인리스 볼트너트\n규격: 색상: 검정 / 사이즈: M3×10\n→ M3×10\n\n'
            '품명: 리니어 액추에이터\n규격: 스트록길이: 400mm\n→ 400mm\n\n'
            '품명: 조립용 브라켓\n규격: 브라켓 선택: L형\n→ L형\n\n'
            '품명: 리튬폴리머 배터리\n규격: 용량: 2200mAh / 전압: 11.1V / 셀: 3S\n→ 2200mAh/11.1V\n\n'
            f'{ctx_line}규격: {text}\n→'
        )

    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": 0, "num_predict": 20, "stop": ["\n"]}
    }).encode()

    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            summary = result.get("response", "").strip().strip('"').strip()
            return summary[:max_len] if summary else _fallback_summarize(text, max_len, mode)
    except:
        return _fallback_summarize(text, max_len, mode)


def _fallback_summarize(text: str, max_len: int, mode: str) -> str:
    """Ollama 미사용 시 규칙 기반 요약"""
    if mode == "name":
        # 앞쪽 단어를 max_len 이하로 최대한 담기 (단어 중간 자르기 방지)
        words = text.split()
        result = ""
        for w in words:
            candidate = (result + " " + w).strip() if result else w
            if len(candidate) > max_len:
                break
            result = candidate
        return result if result else text[:max_len]
    else:  # spec
        # "콜론: 값" 패턴에서 값만 추출, 없으면 앞 max_len자
        m = re.search(r'[:：]\s*([^/:：\n]+)', text)
        if m:
            val = m.group(1).strip()
            return val[:max_len]
        return text[:max_len]



OLLAMA_URL   = "http://localhost:11434"
OLLAMA_MODEL = "gemma3:12b"# 대안: gemma3:27b


def make_summary(items: list) -> str:
    """
    적요 생성: 가장 비싼 품목의 품명을 품명 요약 + 외 N건
    """
    if not items:
        return ""

    count = len(items)
    most_expensive = max(items, key=lambda x: x["amount"])
    keyword = _summarize_text(most_expensive["name"], max_len=10, mode="name")

    return f"{keyword} 외 {count-1}건" if count > 1 else keyword



def parse_invoice_pdf(pdf_path: str) -> dict:
    """
    거래명세서 PDF 파싱 (pdfplumber 테이블 추출)
    총액 = 공급가액 + 세액 (부가세 포함 카드결제액)
    """
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        tables = []
        for page in pdf.pages:
            tables.extend(page.extract_tables() or [])

    # 날짜
    purchase_date = ""
    date_match = re.search(r'(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일', text)
    if date_match:
        y, m, d = date_match.group(1), date_match.group(2), date_match.group(3)
        purchase_date = f"{y}-{m.zfill(2)}-{d.zfill(2)}"

    # 총액 (부가세 포함)
    total_amount = 0
    total_match = re.search(r'총\s*합계.*?₩\s*([\d,]+)', text)
    if not total_match:
        total_match = re.search(r'원정.*?[\\₩]\s*([\d,]+)', text)
    if total_match:
        total_amount = int(total_match.group(1).replace(",", ""))

    # 품목 테이블 찾기: '품 목' 헤더가 있는 테이블
    items = []
    item_table = None
    for tbl in tables:
        for row in tbl:
            if row and any(c and re.search(r'품\s*목', str(c)) for c in row):
                item_table = tbl
                break
        if item_table:
            break

    if item_table:
        header_found = False
        for row in item_table:
            # 헤더 행 건너뜀
            if not header_found:
                if row and any(c and re.search(r'품\s*목', str(c)) for c in row):
                    header_found = True
                continue
            # 소계/합계 행에서 중단
            if row[0] and re.search(r'소\s*계|합\s*계', str(row[0])):
                break
            # NO 컬럼이 숫자인 행만
            try:
                int(str(row[0]).strip())
            except:
                continue
            name = _normalize_name(str(row[1]).strip() if row[1] else "")
            spec = str(row[2]).strip() if row[2] else ""
            qty_s   = str(row[3]).strip() if len(row) > 3 and row[3] else "1"
            supply_s = str(row[5]).strip() if len(row) > 5 and row[5] else "0"
            tax_s    = str(row[6]).strip() if len(row) > 6 and row[6] else "0"
            if not name:
                continue
            try:
                quantity = int(qty_s) if qty_s else 1
                supply   = int(supply_s.replace(",", "").replace("₩", "")) if supply_s else 0
                tax      = int(tax_s.replace(",", "").replace("₩", "")) if tax_s else 0
            except:
                continue
            amount     = supply + tax
            unit_price = amount // quantity if quantity > 0 else amount
            if amount > 0:
                items.append({
                    "name": name,
                    "spec": spec,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "amount": amount,
                    "unit": "EA"
                })

    return {
        "purchase_date": purchase_date,
        "total_amount": total_amount,
        "shipping_fee": 0,
        "items": items,
        "summary": "",
        "pdf_path": pdf_path
    }


def parse_receipt_pdf(pdf_path: str) -> dict:
    """PDF 형식 자동 감지 후 적합한 파서 호출"""
    with pdfplumber.open(pdf_path) as pdf:
        sample = pdf.pages[0].extract_text() or ""
    if re.search(r'거\s*래\s*명\s*세\s*서', sample):
        return parse_invoice_pdf(pdf_path)
    return parse_naver_pdf(pdf_path)


# ─────────────────────────────────────────
# 2. 여러 PDF → 목록 매칭
# ─────────────────────────────────────────

def load_all_pdfs(folder_path: str) -> list:
    """폴더 내 모든 PDF 파싱"""
    results = []
    for pdf_file in Path(folder_path).glob("*.pdf"):
        print(f"  파싱 중: {pdf_file.name}")
        try:
            data = parse_receipt_pdf(str(pdf_file))
            if data["items"]:
                results.append(data)
                print(f"    → {data['total_amount']:,}원 / {len(data['items'])}개 품목")
            else:
                print(f"    ⚠ 품목 추출 실패")
        except Exception as e:
            print(f"    ❌ 오류: {e}")
    # summary는 OLLAMA_MODEL/URL이 정의된 후에 호출되므로 여기서 계산
    for data in results:
        if not data.get("summary"):
            data["summary"] = make_summary(data["items"])
    return results


# ─────────────────────────────────────────
# 3. IAMS 자동화
# ─────────────────────────────────────────

class IAMSAutomation:
    def __init__(self, row_count: int = 100):
        self.base_url = "https://iams.knu.ac.kr/"
        self.row_count = row_count  # 카드목록 총 행 수 (스크롤 횟수 제어)
        
        # 1페이지 고정값 (재료비 기준) - 필요시 수정
        self.PAGE1_DEFAULTS = {
            "재원출처": "한국연구재단(본연구비)",
            "예산세목": "연구재료비",
            "연계비목": "연구 재료구입비 및 제",  # 드롭다운 텍스트 앞부분
            "내역구분": "물품",
            "세금종류": "부가세(불공제)",
        }

    def run(self, pdf_list: list):
        """Playwright 브라우저 실행 → 로그인 대기 → pdf_list 순차 처리"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=False, channel="chrome")
            page = browser.new_page()
            page.goto(self.base_url)

            input("\n  브라우저에서 로그인 후 카드목록 화면으로 이동하세요.\n  준비되면 Enter: ")

            success, fail = 0, 0
            for i, pdf_data in enumerate(pdf_list, 1):
                print(f"\n[{i}/{len(pdf_list)}] {pdf_data['total_amount']:,}원 처리 중...")
                try:
                    self._process_one(page, pdf_data)
                    success += 1
                    print(f"  ✅ 완료")
                except Exception as e:
                    fail += 1
                    print(f"  ❌ 실패: {e}")

            print(f"\n처리 결과: 성공 {success}건 / 실패 {fail}건")
            input("완료. Enter를 누르면 브라우저를 닫습니다: ")
            browser.close()

    def _process_one(self, page, pdf_data: dict):
        """카드 1건 처리: 매칭 → 1페이지 → 2페이지"""
        prefix = self.W2_PREFIX

        # Step 1: 목록에서 해당 행 찾기 + 내역등록 클릭
        print("  [1] 행 매칭 중...")
        self._click_matching_row(page, pdf_data)
        time.sleep(1.5)

        # Step 2: 1페이지 작성
        print("  [2] 1페이지 작성 중...")
        self._fill_page1(page, pdf_data)
        print("  [2] 1페이지 완료")

        # Step 3: "다음" 버튼 클릭 (ID → 텍스트 순 fallback)
        print("  [3] 다음 버튼 클릭 중...")
        next_result = page.evaluate(f"""
            () => {{
                const byId = document.getElementById('{prefix}btn_next');
                if (byId) {{ byId.click(); return 'id'; }}
                for (const el of document.querySelectorAll('input[type="button"],button,a')) {{
                    const t = (el.value || el.textContent || '').trim();
                    if (t === '다음' && el.offsetParent !== null) {{ el.click(); return 'text'; }}
                }}
                return 'not_found';
            }}
        """)
        print(f"  [3] 다음 버튼: {next_result}")
        time.sleep(2.0)

        # Step 4: 2페이지 품목 등록
        print("  [4] 2페이지 품목 등록 중...")
        self._fill_page2(page, pdf_data)
        print("  [4] 2페이지 완료")

    def _click_button(self, page, label: str):
        """버튼 텍스트로 클릭 (input / button / a 태그 모두 탐색)"""
        result = page.evaluate(f"""
            () => {{
                const selectors = ['input[type="button"]', 'input[type="submit"]', 'button', 'a'];
                for (const sel of selectors) {{
                    for (const el of document.querySelectorAll(sel)) {{
                        const t = (el.value || el.textContent || el.title || '').trim();
                        if ((t === '{label}' || el.title === '{label}') && el.offsetParent !== null) {{
                            el.click();
                            return sel + ':' + t;
                        }}
                    }}
                }}
                return 'not_found';
            }}
        """)
        print(f"    버튼 '{label}': {result}")
        time.sleep(0.3)

    def _click_matching_row(self, page, pdf_data: dict):
        """
        금액+날짜로 카드목록 행 매칭 후 클릭.

        WebSquare 그리드 구조 (DOM 분석 결과):
          - 그리드 바깥 div: #grd_list  (500×250px, overflow:hidden, WebSquare 이벤트 핸들러)
          - 바깥 div 내부 모든 요소: overflow:hidden → scrollTop 방식 불가
          - 스크롤: 마우스 휠을 grd_list 바깥 div 위에서 dispatch → WebSquare가 table top 조정
          - 바깥 div 좌표: page.locator('#grd_list').bounding_box() 으로 정확히 획득 가능
            (tbody는 overflow:hidden 내부라 CDP 모드에서 None 반환 → 이전 버그)
        """
        amount_str = f"{pdf_data['total_amount']:,}"
        purchase_date = pdf_data.get("purchase_date", "")
        GRID_ID       = 'mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody'
        GRID_OUTER_ID = 'mf_tac_layout_contents_MRG0201_body_grd_list'

        page.bring_to_front()
        time.sleep(0.3)

        # 그리드 로딩 대기
        try:
            page.wait_for_selector(f'#{GRID_ID} tr[data-tr-id]', state='visible', timeout=10000)
        except Exception:
            pass
        time.sleep(1.0)

        # 가시 행 스캔 (page.evaluate = main frame, 그리드는 main frame에 있음)
        def _scan() -> dict:
            return page.evaluate(f"""
                () => {{
                    const normDate = s => s ? s.trim().replace(/[.]/g, '-') : '';
                    const tbody = document.getElementById('{GRID_ID}');
                    if (!tbody) return {{found: false, rows: 0, reason: 'no_tbody'}};
                    const rows = tbody.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
                    for (const row of rows) {{
                        const amtCell  = row.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                        const dateCell = row.querySelector('td[col_id="CONFM_DE"] nobr');
                        if (amtCell && amtCell.innerText.trim() === '{amount_str}' &&
                            dateCell && normDate(dateCell.innerText) === '{purchase_date}') {{
                            amtCell.parentElement.click();
                            return {{found: true, rows: rows.length}};
                        }}
                    }}
                    const first = rows[0];
                    return {{
                        found: false, rows: rows.length,
                        first: first
                            ? (first.querySelector('td[col_id="CONFM_DE"] nobr')?.innerText||'?')
                              + ' / '
                              + (first.querySelector('td[col_id="PUCHAS_AMT"] nobr')?.innerText||'?')
                            : 'none'
                    }};
                }}
            """)

        # ── 1차 스캔 (스크롤 없이) ──────────────────────
        result = _scan()
        print(f"  [매칭] 초기 스캔: {result}")
        if result.get('found'):
            print(f"  [매칭] 즉시 발견: {purchase_date} / {amount_str}")
        else:
            # ── 2차: 마우스 휠로 스크롤하며 재스캔 ─────────
            # bounding_box를 tbody 대신 바깥 div(명시적 크기)에서 가져옴 - 핵심 수정
            bbox = page.locator(f'#{GRID_OUTER_ID}').bounding_box()
            if not bbox:
                print(f"  [매칭] 경고: 바깥 div bounding_box 실패, 좌표 fallback 사용")
                bbox = {"x": 100, "y": 200, "width": 500, "height": 250}
            cx = bbox["x"] + bbox["width"]  / 2
            cy = bbox["y"] + bbox["height"] / 2
            print(f"  [매칭] 그리드 중앙: ({cx:.0f}, {cy:.0f})")

            # 맨 위로 리셋
            page.mouse.move(cx, cy)
            page.mouse.wheel(0, -99999)
            time.sleep(0.8)

            clicked = False
            prev_ids: set = set()
            for step in range(self.row_count):
                result = _scan()
                if result.get('found'):
                    clicked = True
                    print(f"  [매칭] {step+1}번째 스크롤 후 발견")
                    break

                # 현재 visible 행 ID 수집 (무한루프 방지: 새 행이 안 나오면 종료)
                cur_ids = set(page.evaluate(f"""
                    () => {{
                        const rows = document.querySelectorAll(
                            '#{GRID_ID} tr[data-tr-id]:not([style*="display: none"])');
                        return Array.from(rows).map((r,i) =>
                            (r.querySelector('td[col_id="CONFM_DE"] nobr')?.innerText||'') + ':' + i);
                    }}
                """))

                if step > 5 and cur_ids == prev_ids:
                    print(f"  [매칭] 더 이상 새 행 없음 — 중단 (step={step})")
                    break
                prev_ids = cur_ids

                page.mouse.move(cx, cy)
                page.mouse.wheel(0, 300)
                time.sleep(0.25)

            if not clicked:
                raise Exception(f"매칭 행 없음: {purchase_date} / {amount_str}")

        print(f"  → 매칭: {purchase_date} / {amount_str}")
        time.sleep(0.5)

        # 모달 사라질 때까지 대기
        try:
            page.wait_for_selector("#_modal", state="hidden", timeout=3000)
        except:
            pass
        time.sleep(0.3)

        # 내역등록 버튼 JS 클릭
        page.evaluate("document.getElementById('mf_tac_layout_contents_MRG0201_body_btn_new').click()")
        time.sleep(1)

    # w2selectbox ID prefix (HTML 분석 결과)
    # mf_tac_layout_contents_MRG0201_body_MRG0201P00_wframe_wfm_main_
    W2_PREFIX = "mf_tac_layout_contents_MRG0201_body_MRG0201P00_wframe_wfm_main_"

    # 1페이지 필드 ID 매핑 (HTML 분석 결과)
    PAGE1_FIELDS = {
        "재원출처": "sbx_FNRSC_CL_CODE",
        "예산세목": "sbx_EXPITM_CODE",
        "연계비목": "sbx_DETAIL_EXPITM_CODE",
        "내역구분": "sbx_RESTN_DETAIL_CODE",
        "세금종류": "sbx_TAXT_SE_CODE",
        "적요":     "ibx_DEMAND_ITMN",
    }

    def _fill_page1(self, page, pdf_data: dict):
        """1페이지 기본정보 작성 (w2selectbox 기반)"""
        d = self.PAGE1_DEFAULTS

        # 재원출처 (보통 이미 선택되어 있음 - 현재값 확인 후 다를 때만 변경)
        self._w2select(page, "sbx_FNRSC_CL_CODE", d["재원출처"])

        # 예산세목
        self._w2select(page, "sbx_EXPITM_CODE", d["예산세목"])
        time.sleep(0.8)  # 연계비목 옵션 로딩 대기

        # 연계비목 (예산세목 선택 후 동적 로딩)
        self._w2select(page, "sbx_DETAIL_EXPITM_CODE", d["연계비목"])

        # 내역구분
        self._w2select(page, "sbx_RESTN_DETAIL_CODE", d["내역구분"])

        # 세금종류
        self._w2select(page, "sbx_TAXT_SE_CODE", d["세금종류"])

        # 적요
        prefix = self.W2_PREFIX
        summary = pdf_data.get("summary", "")
        print(f"  [2] 적요: '{summary}'")
        field = f"#{prefix}ibx_DEMAND_ITMN"
        page.click(field)
        time.sleep(0.2)
        page.fill(field, summary)
        page.evaluate(f"""
            const el = document.getElementById('{prefix}ibx_DEMAND_ITMN');
            if (el) {{
                el.dispatchEvent(new Event('input',  {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }}
        """)
        page.keyboard.press("Tab")
        time.sleep(0.3)

    def _w2select(self, page, field_id: str, value: str):
        """
        w2selectbox 선택 (일반 <select>가 아닌 커스텀 컴포넌트)
        동작: 버튼 클릭 → 드롭다운 열림 → 텍스트 일치 항목 클릭
        """
        prefix = self.W2_PREFIX
        btn_id  = f"#{prefix}{field_id}_button"
        label_id = f"#{prefix}{field_id}_label"

        # 현재 선택값 확인 - 이미 맞으면 스킵
        try:
            current = page.locator(label_id).inner_text(timeout=1000).strip()
            if current == value:
                return
        except:
            pass

        # 버튼 클릭으로 드롭다운 열기
        page.click(btn_id)
        time.sleep(0.4)

        # 드롭다운 목록에서 텍스트 일치 항목 클릭
        # w2selectbox 드롭다운: id에 _itemTable 포함된 테이블
        item_table = f"#{prefix}{field_id}_itemTable"
        try:
            page.locator(item_table).locator(f"td:has-text('{value}')").first.click()
            time.sleep(0.3)
        except Exception as e:
            # 드롭다운이 다른 구조일 경우 텍스트로 fallback
            try:
                page.locator(f".w2selectbox_item:has-text('{value}')").first.click()
            except:
                print(f"    ⚠ w2selectbox 선택 실패 ({field_id} = {value}): {e}")

    def _fill_page2(self, page, pdf_data: dict):
        """
        2페이지 구입물품 등록 (HTML 분석 결과 기반)

        동작 순서:
          1. 소모품 라디오 선택
          2. 품목 수만큼 반복:
             - 신규 버튼 클릭 (첫 번째도 클릭 - 빈 폼 활성화)
             - 하단 입력폼에 품목 정보 입력
             - 그리드 목록에 반영 확인
          3. 완료 버튼 클릭
        """
        prefix = self.W2_PREFIX

        # 소모품 라디오 선택
        page.click(f"#{prefix}rdo_THNG_SE_CODE_input_1")
        time.sleep(0.3)

        items = pdf_data["items"]
        for idx, item in enumerate(items):
            print(f"    품목 {idx+1}/{len(items)}: {item['name'][:30]}...")

            # 알림창 떠있으면 먼저 닫기
            self._close_alert(page)

            # 품명 input 활성화 대기
            try:
                page.wait_for_selector(f"#{prefix}ibx_PRDNM", state="visible", timeout=3000)
            except:
                pass

            # 품목 입력
            self._fill_item_row(page, item)
            time.sleep(0.5)

            # 입력 후 알림창 닫기
            self._close_alert(page)

            # 마지막 품목이 아니면 신규 버튼 클릭
            if idx < len(items) - 1:
                time.sleep(0.5)  # 단위 선택 완전히 반영되도록 추가 대기
                page.evaluate(f"document.getElementById('{prefix}btn_new').click()")
                time.sleep(1.2)  # 다음 폼 활성화 대기

        # 마지막 품목 입력 반영 대기
        time.sleep(1.0)

        # 완료 버튼 클릭 (Playwright locator → JS fallback)
        print("  완료 버튼 클릭 시도...")
        clicked_complete = False
        try:
            btn = page.locator(f"#{prefix}btn_complete")
            if btn.is_visible(timeout=1000):
                btn.click()
                clicked_complete = True
                print("  완료: id btn_complete")
        except:
            pass

        if not clicked_complete:
            try:
                page.locator("text=완료").first.click(timeout=2000)
                clicked_complete = True
                print("  완료: text locator")
            except:
                pass

        if not clicked_complete:
            self._click_button(page, "완료")
            print("  완료: _click_button fallback")

        time.sleep(1.5)

        # 저장확인(예) → 정상처리(확인) 등 팝업이 없어질 때까지 반복 닫기
        self._dismiss_all_popups(page, first_wait=6000)
        time.sleep(1.0)

        # 카드사용등록 창 닫기 (빈 화면 남아있을 경우 대비)
        try:
            close_btn = "mf_tac_layout_contents_MRG0201_body_MRG0201P00_close"
            if page.locator(f"#{close_btn}").is_visible(timeout=2000):
                page.evaluate(f"document.getElementById('{close_btn}').click()")
                time.sleep(1.0)
        except:
            pass

        # 카드사용등록 창이 완전히 닫힐 때까지 대기
        try:
            page.wait_for_selector(
                "#mf_tac_layout_contents_MRG0201_body_MRG0201P00",
                state="hidden", timeout=5000
            )
        except:
            pass
        time.sleep(1.0)

    def _close_alert(self, page):
        """알림창(품명 필수입력 등) 떠있으면 확인 버튼 클릭해서 닫기"""
        prefix = self.W2_PREFIX
        try:
            confirm_btn = f"#{prefix}alert2_wframe_btn_confirm"
            if page.locator(confirm_btn).is_visible(timeout=500):
                page.evaluate(f"document.getElementById('{prefix}alert2_wframe_btn_confirm').click()")
                time.sleep(0.3)
        except:
            pass

    def _dismiss_all_popups(self, page, first_wait: int = 5000, max_tries: int = 15):
        """
        보이는 팝업 버튼(예/확인/OK)이 없어질 때까지 반복 클릭.
        저장확인(예) → 정상처리(확인) 등 팝업이 몇 개 중첩돼도 처리.
        """
        # 첫 팝업은 서버 응답을 기다려야 하므로 대기
        try:
            page.wait_for_selector(
                "a[id*='_wframe_btn_yes'], a[id*='_wframe_btn_confirm']",
                state="visible", timeout=first_wait
            )
        except:
            return  # 팝업 자체가 안 뜨면 그냥 종료

        for _ in range(max_tries):
            dismissed = page.evaluate("""
                () => {
                    const sels = [
                        'a[id*="_wframe_btn_yes"]',
                        'a[id*="_wframe_btn_confirm"]',
                        'a[id*="_wframe_btn_ok"]'
                    ];
                    for (const sel of sels) {
                        for (const btn of document.querySelectorAll(sel)) {
                            if (btn.offsetParent !== null && btn.style.display !== 'none') {
                                btn.dispatchEvent(new MouseEvent('click',
                                    {bubbles: true, cancelable: true}));
                                return true;
                            }
                        }
                    }
                    return false;
                }
            """)
            if not dismissed:
                break
            print(f"    팝업 닫기 ({_ + 1})")
            time.sleep(0.6)

    def _fill_item_row(self, page, item: dict):
        """
        2페이지 하단 품목 입력폼 채우기
        col_id 기반 확정 필드 ID (HTML 분석 결과):
          ibx_PRDNM    = 품명
          ibx_STNDRD_NM = 규격(모델명)
          ibx_QY       = 수량
          ibx_UNTPC    = 단가
          sbx_UNIT_CODE = 단위 (w2selectbox)
          ibx_SPLPC    = 공급가액 (단가와 동일, 부가세 없는 경우)
          ibx_VAT      = 부가세
          ibx_DEMAND_AMT = 요구금액
        """
        prefix = self.W2_PREFIX

        # 품명 - 편집된 값 우선, 없으면 전체 원문을 클립보드로 붙여넣기
        if item.get("_name_edited"):
            name = item["_name_edited"]
        else:
            name = item["name"]
        pyperclip.copy(name)
        page.click(f"#{prefix}ibx_PRDNM")
        time.sleep(0.2)
        page.keyboard.press("Control+a")
        page.keyboard.press("Control+v")
        page.evaluate(f"""
            const el = document.getElementById('{prefix}ibx_PRDNM');
            el.dispatchEvent(new Event('input', {{bubbles: true}}));
            el.dispatchEvent(new Event('change', {{bubbles: true}}));
        """)
        page.keyboard.press("Tab")
        time.sleep(0.3)

        # 규격(모델명) - 편집된 값 우선, 없으면 LLM 요약
        if item.get("_spec_edited"):
            spec = item["_spec_edited"]
        else:
            raw_spec = item.get("spec", "")
            meaningless = ["약관", "동의", "필수", "조건부", "무료", "선택없음"]
            if not raw_spec or any(w in raw_spec for w in meaningless):
                spec_source = item["name"]
            else:
                spec_source = raw_spec
            spec = _summarize_text(spec_source, max_len=15, mode="spec", context=item["name"])
        page.click(f"#{prefix}ibx_STNDRD_NM")
        time.sleep(0.2)
        page.fill(f"#{prefix}ibx_STNDRD_NM", spec)
        page.evaluate(f"""
            const el = document.getElementById('{prefix}ibx_STNDRD_NM');
            el.dispatchEvent(new Event('input', {{bubbles: true}}));
            el.dispatchEvent(new Event('change', {{bubbles: true}}));
        """)
        page.keyboard.press("Tab")
        time.sleep(0.3)

        # 단가 계산: 금액 ÷ 수량이 나누어 떨어지면 EA, 아니면 1 SET
        amount = item["amount"]
        quantity = item["quantity"]

        if amount % quantity == 0:
            unit_price = amount // quantity
            unit_qty = quantity
            unit_index = 2  # EA
        else:
            unit_price = amount
            unit_qty = 1
            unit_index = 4  # SET

        # 수량 재입력 (SET인 경우 1로 변경)
        page.click(f"#{prefix}ibx_QY")
        time.sleep(0.2)
        page.evaluate(f"document.getElementById('{prefix}ibx_QY').value = ''")
        page.type(f"#{prefix}ibx_QY", str(unit_qty))
        page.keyboard.press("Tab")
        time.sleep(0.3)

        # 단가 - type()으로 자동계산 트리거
        page.click(f"#{prefix}ibx_UNTPC")
        time.sleep(0.2)
        page.evaluate(f"document.getElementById('{prefix}ibx_UNTPC').value = ''")
        page.type(f"#{prefix}ibx_UNTPC", str(unit_price))
        page.keyboard.press("Tab")
        time.sleep(0.5)

        # 단위 선택
        try:
            page.evaluate(f"document.getElementById('{prefix}sbx_UNIT_CODE_button').click()")
            time.sleep(0.6)
            page.evaluate(f"document.getElementById('{prefix}sbx_UNIT_CODE_itemTable_{unit_index}').click()")
            time.sleep(0.5)
        except Exception as e:
            print(f"      ⚠ 단위 선택 실패: {e}")

        # 공급가액/부가세/요구금액은 시스템이 자동계산


# ─────────────────────────────────────────
# 4. 실행 진입점
# ─────────────────────────────────────────

def main():
    print("=" * 50)
    print("경북대 IAMS 카드사용 자동등록")
    print("=" * 50)

    # ── 설정 ──────────────────────────────
    PDF_FOLDER = "./receipts"   # 영수증 PDF 넣는 폴더
    # ─────────────────────────────────────

    # PDF 폴더 없으면 생성
    os.makedirs(PDF_FOLDER, exist_ok=True)

    # Step 1: PDF 파싱
    print(f"\n[1단계] PDF 파싱 중... ({PDF_FOLDER})")
    pdf_list = load_all_pdfs(PDF_FOLDER)

    if not pdf_list:
        print("❌ PDF 파일이 없습니다. receipts/ 폴더에 넣어주세요.")
        return

    print(f"\n총 {len(pdf_list)}건 파싱 완료")
    print("\n[등록 예정 목록]")
    for i, d in enumerate(pdf_list, 1):
        print(f"  {i}. {d['total_amount']:,}원 | {d['summary']} | 품목 {len(d['items'])}개")

    confirm = input("\n위 목록을 IAMS에 자동 등록하시겠습니까? (y/n): ")
    if confirm.lower() != 'y':
        print("취소되었습니다.")
        return

    row_count_str = input("IAMS 카드목록 총 행 수를 입력하세요 (Enter = 100): ").strip()
    row_count = int(row_count_str) if row_count_str.isdigit() and int(row_count_str) > 0 else 100
    print(f"  → 최대 {row_count}행 스캔")

    # Step 2: IAMS 자동화 (로그인은 직접)
    print("\n[2단계] 브라우저 실행 중...")
    bot = IAMSAutomation(row_count=row_count)
    bot.run(pdf_list)

    print("\n✅ 모든 작업 완료!")


if __name__ == "__main__":
    main()