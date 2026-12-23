# Minecraft Xbox Controller MCP + House Builder

> AI 自主操控 Minecraft 建房子的完整工具链。  
> 基于虚拟 Xbox 手柄（ViGEmBus）+ 文件队列桥接 + XYZ 坐标脑模型。

---

## 文件总览

| 文件 | 作用 |
|---|---|
| `gamepad_bridge.py` | 在沙盒外持有虚拟手柄，处理所有物理输入 |
| `server.py` | MCP stdio 服务端，把 AI 工具调用转发给桥 |
| `telemetry.py` | 读取 Behavior Pack 写入的 ContentLog，获取实时坐标/视角/准星目标 |
| `behavior_pack/mc_telemetry_bp/` | 轻量 Minecraft Bedrock 脚本包（每 2 tick 输出 `yaw/pitch/xyz/hit`） |
| `agent_tools.py` | 命令行工具：截屏、聚焦/Resume、查看遥测、闭环转向、安装 BP |
| `house_builder.py` | **自主建房脚本**，支持闭环遥测建房与开环 XYZ 兜底 |
| `region_scan.py` | 解析 `#scan` 导出的 ContentLog，生成 `chunk_blocks.json`、`chunk_summary.txt` 与 AI 紧凑摘要 `chunk_digest.txt` |
| `behavior_pack/mc_region_scan_bp/` | Bedrock 区块扫描脚本包（聊天输入 `#scan` 输出 `MC_BLK`） |
| `start-gamepad-bridge.cmd` | 双击启动桥接进程 |
| `mcp-config.example.json` | MCP 服务端注册配置模板 |

---

## Behavior Pack 实时角度闭环（推荐开启）

启用 `mc_telemetry_bp` 后，脚本可以直接读取游戏内真实 `yaw / pitch / (x, y, z) / 准星方块`，彻底消除走路与转向累计误差：

1. 安装脚本包并开启 `content_log_file:1`（**请先退出游戏或重开世界后生效**）：
   ```bat
   python agent_tools.py install-bp --attach --enable-log
   ```
   也可在 Minecraft 里手动操作：世界设置 → **行为包（Behavior Packs）** 启用 **MC Telemetry Bridge**，并在全局设置 → **Creator** 打开 **Enable Content Log File**。
2. 进世界后检查是否收到实时数据：
   ```bat
   python agent_tools.py telemetry
   ```
3. 测试闭环转向正南（`0°` 水平）：
   ```bat
   python agent_tools.py lookto 0 0
   ```
4. 自动测量当前灵敏度和步速并跑一遍闭环回原点：
   ```bat
   python house_builder.py --calibrate
   ```

---

## 快速开始

### 1. 安装依赖
```bat
pip install vgamepad pillow
```
如果 pip 找不到 vgamepad，手动安装 `vendor/` 目录里附带的 `vgamepad-0.1.0.tar.gz`：
```bat
pip install vgamepad-0.1.0.tar.gz
```

### 2. 安装 ViGEmBus 驱动
下载安装：https://github.com/nefarius/ViGEmBus/releases  
安装后**重启电脑**。

### 3. 启动桥接
双击 `start-gamepad-bridge.cmd`，保持窗口开着。  
看到 `Minecraft gamepad bridge ready` 表示成功。

### 4. 注册 MCP 服务端（可选）
把 `mcp-config.example.json` 里的路径改成实际路径，注册到你的 MCP 客户端。

---

## 建房子（house_builder.py）

### XYZ 坐标脑模型

脚本在内存中维护完整的 3D 地图，不依赖游戏读坐标：

```
        North (-Z)
           ↑
           |
West (-X) ←P→ East (+X)
           |
           ↓
        South (+Z)

Y 轴 = 上 (+Y) / 下 (-Y)

面朝角度：
  0°  = South (+Z)
  90° = West  (-X)
  180°= North (-Z)
  270°= East  (+X)
```

每一步移动（前进、跳跃、转向）都更新 `PlayerState.pos` 和 `PlayerState.facing`，  
误差通过定期 `level_camera` 重锚定 pitch 来抑制。

### 镜头校准原理

| 参数 | 含义 | 默认值 |
|---|---|---|
| `MC_MS_PER_BLOCK` | 全速前进走 1 格所需毫秒数 | `220` ms |
| `MC_MS_PER_90` | 右摇杆全偏转转 90° 所需毫秒数 | `600` ms |
| `MC_SENSITIVITY` | 每毫秒转多少度（bridge 内部用） | `0.15` °/ms |
| `MC_RELEVEL_EVERY` | 每走 N 格自动重锚定 pitch | `8` 格 |
| `MC_ACTION_GAP` | 每个动作之间的安全间隔 | `120` ms |

