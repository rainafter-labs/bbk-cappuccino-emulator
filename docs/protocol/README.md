# MT6235 Sidecar 二进制协议规范（v1）

<!-- SPDX-License-Identifier: MIT -->
本规范与 [v1 合成样本及清单](../../tests/fixtures/protocol/v1/)采用 [MIT 许可证](LICENSE)。复制时请保留版权及许可声明。编解码实现与样本生成器采用 GPL-2.0-only。

- **协议版本号**：`protocol_version = "1.0"`（`PROTOCOL_MAJOR = 1`，`PROTOCOL_MINOR = 0`）
- **实现真源**：[src/mtk6235/server/protocol.py](../../src/mtk6235/server/protocol.py)
- **金标样本**：[tests/fixtures/protocol/v1/](../../tests/fixtures/protocol/v1/)（由合成画面与合成音频生成，不含固件内容）

---

## 1. 版本语义与协商

协议版本采用 `"MAJOR.MINOR"` 字符串格式：

- **MAJOR**：线帧结构、消息编号或既有必填字段发生不兼容变更时递增。
- **MINOR**：仅向后兼容地新增消息类型或可选字段时递增；消费端遇到未知 `kind` 或新增字段时应按规范容错或告警而不崩溃。
- **协商流程**：
  1. 宿主机（desktop）建立 stdio 管道后**首条消息必须发送 `hello`**，携带 `{min_version, max_version, client?, capabilities?}`（如桌面壳声明 `protocol = "^1.0"` 即 `min_version="1.0", max_version="1.999"`）。
  2. sidecar 计算版本交集：仅当双方区间在 `MAJOR` 相同且覆盖 sidecar 当前 `(1, 0)` 版本时返回 `hello_ack`；否则立即返回 `error`（`code="incompatible_protocol"`）并以非零退出码终止进程。
  3. 协商成功前收到任何业务消息（如 `boot`、`key`），sidecar 显式返回 `error`（`code="not_negotiated"`）。

---

## 2. 传输通道与防污染约定

- **传输介质**：`stdin` / `stdout` 全双工二进制流。
- **stdout 隔离**：sidecar 启动后在任何业务输出前执行：
  1. 复制原始协议通道句柄 `os.dup(0)` 与 `os.dup(1)`；
  2. 执行 `os.dup2(2, 1)` 并把 `sys.stdout` 指向 `sys.stderr`，确保任何 `print(...)`、C 扩展日志与第三方库输出全部进入 `stderr`，绝不污染二进制协议帧；
  3. 在 Windows 平台对协议读/写文件描述符强制设置 `msvcrt.setmode(fd, os.O_BINARY)`，避免 `\n` ↔ `\r\n` 转换破坏二进制载荷。

---

## 3. 线帧格式与边界上限

所有多字节整数均采用 **网络字节序（Big-Endian）**：

```text
+---------------+------------+---------------+-------------------+
| len (u32 BE)  | kind (u8)  | seq (u32 BE)  | payload (bytes)   |
|   4 bytes     |   1 byte   |   4 bytes     |  len - 5 bytes    |
+---------------+------------+---------------+-------------------+
|<------------------------- 4 + len bytes ---------------------->|
```

- `len` 为帧头内 `kind`（1B）+ `seq`（4B）+ `payload` 的总字节数，因此 `len >= 5`。
- `seq` 为发送方单调递增序号（从 `1` 起），错误响应通过 `ref_seq` 关联触发请求的 `seq`。

### 3.1 严格边界与拒绝规则

任何编码或解码输入超出下表约束时，两端**必须显式拒绝（抛出 `ProtocolError` 或返回 `error` 帧）**，严禁静默截断或截包继续处理：

