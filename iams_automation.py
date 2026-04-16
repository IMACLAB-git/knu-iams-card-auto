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
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout


# ─────────────────────────────────────────
# 1. PDF 파싱
# ─────────────────────────────────────────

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
                else:
                    name = prev1

            elif i >= 1:
                name = lines[i - 1]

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


def _summarize_text(text: str, max_len: int = 15, mode: str = "name") -> str:
    """
    Ollama로 텍스트를 max_len자 이내로 변환
    mode = "name" : 품명 (일반 명사 위주)
    mode = "spec" : 규격 (수치/모델ID 위주)
    Ollama 미실행 시 앞 max_len자로 fallback
    """
    if len(text) <= max_len:
        return text

    import urllib.request, json

    if mode == "name":
        prompt = f"""다음 제품명에서 핵심 품목 명사만 {max_len}자 이내로 줄여줘.
규칙:
- 제품의 핵심 명칭만 유지 (앞쪽 한글 명사 위주)
- 모델번호/영문코드/수치/가공방법/용도 설명 제거
- 예시: "알루미늄 프로파일 3030 블랙 100mm 제작 가공 절단 선반" → "알루미늄 프로파일"
- 예시: "PT-B2200N-SP45 11.1V 2200mAh 리튬 폴리머 배터리" → "리튬폴리머 배터리"
- 예시: "LSM1 시리즈 조립용 브라켓 LSM1B-17" → "조립용 브라켓"
- 예시: "칼블럭앙카세트 세트5 6.5-40+40mm 콘크리트" → "칼블럭앙카세트"
- {max_len}자 이내로
- 결과만 출력

제품명: {text}

결과:"""
    else:  # spec
        prompt = f"""다음 제품 규격/옵션에서 핵심 규격값만 {max_len}자 이내로 추출해줘.
규칙:
- 모델ID, 수치, 사이즈, 재질 위주로
- 선택/옵션 레이블 제거하고 값만 추출
- 예시: "절단치수: 250 / 규격선택: 3030(블랙) / 길이구간: 100mm" → "3030 블랙 100mm"
- 예시: "배터리 사용약관 동의:약관 동의 (조건부무료)" → 품명에서 모델ID 사용 → "PT-B2200N-SP45"
- 예시: "브라켓 선택: L형" → "L형"
- 예시: "선택1: 칼블럭앙카세트 / 선택2: 세트9 8-40+40mm" → "8-40+40mm"
- 예시: "스트록길이: 400mm" → "400mm"
- {max_len}자 이내로
- 결과만 출력

규격: {text}

결과:"""

    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": 0, "num_predict": 30}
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
            summary = result.get("response", "").strip()
            # 혹시 max_len 초과하면 자르기
            return summary[:max_len] if summary else text[:max_len]
    except:
        return text[:max_len]



OLLAMA_URL   = "http://localhost:11434"
OLLAMA_MODEL = "qwen2.5:7b"   # 또는 "qwen2.5:14b"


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



# ─────────────────────────────────────────
# 2. 여러 PDF → 목록 매칭
# ─────────────────────────────────────────

def load_all_pdfs(folder_path: str) -> list:
    """폴더 내 모든 PDF 파싱"""
    results = []
    for pdf_file in Path(folder_path).glob("*.pdf"):
        print(f"  파싱 중: {pdf_file.name}")
        try:
            data = parse_naver_pdf(str(pdf_file))
            if data["items"]:
                results.append(data)
                print(f"    → {data['total_amount']:,}원 / {len(data['items'])}개 품목")
            else:
                print(f"    ⚠ 품목 추출 실패")
        except Exception as e:
            print(f"    ❌ 오류: {e}")
    return results


# ─────────────────────────────────────────
# 3. IAMS 자동화
# ─────────────────────────────────────────