> **为什么要用脉冲时间而不是绝对角度？**  
> Xbox 手柄没有编码器，只有模拟轴。转动量 = 轴偏转量 × 时间。  
> 我们固定用满偏（±32767），只变化时间，这样最稳定。

### pitch 重锚定机制（`level_camera`）

```
1. 右摇杆向下推满 → 保持 1200ms（确保从任意俯仰角都到达 -90° 地板物理极限）
2. 右摇杆向上推满 → 保持 up_ms（与 `MC_MS_PER_90` 同步，回到 0° 水平）
```

这消除了累积 pitch 漂移，每次都从已知状态重置。

---

## 校准步骤（推荐开启遥测后跑一次）

**1. 启动桥接，打开 Minecraft，站在一块平地上，面朝南（+Z 方向）**

**2. 运行校准：**
```bat
cd C:\Users\rueho\.gemini\antigravity\scratch\minecraft-gamepad-mcp
python house_builder.py --calibrate
```

有遥测时脚本会：
- 分别用**满偏 500ms** 与**半偏 700ms** 脉冲实测转速（摇杆曲线非线性，两档都要测）；
- 用 1000ms 前进脉冲实测步速；
- 闭环走回原点验证误差；
- 把结果写入项目根目录 `calibration.json`，**下次运行自动加载**，不用手动 set 环境变量。

没有遥测时退回开环 **4边 × 5格正方形** 校准，按下表手动调环境变量：

| 现象 | 调整 |
|---|---|
| 走过了（位置超出） | 减小 `MC_MS_PER_BLOCK`，如 `set MC_MS_PER_BLOCK=200` |
| 走不够（位置不足） | 增大 `MC_MS_PER_BLOCK`，如 `set MC_MS_PER_BLOCK=240` |
| 转向过头（>90°） | 减小 `MC_MS_PER_90`，如 `set MC_MS_PER_90=560` |
| 转向不够（<90°） | 增大 `MC_MS_PER_90`，如 `set MC_MS_PER_90=640` |

**3. 建造时的自动闭环（无需手动干预）：**
- 开工前先 `anchor_start()`：镜头水平 → 转到最近正方向 → 走到所在格中心，用**实时位置+镜头**锁定建造原点；
- 走位每轮按实时位置重瞄、在线修正步速；转向用双档偏转+在线测速，收敛不振荡；
- 放块前必须等准星射线确认命中锚点面才扣扳机，`hit=null` 或打错面绝不放块；
- 建造结束把在线自适应参数写回 `calibration.json`，越跑越准。

---

## 建房命令

### Dry Run（先看会做什么，不实际发送）
```bat
python house_builder.py --plan simple5x5 --dry-run
```

### 正式建造
```bat
python house_builder.py --plan simple5x5
```

### 可用方案

| Plan | 大小 | 描述 |
|---|---|---|
| `simple5x5` | 5×5×2 | 只建围墙，站在中心，正前方留门（30 块） |
| `simple7x7` | 7×7×4 | 大一点的房子 |
| `tower3x3` | 3×3×6 | 高塔 |
| `platform` | 5×5 | 只铺地板（测试用） |

### 指定起始朝向
```bat
python house_builder.py --plan simple5x5 --facing 180
```
`--facing 180` = 玩家面朝北，房子向北方延伸（推荐默认）。

---

## MCP 工具列表（server.py）

| 工具 | 参数 | 说明 |
|---|---|---|
| `move` | `x, y` ∈ [-1,1] | 左摇杆移动，用完记得 `neutral()` |
| `look` | `x, y` ∈ [-1,1], `duration_ms` | 右摇杆定时脉冲，自动归零 |
| `look_degrees` | `yaw, pitch` | 按角度转镜头（内部转换为脉冲） |
| `trigger` | `left, right` ∈ [0,1] | 扳机（放块 / 挖块） |
| `button` | `button, action, tap_ms` | 按键（A/B/X/Y/LB/RB/LS/RS/DPad…）|
| `combo` | `steps[]` | 多步宏，每步可设 delay_ms |
| `neutral` | — | 所有输入归零 |
| `level_camera` | — | 重锚定 pitch 到 0°（水平） |
| `pillar_up` | `count` | 跳跃+脚下放块，向上堆柱 |

