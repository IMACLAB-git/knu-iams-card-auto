"""
IAMS 카드사용 자동등록 - PyQt6 UI
"""

import sys
import os
import threading
from pathlib import Path

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QLineEdit, QFileDialog, QTableWidget,
    QTableWidgetItem, QTextEdit, QHeaderView, QCheckBox,
    QProgressBar, QFrame, QSplitter, QMessageBox, QDialog,
    QDialogButtonBox, QScrollArea, QGroupBox
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QObject
from PyQt6.QtGui import QFont, QColor, QPalette

# 자동화 모듈
from iams_automation import parse_naver_pdf, IAMSAutomation


# ─────────────────────────────────────────
# 워커 스레드 (UI 블로킹 방지)
# ─────────────────────────────────────────

class ParseWorker(QObject):
    """PDF 파싱 워커"""
    finished = pyqtSignal(list)   # 파싱 완료 → 결과 전달
    error    = pyqtSignal(str)
    log      = pyqtSignal(str)

    def __init__(self, folder: str):
        super().__init__()
        self.folder = folder

    def run(self):
        results = []
        for pdf_file in Path(self.folder).glob("*.pdf"):
            self.log.emit(f"파싱 중: {pdf_file.name}")
            try:
                data = parse_naver_pdf(str(pdf_file))
                if data["items"]:
                    results.append(data)
                    self.log.emit(f"  ✅ {data['total_amount']:,}원 / {len(data['items'])}개 품목")
                else:
                    self.log.emit(f"  ⚠ 품목 추출 실패: {pdf_file.name}")
            except Exception as e:
                self.log.emit(f"  ❌ 오류: {pdf_file.name} → {e}")
        self.finished.emit(results)


class LLMWorker(QObject):
    """파싱 완료 후 백그라운드에서 LLM 요약 처리"""
    cell_updated = pyqtSignal(int, int, str)  # (row, col, text)
    finished     = pyqtSignal()

    def __init__(self, pdf_list: list, item_row_map: list):
        super().__init__()
        self.pdf_list = pdf_list
        self.item_row_map = item_row_map  # [(pdf_idx, item_idx), ...]

    def run(self):
        from iams_automation import _summarize_text, make_summary

        for row, (pdf_idx, item_idx) in enumerate(self.item_row_map):
            d = self.pdf_list[pdf_idx]
            item = d["items"][item_idx]

            # 품명 요약 → col 4
            name = _summarize_text(item["name"], max_len=15, mode="name")
            item["_name_edited"] = name
            self.cell_updated.emit(row, 4, name)

            # 규격 요약 → col 5
            raw_spec = item.get("spec", "")
            meaningless = ["약관", "동의", "필수", "조건부", "무료", "선택없음"]
            if not raw_spec or any(w in raw_spec for w in meaningless):
                spec = _summarize_text(item["name"], max_len=15, mode="spec")
            else:
                spec = _summarize_text(raw_spec, max_len=15, mode="spec")
            item["_spec_edited"] = spec
            self.cell_updated.emit(row, 5, spec)

            # 적요는 첫 번째 품목에만
            if item_idx == 0:
                summary = make_summary(d["items"])
                d["summary"] = summary
                self.cell_updated.emit(row, 6, summary)

        self.finished.emit()