class IAMSAutomation:
    def __init__(self):
        self.base_url = "https://iacportal.knu.ac.kr"
        
        # 1페이지 고정값 (재료비 기준) - 필요시 수정
        self.PAGE1_DEFAULTS = {
            "재원출처": "한국연구재단(본연구비)",
            "예산세목": "연구재료비",
            "연계비목": "연구 재료구입비 및 제",  # 드롭다운 텍스트 앞부분
            "내역구분": "물품",
            "세금종류": "부가세(불공제)",
        }

    def _process_one(self, page, pdf_data: dict):
        """카드 1건 처리: 매칭 → 1페이지 → 2페이지"""
        prefix = self.W2_PREFIX

        # Step 1: 목록에서 해당 행 찾기 + 내역등록 클릭
        self._click_matching_row(page, pdf_data)
        time.sleep(1.5)

        # Step 2: 1페이지 작성
        self._fill_page1(page, pdf_data)

        # Step 3: "다음" 버튼 클릭
        page.evaluate(f"document.getElementById('{prefix}btn_next').click()")
        time.sleep(1.5)

        # Step 4: 2페이지 품목 등록
        self._fill_page2(page, pdf_data)

    def _click_button(self, page, label: str):
        """버튼 텍스트로 클릭 - JS evaluate로 modal 우회"""
        try:
            # input[value] 방식으로 먼저 시도
            page.evaluate(f"""
                const btns = document.querySelectorAll('input[type="button"]');
                for (const btn of btns) {{
                    if (btn.value === '{label}' || btn.title === '{label}') {{
                        btn.click();
                        break;
                    }}
                }}
            """)
            time.sleep(0.3)
        except Exception as e:
            print(f"    ⚠ {label} 버튼 클릭 실패: {e}")

    def _click_matching_row(self, page, pdf_data: dict):
        """
        금액으로 카드목록 행 매칭 후 클릭
        JS로 전체 테이블 한번에 읽어서 매칭 (속도 최적화)
        """
        amount_str = f"{pdf_data['total_amount']:,}"
        purchase_date = pdf_data.get("purchase_date", "")

        # 카드목록 테이블 완전 로딩 대기
        try:
            page.wait_for_selector(
                '#mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody tr[data-tr-id]',
                state="visible", timeout=10000
            )
        except:
            pass
        time.sleep(1.0)

        # 가상 스크롤 전체 수집: 마우스 휠로 스크롤하며 매칭
        GRID_ID = 'mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody'

        def _read_and_match() -> bool:
            """현재 보이는 행에서 날짜+금액 매칭 시도. 성공 시 True."""
            return page.evaluate(f"""
                () => {{
                    const grid = document.getElementById('{GRID_ID}');
                    if (!grid) return false;
                    const rows = grid.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
                    for (const row of rows) {{
                        const amtCell  = row.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                        const dateCell = row.querySelector('td[col_id="CONFM_DE"] nobr');
                        if (amtCell && amtCell.innerText.trim() === '{amount_str}' &&
                            dateCell && dateCell.innerText.trim() === '{purchase_date}') {{
                            amtCell.parentElement.click();
                            return true;
                        }}
                    }}
                    return false;
                }}
            """)

        # 그리드 중앙 좌표 계산
        bbox = page.locator(f'#{GRID_ID}').bounding_box()
        if not bbox:
            bbox = {"x": 600, "y": 400, "width": 800, "height": 200}
        cx = bbox["x"] + bbox["width"] / 2
        cy = bbox["y"] + bbox["height"] / 2

        # 맨 위로 리셋 (Home 키)
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, -99999)
        time.sleep(0.8)

        clicked = False
        seen_first_ids: set = set()
        scroll_count = 0
        max_scrolls = 60  # 최대 60회 (행당 ~40px, 300px씩 → 약 450행까지)

        while scroll_count < max_scrolls:
            # 현재 배치에서 매칭 시도
            if _read_and_match():
                clicked = True
                break

            # 현재 보이는 행 ID 수집 (루프 종료 판단용)
            cur_ids = set(page.evaluate(f"""
                () => {{
                    const rows = document.querySelectorAll('#{GRID_ID} tr[data-tr-id]:not([style*="display: none"])');
                    return Array.from(rows).map(r => r.getAttribute('data-tr-id'));
                }}
            """))

            if scroll_count == 0:
                seen_first_ids = cur_ids

            # 아래로 스크롤
            page.mouse.move(cx, cy)
            page.mouse.wheel(0, 300)
            time.sleep(0.25)
            scroll_count += 1

            # 새 행이 나타났는지 확인 (가상 스크롤 끝 감지)
            new_ids = set(page.evaluate(f"""
                () => {{
                    const rows = document.querySelectorAll('#{GRID_ID} tr[data-tr-id]:not([style*="display: none"])');
                    return Array.from(rows).map(r => r.getAttribute('data-tr-id'));
                }}
            """))
            if new_ids == cur_ids and scroll_count > 5:
                # 더 이상 새 행 없음 → 끝
                break

        if not clicked:
            # 에러 진단: 전체 목록 수집 (맨 위부터 다시 휠 스크롤)
            page.mouse.wheel(0, -99999)
            time.sleep(0.8)
            all_actual = []
            seen_diag: set = set()
            for _ in range(max_scrolls):
                batch = page.evaluate(f"""
                    () => {{
                        const rows = document.querySelectorAll('#{GRID_ID} tr[data-tr-id]:not([style*="display: none"])');
                        return Array.from(rows).map(r => {{
                            const amt  = r.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                            const dt   = r.querySelector('td[col_id="CONFM_DE"] nobr');
                            const trId = r.getAttribute('data-tr-id');
                            return {{id: trId, text: amt ? `${{dt ? dt.innerText.trim() : '?'}} / ${{amt.innerText.trim()}}` : null}};
                        }}).filter(v => v.text);
                    }}
                """)
                new_any = False
                for item in batch:
                    if item["id"] not in seen_diag:
                        seen_diag.add(item["id"])
                        all_actual.append(item["text"])
                        new_any = True
                if not new_any:
                    break
                page.mouse.move(cx, cy)
                page.mouse.wheel(0, 300)
                time.sleep(0.25)

            raise Exception(f"매칭 행 없음: {purchase_date} / {amount_str}\n  전체 목록({len(all_actual)}건): {all_actual}")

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

        # 적요 (일반 input)
        prefix = self.W2_PREFIX
        page.fill(f"#{prefix}ibx_DEMAND_ITMN", pdf_data["summary"])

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

        # 완료 버튼 클릭
        self._click_button(page, "완료")
        time.sleep(1.5)

        # 저장 확인 팝업 → "예" 클릭 (번호 상관없이 보이는 것 클릭)
        prefix = self.W2_PREFIX
        try:
            page.wait_for_selector("a[id*='_wframe_btn_yes']", state="visible", timeout=5000)
            page.evaluate("""
                () => {
                    const btns = document.querySelectorAll('a[id*="_wframe_btn_yes"]');
                    for (const btn of btns) {
                        if (btn.offsetParent !== null) {
                            btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                            return;
                        }
                    }
                }
            """)
            print(f"    저장 확인 예 클릭")
            time.sleep(1.5)
        except Exception as e:
            print(f"    ⚠ 저장 확인 팝업 처리 실패: {e}")

        # 정상처리 알림창 → "확인" 클릭 (번호 상관없이 보이는 것 클릭)
        try:
            page.wait_for_selector("a[id*='_wframe_btn_confirm']", state="visible", timeout=3000)
            page.evaluate("""
                () => {
                    const btns = document.querySelectorAll('a[id*="_wframe_btn_confirm"]');
                    for (const btn of btns) {
                        if (btn.offsetParent !== null && btn.style.display !== 'none') {
                            btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                            return;
                        }
                    }
                }
            """)
            time.sleep(0.5)
        except:
            pass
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

        # 품명 - 편집된 값 우선, 없으면 LLM 요약
        if item.get("_name_edited"):
            name = item["_name_edited"]
        else:
            name = _summarize_text(item["name"], max_len=15, mode="name")
        page.click(f"#{prefix}ibx_PRDNM")
        time.sleep(0.2)
        page.fill(f"#{prefix}ibx_PRDNM", name)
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
            spec = _summarize_text(spec_source, max_len=15, mode="spec")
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

    # Step 2: IAMS 자동화 (로그인은 직접)
    print("\n[2단계] 브라우저 실행 중...")
    bot = IAMSAutomation()
    bot.run(pdf_list)

    print("\n✅ 모든 작업 완료!")


if __name__ == "__main__":
    main()