### button 支持的按键名
`a`, `b`, `x`, `y`, `lb`, `rb`, `ls`, `rs`, `back`, `start`,  
`dpadup`, `dpaddown`, `dpadleft`, `dpadright`

### action 类型
- `tap` ：按下 → 等 tap_ms → 松开（推荐用于跳跃、单次放块）
- `press`：只按下（配合 `release` 使用，用于长按）
- `release`：只松开

---

## agent_tools.py 命令行用法

```bat
# 截图（裁剪到 Minecraft 窗口）
python agent_tools.py screen --out screen.png --crop

# 聚焦 Minecraft 窗口（可选自动等 1 秒并按 Resume Game）
python agent_tools.py focus
python agent_tools.py focus --resume

# 打开/切到 Minecraft，等 1 秒，然后按 Resume Game (Esc)
python agent_tools.py launch
python agent_tools.py resume --wait 1.0

# 发送手柄命令（原始 JSON）
python agent_tools.py pad look_degrees "{\"yaw\": 90, \"pitch\": 0}"

# 移动前进 0.5 秒
python agent_tools.py move 0 1 --duration 0.5

# 转向 90° 向右
python agent_tools.py look 90 0

# 按跳跃键
python agent_tools.py button a --action tap

# 检测十字准星是否对着目标（方块轮廓检测）
python agent_tools.py aimcheck --img screen.png
```

---

## 区块方块扫描（region_scan.py）

启用 `mc_region_scan_bp` 后，可在游戏内导出当前区块（或周围半径）的精确方块坐标与名称：

1. 安装行为包并挂载到最新世界（首次安装后请完全重启 Minecraft）：
   ```bat
   python region_scan.py install
   ```
2. 进世界后确认脚本已加载：
   ```bat
   python region_scan.py ready
   ```
3. 在游戏聊天框输入 `/scriptevent mc:scan`（稳定版 API 无需开启 Beta APIs；也支持 `full`、`2`、`y 10 80`、`full states`、`full all`，例如 `/scriptevent mc:scan full`）。若已开启 Beta APIs，也可直接输入 `#scan`。
4. 回到终端解析输出，生成 `chunk_blocks.json`、`chunk_summary.txt` 和面向 AI 的紧凑摘要 `chunk_digest.txt`（折叠地形层 + 3D 聚类 + 逐层 ASCII 俯视图）：
   ```bat
   python region_scan.py
   ```

---

## 常见问题

**Q: 桥接启动后报 ViGEmBus 错误**  
A: 确认 ViGEmBus 已安装并重启过电脑。在设备管理器里找 "Virtual Gamepad Emulation Bus"。

**Q: 建房过程中角色走偏了**  
A: 先运行 `--calibrate`，调整 `MC_MS_PER_BLOCK` 和 `MC_MS_PER_90`。  
也可以减小 `MC_RELEVEL_EVERY`（比如改为 4）让 pitch 重置更频繁。

**Q: 放块没放到正确位置**  
A: 检查游戏里背包是否有方块、是否是创造模式或生存模式持有方块。  
也可能是 pitch 漂移导致看错了方向，先运行 `python agent_tools.py pad level_camera "{}"` 重置。

**Q: 弹出 "Controller disconnected / Reconnect" 或 IDE "Remote reconnecting" 提示怎么办？**  
A: 
1. 如果是在 Minecraft 窗口看到手柄重连提示，通常是 `start-gamepad-bridge.cmd` 中途关闭或重启了（虚拟手柄被拔掉再插回）；保持桥接窗口一直开着即可。  
2. 如果是在编辑器右下角看到 `Remote reconnecting / Attempting to reconnect`，那是编辑器/后台服务短暂重连提示，与 Minecraft 控制器脚本本身无关；另外旧版桥接在 Windows 并发读写 `bridge-queue` 时偶发 `WinError 5` 导致超时，现已修复。

**Q: `MS_PER_90` 怎么和 `MC_SENSITIVITY` 的关系？**  
A: 两者互相对应。`MC_SENSITIVITY = 90 / MS_PER_90`。  
比如 `MS_PER_90=500` ↔ `MC_SENSITIVITY=0.18`。两者设一个就行，`house_builder.py` 用 `MS_PER_90`，`gamepad_bridge.py` 用 `MC_SENSITIVITY`。

