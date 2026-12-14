# 步步高（BBK）i518B 音乐手机 (MT6235B) Unicorn 模拟器

[![Python >= 3.13](https://img.shields.io/badge/Python-%3E%3D3.13-3776ab)](#快速开始)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-14795e)](#跨平台支持与可选外部工具)
[![Engine](https://img.shields.io/badge/Engine-Unicorn%20ARM926EJ--S-orange)](#模拟原理与架构)
[![License: GPL-2.0-only](https://img.shields.io/badge/License-GPL--2.0--only-blue.svg)](#开源许可证)
[![English README](https://img.shields.io/badge/README-English-blue)](README_en.md)

简体中文 | [English](README_en.md)

基于 Unicorn Engine 的**步步高（BBK）i518B 音乐手机**（`MT6235B` / `ARM926EJ-S` / `Nucleus RTOS` / `MAUI`）指令级模拟器，原生支持 **Windows 10/11**、**macOS（Intel 与 Apple Silicon）** 及 **Linux**。

本模拟器结合了 **ARM926EJ-S 指令执行、关键外设的内存映射 I/O（MMIO）模拟，以及实时操作系统（RTOS）与驱动层的高层模拟（HLE）**。无需修改原厂固件，即可完整运行冷启动至待机桌面、240×320 彩屏显示、内置双分区存储与虚拟 TF/SD 卡挂载、音频解码播放、摄像头拍照录像、英语学习与词典查询，以及通过宿主机网络访问现代 HTTPS 网页等核心功能。

> **定位声明**：本项目旨在作为**计算机系统底层原理的教学/自学实验平台**与**老式功能机的桌面复原留存**（详见[项目定位与学习价值](#项目定位与学习价值)）。仓库**不包含任何原厂固件或受版权保护的商业资源**，且基于 `GPL-2.0-only` 开源，反对任何闭源商业套壳或侵权用途（详见[合规与版权声明](#合规与版权声明)）。

## 运行效果展示

| 待机主界面 | 十二宫格主菜单 | 系统设置 | 相机预览（合成测试源） |
| :---: | :---: | :---: | :---: |
| <img src="docs/assets/screenshot-idle.png" width="190" alt="待机主界面" /> | <img src="docs/assets/screenshot-main-menu.png" width="190" alt="十二宫格主菜单" /> | <img src="docs/assets/screenshot-settings.png" width="190" alt="系统设置" /> | <img src="docs/assets/screenshot-camera.png" width="190" alt="相机预览（合成测试源）" /> |
| **游戏：幽浮入侵** | **游戏：魔法对对碰** | **音乐播放器（陈致逸 - 山雀儿）** | **UC 浏览器（访问手机搜狐网）** |
| <img src="docs/assets/screenshot-game-ufo.png" width="190" alt="游戏：幽浮入侵" /> | <img src="docs/assets/screenshot-game-match3.png" width="190" alt="游戏：魔法对对碰" /> | <img src="docs/assets/screenshot-music-player.png" width="190" alt="音乐播放器（陈致逸 - 山雀儿）" /> | <img src="docs/assets/screenshot-uc-sohu.png" width="190" alt="UC 浏览器（访问手机搜狐网）" /> |
| **英语学堂主菜单** | **新英汉词典查词（apple）** | **语音背单词（大学六级词汇）** | **英语考试（高考真题）** |
| <img src="docs/assets/screenshot-english-hall.png" width="190" alt="英语学堂主菜单" /> | <img src="docs/assets/screenshot-english-dict.png" width="190" alt="新英汉词典查词（apple）" /> | <img src="docs/assets/screenshot-english-vocab.png" width="190" alt="语音背单词（大学六级词汇）" /> | <img src="docs/assets/screenshot-english-exam.png" width="190" alt="英语考试（高考真题）" /> |

> 以上均为运行真实步步高（BBK）i518B 音乐手机固件输出的原生 `240×320` LCD 帧画面：
> - **相机预览**使用 `--camera synthetic` 参数生成动态彩条测试画面，未调用物理摄像头；
> - **音乐播放器**读取虚拟 TF/SD 卡中的 `陈致逸-山雀儿.mp3` 并实时推进播放计时与进度条（`00:45 / 01:58`）；
> - **UC 浏览器**在开启 `--net` 后，经内置转发代理访问手机搜狐网新闻正文并完成页面转码；
> - **英语学习系列**直接挂载并读取虚拟 TF/SD 卡 `E:\系统文件\` 目录下的 `.dexp` 词典库与 `.dzd` 课件数据。

## 项目定位与学习价值

本项目最初是为了找回曾经用过的老式功能机体验，同时致力于提供一个**真实可观测的“硬件 + RTOS + 完整应用固件”实验环境**，面向以下两类非商业初衷：

1. **辅助理解计算机底层与系统类课程**：将教材中的经典概念映射到可运行、可单步调试的真实嵌入式平台（ARM926EJ-S + Nucleus RTOS + MAUI）：
   - **《计算机组成原理》（唐朔飞 / 袁春风）**：
     - **存储系统与地址译码**：片外主存 `32 MiB` LPSDRAM 与片内高速 SRAM（`SysRAM`、`ITCM`/`DTCM`）的分层空间组织，以及 `MmioBus` 对存储器与外设端口进行统一编址（MMIO，按 64 KiB 页号译码分发 `0x80000000` APB、`0x90000000` LCD、`0xA0000000` DSP 共享区）。
     - **指令系统与机器码表示**：ARM 32 位定长指令与 Thumb 16 位压缩指令编码格式及小端序存储（`HookManager.patch_return` 直接按小端序写入 `BX LR` / `MOV R0, #imm; BX LR` 机器码，以及 `0x62000000` 处的 Thumb-1 跳板指令序列）。
     - **程序中断系统与外设接口**：`CirqDevice` 完整对应教材中的中断请求寄存器（`pending`）、中断屏蔽字（`mask`）、硬件判优（最低置位线优先）与 `_in_service` 中断嵌套屏蔽机制；`MT6235Machine._maybe_inject_irq` 对应检查中断允许位（`CPSR` I 位）、保护断点与程序状态字（`LR` / `SPSR`）、关中断并转入向量入口 `0x00000018` 的中断响应过程；配合 `KeypadDevice`（矩阵键盘扫描）、`GptDevice`/`TdmaBaseDevice`（定时计数器）与 `DspIdmaDevice`/`ShareDspDevice`（双端口 RAM 握手及 `LcdDevice` 内存直接读写/W2M 回写），直观展现总线与 I/O 传输过程。
   - **《计算机操作系统》（汤小丹、汤子瀛）**：
     - **处理机调度与进程状态转换**：自 `INC_Initialize` → `TCT_Schedule` 启动 Nucleus RTOS 多任务调度，在系统无就绪任务进入 `IdleTask.yield` 空转等待点时提前让出指令切片、快进节拍并等待中断或消息唤醒，对应就绪/运行/阻塞状态转换。
     - **进程互斥与消息缓冲通信**：宿主机后台线程（虚拟 SIM、网络桥接、MJPEG 录像）与客户机 RTOS 并发运行时，`GuestIlmInjector` 使用互斥锁（`threading.Lock`）保护共享消息队列，并在 `IdleTask` 安全点通过跳板调用固件 `allocate_ilm` 与 `msg_send_ext_queue` 投递消息块（ILM），对应临界区互斥与消息缓冲队列通信机制。
     - **存储器管理**：物理地址（`0x00000000`）与可缓存别名地址（`0xF0000000`）重映射、`32 MiB` 按需分页区 `DEMAND_PAGING_ROM0`（`0xF2000000`）布局，以及 `CP15State` 中页表基址（`TBBR`）与域访问控制（`DACR`）的模拟管理。
     - **设备管理与 FAT16 文件系统**：在操作系统 I/O 软件层次的**设备驱动程序层**实现 HLE 驱动抽象（`FDM5_*` 闪存驱动、`FS_SdDrv`、`HostAudioBackend` 音频缓冲与 `CameraController`）；`storage/fat16.py` 与 `storage/disks.py` 则直接构造了教材重点讲解的 **FAT16 磁盘结构**（MBR、BPB 引导扇区、FAT 簇链分配表、8.3 短文件名与 VFAT 长文件名目录项），以 512 字节扇区粒度支撑 `C:\`/`D:\`/`E:\` 挂载读写。
   - **《深入理解计算机系统（CSAPP）》（Randal E. Bryant 等）**：
     - **信息的表示与机器级调用约定**：小端序位域编码（如 `RGB565`/`ARGB8888` 像素转换与 MMIO 寄存器掩码）、过程调用寄存器传参（`R0`–`R3`）与现场保护恢复（`GuestIlmInjector` 跳板保存恢复 `r0..r7`、`LR` 及条件码 `NZCVQ`）。
     - **链接与符号解析**：`SymbolTable` 解析固件 `.sym` 符号表将函数符号定位到运行地址，配合 `load_firmware_images` 按分散加载布局装载 `ROM`、`SECONDARY_ROM` 等代码与只读段。
     - **异常控制流（ECF）**：`BKPT` 软件断点配合 `UC_HOOK_INTR` 对应同步“陷阱（Trap）”分发与单步恢复（`passthrough`），`CirqDevice` 与 TDMA 时钟中断对应异步硬件“中断（Interrupt）”与任务上下文切换。
     - **存储器层次与并发网络编程**：通过 `uc.mem_map_ptr` 将同一 `32 MiB` 内存映射至双侧别名地址空间，并在代码补丁或 `cp15_invalidate_icache*` 时通过 `HookManager.invalidate_cache` 同步失效双侧指令缓存；`hle/network/` 则涵盖 Socket 通信、本地 HTTP/HTTPS 代理转发以及多线程 I/O 并发同步。
2. **实体功能机的桌面复原与留存**：实体老手机大多逃不过电池鼓包老化、屏幕损坏或线材丢失的命运。本项目把曾经用过的步步高 i518B 从抽屉里“搬”回现代桌面电脑——无需再折腾真机，就能直接看到熟悉的待机桌面与十二宫格菜单，听着按键音用方向键操作，挂载虚拟存储卡查电子词典、刷英语学堂、听歌或玩两局内置 Java 小游戏，把这台设备的真实软硬件形态和使用体验原样留存下来。

## 模拟原理与架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture.svg">
  <img alt="模拟原理与架构图" src="docs/assets/architecture.svg">
</picture>

### 1. 双别名内存映射与轻量级指令插桩

- **物理地址与可缓存别名映射**：模拟器将 `32 MiB` 的低功耗 SDRAM（`ctypes` 缓冲区）同时映射至物理地址 `0x00000000..0x02000000` 与可缓存别名地址 `0xF0000000..0xF2000000`。`SECONDARY_ROM`（偏移 `0x0051BB44`）与 `32 MiB` 按需分页区 `DEMAND_PAGING_ROM0`（`0xF2000000`）在启动时一并预加载至内存；同时映射系统 RAM（SysRAM，`0x40000000` / `0xF8000000`）、指令紧耦合存储器（ITCM，`0x50000000`）、数据紧耦合存储器（DTCM，`0x50100000`）以及 HLE 跳板页（`0x62000000`）。
- **无逐指令钩子开销**：`HookManager` 避免注册全局 `UC_HOOK_CODE`，以消除每条指令的回调开销。对于无状态桩函数，通过 `patch_return` 直接向客户机代码区写入原生 ARM/Thumb 返回指令（`BX LR` 或 `MOV R0, #imm; BX LR`）；需要 Python 逻辑介入的函数则写入软件断点指令（`BKPT`），触发异常陷入后由单个 `UC_HOOK_INTR` 监听器统一分发，支持直接返回 `LR`、一次性钩子（`oneshot`）以及先回调后单步恢复执行的旁路观测（`passthrough`）模式。
- **双侧动态翻译代码缓存同步**：针对 JBlend Java 虚拟机动态生成字节码与内存重定位等自修改代码场景，向客户机代码区写入补丁或拦截 `cp15_invalidate_icache*` 时，会同步使 `0x00000000` 与 `0xF0000000` 两侧的 Unicorn 动态二进制翻译（JIT）指令缓存失效。

### 2. TDMA 时钟节拍与 50 路优先级嵌套中断

- **TDMA 帧驱动时钟**：每执行 `500,000` 条 ARM/Thumb 指令推进 `1` 个 GSM 时分多址（TDMA）帧（约 `4.615 ms`），同步驱动 DSP 共享内存握手、SIM 卡状态机、32 kHz 慢时钟计数器、通用定时器（GPT）、摄像头预览/录像以及网络异步事件，并触发中断控制器（CIRQ）的 1 号中断（`CTIRQ1`）。
- **中断嵌套与空闲快进**：`CirqDevice`（`0x81010000`）模拟 `50` 路可重映射中断请求（IRQ）线，并通过 `_in_service` 优先级栈实现中断嵌套（在中断处理结束 EOI 前屏蔽同级或更低优先级的中断）。当处理器状态寄存器 `CPSR` 允许中断（I 位清零）时，触发标准 ARM9 IRQ 异常并完成模式切换。当系统进入 `IdleTask` 空转等待点时，模拟循环立即终止当前指令切片并快进至下一 TDMA 帧；图形界面（GUI）模式下默认以 `1.0x` 实时速率运行。

### 3. 线程安全的实时操作系统消息（ILM）注入

- 摄像头录像编码、虚拟 SIM 卡注册以及宿主机套接字（Socket）回调均运行在独立后台线程中。为保证线程安全，后台线程从不直接读写 Unicorn 的 CPU 寄存器或虚拟内存。
- 后台事件统一由 `GuestIlmInjector` 的互斥队列缓冲；当客户机执行至 `IdleTask.yield` 安全让出点时，调度器将控制流跳转至 `0x62000000` 处的预汇编 Thumb-1 跳板，直接在客户机上下文中调用固件原生的 `construct_int_local_para`、`allocate_ilm` 与 `msg_send_ext_queue` 完成消息投递，随后恢复 `r0..r7` 寄存器并返回 `IdleTask`。

### 4. 内存映射 I/O（MMIO）外设模拟

- 64 KiB 页对齐的 `MmioBus` 负责分发 APB 外设总线（`0x80000000`）、LCD 控制器（`0x90000000`）与 DSP 共享内存窗口（`0xA0000000`）的读写请求：
  - **LCD 控制器**：支持最多 6 个硬件图层合成（`RGB565`、`BGR24`、`ARGB8888`）、源色键透明（ColorKey）、图层透明度、`LCD_LCON` 旋转与镜像、局部区域（ROI）刷新以及内存回写（W2M，含步幅块模式），渲染完成后触发 IRQ `16`。
  - **DSP 双端口 RAM 与 SHERIF 握手**：模拟动态 DSP 代码加载确认（`0x8888`）、初始化握手（`0x5555`）以及 WAV/AAC/波表合成（DSPSYN）/PCM 录音等音频同步信号与 IRQ `40`。
  - **其余核心外设**：80 位低电平有效键盘矩阵（`KeypadDevice`，IRQ `8`）、同步宿主机系统时间的实时时钟（RTC）、非阻塞 NAND 闪存接口（NFI，返回 NAND ID）、直通模式硬件加解密引擎（SEJ）、电池电压辅助模数转换器（AUXADC）以及可配置硬件 SIM 控制器。

### 5. 高层子系统桥接与现代网络适配

- **虚拟存储（FDM5 与 SD 卡）**：将 `C:\`、`D:\` 映射至双分区 FAT16 NAND 镜像（支持自动解包出厂 `.rar`/`.zip` 资源与 NVRAM 初始数据），`E:\` 映射至支持 VFAT 长文件名的虚拟 TF/SD 卡，并自动将英语学堂的旧版 `C:` NVRAM 路径重定向至 `E:`。
- **音频与媒体管线**：内置 8 通道 `pygame.mixer` 混音器，原生合成按键音、双音/序列音与 iMelody 铃声；拦截 `mdi_audio_*` / `aud_*` 调用，按需调用 `ffmpeg` 解码 MP3/AAC/AMR/MP4 或 `fluidsynth` 渲染 MIDI，并基于 TDMA 时钟追踪播放/暂停/跳转进度（`media_aud_get_progress_time` / `media_aud_set_progress_time`），同步驱动播放器计时与进度条。
- **图像信号处理（ISP）与相机管线**：跨平台采集宿主机摄像头画面或生成动态 SMPTE 彩条测试图，完成旋转缩放、RGB565 预览写入、基准 JPEG 体积自适应编码与 MJPEG/AVI 录像帧注入。
- **网络桥接与页面转码代理**：拦截 MTK ABM 拨号激活（分配虚拟 IP `10.0.2.15`）与 `32` 路并发套接字（TCP/UDP/DNS/SMS）；内置透明本地 HTTP 代理自动处理 CMWAP 网关、HTTPS 自动升级与 gzip 解压，并将现代 HTML5 网页实时清洗转码为适配 2009 年内置浏览器的 `XHTML Mobile 1.0`（支持 GB18030/UTF-8、`https://` 转 `http://` 链接重写），同时将 WebP/PNG 及大图缩放压缩为 `≤220px` 的基准 JPEG。

## 核心特性与已实现功能

| 子系统 | 已实现功能 | 关键实现机制 |
| --- | --- | --- |
| **系统启动与桌面交互** | 冷启动直达待机桌面（`--skip-boot-anim` 可跳过开机动画），支持全部主菜单、设置、日历、时钟与文本输入 | ARM926EJ-S 双别名内存、`BootAnimSkipper`、64 KiB 页对齐 `MmioBus`、`KeypadDevice` 键盘矩阵 |
| **240×320 彩屏显示** | 多图层透明叠加、局部刷新、屏幕旋转、内存回写截屏与实时 1.0x SDL2 窗口缩放显示 | `LcdDevice` 6 图层合成器、`pygame-ce` 渲染循环与 `--dump-fb` 去重 PNG 导出 |
| **双盘 FAT16 存储** | 机身内置 `C:\`/`D:\` 与虚拟 TF/SD 卡 `E:\` 正常读写，支持中文长文件名与出厂资料包自动打包 | `FDM5_*` / `FS_SdDrv` HLE 钩子、纯 Python FAT16 + VFAT 镜像生成器 |
| **内置游戏与 Java** | 原生及 JBlend Java 游戏（如《幽浮入侵》《魔法对对碰》《叠方块》《超级圈圈》《QQ斗地主》）画面、交互与音效正常运行 | 双侧 JIT 指令缓存失效、MMA 多通道音频透传、DSPSYN 波表中断握手 |
| **音频与音乐播放器** | 按键音、提示音、MIDI、MP3/AAC/AMR/MP4 播放与暂停控制，音乐播放器正确读取 SD 卡曲目、ID3 元数据与实时进度 | 原生合成器 + `ffmpeg` / `fluidsynth` 解码 + `HostAudioBackend` 8 通道混音 + TDMA 进度追踪 |
| **英语学习与词典** | 新英汉/汉英词典查词释义、英语学堂（语音背单词、英语考试真题、听说与短文）完整读取课件并交互答题 | `FS_SdDrv` / `MSDC` 虚拟 SD 卡挂载 + `mmi_langln_util_get_drive` 路径重定向 |
| **相机与录像** | 实时预览、JPEG 拍照写入相册、AVI/MJPEG 视频录制，无物理摄像头或无头模式下自动切换合成测试图 | `HostCameraSource`（V4L2 / AVFoundation / DirectShow / Synthetic）+ `CameraController` |
| **虚拟 SIM 与现代联网** | 可选虚拟 SIM 卡显示 `中国移动` 与满格信号；开启 `--net` 后 UC 浏览器/QQ 浏览器可实时浏览经转码的现代网页 | `VirtualSimCard` GSM 11.11 APDU + `GuestIlmInjector`、`HostNetworkBridge` + `HttpForwardingProxy` |

## 项目结构

- `src/mtk6235/`：模拟器核心包
  - `config/`：TOML 配置模式（`schema.py`）、加载器（`loader.py`）与路径环境变量覆盖（`env.py`）
  - `firmware/`：固件边界校验加载（`loader.py`）与 `.sym` 符号表解析（`symbols.py`）
  - `storage/`：FAT16 镜像构造、虚拟 NAND/SD 块设备与出厂归档/资料包打包
  - `core/`：`MT6235Machine` 调度主控、诊断与开机动画跳过
  - `mmio/`：64 KiB 页对齐 `MmioBus` 与外设（`cirq`、`timer`、`dsp_idma`、`lcd`、`keypad`、`sim`、`system`）
  - `hle/`：HLE 钩子管理、Boot MMU、ILM 注入器、FDM5 存储与虚拟 SIM，以及 `audio/`、`camera/`、`network/` 子系统
  - `ui/`：Pygame/SDL2 交互窗口与键位映射
  - `server/`：headless Sidecar 服务（`mtk6235-sidecar`）、大端 stdio 二进制协议 `v1`、零依赖严格 MessagePack 编解码器与离线固件/SD 工具子命令
  - `platform.py`、`cli.py`、`__main__.py`：跨平台二进制/SoundFont 探测与 CLI 入口
- `docs/protocol/`：MT6235 Sidecar 二进制协议 `v1` 规范与边界约束文档。
- `docs/assets/`：README 展示用模拟器运行截图（`240×320` PNG）与浅色/深色架构流程图（SVG）。
- `packaging/`：五平台 `mtk6235-sidecar` 打包与自检脚本（`build_sidecar.py`）。
- `emulator.example.toml`：配置文件模板（复制为 `emulator.toml` 使用，已由 `.gitignore` 忽略）。
- `data/`：本地运行时产物目录（已由 `.gitignore` 忽略，存放 `nand_fat.img`、`sd_card.img`、抓帧 PNG 与可选 `*.sf2` 音色库）。
- `run.py`：向后兼容的启动包装脚本（转发至 `mtk6235.cli:main`）。
- `tests/`：单元测试与集成测试套件。
- [AGENTS.md](AGENTS.md) 与 `.agents/skills/`：协作规范、开发门禁与中文提交信息规范技能（`.claude/skills/` 通过软链接同步）。
- [LICENSE](LICENSE)：`GNU General Public License v2.0`（`GPL-2.0-only`）开源许可证全文。

## 快速开始

### 前置准备

- 安装 `Python >= 3.13` 与 [`uv`](https://docs.astral.sh/uv/) 包管理器。
- 自备**步步高（BBK）i518B 音乐手机**解压固件目录（需包含 `ROM`、`SECONDARY_ROM`、`DEMAND_PAGING_ROM0` 与 `*.sym` 符号文件），以及可选的出厂资源包（`.rar`/`.zip` 或已解压 `config` 目录）和 SD 卡资料包目录。

### 安装与配置

1. 同步 Python 依赖：

```bash
uv sync
```

2. 复制配置模板为 `emulator.toml`，并按需编辑资产目录路径：

- **Linux / macOS**：
  ```bash
  cp emulator.example.toml emulator.toml
  ```
- **Windows (PowerShell)**：
  ```powershell
  Copy-Item emulator.example.toml emulator.toml
  ```

编辑 `emulator.toml`（路径建议统一使用正斜杠 `/`，Windows、macOS 与 Linux 均原生兼容；支持 `~`、`${VAR}` / `$VAR` 与 `%VAR%` 环境变量插值，相对路径相对于 `emulator.toml` 所在目录解析）：

#### `[firmware]` 固件目录配置

- `dir`：指向解压后的固件根目录。
- `rom`（默认 `"ROM"`）、`secondary_rom`（默认 `"SECONDARY_ROM"`，默认偏移 `secondary_rom_offset = 0x0051BB44`）、`demand_paging_rom`（默认 `"DEMAND_PAGING_ROM0"`）：加载时会校验文件非空、不超过 `ram_size`（`32 MiB`）和 `demand_paging_size`（`32 MiB`），且 `ROM` 不与 `secondary_rom_offset` 重叠。
- `symbols`：符号表文件路径；留空 `""` 时会自动匹配 `[firmware].dir` 下唯一的 `*.sym` 文件（存在多个 `.sym` 时须显式指定）。

预期的固件目录结构如下：

```text
firmware_i518B/
├── ROM                          # 必需：主镜像（映射至 0x00000000）
├── SECONDARY_ROM                # 必需：二级只读段（默认偏移 0x0051BB44）
├── DEMAND_PAGING_ROM0           # 必需：按需分页代码与 MMI 资源镜像（0xF2000000）
├── i518B_C_4.08.sym             # 必需：固件符号表（唯一 *.sym 时可留空自动识别）
├── i518B_C_4.08.rar             # 可选：出厂内置资源归档（.rar/.zip；未设 factory_archive 时自动发现）
└── scat_*.txt / *BOOTLOADER*    # 可选：分散加载描述等参考文件（运行时不加载）
```

#### `[storage.nand]` 机身内置存储配置

- `image_path`（默认 `"data/nand_fat.img"`）：双分区 FAT16 镜像，挂载为手机内部存储 `C:\` 与 `D:\`。
- `factory_archive` / `factory_config_dir`：当镜像不存在且 `auto_build = true` 时构建初始数据。两者均留空时会在 `[firmware].dir` 下自动查找唯一的 `*.rar` / `*.zip` 并解包其中的 `config/` 目录；若使用已解压的 `factory_config_dir`，则无需安装 `unrar`/`7z`。

#### `[storage.sd]` 虚拟 TF/SD 卡配置

- `enabled`（默认 `true`）：是否挂载虚拟 TF/SD 卡（`E:\`）。
- `image_path`（默认 `"data/sd_card.img"`）：虚拟 SD 卡 FAT16B 镜像路径（默认 `total_sectors = 655360`，约 `320 MiB`）。
- `pack_dir`：宿主机资料包源目录。**注意**：仅在 `image_path` 文件不存在且 `auto_build = true` 时读取 `pack_dir` 打包构建镜像；若后续向资料包增删文件或音乐，删除旧的 `data/sd_card.img` 即可在下次启动时重建。
- `[storage.sd.pack_mappings]`：定义「宿主机子目录名 → SD 卡 `E:\` 根目录名」的映射规则（`extra_tree` 下的直接子项则会原样拷入 `E:\` 根目录）：

```toml
[storage.sd.pack_mappings]
"i518系统文件" = "系统文件"   # 映射至 E:\系统文件（词典 .dexp / 英语学堂 .dzd / Java）
"i518主题" = "主题"           # 映射至 E:\主题（*.tmc 主题包）
"i518 壁纸" = "壁纸"          # 映射至 E:\壁纸（待机壁纸图片）
"Music" = "我的音乐"          # 可选：将宿主机 Music 目录映射为 E:\我的音乐
```

预期的虚拟 SD 卡资料包源目录结构如下：

```text
bbk_i518_pack/
├── i518系统文件/                # -> 映射为 E:\系统文件\
│   ├── config/                  # 出厂补充配置与预装资源
│   ├── Englishto/               # 英语学堂课件与真题（*.dzd、*.mp3、langln_*.txt）
│   ├── 学习天地/                # 电子词典库（新英汉词典.dexp、实用汉英词典.dexp）
│   └── ...                      # 铃声、电子书等内置资料
├── i518主题/                    # -> 映射为 E:\主题\（*.tmc 主题文件）
├── i518 壁纸/                   # -> 映射为 E:\壁纸\（*.jpg 待机壁纸）
└── Music/                       # -> 映射为 E:\我的音乐\（需在 pack_mappings 中添加映射）
    └── 陈致逸-山雀儿.mp3        #   建议提供含 ID3 标签的 MP3/AAC（可选同名 .lrc 歌词）
```

#### 环境变量与配置优先级

若用于持续集成（CI）或临时覆盖路径，也可使用以下 7 个核心路径环境变量：

- `MTK6235_CONFIG`
- `MTK6235_FIRMWARE_DIR`
- `MTK6235_FACTORY_ARCHIVE`
- `MTK6235_FACTORY_CONFIG_DIR`
- `MTK6235_NAND_IMAGE`
- `MTK6235_SD_IMAGE`
- `MTK6235_SD_PACK_DIR`

配置加载优先级（从低到高）：`默认值 < emulator.toml < 核心路径环境变量（MTK6235_*）< CLI 参数`。

3. 运行模拟器：

- **无头模式运行并抓取 LCD 帧（240×320 PNG）**：
  ```bash
  uv run mtk6235 --headless --max-steps 80000000 --dump-fb data/frames/
  ```
- **启动交互式 SDL2/Pygame 窗口（2 倍缩放 480×640，跳过开机动画并开启宿主机网络桥接）**：
  ```bash
  uv run mtk6235 --scale 2 --skip-boot-anim --net
  ```

也可通过 `uv run python -m mtk6235` 或 `uv run python run.py` 启动。

## 常用命令行参数

| 参数 | 说明 |
| --- | --- |
| `--config PATH` / `--no-config` | 指定 TOML 配置文件路径（默认查找 `./emulator.toml`），或禁用默认配置文件发现 |
| `--firmware DIR` | 指定解压后的固件目录路径 |
| `--headless` | 无头模式运行（不创建 GUI 窗口，默认关闭音频并使用合成摄像头） |
| `--max-steps N` / `--slice-size N` | 设置最大执行指令数（默认 `200000000`）与单次执行切片大小（默认 `250000`） |
| `--dump-fb DIR` | 将 LCD 输出帧保存为 PNG 图片到指定目录 |
| `--scale N` | 设置 GUI 窗口整数缩放倍率（默认 `2`） |
| `--skip-boot-anim` | 开机动画开始后自动发送 `OK` 键以更快进入桌面 |
| `--unthrottled` | 关闭 GUI 模式下的 1.0x 实时 RTOS 时钟限速 |
| `--nand-img PATH` | 指定虚拟 NAND FAT16 镜像路径 |
| `--factory-archive PATH` / `--factory-config-dir DIR` | 指定出厂资源归档（`.rar`/`.zip`）或已解压的 `config` 目录 |
| `--sd-img PATH` / `--sd-pack DIR` / `--no-sd` | 指定虚拟 TF/SD 卡镜像、资料包源目录，或禁用虚拟 SD 卡（`E:\`） |
| `--virtual-sim` | 启用虚拟 SIM 卡并模拟 GSM/GPRS 网络注册与信号 |
| `--net` / `--no-https-proxy` | 桥接宿主机网络到模拟器（自动启用 `--virtual-sim`），或关闭透明 HTTP→HTTPS 转发代理 |
| `--no-audio` / `--soundfont PATH` | 禁用宿主机音频输出，或指定用于 MIDI 播放的 `.sf2` 音色库路径 |
| `--camera SRC` / `--no-camera` | 指定摄像头设备（Linux `/dev/video0`、macOS `0`、Windows `video=<名称>`）、`auto`、`synthetic`，或关闭摄像头 HLE |
| `--trace-mmio` | 打印全部 MMIO 读写日志 |

## 跨平台支持与可选外部工具

仅完成 `uv sync` 即可开箱运行核心 CPU 模拟、SDL2 显示、键盘输入、FAT16 磁盘存储、虚拟 SIM、网络桥接、按键音/iMelody 合成以及合成摄像头测试画面。

安装可选外部工具可进一步解锁实时摄像头采集、MP3/AAC/AMR/MP4 音频解码、MIDI 播放以及 `.rar` 出厂归档自动解压（工具缺失时各项功能均会自动降级，不影响核心模拟）：

| 功能 | Linux (`apt` / `pacman`) | macOS (Homebrew) | Windows (`winget` / `scoop`) | 缺失时的降级行为 |
| --- | --- | --- | --- | --- |
| 实时摄像头与 MP3/AAC/MP4 音频解码 | `ffmpeg` (`v4l2`) | `brew install ffmpeg` (`avfoundation`) | `winget install Gyan.FFmpeg` 或 `scoop install ffmpeg` (`dshow`) | 使用动态合成摄像头测试图；WAV / 音调 / iMelody 仍可正常播放 |
| MIDI (`.mid`) 播放 | `fluidsynth` + `fluid-soundfont-gm` | `brew install fluid-synth` + `.sf2` | `scoop install fluidsynth` + `.sf2` | 静默跳过 MIDI 播放；可将任意 `.sf2` 放入 `data/` 或使用 `--soundfont` |
| 首次运行解压 `.rar` 出厂归档 | `unrar` 或 `7z` (`p7zip-full`) | `brew install sevenzip`（或 `unar`） | `winget install 7zip.7zip` 或 WinRAR | 将归档重打包为 `.zip`，或改用 `--factory-config-dir` 指定已解压目录 |

平台注意事项：

- **macOS**：使用实时 AVFoundation 摄像头采集时，请在系统设置中为终端或 IDE 授予“相机”权限；`Cmd+Q` 可安全退出模拟器窗口。
- **Windows**：`Alt+F4` 关闭窗口而不会误触发手机 `POWER` 键；后台调用 `ffmpeg`、`fluidsynth`、`7z`、`unrar` 时已屏蔽控制台黑框弹出。
- **Windows Sidecar 与控制流保护（CFG）**：Unicorn 的内部 `setjmp`/`longjmp` 与 Windows CFG 冲突（[Unicorn #2281](https://github.com/unicorn-engine/unicorn/issues/2281) / [PyInstaller #9352](https://github.com/pyinstaller/pyinstaller/issues/9352)），历史 v0.2.1/v0.2.2 预编译包因此会在真实固件首帧前以 `0xC0000409` 退出。当前构建流程已改用 `--no-cfg` 编译无 CFG 的 PyInstaller bootloader 并加入 PE 头与 `selftest` 双门禁，可在 Windows 10/11 默认系统保护下正常运行；若系统安全策略被手动强制覆盖开启 CFG，启动时会给出明确错误提示。

## 键位映射

| 宿主机按键 | 模拟手机按键 |
| --- | --- |
| 方向键 (`↑` `↓` `←` `→`) | 导航键（`UP` / `DOWN` / `LEFT` / `RIGHT`） |
| `Enter` / `Space` / 小键盘 `Enter` | `OK` / 确认键 |
| `Q` / `F1` | 左软键（`LSK`） |
| `E` / `F2` / `Backspace` | 右软键（`RSK`） |
| `0`–`9`（主键盘或小键盘） | 数字键 `0`–`9` |
| `-` / `*`（含小键盘 `*`） | `*`（`STAR`） |
| `=` / `/` / `#` | `#`（`HASH`） |
| `C` / `F3` | `SEND`（拨号键） |
| `Esc` / `F4` | `POWER`（电源 / 挂机键） |

## 测试与开发协作

运行纯单元测试（无需配置本地固件）：

```bash
uv run pytest tests/test_config.py tests/test_firmware_loader.py tests/test_cross_platform.py tests/test_storage.py -v
```

运行全量测试套件（含真实固件冷启动与端到端集成测试，需先在 `emulator.toml` 或 `MTK6235_FIRMWARE_DIR` 配置固件路径）：

```bash
uv run pytest -v
```

参与开发或提交变更前，请阅读 [AGENTS.md](AGENTS.md) 了解架构不变量与验证门禁，并可使用 `.agents/skills/` 中的 [commit-message](.agents/skills/commit-message/SKILL.md) 与 [commit-message-groups](.agents/skills/commit-message-groups/SKILL.md) 生成符合规范的中文提交说明。

## 在 bbk-cappuccino 系列中的定位与四仓库协作

本仓库既可作为独立 Python CLI/GUI 模拟器运行，也是 **bbk-cappuccino** 四仓库体系中的**硬件与固件模拟引擎**：

| 仓库 | 角色 | 与本仓库的协作方式 | 许可证 |
| --- | --- | --- | --- |
| **bbk-cappuccino-emulator**（本仓库） | MT6235B 硬件 + RTOS + 固件模拟 | 提供 `mtk6235` CLI/GUI 与 `mtk6235-sidecar` 无头子进程；维护 [stdio 二进制协议 v1](docs/protocol/README.md) 规范与 `tests/fixtures/protocol/v1/` 20 组金标样本，发布五平台 Sidecar 归档 | `GPL-2.0-only` |
| [bbk-cappuccino-desktop](https://github.com/rainafter-labs/bbk-cappuccino-desktop) | 3D 桌面壳、渲染与音频消费端 | 以独立子进程拉起 `mtk6235-sidecar`，通过大端 stdio 协议接收 `240×320` 帧、8 通道音频与设备状态并回传按键/外设控制；在 `upstreams.toml` 声明兼容范围并校验 20 组金标样本 | `GPL-3.0-or-later` |
| [bbk-cappuccino-blender](https://github.com/rainafter-labs/bbk-cappuccino-blender) | 1:1 实测 3D 机身资产 | 提供黑白双配色模型、`ScreenLCD` 占位与按键/锚点映射，由桌面端将本模拟器的画面、按键状态与音频路由绑定到 3D 模型 | 脚本 `GPL-2.0-or-later`；模型纹理 `CC-BY-SA-4.0 OR GPL-2.0-or-later`；字体 `OFL-1.1` |
| [bbk-cappuccino](https://github.com/rainafter-labs/bbk-cappuccino) | 多仓库工作区与产品发布中心 | 通过 `meta` + `just` 编排本地四仓库联调（`just bootstrap` / `just sync` / `just test-integration`）；本仓库发布新 Sidecar Tag 后触发 `upstream-release` dispatch 通知根仓库，参与联合验证与 `release.lock.json` 五平台便携包构建 | `GPL-3.0-or-later` |

> **进程边界**：桌面端通过标准输入输出与独立的 `mtk6235-sidecar` 子进程通信。双方分别实现协议，桌面端不链接模拟器源码。

## 合规与版权声明

1. **不包含任何原厂固件与商业资源**：本仓库仅提供基于开源引擎构建的模拟器软件代码，**不包含、不提供、也不分发**任何步步高/BBK/vivo 原厂固件二进制文件（`ROM`、`SECONDARY_ROM`、`DEMAND_PAGING_ROM0`）、固件符号表（`.sym`）、出厂内置资源包、词典/英语学习课件（`.dexp` / `.dzd`）或音频媒体文件。用户运行本模拟器所需的全部固件与资源均须自行从合法持有的实体设备中提取，且仅限个人学习、教学研究与怀旧体验使用。
2. **商标与第三方软件著作权声明**：文中及界面中涉及的“步步高（BBK）”“vivo”以及原厂/预装软件名称与界面元素（如 UC 浏览器、QQ 斗地主、英语学堂等）的商标及著作权均归各自原权利人所有。本项目为针对 `MT6235B` 硬件外设与标准接口行为的独立模拟实现，与上述厂商及原软件开发商无任何隶属、合作、授权或商业关联。
3. **项目用途**：本项目用于计算机系统教学与历史硬件保存。下述软件许可仅涵盖作者有权授权的内容。使用或分发第三方固件、素材及标识须另行取得相应权利。

## 开源许可证

从本仓库构建 Sidecar 时请使用干净的 Git 检出目录、uv 管理的 Python 及 zstd。打包工具从 `uv.lock` 和原生依赖版本表获取源码并核对 SHA-256，可用 `BBK_SOURCE_CACHE` 指向已下载的同名源码包目录。归档内的 `SOURCE.md`、`SOURCES/`、`THIRD-PARTY-NOTICES.md` 和 `LICENSES/` 应随二进制一起分发。

Copyright (C) 2026 IceTeacher

本项目源代码基于 **[GNU General Public License v2.0（GPL-2.0-only）](LICENSE)** 开源发布。

- **使用与分发**：允许商业使用、收费分发和内部修改。仅在内部使用的修改无需公开。分发受 GPLv2 约束的修改版时，应保留版权和许可声明、注明修改及日期，并依 GPLv2 授权。分发二进制时须按第 3 条提供完整对应源代码或履行该条规定的其他适用义务。
- **协议例外**：[协议规范](docs/protocol/README.md)与[合成样本及清单](tests/fixtures/protocol/v1/)另按 [MIT](docs/protocol/LICENSE) 授权。模拟器、编解码实现和样本生成脚本仍适用 `GPL-2.0-only`。
- **核心第三方依赖许可**：
  - [Unicorn Engine](https://github.com/unicorn-engine/unicorn)：核心引擎遵循 `GPL-2.0-only`（`include/` 头文件为 `LGPL-2`，Python 绑定为 `BSD`），本项目遵循 `GPL-2.0-only` 以确保与底层引擎完全兼容；
  - [pygame-ce](https://github.com/pygame-community/pygame-ce)：遵循 `LGPL-2.1`；
  - [Pillow](https://github.com/python-pillow/Pillow)：遵循 `MIT-CMU`；
  - 可选外部工具（`ffmpeg`、`fluidsynth`、`7z`/`unrar`）仅通过独立子进程按需调用，各自受其上游协议约束。
