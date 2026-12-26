# Wiki Link Anywhere

全局键盘监听 + 悬浮选择弹窗（Linux / X11）。

在**任意应用**中连续输入触发串（默认 `[[`），弹出置顶悬浮列表；选中一项后自动删除已输入的触发串，并把对应文本粘贴到原光标处（支持中文）。适合 Obsidian 双链补全、常用短语/snippet 快速输入等场景。

## 功能

- 全局监听触发串（pynput，不拦截正常输入）
- 悬浮列表：关键字实时过滤（支持多关键词、**中文输入法**）
- `↑↓` / `Tab` 移动选择，`Enter` / 单击 / 双击确认，`Esc` 或点击别处取消
- 确认后：还原焦点 → 退格删除触发串 → 剪贴板粘贴所选文本 → 恢复原剪贴板
- 弹窗位置优先跟随**文本光标**（AT-SPI，终端/GTK 应用精确到像素），拿不到时回退到鼠标旁
- 条目两种来源，均支持运行中热更新：
  1. YAML `items` 静态配置
  2. `watch` 目录：watchdog 监听文件增删改，正则匹配文件名生成条目
- 自动识别终端目标，粘贴键切换为 `Ctrl+Shift+V`（VTE 终端的 `Ctrl+V` 是 quoted-insert）

## 中文输入

弹窗默认由系统 Python 的 **GTK3 辅助进程**（`gtk_popup.py`）渲染，原生接入
fcitx 输入法，可以直接用拼音/五笔打中文过滤（已实测五笔输入"语音"→过滤→回车插入全链路）。

- 需要系统 `/usr/bin/python3` 带 GTK3 绑定（`sudo apt install python3-gi gir1.2-gtk-3.0`，Ubuntu 桌面一般自带）
- GTK 不可用时自动回退到 Tk 弹窗（仅支持英文/ASCII 过滤）
- 若你的桌面 gtk-im-module 被设置为 ibus，辅助进程会自动强制改回 fcitx

## 依赖

```bash
pip install -r requirements.txt   # pynput PyYAML watchdog python-xlib
```

另需 `tkinter`（conda 环境自带；系统 python 可 `sudo apt install python3-tk`）。

光标跟随（可选，`position: caret`）依赖系统 Python 的 AT-SPI 绑定：

```bash
/usr/bin/python3 -c "import gi, pyatspi"   # 能跑通即可，无需额外安装
# 缺失时: sudo apt install python3-gi gir1.2-atspi-2.0
```

不可用时自动回退到鼠标位置定位，其余功能不受影响。

## 使用

Windows 原生运行：

```powershell
python -m pip install PyYAML pynput watchdog comtypes
python keypopup.py
```

在支持 Windows UI Automation 文本光标接口的编辑器里输入 `[[`，
然后继续在原编辑器中输入。弹窗会按光标前最近一个 `[[` 后的文字实时筛选，
单击条目即可替换从 `[[` 到光标的整段文字。按 Esc、切换窗口或离开这段查询可关闭弹窗。
Windows 在 `position: caret` 时优先把弹窗放在文本光标旁，取不到坐标时跟随鼠标。
如果编辑器无法提供光标前的文本，`[[` 仍会打开弹窗。此时在弹窗的输入框里筛选，
确认后返回原窗口并替换触发串 `[[`。

Windows 的 `window_mode` 默认为 `blacklist`，只禁用 `exclude_windows` 中匹配的窗口。
设为 `whitelist` 后，仅启用 `include_windows` 中匹配的窗口。两种列表格式相同。

窗口规则支持按 `process`（可执行文件名）、`title`
（窗口标题正则）和 `focus` 匹配。每条规则中填写的条件都必须匹配，
`focus` 可对焦点控件的 `name`、`automation_id`、`class_name` 和
`control_type` 使用正则。配置保存后自动加载。如果弹窗正打开，关闭后生效。
可用 `ancestors` 指定一个或多个父级控件，字段和 `focus` 相同。
多个父级按由近到远的顺序匹配，中间可以隔着其他控件。同一项里的字段必须匹配同一个父级。