---

## 给 AI 的操控指南

原则见 [AI_PROMPT.md](AI_PROMPT.md)：AI 用基础操作自己写程序。`house_builder.py` 里的全自动方案只供测试。

### 开始之前
1. 开着 `start-gamepad-bridge.cmd`。
2. 装好行为包并进入世界：`python agent_tools.py install-bp --attach --enable-log`，然后重启 Minecraft。
3. 手上拿着要放的方块。

### 首选工具（MCP）
这些工具会读游戏里的实时位置和准星，自动确认结果。

| 工具 | 参数 | 说明 |
|---|---|---|
| `get_position` | 无 | 当前位置、朝向、准星指着的方块 |
| `goto` | `x, z` | 直线走到该格中心；能跳 1 格，不会绕路 |
| `place_block` | `x, y, z` | 自动瞄准可贴放的面，对准后才放 |
| `place_blocks` | `blocks: [[x,y,z], ...]` | 按顺序放，一次最多 8 块 |

其他工具（`move`、`look`、`trigger`、`button` 等）是原始手柄输入，不带反馈，只在上面做不到时使用。

### Xbox 手柄全部可用输入
按键用 `button` 工具：`{"button": "a", "action": "tap"}`。`action` 可为 `tap`、`press`、`release`。
下表的游戏功能是基岩版默认键位，玩家改过设置的话以游戏内为准。

| 输入 | 工具写法 | 游戏内默认功能 |
|---|---|---|
| 左摇杆 | `move` `x, y` | 走动 |
| 右摇杆 | `look` `x, y, duration_ms` | 转镜头 |
| LT | `trigger` `left` | 放置 / 使用 |
| RT | `trigger` `right` | 攻击 / 挖掘 |
| A | `a` | 跳跃；创造模式上升 |
| B | `b` | 潜行；飞行时下降 |
| X | `x` | 合成 |
| Y | `y` | 物品栏 |
| LB / RB | `lb` / `rb` | 快捷栏左移 / 右移 |
| 按下左摇杆 | `ls` | 疾跑 |
| 按下右摇杆 | `rs` | 潜行 / 缓慢下降 |
| 十字键上 | `dpadup` | 切换视角 |
| 十字键下 | `dpaddown` | 丢弃物品 |
| 十字键左 | `dpadleft` | 表情 |
| 十字键右 | `dpadright` | 聊天 |
| 菜单键 | `start` | 打开游戏菜单 |
| 视图键 | `back` | 玩家列表 |

Xbox 西瓜键（Guide）不支持。`trigger` 和 `press` 会一直按住，用完要设回 0、`release` 或调用 `neutral`。组合动作用 `combo`。

### 键盘
本项目**没有**给 AI 的键盘操控接口。程序内部只会用 Esc 来恢复游戏，用户按 Esc 用于急停。AI 只用手柄输入。

### 坐标
`x` 东为正，`z` 南为正，`y` 向上。先调用 `get_position`，用返回的 `block=(x,y,z)` 推算目标。脚下地面是 `y-1`，地面上第一层方块是 `y`。

### 放置规则
- 目标必须挨着已有方块，约 4 格以内，视线不被挡住。
- 不能放在自己站的位置。
- 先放远处和角落，再放会挡住它们的方块；先下层后上层。

### 结果处理
每个工具返回文字。看到 `FAILED` 或 `STOPPED` 时先 `get_position`，换位置后再试，最多 2 次，仍失败就告诉用户。

### 自己写程序
放在 `my_scripts/` 文件夹，例如 `my_scripts/row.py`：

```python
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from agent_tools import arm_escape_abort
from smart import run
from telemetry import poll_telemetry

arm_escape_abort()                      # 按 Esc 立即停止
me = poll_telemetry(max_age_s=60.0)     # me.x, me.y, me.z, me.yaw, me.pitch, me.hit
if me is None:
    raise SystemExit("读不到遥测：确认已进入世界且没有暂停")
x, y, z = int(me.x // 1), int(me.y // 1), int(me.z // 1)

for dx in (-1, 0, 1):                   # 在南边 2 格处放一排
    result = run("place_block", {"x": x + dx, "y": y, "z": z + 2})
    print(result)
    if "FAILED" in result:
        break
```

运行：`python my_scripts/row.py`。单个动作也可以直接用命令行：`get_position`、`goto X Z`、`place_block X Y Z`（跟在 `python smart.py` 后面）。