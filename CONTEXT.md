当前正在做什么：把采集卡 CSV 查看脚本改成 matplotlib 快速版。
上次停在哪个位置：`csv.py` 已重写为 matplotlib + numpy 版本，支持快速读取、通道勾选、手动范围输入和工具栏缩放。
近期的关键决定和原因：旧版 tkinter 自绘在大 CSV 上加载和刷新都偏慢；改用 numpy 读表、matplotlib 显示后，代码更短，缩放体验也更直接。