将焦点放到要排除的输入框，按 **Ctrl+Alt+Shift+F8**，即可复制一条包含进程名和
焦点控件字段的 YAML 规则。把它缩进两格，粘贴到当前模式对应的列表下。
复制结果末尾的注释列出了父级路径。保留有辨识度的父级项，再取消 `ancestors`
及所选项的注释。可删掉会随着标签页或文档变化的字段。
要从排除整个应用改为排除部分控件，删除原先仅匹配该进程的规则。
复制的是当前字段的精确匹配。若名称包含会变化的文档名，可按需调整 `name` 正则。
可在 `copy_rule_hotkey` 中更改快捷键，例如 `'<ctrl>+<alt>+<f9>'`，或设为
`null` 禁用。组合键请使用修饰键加一个普通键或功能键。

运行 `python windows_text.py` 可诊断 Cursor 的焦点控件。切换控件时，
脚本输出焦点控件及其父级标识，按 Ctrl+C 退出。

```bash
python3 keypopup.py                          # 默认读同目录 config.yaml
python3 keypopup.py --config /path/to.yaml   # 指定配置
```

后台运行 / 停止：

```bash
nohup python3 keypopup.py > /tmp/keypopup.log 2>&1 &
pkill -f keypopup.py
```

启动后在任意窗口输入 `[[` 试试。前台运行时 `Ctrl+C` 退出。

## 配置（config.yaml）

```yaml
trigger: "[["          # 触发串
interval: 1.5          # 触发串内相邻按键的最大间隔（秒）
position: caret        # caret: 优先跟随文本光标，失败回退鼠标; mouse: 只用鼠标位置
paste_keys: [ctrl, v]  # 粘贴快捷键（终端目标会自动加 shift）
font_size: 13
max_visible: 10        # 列表可见行数
max_results: 10        # 过滤后最多列出几条（上千文件时限制渲染量）

# 1) 静态条目：字符串，或 {label: 显示文本, insert: 实际插入文本}
items:
  - "[[语音链路]]"
  - label: "TODO（今天）"
    insert: "- [ ] TODO 📅 2026-12-23"

# 2) 监听目录：正则对文件名 search
watch:
  - dir: ~/notebook/gitlab/zpyaudio/context/docs
    pattern: '^(.+)\.md$'        # 取第 1 个捕获组作为条目文本
    insert_template: "[[{text}]]" # {text} 占位符
    recursive: false
  - dir: ~/notebook
    pattern: '\.md$'
    group: 0                     # 可选：指定捕获组编号；无捕获组时取去扩展名的文件名
    recursive: true
```

说明：

- 条目按 `insert` 文本去重；watch 目录内最近修改的文件排前面
- 文件名唯一时，候选继续使用正则提取的名称，例如 `[[converter.html]]`。同名候选改用相对各自监听目录的路径，例如 `[[docs/index.html]]`。相对路径也冲突时使用绝对路径。
- 过滤仍在全部条目里进行，界面最多只列出 `max_results`（默认 10）条；继续输入可缩小范围
- 修改 YAML、目录内文件增删改，都会在下次触发时自动刷新，无需重启
- 隐藏文件/目录（`.` 开头）自动跳过

## 文件说明

| 文件 | 作用 |
|---|---|
| `keypopup.py` | 主程序：键盘监听、弹窗调度、XTEST 按键注入、剪贴板粘贴 |
| `gtk_popup.py` | GTK3 弹窗辅助进程（系统 python3 运行，支持 fcitx 中文输入；行协议与主程序通信） |
| `caret_helper.py` | AT-SPI 光标定位辅助进程（由主程序自动用 `/usr/bin/python3` 拉起，事件驱动缓存，毫秒级响应） |
| `config.yaml` | 默认配置 |
| `requirements.txt` | Python 依赖 |

## 已知限制

- 仅支持 **X11** 会话；Wayland 下全局监听/按键注入不可用
- Electron 应用（Cursor、Obsidian、VSCode 等）默认不暴露无障碍接口，弹窗出现在鼠标旁而非光标旁；如需跟随光标，用 `--force-renderer-accessibility` 参数启动该应用
- 触发串 `[[` 需在输入法英文状态下输入（中文模式下可能被输入法截获）；弹窗内的过滤输入则完全支持中文输入法
- 粘贴依赖目标应用支持 `Ctrl+V`（或配置 `paste_keys`）；粘贴后约 0.8s 恢复原剪贴板内容
