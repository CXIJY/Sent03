"""这个文件用于把采集卡和 KPZ101 位移台串成一次同步采集流程。

它会复用 `1.py` 里的采集卡协议能力，以及 `kpz101.py` 里的位移台控制能力，
实现“位移台开始运动时同步采集，达到 75V 时停止采集、保存 CSV、再回到 0V”的闭环。
"""

from __future__ import annotations

import importlib.util
import queue
import socket
import subprocess
import sys
import sysconfig
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk


BASE_DIR = Path(__file__).resolve().parent
TARGET_STAGE_VOLTAGE = 75.0
LOG_POLL_MS = 100
CAPTURE_SOCKET_TIMEOUT_S = 0.01
STAGE_FAST_POLL_INTERVAL_S = 0.01


def load_local_module(module_name: str, file_name: str):
    """这个函数用于按文件路径加载项目里的现有脚本。"""
    module_path = BASE_DIR / file_name
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块：{module_path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def load_stdlib_csv_module():
    """这个函数用于显式加载 Python 标准库里的 csv 模块。"""
    stdlib_dir = Path(sysconfig.get_path("stdlib"))
    csv_module_path = stdlib_dir / "csv.py"
    spec = importlib.util.spec_from_file_location("stdlib_csv_module", csv_module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载标准库 csv 模块：{csv_module_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CSV_MODULE = load_stdlib_csv_module()
CARD_MODULE = load_local_module("sent03_card_module", "1.py")
STAGE_MODULE = load_local_module("kpz101_stage_module", "kpz101.py")

DeviceSettings = CARD_MODULE.DeviceSettings
KPZ101Controller = STAGE_MODULE.KPZ101Controller
KinesisError = STAGE_MODULE.KinesisError


@dataclass
class SyncRunResult:
    """这个结构用于保存一轮同步执行的关键结果。"""

    csv_path: Path
    packet_count: int
    sample_count: int
    sync_delta_ms: float
    local_ip_used: str
    reached_voltage: float
    back_voltage: float


@dataclass
class CardSearchResult:
    """这个结构用于保存一次采集卡搜索的结果。"""

    devices: list[str]
    local_ip: str
    host_port: int


class CardCaptureSession:
    """这个类用于管理单轮采集卡准备、采集、停止和数据缓存。"""

    def __init__(self, settings: DeviceSettings) -> None:
        """这个函数用于记录采集参数并初始化状态。"""
        self.settings = settings
        self.active_channels = settings.active_channels()
        self.packet_count = 0
        self.sample_count = 0
        self.local_ip_used = settings.local_ip
        self.start_command_time = 0.0
        self.stop_command_time = 0.0
        self.captured_data = {name: [] for name, _ in CARD_MODULE.CHANNEL_ORDER}
        self._socket: socket.socket | None = None
        self._recording_enabled = threading.Event()

    def prepare(self) -> None:
        """这个函数用于打开 UDP 链路，并提前完成采集前配置。"""
        last_error: Exception | None = None

        for local_ip in CARD_MODULE.iter_local_bind_ips(
            self.settings.local_ip,
            self.settings.ip,
            self.settings.port,
        ):
            capture_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                capture_socket.settimeout(CAPTURE_SOCKET_TIMEOUT_S)
                CARD_MODULE.bind_receive_socket(capture_socket, self.settings.local_port, local_ip)
                capture_socket.connect((self.settings.ip, self.settings.port))

                try:
                    capture_socket.sendall(CARD_MODULE.build_stop_command())
                    time.sleep(0.01)
                except OSError:
                    pass

                for command in CARD_MODULE.build_command_sequence(self.settings):
                    capture_socket.sendall(command)
                time.sleep(CARD_MODULE.COMMAND_SETTLE_SECONDS)

                self._socket = capture_socket
                self.local_ip_used = local_ip or capture_socket.getsockname()[0]
                return
            except Exception as exc:
                last_error = exc
                capture_socket.close()

        if last_error is None:
            raise RuntimeError("采集卡准备失败，未找到可用的本机网卡。")
        raise RuntimeError(f"采集卡准备失败：{last_error}")

    def _receive_valid_packet(self) -> bytes | None:
        """这个函数用于读取一包有效的设备数据。"""
        if self._socket is None:
            raise RuntimeError("采集卡尚未完成准备。")

        try:
            packet = self._socket.recv(CARD_MODULE.RECV_BUFFER_SIZE)
        except socket.timeout:
            return None

        if not CARD_MODULE.looks_like_device_response(packet):
            return None
        if len(packet) <= CARD_MODULE.HEADER_SIZE:
            return None
        return packet

    def clear_pending_packets(self) -> None:
        """这个函数用于在正式开始前清掉可能残留的旧数据包。"""
        if self._socket is None:
            raise RuntimeError("采集卡尚未完成准备。")

        previous_timeout = self._socket.gettimeout()
        try:
            self._socket.settimeout(0.0)
            while True:
                try:
                    packet = self._socket.recv(CARD_MODULE.RECV_BUFFER_SIZE)
                except BlockingIOError:
                    break
                except socket.timeout:
                    break

                if not packet:
                    break
        finally:
            self._socket.settimeout(previous_timeout)

    def _append_packet(self, packet: bytes) -> None:
        """这个函数用于把一包数据解码并追加到缓存里。"""
        channel_data = CARD_MODULE.decode_packet(packet, self.settings)
        if not channel_data:
            return

        self.packet_count += 1
        for channel_name, values in channel_data.items():
            self.captured_data[channel_name].extend(values)

        if self.active_channels:
            self.sample_count = len(self.captured_data[self.active_channels[0]])

    def enable_recording(self) -> None:
        """这个函数用于允许采集线程开始把数据写入缓存。"""
        self._recording_enabled.set()

    def start_capture(self) -> float:
        """这个函数用于向采集卡发送开始采集命令。"""
        if self._socket is None:
            raise RuntimeError("采集卡尚未完成准备。")

        self._socket.sendall(CARD_MODULE.build_start_command())
        self.start_command_time = time.perf_counter()
        return self.start_command_time

    def stop_capture(self) -> float:
        """这个函数用于向采集卡发送停止采集命令。"""
        if self._socket is None:
            raise RuntimeError("采集卡尚未完成准备。")

        self._socket.sendall(CARD_MODULE.build_stop_command())
        self.stop_command_time = time.perf_counter()
        return self.stop_command_time

    def run_capture(self, stop_event: threading.Event) -> None:
        """这个函数用于持续收包，直到收到停止信号。"""
        if self._socket is None:
            raise RuntimeError("采集卡尚未完成准备。")

        while True:
            if stop_event.is_set():
                break
            packet = self._receive_valid_packet()
            if packet is None:
                continue
            if not self._recording_enabled.is_set():
                continue
            if stop_event.is_set():
                break
            self._append_packet(packet)

    def stop_only(self) -> None:
        """这个函数用于在异常收尾时只发送停止命令。"""
        if self._socket is None:
            return
        try:
            self._socket.sendall(CARD_MODULE.build_stop_command())
        except OSError:
            pass

    def close(self) -> None:
        """这个函数用于关闭采集卡通信口。"""
        if self._socket is None:
            return
        try:
            self._socket.close()
        finally:
            self._socket = None


class SyncCoordinator:
    """这个类用于组织位移台和采集卡的一轮同步执行。"""

    def __init__(self, controller: KPZ101Controller, logger) -> None:
        """这个函数用于记录控制器实例和日志出口。"""
        self.controller = controller
        self.logger = logger

    def _move_stage_to_voltage(self, target_voltage: float) -> tuple[float, float]:
        """这个函数用于尽快下发位移台电压命令，并高频等待到位。"""
        with self.controller._lock:
            if not self.controller.is_connected():
                raise KinesisError("位移台尚未连接。")

            serial_number = self.controller._serial_bytes()
            target_units = self.controller._voltage_to_units(target_voltage)
            self.controller._check_result(
                self.controller._dll.PCC_SetOutputVoltage(serial_number, target_units),
                f"设置输出电压为 {target_voltage:.2f}V",
            )
            command_time = time.perf_counter()
            actual_units = self._wait_for_output_voltage_fast(serial_number, target_units)
            return command_time, self.controller._units_to_voltage(actual_units)

    def _wait_for_output_voltage_fast(self, serial_number: bytes, target_units: int) -> int:
        """这个函数用于比默认逻辑更快地确认位移台是否到位。"""
        deadline = time.monotonic() + STAGE_MODULE.VOLTAGE_TIMEOUT_S
        current_units = 0

        while time.monotonic() < deadline:
            self.controller._check_result(
                self.controller._dll.PCC_RequestOutputVoltage(serial_number),
                "请求输出电压",
            )
            time.sleep(STAGE_FAST_POLL_INTERVAL_S)
            current_units = int(self.controller._dll.PCC_GetOutputVoltage(serial_number))
            if abs(current_units - target_units) <= STAGE_MODULE.VOLTAGE_TOLERANCE_UNITS:
                return current_units

        raise KinesisError(
            f"输出电压未在限定时间内到达目标值，目标电压：{self.controller._units_to_voltage(target_units):.2f} V"
        )

    def _start_stage_and_card_together(self, session: CardCaptureSession) -> tuple[float, float, float]:
        """这个函数用于在同一处紧挨着发出采集卡开始和位移台开始命令。"""
        session.enable_recording()
        capture_command_time = session.start_capture()
        stage_command_time, reached_voltage = self._move_stage_to_voltage(TARGET_STAGE_VOLTAGE)
        return capture_command_time, stage_command_time, reached_voltage

    def _build_csv_path(self, output_dir: Path, file_prefix: str) -> Path:
        """这个函数用于生成本轮采集的保存路径。"""
        safe_prefix = file_prefix.strip() or "sync"
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        return output_dir / f"{safe_prefix}_{timestamp}.csv"

    def _save_csv(self, session: CardCaptureSession, csv_path: Path) -> None:
        """这个函数用于把采集缓存写成 CSV 文件。"""
        if session.sample_count == 0:
            raise RuntimeError("本轮采集没有收到任何数据，未生成 CSV。")

        with open(csv_path, "w", encoding="utf-8", newline="") as csv_file:
            writer = CSV_MODULE.writer(csv_file)
            header = ["sample_index", "time_s"] + [f"{name}_V" for name in session.active_channels]
            writer.writerow(header)

            max_samples = max(len(session.captured_data[name]) for name in session.active_channels)
            sample_rate_hz = session.settings.sample_rate_hz()
            for index in range(max_samples):
                row = [index, f"{index / sample_rate_hz:.9f}"]
                for channel_name in session.active_channels:
                    channel_values = session.captured_data[channel_name]
                    row.append(f"{channel_values[index]:.6f}" if index < len(channel_values) else "")
                writer.writerow(row)

    def run_once(self, settings: DeviceSettings, output_dir: Path, file_prefix: str) -> SyncRunResult:
        """这个函数用于完成一次完整同步采集。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        session = CardCaptureSession(settings)
        stop_event = threading.Event()
        errors: queue.Queue[Exception] = queue.Queue()
        stage_result: dict[str, float] = {}

        def capture_worker() -> None:
            try:
                session.run_capture(stop_event)
            except Exception as exc:
                errors.put(exc)

        capture_thread = threading.Thread(target=capture_worker, daemon=True)

        try:
            self.logger("位移台回到 0V，准备开始新一轮同步。")
            back_voltage = self.controller.reset_to_zero()

            self.logger("采集卡开始预配置，等待同步启动。")
            session.prepare()
            session.clear_pending_packets()
            self.logger(f"采集卡已准备完成，当前本机地址 {session.local_ip_used}。")

            capture_thread.start()
            self.logger("同步启动：位移台上升，采集卡同时开始采集。")
            (
                stage_result["capture_command_time"],
                stage_result["command_time"],
                stage_result["reached_voltage"],
            ) = self._start_stage_and_card_together(session)

            if not errors.empty():
                raise errors.get()

            self.logger("位移台已到 75V，通知采集卡停止采集。")
            session.stop_capture()
            stop_event.set()
            capture_thread.join()
            if not errors.empty():
                raise errors.get()

            csv_path = self._build_csv_path(output_dir, file_prefix)
            self._save_csv(session, csv_path)
            self.logger(f"CSV 已保存到 {csv_path}。")

            self.logger("位移台返回 0V。")
            back_voltage = self.controller.reset_to_zero()
            sync_delta_ms = abs(session.start_command_time - stage_result["command_time"]) * 1000.0

            return SyncRunResult(
                csv_path=csv_path,
                packet_count=session.packet_count,
                sample_count=session.sample_count,
                sync_delta_ms=sync_delta_ms,
                local_ip_used=session.local_ip_used,
                reached_voltage=stage_result["reached_voltage"],
                back_voltage=back_voltage,
            )
        except Exception:
            stop_event.set()
            session.stop_only()
            if capture_thread.is_alive():
                capture_thread.join(timeout=1.0)
            try:
                self.controller.reset_to_zero()
            except Exception:
                pass
            raise
        finally:
            session.close()


class SyncApp(tk.Tk):
    """这个类用于提供同步控制界面。"""

    def __init__(self) -> None:
        """这个函数用于初始化窗口和界面状态。"""
        super().__init__()
        self.title("采集卡 + KPZ101 同步采集")
        self.geometry("860x650")
        self.minsize(860, 650)

        local_ips = CARD_MODULE.get_local_ipv4_addresses()
        default_local_ip = CARD_MODULE.resolve_local_ip_for_target(
            CARD_MODULE.DEFAULT_IP,
            CARD_MODULE.DEFAULT_PORT,
        )
        if not default_local_ip and local_ips:
            default_local_ip = local_ips[0]

        self.controller: KPZ101Controller | None = None
        self.is_busy = False
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.discovered_devices: list[str] = []
        self.card_ready = False
        self.suspend_search_reset = False

        self.device_ip_var = tk.StringVar(value=CARD_MODULE.DEFAULT_IP)
        self.device_port_var = tk.StringVar(value=str(CARD_MODULE.DEFAULT_PORT))
        self.host_ip_var = tk.StringVar(value=default_local_ip)
        self.host_port_var = tk.StringVar(value=str(CARD_MODULE.DEFAULT_HOST_PORT))
        self.sample_rate_var = tk.StringVar(value="1M")
        self.range_var = tk.StringVar(value="±10V")
        self.save_dir_var = tk.StringVar(value=str(BASE_DIR))
        self.file_prefix_var = tk.StringVar(value="sync")
        self.plot_csv_path_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="状态：等待连接")

        self.channel_vars = {
            name: tk.BooleanVar(value=(name == "CH1"))
            for name, _ in CARD_MODULE.CHANNEL_ORDER
        }

        self._build_ui(local_ips)
        self._bind_search_reset_traces()
        self._drain_log_queue()
        self.protocol("WM_DELETE_WINDOW", self._handle_close)

    def _build_ui(self, local_ips: list[str]) -> None:
        """这个函数用于搭建窗口控件。"""
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        form_frame = ttk.Frame(self, padding=16)
        form_frame.grid(row=0, column=0, sticky="ew")
        for index in range(4):
            form_frame.columnconfigure(index, weight=1)

        ttk.Label(form_frame, text="设备 IP").grid(row=0, column=0, sticky="w", pady=4)
        self.device_combo = ttk.Combobox(
            form_frame,
            textvariable=self.device_ip_var,
            values=[CARD_MODULE.DEFAULT_IP],
        )
        self.device_combo.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=4)
        ttk.Label(form_frame, text="设备端口").grid(row=0, column=2, sticky="w", pady=4)
        ttk.Entry(form_frame, textvariable=self.device_port_var).grid(row=0, column=3, sticky="ew", pady=4)

        ttk.Label(form_frame, text="本机 IP").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(form_frame, textvariable=self.host_ip_var, values=local_ips).grid(
            row=1, column=1, sticky="ew", padx=(0, 12), pady=4
        )
        ttk.Label(form_frame, text="本机端口").grid(row=1, column=2, sticky="w", pady=4)
        ttk.Entry(form_frame, textvariable=self.host_port_var).grid(row=1, column=3, sticky="ew", pady=4)

        ttk.Label(form_frame, text="采样率").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(
            form_frame,
            textvariable=self.sample_rate_var,
            values=list(CARD_MODULE.SAMPLE_RATE_OPTIONS.keys()),
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", padx=(0, 12), pady=4)
        ttk.Label(form_frame, text="量程").grid(row=2, column=2, sticky="w", pady=4)
        ttk.Combobox(
            form_frame,
            textvariable=self.range_var,
            values=list(CARD_MODULE.RANGE_OPTIONS.keys()),
            state="readonly",
        ).grid(row=2, column=3, sticky="ew", pady=4)

        channel_frame = ttk.LabelFrame(form_frame, text="采集通道", padding=8)
        channel_frame.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        for index, (name, _) in enumerate(CARD_MODULE.CHANNEL_ORDER):
            ttk.Checkbutton(channel_frame, text=name, variable=self.channel_vars[name]).grid(
                row=0, column=index, padx=10, pady=4
            )

        ttk.Label(form_frame, text="保存目录").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Entry(form_frame, textvariable=self.save_dir_var).grid(row=4, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Button(form_frame, text="选择目录", command=self._choose_save_dir).grid(row=4, column=3, sticky="ew", pady=4)

        ttk.Label(form_frame, text="文件前缀").grid(row=5, column=0, sticky="w", pady=4)
        ttk.Entry(form_frame, textvariable=self.file_prefix_var).grid(row=5, column=1, sticky="ew", padx=(0, 12), pady=4)
        ttk.Label(form_frame, textvariable=self.status_var, foreground="#0B5CAD").grid(
            row=5, column=2, columnspan=2, sticky="w", pady=4
        )

        ttk.Label(form_frame, text="绘图 CSV").grid(row=6, column=0, sticky="w", pady=4)
        ttk.Entry(form_frame, textvariable=self.plot_csv_path_var).grid(
            row=6, column=1, columnspan=2, sticky="ew", pady=4
        )
        ttk.Button(form_frame, text="选择 CSV", command=self._choose_plot_csv).grid(
            row=6, column=3, sticky="ew", pady=4
        )

        button_frame = ttk.Frame(self, padding=(16, 0, 16, 12))
        button_frame.grid(row=1, column=0, sticky="ew")
        for index in range(6):
            button_frame.columnconfigure(index, weight=1)

        self.connect_button = ttk.Button(button_frame, text="连接位移台", command=self._start_connect)
        self.connect_button.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self.search_button = ttk.Button(button_frame, text="搜索采集卡", command=self._start_search_card)
        self.search_button.grid(row=0, column=1, sticky="ew", padx=8)

        self.run_button = ttk.Button(button_frame, text="执行一次同步采集", command=self._start_sync_run)
        self.run_button.grid(row=0, column=2, sticky="ew", padx=8)

        self.disconnect_button = ttk.Button(button_frame, text="断开位移台", command=self._start_disconnect)
        self.disconnect_button.grid(row=0, column=3, sticky="ew", padx=8)

        ttk.Button(button_frame, text="打开 CSV 绘图", command=self._open_plot_csv).grid(
            row=0, column=4, sticky="ew", padx=8
        )

        ttk.Button(button_frame, text="退出", command=self._handle_close).grid(row=0, column=5, sticky="ew", padx=(8, 0))

        log_frame = ttk.Frame(self, padding=(16, 0, 16, 16))
        log_frame.grid(row=2, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(1, weight=1)

        ttk.Label(log_frame, text="运行日志").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Microsoft YaHei UI", 10),
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")

        self._log("info", "界面已启动，请先搜索采集卡，再连接位移台并执行同步采集。")
        self._update_buttons()

    def _bind_search_reset_traces(self) -> None:
        """这个函数用于在搜索相关参数变化时让旧搜索结果失效。"""
        for variable in (
            self.device_ip_var,
            self.device_port_var,
            self.host_ip_var,
            self.host_port_var,
        ):
            variable.trace_add("write", self._handle_search_input_changed)

    def _handle_search_input_changed(self, *_args) -> None:
        """这个函数用于在搜索条件变化时更新搜索状态。"""
        if self.is_busy or self.suspend_search_reset:
            return
        self._invalidate_card_search()

    def _choose_save_dir(self) -> None:
        """这个函数用于选择 CSV 保存目录。"""
        selected_dir = filedialog.askdirectory(initialdir=self.save_dir_var.get() or str(BASE_DIR))
        if selected_dir:
            self.save_dir_var.set(selected_dir)

    def _choose_plot_csv(self) -> None:
        """这个函数用于选择要绘图的 CSV 文件。"""
        selected_file = filedialog.askopenfilename(
            title="选择要绘图的 CSV 文件",
            initialdir=self.save_dir_var.get() or str(BASE_DIR),
            filetypes=[("CSV 文件", "*.csv")],
        )
        if selected_file:
            self.plot_csv_path_var.set(selected_file)

    def _open_plot_csv(self) -> None:
        """这个函数用于打开 CSV 波形查看器。"""
        csv_path = Path(self.plot_csv_path_var.get().strip())
        if not csv_path:
            messagebox.showerror("参数错误", "请先选择一个 CSV 文件。")
            return
        if not csv_path.exists():
            messagebox.showerror("文件不存在", f"找不到文件：{csv_path}")
            return

        viewer_path = BASE_DIR / "csv.py"
        try:
            subprocess.Popen(
                [sys.executable, str(viewer_path), str(csv_path)],
                cwd=str(BASE_DIR),
            )
        except OSError as exc:
            messagebox.showerror("打开失败", f"无法启动 CSV 绘图窗口：{exc}")
            return

        self._log("info", f"已打开 CSV 绘图窗口：{csv_path}")

    def _log(self, level: str, message: str) -> None:
        """这个函数用于把日志消息压入界面队列。"""
        self.log_queue.put((level, message))

    def _drain_log_queue(self) -> None:
        """这个函数用于刷新日志文本框。"""
        while not self.log_queue.empty():
            level, message = self.log_queue.get()
            prefix = {"info": "[信息]", "success": "[完成]", "error": "[失败]"}.get(level, "[信息]")
            line = f"{time.strftime('%H:%M:%S')} {prefix} {message}\n"
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)
        self.after(LOG_POLL_MS, self._drain_log_queue)

    def _controller_connected(self) -> bool:
        """这个函数用于判断位移台当前是否已连接。"""
        return self.controller is not None and self.controller.is_connected()

    def _invalidate_card_search(self) -> None:
        """这个函数用于在搜索条件变化后清掉旧的搜索结果。"""
        self.discovered_devices = []
        self.card_ready = False
        self._update_buttons()

    def _collect_search_args(self) -> tuple[str, int, str, int]:
        """这个函数用于读取搜索采集卡需要的参数。"""
        preferred_ip = self.device_ip_var.get().strip()
        if preferred_ip:
            preferred_ip = CARD_MODULE.validate_ipv4_address(preferred_ip, "设备 IP")

        host_ip = CARD_MODULE.validate_ipv4_address(self.host_ip_var.get().strip(), "本机 IP")

        try:
            device_port = int(self.device_port_var.get().strip())
            host_port = int(self.host_port_var.get().strip())
        except ValueError as exc:
            raise ValueError("端口必须填写数字。") from exc

        if not (1 <= device_port <= 65535 and 1 <= host_port <= 65535):
            raise ValueError("端口必须在 1 到 65535 之间。")

        return preferred_ip, device_port, host_ip, host_port

    def _update_buttons(self) -> None:
        """这个函数用于按状态刷新按钮可用性。"""
        connected = self._controller_connected()
        busy = self.is_busy
        self.connect_button.configure(state=tk.DISABLED if busy or connected else tk.NORMAL)
        self.search_button.configure(state=tk.DISABLED if busy else tk.NORMAL)
        self.run_button.configure(state=tk.NORMAL if connected and self.card_ready and not busy else tk.DISABLED)
        self.disconnect_button.configure(state=tk.NORMAL if connected and not busy else tk.DISABLED)

        if busy:
            self.status_var.set("状态：执行中")
        elif not self.card_ready:
            self.status_var.set("状态：请先搜索采集卡")
        elif connected:
            self.status_var.set("状态：已连接，等待执行")
        else:
            self.status_var.set("状态：等待连接")

    def _run_background(self, task, success_message: str | None = None) -> None:
        """这个函数用于统一启动后台任务，避免阻塞界面。"""
        def worker() -> None:
            self.is_busy = True
            self.after(0, self._update_buttons)
            try:
                result = task()
                if success_message:
                    self._log("success", success_message)
                if result is not None:
                    self._handle_result(result)
            except Exception as exc:
                self._log("error", str(exc))
                self.after(0, lambda: messagebox.showerror("执行失败", str(exc)))
            finally:
                self.is_busy = False
                self.after(0, self._update_buttons)

        threading.Thread(target=worker, daemon=True).start()

    def _create_controller(self) -> KPZ101Controller:
        """这个函数用于按需创建位移台控制器实例。"""
        if self.controller is None:
            self.controller = KPZ101Controller()
        return self.controller

    def _collect_settings(self) -> DeviceSettings:
        """这个函数用于从界面读取一组合法的采集参数。"""
        device_ip = CARD_MODULE.validate_ipv4_address(self.device_ip_var.get().strip(), "设备 IP")
        host_ip = CARD_MODULE.validate_ipv4_address(self.host_ip_var.get().strip(), "本机 IP")

        try:
            device_port = int(self.device_port_var.get().strip())
            host_port = int(self.host_port_var.get().strip())
        except ValueError as exc:
            raise ValueError("端口必须填写数字。") from exc

        if not (1 <= device_port <= 65535 and 1 <= host_port <= 65535):
            raise ValueError("端口必须在 1 到 65535 之间。")

        channel_mask = 0
        for name, bit in CARD_MODULE.CHANNEL_ORDER:
            if self.channel_vars[name].get():
                channel_mask |= bit
        if channel_mask == 0:
            raise ValueError("至少要选择一个采集通道。")

        return DeviceSettings(
            local_ip=host_ip,
            local_port=host_port,
            ip=device_ip,
            port=device_port,
            sample_rate_label=self.sample_rate_var.get(),
            range_label=self.range_var.get(),
            channel_mask=channel_mask,
        )

    def _handle_result(self, result: object) -> None:
        """这个函数用于把后台任务结果转成界面提示。"""
        if isinstance(result, int):
            self._log("info", f"位移台连接成功，状态位 0x{result:08X}。")
        elif isinstance(result, CardSearchResult):
            self._handle_card_search_result(result)
        elif isinstance(result, SyncRunResult):
            self.plot_csv_path_var.set(str(result.csv_path))
            self._log("info", f"同步启动时间差约 {result.sync_delta_ms:.3f} ms。")
            self._log("info", f"采集共收到 {result.packet_count} 包，每通道约 {result.sample_count} 点。")
            self._log("info", f"位移台 75V 回读 {result.reached_voltage:.2f} V，回零回读 {result.back_voltage:.2f} V。")
            self._log("info", "设备已回到等待状态，可继续下一次执行。")

    def _handle_card_search_result(self, result: CardSearchResult) -> None:
        """这个函数用于处理采集卡搜索结果。"""
        self.discovered_devices = result.devices
        values = list(self.device_combo.cget("values"))
        for device_ip in result.devices:
            if device_ip not in values:
                values.append(device_ip)
        if values:
            self.device_combo.configure(values=values)

        if result.devices:
            self.suspend_search_reset = True
            try:
                self.device_ip_var.set(result.devices[0])
            finally:
                self.suspend_search_reset = False
            self.card_ready = True
            self._log("info", f"搜索到 {len(result.devices)} 台采集卡，当前选择 {result.devices[0]}。")
            self._log("info", f"搜索使用本机地址 {result.local_ip}:{result.host_port}。")
        else:
            self.card_ready = False
            self._log("error", "没有搜索到采集卡，请检查网线、IP 网段和本机网卡。")
        self._update_buttons()

    def _start_search_card(self) -> None:
        """这个函数用于开始搜索采集卡。"""
        try:
            preferred_ip, device_port, host_ip, host_port = self._collect_search_args()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        self._invalidate_card_search()

        def task() -> CardSearchResult:
            self._log("info", f"开始搜索采集卡，当前本机地址 {host_ip}:{host_port}。")
            devices = CARD_MODULE.discover_devices(
                device_port,
                preferred_ip=preferred_ip,
                local_ip=host_ip,
                host_port=host_port,
            )
            return CardSearchResult(devices=devices, local_ip=host_ip, host_port=host_port)

        self._run_background(task)

    def _start_connect(self) -> None:
        """这个函数用于开始连接位移台。"""
        def task() -> int:
            self._log("info", "开始连接位移台控制器。")
            controller = self._create_controller()
            return controller.connect()

        self._run_background(task, "位移台已连接。")

    def _start_sync_run(self) -> None:
        """这个函数用于开始一轮同步采集。"""
        try:
            if not self.card_ready:
                raise ValueError("请先点击“搜索采集卡”，确认找到设备后再开始采集。")
            settings = self._collect_settings()
            output_dir = Path(self.save_dir_var.get().strip() or str(BASE_DIR))
            if self.discovered_devices and settings.ip not in self.discovered_devices:
                raise ValueError("当前设备 IP 不是刚刚搜索到的采集卡，请重新搜索后再开始采集。")
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        def task() -> SyncRunResult:
            controller = self._create_controller()
            if not controller.is_connected():
                self._log("info", "位移台尚未连接，先自动连接。")
                controller.connect()
            coordinator = SyncCoordinator(controller, lambda message: self._log("info", message))
            return coordinator.run_once(settings, output_dir, self.file_prefix_var.get())

        self._run_background(task, "本轮同步采集已完成。")

    def _start_disconnect(self) -> None:
        """这个函数用于开始断开位移台。"""
        def task() -> None:
            if self.controller is not None:
                self._log("info", "开始断开位移台。")
                self.controller.disconnect()

        self._run_background(task, "位移台已断开。")

    def _handle_close(self) -> None:
        """这个函数用于关闭窗口前安全断开设备。"""
        if self.is_busy:
            messagebox.showwarning("请稍候", "当前还有任务在执行，请等待完成后再退出。")
            return

        try:
            if self.controller is not None and self.controller.is_connected():
                self.controller.disconnect()
        finally:
            self.destroy()


def main() -> None:
    """这个函数用于启动同步控制界面。"""
    app = SyncApp()
    app.mainloop()


if __name__ == "__main__":
    main()
