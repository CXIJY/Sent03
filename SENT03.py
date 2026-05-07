"""这个文件提供 Senta03 采集卡的 Python 图形界面。

它复用 example/example.cpp 里的 UDP 指令格式，
实现设备搜索、参数设置、实时波形显示和 CSV 保存。
"""

from __future__ import annotations

import csv
import ipaddress
import queue
import socket
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk


HEADER_SIZE = 20
RECV_BUFFER_SIZE = 4096
DEFAULT_IP = "192.168.1.101"
DEFAULT_PORT = 8060
DEFAULT_HOST_PORT = 4000
DISPLAY_MIN_VOLTAGE = 0.0
DISPLAY_MAX_VOLTAGE = 5.0
DISPLAY_PACKET_COUNT = 500
QUEUE_POLL_MS = 50
COMMAND_SETTLE_SECONDS = 0.005

SAMPLE_RATE_OPTIONS = {
    "1M": 0x01,
    "250k": 0x03,
}

RANGE_OPTIONS = {
    "±1V": 0xFF,
    "±2V": 0xAA,
    "±5V": 0x55,
    "±10V": 0x00,
}

RANGE_TO_VOLTS = {
    "±1V": 1.0,
    "±2V": 2.0,
    "±5V": 5.0,
    "±10V": 10.0,
}

CHANNEL_ORDER = [
    ("CH1", 0x01),
    ("CH2", 0x02),
    ("CH3", 0x04),
    ("CH4", 0x08),
]

CHANNEL_COLORS = {
    "CH1": "#d73a49",
    "CH2": "#0366d6",
    "CH3": "#22863a",
    "CH4": "#b08800",
}


@dataclass(frozen=True)
class DeviceSettings:
    """这个结构保存一次采集要用到的设备参数。"""

    local_ip: str
    local_port: int
    ip: str
    port: int
    sample_rate_label: str
    range_label: str
    channel_mask: int

    def active_channels(self) -> list[str]:
        """返回当前启用的通道名称。"""
        return [name for name, bit in CHANNEL_ORDER if self.channel_mask & bit]

    def sample_rate_hz(self) -> int:
        """返回当前采样率的数值。"""
        return 1_000_000 if self.sample_rate_label == "1M" else 250_000

    def range_volts(self) -> float:
        """返回当前量程的正向电压值。"""
        return RANGE_TO_VOLTS[self.range_label]


def build_command(command: int, value: int) -> bytes:
    """按示例代码格式拼出 4 字节控制命令。"""
    return bytes((0xAB, command, (value >> 8) & 0xFF, value & 0xFF))


def build_command_sequence(settings: DeviceSettings) -> list[bytes]:
    """生成配置设备需要发送的一组命令。"""
    return [
        build_command(0xC2, SAMPLE_RATE_OPTIONS[settings.sample_rate_label]),
        build_command(0xC6, 0xAA00),
        build_command(0xC3, RANGE_OPTIONS[settings.range_label]),
        build_command(0xC4, settings.channel_mask),
    ]


def build_start_command() -> bytes:
    """生成开始采集命令。"""
    return build_command(0xD1, 0x00AA)


def build_stop_command() -> bytes:
    """生成停止采集命令。"""
    return build_command(0xD1, 0x00BB)


def build_status_query_command() -> bytes:
    """生成官方文档定义的设备状态查询命令。"""
    return bytes((0xAB, 0xA1))


def looks_like_device_response(payload: bytes) -> bool:
    """判断一段 UDP 回包是否像设备返回的数据。"""
    return len(payload) >= HEADER_SIZE and payload[0] == 0xAB and payload[1] == 0xAB


def code_to_voltage(code: int, full_scale: float) -> float:
    """把 16 位码值按双极性偏移码换算成电压。"""
    return (code / 65535.0) * (full_scale * 2.0) - full_scale


