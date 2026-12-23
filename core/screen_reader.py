"""
screen_reader.py
----------------
Captures specific screen regions and performs Optical Character Recognition (OCR).
Used to read the UI state of weapon seekers (e.g., 'TRACKING', 'SEEKER: ON') in real-time.
Supports dynamic vertical ROI switching for collapsed/expanded weapon bars.
"""

import threading
import time
import cv2
import mss
import numpy as np
import pytesseract
from PySide6.QtCore import QThread, Signal

# Define the path to the Tesseract executable
pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'


class ScreenReader(QThread):
    """
    A background thread that continuously captures a dynamically scaled Region of Interest (ROI),
    processes the image using OpenCV, and extracts text using Tesseract OCR.
    Emits `ocr_result` on every completed scan (including opposite-ROI probes) and preserves
    `text_read` for backward compatibility on regular scan changes.
    """
    text_read = Signal(str)
    ocr_result = Signal(str, bool, bool, float)  # (text, is_down_pos, is_probe, capture_time)

    # Reference resolution and ROI captured on a 2560x1440 display
    BASE_WIDTH = 2560
    BASE_HEIGHT = 1440
    BASE_ROI = {"top": 1097, "left": 691, "width": 789, "height": 155}

    # Measured vertical shift (dx=0) on 2560x1440 when the bottom weapon bar is collapsed
    BASE_OFFSET_Y = 50

    # Target pixel height before passing the crop to Tesseract (155px * 2 on 1440p)
    TARGET_OCR_HEIGHT = 310

    def __init__(self):
        super().__init__()
        self.running = True
        self._state_lock = threading.Lock()
        self.last_text = ""
        self.down_position = False
        self._probe_requested = False
        self.roi_up: dict[str, int] = {}
        self.roi_down: dict[str, int] = {}
        self.roi: dict[str, int] = {}

    def _calculate_roi(self, monitor: dict[str, int], offset_y: int = 0) -> dict[str, int]:
        """
        Calculates the ROI dynamically using bottom-center anchor scaling
        to support different monitor resolutions and aspect ratios (16:9, 16:10, 21:9).
        """
        screen_w = monitor["width"]
        screen_h = monitor["height"]
        scale = screen_h / self.BASE_HEIGHT

        # Offsets relative to the bottom-center anchor on the reference display
        base_center_x = self.BASE_WIDTH / 2.0
        offset_from_center_x = self.BASE_ROI["left"] - base_center_x
        offset_from_bottom_y = self.BASE_HEIGHT - (self.BASE_ROI["top"] + offset_y)

        width = max(1, round(self.BASE_ROI["width"] * scale))
        height = max(1, round(self.BASE_ROI["height"] * scale))
        left = monitor["left"] + round((screen_w / 2.0) + (offset_from_center_x * scale))
        top = monitor["top"] + round(screen_h - (offset_from_bottom_y * scale))

        # Clamp coordinates to stay strictly within primary monitor bounds
        left = max(monitor["left"], min(left, monitor["left"] + screen_w - width))
        top = max(monitor["top"], min(top, monitor["top"] + screen_h - height))

        return {
            "top": top,
            "left": left,
            "width": width,
            "height": height,
        }

    def request_probe(self):
        """Queues a single OCR scan on the opposite vertical ROI position."""
        with self._state_lock:
            self._probe_requested = True

    def cancel_probe(self):
        """Cancels any queued opposite-ROI probe."""
        with self._state_lock:
            self._probe_requested = False

    def set_down_position(self, is_down: bool, seed_text: str | None = None):
        """
        Commits the active ROI position after a confirmed probe match.

        Args:
            is_down (bool): True to use the lowered ROI, False for the default ROI.
            seed_text (str | None): Verified text already emitted from the probe scan.
        """
        with self._state_lock:
            self.down_position = is_down
            self._probe_requested = False
            if self.roi_up and self.roi_down:
                self.roi = self.roi_down if is_down else self.roi_up
            if seed_text is not None:
                self.last_text = seed_text

    def run(self):
        """
        Main execution loop for the thread.
        Captures the screen, applies image processing, and runs OCR at ~50 Hz.
        """
        # Using a safe and stable configuration for PyTesseract (Assume a single uniform block of text)
        tess_config = '--psm 6'

        with mss.mss() as sct:
            # sct.monitors[1] targets the primary display
            primary_monitor = sct.monitors[1]
            with self._state_lock:
                self.roi_up = self._calculate_roi(primary_monitor, offset_y=0)
                self.roi_down = self._calculate_roi(primary_monitor, offset_y=self.BASE_OFFSET_Y)
                self.roi = self.roi_down if self.down_position else self.roi_up

            while self.running:
                start_time = time.time()
                try:
                    with self._state_lock:
                        is_probe = self._probe_requested
                        if is_probe:
                            self._probe_requested = False
                            target_down = not self.down_position
                        else:
                            target_down = self.down_position
                        target_roi = self.roi_down if target_down else self.roi_up

                    capture_time = time.time()
                    sct_img = sct.grab(target_roi)
                    img = np.array(sct_img)

                    # Image processing for consistent OCR accuracy across resolutions
                    gray = cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY)
                    ocr_scale = self.TARGET_OCR_HEIGHT / gray.shape[0]
                    gray = cv2.resize(
                        gray,
                        None,
                        fx=ocr_scale,
                        fy=ocr_scale,
                        interpolation=cv2.INTER_CUBIC,
                    )
                    _, thresh = cv2.threshold(gray, 210, 255, cv2.THRESH_BINARY_INV)

                    # Extract text, strip whitespace, and normalize to lowercase
                    text = pytesseract.image_to_string(thresh, config=tess_config).strip().lower()

                    self.ocr_result.emit(text, target_down, is_probe, capture_time)

                    emit_legacy = False
                    if not is_probe:
                        with self._state_lock:
                            if text != self.last_text:
                                self.last_text = text
                                emit_legacy = True
                    if emit_legacy:
                        self.text_read.emit(text)

                except Exception as e:
                    print(f"[ERROR] [SCREEN READER] Loop failed: {e}")

                # Aggressive timing optimization targeting ~50 checks per second
                elapsed = time.time() - start_time
                sleep_time = max(0.02 - elapsed, 0.005)
                time.sleep(sleep_time)

    def stop(self):
        """Safely stops the execution loop and waits for the thread to terminate."""
        self.running = False
        self.wait()