| 常量 | 数值 | 说明 |
| --- | --- | --- |
| `MIN_FRAME_LEN` | `5` | `kind(1) + seq(4)` 最小帧体长度 |
| `MAX_CONTROL_PAYLOAD_BYTES` | `1_048_576`（1 MiB） | 控制消息 MessagePack 载荷上限 |
| `MAX_AUDIO_PAYLOAD_BYTES` | `16_777_216`（16 MiB） | `audio_load` 音频载荷上限（含 33B 定长头） |
| `MAX_FRAME_PIXELS_BYTES` | `307_200`（`240 * 320 * 4`） | `frame` LCD 像素区上限；标准 RGB24 满帧为 `230_400` B，RGB565 为 `153_600` B |
| `MAX_CAMERA_PAYLOAD_BYTES` | `6_220_805`（`1920 * 1080 * 3 + 5`） | `camera_frame` 上限 |
| `MAX_SCREENSHOT_PAYLOAD_BYTES` | `4_194_304`（4 MiB） | `screenshot_data` 上限 |
| `MAX_WIRE_LEN` | `16_778_245`（`5 + 16 MiB + 1024`） | 单帧 `len` 绝对上限 |
| `MSGPACK_MAX_DEPTH` | `32` | 控制消息嵌套最大深度 |

---

## 4. 序列化与 GPL-2.0-only 合规说明

- **控制消息**：使用标准 **MessagePack** 映射表（`map<string, any>`）。
  - **许可证合规注记**：PyPI 上的 `msgpack` 包采用 **Apache-2.0** 单许可，与本仓库 `GPL-2.0-only` 存在许可证冲突风险；因此 Python sidecar 内置零依赖纯 Python 严格 MessagePack 编解码器（[src/mtk6235/server/_msgpack.py](../../src/mtk6235/server/_msgpack.py)）。其输出严格遵循 MessagePack 规范，与桌面壳 Rust 端 `rmp-serde`（MIT）及 TypeScript 端 `@msgpack/msgpack`（ISC）完全互通；未来若用 Rust 重写 sidecar 或切换 MIT/BSD 许可实现库时，线协议无需任何变动。
- **二进制载荷消息**（`frame`、`camera_frame`、`screenshot_data`、`audio_load`）：采用**定长大端二进制头 + 原始字节**，避免对大块像素/音频做额外编码拷贝。

---

## 5. 消息表

### 5.1 宿主机 → 模拟器（Host → Sidecar，`0x01`–`0x0C`）

| Kind | 名称 | 编码 | 载荷结构 / 字段 | 说明 |
| --- | --- | --- | --- | --- |
| `0x01` | `hello` | MsgPack | `{min_version: str, max_version: str, client?: str, capabilities?: list[str]}` | 协议版本与能力协商 |
| `0x02` | `boot` | MsgPack | `{firmware_dir?: str, config_path?: str, no_config?: bool, nand_img?: str, factory_archive?: str, factory_config_dir?: str, sd_img?: str, sd_dir?: str, sd_pack?: str, no_sd?: bool, virtual_sim?: bool, enable_net?: bool, https_proxy?: bool, skip_boot_anim?: bool, trace_mmio?: bool, slice_size?: int, audio_sink?: "protocol"\|"pygame"\|"none", camera_mode?: "external"\|"host"\|"synthetic"\|"none", camera_device?: str, soundfont?: str}` | 汇入 `load_config`（优先级 `默认值 < toml < MTK6235_* < boot`）并启动模拟器 |
| `0x03` | `key` | MsgPack | `{code: str, down: bool}` | 语义按键按下/松开（`KeypadDevice.press` / `release`） |
| `0x04` | `key_release_all` | MsgPack | `{}` | 窗口失焦时释放全部已按按键（`release_all`） |
| `0x05` | `run_control` | MsgPack | `{op: "pause"\|"resume"\|"reset"\|"speed", cold?: bool, speed?: float}` | 运行控制；`speed` 需为有限正数 |
| `0x06` | `sd` | MsgPack | `{op: "insert"\|"eject", dir?: str, image?: str}` | SD 卡冷切换目录或镜像配置，下次冷重启生效 |
| `0x07` | `camera_frame` | Binary | `>HHB`（`w`, `h`, `fmt`）+ `rgb24` | 仅当 `fmt=0 (rgb24)` 时合法，长度必须严格等于 `5 + w*h*3` |
| `0x08` | `power_env` | MsgPack | `{battery_pct?: int, charger?: bool, headset?: bool}` | 更新 VBAT/VCHARGER/PMU 充电检测与耳机路由 |
| `0x09` | `screenshot` | MsgPack | `{format?: "png"\|"rgb24"}` | 请求截取当前 LCD 帧 |
| `0x0A` | `shutdown` | MsgPack | `{}` | 优雅退出并刷盘虚拟磁盘 |
| `0x0B` | `audio_has_reply` | MsgPack | `{id: str, has: bool}` | 回复 sidecar 的 `audio_has` 缓存查询 |
| `0x0C` | `ping` | MsgPack | `{ts?: float}` | 心跳保活探测 |