def decode_packet(packet: bytes, settings: DeviceSettings) -> dict[str, list[float]]:
    """把一个数据包拆成按通道分组的电压序列。"""
    if len(packet) <= HEADER_SIZE:
        raise ValueError(f"数据包长度不足，收到 {len(packet)} 字节。")

    payload = packet[HEADER_SIZE:]
    if len(payload) < 2:
        raise ValueError(f"数据区长度不足，收到 {len(payload)} 字节。")

    if len(payload) % 2 != 0:
        payload = payload[:-1]

    sample_codes = [
        (payload[index] << 8) | payload[index + 1]
        for index in range(0, len(payload), 2)
    ]

    active_channels = settings.active_channels()
    if not active_channels:
        return {}

    channel_data = {name: [] for name in active_channels}
    full_scale = settings.range_volts()

    # 这里沿用示例的交织顺序假设：启用的通道按 CH1 到 CH4 依次排布。
    for index, code in enumerate(sample_codes):
        channel_name = active_channels[index % len(active_channels)]
        channel_data[channel_name].append(code_to_voltage(code, full_scale))

    return channel_data


def get_local_ipv4_addresses() -> list[str]:
    """收集本机可用于搜索设备的 IPv4 地址。"""
    addresses: set[str] = set()

    try:
        for info in socket.getaddrinfo(
            socket.gethostname(),
            None,
            family=socket.AF_INET,
            type=socket.SOCK_DGRAM,
        ):
            addresses.add(info[4][0])
    except OSError:
        pass

    for target in (("8.8.8.8", 80), (DEFAULT_IP, DEFAULT_PORT)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_socket:
                probe_socket.connect(target)
                addresses.add(probe_socket.getsockname()[0])
        except OSError:
            continue

    return sorted(
        address
        for address in addresses
        if address and not address.startswith("127.")
    )


def resolve_local_ip_for_target(target_ip: str, target_port: int) -> str:
    """根据目标地址推断系统实际会使用的本机 IPv4。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_socket:
            probe_socket.connect((target_ip, target_port))
            local_ip = probe_socket.getsockname()[0]
            if local_ip and not local_ip.startswith("127."):
                return local_ip
    except OSError:
        pass

    return ""


def build_local_bind_ips(preferred_ip: str, port: int) -> list[str]:
    """整理搜索和采集时优先尝试的本机网卡地址。"""
    bind_ips: list[str] = []
    seen: set[str] = set()

    def add_ip(ip: str) -> None:
        """向候选列表里加入一个本机地址。"""
        if ip and ip not in seen:
            seen.add(ip)
            bind_ips.append(ip)

    routed_ip = resolve_local_ip_for_target(preferred_ip, port) if preferred_ip else ""
    add_ip(routed_ip)

    all_local_ips = get_local_ipv4_addresses()
    if preferred_ip:
        try:
            target_network = ipaddress.ip_network(f"{preferred_ip}/24", strict=False)
        except ValueError:
            target_network = None

        if target_network is not None:
            for local_ip in all_local_ips:
                if ipaddress.ip_address(local_ip) in target_network:
                    add_ip(local_ip)

    for local_ip in all_local_ips:
        add_ip(local_ip)

    return bind_ips


def iter_local_bind_ips(selected_local_ip: str, target_ip: str, port: int) -> list[str]:
    """按优先级整理要尝试的本机地址。"""
    bind_ips: list[str] = []
    seen: set[str] = set()

    def add_ip(ip: str) -> None:
        """加入一个未出现过的本机地址。"""
        if ip and ip not in seen:
            seen.add(ip)
            bind_ips.append(ip)

    add_ip(selected_local_ip)
    for ip in build_local_bind_ips(target_ip, port):
        add_ip(ip)

    return bind_ips or [""]


def validate_ipv4_address(address: str, field_name: str) -> str:
    """校验 IPv4 地址格式。"""
    normalized = address.strip()
    try:
        socket.inet_aton(normalized)
    except OSError as exc:
        raise ValueError(f"{field_name}格式不正确。") from exc
    return normalized


def build_candidate_ips(preferred_ip: str = "") -> list[str]:
    """按本机网段生成可能的设备地址列表。"""
    candidates: list[str] = []
    seen: set[str] = set()

    def add_ip(ip: str) -> None:
        """把一个地址加入候选列表。"""
        if ip and ip not in seen:
            seen.add(ip)
            candidates.append(ip)

    add_ip(preferred_ip)
    add_ip(DEFAULT_IP)

    for local_ip in get_local_ipv4_addresses():
        try:
            network = ipaddress.ip_network(f"{local_ip}/24", strict=False)
        except ValueError:
            continue

        for host in network.hosts():
            host_ip = str(host)
            if host_ip != local_ip:
                add_ip(host_ip)

    return candidates


def build_broadcast_ips(local_ip: str = "") -> list[str]:
    """生成可尝试广播搜索的地址列表。"""
    broadcasts: set[str] = {"255.255.255.255"}

    source_ips = [local_ip] if local_ip else get_local_ipv4_addresses()

    for source_ip in source_ips:
        try:
            network = ipaddress.ip_network(f"{source_ip}/24", strict=False)
        except ValueError:
            continue
        broadcasts.add(str(network.broadcast_address))

    return sorted(broadcasts)


def send_probe(sock: socket.socket, ip: str, port: int, settings: DeviceSettings) -> None:
    """向一个候选地址发送一组探测命令。"""
    target = (ip, port)
    for command in build_command_sequence(settings):
        sock.sendto(command, target)
    # 给设备一点处理配置命令的时间，避免开始命令过快到达。
    time.sleep(COMMAND_SETTLE_SECONDS)
    sock.sendto(build_start_command(), target)


def send_status_query(sock: socket.socket, ip: str, port: int) -> None:
    """按官方协议向设备发送状态查询命令。"""
    sock.sendto(build_status_query_command(), (ip, port))


def bind_receive_socket(sock: socket.socket, preferred_port: int, local_ip: str = "") -> int:
    """优先按官方默认上位机端口绑定接收口。"""
    for candidate_port in (preferred_port, 0):
        try:
            sock.bind((local_ip, candidate_port))
            return sock.getsockname()[1]
        except OSError:
            continue

    raise OSError("无法绑定本地 UDP 接收端口。")


def collect_responses(
    sock: socket.socket,
    found_devices: list[str],
    seen: set[str],
    deadline: float,
) -> None:
    """在限定时间内收集设备回包。"""
    while time.time() < deadline:
        try:
            payload, address = sock.recvfrom(RECV_BUFFER_SIZE)
        except socket.timeout:
            continue
        except OSError:
            break

        if looks_like_device_response(payload) and address[0] not in seen:
            seen.add(address[0])
            found_devices.append(address[0])


def discover_devices(
    port: int,
    preferred_ip: str = "",
    timeout_seconds: float = 2.5,
    local_ip: str = "",
    host_port: int = DEFAULT_HOST_PORT,
) -> list[str]:
    """按官方状态查询协议在局域网内搜索设备。"""
    found_devices: list[str] = []
    seen: set[str] = set()
    local_bind_ips = iter_local_bind_ips(local_ip, preferred_ip, port)

    for local_ip in local_bind_ips:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.08)
            bind_receive_socket(sock, host_port, local_ip)

            if preferred_ip:
                try:
                    send_status_query(sock, preferred_ip, port)
                    collect_responses(sock, found_devices, seen, time.time() + 0.25)
                except OSError:
                    pass

            for broadcast_ip in build_broadcast_ips(local_ip):
                try:
                    send_status_query(sock, broadcast_ip, port)
                except OSError:
                    continue

            collect_responses(sock, found_devices, seen, time.time() + 0.6)

            for index, candidate_ip in enumerate(build_candidate_ips(preferred_ip), start=1):
                try:
                    send_status_query(sock, candidate_ip, port)
                except OSError:
                    continue

                if index <= 4:
                    collect_responses(sock, found_devices, seen, time.time() + 0.12)

                if index % 24 == 0:
                    collect_responses(sock, found_devices, seen, time.time() + 0.12)
                    time.sleep(0.01)

            collect_responses(sock, found_devices, seen, time.time() + timeout_seconds)

    return found_devices


class AcquisitionWorker(threading.Thread):
    """这个线程负责和设备通信并持续取回数据包。"""

    def __init__(self, settings: DeviceSettings, event_queue: queue.Queue[tuple[str, object]]):
        """初始化后台采集线程。"""
        super().__init__(daemon=True)
        self.settings = settings
        self.event_queue = event_queue
        self.stop_event = threading.Event()

    def stop(self) -> None:
        """通知线程尽快结束。"""
        self.stop_event.set()

    def _receive_valid_packet(self, sock: socket.socket) -> bytes | None:
        """接收一包有效设备数据。"""
        try:
            packet = sock.recv(RECV_BUFFER_SIZE)
        except socket.timeout:
            return None

        if not looks_like_device_response(packet):
            return None

        if len(packet) <= HEADER_SIZE:
            return None

        return packet

    def run(self) -> None:
        """执行后台采集循环。"""
        try:
            last_error: OSError | ValueError | None = None

            for local_ip in iter_local_bind_ips(
                self.settings.local_ip,
                self.settings.ip,
                self.settings.port,
            ):
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                        sock.settimeout(0.5)
                        bind_receive_socket(sock, self.settings.local_port, local_ip)
                        sock.connect((self.settings.ip, self.settings.port))

                        for command in build_command_sequence(self.settings):
                            sock.sendall(command)
                        time.sleep(COMMAND_SETTLE_SECONDS)
                        sock.sendall(build_start_command())

                        first_packet = None
                        for _ in range(3):
                            if self.stop_event.is_set():
                                break
                            first_packet = self._receive_valid_packet(sock)
                            if first_packet is not None:
                                break

                        if first_packet is None:
                            last_error = TimeoutError(f"{local_ip or '自动网卡'} 未收到设备数据。")
                            try:
                                sock.sendall(build_stop_command())
                            except OSError:
                                pass
                            continue

                        self.event_queue.put(("local_ip_used", local_ip))
                        self.event_queue.put(("packet", decode_packet(first_packet, self.settings)))

                        while not self.stop_event.is_set():
                            packet = self._receive_valid_packet(sock)
                            if packet is None:
                                continue
                            self.event_queue.put(("packet", decode_packet(packet, self.settings)))

                        try:
                            sock.sendall(build_stop_command())
                        except OSError:
                            pass
                        return
                except (OSError, ValueError) as exc:
                    last_error = exc

            if last_error is not None:
                if isinstance(last_error, OSError):
                    raise last_error
                raise ValueError(str(last_error))
            raise ValueError("未能从任何本机网卡收到采集卡数据。")
        except OSError as exc:
            self.event_queue.put(("error", f"通信失败：{exc}"))
        except ValueError as exc:
            self.event_queue.put(("error", str(exc)))
        finally:
            self.event_queue.put(("stopped", None))


class SearchWorker(threading.Thread):
    """这个线程负责搜索局域网里的设备。"""

    def __init__(
        self,
        port: int,
        preferred_ip: str,
        local_ip: str,
        host_port: int,
        event_queue: queue.Queue[tuple[str, object]],
    ):
        """初始化后台搜索线程。"""
        super().__init__(daemon=True)
        self.port = port
        self.preferred_ip = preferred_ip
        self.local_ip = local_ip
        self.host_port = host_port
        self.event_queue = event_queue

    def run(self) -> None:
        """执行设备搜索。"""
        try:
            devices = discover_devices(
                self.port,
                preferred_ip=self.preferred_ip,
                local_ip=self.local_ip,
                host_port=self.host_port,
            )
            self.event_queue.put(("search_done", devices))
        except OSError as exc:
            self.event_queue.put(("error", f"搜索失败：{exc}"))
            self.event_queue.put(("search_done", []))


class Sent03App(tk.Tk):
    """这个窗口负责参数输入、波形显示和文件保存。"""

    def __init__(self) -> None:
        """创建主界面并初始化状态。"""
        super().__init__()
        self.title("Senta03 采集工具")
        self.geometry("1040x760")
        self.minsize(920, 680)

        self.local_ip_values = get_local_ipv4_addresses()
        default_local_ip = resolve_local_ip_for_target(DEFAULT_IP, DEFAULT_PORT)
        if not default_local_ip and self.local_ip_values:
            default_local_ip = self.local_ip_values[0]

        self.host_ip_var = tk.StringVar(value=default_local_ip)
        self.host_port_var = tk.StringVar(value=str(DEFAULT_HOST_PORT))
        self.device_var = tk.StringVar(value=DEFAULT_IP)
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        self.sample_rate_var = tk.StringVar(value="1M")
        self.range_var = tk.StringVar(value="±10V")
        self.status_var = tk.StringVar(value="准备就绪")
        self.summary_var = tk.StringVar(value="尚未开始采集")

        self.channel_vars = {
            name: tk.BooleanVar(value=(name == "CH1"))
            for name, _ in CHANNEL_ORDER
        }

        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.search_worker: SearchWorker | None = None
        self.acquisition_worker: AcquisitionWorker | None = None

        self.active_channels: list[str] = []
        self.current_settings: DeviceSettings | None = None
        self.packet_count = 0
        self.sample_count = 0
        self.packet_sample_counts = {name: 0 for name, _ in CHANNEL_ORDER}
        self.captured_data = {name: [] for name, _ in CHANNEL_ORDER}

        self._build_layout()
        self._draw_plot()
        self.after(QUEUE_POLL_MS, self._poll_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_layout(self) -> None:
        """搭建窗口里的控件布局。"""
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        control_frame = ttk.Frame(self, padding=12)
        control_frame.grid(row=0, column=0, sticky="ew")
        control_frame.columnconfigure(7, weight=1)

        ttk.Label(control_frame, text="设备 IP").grid(row=0, column=0, padx=4, pady=4)
        self.device_combo = ttk.Combobox(
            control_frame,
            textvariable=self.device_var,
            values=[DEFAULT_IP],
            width=18,
        )
        self.device_combo.grid(row=0, column=1, padx=4, pady=4, sticky="ew")

        ttk.Label(control_frame, text="端口").grid(row=0, column=2, padx=4, pady=4)
        self.port_entry = ttk.Entry(control_frame, textvariable=self.port_var, width=8)
        self.port_entry.grid(row=0, column=3, padx=4, pady=4)

        ttk.Label(control_frame, text="本机 IP").grid(row=0, column=4, padx=4, pady=4)
        self.host_ip_combo = ttk.Combobox(
            control_frame,
            textvariable=self.host_ip_var,
            values=self.local_ip_values,
            width=18,
        )
        self.host_ip_combo.grid(row=0, column=5, padx=4, pady=4, sticky="ew")

        ttk.Label(control_frame, text="本机端口").grid(row=0, column=6, padx=4, pady=4)
        self.host_port_entry = ttk.Entry(control_frame, textvariable=self.host_port_var, width=8)
        self.host_port_entry.grid(row=0, column=7, padx=4, pady=4, sticky="w")

        ttk.Label(control_frame, text="采样率").grid(row=1, column=0, padx=4, pady=4)
        self.sample_rate_combo = ttk.Combobox(
            control_frame,
            textvariable=self.sample_rate_var,
            values=list(SAMPLE_RATE_OPTIONS.keys()),
            state="readonly",
            width=10,
        )
        self.sample_rate_combo.grid(row=1, column=1, padx=4, pady=4, sticky="w")

        ttk.Label(control_frame, text="量程").grid(row=1, column=2, padx=4, pady=4)
        self.range_combo = ttk.Combobox(
            control_frame,
            textvariable=self.range_var,
            values=list(RANGE_OPTIONS.keys()),
            state="readonly",
            width=10,
        )
        self.range_combo.grid(row=1, column=3, padx=4, pady=4, sticky="w")

        channel_frame = ttk.LabelFrame(control_frame, text="采集通道", padding=8)
        channel_frame.grid(row=2, column=0, columnspan=8, sticky="ew", pady=(8, 0))
        for index, (name, _) in enumerate(CHANNEL_ORDER):
            ttk.Checkbutton(
                channel_frame,
                text=name,
                variable=self.channel_vars[name],
            ).grid(row=0, column=index, padx=10, pady=2)

        action_frame = ttk.Frame(control_frame)
        action_frame.grid(row=3, column=0, columnspan=8, sticky="ew", pady=(10, 0))

        self.search_button = ttk.Button(action_frame, text="搜索设备", command=self._start_search)
        self.search_button.grid(row=0, column=0, padx=4)

        self.start_button = ttk.Button(action_frame, text="开始采集", command=self._start_acquisition)
        self.start_button.grid(row=0, column=1, padx=4)

        self.stop_button = ttk.Button(action_frame, text="结束采集", command=self._stop_acquisition, state="disabled")
        self.stop_button.grid(row=0, column=2, padx=4)

        self.save_button = ttk.Button(action_frame, text="保存 CSV", command=self._save_csv, state="disabled")
        self.save_button.grid(row=0, column=3, padx=4)

        ttk.Label(action_frame, textvariable=self.status_var).grid(row=0, column=4, padx=12, sticky="w")

        plot_frame = ttk.Frame(self, padding=(12, 0, 12, 12))
        plot_frame.grid(row=1, column=0, sticky="nsew")
        plot_frame.columnconfigure(0, weight=1)
        plot_frame.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(plot_frame, bg="#ffffff", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _event: self._draw_plot())

        info_frame = ttk.Frame(self, padding=(12, 0, 12, 12))
        info_frame.grid(row=2, column=0, sticky="ew")
        ttk.Label(info_frame, textvariable=self.summary_var).grid(row=0, column=0, sticky="w")

    def _build_channel_mask(self) -> int:
        """把勾选的通道转换成设备需要的位掩码。"""
        mask = 0
        for name, bit in CHANNEL_ORDER:
            if self.channel_vars[name].get():
                mask |= bit
        return mask

    def _collect_settings(self) -> DeviceSettings:
        """从界面控件里读取一组合法参数。"""
        device_ip = validate_ipv4_address(self.device_var.get().strip() or DEFAULT_IP, "设备 IP")
        local_ip = validate_ipv4_address(self.host_ip_var.get().strip(), "本机 IP")

        try:
            port = int(self.port_var.get().strip())
        except ValueError as exc:
            raise ValueError("端口必须是数字。") from exc

        if port <= 0 or port > 65535:
            raise ValueError("端口必须在 1 到 65535 之间。")

        try:
            local_port = int(self.host_port_var.get().strip())
        except ValueError as exc:
            raise ValueError("本机端口必须是数字。") from exc

        if local_port <= 0 or local_port > 65535:
            raise ValueError("本机端口必须在 1 到 65535 之间。")

        channel_mask = self._build_channel_mask()
        if channel_mask == 0:
            raise ValueError("至少要选择一个采集通道。")

        return DeviceSettings(
            local_ip=local_ip,
            local_port=local_port,
            ip=device_ip,
            port=port,
            sample_rate_label=self.sample_rate_var.get(),
            range_label=self.range_var.get(),
            channel_mask=channel_mask,
        )

    def _set_controls_for_running(self, running: bool) -> None:
        """按采集状态切换界面按钮。"""
        state = "disabled" if running else "normal"
        readonly = "disabled" if running else "readonly"

        self.device_combo.configure(state=state)
        self.port_entry.configure(state=state)
        self.host_ip_combo.configure(state=state)
        self.host_port_entry.configure(state=state)
        self.sample_rate_combo.configure(state=readonly)
        self.range_combo.configure(state=readonly)
        self.search_button.configure(state="disabled" if running else "normal")
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")
        self.save_button.configure(state="disabled" if running or self.sample_count == 0 else "normal")

    def _start_search(self) -> None:
        """启动后台设备搜索。"""
        try:
            port = int(self.port_var.get().strip())
        except ValueError:
            messagebox.showerror("参数错误", "端口必须是数字。")
            return

        try:
            local_ip = validate_ipv4_address(self.host_ip_var.get().strip(), "本机 IP")
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        try:
            host_port = int(self.host_port_var.get().strip())
        except ValueError:
            messagebox.showerror("参数错误", "本机端口必须是数字。")
            return

        if host_port <= 0 or host_port > 65535:
            messagebox.showerror("参数错误", "本机端口必须在 1 到 65535 之间。")
            return

        self.status_var.set(f"正在通过 {local_ip}:{host_port} 搜索设备...")
        self.search_button.configure(state="disabled")
        self.search_worker = SearchWorker(
            port=port,
            preferred_ip=self.device_var.get().strip(),
            local_ip=local_ip,
            host_port=host_port,
            event_queue=self.event_queue,
        )
        self.search_worker.start()

    def _reset_capture_state(self) -> None:
        """清空上一轮采集留下的数据。"""
        self.packet_count = 0
        self.sample_count = 0
        self.active_channels = []
        self.current_settings = None
        self.summary_var.set("尚未开始采集")

        for channel_name in self.captured_data:
            self.captured_data[channel_name].clear()
            self.packet_sample_counts[channel_name] = 0

        self._draw_plot()

    def _start_acquisition(self) -> None:
        """读取参数并启动后台采集。"""
        if self.acquisition_worker and self.acquisition_worker.is_alive():
            return

        try:
            settings = self._collect_settings()
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        self._reset_capture_state()
        self.current_settings = settings
        self.active_channels = settings.active_channels()
        self.status_var.set("正在采集...")
        self.summary_var.set(
            f"本机 {settings.local_ip}:{settings.local_port} -> 设备 {settings.ip}:{settings.port}，通道 {', '.join(self.active_channels)}，"
            f"采样率 {settings.sample_rate_label}，量程 {settings.range_label}"
        )
        self._set_controls_for_running(True)

        self.acquisition_worker = AcquisitionWorker(settings, self.event_queue)
        self.acquisition_worker.start()

    def _stop_acquisition(self) -> None:
        """通知后台线程结束采集。"""
        if self.acquisition_worker:
            self.acquisition_worker.stop()
        self.status_var.set("正在结束采集...")

    def _save_csv(self) -> None:
        """把当前采集到的数据写成 CSV 文件。"""
        if self.sample_count == 0 or not self.current_settings or not self.active_channels:
            messagebox.showinfo("没有数据", "当前还没有可保存的数据。")
            return

        default_name = time.strftime("SENT03_%Y%m%d_%H%M%S.csv")
        save_path = filedialog.asksaveasfilename(
            title="保存采集数据",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 文件", "*.csv")],
        )
        if not save_path:
            return

        try:
            with open(save_path, "w", encoding="utf-8", newline="") as csv_file:
                writer = csv.writer(csv_file)
                header = ["sample_index", "time_s"] + [f"{name}_V" for name in self.active_channels]
                writer.writerow(header)

                max_samples = max(len(self.captured_data[name]) for name in self.active_channels)
                for index in range(max_samples):
                    row = [index, f"{index / self.current_settings.sample_rate_hz():.9f}"]
                    for channel_name in self.active_channels:
                        channel_values = self.captured_data[channel_name]
                        row.append(
                            f"{channel_values[index]:.6f}"
                            if index < len(channel_values)
                            else ""
                        )
                    writer.writerow(row)
        except OSError as exc:
            messagebox.showerror("保存失败", f"写入 CSV 失败：{exc}")
            return

        self.status_var.set(f"已保存到 {save_path}")

    def _poll_events(self) -> None:
        """轮询后台线程发回来的消息。"""
        needs_redraw = False

        while True:
            try:
                event_name, payload = self.event_queue.get_nowait()
            except queue.Empty:
                break

            if event_name == "packet":
                self._handle_packet(payload)
                needs_redraw = True
            elif event_name == "local_ip_used":
                self._handle_local_ip_used(payload)
            elif event_name == "search_done":
                self._handle_search_done(payload)
            elif event_name == "error":
                self.status_var.set(str(payload))
                messagebox.showerror("运行错误", str(payload))
            elif event_name == "stopped":
                self._handle_stopped()

        if needs_redraw:
            self._draw_plot()

        self.after(QUEUE_POLL_MS, self._poll_events)

    def _handle_packet(self, channel_data: object) -> None:
        """把收到的一包数据合并到界面状态里。"""
        if not isinstance(channel_data, dict):
            return

        self.packet_count += 1

        for channel_name, values in channel_data.items():
            if channel_name not in self.captured_data:
                continue
            self.captured_data[channel_name].extend(values)
            self.packet_sample_counts[channel_name] = len(values)

        if self.active_channels:
            self.sample_count = len(self.captured_data[self.active_channels[0]])

        self.summary_var.set(
            f"已接收 {self.packet_count} 包，每通道约 {self.sample_count} 点，"
            f"单屏显示最近 {DISPLAY_PACKET_COUNT} 包，纵轴固定为 "
            f"{DISPLAY_MIN_VOLTAGE:.0f}-{DISPLAY_MAX_VOLTAGE:.0f}V"
        )

    def _handle_search_done(self, devices: object) -> None:
        """处理设备搜索完成后的界面更新。"""
        self.search_button.configure(state="normal")
        self.search_worker = None

        if not isinstance(devices, list):
            self.status_var.set("搜索完成，但结果不可用。")
            return

        values = list(self.device_combo.cget("values"))
        for device_ip in devices:
            if device_ip not in values:
                values.append(device_ip)

        if values:
            self.device_combo.configure(values=values)

        if devices:
            self.device_var.set(devices[0])
            self.status_var.set(f"搜索完成，找到 {len(devices)} 台设备。")
        else:
            self.status_var.set("搜索完成，未发现设备，可直接填写已知 IP 继续采集。")

    def _handle_local_ip_used(self, local_ip: object) -> None:
        """显示当前实际使用的本机网卡地址。"""
        if isinstance(local_ip, str) and local_ip:
            self.host_ip_var.set(local_ip)
            self.status_var.set(f"已连接，当前使用本机地址 {local_ip}")

    def _handle_stopped(self) -> None:
        """处理后台采集线程结束后的收尾动作。"""
        self.acquisition_worker = None
        self._set_controls_for_running(False)
        if "失败" not in self.status_var.get():
            self.status_var.set("采集已结束")
        self.save_button.configure(state="normal" if self.sample_count > 0 else "disabled")

    def _get_display_values(self, channel_name: str) -> list[float]:
        """返回当前通道单屏需要显示的数据。"""
        channel_values = self.captured_data[channel_name]
        packet_sample_count = self.packet_sample_counts.get(channel_name, 0)

        if packet_sample_count <= 0:
            return channel_values

        display_sample_count = packet_sample_count * DISPLAY_PACKET_COUNT
        if len(channel_values) <= display_sample_count:
            return channel_values

        return channel_values[-display_sample_count:]

    def _select_time_unit(self, duration_seconds: float) -> tuple[str, float]:
        """根据时间跨度选择更合适的显示单位。"""
        if duration_seconds >= 1.0:
            return "s", 1.0
        if duration_seconds >= 0.001:
            return "ms", 1000.0
        return "us", 1_000_000.0

    def _format_time_label(self, seconds: float, scale: float) -> str:
        """把秒数格式化为坐标轴标签。"""
        value = seconds * scale

        if value >= 100:
            return f"{value:.0f}"
        if value >= 10:
            return f"{value:.1f}"
        return f"{value:.2f}"

    def _draw_plot(self) -> None:
        """按照当前缓存数据重绘波形区域。"""
        width = max(self.canvas.winfo_width(), 640)
        height = max(self.canvas.winfo_height(), 420)
        left = 70
        right = width - 20
        top = 20
        bottom = height - 60

        self.canvas.delete("all")
        self.canvas.create_rectangle(0, 0, width, height, fill="#ffffff", outline="")

        for step in range(6):
            ratio = step / 5 if step < 5 else 1.0
            y = bottom - ratio * (bottom - top)
            self.canvas.create_line(left, y, right, y, fill="#dfe2e5")
            self.canvas.create_text(34, y, text=f"{step}V", fill="#586069")

        duration_seconds = 0.0
        time_unit = "s"
        time_scale = 1.0
        if self.current_settings and self.active_channels:
            reference_values = self._get_display_values(self.active_channels[0])
            if len(reference_values) >= 2:
                duration_seconds = (len(reference_values) - 1) / self.current_settings.sample_rate_hz()
            time_unit, time_scale = self._select_time_unit(duration_seconds)

        for step in range(11):
            x = left + step * (right - left) / 10
            self.canvas.create_line(x, top, x, bottom, fill="#f1f3f5")

            tick_seconds = duration_seconds * step / 10
            tick_label = self._format_time_label(tick_seconds, time_scale)
            self.canvas.create_text(x, bottom + 14, text=tick_label, fill="#586069")

        self.canvas.create_rectangle(left, top, right, bottom, outline="#24292e")
        self.canvas.create_text(
            width / 2,
            height - 18,
            text=f"时间 ({time_unit})",
            fill="#24292e",
        )

        for legend_index, channel_name in enumerate(self.active_channels):
            legend_x = left + legend_index * 120
            self.canvas.create_rectangle(
                legend_x,
                4,
                legend_x + 18,
                16,
                fill=CHANNEL_COLORS[channel_name],
                outline="",
            )
            self.canvas.create_text(
                legend_x + 48,
                10,
                text=channel_name,
                fill="#24292e",
            )

        for channel_name in self.active_channels:
            values = self._get_display_values(channel_name)
            if len(values) < 2:
                continue

            points: list[float] = []
            x_step = (right - left) / max(len(values) - 1, 1)

            for index, value in enumerate(values):
                clipped_value = min(max(value, DISPLAY_MIN_VOLTAGE), DISPLAY_MAX_VOLTAGE)
                x = left + index * x_step
                y_ratio = (clipped_value - DISPLAY_MIN_VOLTAGE) / (
                    DISPLAY_MAX_VOLTAGE - DISPLAY_MIN_VOLTAGE
                )
                y = bottom - y_ratio * (bottom - top)
                points.extend((x, y))

            if len(points) >= 4:
                self.canvas.create_line(
                    *points,
                    fill=CHANNEL_COLORS[channel_name],
                    width=2,
                    smooth=True,
                )

    def _on_close(self) -> None:
        """关闭窗口前先停止后台线程。"""
        if self.acquisition_worker:
            self.acquisition_worker.stop()
        self.destroy()


def main() -> None:
    """启动图形界面程序。"""
    app = Sent03App()
    app.mainloop()


if __name__ == "__main__":
    main()
