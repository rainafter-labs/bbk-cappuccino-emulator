# BBK i518B（MT6235B）外设扩展与即时存档逆向研究报告（E10）

> 对应工作项：E10（SD 热插拔、耳机检测、即时存档 / 读档可行性与架构设计）
> 核对范围：本地 BBK i518B 固件（MAUI / Nucleus RTOS）符号表、固件反汇编及 `src/mtk6235/` 模拟器实现。本文为纯研究与设计文档，不附带固件二进制内容。

---

## 一、TF / SD 卡运行期热插拔可行性

### 1.1 固件与实机现状

- **实机物理限制**：BBK i518B 滑盖机的 TF 卡槽位于机身内部电池仓下方，必须拆下后盖与电池才能插拔存储卡（与 `bbk-cappuccino-blender` 实拍图确认一致）。
- **固件层在位检测**：
  - `MSDC_Check_Card_Present @ 0x000fce70 (T)` 在本机型固件中为无条件返回在位的短函数（实机不支持带电外部弹出，固件直接假定在位）。
  - 通用 MTK MSDC / RTFiles-32 路径仍保留在符号表中：
    - `MSDC_HISR_Entry @ 0x000fd5e8 (T)`：读取 MSDC 控制器中断/卡槽状态寄存器（`0x81110008`、`0x81110010`），更新全局结构 `gMSDC_Handle @ 0xf0508074` 偏移 `+41/+42/+43`（`is_initialized`、`mIsPresent` 等状态字段）。
    - `MSDC_GetCardStatus @ 0x000fd564 (T)` 与 `MSDC_GetMediaChanged @ 0x000fd5bc (T)`。
    - RTFiles-32 文件系统驱动切换入口：`FS_CloseMSDC @ 0x000660f4 (T)`、`FS_TestMSDC @ 0x00068214 (T)` 以及 `_SD_DRV_MEDIA_CHANGED @ 0x001041b0`。
- **当前模拟器实现**（[src/mtk6235/hle/storage_fdm5.py](../../src/mtk6235/hle/storage_fdm5.py)）：
  - 在 `MountDevice` 挂载阶段通过 `install_sd_card_hooks` 接入虚拟 `VirtualBlockDisk`（`mmap` 支持），并打桩将 `MSDC_GetCardStatus`、`MSDC_GetMediaChanged`、`SD_MediaChanged` 返回 `0`、`MSDC_Initialize` 短路返回。
  - sidecar 协议（[docs/protocol/README.md](../protocol/README.md)）已支持 `sd(insert/eject)` + `storage(requires_reset=True)` + `run_control(reset)` 的**冷切换**方案。

### 1.2 风险分析与技术结论