### 5.2 模拟器 → 宿主机（Sidecar → Host，`0x81`–`0x97`）

| Kind | 名称 | 编码 | 载荷结构 / 字段 | 说明 |
| --- | --- | --- | --- | --- |
| `0x81` | `hello_ack` | MsgPack | `{protocol_version: str, package_version: str, capabilities: list[str]}` | 版本协商成功应答 |
| `0x82` | `ready` | MsgPack | `{firmware_dir: str, symbols_count: int, width: int, height: int, sd_mounted: bool, audio_sink: str, camera_mode: str}` | 虚拟机就绪并开始切片执行 |
| `0x83` | `stats` | MsgPack | `{speed: float, fps: float, tdma_ticks: int, total_steps: int, frame_count: int, paused: bool}` | 每秒周期发送的运行速率统计 |
| `0x84` | `log` | MsgPack | `{level: str, tag?: str, message: str}` | 结构化日志事件 |
| `0x85` | `error` | MsgPack | `{code: str, message: str, ref_seq?: int, fatal: bool}` | 非致命协议/状态/参数错误 |
| `0x86` | `fatal` | MsgPack | `{code: str, message: str, detail?: str}` | CPU/固件/运行期致命错误 |
| `0x87` | `milestone` | MsgPack | `{name: str, addr: int}` | 固件启动里程碑到达通知 |
| `0x88` | `frame` | Binary | `>HHHHB`（`w`, `h`, `roi_x`, `roi_y`, `fmt`）+ `pixels` | LCD 帧；`fmt=0` 为 `rgb24`（`w*h*3`），`fmt=1` 为 `rgb565`（`w*h*2`） |
| `0x89` | `camera_request` | MsgPack | `{active: bool, w: int, h: int}` | 固件相机开启/改变预览尺寸/关闭时触发 |
| `0x8A` | `storage` | MsgPack | `{sd_mounted: bool, sd_image: str\|null, pending_sd_image: str\|null, sd_dir?: str\|null, pending_sd_dir?: str\|null, requires_reset: bool}` | 当前及待生效 SD 目录/镜像状态 |
| `0x8B` | `device_state` | MsgPack | `{backlight: float, backlight_level: int, keypad_led: float, vibrator: bool}` | 背光（`0.0..1.0`）、键盘灯（`0.0..1.0`）、振动开关状态 |
| `0x8C` | `screenshot_data` | Binary | `>HHB`（`w`, `h`, `fmt`）+ `image_bytes` | 截图响应；`fmt=0` 为 `rgb24`，`fmt=1` 为 `png` |
| `0x8D` | `pong` | MsgPack | `{ts?: float}` | 心跳响应 |
| `0x8E` | `shutdown_ack` | MsgPack | `{flushed: bool}` | 确认 `machine.close()` 与虚拟磁盘刷盘已完成 |
| `0x90` | `audio_has` | MsgPack | `{id: str}` | 查询前端 LRU 缓存是否已存在指定 64 位 hex SHA-256 音频对象 |
| `0x91` | `audio_load` | Binary | `>32sB`（`digest32`, `fmt`）+ `audio_bytes` | WAV（完整 0、分块 1）或压缩音频原始文件（完整 2、分块 3），`id = digest32.hex()` |
| `0x92` | `audio_play` | MsgPack | `{ch: int, id: str, volume: float, loops: int, offset_ms: int}` | 在通道 `ch`（`0..7`）播放音频；`loops=-1` 无限循环，`0` 单次，`N>0` 额外重复 `N` 次 |
| `0x93` | `audio_pause` | MsgPack | `{ch: int}` | 暂停通道 `ch` |
| `0x94` | `audio_resume` | MsgPack | `{ch: int}` | 恢复通道 `ch` |
| `0x95` | `audio_stop` | MsgPack | `{ch: int}` | 停止通道 `ch` |
| `0x96` | `audio_volume` | MsgPack | `{ch: int, volume: float}` | 运行中调整通道 `ch` 音量（`0.0..1.0`） |
| `0x97` | `audio_route` | MsgPack | `{route: "speaker"\|"earpiece"\|"headset"}` | 切换前端音频输出路由 |

