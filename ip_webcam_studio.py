import collections
import datetime
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import cv2
from PIL import Image, ImageTk

APP_TITLE = "Dual IP Webcam Studio"
APP_VERSION = "1.0.0"
LOGO_FILENAME = "cl_logo.png"
DEFAULT_CAM_IP = "192.168.1.106:8080"
SPEED_OPTIONS = ["0.05x", "0.1x", "0.25x", "0.5x", "1.0x", "1.5x", "2.0x"]


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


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
    """Maps 1%..100% slider to 1.0x..4.0x zoom (1% = normal fit, 100% = 4x zoom)."""
    clamped = max(1.0, min(100.0, float(pct)))
    return 1.0 + ((clamped - 1.0) / 99.0) * 3.0


class FullscreenViewer:
    """Separate maximized fullscreen window for Cam 1 or Cam 2 with zoom, pan & replay controls."""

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
            width=24,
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
        )
        self.btn_fs_play.pack(side=tk.LEFT, padx=2)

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

        tk.Label(
            btn_row,
            text="Speed:",
            fg="#e0e0e0",
            bg="#181818",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(8, 4))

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

        tk.Label(
            btn_row,
            text="Zoom:",
            fg="#e0e0e0",
            bg="#181818",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(4, 2))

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

        self.btn_fs_live = tk.Button(
            btn_row,
            text="🔴 Go Live",
            command=self.slot.resume_live_from_scrub,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        )
        self.btn_fs_live.pack(side=tk.LEFT, padx=2)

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
        if self.slot.is_replay and self.slot.vid:
            self.slot.toggle_play_pause()
            self._sync_controls()

    def _change_speed(self, selected):
        self.slot.set_speed(selected, announce=True)
        self._sync_controls()

    def _on_fs_press(self, _event):
        self.fs_seeking = True
        self.slot.is_seeking = True
        self.slot._cancel_replay_timer()

    def _on_fs_drag(self, _event):
        if not self.slot.is_running:
            return
        if self.slot.is_replay and self.slot.vid and self.slot.total_frames > 0:
            target = max(0, min(int(self.fs_scale.get()), self.slot.total_frames - 1))
            self.slot.current_frame_pos = target
            self.slot.timeline_scale.set(target)
            self.slot._update_replay_time_label()
            self.fs_time_label.config(text=self.slot.time_label.cget("text"))
        elif not self.slot.is_replay:
            self.slot.timeline_scale.set(int(self.fs_scale.get()))
            self.slot._render_live_scrub_frame(force=False)
            self.fs_time_label.config(text=self.slot.time_label.cget("text"))

    def _on_fs_release(self, _event):
        if not self.slot.is_running:
            self.fs_seeking = False
            self.slot.is_seeking = False
            return

        if self.slot.is_replay and self.slot.vid and self.slot.total_frames > 0:
            target = max(0, min(int(self.fs_scale.get()), self.slot.total_frames - 1))
            self.slot.is_seeking = False
            self.slot.seek_to_frame(target, show_frame=True)
            self.slot._reset_replay_clock()
            if not self.slot.replay_paused:
                self.slot.schedule_next_replay_frame()
        elif not self.slot.is_replay:
            self.slot.timeline_scale.set(int(self.fs_scale.get()))
            self.slot.is_seeking = False
            self.slot._render_live_scrub_frame(force=True)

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
            if not self.fs_seeking and self.slot.total_frames > 0:
                self.fs_scale.config(from_=0, to=max(1, self.slot.total_frames - 1))
                self.fs_scale.set(self.slot.current_frame_pos)
        elif self.slot.is_running:
            self.btn_fs_play.config(text="LIVE", bg="#2e7d32")
            with self.slot.state_lock:
                hist_len = len(self.slot.live_history)
            if not self.fs_seeking and hist_len > 0:
                self.fs_scale.config(from_=0, to=max(1, hist_len - 1))
                self.fs_scale.set(int(self.slot.timeline_scale.get()))
        else:
            self.btn_fs_play.config(text="▶ Play", bg="#2e7d32")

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
            pil_img = Image.fromarray(rgb)
            tk_img = ImageTk.PhotoImage(image=pil_img)
            self.canvas.itemconfig(self.canvas_img_id, image=tk_img)
            self.canvas.imgtk = tk_img

        self.timer_id = self.top.after(33, self._refresh)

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