- **若强行做运行期热插拔面临的风险**：
  1. RTFiles-32 内部在内存 RAM（`gMSDC_Handle`、FAT sector buffer、已打开文件句柄 `RTFile`）缓存了大量 `E:\` 簇表与目录扇区；若在音乐播放器/游戏/英语厅读写 `E:\` 过程中突然更换底层磁盘镜像而不触发完整卸载再挂载，会造成 FAT 元数据错乱、镜像损坏甚至驱动断言崩溃。
  2. 原机固件 `MSDC_Check_Card_Present` 本身已硬编码恒返回 `1`，未做完整的“滑盖/外露热插拔弹出提示与未保存句柄清理”UI 链路测试。
  3. Windows 宿主下 `VirtualBlockDisk` 基于文件 `mmap`，在旧 `mmap` 未释放前不可安全替换文件。
- **推荐策略**：
  - **v1 明确采用冷切换**（通过 `sd import/export/create` 管理镜像，通过 `sd insert/eject` 预置目标并在下次 `run_control reset` 重建 `MT6235Machine` 后挂载），零文件损坏风险且最贴合实机“拆电池换卡”语义。
  - **未来热插拔路线（如需扩展）**：需先暂停媒体播放与文件浏览，解除 `MSDC_GetMediaChanged` 与 `SD_MediaChanged` 短桩并使其对换卡窗口返回变更标志，模拟 `MSDC_HISR_Entry` / `gMSDC_Handle` 插入拔出事件、关闭并替换 `VirtualBlockDisk` 实例后唤醒 `FS_CloseMSDC` / `FS_TestMSDC` 流程重新初始化 FAT 缓存。

---

## 二、耳机插拔检测与音频路由联动

### 2.1 固件符号与中断路径

通过本地 `.sym` 与反汇编核对，BBK i518B 固件中与耳机检测及音频通路相关的关键符号如下：

| 符号名 | 地址 / 类型 | 作用说明 |
| --- | --- | --- |
| `AUX_EINT_NO` | `0x00343850 (D)` | 耳机检测外部中断号（实测值为 `0`） |
| `AUX_EINT_HISR` | `0x00028eb4 (T)` | 耳机 EINT 高级中断服务例程：翻转 `aux_state` 并投递 `MOD_AUX` ILM |
| `aux_state` | `0xf0507b62 (D)` | AUX 当前在位状态标志（插入 / 拔出切换） |
| `isEarphonePlugged` | `0xf1591bf4 (D)` | 全局布尔/状态标志，供上层查询耳机状态 |
| `mmi_gpio_is_earphone_plug_in` | `0x008ddf7c (T)` | MMI 层耳机在位判断接口 |
| `mmi_profiles_earphone_plug_in_callback` | `0xf211e954 (T)` | 耳机插入情景模式回调（触发“耳机模式”切换与状态栏图标） |
| `mmi_profiles_earphone_plug_out_callback` | `0xf211ea08 (T)` | 耳机拔出情景模式回调（恢复原情景模式） |
| `gpio_switch_spk_to_earphone_pin` | `0x0034385f (D)` | 功放扬声器/耳机切换 GPIO 引脚配置（实测值 `0xa7`） |

在 `AUX_EINT_HISR @ 0x00028eb4` 中，固件遵循与充电器检测（`CHRDET_HISR @ 0x0003868c` → `bmt_set_chr_status @ 0x001bac2c`）一致的 Nucleus HISR → `MOD_AUX` 消息机制：更新 `aux_state @ 0xf0507b62` 后，通过类似 `msg_send_ext_queue` 的途径向 `dest_mod = 48`（`MOD_AUX`，`src_mod = 58`、`sap_id = 122`）投递插入/拔出原语消息（`0x1ec3` plug-in / `0x1ec4` plug-out）。

### 2.2 现状与演进方案

- **当前已落地能力**（E3 + E5，见 [src/mtk6235/core/machine.py](../../src/mtk6235/core/machine.py) 与 [src/mtk6235/hle/audio/sinks.py](../../src/mtk6235/hle/audio/sinks.py)）：
  - 宿主机发送 `power_env(headset=bool)` 时，`MT6235Machine.set_power_env` 会切换 `audio.backend.set_route("headset" | "speaker")`，由 `ProtocolSink` 发送 `audio_route` 指令驱动桌面壳 WebAudio 在扬声器 HRTF 空间化（含平放低通遮挡）与双耳耳机直通之间无缝切换。
- **后续若需 Guest UI 状态栏联动耳机图标与自动切情景模式**：
  - 可复用 `GuestIlmInjector`（参考 `set_power_env(charger=...)` 投递 `MOD_BMT` 的模式）：在切片边界同步更新 `aux_state @ 0xf0507b62`（及按需校准 `isEarphonePlugged`），并通过 `self.ilm_injector.enqueue(58, 48, 122, 0x1EC3 | 0x1EC4)` 通知 `MOD_AUX`。
  - **风险提示**：切入 `MOD_AUX` 会自动触发 MMI 情景模式切换（改变来电铃声音量、按键音及可能的音频输出增益回调），需为耳机模式回调（`0xf211e954` / `0xf211ea08`）增加专项长跑集成测试后再开放。

---

## 三、即时存档 / 读档（Savestate）架构设计

`MT6235Machine` 目前全部 CPU 执行由 Unicorn ARM926 实例 + Python MMIO/HLE 状态共同构成，内存全部由 `ctypes.create_string_buffer` 托管，架构上具备良好的可序列化基础。

### 3.1 必须纳入快照的完整状态清单

根据 [src/mtk6235/core/machine.py](../../src/mtk6235/core/machine.py) 与各子系统实现，一次完整无歧义的存档必须捕获以下 7 类状态：

| 类别 | 具体状态与内存区域 | 序列化策略建议 |
| --- | --- | --- |
| **1. Unicorn CPU 上下文** | `uc.context_save()` / `uc.context_restore()`（含 `R0`–`R15`、`CPSR`、各模式 Bank 寄存器、`CP15` 控制/缓存/MMU 相关状态） | 使用 Unicorn 原生 context API 提取不透明字节 blob 写入快照 |
| **2. 可写映射 RAM 缓冲区** | `_ram_buf`（32 MiB，与 `0xF0000000` 镜像共享）、`_sysram_buf`（64 KiB）、`_itcm_buf`（64 KiB）、`_dtcm_buf`（128 KiB）、`_uart_vfifo_buf`（64 KiB）、`_trampoline_buf`（4 KiB）、`_dsp_idma_hi`（32 MiB） | 直接按 ctypes 缓冲区原始字节读出并用 `zstd` 高压缩比打包；`_dp0_buf`（32 MiB 只读 `DEMAND_PAGING_ROM0`）无需重复存盘，仅记录 `SHA-256` 校验一致性 |
| **3. 机器标量与调度状态** | `total_steps`、`tdma_ticks`、`_steps_since_tick`、`irq_injected_count`、`_rtos_started`、`_yielded_in_idle`、`milestones_hit`、`_itcm_milestones`、`device_state`、`_charger_connected`、`_headset_connected`、`BootAnimSkipper` 状态 | JSON / MessagePack 元数据落盘；读档后重走 `_install_itcm_traps`（若当时尚未过 `INC_Initialize`）并通过 `HookManager.invalidate_cache` 失效 `0x00000000` 与 `0xF0000000` 双侧 JIT 缓存 |
| **4. MMIO 外设状态** | `RegBankDevice._regs`（`EFUSE`/`CONFG`/`RGU`/`SEJ`/`NFI`/`AUXADC`/`PMU`）、`CirqDevice`（挂起/屏蔽/FIQ 位图与最近中断快照）、`RtcDevice`、`GptDevice`、`TdmaBaseDevice`、`ShareDspDevice`、`DspIdmaDevice`、`KeypadDevice`（当前按下键阵）、`SimDevice`、`LcdDevice`（显存与寄存器状态） | 为每个设备提供 `dump_state() -> dict` 与 `load_state(dict)` 纯数据快照；读档后主动推送一次 `frame` 与 `device_state` 同步前端显示 |
| **5. HLE 子系统状态** | `GuestIlmInjector`（`in_flight`、`_saved_lr`、`_saved_nzcvq`、`_idle_yield_pc`、`_queue`）、`Cp15` 映射表、`AudioController`（各通道播放进度锚点与循环参数）、`CameraController`（当前工作模式与句柄编号）、`VirtualSimCard`（状态寄存器与 SMS/PDP 状态）、`bmt` 内存标志 `0xF14755D4/5`（已在 RAM 中） | 序列化可持久化状态字段；音频在读档后先发 `audio_stop(0..7)` 清空宿主机旧通道，再视需要按 `offset_ms` 续播 |
| **6. 虚拟磁盘一致性** | NAND FAT16（`disk` 64 MiB）与可选 SD FAT16（`sd_disk`） | **关键约束**：RTFiles-32 内存 FAT 缓存与磁盘扇区必须严格同步！存档前先调用 `disk.flush()`/`sd_disk.flush()` 并将 NAND 全量快照（zstd 压缩后约数 MiB）与 SD 镜像哈希/副本（或写时复制增量块）随存档一并保存；读档时若仅恢复 RAM 不恢复磁盘，将导致 FAT 目录项与 RAM 缓存撕裂 |
| **7. 不可序列化的宿主机外部瞬态** | `HostNetworkBridge` 活跃 TCP/UDP socket 与 HTTPS 转码线程；摄像头外部捕获进程 | 读档前优雅关闭现存外部连接；读档后以全新空闲状态重建桥接器，对于遗留在 Guest 侧的旧 socket 句柄首次读写返回断链错误以触发浏览器/Java 应用安全重连 |

### 3.2 推荐存档边界与格式草案

- **触发时机**：只允许在 `MachineRunner` **切片边界**（且 `GuestIlmInjector.in_flight == False` 时）执行存档或读档，避免打断 Thumb-1 跳板原子执行窗口。
- **文件结构（建议 `.mtksave` / `.tar.zst` 容器）**：
  - `manifest.json`：`save_version`、`firmware_sha256`（`ROM` / `SECONDARY_ROM` / `DEMAND_PAGING_ROM0` 联合校验，防止错配固件读档崩溃）、`tdma_ticks`、`total_steps`、`created_at`
  - `preview.png`：240×320 截屏缩略图，供桌面壳存档选择器展示
  - `state.msgpack`：标量调度、MMIO 外设与 HLE 状态
  - `cpu.ctx`：`uc.context_save()` 原始字节
  - `mem/*.bin`：`ram.bin`、`sysram.bin`、`itcm.bin`、`dtcm.bin`、`vfifo.bin`、`trampoline.bin`、`dsp_idma_hi.bin`
  - `storage/nand_fat.img` 与可选 `storage/sd_snapshot`（或校验和索引）
- **体积估算**：原始内存合计约 `64.3 MiB` + NAND `64 MiB`，经 `zstd -9` 压缩后，典型运行时单份含 NAND 完整存档约 `10–25 MiB`。