class AutomationWorker(QObject):
    """IAMS 자동화 워커"""
    log      = pyqtSignal(str)
    progress = pyqtSignal(int, int)   # (현재, 전체)
    finished = pyqtSignal(int, int)   # (성공, 실패)
    error    = pyqtSignal(str)

    def __init__(self, pdf_list: list):
        super().__init__()
        self.pdf_list = pdf_list
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        from playwright.sync_api import sync_playwright

        success, fail = 0, 0
        total = len(self.pdf_list)

        with sync_playwright() as p:
            # 기존 Chrome(디버그 포트)에 연결
            try:
                browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
                context = browser.contexts[0]

                # IAMS 탭 찾기 - iacportal.knu.ac.kr 우선
                page = None
                for tab in context.pages:
                    if "iacportal.knu.ac.kr" in tab.url:
                        page = tab
                        break
                # 없으면 iams.knu.ac.kr 탭
                if page is None:
                    for tab in context.pages:
                        if "iams.knu.ac.kr" in tab.url and "main" not in tab.url:
                            page = tab
                            break
                # 그래도 없으면 첫 번째 탭
                if page is None:
                    page = context.pages[0]

                self.log.emit(f"✅ Chrome 연결 성공")
                self.log.emit(f"현재 페이지: {page.url}")
            except Exception as e:
                self.log.emit(f"❌ Chrome 연결 실패: {e}")
                self.log.emit("Chrome을 아래 명령으로 실행했는지 확인하세요:")
                self.log.emit("  Mac: open -a 'Google Chrome' --args --remote-debugging-port=9222")
                self.log.emit("  Win: chrome.exe --remote-debugging-port=9222")
                self.finished.emit(0, 0)
                return

            try:
                self.log.emit("IAMS 카드사용목록조회 화면으로 이동 후 [준비 완료]를 누르세요.")

                self._ready = threading.Event()
                self.ready_wait = self._ready
                self._ready.wait()

                if self._stop:
                    self.log.emit("중단되었습니다.")
                    return

                # 준비 완료 시점의 활성 탭으로 교체
                import time as t
                t.sleep(1.0)
                for tab in context.pages:
                    if "iacportal.knu.ac.kr" in tab.url:
                        page = tab
                        self.log.emit(f"카드목록 탭 확인: {page.url}")
                        break
                t.sleep(1.0)

                # 디버그: 실제 페이지 금액 목록 확인
                try:
                    amounts = page.evaluate("""
                        () => {
                            const grid = document.getElementById('mf_tac_layout_contents_MRG0201_body_grd_list_body_tbody');
                            if (!grid) return ['grid not found'];
                            const rows = grid.querySelectorAll('tr[data-tr-id]:not([style*="display: none"])');
                            return Array.from(rows).map(r => {
                                const cell = r.querySelector('td[col_id="PUCHAS_AMT"] nobr');
                                return cell ? cell.innerText.trim() : null;
                            }).filter(v => v);
                        }
                    """)
                    self.log.emit(f"카드목록 금액: {amounts}")
                except Exception as e:
                    self.log.emit(f"금액 목록 확인 실패: {e}")

                self.log.emit("\n자동화 시작!")
                self.log.emit("=" * 40)

                bot = IAMSAutomation()

                for i, pdf_data in enumerate(self.pdf_list):
                    if self._stop:
                        self.log.emit("사용자에 의해 중단되었습니다.")
                        break

                    self.progress.emit(i + 1, total)
                    self.log.emit(f"\n[{i+1}/{total}] {pdf_data['total_amount']:,}원")

                    try:
                        bot._process_one(page, pdf_data)
                        self.log.emit(f"  ✅ 완료")
                        success += 1
                    except Exception as e:
                        self.log.emit(f"  ❌ 실패: {e}")
                        fail += 1
                        self._recover = threading.Event()
                        self.recover_wait = self._recover
                        self.log.emit("  카드목록으로 돌아간 후 [계속] 버튼을 누르세요.")
                        self.error.emit("recover")
                        self._recover.wait()
                        # 복구 후 페이지 안정화 대기
                        import time as t
                        t.sleep(2.0)

            finally:
                self.finished.emit(success, fail)
                browser.close()




# ─────────────────────────────────────────
# 품목 편집 다이얼로그
# ─────────────────────────────────────────