class CameraSlot:
    def __init__(
        self,
        parent,
        title,
        default_ip,
        save_dir,
        status_callback,
        buffer_seconds=3600,
        max_buffer_frames=1800,
    ):
        self.parent = parent
        self.title = title
        self.save_dir = save_dir
        self.status_callback = status_callback
        self.buffer_seconds = buffer_seconds
        self.max_buffer_frames = max_buffer_frames

        self.vid = None
        self.is_running = False
        self.is_recording = False
        self.is_replay = False
        self.is_busy = False
        self.out = None
        self.record_size = None
        self.record_lock = threading.Lock()
        self.record_path = None
        self.record_fps = 20.0

        self.state_lock = threading.Lock()
        self.latest_frame = None
        self.displayed_frame = None
        self.live_history = collections.deque(maxlen=max_buffer_frames)
        self.live_start_wall = None
        self.capture_thread = None
        self.stop_event = threading.Event()
        self.active_source = None

        self.scrubbing_live = False
        self.last_scrub_render_perf = 0.0
        self.pending_scrub_timer = None

        # Replay state
        self.replay_paused = True
        self.speed_multiplier = 1.0
        self.base_fps = 25.0
        self.total_frames = 0
        self.current_frame_pos = 0
        self.is_seeking = False
        self.replay_anchor_perf = None
        self.replay_anchor_frame = 0
        self.replay_timer_id = None
        self.ui_timer_id = None
        self.fullscreen_win = None

        # Zoom (1% = 1.0x fit, 100% = 4.0x) & normalized pan center (0.5, 0.5)
        self.zoom_percent = 1
        self.pan_cx = 0.5
        self.pan_cy = 0.5
        self._pan_drag_last = None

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

        self.btn_connect = tk.Button(
            ip_row,
            text="▶ Live",
            command=self.start_live,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        )
        self.btn_connect.pack(side=tk.LEFT, padx=2)

        self.btn_stop = tk.Button(
            ip_row,
            text="■ Stop",
            command=self.stop_stream,
            bg="#c62828",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=3,
        )
        self.btn_stop.pack(side=tk.LEFT, padx=2)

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
            width=24,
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

        self.btn_replay = tk.Button(
            btn_row_1,
            text="⏪ Replay",
            command=self.open_replay,
            bg="#1565c0",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        )
        self.btn_replay.pack(side=tk.LEFT, padx=2)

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

        self.btn_fullscreen = tk.Button(
            btn_row_1,
            text="⛶ Fullscreen",
            command=self.open_fullscreen,
            bg="#37474f",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
        )
        self.btn_fullscreen.pack(side=tk.RIGHT)

        btn_row_2 = tk.Frame(self.frame, bg="#1b1b1b")
        btn_row_2.pack(fill=tk.X)

        self.btn_back_live = tk.Button(
            btn_row_2,
            text="🔴 Go Live",
            command=self.resume_live_from_scrub,
            bg="#2e7d32",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=3,
        )
        self.btn_back_live.pack(side=tk.LEFT, padx=(0, 6))

        tk.Label(btn_row_2, text="Speed:", fg="#e0e0e0", bg="#1b1b1b", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT, padx=(0, 2)
        )
        self.speed_var = tk.StringVar(value="1.0x")
        self.speed_menu = tk.OptionMenu(
            btn_row_2, self.speed_var, *SPEED_OPTIONS, command=self._on_speed_menu_selected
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

    def _on_zoom_slider(self, val):
        pct = int(float(val))
        self.set_zoom_percent(pct)
        self.zoom_lbl.config(text=f"{pct}%")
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
        self.zoom_percent = 1
        self.pan_cx = 0.5
        self.pan_cy = 0.5
        self.zoom_scale.set(1)
        self.zoom_lbl.config(text="1%")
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
                return self.displayed_frame.copy()
            if self.latest_frame is not None:
                return self.latest_frame.copy()
        return None

    def display_bgr_frame(self, frame, store_displayed=True):
        if frame is None:
            return
        if store_displayed:
            with self.state_lock:
                self.displayed_frame = frame.copy()

        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w <= 20 or h <= 20:
            w = self.canvas_w
            h = self.canvas_h

        cropped = self.apply_zoom_crop(frame)
        resized = cv2.resize(cropped, (w, h), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        pil_img = Image.fromarray(rgb)
        tk_img = ImageTk.PhotoImage(image=pil_img)
        self.canvas.itemconfig(self.canvas_img_id, image=tk_img)
        self.canvas.imgtk = tk_img

    def open_fullscreen(self):
        if self.fullscreen_win is not None and not self.fullscreen_win.closed:
            self.fullscreen_win.top.lift()
            self.fullscreen_win.top.focus_force()
            return
        self.fullscreen_win = FullscreenViewer(self.parent.winfo_toplevel(), self)

    def _format_seconds(self, total_secs):
        secs = max(0, int(total_secs))
        return f"{secs // 60:02d}:{secs % 60:02d}"

    def _update_replay_time_label(self):
        cur_sec = self.current_frame_pos / self.base_fps if self.base_fps > 0 else 0
        tot_sec = self.total_frames / self.base_fps if self.base_fps > 0 else 0
        state_tag = "PAUSED" if self.replay_paused else f"{self.speed_var.get()}"
        self.time_label.config(
            text=f"{self._format_seconds(cur_sec)}/{self._format_seconds(tot_sec)} [{state_tag}]",
            fg="#4fc3f7",
        )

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

    def _cancel_ui_timer(self):
        if self.ui_timer_id:
            try:
                self.frame.after_cancel(self.ui_timer_id)
            except Exception:
                pass
            self.ui_timer_id = None

    def _on_timeline_press(self, _event):
        self.is_seeking = True
        self._cancel_replay_timer()

    def _render_live_scrub_frame(self, force=False):
        if not self.is_running or self.is_replay:
            return
        now_perf = time.perf_counter()
        if not force and (now_perf - self.last_scrub_render_perf) < 0.06:
            if self.pending_scrub_timer is None:
                self.pending_scrub_timer = self.frame.after(60, self._flush_pending_scrub)
            return
        self.last_scrub_render_perf = now_perf

        idx = int(self.timeline_scale.get())
        with self.state_lock:
            hist_len = len(self.live_history)
            if hist_len == 0:
                return
            clamped_idx = max(0, min(idx, hist_len - 1))
            ts, frame = self.live_history[clamped_idx]
            frame_copy = frame.copy()
            start_wall = self.live_start_wall or ts
            self.scrubbing_live = True

        elapsed_from_start = max(0.0, ts - start_wall)
        self.display_bgr_frame(frame_copy)
        self.time_label.config(
            text=f"@{self._format_seconds(elapsed_from_start)} LIVE-BUF",
            fg="#ffd54f",
        )

    def _flush_pending_scrub(self):
        self.pending_scrub_timer = None
        if self.is_seeking or self.scrubbing_live:
            self._render_live_scrub_frame(force=True)

    def _on_timeline_drag(self, _event):
        if not self.is_running:
            return
        if self.is_replay and self.vid and self.total_frames > 0:
            target = max(0, min(int(self.timeline_scale.get()), self.total_frames - 1))
            self.current_frame_pos = target
            self._update_replay_time_label()
        elif not self.is_replay:
            self._render_live_scrub_frame(force=False)

    def _on_timeline_release(self, _event):
        if self.pending_scrub_timer:
            try:
                self.frame.after_cancel(self.pending_scrub_timer)
            except Exception:
                pass
            self.pending_scrub_timer = None

        if not self.is_running:
            self.is_seeking = False
            return

        if self.is_replay and self.vid and self.total_frames > 0:
            target = max(0, min(int(self.timeline_scale.get()), self.total_frames - 1))
            self.seek_to_frame(target, show_frame=True)
            self._reset_replay_clock()
            self.is_seeking = False
            if not self.replay_paused:
                self.schedule_next_replay_frame()
        elif not self.is_replay:
            self._render_live_scrub_frame(force=True)
            self.is_seeking = False

    def seek_to_frame(self, target_frame, show_frame=True):
        if not self.vid or self.total_frames <= 0:
            return
        clamped = max(0, min(int(target_frame), self.total_frames - 1))
        self.vid.set(cv2.CAP_PROP_POS_FRAMES, clamped)
        ret, frame = self.vid.read()
        if ret and frame is not None:
            self.current_frame_pos = clamped
            if show_frame:
                self.display_bgr_frame(frame)
        if not self.is_seeking:
            self.timeline_scale.set(self.current_frame_pos)
        self._update_replay_time_label()

    def step_replay_frame(self, delta: int):
        if not self.is_replay or not self.vid or self.total_frames <= 0:
            return
        self.set_replay_paused(True)
        target = max(0, min(self.total_frames - 1, self.current_frame_pos + delta))
        self.seek_to_frame(target, show_frame=True)

    def resume_live_from_scrub(self):
        if not self.is_running or self.is_replay:
            return
        if self.pending_scrub_timer:
            try:
                self.frame.after_cancel(self.pending_scrub_timer)
            except Exception:
                pass
            self.pending_scrub_timer = None
        with self.state_lock:
            self.scrubbing_live = False
        self.status_callback(f"{self.title}: Returned to live stream", "#66bb6a")

    def _on_speed_menu_selected(self, selected):
        self.set_speed(selected, announce=True)

    def set_speed(self, selected, announce=True):
        self.speed_var.set(selected)
        try:
            self.speed_multiplier = max(0.01, float(selected.replace("x", "")))
        except ValueError:
            self.speed_multiplier = 1.0

        if self.is_replay:
            self._cancel_replay_timer()
            self._reset_replay_clock()
            self._update_replay_time_label()
            if not self.replay_paused and not self.is_seeking:
                self.schedule_next_replay_frame()
            if announce:
                self.status_callback(f"{self.title}: Replay speed -> {selected}", "#4fc3f7")

    def set_replay_paused(self, paused):
        if not self.is_replay or not self.vid:
            return
        self.replay_paused = paused
        if self.replay_paused:
            self._cancel_replay_timer()
            self.btn_play_pause.config(text="▶ Play", bg="#2e7d32")
            self._update_replay_time_label()
            self.status_callback(f"{self.title}: Replay paused", "#ffd54f")
        else:
            self.btn_play_pause.config(text="⏸ Pause", bg="#455a64")
            self._reset_replay_clock()
            self._update_replay_time_label()
            self.status_callback(f"{self.title}: Replaying ({self.speed_var.get()})", "#4fc3f7")
            self.schedule_next_replay_frame()

    def toggle_play_pause(self):
        if not self.is_replay or not self.vid:
            return
        self.set_replay_paused(not self.replay_paused)

    def build_candidate_urls(self, raw_input):
        text = raw_input.strip()
        if text.isdigit():
            return [int(text)]
        lower = text.lower()
        if lower.startswith("rtsp://") or lower.startswith("http://") or lower.startswith("https://"):
            base = text.rstrip("/")
            if lower.startswith("http") and not (base.endswith("/video") or base.endswith("/shot.jpg")):
                return [f"{base}/video", base]
            return [base]
        base = f"http://{text}".rstrip("/")
        if base.endswith("/video") or base.endswith("/shot.jpg"):
            return [base]
        return [f"{base}/video", base]

    def _open_capture(self, source):
        if isinstance(source, str) and source.lower().startswith("rtsp://"):
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"
            cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG)
        else:
            cap = cv2.VideoCapture(source)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        return cap

    def start_live(self):
        if self.is_busy:
            return
        raw_ip = self.ip_entry.get().strip()
        if not raw_ip:
            messagebox.showwarning("Missing IP", f"Please enter an IP address for {self.title}.")
            return

        self.stop_stream()
        self.is_busy = True
        self.status_callback(f"{self.title}: Connecting...", "#ffd54f")
        candidates = self.build_candidate_urls(raw_ip)

        def connect_worker():
            connected_cap = None
            used_url = None
            first_frame = None
            for url in candidates:
                cap = self._open_capture(url)
                if cap.isOpened():
                    ret, frame = cap.read()
                    if ret and frame is not None:
                        connected_cap = cap
                        used_url = url
                        first_frame = frame
                        break
                cap.release()
            self.frame.after(0, lambda: self._on_live_connected(connected_cap, used_url, first_frame))

        threading.Thread(target=connect_worker, daemon=True).start()

    def _on_live_connected(self, cap, used_url, first_frame):
        self.is_busy = False
        if cap is None or first_frame is None:
            self.time_label.config(text="FAILED", fg="#ef5350")
            self.status_callback(f"{self.title}: Failed to connect stream", "#ef5350")
            return

        self.vid = cap
        self.active_source = used_url
        self.is_running = True
        self.is_replay = False
        self.stop_event.clear()

        now = time.time()
        with self.state_lock:
            self.live_history.clear()
            self.live_history.append((now, first_frame.copy()))
            self.live_start_wall = now
            self.latest_frame = first_frame.copy()
            self.scrubbing_live = False

        self.display_bgr_frame(first_frame)
        self.time_label.config(text="LIVE", fg="#66bb6a")
        self.status_callback(f"{self.title}: Live ({used_url})", "#66bb6a")

        self.capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
        self.capture_thread.start()
        self._schedule_live_ui()

    def _capture_loop(self):
        fail_count = 0
        while not self.stop_event.is_set() and self.is_running and not self.is_replay:
            cap = self.vid
            if cap is None:
                break
            ret, frame = cap.read()
            if not ret or frame is None:
                fail_count += 1
                if fail_count >= 15:
                    self._set_status(f"{self.title}: Reconnecting...", "#ffd54f")
                    try:
                        cap.release()
                    except Exception:
                        pass
                    time.sleep(0.5)
                    new_cap = self._open_capture(self.active_source)
                    if new_cap.isOpened():
                        self.vid = new_cap
                        fail_count = 0
                    else:
                        new_cap.release()
                else:
                    time.sleep(0.05)
                continue

            fail_count = 0
            now = time.time()
            with self.state_lock:
                self.latest_frame = frame
                self.live_history.append((now, frame.copy()))

            with self.record_lock:
                writer = self.out
                expected_size = self.record_size
                if writer is not None and expected_size is not None:
                    h, w = frame.shape[:2]
                    frame_to_write = frame
                    if (w, h) != expected_size:
                        frame_to_write = cv2.resize(frame, expected_size, interpolation=cv2.INTER_LINEAR)
                    try:
                        writer.write(frame_to_write)
                    except Exception:
                        pass

            time.sleep(0.01)

    def _schedule_live_ui(self):
        self._cancel_ui_timer()
        if not self.is_running or self.is_replay:
            return

        with self.state_lock:
            hist_len = len(self.live_history)
            scrubbing = self.scrubbing_live or self.is_seeking
            latest = self.latest_frame.copy() if self.latest_frame is not None else None

        if hist_len > 0:
            self.timeline_scale.config(from_=0, to=max(1, hist_len - 1))
            if not scrubbing:
                self.timeline_scale.set(hist_len - 1)

        if not scrubbing and latest is not None:
            self.display_bgr_frame(latest)
            self.time_label.config(
                text="REC ● LIVE" if self.is_recording else "LIVE",
                fg="#ff7043" if self.is_recording else "#66bb6a",
            )

        self.ui_timer_id = self.frame.after(40, self._schedule_live_ui)

    def start_recording(self) -> bool:
        if self.is_recording:
            return True
        with self.state_lock:
            sample = self.latest_frame.copy() if self.latest_frame is not None else None
        if sample is None:
            return False

        os.makedirs(self.save_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = self.title.replace(" ", "_")
        self.record_path = os.path.join(self.save_dir, f"{safe_name}_{ts}.avi")
        h, w = sample.shape[:2]
        fourcc = cv2.VideoWriter_fourcc(*"XVID")
        writer = cv2.VideoWriter(self.record_path, fourcc, self.record_fps, (w, h))
        if not writer.isOpened():
            return False

        with self.record_lock:
            self.out = writer
            self.record_size = (w, h)
        self.is_recording = True
        self.btn_record.config(text="■ Stop Rec", bg="#c62828")
        self.status_callback(f"{self.title}: Recording -> {self.record_path}", "#ff7043")
        return True

    def toggle_record(self):
        if self.is_recording:
            self._stop_recording()
            self.status_callback(f"{self.title}: Recording saved -> {self.record_path}", "#66bb6a")
            return

        if not self.start_recording():
            messagebox.showwarning("Record Error", f"Connect {self.title} before recording.")

    def _stop_recording(self):
        self.is_recording = False
        with self.record_lock:
            writer = self.out
            self.out = None
            self.record_size = None
        if writer is not None:
            def _release_writer(w_obj):
                try:
                    w_obj.release()
                except Exception:
                    pass
            threading.Thread(target=_release_writer, args=(writer,), daemon=True).start()
        self.btn_record.config(text="● Rec", bg="#ef6c00")
        if self.is_running and not self.is_replay:
            with self.state_lock:
                self.scrubbing_live = False
            self.time_label.config(text="LIVE", fg="#66bb6a")

    def open_replay(self):
        file_path = filedialog.askopenfilename(
            title=f"Select Recording for {self.title}",
            initialdir=self.save_dir if os.path.isdir(self.save_dir) else os.getcwd(),
            filetypes=[("Video Files", "*.avi *.mp4 *.mkv"), ("All Files", "*.*")],
        )
        if not file_path:
            return
        self.load_replay_file(file_path)

    def load_replay_file(self, file_path: str):
        self.stop_stream()
        cap = cv2.VideoCapture(file_path)
        if not cap.isOpened():
            messagebox.showerror("Replay Error", "Could not open selected recording.")
            return

        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
        if fps <= 1.0 or fps > 120.0:
            fps = 25.0

        self.vid = cap
        self.total_frames = max(1, total)
        self.base_fps = fps
        self.current_frame_pos = 0
        self.is_running = True
        self.is_replay = True
        self.replay_paused = False

        self.timeline_scale.config(from_=0, to=max(1, self.total_frames - 1))
        self.seek_to_frame(0, show_frame=True)
        self.btn_play_pause.config(text="⏸ Pause", bg="#455a64")
        self._reset_replay_clock()
        self.status_callback(f"{self.title}: Replaying {os.path.basename(file_path)}", "#4fc3f7")
        self.schedule_next_replay_frame()

    def schedule_next_replay_frame(self):
        self._cancel_replay_timer()
        if not self.is_replay or not self.vid or self.replay_paused or self.is_seeking:
            return

        if self.replay_anchor_perf is None:
            self._reset_replay_clock()

        elapsed = time.perf_counter() - self.replay_anchor_perf
        target_frame = self.replay_anchor_frame + int(elapsed * self.base_fps * self.speed_multiplier)

        if target_frame >= self.total_frames:
            self.set_replay_paused(True)
            return

        if target_frame != self.current_frame_pos:
            self.seek_to_frame(target_frame, show_frame=True)

        interval_ms = max(15, int(1000.0 / max(1.0, self.base_fps * self.speed_multiplier)))
        self.replay_timer_id = self.frame.after(interval_ms, self.schedule_next_replay_frame)

    def stop_stream(self):
        self._cancel_replay_timer()
        self._cancel_ui_timer()
        if self.pending_scrub_timer:
            try:
                self.frame.after_cancel(self.pending_scrub_timer)
            except Exception:
                pass
            self.pending_scrub_timer = None

        self.stop_event.set()
        self.is_running = False
        self.is_replay = False
        self._stop_recording()

        if self.capture_thread and self.capture_thread.is_alive():
            self.capture_thread.join(timeout=0.6)
        self.capture_thread = None

        if self.vid is not None:
            try:
                self.vid.release()
            except Exception:
                pass
            self.vid = None

        with self.state_lock:
            self.latest_frame = None
            self.displayed_frame = None
            self.scrubbing_live = False

        self.btn_play_pause.config(text="▶ Play", bg="#2e7d32")
        self.time_label.config(text="STOPPED", fg="#bdbdbd")
        self.status_callback(f"{self.title}: Stopped", "#bdbdbd")


class DualIPCamStudio:
    def __init__(self, root: tk.Tk):
        self.root = root
                self.root.title(APP_TITLE)
        ico_path = resource_path("app_icon.ico")
        if os.path.exists(ico_path):
            try:
                self.root.iconbitmap(ico_path)
            except Exception:
                pass

        self.root.configure(bg="#121212")
        try:
            self.root.state("zoomed")
        except Exception:
            pass

        self.save_dir = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "recordings")
        os.makedirs(self.save_dir, exist_ok=True)

        self._build_header()

        cams_wrap = tk.Frame(self.root, bg="#121212")
        cams_wrap.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)

        self.cam1 = CameraSlot(cams_wrap, "Camera 1", DEFAULT_CAM_IP, self.save_dir, self.set_status)
        self.cam2 = CameraSlot(cams_wrap, "Camera 2", DEFAULT_CAM_IP, self.save_dir, self.set_status)
        self.cam1.frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 4))
        self.cam2.frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0))

        bottom_bar = tk.Frame(self.root, bg="#181818", padx=10, pady=6)
        bottom_bar.pack(side=tk.BOTTOM, fill=tk.X)

        tk.Button(
            bottom_bar, text="Connect Both", command=self.connect_both, bg="#2e7d32", fg="white", relief=tk.FLAT, padx=10
        ).pack(side=tk.LEFT, padx=3)
        self.btn_rec_both = tk.Button(
            bottom_bar, text="● Rec Both", command=self.rec_both, bg="#ef6c00", fg="white", relief=tk.FLAT, padx=10
        )
        self.btn_rec_both.pack(side=tk.LEFT, padx=3)
        tk.Button(
            bottom_bar, text="📁 Recordings Folder", command=self.view_recordings, bg="#1565c0", fg="white", relief=tk.FLAT, padx=10
        ).pack(side=tk.LEFT, padx=3)

        self.status_lbl = tk.Label(bottom_bar, text="Ready", fg="#90caf9", bg="#181818", font=("Segoe UI", 9, "bold"))
        self.status_lbl.pack(side=tk.RIGHT, padx=6)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_header(self):
        header = tk.Frame(self.root, bg="#141414", padx=12, pady=6)
        header.pack(side=tk.TOP, fill=tk.X)

        logo = load_logo_photo((160, 44))
        if logo is not None:
            lbl = tk.Label(header, image=logo, bg="#141414")
            lbl.image = logo
            lbl.pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(header, text=APP_TITLE, fg="#ffffff", bg="#141414", font=("Segoe UI", 12, "bold")).pack(side=tk.LEFT)
        tk.Button(
            header,
            text="About",
            command=self.show_about,
            bg="#263238",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

    def show_about(self):
        win = tk.Toplevel(self.root)
        win.title(f"About - {APP_TITLE}")
        win.configure(bg="#181818")
        win.resizable(False, False)
        win.transient(self.root)

        logo = load_logo_photo((320, 180))
        if logo is not None:
            lbl = tk.Label(win, image=logo, bg="#181818")
            lbl.image = logo
            lbl.pack(padx=18, pady=(16, 8))

        tk.Label(win, text=APP_TITLE, fg="#ffffff", bg="#181818", font=("Segoe UI", 13, "bold")).pack()
        tk.Label(win, text=f"Version {APP_VERSION}", fg="#90caf9", bg="#181818", font=("Segoe UI", 10)).pack(pady=(2, 10))
        tk.Button(win, text="Close", command=win.destroy, bg="#37474f", fg="white", relief=tk.FLAT, padx=16, pady=5).pack(pady=(0, 14))

    def set_status(self, text: str, color: str = "#90caf9"):
        self.status_lbl.config(text=text, fg=color)

    def connect_both(self):
        self.cam1.start_live()
        self.cam2.start_live()

    def stop_both(self):
        self.cam1.stop_stream()
        self.cam2.stop_stream()
        self.btn_rec_both.config(text="● Rec Both", bg="#ef6c00")

    def rec_both(self):
        any_rec = self.cam1.is_recording or self.cam2.is_recording
        if any_rec:
            if self.cam1.is_recording:
                self.cam1.toggle_record()
            if self.cam2.is_recording:
                self.cam2.toggle_record()
            self.btn_rec_both.config(text="● Rec Both", bg="#ef6c00")
            return

        started = 0
        for cam in (self.cam1, self.cam2):
            if cam.is_running and not cam.is_replay and cam.start_recording():
                started += 1
        if started == 0:
            messagebox.showwarning("Record Error", "Connect at least one camera before recording.")
            return
        self.btn_rec_both.config(text="■ Stop Rec Both", bg="#c62828")

    def view_recordings(self):
        os.makedirs(self.save_dir, exist_ok=True)
        try:
            os.startfile(self.save_dir)
        except Exception:
            subprocess.Popen(["explorer", self.save_dir])
        self.set_status(f"Opened recordings folder: {self.save_dir}", "#90caf9")

    def on_close(self):
        self.stop_both()
        self.root.destroy()


def main():
    root = tk.Tk()
    DualIPCamStudio(root)
    root.mainloop()


if __name__ == "__main__":
    main()
