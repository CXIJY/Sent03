"""这个文件用于读取采集卡导出的 CSV 文件并显示波形。

它基于 matplotlib 和 numpy 实现，
支持选择文件、勾选通道、输入时间/电压范围放大，
也支持使用 matplotlib 工具栏直接缩放和平移。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import math
import sys
import tkinter as tk
from tkinter import filedialog


MISSING_DEPENDENCY: Exception | None = None

try:
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.widgets import Button, CheckButtons, TextBox
    import numpy as np
except ImportError as exc:  # pragma: no cover - 依赖缺失时只在运行期提示
    MISSING_DEPENDENCY = exc
    plt = None
    font_manager = None
    Button = None
    CheckButtons = None
    TextBox = None
    np = None


MAX_DISPLAY_POINTS = 20000
CHANNEL_COLORS = [
    "#d73a49",
    "#0366d6",
    "#22863a",
    "#b08800",
    "#6f42c1",
    "#d63384",
]


@dataclass
class CsvData:
    """这个结构保存 CSV 文件中的时间轴和通道数据。"""

    file_path: str
    time_values: list
    channel_values: dict

    def channel_names(self) -> list[str]:
        """返回电压通道名称列表。"""
        return list(self.channel_values.keys())

    def sample_count(self) -> int:
        """返回总采样点数。"""
        return int(self.time_values.size)


def ensure_dependencies() -> None:
    """检查 matplotlib 和 numpy 是否可用。"""
    if MISSING_DEPENDENCY is None:
        return

    raise RuntimeError(
        "当前 Python 环境缺少 matplotlib 或 numpy。"
        " 请先在运行这个脚本的环境里安装它们。"
    ) from MISSING_DEPENDENCY


def configure_matplotlib_fonts() -> None:
    """为绘图窗口优先选择可显示中文的字体。"""
    candidate_fonts = [
        "Microsoft YaHei",
        "Microsoft JhengHei",
        "SimHei",
        "Noto Sans CJK SC",
        "Source Han Sans SC",
        "WenQuanYi Zen Hei",
        "Arial Unicode MS",
    ]

    available_font_names = {
        font.name
        for font in font_manager.fontManager.ttflist
    }
    selected_fonts = [font_name for font_name in candidate_fonts if font_name in available_font_names]
    if not selected_fonts:
        selected_fonts = ["DejaVu Sans"]

    plt.rcParams["font.sans-serif"] = selected_fonts + ["DejaVu Sans"]
    plt.rcParams["font.family"] = "sans-serif"
    plt.rcParams["axes.unicode_minus"] = False


def choose_csv_file() -> str:
    """弹出文件选择框并返回 CSV 路径。"""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    selected_file = filedialog.askopenfilename(
        title="选择采集卡导出的 CSV 文件",
        filetypes=[("CSV 文件", "*.csv")],
    )
    root.destroy()
    return selected_file


def find_time_column(header_names: list[str]) -> str:
    """优先查找时间列。"""
    if "time_s" in header_names:
        return "time_s"
    if "sample_index" in header_names:
        return "sample_index"
    raise ValueError("CSV 文件缺少 time_s 或 sample_index 列。")


def find_channel_columns(header_names: list[str]) -> list[str]:
    """查找所有电压通道列。"""
    channel_names = [name for name in header_names if name.endswith("_V")]
    if not channel_names:
        raise ValueError("CSV 文件中没有找到 *_V 格式的电压通道列。")
    return channel_names


def load_csv_data(file_path: Path) -> CsvData:
    """使用 numpy 快速读取 CSV 数据。"""
    header_line = file_path.read_text(encoding="utf-8-sig").splitlines()[0]
    header_names = [item.strip() for item in header_line.split(",")]

    time_column = find_time_column(header_names)
    channel_names = find_channel_columns(header_names)

    column_index_map = {name: index for index, name in enumerate(header_names)}
    use_columns = [column_index_map[time_column]] + [column_index_map[name] for name in channel_names]

    numeric_data = np.loadtxt(
        file_path,
        delimiter=",",
        skiprows=1,
        usecols=use_columns,
        dtype=np.float64,
        ndmin=2,
    )

    if numeric_data.size == 0:
        raise ValueError("CSV 文件里没有有效数据。")

    time_values = numeric_data[:, 0]
    channel_values = {
        channel_name: numeric_data[:, index + 1]
        for index, channel_name in enumerate(channel_names)
    }

    return CsvData(
        file_path=file_path,
        time_values=time_values,
        channel_values=channel_values,
    )


class CsvPlotApp:
    """这个类负责 CSV 读取后的绘图和交互。"""

    def __init__(self, data: CsvData) -> None:
        """初始化图形界面和状态。"""
        self.data = data
        self.visible_channels = {
            channel_name: True
            for channel_name in self.data.channel_names()
        }
        self.channel_colors = {
            channel_name: CHANNEL_COLORS[index % len(CHANNEL_COLORS)]
            for index, channel_name in enumerate(self.data.channel_names())
        }

        self.manual_y_range: tuple[float, float] | None = None
        self.updating_view = False

        self.figure, self.axis = plt.subplots(figsize=(13.5, 8))
        self.figure.canvas.manager.set_window_title("采集卡 CSV 波形查看器")
        self.figure.subplots_adjust(left=0.08, right=0.76, bottom=0.18, top=0.9)

        self.lines = {
            channel_name: self.axis.plot(
                [],
                [],
                color=self.channel_colors[channel_name],
                linewidth=1.0,
                label=channel_name,
            )[0]
            for channel_name in self.data.channel_names()
        }

        self._build_widgets()
        self._bind_events()
        self._reset_view()

    def _build_widgets(self) -> None:
        """创建右侧控制区。"""
        self.figure.suptitle(self.data.file_path.name, fontsize=13)
        self.axis.set_xlabel("时间 (s)")
        self.axis.set_ylabel("电压 (V)")
        self.axis.grid(True, linestyle="--", linewidth=0.5, alpha=0.45)

        summary_text = (
            f"采样点数：{self.data.sample_count()}    "
            f"通道数：{len(self.data.channel_names())}    "
            f"时间范围：{self.data.time_values[0]:.6f}s ~ {self.data.time_values[-1]:.6f}s"
        )
        self.figure.text(0.08, 0.94, summary_text, fontsize=10)
        self.figure.text(
            0.08,
            0.03,
            "可直接使用工具栏缩放/平移，也可在右侧输入时间与电压范围后点击应用。",
            fontsize=9,
        )

        checkbox_axis = self.figure.add_axes([0.79, 0.58, 0.18, 0.25])
        checkbox_axis.set_title("显示通道", fontsize=10)
        self.check_buttons = CheckButtons(
            checkbox_axis,
            self.data.channel_names(),
            [True] * len(self.data.channel_names()),
        )

        for label, channel_name in zip(self.check_buttons.labels, self.data.channel_names()):
            label.set_color(self.channel_colors[channel_name])

        x_start_axis = self.figure.add_axes([0.83, 0.47, 0.14, 0.045])
        x_end_axis = self.figure.add_axes([0.83, 0.41, 0.14, 0.045])
        y_min_axis = self.figure.add_axes([0.83, 0.35, 0.14, 0.045])
        y_max_axis = self.figure.add_axes([0.83, 0.29, 0.14, 0.045])

        self.x_start_box = TextBox(x_start_axis, "开始时间")
        self.x_end_box = TextBox(x_end_axis, "结束时间")
        self.y_min_box = TextBox(y_min_axis, "最小电压")
        self.y_max_box = TextBox(y_max_axis, "最大电压")

        apply_axis = self.figure.add_axes([0.79, 0.21, 0.085, 0.05])
        reset_axis = self.figure.add_axes([0.885, 0.21, 0.085, 0.05])
        self.apply_button = Button(apply_axis, "应用范围")
        self.reset_button = Button(reset_axis, "重置范围")

    def _bind_events(self) -> None:
        """绑定交互事件。"""
        self.check_buttons.on_clicked(self._toggle_channel)
        self.apply_button.on_clicked(self._apply_manual_range)
        self.reset_button.on_clicked(self._reset_view)
        self.axis.callbacks.connect("xlim_changed", self._on_axis_limits_changed)

    def _selected_channels(self) -> list[str]:
        """返回当前启用的通道列表。"""
        return [
            channel_name
            for channel_name, visible in self.visible_channels.items()
            if visible
        ]

    def _visible_slice(self, x_min: float, x_max: float) -> slice:
        """根据时间范围计算数据切片。"""
        start_index = int(np.searchsorted(self.data.time_values, x_min, side="left"))
        end_index = int(np.searchsorted(self.data.time_values, x_max, side="right"))

        if end_index <= start_index:
            end_index = min(start_index + 1, self.data.sample_count())

        return slice(start_index, end_index)

    def _downsample_indices(self, data_slice: slice) -> slice:
        """按当前显示点数上限做抽样。"""
        point_count = data_slice.stop - data_slice.start
        if point_count <= MAX_DISPLAY_POINTS:
            return slice(data_slice.start, data_slice.stop, 1)

        step = max(1, math.ceil(point_count / MAX_DISPLAY_POINTS))
        return slice(data_slice.start, data_slice.stop, step)

    def _compute_y_range(
        self,
        selected_channels: list[str],
        data_slice: slice,
    ) -> tuple[float, float]:
        """根据当前时间范围计算纵轴范围。"""
        y_min = None
        y_max = None

        for channel_name in selected_channels:
            channel_values = self.data.channel_values[channel_name][data_slice]
            if channel_values.size == 0:
                continue

            channel_min = float(channel_values.min())
            channel_max = float(channel_values.max())
            y_min = channel_min if y_min is None else min(y_min, channel_min)
            y_max = channel_max if y_max is None else max(y_max, channel_max)

        if y_min is None or y_max is None:
            return -1.0, 1.0

        if y_min == y_max:
            padding = 1.0 if y_min == 0 else abs(y_min) * 0.1
            return y_min - padding, y_max + padding

        padding = (y_max - y_min) * 0.05
        return y_min - padding, y_max + padding

    def _set_textboxes(
        self,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
    ) -> None:
        """把当前显示范围写回输入框。"""
        self.x_start_box.set_val(f"{x_min:.9f}")
        self.x_end_box.set_val(f"{x_max:.9f}")
        self.y_min_box.set_val(f"{y_min:.6f}")
        self.y_max_box.set_val(f"{y_max:.6f}")

    def _refresh_plot(
        self,
        x_min: float,
        x_max: float,
        keep_manual_y: bool,
    ) -> None:
        """刷新当前显示范围内的波形。"""
        selected_channels = self._selected_channels()
        if not selected_channels:
            return

        data_slice = self._visible_slice(x_min, x_max)
        display_slice = self._downsample_indices(data_slice)

        for channel_name, line in self.lines.items():
            if not self.visible_channels[channel_name]:
                line.set_visible(False)
                continue

            line.set_visible(True)
            line.set_data(
                self.data.time_values[display_slice],
                self.data.channel_values[channel_name][display_slice],
            )

        if keep_manual_y and self.manual_y_range is not None:
            y_min, y_max = self.manual_y_range
        else:
            y_min, y_max = self._compute_y_range(selected_channels, data_slice)

        self.updating_view = True
        self.axis.set_xlim(x_min, x_max)
        self.axis.set_ylim(y_min, y_max)
        self.updating_view = False

        self._set_textboxes(x_min, x_max, y_min, y_max)
        self.axis.legend(loc="upper right")
        self.figure.canvas.draw_idle()

    def _reset_view(self, _event=None) -> None:
        """恢复到整段数据范围。"""
        self.manual_y_range = None
        self._refresh_plot(
            float(self.data.time_values[0]),
            float(self.data.time_values[-1]),
            keep_manual_y=False,
        )

    def _apply_manual_range(self, _event=None) -> None:
        """按输入框内容应用显示范围。"""
        selected_channels = self._selected_channels()
        if not selected_channels:
            return

        try:
            x_min = float(self.x_start_box.text)
            x_max = float(self.x_end_box.text)
        except ValueError:
            print("大王，时间范围必须是数字。")
            return

        if x_min >= x_max:
            print("大王，结束时间必须大于开始时间。")
            return

        y_texts = (self.y_min_box.text.strip(), self.y_max_box.text.strip())
        if y_texts[0] and y_texts[1]:
            try:
                y_min = float(y_texts[0])
                y_max = float(y_texts[1])
            except ValueError:
                print("大王，电压范围必须是数字。")
                return

            if y_min >= y_max:
                print("大王，最大电压必须大于最小电压。")
                return

            self.manual_y_range = (y_min, y_max)
            self._refresh_plot(x_min, x_max, keep_manual_y=True)
            return

        self.manual_y_range = None
        self._refresh_plot(x_min, x_max, keep_manual_y=False)

    def _toggle_channel(self, channel_name: str) -> None:
        """切换通道显示状态。"""
        self.visible_channels[channel_name] = not self.visible_channels[channel_name]
        if not self._selected_channels():
            self.visible_channels[channel_name] = True
            return

        x_min, x_max = self.axis.get_xlim()
        self._refresh_plot(float(x_min), float(x_max), keep_manual_y=self.manual_y_range is not None)

    def _on_axis_limits_changed(self, axis) -> None:
        """响应工具栏缩放后的横轴变化。"""
        if self.updating_view or axis is not self.axis:
            return

        selected_channels = self._selected_channels()
        if not selected_channels:
            return

        x_min, x_max = axis.get_xlim()
        self._refresh_plot(float(x_min), float(x_max), keep_manual_y=self.manual_y_range is not None)

    def show(self) -> None:
        """显示图形窗口。"""
        plt.show()


def main() -> None:
    """启动 CSV 波形查看器。"""
    ensure_dependencies()
    configure_matplotlib_fonts()

    file_text = sys.argv[1] if len(sys.argv) > 1 else ""
    if not file_text:
        file_text = choose_csv_file()

    if not file_text:
        return

    file_path = Path(file_text)
    if not file_path.exists():
        raise FileNotFoundError(f"找不到文件：{file_path}")

    csv_data = load_csv_data(file_path)
    app = CsvPlotApp(csv_data)
    app.show()


if __name__ == "__main__":
    main()