class ItemEditDialog(QDialog):
    """파싱된 품목 품명/규격 미리보기 및 편집"""

    def __init__(self, pdf_list: list, parent=None):
        super().__init__(parent)
        self.pdf_list = pdf_list
        self.setWindowTitle("품목 확인 및 편집")
        self.setMinimumSize(900, 600)
        self.resize(1000, 650)
        self.setStyleSheet("""
            QDialog, QWidget { background: #1e1e2e; color: #cdd6f4; }
            QTableWidget {
                background: #181825; border: 1px solid #313244;
                gridline-color: #313244;
            }
            QTableWidget::item { padding: 4px; }
            QTableWidget::item:selected { background: #313244; color: #89b4fa; }
            QHeaderView::section {
                background: #313244; color: #a6adc8;
                padding: 5px; border: none; border-bottom: 1px solid #45475a;
                font-weight: bold;
            }
            QPushButton {
                background: #313244; border: 1px solid #45475a;
                border-radius: 6px; padding: 6px 14px; color: #cdd6f4;
            }
            QPushButton:hover { background: #45475a; }
            QLabel { color: #a6adc8; font-size: 12px; }
        """)
        self._setup_ui()
        self._populate()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        info = QLabel("품명과 규격을 확인하고 필요하면 직접 수정하세요. 셀을 더블클릭하면 편집됩니다.")
        info.setStyleSheet("color: #cdd6f4; font-size: 13px; padding-bottom: 4px;")
        layout.addWidget(info)

        # 편집 테이블: 가맹점 / 금액 / 품목번호 / 품명(편집) / 규격(편집)
        self.edit_table = QTableWidget(0, 5)
        self.edit_table.setHorizontalHeaderLabels(["가맹점", "금액", "품목", "품명 (편집 가능)", "규격 (편집 가능)"])
        self.edit_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.edit_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.edit_table.setColumnWidth(0, 110)
        self.edit_table.setColumnWidth(1, 90)
        self.edit_table.setColumnWidth(2, 60)
        self.edit_table.verticalHeader().setVisible(False)
        self.edit_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked |
            QTableWidget.EditTrigger.SelectedClicked
        )
        layout.addWidget(self.edit_table)

        # 버튼
        btn_row = QHBoxLayout()
        btn_ok = QPushButton("✅  확인 후 등록 시작")
        btn_ok.setFixedHeight(38)
        btn_ok.setStyleSheet("""
            QPushButton {
                background: #89b4fa; color: #1e1e2e;
                font-weight: bold; border: none; border-radius: 8px;
            }
            QPushButton:hover { background: #b4befe; }
        """)
        btn_ok.clicked.connect(self.accept)

        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedWidth(80)
        btn_cancel.setFixedHeight(38)
        btn_cancel.clicked.connect(self.reject)

        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

    def _populate(self):
        from iams_automation import _summarize_text

        rows = []
        for d in self.pdf_list:
            for i, item in enumerate(d["items"]):
                name = _summarize_text(item["name"], max_len=15, mode="name")
                raw_spec = item.get("spec", "")
                meaningless = ["약관", "동의", "필수", "조건부", "무료", "선택없음"]
                if not raw_spec or any(w in raw_spec for w in meaningless):
                    spec_source = item["name"]
                else:
                    spec_source = raw_spec
                spec = _summarize_text(spec_source, max_len=15, mode="spec")
                rows.append((d, i, name, spec))

        self.edit_table.setRowCount(len(rows))
        self._row_map = rows  # (pdf_data, item_idx, name, spec)

        for row, (d, i, name, spec) in enumerate(rows):
            # 가맹점 (편집 불가)
            v_item = QTableWidgetItem(d["vendor"])
            v_item.setFlags(v_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            v_item.setForeground(QColor("#a6adc8"))
            self.edit_table.setItem(row, 0, v_item)

            # 금액 (편집 불가)
            amt_item = QTableWidgetItem(f"{d['total_amount']:,}")
            amt_item.setFlags(amt_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            amt_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            amt_item.setForeground(QColor("#a6adc8"))
            self.edit_table.setItem(row, 1, amt_item)

            # 품목번호 (편집 불가)
            idx_item = QTableWidgetItem(f"{i+1}")
            idx_item.setFlags(idx_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            idx_item.setForeground(QColor("#a6adc8"))
            self.edit_table.setItem(row, 2, idx_item)

            # 품명 (편집 가능)
            self.edit_table.setItem(row, 3, QTableWidgetItem(name))

            # 규격 (편집 가능)
            self.edit_table.setItem(row, 4, QTableWidgetItem(spec))

    def get_edited_data(self) -> list:
        """편집된 품명/규격을 pdf_list에 반영해서 반환"""
        for row, (d, i, _, _) in enumerate(self._row_map):
            name_item = self.edit_table.item(row, 3)
            spec_item = self.edit_table.item(row, 4)
            if name_item:
                d["items"][i]["_name_edited"] = name_item.text()
            if spec_item:
                d["items"][i]["_spec_edited"] = spec_item.text()
        return self.pdf_list

# ─────────────────────────────────────────
# 메인 윈도우
# ─────────────────────────────────────────

class IAMSApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.pdf_list = []          # 파싱된 PDF 데이터
        self.automation_worker = None
        self.automation_thread = None
        self._setup_ui()

    def _setup_ui(self):
        self.setWindowTitle("IAMS 카드사용 자동등록")
        self.setMinimumSize(800, 650)
        self.resize(900, 700)

        # 전체 배경
        self.setStyleSheet("""
            QMainWindow { background-color: #1e1e2e; }
            QWidget     { background-color: #1e1e2e; color: #cdd6f4; font-family: 'Pretendard', 'Apple SD Gothic Neo', sans-serif; }
            QLabel      { color: #cdd6f4; }
            QLineEdit {
                background: #313244; border: 1px solid #45475a;
                border-radius: 6px; padding: 6px 10px; color: #cdd6f4;
            }
            QLineEdit:focus { border-color: #89b4fa; }
            QPushButton {
                background: #313244; border: 1px solid #45475a;
                border-radius: 6px; padding: 7px 16px; color: #cdd6f4;
            }
            QPushButton:hover   { background: #45475a; border-color: #89b4fa; }
            QPushButton:pressed { background: #585b70; }
            QPushButton:disabled { color: #585b70; border-color: #313244; }
            QTableWidget {
                background: #181825; border: 1px solid #313244;
                border-radius: 8px; gridline-color: #313244;
            }
            QTableWidget::item         { padding: 6px; border: none; }
            QTableWidget::item:selected { background: #313244; color: #89b4fa; }
            QHeaderView::section {
                background: #313244; color: #a6adc8;
                padding: 6px; border: none; border-bottom: 1px solid #45475a;
                font-weight: bold; font-size: 12px;
            }
            QTextEdit {
                background: #181825; border: 1px solid #313244;
                border-radius: 8px; padding: 8px; color: #a6e3a1;
                font-family: 'Menlo', 'Consolas', monospace; font-size: 12px;
            }
            QProgressBar {
                background: #313244; border-radius: 4px;
                height: 8px; text-align: center;
            }
            QProgressBar::chunk { background: #89b4fa; border-radius: 4px; }
            QCheckBox { color: #cdd6f4; }
            QCheckBox::indicator { width: 16px; height: 16px; border-radius: 3px; border: 1px solid #45475a; background: #313244; }
            QCheckBox::indicator:checked { background: #89b4fa; border-color: #89b4fa; }
            QFrame[frameShape="4"] { color: #313244; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        # ── 타이틀 ──
        title = QLabel("IAMS 카드사용 자동등록")
        title.setFont(QFont("Apple SD Gothic Neo", 18, QFont.Weight.Bold))
        title.setStyleSheet("color: #89b4fa; padding-bottom: 4px;")
        layout.addWidget(title)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        # ── PDF 폴더 선택 ──
        folder_row = QHBoxLayout()
        folder_row.setSpacing(8)

        folder_label = QLabel("영수증 폴더")
        folder_label.setFixedWidth(80)
        folder_label.setStyleSheet("color: #a6adc8; font-size: 13px;")

        self.folder_input = QLineEdit()
        self.folder_input.setPlaceholderText("PDF 파일이 있는 폴더를 선택하세요")
        self.folder_input.setText(str(Path("./receipts").resolve()))

        btn_folder = QPushButton("📁 폴더 선택")
        btn_folder.setFixedWidth(110)
        btn_folder.clicked.connect(self._select_folder)

        self.btn_parse = QPushButton("🔍 파싱")
        self.btn_parse.setFixedWidth(80)
        self.btn_parse.setStyleSheet("background: #313244; border-color: #a6e3a1; color: #a6e3a1;")
        self.btn_parse.clicked.connect(self._run_parse)

        folder_row.addWidget(folder_label)
        folder_row.addWidget(self.folder_input)
        folder_row.addWidget(btn_folder)
        folder_row.addWidget(self.btn_parse)
        layout.addLayout(folder_row)

        # ── 파싱 결과 테이블 ──
        table_label = QLabel("등록 목록  (품명·규격 더블클릭으로 수정 가능)")
        table_label.setStyleSheet("color: #a6adc8; font-size: 12px; font-weight: bold;")
        layout.addWidget(table_label)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["✓", "날짜", "금액", "No", "품명 ✏", "규격 ✏", "적요 ✏"])
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 85)
        self.table.setColumnWidth(3, 36)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.DoubleClicked)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(220)
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table)

        # ── 진행 상황 ──
        progress_row = QHBoxLayout()
        self.progress_label = QLabel("대기 중")
        self.progress_label.setStyleSheet("color: #a6adc8; font-size: 12px;")
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_label)
        progress_row.addWidget(self.progress_bar)
        layout.addLayout(progress_row)

        # ── 로그 ──
        log_label = QLabel("처리 로그")
        log_label.setStyleSheet("color: #a6adc8; font-size: 12px; font-weight: bold;")
        layout.addWidget(log_label)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(120)
        layout.addWidget(self.log_box)

        # ── 하단 버튼 ──
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.btn_start = QPushButton("▶  자동등록 시작")
        self.btn_start.setFixedHeight(40)
        self.btn_start.setStyleSheet("""
            QPushButton {
                background: #89b4fa; color: #1e1e2e;
                font-weight: bold; font-size: 14px;
                border: none; border-radius: 8px;
            }
            QPushButton:hover   { background: #b4befe; }
            QPushButton:disabled { background: #313244; color: #585b70; }
        """)
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self._run_automation)

        self.btn_ready = QPushButton("✅  준비 완료")
        self.btn_ready.setFixedHeight(40)
        self.btn_ready.setFixedWidth(130)
        self.btn_ready.setStyleSheet("""
            QPushButton {
                background: #a6e3a1; color: #1e1e2e;
                font-weight: bold; border: none; border-radius: 8px;
            }
            QPushButton:hover    { background: #94e2d5; }
            QPushButton:disabled { background: #313244; color: #585b70; }
        """)
        self.btn_ready.setEnabled(False)
        self.btn_ready.clicked.connect(self._on_ready)

        self.btn_stop = QPushButton("✕  중단")
        self.btn_stop.setFixedHeight(40)
        self.btn_stop.setFixedWidth(100)
        self.btn_stop.setStyleSheet("""
            QPushButton {
                background: #f38ba8; color: #1e1e2e;
                font-weight: bold; border: none; border-radius: 8px;
            }
            QPushButton:hover    { background: #eba0ac; }
            QPushButton:disabled { background: #313244; color: #585b70; }
        """)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._on_stop)

        btn_row.addWidget(self.btn_start)
        btn_row.addWidget(self.btn_ready)
        btn_row.addWidget(self.btn_stop)
        layout.addLayout(btn_row)

    # ─────────────────────────────────────────
    # 이벤트 핸들러
    # ─────────────────────────────────────────

    def _select_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "PDF 폴더 선택", self.folder_input.text())
        if folder:
            self.folder_input.setText(folder)

    def _run_parse(self):
        folder = self.folder_input.text()
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "오류", f"폴더가 존재하지 않습니다:\n{folder}")
            return

        self.table.setRowCount(0)
        self.pdf_list = []
        self.btn_parse.setEnabled(False)
        self.btn_start.setEnabled(False)
        self._log("파싱 시작...")

        self._parse_thread = QThread()
        self._parse_worker = ParseWorker(folder)
        self._parse_worker.moveToThread(self._parse_thread)
        self._parse_thread.started.connect(self._parse_worker.run)
        self._parse_worker.log.connect(self._log)
        self._parse_worker.finished.connect(self._on_parse_done)
        self._parse_thread.start()

    def _on_parse_done(self, results: list):
        self._parse_thread.quit()
        self.btn_parse.setEnabled(True)
        self.pdf_list = results

        if not results:
            self._log("⚠ 파싱된 PDF가 없습니다.")
            return

        # 테이블 초기화
        self.table.setRowCount(0)
        self._item_row_map = []

        row_colors = ["#1e1e2e", "#252535"]

        self.table.blockSignals(True)
        for pdf_idx, d in enumerate(results):
            bg = QColor(row_colors[pdf_idx % 2])

            for item_idx, item in enumerate(d["items"]):
                # 원본 텍스트 그대로 표시 (LLM 요약은 등록 시점에 적용)
                name = item["name"][:15]
                raw_spec = item.get("spec", "")
                meaningless = ["약관", "동의", "필수", "조건부", "무료", "선택없음"]
                if not raw_spec or any(w in raw_spec for w in meaningless):
                    spec = item["name"][:15]
                else:
                    spec = raw_spec[:15]

                row = self.table.rowCount()
                self.table.insertRow(row)
                self._item_row_map.append((pdf_idx, item_idx))

                if item_idx == 0:
                    chk = QCheckBox()
                    chk.setChecked(True)
                    chk_widget = QWidget()
                    chk_widget.setStyleSheet(f"background: {row_colors[pdf_idx % 2]};")
                    chk_layout = QHBoxLayout(chk_widget)
                    chk_layout.addWidget(chk)
                    chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    chk_layout.setContentsMargins(0, 0, 0, 0)
                    self.table.setCellWidget(row, 0, chk_widget)
                    dt = QTableWidgetItem(d["purchase_date"])
                    dt.setFlags(dt.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    dt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    dt.setBackground(bg)
                    self.table.setItem(row, 1, dt)
                    a = QTableWidgetItem(f"{d['total_amount']:,}")
                    a.setFlags(a.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    a.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    a.setBackground(bg)
                    self.table.setItem(row, 2, a)
                else:
                    for col in [0, 1, 2]:
                        empty = QTableWidgetItem("")
                        empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        empty.setBackground(bg)
                        self.table.setItem(row, col, empty)

                n = QTableWidgetItem(str(item_idx + 1))
                n.setFlags(n.flags() & ~Qt.ItemFlag.ItemIsEditable)
                n.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                n.setBackground(bg)
                self.table.setItem(row, 3, n)

                nm = QTableWidgetItem(name)
                nm.setBackground(bg)
                self.table.setItem(row, 4, nm)

                sp = QTableWidgetItem(spec)
                sp.setBackground(bg)
                self.table.setItem(row, 5, sp)

                if item_idx == 0:
                    sq = QTableWidgetItem(d["summary"])
                    sq.setBackground(bg)
                    self.table.setItem(row, 6, sq)
                else:
                    empty = QTableWidgetItem("")
                    empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    empty.setBackground(bg)
                    self.table.setItem(row, 6, empty)

        self.table.blockSignals(False)

        self._log(f"\n총 {len(results)}건 파싱 완료. 품명/규격 요약 중...")
        self.btn_start.setEnabled(False)

        # LLMWorker 시작
        self._llm_thread = QThread()
        self._llm_worker = LLMWorker(results, list(self._item_row_map))
        self._llm_worker.moveToThread(self._llm_thread)
        self._llm_thread.started.connect(self._llm_worker.run)
        self._llm_worker.cell_updated.connect(self._on_cell_updated)
        self._llm_worker.finished.connect(self._on_llm_done)
        self._llm_thread.start()

    def _on_cell_updated(self, row: int, col: int, text: str):
        """LLMWorker에서 셀 하나 완료될 때마다 업데이트"""
        item = self.table.item(row, col)
        if item:
            self.table.blockSignals(True)
            item.setText(text)
            self.table.blockSignals(False)

    def _on_llm_done(self):
        """LLM 요약 전체 완료"""
        self._llm_thread.quit()
        self._log("품명/규격 요약 완료. 확인 후 등록하세요.")
        self.btn_start.setEnabled(True)

    def _on_item_changed(self, item):
        """품목 테이블 편집 시 pdf_list에 즉시 반영"""
        row = item.row()
        col = item.column()
        if col not in (4, 5, 6):
            return
        if not hasattr(self, '_item_row_map') or row >= len(self._item_row_map):
            return
        pdf_idx, item_idx = self._item_row_map[row]
        if col == 4:
            self.pdf_list[pdf_idx]["items"][item_idx]["_name_edited"] = item.text()
        elif col == 5:
            self.pdf_list[pdf_idx]["items"][item_idx]["_spec_edited"] = item.text()
        elif col == 6:
            self.pdf_list[pdf_idx]["summary"] = item.text()

    def _run_automation(self):
        # 체크된 항목만 선택 (첫 번째 품목 행의 체크박스 기준)
        selected = []
        selected_indices = set()
        for row in range(self.table.rowCount()):
            chk_widget = self.table.cellWidget(row, 0)
            if chk_widget is None:
                continue
            chk = chk_widget.findChild(QCheckBox)
            if chk and chk.isChecked():
                if hasattr(self, '_item_row_map') and row < len(self._item_row_map):
                    pdf_idx, _ = self._item_row_map[row]
                    if pdf_idx not in selected_indices:
                        selected_indices.add(pdf_idx)
                        selected.append(self.pdf_list[pdf_idx])

        if not selected:
            QMessageBox.warning(self, "선택 없음", "등록할 항목을 하나 이상 선택하세요.")
            return

        self.btn_start.setEnabled(False)
        self.btn_parse.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_ready.setEnabled(True)
        self.progress_bar.setVisible(True)
        self.progress_bar.setMaximum(len(selected))
        self.progress_bar.setValue(0)

        self._log(f"\n{len(selected)}건 자동등록 준비 중...")

        self.automation_thread = QThread()
        self.automation_worker = AutomationWorker(selected)
        self.automation_worker.moveToThread(self.automation_thread)
        self.automation_thread.started.connect(self.automation_worker.run)
        self.automation_worker.log.connect(self._log)
        self.automation_worker.progress.connect(self._on_progress)
        self.automation_worker.finished.connect(self._on_automation_done)
        self.automation_worker.error.connect(self._on_automation_error)
        self.automation_thread.start()

    def _on_ready(self):
        """로그인 완료 / 계속 버튼"""
        if self.automation_worker:
            if hasattr(self.automation_worker, 'recover_wait'):
                self.automation_worker.recover_wait.set()
                delattr(self.automation_worker, 'recover_wait')
            elif hasattr(self.automation_worker, 'ready_wait'):
                self.automation_worker.ready_wait.set()
                self.btn_ready.setEnabled(False)

    def _on_stop(self):
        if self.automation_worker:
            self.automation_worker.stop()
            if hasattr(self.automation_worker, 'ready_wait'):
                self.automation_worker.ready_wait.set()
            if hasattr(self.automation_worker, 'recover_wait'):
                self.automation_worker.recover_wait.set()
        self._log("중단 요청...")
        self.btn_stop.setEnabled(False)

    def _on_progress(self, current: int, total: int):
        self.progress_bar.setValue(current)
        self.progress_label.setText(f"{current} / {total} 처리 중")

    def _on_automation_done(self, success: int, fail: int):
        self.automation_thread.quit()
        self.btn_start.setEnabled(True)
        self.btn_parse.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_ready.setEnabled(False)
        self.progress_label.setText(f"완료: {success}건 성공 / {fail}건 실패")
        self._log(f"\n{'='*40}")
        self._log(f"✅ 완료: {success}건 성공 / {fail}건 실패")

    def _on_automation_error(self, msg: str):
        """실패 복구 대기 상태"""
        if msg == "recover":
            self.btn_ready.setEnabled(True)
            self.btn_ready.setText("▶  계속")

    def _log(self, msg: str):
        self.log_box.append(msg)
        self.log_box.verticalScrollBar().setValue(
            self.log_box.verticalScrollBar().maximum()
        )


# ─────────────────────────────────────────
# 진입점
# ─────────────────────────────────────────

def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = IAMSApp()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()