"""这个文件用于提供 KPZ101 的 Python 图形界面控制程序，直接调用 Thorlabs Kinesis C API。"""

import ctypes
import os
import queue
import struct
import threading
import time
import tkinter as tk
from ctypes import wintypes
from tkinter import messagebox, scrolledtext, ttk


# 这些常量用于固定当前设备和控制参数。
CONTROLLER_SERIAL_NUMBER = "29000011"
STAGE_MODEL = "NFL5DP20/M"
STAGE_SERIAL_NUMBER = "108794"
STAGE_TRAVEL_UM = 20.0
STAGE_MAX_VOLTAGE_V = 75.0
MAX_OUTPUT_VOLTAGE_SETTING = 750
FULL_SCALE_OUTPUT_UNITS = 32767
POLLING_INTERVAL_MS = 200
DEVICE_READY_DELAY_MS = 0.5
VOLTAGE_TIMEOUT_S = 5.0
MOVE_SETTLE_DELAY_S = 0.3
VOLTAGE_TOLERANCE_UNITS = 32
KINESIS_INSTALL_DIR = r"C:\Program Files\Thorlabs\Kinesis"
KCUBE_PIEZO_DLL_NAME = "Thorlabs.MotionControl.KCube.Piezo.dll"

# 这些常量用于读取控制器状态位。
STATUS_ACTUATOR_CONNECTED = 0x00000001
STATUS_CLOSED_LOOP = 0x00000400
STATUS_CHANNEL_ENABLED = 0x80000000

# 这些常量用于匹配 Kinesis 控制模式。
FT_OK = 0
PZ_SOFTWARE_ONLY = 0
PZ_OPEN_LOOP = 1


class KinesisError(RuntimeError):
    """这个异常用于表示 Kinesis 控制链路中的失败。"""


