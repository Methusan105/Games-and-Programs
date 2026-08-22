#!/usr/bin/env python3
import os
import sys
import io
import json
import time
import asyncio
from pathlib import Path
from urllib.parse import quote
import aiohttp

# Suppress Qt Wayland activation warnings on Arch Linux
os.environ["QT_LOGGING_RULES"] = "qt.qpa.wayland=false"

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QFormLayout, QLineEdit, QPushButton, QProgressBar, QLabel,
    QFileDialog, QTextEdit, QSpinBox, QMessageBox, QFrame, QScrollArea
)
import qasync

API_VER = "2022-11-28"

STYLESHEET = """
QMainWindow {
    background-color: #0A0F1A;
}

QWidget {
    color: #D0DCF0;
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}

QFrame.card {
    background-color: #131B2B;
    border: 1px solid #1E2D45;
    border-radius: 10px;
}

QLabel.card-title {
    font-size: 14px;
    font-weight: 600;
    color: #D0DCF0;
}

QLabel.ct-icon {
    color: #60CDFF;
    font-weight: bold;
}

QLineEdit, QSpinBox {
    background-color: #0F1623;
    color: #D0DCF0;
    border: 1px solid #1E2D45;
    border-radius: 5px;
    padding: 6px 10px;
    selection-background-color: #3A9FD8;
}

QLineEdit:focus, QSpinBox:focus {
    border: 1px solid #60CDFF;
}

QLineEdit::placeholder {
    color: #4A6080;
}

QPushButton {
    background-color: #182035;
    color: #D0DCF0;
    border: 1px solid #1E2D45;
    border-radius: 5px;
    padding: 6px 16px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #1E2D45;
    border-color: #273A58;
}

QPushButton:pressed {
    background-color: #131B2B;
}

QPushButton#accent-btn {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #60CDFF, stop:1 #3A9FD8);
    color: #001828;
    border: none;
    font-weight: 600;
}

QPushButton#accent-btn:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #7ADAFF, stop:1 #4AAFEA);
}

QPushButton#accent-btn:disabled {
    background: #182035;
    color: #4A6080;
}

QProgressBar {
    background-color: #0F1623;
    border-radius: 3px;
    text-align: center;
    color: #D0DCF0;
    font-size: 10px;
    height: 12px;
    border: 1px solid #1E2D45;
}

QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4EC994, stop:1 #38E890);
    border-radius: 2px;
}

QProgressBar.file-bar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #60CDFF, stop:1 #3A9FD8);
}

QScrollArea {
    background: transparent;
    border: 1px solid #1E2D45;
    border-radius: 6px;
}

QScrollArea > QWidget > QWidget {
    background: transparent;
}

QFrame.file-item {
    background-color: #0F1623;
    border: 1px solid #1E2D45;
    border-radius: 6px;
}

QTextEdit {
    background-color: #0F1623;
    border: 1px solid #1E2D45;
    border-radius: 5px;
    color: #7A9AB8;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 11.5px;
    padding: 8px;
}

QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 0px;
}

QScrollBar::handle:vertical {
    background: #1E2D45;
    min-height: 20px;
    border-radius: 3px;
}

QScrollBar::handle:vertical:hover {
    background: #273A58;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


def format_bytes(size):
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def format_time(seconds):
    if seconds < 0 or seconds == float('inf'):
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class FileProgressWidget(QFrame):
    def __init__(self, file_path: Path):
        super().__init__()
        self.setProperty("class", "file-item")
        self.file_path = file_path
        self.total_size = file_path.stat().st_size
        
        self.read_bytes = 0
        self.start_time = None
        self.current_speed = 0.0
        self.is_active = False
        self.is_completed = False

        self.init_ui()
        self.hide()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        self.name_label = QLabel(self.file_path.name)
        self.name_label.setStyleSheet("font-weight: 600; color: #D0DCF0;")
        
        self.status_label = QLabel("Uploading…")
        self.status_label.setStyleSheet("color: #60CDFF; font-weight: bold; font-size: 11px;")
        
        top_row.addWidget(self.name_label, stretch=1)
        top_row.addWidget(self.status_label)
        layout.addLayout(top_row)

        self.pbar = QProgressBar()
        self.pbar.setProperty("class", "file-bar")
        self.pbar.setValue(0)
        layout.addWidget(self.pbar)

        bottom_row = QHBoxLayout()
        self.speed_label = QLabel("0.0 B/s")
        self.speed_label.setStyleSheet("color: #60CDFF; font-size: 11px;")

        self.size_label = QLabel(f"0 B / {format_bytes(self.total_size)}")
        self.size_label.setStyleSheet("color: #7A9AB8; font-size: 11px;")

        self.eta_label = QLabel("ETA: --:--")
        self.eta_label.setStyleSheet("color: #7A9AB8; font-size: 11px;")

        bottom_row.addWidget(self.speed_label)
        bottom_row.addStretch()
        bottom_row.addWidget(self.size_label)
        bottom_row.addStretch()
        bottom_row.addWidget(self.eta_label)
        layout.addLayout(bottom_row)

    def start_uploading(self):
        self.is_active = True
        self.start_time = time.time()
        self.show()

    def set_bytes(self, current_bytes):
        self.read_bytes = current_bytes

    def tick_second(self):
        if not self.is_active or self.start_time is None:
            return

        now = time.time()
        elapsed = max(now - self.start_time, 0.001)
        self.current_speed = self.read_bytes / elapsed

        remaining_bytes = self.total_size - self.read_bytes
        eta = remaining_bytes / self.current_speed if self.current_speed > 0 else float('inf')

        pct = int((self.read_bytes / max(self.total_size, 1)) * 100)
        self.pbar.setValue(pct)

        self.speed_label.setText(f"{format_bytes(self.current_speed)}/s")
        self.size_label.setText(f"{format_bytes(self.read_bytes)} / {format_bytes(self.total_size)}")
        self.eta_label.setText(f"ETA: {format_time(eta)}")

    def mark_complete(self, success, error_msg=""):
        self.is_active = False
        self.is_completed = True
        self.current_speed = 0.0
        self.hide()


class AsyncUploader:
    def __init__(self, token, repo, tag):
        self.token = token
        self.repo = repo
        self.tag = tag
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VER,
            "User-Agent": "PyQt5-Release-Uploader"
        }

    async def get_release(self, session):
        url = f"https://api.github.com/repos/{self.repo}/releases/tags/{quote(self.tag, safe='')}"
        async with session.get(url, headers=self.headers) as resp:
            if resp.status != 200:
                raise RuntimeError(await resp.text())
            return await resp.json()

    async def upload_file(self, session, upload_url, file_path, file_widget, log_cb):
        fn = file_path.name
        sz = file_path.stat().st_size
        target_url = f"{upload_url}?name={quote(fn, safe='')}"

        file_widget.start_uploading()

        class ProgressFileWrapper(io.RawIOBase):
            def __init__(self, fp, total_size):
                super().__init__()
                self.fp = fp
                self.total_size = total_size
                self.read_bytes = 0

            def readinto(self, b):
                chunk = self.fp.read(len(b))
                if chunk:
                    self.read_bytes += len(chunk)
                    file_widget.set_bytes(self.read_bytes)
                    b[:len(chunk)] = chunk
                    return len(chunk)
                return 0

            def readable(self):
                return True

            def __len__(self):
                return self.total_size

        headers = {
            **self.headers,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(sz)
        }

        with open(file_path, "rb") as f:
            wrapped_data = ProgressFileWrapper(f, sz)
            async with session.post(target_url, data=wrapped_data, headers=headers) as resp:
                if resp.status not in (200, 201):
                    raw_err = await resp.text()
                    try:
                        err_json = json.loads(raw_err)
                        msg = err_json.get("message", raw_err)
                        errors = err_json.get("errors", [])
                        if errors and "code" in errors[0]:
                            msg += f" ({errors[0]['code']})"
                    except Exception:
                        msg = raw_err
                    file_widget.mark_complete(False, msg)
                    log_cb(f"✗ {fn}: HTTP {resp.status} - {msg}", "danger")
                    return False
                file_widget.mark_complete(True)
                log_cb(f"✓ {fn} uploaded successfully", "success")
                return True


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GitHub Release Uploader")
        self.resize(780, 750)

        self.selected_files = []
        self.file_widgets = {}
        self.completed_files = 0
        self.total_queue_bytes = 0

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.update_realtime_metrics)

        self.init_ui()

    def create_card(self, title_icon, title_text):
        card = QFrame()
        card.setProperty("class", "card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        icon_lbl = QLabel(title_icon)
        icon_lbl.setProperty("class", "ct-icon")
        title_lbl = QLabel(title_text)
        title_lbl.setProperty("class", "card-title")

        header.addWidget(icon_lbl)
        header.addWidget(title_lbl)
        header.addStretch()

        layout.addLayout(header)
        return card, layout

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(14)

        # Connection Card
        conn_card, conn_layout = self.create_card("⬡", "Connection")
        form = QFormLayout()
        form.setSpacing(10)

        self.token_input = QLineEdit()
        self.token_input.setEchoMode(QLineEdit.Password)
        self.token_input.setPlaceholderText("ghp_xxxxxxxxxxxxxxxxxxxx")

        self.repo_input = QLineEdit()
        self.repo_input.setPlaceholderText("owner/repository")

        self.tag_input = QLineEdit()
        self.tag_input.setPlaceholderText("v1.0.0")

        form.addRow("GitHub Token:", self.token_input)
        form.addRow("Repository:", self.repo_input)
        form.addRow("Release Tag:", self.tag_input)
        conn_layout.addLayout(form)
        main_layout.addWidget(conn_card)

        # Active Uploads Card
        upload_card, upload_layout = self.create_card("↑", "Active Uploads")

        file_row = QHBoxLayout()
        self.file_label = QLineEdit()
        self.file_label.setReadOnly(True)
        self.file_label.setPlaceholderText("Select files or folder…")

        self.browse_files_btn = QPushButton("Browse Files")
        self.browse_folder_btn = QPushButton("Browse Folder")
        self.browse_files_btn.clicked.connect(self.select_files)
        self.browse_folder_btn.clicked.connect(self.select_folder)

        file_row.addWidget(self.file_label, stretch=1)
        file_row.addWidget(self.browse_files_btn)
        file_row.addWidget(self.browse_folder_btn)
        upload_layout.addLayout(file_row)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setMinimumHeight(180)

        self.scroll_content = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(8, 8, 8, 8)
        self.scroll_layout.setSpacing(8)
        self.scroll_layout.addStretch()

        self.scroll_area.setWidget(self.scroll_content)
        upload_layout.addWidget(self.scroll_area)

        action_row = QHBoxLayout()
        workers_lbl = QLabel("Concurrent Workers:")
        self.workers_input = QSpinBox()
        self.workers_input.setRange(1, 16)
        self.workers_input.setValue(4)

        self.upload_btn = QPushButton("↑ Start Upload")
        self.upload_btn.setObjectName("accent-btn")
        self.upload_btn.clicked.connect(self.start_upload_wrapper)

        action_row.addWidget(workers_lbl)
        action_row.addWidget(self.workers_input)
        action_row.addStretch()
        action_row.addWidget(self.upload_btn)
        upload_layout.addLayout(action_row)

        main_layout.addWidget(upload_card)

        # Overall Progress Card
        prog_card, prog_layout = self.create_card("◎", "Overall Progress")
        
        info_row = QHBoxLayout()
        self.overall_info_label = QLabel("0 / 0 Files Uploaded")
        self.overall_info_label.setStyleSheet("color: #7A9AB8; font-size: 11px;")
        
        self.overall_speed_label = QLabel("Speed: 0.0 B/s")
        self.overall_speed_label.setStyleSheet("color: #60CDFF; font-weight: 600; font-size: 11px;")
        
        self.overall_eta_label = QLabel("Total ETA: --:--")
        self.overall_eta_label.setStyleSheet("color: #4EC994; font-weight: 600; font-size: 11px;")

        info_row.addWidget(self.overall_info_label)
        info_row.addStretch()
        info_row.addWidget(self.overall_speed_label)
        info_row.addSpacing(16)
        info_row.addWidget(self.overall_eta_label)
        prog_layout.addLayout(info_row)

        self.total_progress = QProgressBar()
        self.total_progress.setValue(0)
        prog_layout.addWidget(self.total_progress)

        main_layout.addWidget(prog_card)

        # Log Card
        log_card, log_layout = self.create_card("≡", "Activity Log")
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(120)
        log_layout.addWidget(self.log_box)

        main_layout.addWidget(log_card)

    def populate_file_list(self):
        for w in self.file_widgets.values():
            w.deleteLater()
        self.file_widgets.clear()

        while self.scroll_layout.count():
            item = self.scroll_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for fp in self.selected_files:
            fw = FileProgressWidget(fp)
            self.file_widgets[fp] = fw
            self.scroll_layout.addWidget(fw)

        self.scroll_layout.addStretch()

    def select_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Select Files")
        if paths:
            self.selected_files = [Path(p) for p in paths]
            self.file_label.setText(f"{len(self.selected_files)} items selected")
            self.populate_file_list()

    def select_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder")
        if folder:
            p = Path(folder)
            self.selected_files = [x for x in p.iterdir() if x.is_file()]
            self.file_label.setText(f"{len(self.selected_files)} items from folder")
            self.populate_file_list()

    def update_realtime_metrics(self):
        total_speed = 0.0
        total_uploaded_bytes = 0

        for fp, fw in self.file_widgets.items():
            if fw.is_active:
                fw.tick_second()
                total_speed += fw.current_speed
                total_uploaded_bytes += fw.read_bytes
            elif fw.is_completed:
                total_uploaded_bytes += fw.total_size

        remaining_bytes = max(self.total_queue_bytes - total_uploaded_bytes, 0)
        total_eta = remaining_bytes / total_speed if total_speed > 0 else float('inf')

        self.overall_speed_label.setText(f"Speed: {format_bytes(total_speed)}/s")
        self.overall_eta_label.setText(f"Total ETA: {format_time(total_eta)}")

    def log(self, message, style="info"):
        colors = {"info": "#4A6080", "success": "#4EC994", "danger": "#F87272", "warn": "#F0C060"}
        color = colors.get(style, "#D0DCF0")
        self.log_box.append(f'<span style="color: {color};">{message}</span>')

    def start_upload_wrapper(self):
        asyncio.create_task(self.start_upload())

    async def start_upload(self):
        token = self.token_input.text().strip()
        repo = self.repo_input.text().strip()
        tag = self.tag_input.text().strip()
        workers = self.workers_input.value()

        if not (token and repo and tag and self.selected_files):
            QMessageBox.warning(self, "Missing Information", "Please complete all fields and select files.")
            return

        self.upload_btn.setEnabled(False)
        self.browse_files_btn.setEnabled(False)
        self.browse_folder_btn.setEnabled(False)
        self.log("Fetching release metadata…", "info")

        uploader = AsyncUploader(token, repo, tag)

        async with aiohttp.ClientSession() as session:
            try:
                rel = await uploader.get_release(session)
            except Exception as e:
                self.log(f"Error fetching release: {e}", "danger")
                self.upload_btn.setEnabled(True)
                self.browse_files_btn.setEnabled(True)
                self.browse_folder_btn.setEnabled(True)
                return

            upload_url = rel["upload_url"].replace("{?name,label}", "")
            total_files = len(self.selected_files)
            self.completed_files = 0
            self.total_queue_bytes = sum(fp.stat().st_size for fp in self.selected_files)

            self.total_progress.setValue(0)
            self.overall_info_label.setText(f"0 / {total_files} Files Uploaded")

            self.timer.start()

            sem = asyncio.Semaphore(workers)

            async def sem_upload(fp):
                file_widget = self.file_widgets[fp]
                async with sem:
                    res = await uploader.upload_file(
                        session, upload_url, fp, file_widget, self.log
                    )
                    self.completed_files += 1
                    pct = int((self.completed_files / total_files) * 100)
                    self.total_progress.setValue(pct)
                    self.overall_info_label.setText(f"{self.completed_files} / {total_files} Files Uploaded")
                    return res

            tasks = [sem_upload(fp) for fp in self.selected_files]
            await asyncio.gather(*tasks)

            self.timer.stop()
            self.overall_speed_label.setText("Speed: 0.0 B/s")
            self.overall_eta_label.setText("Total ETA: 00:00")
            self.log(f"All {total_files} upload task(s) complete.", "success")

        self.upload_btn.setEnabled(True)
        self.browse_files_btn.setEnabled(True)
        self.browse_folder_btn.setEnabled(True)


def main():
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLESHEET)

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    window = MainWindow()
    window.show()

    with loop:
        loop.run_forever()


if __name__ == "__main__":
    main()