---

## 6. 状态机、冷启动瞬态与背压规则

### 6.1 状态机与冷启动瞬态（`not_booted`）

1. **`WAIT_HELLO`**：只接受 `hello`、`ping`、`shutdown`。收到其他命令返回 `error(code="not_negotiated")`。
2. **`WAIT_BOOT`**：只接受 `boot`、`ping`、`shutdown`。收到 `key`、`key_release_all`、`run_control`、`sd`、`camera_frame`、`power_env`、`screenshot`、`audio_has_reply` 一律**显式拒绝并返回 `error(code="not_booted", ref_seq=seq)`**（不静默丢弃，也不盲目缓存排队）。
3. **`RUNNING`**：所有运行期命令通过 `MachineRunner.enqueue(...)` 入队，**严格在指令切片边界执行**。重复收到 `boot` 返回 `error(code="already_booted")`。
4. **`SHUTDOWN` / `EOF`**：收到 `shutdown` 或检测到 `stdin` EOF（包括 IO 正在发送帧或音频时）立即停止切片循环，在 `finally` 中调用幂等的 `machine.close()` 刷盘虚拟 NAND/SD 磁盘并关闭网络/相机/音频后台资源，随后回复 `shutdown_ack{flushed: true}`（仅 `shutdown` 请求时）并干净退出。

### 6.2 背压规则

- **LCD `frame`**：允许覆盖丢帧，发送线程只保留最新一帧待发送的 `frame`（防止宿主机渲染慢于模拟输出时内存堆积）。
- **控制事件与音频指令**：`audio_*`、`ready`、`milestone`、`camera_request`、`storage`、`device_state`、`error`、`fatal`、`shutdown_ack` 走可靠有序队列，**绝不丢弃**。

### 6.3 音频时钟与进度同步约定

- 媒体播放进度始终以模拟器 **TDMA 时钟**（`4.6153846 ms/tick`）为准。
- 仅使用 `hello` 与 `hello_ack` 共同声明的能力。双方支持 `audio_encoded` 时，固件请求整曲播放的 MP3、MP2、AAC、M4A、WMA、AMR、AWB 文件按原始字节传输（`fmt=2`）。曲目识别仍由固件负责。未协商直传、指定时间片段、MIDI、iMelody 和合成音沿用模拟器侧 WAV 路径（`fmt=0`）。
- 直传时，Sidecar 在 `audio_load` 之后发送 `audio_has`，桌面端等待 Web Audio 解码完成才回复 `audio_has_reply`。命中后按原通道、音量和循环次数发送 `audio_play`。失败或 5 秒未收到确认时，Sidecar 使用原始数据解码为 WAV，以新摘要加载，避免重复播放。两端解码都失败时返回非致命错误 `audio_decode_failed`。重播已知曲目时先查询桌面缓存。
- 单帧数据上限为 16 MiB 减 33 B。双方支持 `audio_wav_chunks` 时，超过单帧的 WAV 使用 `fmt=1`，同时支持 `audio_encoded` 时压缩文件可使用 `fmt=3`。整首上限 128 MiB。超出协商上限的压缩文件走 WAV 回退，WAV 仍超限则返回非致命错误 `audio_too_large`，不发送播放指令。
- 分块的 `audio_bytes` 为 `>II`（完整文件字节数、从零开始的字节偏移）加原始分块。所有分块共用完整文件的 SHA-256，按偏移连续发送，每块数据长 16 MiB 减 41 B，尾块取剩余长度。同一连接同时只重组一个对象，收齐后才向音频引擎交付完整文件。拒绝越界、错序、截断和混用不同 ID 或格式的续块，连接结束时释放未完成的缓冲区。
- 固件侧钩子符号 `media_aud_get_progress_time` 与 `media_aud_set_progress_time` 分别对应 Python 侧 `AudioController.get_media_progress_ms` 与 `AudioController.set_media_progress_ms`（见 [src/mtk6235/hle/audio/controller.py](../../src/mtk6235/hle/audio/controller.py)）。
- `ProtocolSink` 仅转发播放控制指令与音频资源，不得绕开或篡改上述 TDMA 进度追踪逻辑；模拟器暂停时通过 `audio_pause` 同步前端，发生 seek 时由控制器与通道重放协同对齐。