class KPZ101Controller:
    """这个类用于封装 KPZ101 的底层连接和动作逻辑。"""

    # 这个函数用于初始化 DLL、函数签名和连接状态。
    def __init__(self) -> None:
        self._dll_directory_handle = None
        self._dll = None
        self._connected = False
        self._lock = threading.Lock()
        self._load_dll()
        self._bind_functions()

    # 这个函数用于加载 Kinesis DLL，并保证依赖 DLL 能被找到。
    def _load_dll(self) -> None:
        if struct.calcsize("P") * 8 != 64:
            raise KinesisError("当前 Python 不是 64 位，无法加载本机的 x64 Kinesis DLL。")

        if not os.path.exists(KINESIS_INSTALL_DIR):
            raise KinesisError(f"未找到 Kinesis 安装目录：{KINESIS_INSTALL_DIR}")

        if hasattr(os, "add_dll_directory"):
            self._dll_directory_handle = os.add_dll_directory(KINESIS_INSTALL_DIR)

        os.environ["PATH"] = KINESIS_INSTALL_DIR + os.pathsep + os.environ.get("PATH", "")
        dll_path = os.path.join(KINESIS_INSTALL_DIR, KCUBE_PIEZO_DLL_NAME)
        if not os.path.exists(dll_path):
            raise KinesisError(f"未找到 DLL：{dll_path}")

        try:
            self._dll = ctypes.WinDLL(dll_path, use_last_error=True)
        except OSError as exc:
            raise KinesisError(f"加载 Kinesis DLL 失败：{exc}") from exc

    # 这个函数用于给会用到的 C API 设置参数和返回值类型。
    def _bind_functions(self) -> None:
        self._dll.TLI_BuildDeviceList.argtypes = []
        self._dll.TLI_BuildDeviceList.restype = ctypes.c_short

        self._dll.TLI_GetDeviceListExt.argtypes = [ctypes.c_char_p, wintypes.DWORD]
        self._dll.TLI_GetDeviceListExt.restype = ctypes.c_short

        self._dll.PCC_Open.argtypes = [ctypes.c_char_p]
        self._dll.PCC_Open.restype = ctypes.c_short

        self._dll.PCC_Close.argtypes = [ctypes.c_char_p]
        self._dll.PCC_Close.restype = None

        self._dll.PCC_CheckConnection.argtypes = [ctypes.c_char_p]
        self._dll.PCC_CheckConnection.restype = wintypes.BOOL

        self._dll.PCC_StartPolling.argtypes = [ctypes.c_char_p, ctypes.c_int]
        self._dll.PCC_StartPolling.restype = wintypes.BOOL

        self._dll.PCC_StopPolling.argtypes = [ctypes.c_char_p]
        self._dll.PCC_StopPolling.restype = None

        self._dll.PCC_Enable.argtypes = [ctypes.c_char_p]
        self._dll.PCC_Enable.restype = ctypes.c_short

        self._dll.PCC_RequestStatusBits.argtypes = [ctypes.c_char_p]
        self._dll.PCC_RequestStatusBits.restype = ctypes.c_short

        self._dll.PCC_GetStatusBits.argtypes = [ctypes.c_char_p]
        self._dll.PCC_GetStatusBits.restype = wintypes.DWORD

        self._dll.PCC_SetPositionControlMode.argtypes = [ctypes.c_char_p, ctypes.c_short]
        self._dll.PCC_SetPositionControlMode.restype = ctypes.c_short

        self._dll.PCC_SetVoltageSource.argtypes = [ctypes.c_char_p, ctypes.c_short]
        self._dll.PCC_SetVoltageSource.restype = ctypes.c_short

        self._dll.PCC_SetMaxOutputVoltage.argtypes = [ctypes.c_char_p, ctypes.c_short]
        self._dll.PCC_SetMaxOutputVoltage.restype = ctypes.c_short

        self._dll.PCC_SetOutputVoltage.argtypes = [ctypes.c_char_p, ctypes.c_short]
        self._dll.PCC_SetOutputVoltage.restype = ctypes.c_short

        self._dll.PCC_RequestOutputVoltage.argtypes = [ctypes.c_char_p]
        self._dll.PCC_RequestOutputVoltage.restype = ctypes.c_short

        self._dll.PCC_GetOutputVoltage.argtypes = [ctypes.c_char_p]
        self._dll.PCC_GetOutputVoltage.restype = ctypes.c_short

    # 这个函数用于把字符串序列号转成 DLL 需要的字节串。
    def _serial_bytes(self) -> bytes:
        return CONTROLLER_SERIAL_NUMBER.encode("ascii")

    # 这个函数用于检查返回值是否为成功。
    def _check_result(self, result: int, action: str) -> None:
        if result == FT_OK:
            return
        raise KinesisError(f"{action}失败，错误码：{result}")

    # 这个函数用于检查布尔型返回值。
    def _check_condition(self, condition: bool, action: str) -> None:
        if condition:
            return
        raise KinesisError(f"{action}失败。")

    # 这个函数用于把电压换算成 Kinesis 设备单位。
    def _voltage_to_units(self, voltage_v: float) -> int:
        ratio = voltage_v / STAGE_MAX_VOLTAGE_V
        return int(round(ratio * FULL_SCALE_OUTPUT_UNITS))

    # 这个函数用于把设备单位换算回电压，便于界面显示。
    def _units_to_voltage(self, units: int) -> float:
        return units * STAGE_MAX_VOLTAGE_V / FULL_SCALE_OUTPUT_UNITS

    # 这个函数用于把状态位格式化成十六进制文本。
    def _format_status_bits(self, status_bits: int) -> str:
        return f"0x{status_bits:08X}"

    # 这个函数用于确认设备列表中存在指定控制器。
    def _device_exists(self) -> bool:
        buffer = ctypes.create_string_buffer(1024)
        self._check_result(
            self._dll.TLI_GetDeviceListExt(buffer, len(buffer)),
            "读取设备列表",
        )
        device_list = buffer.value.decode("ascii", errors="ignore")
        return CONTROLLER_SERIAL_NUMBER in device_list

    # 这个函数用于等待控制器进入可控制状态。
    def _wait_for_device_ready(self) -> int:
        deadline = time.monotonic() + VOLTAGE_TIMEOUT_S
        last_status_bits = 0
        serial_number = self._serial_bytes()

        while time.monotonic() < deadline:
            self._check_result(self._dll.PCC_RequestStatusBits(serial_number), "请求控制器状态")
            time.sleep(POLLING_INTERVAL_MS / 1000.0)
            last_status_bits = int(self._dll.PCC_GetStatusBits(serial_number))
            if last_status_bits & STATUS_CHANNEL_ENABLED:
                return last_status_bits

        raise KinesisError(
            f"控制器未在限定时间内进入可控状态，状态位：{self._format_status_bits(last_status_bits)}"
        )

    # 这个函数用于等待输出电压到达目标值。
    def _wait_for_output_voltage(self, target_units: int) -> int:
        deadline = time.monotonic() + VOLTAGE_TIMEOUT_S
        serial_number = self._serial_bytes()
        current_units = 0

        while time.monotonic() < deadline:
            self._check_result(self._dll.PCC_RequestOutputVoltage(serial_number), "请求输出电压")
            time.sleep(POLLING_INTERVAL_MS / 1000.0)
            current_units = int(self._dll.PCC_GetOutputVoltage(serial_number))
            if abs(current_units - target_units) <= VOLTAGE_TOLERANCE_UNITS:
                return current_units

        raise KinesisError(
            f"输出电压未在限定时间内到达目标值，目标电压：{self._units_to_voltage(target_units):.2f} V"
        )

    # 这个函数用于连接控制器，并切到当前需求所需的控制模式。
    def connect(self) -> int:
        with self._lock:
            if self._connected:
                return int(self._dll.PCC_GetStatusBits(self._serial_bytes()))

            serial_number = self._serial_bytes()
            self._check_result(self._dll.TLI_BuildDeviceList(), "刷新设备列表")
            self._check_condition(self._device_exists(), "未找到指定 KPZ101 控制器")

            self._check_result(self._dll.PCC_Open(serial_number), "连接控制器")
            try:
                self._check_condition(bool(self._dll.PCC_CheckConnection(serial_number)), "确认控制器连接")
                self._check_condition(
                    bool(self._dll.PCC_StartPolling(serial_number, POLLING_INTERVAL_MS)),
                    "启动轮询",
                )
                time.sleep(DEVICE_READY_DELAY_MS)

                self._check_result(self._dll.PCC_Enable(serial_number), "启用控制器")
                status_bits = self._wait_for_device_ready()
                self._check_result(
                    self._dll.PCC_SetVoltageSource(serial_number, PZ_SOFTWARE_ONLY),
                    "切换为软件电压控制",
                )
                self._check_result(
                    self._dll.PCC_SetPositionControlMode(serial_number, PZ_OPEN_LOOP),
                    "切换为开环模式",
                )
                self._check_result(
                    self._dll.PCC_SetMaxOutputVoltage(serial_number, MAX_OUTPUT_VOLTAGE_SETTING),
                    "设置最大输出电压为 75V",
                )
                self._connected = True
                return status_bits
            except Exception:
                self._safe_disconnect_locked()
                raise

    # 这个函数用于在已连接状态下把输出电压设到目标值。
    def set_output_voltage(self, voltage_v: float) -> float:
        with self._lock:
            if not self._connected:
                raise KinesisError("设备尚未连接，请先连接控制器。")

            serial_number = self._serial_bytes()
            target_units = self._voltage_to_units(voltage_v)
            self._check_result(
                self._dll.PCC_SetOutputVoltage(serial_number, target_units),
                f"设置输出电压为 {voltage_v:.2f}V",
            )
            actual_units = self._wait_for_output_voltage(target_units)
            return self._units_to_voltage(actual_units)

    # 这个函数用于执行一次完整的单次动作。
    def run_single_action(self) -> dict:
        with self._lock:
            if not self._connected:
                raise KinesisError("设备尚未连接，请先连接控制器。")

            serial_number = self._serial_bytes()

            self._check_result(self._dll.PCC_SetOutputVoltage(serial_number, 0), "设置起始电压为 0V")
            self._wait_for_output_voltage(0)

            target_units = self._voltage_to_units(STAGE_MAX_VOLTAGE_V)
            self._check_result(self._dll.PCC_SetOutputVoltage(serial_number, target_units), "输出 75V")
            reached_units = self._wait_for_output_voltage(target_units)
            time.sleep(MOVE_SETTLE_DELAY_S)

            self._check_result(self._dll.PCC_SetOutputVoltage(serial_number, 0), "回到 0V")
            back_units = self._wait_for_output_voltage(0)

            status_bits = int(self._dll.PCC_GetStatusBits(serial_number))
            return {
                "status_bits": status_bits,
                "reached_voltage": self._units_to_voltage(reached_units),
                "back_voltage": self._units_to_voltage(back_units),
                "actuator_connected": bool(status_bits & STATUS_ACTUATOR_CONNECTED),
                "closed_loop": bool(status_bits & STATUS_CLOSED_LOOP),
            }

    # 这个函数用于安全回零，便于用户手动清回输出。
    def reset_to_zero(self) -> float:
        return self.set_output_voltage(0.0)

    # 这个函数用于在异常或关闭时安全断开控制器。
    def _safe_disconnect_locked(self) -> None:
        serial_number = self._serial_bytes()
        try:
            self._dll.PCC_StopPolling(serial_number)
        except Exception:
            pass
        try:
            self._dll.PCC_Close(serial_number)
        except Exception:
            pass
        self._connected = False

    # 这个函数用于对外断开控制器。
    def disconnect(self) -> None:
        with self._lock:
            self._safe_disconnect_locked()

    # 这个函数用于返回当前是否已经连接。
    def is_connected(self) -> bool:
        return self._connected


