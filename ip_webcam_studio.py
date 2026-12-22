import collections
import datetime
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import cv2
from PIL import Image, ImageTk

APP_TITLE = "Dual IP Webcam Studio"
APP_VERSION = "1.4.1"
LOGO_FILENAME = "cl_logo.png"
DEFAULT_CAM_1_IP = "192.168.1.106:8080"
DEFAULT_CAM_2_IP = "192.168.1.107:8080"
SPEED_OPTIONS = ["0.05x", "0.1x", "0.25x", "0.5x", "1.0x", "1.5x", "2.0x"]


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


def get_default_save_dir() -> str:
    """Resolve a writable recordings folder across different Windows PCs/profiles."""
    candidates = [
        os.path.join(os.path.expanduser("~"), "Videos", "DualIPWebcamStudio"),
        os.path.join(os.path.expanduser("~"), "Documents", "DualIPWebcamStudio"),
        os.path.join(os.environ.get("USERPROFILE", ""), "Videos", "DualIPWebcamStudio"),
        os.path.join(tempfile.gettempdir(), "DualIPWebcamStudio"),
    ]
    for path in candidates:
        if not path:
            continue
        try:
            os.makedirs(path, exist_ok=True)
            test_file = os.path.join(path, ".write_test")
            with open(test_file, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(test_file)
            return path
        except Exception:
            continue
    return os.getcwd()


def load_logo_photo(max_size):
    logo_path = resource_path(LOGO_FILENAME)
    if not os.path.exists(logo_path):
        return None
    try:
        img = Image.open(logo_path).convert("RGBA")
        img.thumbnail(max_size)
        return ImageTk.PhotoImage(img)
    except Exception:
        return None


def zoom_percent_to_factor(pct: float) -> float:
    clamped = max(1.0, min(100.0, float(pct)))
    return 1.0 + ((clamped - 1.0) / 99.0) * 3.0


def normalize_stream_source(raw: str):
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if text.startswith(("http://", "https://", "rtsp://")):
        return text
    return f"http://{text}/video"


class SegmentReaderCache:
    """Keeps recent cv2.VideoCapture handles open to avoid freeze on scrub."""

    def __init__(self, max_open: int = 3):
        self.max_open = max_open
        self.cache = collections.OrderedDict()
        self.lock = threading.Lock()

    def read_frame(self, path: str, local_idx: int):
        with self.lock:
            cap = self.cache.get(path)
            if cap is None or not cap.isOpened():
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                cap = cv2.VideoCapture(path)
                if not cap.isOpened():
                    return None
                self.cache[path] = cap
                while len(self.cache) > self.max_open:
                    _old_p, old_cap = self.cache.popitem(last=False)
                    try:
                        old_cap.release()
                    except Exception:
                        pass
            else:
                self.cache.move_to_end(path)

            pos = int(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
            if abs(pos - local_idx) > 1:
                cap.set(cv2.CAP_PROP_POS_FRAMES, local_idx)
            elif pos < local_idx:
                for _ in range(local_idx - pos):
                    if not cap.grab():
                        break
            ret, frame = cap.read()
            if not ret or frame is None:
                cap.set(cv2.CAP_PROP_POS_FRAMES, local_idx)
                ret, frame = cap.read()
            return frame if ret else None

    def clear(self):
        with self.lock:
            for _p, cap in self.cache.items():
                try:
                    cap.release()
                except Exception:
                    pass
            self.cache.clear()


class SessionBufferWriter:
    """Rolling disk-backed session buffer with cached segment reader."""

    def __init__(self, prefix: str, segment_seconds: float = 10.0, max_segments: int = 720):
        self.prefix = prefix
        self.segment_seconds = segment_seconds
        self.max_segments = max_segments
        self.temp_dir = tempfile.mkdtemp(prefix=f"dual_cam_{prefix}_")
        self.lock = threading.Lock()
        self.reader_cache = SegmentReaderCache(max_open=3)

        self.writer = None
        self.writer_size = None
        self.seg_start_perf = 0.0
        self.current_seg_path = None
        self.segments = collections.deque()
        self.total_frames = 0
        self.start_wall = None

    def append_frame(self, frame, wall_ts: float, fps: float = 20.0):
        h, w = frame.shape[:2]
        now_perf = time.perf_counter()
        with self.lock:
            if self.start_wall is None:
                self.start_wall = wall_ts

            need_new_seg = (
                self.writer is None
                or self.writer_size != (w, h)
                or (now_perf - self.seg_start_perf) >= self.segment_seconds
            )
            if need_new_seg:
                self._rotate_locked((w, h), wall_ts, now_perf, fps)

            if self.writer is not None:
                self.writer.write(frame)
                self.total_frames += 1
                if self.segments:
                    s_ts, _e_ts, p, cnt = self.segments[-1]
                    self.segments[-1] = (s_ts, wall_ts, p, cnt + 1)

    def _rotate_locked(self, size, wall_ts, now_perf, fps):
        if self.writer is not None:
            try:
                self.writer.release()
            except Exception:
                pass
            self.writer = None

        fname = f"seg_{int(wall_ts * 1000)}.avi"
        path = os.path.join(self.temp_dir, fname)
        fourcc = cv2.VideoWriter_fourcc(*"MJPG")
        writer = cv2.VideoWriter(path, fourcc, max(5.0, min(30.0, fps)), size)
        if not writer.isOpened():
            self.writer = None
            return

        self.writer = writer
        self.writer_size = size
        self.seg_start_perf = now_perf
        self.current_seg_path = path
        self.segments.append((wall_ts, wall_ts, path, 0))

        while len(self.segments) > self.max_segments:
            _s, _e, old_path, _c = self.segments.popleft()
            if old_path != self.current_seg_path:
                try:
                    os.remove(old_path)
                except Exception:
                    pass

    def frame_count(self) -> int:
        with self.lock:
            return self.total_frames

    def read_frame_at_index(self, target_idx: int):
        with self.lock:
            segs = list(self.segments)
            cur_path = self.current_seg_path
        if not segs:
            return None, 0.0

        acc = 0
        chosen = None
        local_idx = 0
        for s_ts, e_ts, path, cnt in segs:
            if target_idx < acc + cnt:
                chosen = (s_ts, e_ts, path, cnt)
                local_idx = max(0, target_idx - acc)
                break
            acc += cnt
        if chosen is None:
            chosen = segs[-1]
            local_idx = max(0, chosen[3] - 1)

        s_ts, e_ts, path, cnt = chosen
        if path == cur_path and len(segs) > 1:
            prev_s, prev_e, prev_p, prev_c = segs[-2]
            frame = self.reader_cache.read_frame(prev_p, max(0, prev_c - 1))
            return frame, prev_e

        frame = self.reader_cache.read_frame(path, local_idx)
        frac = local_idx / max(1, cnt)
        ts = s_ts + (e_ts - s_ts) * frac
        return frame, ts

    def cleanup(self):
        self.reader_cache.clear()
        with self.lock:
            if self.writer is not None:
                try:
                    self.writer.release()
                except Exception:
                    pass
                self.writer = None
        try:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        except Exception:
            pass


class FullscreenViewer:
    """Separate maximized fullscreen window for Cam 1 or Cam 2."""

    def __init__(self, parent, slot):
        self.parent = parent
        self.slot = slot
        self.title = slot.title

        self.top = tk.Toplevel(parent)
        self.top.title(f"{self.title} - Fullscreen")
        self.top.configure(bg="#000000")

        screen_w = self.top.winfo_screenwidth()
        screen_h = self.top.winfo_screenheight()
        self.top.geometry(f"{screen_w}x{screen_h}+0+0")
        try:
            self.top.state("zoomed")
        except Exception:
            pass

        control_panel = tk.Frame(self.top, bg="#181818", padx=12, pady=8)
        control_panel.pack(side=tk.BOTTOM, fill=tk.X)

        slider_row = tk.Frame(control_panel, bg="#181818")
        slider_row.pack(fill=tk.X, pady=(0, 6))

        self.fs_scale = tk.Scale(
            slider_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=0,
            bg="#181818",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
        )
        self.fs_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.fs_scale.bind("<ButtonPress-1>", self._on_fs_press)
        self.fs_scale.bind("<B1-Motion>", self._on_fs_drag)
        self.fs_scale.bind("<ButtonRelease-1>", self._on_fs_release)

        self.fs_time_label = tk.Label(
            slider_row,
            text="READY",
            fg="#4fc3f7",
            bg="#181818",
            font=("Consolas", 9, "bold"),
            width=26,
            anchor="e",
        )
        self.fs_time_label.pack(side=tk.RIGHT)

        btn_row = tk.Frame(control_panel, bg="#181818")
        btn_row.pack(fill=tk.X)

        tk.Label(
            btn_row,
            text=f"{self.title} Fullscreen",
            fg="#90caf9",
            bg="#181818",
            font=("Segoe UI", 10, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 10))

        tk.Button(
            btn_row,
            text="◀ -1f",
            command=lambda: self.slot.step_replay_frame(-1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        self.btn_fs_play = tk.Button(
            btn_row,
            text="▶ Play",
            command=self._toggle_play,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            btn_row,
            text="+1f ▶",
            command=lambda: self.slot.step_replay_frame(1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        tk.Label(btn_row, text="Speed:", fg="#e0e0e0", bg="#181818", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT, padx=(8, 4)
        )

        self.fs_speed_var = tk.StringVar(value=self.slot.speed_var.get())
        self.fs_speed_menu = tk.OptionMenu(
            btn_row,
            self.fs_speed_var,
            *SPEED_OPTIONS,
            command=self._change_speed,
        )
        self.fs_speed_menu.config(
            bg="#2c2c2c",
            fg="#ffffff",
            activebackground="#3e3e3e",
            activeforeground="#ffffff",
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            padx=6,
            pady=2,
        )
        self.fs_speed_menu["menu"].config(bg="#2c2c2c", fg="#ffffff")
        self.fs_speed_menu.pack(side=tk.LEFT, padx=(0, 8))

        tk.Label(btn_row, text="Zoom:", fg="#e0e0e0", bg="#181818", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT, padx=(4, 2)
        )

        self.fs_zoom_scale = tk.Scale(
            btn_row,
            from_=1,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=0,
            length=130,
            bg="#181818",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
            command=self._on_fs_zoom,
        )
        self.fs_zoom_scale.set(self.slot.zoom_percent)
        self.fs_zoom_scale.pack(side=tk.LEFT, padx=2)

        self.fs_zoom_lbl = tk.Label(
            btn_row,
            text=f"{self.slot.zoom_percent}%",
            fg="#4fc3f7",
            bg="#181818",
            font=("Consolas", 9, "bold"),
            width=5,
        )
        self.fs_zoom_lbl.pack(side=tk.LEFT)

        tk.Button(
            btn_row,
            text="Reset Zoom",
            command=self._reset_zoom,
            bg="#455a64",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 6))

        tk.Button(
            btn_row,
            text="🔴 Go Live",
            command=self.slot.resume_live_from_scrub,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            btn_row,
            text="✕ Exit (Esc)",
            command=self.close,
            bg="#c62828",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        self.canvas = tk.Canvas(self.top, bg="#000000", highlightthickness=0)
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas_img_id = self.canvas.create_image(0, 0, anchor=tk.NW)

        self.canvas.bind("<ButtonPress-1>", self._start_pan)
        self.canvas.bind("<B1-Motion>", self._drag_pan)
        self.canvas.bind("<MouseWheel>", self._on_wheel_zoom)
        self.top.bind("<Escape>", lambda _e: self.close())
        self.top.protocol("WM_DELETE_WINDOW", self.close)

        self.top.lift()
        self.top.focus_force()

        self.closed = False
        self.fs_seeking = False
        self.pan_last = None
        self.timer_id = None
        self.top.after(40, self._refresh)

    def _on_fs_zoom(self, val):
        pct = int(float(val))
        self.slot.set_zoom_percent(pct)
        self.fs_zoom_lbl.config(text=f"{pct}%")

    def _reset_zoom(self):
        self.slot.reset_zoom()
        self.fs_zoom_scale.set(1)
        self.fs_zoom_lbl.config(text="1%")

    def _start_pan(self, event):
        self.pan_last = (event.x, event.y)

    def _drag_pan(self, event):
        if self.pan_last is None:
            return
        dx = event.x - self.pan_last[0]
        dy = event.y - self.pan_last[1]
        self.pan_last = (event.x, event.y)
        self.slot.pan_by(dx, dy)

    def _on_wheel_zoom(self, event):
        delta = 5 if event.delta > 0 else -5
        new_pct = max(1, min(100, self.slot.zoom_percent + delta))
        self.fs_zoom_scale.set(new_pct)
        self.slot.set_zoom_percent(new_pct)
        self.fs_zoom_lbl.config(text=f"{new_pct}%")

    def _toggle_play(self):
        if self.slot.is_replay and self.slot.replay_cap:
            self.slot.toggle_play_pause()
            self._sync_controls()

    def _change_speed(self, selected):
        self.slot.set_speed(selected, announce=True)
        self._sync_controls()

    def _on_fs_press(self, _event):
        self.fs_seeking = True
        self.slot.begin_seek()

    def _on_fs_drag(self, _event):
        target = int(self.fs_scale.get())
        if self.slot.is_replay:
            self.slot.scrub_replay_preview(target)
        elif self.slot.is_running:
            self.slot.scrub_live_preview(target, force=False)
        self.fs_time_label.config(text=self.slot.time_label.cget("text"))

    def _on_fs_release(self, _event):
        target = int(self.fs_scale.get())
        if self.slot.is_replay:
            self.slot.commit_replay_seek(target)
        elif self.slot.is_running:
            self.slot.commit_live_seek(target)
        self.fs_seeking = False

    def _sync_controls(self):
        self.fs_speed_var.set(self.slot.speed_var.get())
        if int(self.fs_zoom_scale.get()) != self.slot.zoom_percent:
            self.fs_zoom_scale.set(self.slot.zoom_percent)
            self.fs_zoom_lbl.config(text=f"{self.slot.zoom_percent}%")

        if self.slot.is_replay:
            self.btn_fs_play.config(
                text="▶ Play" if self.slot.replay_paused else "⏸ Pause",
                bg="#2e7d32" if self.slot.replay_paused else "#455a64",
            )
            if not self.fs_seeking and not self.slot.is_seeking and self.slot.total_frames > 0:
                self.fs_scale.config(from_=0, to=max(1, self.slot.total_frames - 1))
                if int(self.fs_scale.get()) != self.slot.current_frame_pos:
                    self.fs_scale.set(self.slot.current_frame_pos)
        elif self.slot.is_running:
            self.btn_fs_play.config(text="LIVE", bg="#2e7d32")
            max_idx = self.slot.get_session_frame_count()
            if not self.fs_seeking and not self.slot.is_seeking and max_idx > 0:
                self.fs_scale.config(from_=0, to=max(1, max_idx - 1))
                pos = self.slot.scrub_live_index if self.slot.scrubbing_live else max_idx - 1
                if int(self.fs_scale.get()) != pos:
                    self.fs_scale.set(pos)

        self.fs_time_label.config(text=self.slot.time_label.cget("text"))

    def _refresh(self):
        if self.closed or not self.top.winfo_exists():
            return
        self._sync_controls()

        frame = self.slot.get_current_display_frame()
        if frame is not None:
            w = self.canvas.winfo_width()
            h = self.canvas.winfo_height()
            if w <= 20 or h <= 20:
                w = self.top.winfo_screenwidth()
                h = max(200, self.top.winfo_screenheight() - 120)

            cropped = self.slot.apply_zoom_crop(frame)
            resized = cv2.resize(cropped, (w, h), interpolation=cv2.INTER_LINEAR)
            rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
            tk_img = ImageTk.PhotoImage(Image.fromarray(rgb))
            self.canvas.itemconfig(self.canvas_img_id, image=tk_img)
            self.canvas.imgtk = tk_img

        self.timer_id = self.top.after(40, self._refresh)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.timer_id:
            try:
                self.top.after_cancel(self.timer_id)
            except Exception:
                pass
            self.timer_id = None
        try:
            self.top.destroy()
        except Exception:
            pass


class DualFullscreenViewer:
    """Side-by-side fullscreen viewer for Cam 1 & Cam 2."""

    def __init__(self, parent, app):
        self.app = app
        self.top = tk.Toplevel(parent)
        self.top.title("Dual Cameras - Fullscreen")
        self.top.configure(bg="#000000")
        try:
            self.top.state("zoomed")
        except Exception:
            pass

        bar = tk.Frame(self.top, bg="#181818", padx=12, pady=8)
        bar.pack(side=tk.BOTTOM, fill=tk.X)

        tk.Button(
            bar,
            text="▶/⏸ Play Both",
            command=app.toggle_play_both,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=3)

        tk.Button(
            bar,
            text="◀ -1f Both",
            command=lambda: app.step_both(-1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=3)

        tk.Button(
            bar,
            text="+1f Both ▶",
            command=lambda: app.step_both(1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=3)

        tk.Button(
            bar,
            text="🔴 Go Live Both",
            command=app.go_live_both,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=8)

        tk.Button(
            bar,
            text="✕ Exit (Esc)",
            command=self.close,
            bg="#c62828",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        grid = tk.Frame(self.top, bg="#000000")
        grid.pack(fill=tk.BOTH, expand=True)
        grid.columnconfigure(0, weight=1, uniform="fs")
        grid.columnconfigure(1, weight=1, uniform="fs")
        grid.rowconfigure(0, weight=1)

        self.c1 = tk.Canvas(grid, bg="#000000", highlightthickness=0)
        self.c1.grid(row=0, column=0, sticky="nsew", padx=(0, 2))
        self.c1_img = self.c1.create_image(0, 0, anchor=tk.NW)

        self.c2 = tk.Canvas(grid, bg="#000000", highlightthickness=0)
        self.c2.grid(row=0, column=1, sticky="nsew", padx=(2, 0))
        self.c2_img = self.c2.create_image(0, 0, anchor=tk.NW)

        self.top.bind("<Escape>", lambda _e: self.close())
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.closed = False
        self.timer_id = self.top.after(40, self._refresh)

    def _draw_slot(self, slot, canvas, img_id):
        frame = slot.get_current_display_frame()
        if frame is None:
            return
        w = max(50, canvas.winfo_width())
        h = max(50, canvas.winfo_height())
        cropped = slot.apply_zoom_crop(frame)
        resized = cv2.resize(cropped, (w, h), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        tk_img = ImageTk.PhotoImage(Image.fromarray(rgb))
        canvas.itemconfig(img_id, image=tk_img)
        canvas.imgtk = tk_img

    def _refresh(self):
        if self.closed or not self.top.winfo_exists():
            return
        self._draw_slot(self.app.cam1, self.c1, self.c1_img)
        self._draw_slot(self.app.cam2, self.c2, self.c2_img)
        self.timer_id = self.top.after(40, self._refresh)

    def close(self):
        self.closed = True
        if self.timer_id:
            try:
                self.top.after_cancel(self.timer_id)
            except Exception:
                pass
        try:
            self.top.destroy()
        except Exception:
            pass


class CameraSlot:
    def __init__(
        self,
        parent,
        title,
        default_ip,
        save_dir,
        status_callback,
        on_live_started=None,
    ):
        self.parent = parent
        self.title = title
        self.save_dir = save_dir
        self.status_callback = status_callback
        self.on_live_started = on_live_started

        self.is_running = False
        self.is_recording = False
        self.is_replay = False
        self.stop_event = threading.Event()
        self.capture_thread = None

        self.record_lock = threading.Lock()
        self.out = None
        self.record_size = None
        self.record_path = None

        self.state_lock = threading.Lock()
        self.latest_frame = None
        self.displayed_frame = None
        self.live_history = collections.deque(maxlen=600)
        self.session_buffer = SessionBufferWriter(
            prefix=title.lower().replace(" ", "_"),
            segment_seconds=10.0,
            max_segments=720,
        )

        # Scrubbing & race-condition guards
        self.is_seeking = False
        self.scrubbing_live = False
        self.scrub_live_index = 0
        self.seek_epoch = 0
        self.last_scrub_render_perf = 0.0
        self.pending_scrub_timer = None
        self._scrub_inflight = False

        # Replay state
        self.replay_cap = None
        self.replay_path = None
        self.replay_paused = True
        self.speed_multiplier = 1.0
        self.base_fps = 25.0
        self.total_frames = 0
        self.current_frame_pos = 0
        self.replay_anchor_perf = None
        self.replay_anchor_frame = 0
        self.replay_timer_id = None
        self.ui_timer_id = None
        self.fullscreen_win = None

        # Zoom & Pan
        self.zoom_percent = 1
        self.pan_cx = 0.5
        self.pan_cy = 0.5
        self._pan_drag_last = None

        self._build_ui(parent, title, default_ip)
        self._schedule_ui_loop()

    def _build_ui(self, parent, title, default_ip):
        self.frame = tk.LabelFrame(
            parent,
            text=f" {title} ",
            fg="#90caf9",
            bg="#1b1b1b",
            font=("Segoe UI", 10, "bold"),
            padx=8,
            pady=8,
            bd=2,
            relief=tk.GROOVE,
        )

        ip_row = tk.Frame(self.frame, bg="#1b1b1b")
        ip_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(ip_row, text="IP:", fg="#ffffff", bg="#1b1b1b", font=("Segoe UI", 10, "bold")).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        self.ip_entry = tk.Entry(ip_row, font=("Segoe UI", 10))
        self.ip_entry.insert(0, default_ip)
        self.ip_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        tk.Button(
            ip_row,
            text="▶ Live",
            command=lambda: self.start_live(trigger_pair=True),
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            ip_row,
            text="■ Stop",
            command=self.stop_stream,
            bg="#c62828",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=2)

        self.canvas_w = 600
        self.canvas_h = 340
        self.canvas = tk.Canvas(
            self.frame,
            width=self.canvas_w,
            height=self.canvas_h,
            bg="#000000",
            highlightthickness=1,
            highlightbackground="#3a3a3a",
        )
        self.canvas.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.canvas_img_id = self.canvas.create_image(0, 0, anchor=tk.NW)
        self.canvas.bind("<ButtonPress-1>", self._on_canvas_press)
        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.canvas.bind("<MouseWheel>", self._on_canvas_wheel)

        timeline_row = tk.Frame(self.frame, bg="#1b1b1b")
        timeline_row.pack(fill=tk.X, pady=(0, 6))

        self.timeline_scale = tk.Scale(
            timeline_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=0,
            bg="#1b1b1b",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
        )
        self.timeline_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.timeline_scale.bind("<ButtonPress-1>", self._on_timeline_press)
        self.timeline_scale.bind("<B1-Motion>", self._on_timeline_drag)
        self.timeline_scale.bind("<ButtonRelease-1>", self._on_timeline_release)

        self.time_label = tk.Label(
            timeline_row,
            text="STOPPED",
            fg="#bdbdbd",
            bg="#1b1b1b",
            font=("Consolas", 9, "bold"),
            width=26,
            anchor="e",
        )
        self.time_label.pack(side=tk.RIGHT)

        btn_row_1 = tk.Frame(self.frame, bg="#1b1b1b")
        btn_row_1.pack(fill=tk.X, pady=(0, 4))

        self.btn_record = tk.Button(
            btn_row_1,
            text="● Rec",
            command=self.toggle_record,
            bg="#ef6c00",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        )
        self.btn_record.pack(side=tk.LEFT, padx=(0, 3))

        tk.Button(
            btn_row_1,
            text="📂 Open Rec",
            command=self.open_recording_file_dialog,
            bg="#1565c0",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            btn_row_1,
            text="◀ -1f",
            command=lambda: self.step_replay_frame(-1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=7,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        self.btn_play_pause = tk.Button(
            btn_row_1,
            text="▶ Play",
            command=self.toggle_play_pause,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        )
        self.btn_play_pause.pack(side=tk.LEFT, padx=2)

        tk.Button(
            btn_row_1,
            text="+1f ▶",
            command=lambda: self.step_replay_frame(1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=7,
            pady=4,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            btn_row_1,
            text="⛶ Fullscreen",
            command=self.open_fullscreen,
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        ).pack(side=tk.RIGHT)

        btn_row_2 = tk.Frame(self.frame, bg="#1b1b1b")
        btn_row_2.pack(fill=tk.X)

        tk.Button(
            btn_row_2,
            text="🔴 Go Live",
            command=self.resume_live_from_scrub,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Label(btn_row_2, text="Speed:", fg="#e0e0e0", bg="#1b1b1b", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT, padx=(0, 2)
        )
        self.speed_var = tk.StringVar(value="1.0x")
        self.speed_menu = tk.OptionMenu(
            btn_row_2, self.speed_var, *SPEED_OPTIONS, command=lambda s: self.set_speed(s, announce=True)
        )
        self.speed_menu.config(
            bg="#2c2c2c",
            fg="#ffffff",
            activebackground="#3e3e3e",
            activeforeground="#ffffff",
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            padx=4,
            pady=1,
        )
        self.speed_menu["menu"].config(bg="#2c2c2c", fg="#ffffff")
        self.speed_menu.pack(side=tk.LEFT, padx=(0, 8))

        tk.Label(btn_row_2, text="Zoom:", fg="#e0e0e0", bg="#1b1b1b", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT, padx=(0, 2)
        )
        self.zoom_scale = tk.Scale(
            btn_row_2,
            from_=1,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=0,
            length=110,
            bg="#1b1b1b",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
            command=self._on_zoom_slider,
        )
        self.zoom_scale.set(1)
        self.zoom_scale.pack(side=tk.LEFT)

        self.zoom_lbl = tk.Label(
            btn_row_2, text="1%", fg="#4fc3f7", bg="#1b1b1b", font=("Consolas", 9, "bold"), width=5
        )
        self.zoom_lbl.pack(side=tk.LEFT)

        tk.Button(
            btn_row_2,
            text="Reset",
            command=self.reset_zoom,
            bg="#455a64",
            fg="white",
            font=("Segoe UI", 8, "bold"),
            relief=tk.FLAT,
            padx=6,
            pady=2,
        ).pack(side=tk.RIGHT)

    def _set_status(self, msg: str, color: str = "#90caf9"):
        try:
            self.frame.after(0, lambda m=msg, c=color: self.status_callback(m, c))
        except Exception:
            pass

    def get_session_frame_count(self) -> int:
        return self.session_buffer.frame_count()

    # ---------------- Zoom & Pan ----------------
    def _on_zoom_slider(self, val):
        self.set_zoom_percent(int(float(val)))
        self._redraw_current_frame()

    def set_zoom_percent(self, pct: int):
        self.zoom_percent = max(1, min(100, int(pct)))
        if self.zoom_percent == 1:
            self.pan_cx = 0.5
            self.pan_cy = 0.5
        if int(self.zoom_scale.get()) != self.zoom_percent:
            self.zoom_scale.set(self.zoom_percent)
        self.zoom_lbl.config(text=f"{self.zoom_percent}%")

    def reset_zoom(self):
        self.set_zoom_percent(1)
        self._redraw_current_frame()

    def pan_by(self, dx_px: float, dy_px: float):
        factor = zoom_percent_to_factor(self.zoom_percent)
        if factor <= 1.0:
            return
        w = max(1, self.canvas.winfo_width())
        h = max(1, self.canvas.winfo_height())
        half_span = 0.5 / factor
        self.pan_cx = max(half_span, min(1.0 - half_span, self.pan_cx - (dx_px / w) / factor))
        self.pan_cy = max(half_span, min(1.0 - half_span, self.pan_cy - (dy_px / h) / factor))
        self._redraw_current_frame()

    def _on_canvas_press(self, event):
        self._pan_drag_last = (event.x, event.y)

    def _on_canvas_drag(self, event):
        if self._pan_drag_last is None:
            return
        dx = event.x - self._pan_drag_last[0]
        dy = event.y - self._pan_drag_last[1]
        self._pan_drag_last = (event.x, event.y)
        self.pan_by(dx, dy)

    def _on_canvas_wheel(self, event):
        delta = 5 if event.delta > 0 else -5
        self.set_zoom_percent(self.zoom_percent + delta)
        self._redraw_current_frame()

    def apply_zoom_crop(self, frame):
        factor = zoom_percent_to_factor(self.zoom_percent)
        if factor <= 1.001:
            return frame
        h, w = frame.shape[:2]
        crop_w = max(16, int(w / factor))
        crop_h = max(16, int(h / factor))
        cx = int(self.pan_cx * w)
        cy = int(self.pan_cy * h)
        x1 = max(0, min(w - crop_w, cx - crop_w // 2))
        y1 = max(0, min(h - crop_h, cy - crop_h // 2))
        return frame[y1 : y1 + crop_h, x1 : x1 + crop_w]

    def _redraw_current_frame(self):
        frame = self.get_current_display_frame()
        if frame is not None:
            self.display_bgr_frame(frame, store_displayed=False)

    def get_current_display_frame(self):
        with self.state_lock:
            if self.displayed_frame is not None:
                return self.displayed_frame
            if self.latest_frame is not None:
                return self.latest_frame
        return None

    def display_bgr_frame(self, frame, store_displayed=True):
        if frame is None:
            return
        if store_displayed:
            with self.state_lock:
                self.displayed_frame = frame

        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w <= 20 or h <= 20:
            w, h = self.canvas_w, self.canvas_h

        cropped = self.apply_zoom_crop(frame)
        resized = cv2.resize(cropped, (w, h), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        tk_img = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.canvas.itemconfig(self.canvas_img_id, image=tk_img)
        self.canvas.imgtk = tk_img

    def open_fullscreen(self):
        if self.fullscreen_win is not None and not self.fullscreen_win.closed:
            self.fullscreen_win.top.lift()
            self.fullscreen_win.top.focus_force()
            return
        self.fullscreen_win = FullscreenViewer(self.parent.winfo_toplevel(), self)

    # ---------------- Live Capture & Reconnect ----------------
    def start_live(self, trigger_pair: bool = True):
        src = normalize_stream_source(self.ip_entry.get())
        if src is None:
            messagebox.showwarning("Invalid IP", f"{self.title}: Enter a valid IP or camera index.")
            return
        self._close_replay()
        self.stop_stream(keep_buffer=True)

        self.stop_event.clear()
        self.is_running = True
        self.scrubbing_live = False
        self.capture_thread = threading.Thread(target=self._capture_loop, args=(src,), daemon=True)
        self.capture_thread.start()
        self._set_status(f"{self.title}: Connecting to {src}...", "#4fc3f7")

        if trigger_pair and callable(self.on_live_started):
            self.on_live_started(self)

    def _open_capture(self, src):
        cap = cv2.VideoCapture(src)
        if cap.isOpened():
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 4000)
                cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000)
            except Exception:
                pass
        return cap

    def _capture_loop(self, src):
        backoff = 1.0
        while not self.stop_event.is_set():
            cap = self._open_capture(src)
            if not cap.isOpened():
                self._set_status(f"{self.title}: Reconnecting in {backoff:.0f}s...", "#ffb74d")
                time.sleep(backoff)
                backoff = min(8.0, backoff * 1.5)
                continue

            backoff = 1.0
            self._set_status(f"{self.title}: LIVE", "#66bb6a")
            last_wall = time.time()

            while not self.stop_event.is_set():
                ret, frame = cap.read()
                if not ret or frame is None:
                    break
                now_wall = time.time()
                fps = 1.0 / max(0.03, min(0.5, now_wall - last_wall))
                last_wall = now_wall

                with self.state_lock:
                    self.latest_frame = frame
                    self.live_history.append((now_wall, frame))

                self.session_buffer.append_frame(frame, now_wall, fps=fps)
                self._write_recording_frame(frame, fps)

            cap.release()
            if not self.stop_event.is_set():
                time.sleep(backoff)

        self.is_running = False
        self._set_status(f"{self.title}: STOPPED", "#bdbdbd")

    def stop_stream(self, keep_buffer: bool = True):
        self.stop_event.set()
        if self.capture_thread and self.capture_thread.is_alive():
            self.capture_thread.join(timeout=1.5)
        self.capture_thread = None
        self.is_running = False
        self._stop_recording()
        if not keep_buffer:
            self.session_buffer.cleanup()

    # ---------------- Recording ----------------
    def toggle_record(self):
        if not self.is_recording:
            if not self.is_running:
                messagebox.showinfo("Not Live", f"{self.title}: Start Live before recording.")
                return
            os.makedirs(self.save_dir, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            cam_tag = self.title.lower().replace(" ", "_")
            self.record_path = os.path.join(self.save_dir, f"{cam_tag}_{ts}.avi")
            self.record_size = None
            self.out = None
            self.is_recording = True
            self.btn_record.config(text="■ Stop Rec", bg="#b71c1c")
            self._set_status(f"{self.title}: Recording...", "#ef5350")
        else:
            self._stop_recording()
            self._set_status(f"{self.title}: Saved {os.path.basename(self.record_path or '')}", "#66bb6a")

    def _write_recording_frame(self, frame, fps: float):
        if not self.is_recording:
            return
        h, w = frame.shape[:2]
        with self.record_lock:
            if self.out is None or self.record_size != (w, h):
                if self.out is not None:
                    self.out.release()
                fourcc = cv2.VideoWriter_fourcc(*"MJPG")
                self.out = cv2.VideoWriter(self.record_path, fourcc, max(10.0, min(30.0, fps)), (w, h))
                self.record_size = (w, h)
            if self.out is not None and self.out.isOpened():
                self.out.write(frame)

    def _stop_recording(self):
        self.is_recording = False
        with self.record_lock:
            if self.out is not None:
                try:
                    self.out.release()
                except Exception:
                    pass
                self.out = None
        self.btn_record.config(text="● Rec", bg="#ef6c00")

    # ---------------- Windows File Picker Replay ----------------
    def open_recording_file_dialog(self):
        os.makedirs(self.save_dir, exist_ok=True)
        path = filedialog.askopenfilename(
            parent=self.parent.winfo_toplevel(),
            title=f"Select Recording for {self.title}",
            initialdir=self.save_dir,
            filetypes=[
                ("Video Files", "*.mp4 *.avi *.mkv"),
                ("AVI Files", "*.avi"),
                ("MP4 Files", "*.mp4"),
                ("All Files", "*.*"),
            ],
        )
        if path:
            self.load_replay_file(path, auto_play=False)

    def load_replay_file(self, path: str, auto_play: bool = False):
        self.stop_stream(keep_buffer=True)
        self._close_replay()
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            messagebox.showerror("Replay Error", "Could not open recording.")
            return
        self.replay_cap = cap
        self.replay_path = path
        self.is_replay = True
        self.total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        self.base_fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
        if self.base_fps <= 1.0:
            self.base_fps = 25.0
        self.current_frame_pos = 0
        self.timeline_scale.config(from_=0, to=max(1, self.total_frames - 1))
        self.seek_to_frame(0, show_frame=True)
        self.set_replay_paused(not auto_play)
        self._set_status(f"{self.title}: Loaded {os.path.basename(path)} (Paused)", "#4fc3f7")

    def _close_replay(self):
        self._cancel_replay_timer()
        self.is_replay = False
        self.replay_paused = True
        if self.replay_cap is not None:
            try:
                self.replay_cap.release()
            except Exception:
                pass
            self.replay_cap = None

    def toggle_play_pause(self):
        if not self.is_replay or not self.replay_cap:
            return
        self.set_replay_paused(not self.replay_paused)

    def set_replay_paused(self, paused: bool):
        self.replay_paused = paused
        self.btn_play_pause.config(
            text="▶ Play" if paused else "⏸ Pause",
            bg="#2e7d32" if paused else "#455a64",
        )
        self._cancel_replay_timer()
        if not paused:
            self._reset_replay_clock()
            self.schedule_next_replay_frame()
        self._update_replay_time_label()

    def set_speed(self, selected: str, announce: bool = False):
        self.speed_var.set(selected)
        try:
            self.speed_multiplier = float(selected.replace("x", ""))
        except Exception:
            self.speed_multiplier = 1.0
        self._reset_replay_clock()
        if announce:
            self._set_status(f"{self.title}: Speed {selected}", "#4fc3f7")

    def _reset_replay_clock(self):
        self.replay_anchor_perf = time.perf_counter()
        self.replay_anchor_frame = self.current_frame_pos

    def _cancel_replay_timer(self):
        if self.replay_timer_id:
            try:
                self.frame.after_cancel(self.replay_timer_id)
            except Exception:
                pass
            self.replay_timer_id = None

    def schedule_next_replay_frame(self):
        if not self.is_replay or self.replay_paused or self.is_seeking:
            return
        delay_ms = max(20, int(1000.0 / max(1.0, self.base_fps * self.speed_multiplier)))
        self.replay_timer_id = self.frame.after(delay_ms, self._replay_step)

    def _replay_step(self):
        self.replay_timer_id = None
        if not self.is_replay or self.replay_paused or self.is_seeking:
            return
        elapsed = time.perf_counter() - (self.replay_anchor_perf or time.perf_counter())
        target = int(self.replay_anchor_frame + elapsed * self.base_fps * self.speed_multiplier)
        if self.total_frames > 0 and target >= self.total_frames:
            self.set_replay_paused(True)
            return
        self.seek_to_frame(target, show_frame=True)
        self.schedule_next_replay_frame()

    def seek_to_frame(self, target_frame: int, show_frame: bool = True):
        if not self.replay_cap or self.total_frames <= 0:
            return
        clamped = max(0, min(int(target_frame), self.total_frames - 1))
        pos = int(self.replay_cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
        if abs(pos - clamped) > 1:
            self.replay_cap.set(cv2.CAP_PROP_POS_FRAMES, clamped)
        elif pos < clamped:
            for _ in range(clamped - pos):
                if not self.replay_cap.grab():
                    break
        ret, frame = self.replay_cap.read()
        if ret and frame is not None:
            self.current_frame_pos = clamped
            if show_frame:
                self.display_bgr_frame(frame)
        if not self.is_seeking:
            self.timeline_scale.set(self.current_frame_pos)
        self._update_replay_time_label()

    def step_replay_frame(self, delta: int):
        if not self.is_replay:
            return
        self.set_replay_paused(True)
        self.seek_to_frame(self.current_frame_pos + delta, show_frame=True)

    def _format_seconds(self, total_secs: float) -> str:
        secs = max(0, int(total_secs))
        return f"{secs // 60:02d}:{secs % 60:02d}"

    def _update_replay_time_label(self):
        cur = self.current_frame_pos / max(1.0, self.base_fps)
        tot = self.total_frames / max(1.0, self.base_fps)
        tag = "PAUSED" if self.replay_paused else self.speed_var.get()
        self.time_label.config(
            text=f"{self._format_seconds(cur)}/{self._format_seconds(tot)} [{tag}]",
            fg="#4fc3f7",
        )

    # ---------------- Unified Scrubbing (Visible While Dragging) ----------------
    def begin_seek(self):
        self.seek_epoch += 1
        self.is_seeking = True
        self._cancel_replay_timer()

    def _instant_ram_preview(self, total: int, idx: int):
        with self.state_lock:
            hist = list(self.live_history)
        if not hist:
            return None
        ratio = idx / max(1, total - 1)
        h_idx = max(0, min(len(hist) - 1, int(ratio * (len(hist) - 1))))
        return hist[h_idx]

    def scrub_live_preview(self, idx: int, force: bool = False):
        if not self.is_running or self.is_replay:
            return
        total = self.get_session_frame_count()
        if total <= 0:
            return
        clamped = max(0, min(idx, total - 1))
        self.scrubbing_live = True
        self.scrub_live_index = clamped

        ram_item = self._instant_ram_preview(total, clamped)
        if ram_item is not None:
            ts, frame = ram_item
            self.display_bgr_frame(frame)
            start_wall = self.session_buffer.start_wall or ts
            self.time_label.config(
                text=f"@{self._format_seconds(ts - start_wall)} SCRUB",
                fg="#ffd54f",
            )

        now = time.perf_counter()
        if not force and (now - self.last_scrub_render_perf) < 0.14:
            if self.pending_scrub_timer is None:
                self.pending_scrub_timer = self.frame.after(140, self._flush_live_scrub)
            return
        if self._scrub_inflight:
            return

        self.last_scrub_render_perf = now
        self._scrub_inflight = True
        epoch = self.seek_epoch

        def _worker():
            frame, ts = self.session_buffer.read_frame_at_index(clamped)

            def _apply():
                self._scrub_inflight = False
                if epoch != self.seek_epoch and not force:
                    return
                if frame is not None and (self.is_seeking or self.scrubbing_live):
                    self.display_bgr_frame(frame)
                    start_wall = self.session_buffer.start_wall or ts
                    self.time_label.config(
                        text=f"@{self._format_seconds(ts - start_wall)} SESSION-BUF",
                        fg="#ffd54f",
                    )

            try:
                self.frame.after(0, _apply)
            except Exception:
                self._scrub_inflight = False

        threading.Thread(target=_worker, daemon=True).start()

    def _flush_live_scrub(self):
        self.pending_scrub_timer = None
        if self.is_seeking or self.scrubbing_live:
            self.scrub_live_preview(int(self.timeline_scale.get()), force=True)

    def commit_live_seek(self, idx: int):
        if self.pending_scrub_timer:
            try:
                self.frame.after_cancel(self.pending_scrub_timer)
            except Exception:
                pass
            self.pending_scrub_timer = None
        self.seek_epoch += 1
        self.is_seeking = False
        self.scrub_live_preview(idx, force=True)

    def scrub_replay_preview(self, target: int):
        if not self.is_replay or not self.replay_cap or self.total_frames <= 0:
            return
        clamped = max(0, min(target, self.total_frames - 1))
        self.seek_to_frame(clamped, show_frame=True)

    def commit_replay_seek(self, target: int):
        self.seek_epoch += 1
        self.is_seeking = False
        self.seek_to_frame(target, show_frame=True)
        self._reset_replay_clock()
        if not self.replay_paused:
            self.schedule_next_replay_frame()

    def resume_live_from_scrub(self):
        self.seek_epoch += 1
        self.is_seeking = False
        self.scrubbing_live = False
        if not self.is_running:
            self.start_live(trigger_pair=False)
        else:
            self._set_status(f"{self.title}: Returned to LIVE", "#66bb6a")

    def _on_timeline_press(self, _event):
        self.begin_seek()

    def _on_timeline_drag(self, _event):
        target = int(self.timeline_scale.get())
        if self.is_replay:
            self.scrub_replay_preview(target)
        elif self.is_running:
            self.scrub_live_preview(target, force=False)

    def _on_timeline_release(self, _event):
        target = int(self.timeline_scale.get())
        if self.is_replay:
            self.commit_replay_seek(target)
        elif self.is_running:
            self.commit_live_seek(target)

    # ---------------- Steady UI Loop ----------------
    def _schedule_ui_loop(self):
        self.ui_timer_id = self.frame.after(45, self._ui_tick)

    def _ui_tick(self):
        if self.is_running and not self.is_replay:
            total = self.get_session_frame_count()
            if total > 0 and not self.is_seeking:
                self.timeline_scale.config(from_=0, to=max(1, total - 1))
                if not self.scrubbing_live:
                    with self.state_lock:
                        frame = self.latest_frame
                    if frame is not None:
                        self.display_bgr_frame(frame)
                    if int(self.timeline_scale.get()) != total - 1:
                        self.timeline_scale.set(total - 1)
                    secs = total / 20.0
                    self.time_label.config(text=f"LIVE [{self._format_seconds(secs)}]", fg="#66bb6a")
        self._schedule_ui_loop()

    def shutdown(self):
        if self.ui_timer_id:
            try:
                self.frame.after_cancel(self.ui_timer_id)
            except Exception:
                pass
        self._close_replay()
        self.stop_stream(keep_buffer=False)


class DualIPWebcamApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(f"{APP_TITLE} v{APP_VERSION}")
        self.root.configure(bg="#121212")
        self.root.geometry("1340x820")

        save_dir = get_default_save_dir()
        self.save_dir = save_dir
        self.auto_pair_cam2 = True
        self._pairing_guard = False
        self.dual_bar_visible = False
        self.both_seeking = False
        self._both_sync_timer = None

        # Top header
        header = tk.Frame(root, bg="#181818", padx=12, pady=8)
        header.pack(fill=tk.X)

        logo = load_logo_photo((36, 36))
        if logo:
            lbl = tk.Label(header, image=logo, bg="#181818")
            lbl.image = logo
            lbl.pack(side=tk.LEFT, padx=(0, 8))

        tk.Label(
            header,
            text=f"{APP_TITLE}  v{APP_VERSION}",
            fg="#ffffff",
            bg="#181818",
            font=("Segoe UI", 13, "bold"),
        ).pack(side=tk.LEFT)

        controls = tk.Frame(header, bg="#181818")
        controls.pack(side=tk.RIGHT)

        self.btn_rec_both_toggle = tk.Button(
            controls,
            text="● Rec Both",
            command=self.toggle_record_both,
            bg="#ef6c00",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        )
        self.btn_rec_both_toggle.pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            controls,
            text="📂 Open Both Rec",
            command=self.open_both_recordings_dialog,
            bg="#1565c0",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 12))

        self.status_lbl = tk.Label(
            controls, text="Ready", fg="#90caf9", bg="#181818", font=("Consolas", 10, "bold")
        )
        self.status_lbl.pack(side=tk.LEFT)

        # Main camera grid
        grid = tk.Frame(root, bg="#121212", padx=8, pady=8)
        grid.pack(fill=tk.BOTH, expand=True)
        grid.columnconfigure(0, weight=1, uniform="cams")
        grid.columnconfigure(1, weight=1, uniform="cams")
        grid.rowconfigure(0, weight=1)

        self.cam1 = CameraSlot(
            grid,
            "Cam 1",
            DEFAULT_CAM_1_IP,
            save_dir,
            self.set_status,
            on_live_started=self._handle_slot_live_started,
        )
        self.cam1.frame.grid(row=0, column=0, sticky="nsew", padx=(0, 4))

        self.cam2 = CameraSlot(
            grid,
            "Cam 2",
            DEFAULT_CAM_2_IP,
            save_dir,
            self.set_status,
            on_live_started=self._handle_slot_live_started,
        )
        self.cam2.frame.grid(row=0, column=1, sticky="nsew", padx=(4, 0))

        # Collapsible Dual-Camera Control Bar (at the BOTTOM, opened by one button)
        self.dual_bar = tk.Frame(root, bg="#202020", padx=12, pady=8)

        both_timeline_row = tk.Frame(self.dual_bar, bg="#202020")
        both_timeline_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            both_timeline_row,
            text="BOTH TIMELINE:",
            fg="#4fc3f7",
            bg="#202020",
            font=("Consolas", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.both_scale = tk.Scale(
            both_timeline_row,
            from_=0,
            to=1000,
            orient=tk.HORIZONTAL,
            showvalue=0,
            bg="#202020",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
        )
        self.both_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.both_scale.bind("<ButtonPress-1>", self._on_both_press)
        self.both_scale.bind("<B1-Motion>", self._on_both_drag)
        self.both_scale.bind("<ButtonRelease-1>", self._on_both_release)

        self.both_time_lbl = tk.Label(
            both_timeline_row,
            text="SYNC READY",
            fg="#ffd54f",
            bg="#202020",
            font=("Consolas", 9, "bold"),
            width=22,
            anchor="e",
        )
        self.both_time_lbl.pack(side=tk.RIGHT)

        both_btn_row = tk.Frame(self.dual_bar, bg="#202020")
        both_btn_row.pack(fill=tk.X)

        tk.Button(
            both_btn_row,
            text="▶/⏸ Play Both",
            command=self.toggle_play_both,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            both_btn_row,
            text="◀ -1f Both",
            command=lambda: self.step_both(-1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            both_btn_row,
            text="+1f Both ▶",
            command=lambda: self.step_both(1),
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            both_btn_row,
            text="🔴 Go Live Both",
            command=self.go_live_both,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.LEFT, padx=(6, 8))

        tk.Label(
            both_btn_row, text="Speed:", fg="#e0e0e0", bg="#202020", font=("Segoe UI", 9, "bold")
        ).pack(side=tk.LEFT, padx=(0, 2))
        self.both_speed_var = tk.StringVar(value="1.0x")
        speed_menu = tk.OptionMenu(
            both_btn_row, self.both_speed_var, *SPEED_OPTIONS, command=self.set_speed_both
        )
        speed_menu.config(
            bg="#2c2c2c",
            fg="#ffffff",
            activebackground="#3e3e3e",
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            padx=4,
            pady=1,
        )
        speed_menu["menu"].config(bg="#2c2c2c", fg="#ffffff")
        speed_menu.pack(side=tk.LEFT, padx=(0, 8))

        tk.Label(
            both_btn_row, text="Zoom:", fg="#e0e0e0", bg="#202020", font=("Segoe UI", 9, "bold")
        ).pack(side=tk.LEFT, padx=(0, 2))
        self.both_zoom = tk.Scale(
            both_btn_row,
            from_=1,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=0,
            length=120,
            bg="#202020",
            fg="#ffffff",
            troughcolor="#333333",
            activebackground="#4fc3f7",
            highlightthickness=0,
            bd=0,
            command=self.set_zoom_both,
        )
        self.both_zoom.set(1)
        self.both_zoom.pack(side=tk.LEFT, padx=2)

        tk.Button(
            both_btn_row,
            text="Reset Zoom Both",
            command=self.reset_zoom_both,
            bg="#455a64",
            fg="white",
            font=("Segoe UI", 8, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(2, 8))

        tk.Button(
            both_btn_row,
            text="⛶ Fullscreen Both",
            command=self.open_dual_fullscreen,
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT)

        # Bottom dock bar with the single Both Controls toggle button
        bottom_dock = tk.Frame(root, bg="#181818", padx=12, pady=6)
        bottom_dock.pack(side=tk.BOTTOM, fill=tk.X)

        self.btn_both_menu = tk.Button(
            bottom_dock,
            text="🎛 Both Controls",
            command=self.toggle_dual_bar,
            bg="#263238",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=14,
            pady=4,
        )
        self.btn_both_menu.pack(side=tk.LEFT)

        tk.Label(
            bottom_dock,
            text=f"Save Dir: {save_dir}",
            fg="#9e9e9e",
            bg="#181818",
            font=("Segoe UI", 8),
        ).pack(side=tk.RIGHT)

        self.dual_fs = None
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._schedule_both_sync()

    def _handle_slot_live_started(self, slot):
        if not self.auto_pair_cam2 or self._pairing_guard:
            return
        if slot is self.cam1 and not self.cam2.is_running:
            self._pairing_guard = True
            try:
                self.root.after(150, self._auto_start_cam2)
            finally:
                self._pairing_guard = False

    def _auto_start_cam2(self):
        if not self.cam2.is_running:
            self.cam2.start_live(trigger_pair=False)

    def toggle_dual_bar(self):
        if self.dual_bar_visible:
            self.dual_bar.pack_forget()
            self.dual_bar_visible = False
            self.btn_both_menu.config(bg="#263238")
        else:
            self.dual_bar.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(0, 4))
            self.dual_bar_visible = True
            self.btn_both_menu.config(bg="#0277bd")

    # ---------------- Combined Timeline Sync ----------------
    def _on_both_press(self, _event):
        self.both_seeking = True
        for s in (self.cam1, self.cam2):
            s.begin_seek()

    def _apply_both_scrub(self, permille: int, commit: bool = False):
        ratio = max(0.0, min(1.0, permille / 1000.0))
        for s in (self.cam1, self.cam2):
            if s.is_replay and s.replay_cap and s.total_frames > 0:
                target = int(ratio * (s.total_frames - 1))
                if commit:
                    s.commit_replay_seek(target)
                else:
                    s.scrub_replay_preview(target)
            elif s.is_running:
                total = s.get_session_frame_count()
                if total > 0:
                    target = int(ratio * (total - 1))
                    if commit:
                        s.commit_live_seek(target)
                    else:
                        s.scrub_live_preview(target, force=False)
        self.both_time_lbl.config(text=f"BOTH SCRUB {int(ratio * 100):02d}%")

    def _on_both_drag(self, _event):
        self._apply_both_scrub(int(self.both_scale.get()), commit=False)

    def _on_both_release(self, _event):
        val = int(self.both_scale.get())
        self.both_seeking = False
        self._apply_both_scrub(val, commit=True)

    def _schedule_both_sync(self):
        self._both_sync_timer = self.root.after(120, self._sync_both_timeline)

    def _sync_both_timeline(self):
        if self.dual_bar_visible and not self.both_seeking:
            ratios = []
            for s in (self.cam1, self.cam2):
                if s.is_replay and s.total_frames > 1:
                    ratios.append(s.current_frame_pos / (s.total_frames - 1))
                elif s.is_running:
                    total = s.get_session_frame_count()
                    if total > 1:
                        pos = s.scrub_live_index if s.scrubbing_live else total - 1
                        ratios.append(pos / (total - 1))
            if ratios:
                avg_ratio = sum(ratios) / len(ratios)
                avg_permille = int(avg_ratio * 1000)
                if int(self.both_scale.get()) != avg_permille:
                    self.both_scale.set(avg_permille)
                self.both_time_lbl.config(text=f"SYNC {int(avg_ratio * 100):02d}%")
        self._schedule_both_sync()

    def set_status(self, msg: str, color: str = "#90caf9"):
        self.status_lbl.config(text=msg, fg=color)

    def toggle_record_both(self):
        any_rec = self.cam1.is_recording or self.cam2.is_recording
        if any_rec:
            stopped = []
            for slot in (self.cam1, self.cam2):
                if slot.is_recording:
                    slot.toggle_record()
                    stopped.append(slot.title)
            self.btn_rec_both_toggle.config(text="● Rec Both", bg="#ef6c00")
            self.set_status(f"Stopped recording: {', '.join(stopped)}", "#66bb6a")
            return

        started = []
        not_live = []
        for slot in (self.cam1, self.cam2):
            if not slot.is_running:
                not_live.append(slot.title)
                continue
            slot.toggle_record()
            started.append(slot.title)

        if not started:
            messagebox.showinfo("Not Live", "Start Live on Cam 1 or Cam 2 before recording both.")
            return
        self.btn_rec_both_toggle.config(text="■ Stop Both", bg="#b71c1c")
        if not_live:
            self.set_status(f"Recording {', '.join(started)} (not live: {', '.join(not_live)})", "#ffb74d")
        else:
            self.set_status("Recording BOTH Cam 1 & Cam 2", "#ef5350")

    def open_both_recordings_dialog(self):
        path1 = filedialog.askopenfilename(
            parent=self.root,
            title="Select Recording for Cam 1 (Cancel to skip)",
            initialdir=self.save_dir,
            filetypes=[("Video Files", "*.mp4 *.avi *.mkv"), ("All Files", "*.*")],
        )
        if path1:
            self.cam1.load_replay_file(path1, auto_play=False)

        path2 = filedialog.askopenfilename(
            parent=self.root,
            title="Select Recording for Cam 2 (Cancel to skip)",
            initialdir=self.save_dir,
            filetypes=[("Video Files", "*.mp4 *.avi *.mkv"), ("All Files", "*.*")],
        )
        if path2:
            self.cam2.load_replay_file(path2, auto_play=False)

    def toggle_play_both(self):
        replay_slots = [s for s in (self.cam1, self.cam2) if s.is_replay and s.replay_cap]
        if not replay_slots:
            return
        any_paused = any(s.replay_paused for s in replay_slots)
        for s in replay_slots:
            s.set_replay_paused(not any_paused)

    def step_both(self, delta: int):
        for s in (self.cam1, self.cam2):
            if s.is_replay:
                s.step_replay_frame(delta)

    def go_live_both(self):
        for s in (self.cam1, self.cam2):
            s.resume_live_from_scrub()

    def set_speed_both(self, selected: str):
        for s in (self.cam1, self.cam2):
            s.set_speed(selected, announce=False)
        self.set_status(f"Both cams speed: {selected}", "#4fc3f7")

    def set_zoom_both(self, val):
        pct = int(float(val))
        for s in (self.cam1, self.cam2):
            s.set_zoom_percent(pct)
            s._redraw_current_frame()

    def reset_zoom_both(self):
        self.both_zoom.set(1)
        for s in (self.cam1, self.cam2):
            s.reset_zoom()

    def open_dual_fullscreen(self):
        if self.dual_fs is not None and not self.dual_fs.closed:
            self.dual_fs.top.lift()
            return
        self.dual_fs = DualFullscreenViewer(self.root, self)

    def on_close(self):
        if self._both_sync_timer:
            try:
                self.root.after_cancel(self._both_sync_timer)
            except Exception:
                pass
        if self.dual_fs is not None:
            self.dual_fs.close()
        self.cam1.shutdown()
        self.cam2.shutdown()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = DualIPWebcamApp(root)
    root.mainloop()