class KPZ101App(tk.Tk):
    """这个类用于提供 KPZ101 的图形界面。"""

    # 这个函数用于初始化窗口、控制器和界面组件。
    def __init__(self) -> None:
        super().__init__()
        self.title("KPZ101 压电控制")
        self.geometry("760x520")
        self.minsize(760, 520)

        self.controller = KPZ101Controller()
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.is_busy = False

        self.status_var = tk.StringVar(value="状态：未连接")
        self.info_var = tk.StringVar(
            value=f"控制器 {CONTROLLER_SERIAL_NUMBER} | 位移台 {STAGE_MODEL} / {STAGE_SERIAL_NUMBER}"
        )

        self._build_ui()
        self._drain_log_queue()
        self.protocol("WM_DELETE_WINDOW", self._handle_close)

    # 这个函数用于创建窗口里的按钮、标签和日志区。
    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        header_frame = ttk.Frame(self, padding=16)
        header_frame.grid(row=0, column=0, sticky="ew")
        header_frame.columnconfigure(0, weight=1)

        ttk.Label(header_frame, text="KPZ101 位移台控制", font=("Microsoft YaHei UI", 16, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(header_frame, textvariable=self.info_var).grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Label(header_frame, text=f"行程 {STAGE_TRAVEL_UM:.0f} um | 最大电压 {STAGE_MAX_VOLTAGE_V:.0f} V").grid(
            row=2, column=0, sticky="w", pady=(4, 0)
        )
        ttk.Label(header_frame, textvariable=self.status_var, foreground="#0B5CAD").grid(
            row=3, column=0, sticky="w", pady=(10, 0)
        )

        button_frame = ttk.Frame(self, padding=(16, 0, 16, 12))
        button_frame.grid(row=1, column=0, sticky="ew")
        for index in range(5):
            button_frame.columnconfigure(index, weight=1)

        self.connect_button = ttk.Button(button_frame, text="连接控制器", command=self._start_connect)
        self.connect_button.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self.action_button = ttk.Button(button_frame, text="执行单次动作", command=self._start_single_action)
        self.action_button.grid(row=0, column=1, sticky="ew", padx=8)

        self.zero_button = ttk.Button(button_frame, text="回到 0V", command=self._start_reset_to_zero)
        self.zero_button.grid(row=0, column=2, sticky="ew", padx=8)

        self.disconnect_button = ttk.Button(button_frame, text="断开控制器", command=self._start_disconnect)
        self.disconnect_button.grid(row=0, column=3, sticky="ew", padx=8)

        self.quit_button = ttk.Button(button_frame, text="退出", command=self._handle_close)
        self.quit_button.grid(row=0, column=4, sticky="ew", padx=(8, 0))

        log_frame = ttk.Frame(self, padding=(16, 0, 16, 16))
        log_frame.grid(row=2, column=0, sticky="nsew")
        log_frame.rowconfigure(1, weight=1)
        log_frame.columnconfigure(0, weight=1)

        ttk.Label(log_frame, text="运行日志").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            state=tk.DISABLED,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")

        self._log("info", "界面已启动，请先连接控制器。")
        self._update_buttons()

    # 这个函数用于把日志放进队列，避免后台线程直接改界面。
    def _log(self, level: str, message: str) -> None:
        self.log_queue.put((level, message))

    # 这个函数用于定时把日志队列刷新到文本框。
    def _drain_log_queue(self) -> None:
        while not self.log_queue.empty():
            level, message = self.log_queue.get()
            prefix = {
                "info": "[信息]",
                "success": "[完成]",
                "error": "[失败]",
            }.get(level, "[信息]")
            timestamp = time.strftime("%H:%M:%S")
            line = f"{timestamp} {prefix} {message}\n"

            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.after(100, self._drain_log_queue)

    # 这个函数用于根据连接状态和忙碌状态刷新按钮可用性。
    def _update_buttons(self) -> None:
        connected = self.controller.is_connected()
        busy = self.is_busy

        self.connect_button.configure(state=tk.DISABLED if busy or connected else tk.NORMAL)
        self.action_button.configure(state=tk.NORMAL if connected and not busy else tk.DISABLED)
        self.zero_button.configure(state=tk.NORMAL if connected and not busy else tk.DISABLED)
        self.disconnect_button.configure(state=tk.NORMAL if connected and not busy else tk.DISABLED)
        self.quit_button.configure(state=tk.NORMAL if not busy else tk.DISABLED)

        if busy:
            self.status_var.set("状态：执行中")
        elif connected:
            self.status_var.set("状态：已连接")
        else:
            self.status_var.set("状态：未连接")

    # 这个函数用于统一启动后台任务。
    def _run_background(self, task, success_message: str | None = None) -> None:
        def worker() -> None:
            self.is_busy = True
            self.after(0, self._update_buttons)
            try:
                result = task()
                if success_message:
                    self._log("success", success_message)
                if result is not None:
                    self._handle_task_result(result)
            except Exception as exc:
                self._log("error", str(exc))
                self.after(0, lambda: messagebox.showerror("执行失败", str(exc)))
            finally:
                self.is_busy = False
                self.after(0, self._update_buttons)

        threading.Thread(target=worker, daemon=True).start()

    # 这个函数用于处理后台任务返回的数据并更新日志。
    def _handle_task_result(self, result) -> None:
        if isinstance(result, dict) and "status_bits" in result:
            self._log("info", f"状态位：0x{result['status_bits']:08X}")
            self._log("info", f"75V 到位回读：{result['reached_voltage']:.2f} V")
            self._log("info", f"回到 0V 回读：{result['back_voltage']:.2f} V")
            self._log("info", f"当前模式：{'闭环' if result['closed_loop'] else '开环'}")
            if not result["actuator_connected"]:
                self._log("info", "控制器未报告识别到执行器，但本次电压动作已执行。")
        elif isinstance(result, int):
            self._log("info", f"连接后状态位：0x{result:08X}")
            if not result & STATUS_ACTUATOR_CONNECTED:
                self._log("info", "控制器未报告识别到执行器，请同时检查现场连接。")
        elif isinstance(result, float):
            self._log("info", f"当前输出电压已回到：{result:.2f} V")

    # 这个函数用于开始连接控制器。
    def _start_connect(self) -> None:
        self._log("info", "开始连接控制器。")
        self._run_background(self.controller.connect, "控制器已连接。")

    # 这个函数用于开始执行单次动作。
    def _start_single_action(self) -> None:
        self._log("info", "开始执行单次动作：0V -> 75V -> 0V。")
        self._run_background(self.controller.run_single_action, "单次动作执行完成。")

    # 这个函数用于开始回零动作。
    def _start_reset_to_zero(self) -> None:
        self._log("info", "开始回到 0V。")
        self._run_background(self.controller.reset_to_zero, "已回到 0V。")

    # 这个函数用于开始断开控制器。
    def _start_disconnect(self) -> None:
        def task() -> None:
            self.controller.disconnect()
            return None

        self._log("info", "开始断开控制器。")
        self._run_background(task, "控制器已断开。")

    # 这个函数用于关闭窗口前安全断开设备。
    def _handle_close(self) -> None:
        if self.is_busy:
            messagebox.showwarning("请稍候", "当前还有动作在执行，请等待完成后再退出。")
            return

        try:
            if self.controller.is_connected():
                self.controller.disconnect()
        finally:
            self.destroy()


def main() -> None:
    """这个函数用于启动图形界面。"""
    app = KPZ101App()
    app.mainloop()


if __name__ == "__main__":
    main()
