# mtk6235-emu 协作规范

本文件是仓库级规则、架构不变量与工作流路由的唯一入口。回答、注释、文档与提交说明使用中文；代码标识符、配置键名、固件符号名与日志 tag 使用英文。

## 工程拓扑与模块路由

项目采用 Python `>= 3.13` 与 `uv` 管理（包名 `mtk6235-emu`，入口命令 `mtk6235`），任务开始时按改动范围定位对应模块与测试，不预读无关代码：

| 范围 / 模块 | 目录或文件入口 | 核心职责 |
| --- | --- | --- |
| **机器核心与调度** | [src/mtk6235/core/](src/mtk6235/core/) | `MT6235Machine` 内存映射、指令切片、IRQ 注入、TDMA 时钟、`MachineRunner` 节拍调度、诊断与开机跳过 |
| **配置加载与环境覆盖** | [src/mtk6235/config/](src/mtk6235/config/) | `EmulatorConfig` 结构、`emulator.toml` 解析与 `MTK6235_*` 路径覆盖 |
| **固件与符号表** | [src/mtk6235/firmware/](src/mtk6235/firmware/) | `ROM`/`SECONDARY_ROM`/`DEMAND_PAGING_ROM0` 边界校验加载与 `.sym` 解析 |
| **MMIO 总线与外设** | [src/mtk6235/mmio/](src/mtk6235/mmio/) | 64KB 页对齐 `MmioBus` 与 `cirq`、`timer`、`dsp_idma`、`lcd`、`keypad`、`sim`、`system` |
| **HLE 框架与子系统** | [src/mtk6235/hle/](src/mtk6235/hle/) | `HookManager`、Boot MMU、`GuestIlmInjector`、`storage_fdm5`、`virtual_sim` 及 `audio/`、`camera/`、`network/` |
| **虚拟存储与磁盘构建** | [src/mtk6235/storage/](src/mtk6235/storage/) | FAT16 镜像生成、虚拟 NAND/SD 块设备与出厂归档/资料包打包 |
| **交互界面与键位** | [src/mtk6235/ui/](src/mtk6235/ui/) | Pygame/SDL2 240×320 缩放窗口、事件处理与键位映射 |
| **Sidecar 服务与协议** | [src/mtk6235/server/](src/mtk6235/server/) · [docs/protocol/](docs/protocol/) | stdio 二进制协议 v1、帧传输、桥接调度与离线 SD/固件工具子命令 |
| **跨平台与兼容入口** | [src/mtk6235/platform.py](src/mtk6235/platform.py) · [src/mtk6235/cli.py](src/mtk6235/cli.py) · [run.py](run.py) | 外部二进制/SoundFont 探测、CLI 参数解析与 `mtk6235.{machine,symbols,diagnostics}` 向后兼容导出 |
| **测试套件** | [tests/](tests/) · [tests/conftest.py](tests/conftest.py) | 纯单元测试与基于本地固件的启动/硬件/网络集成测试 |
| **专项工作流 Skills** | [commit-message](.agents/skills/commit-message/SKILL.md) · [commit-message-groups](.agents/skills/commit-message-groups/SKILL.md) | 中文单条与分组提交信息生成与提交流程；`.claude/skills/` 通过相对软链接复用 |

## 核心架构不变量与避坑准则

1. **配置优先级与本地资产隔离**：
   - 加载优先级严格为：`默认值 < emulator.toml（或 --config / MTK6235_CONFIG）< 7 个核心路径环境变量（MTK6235_*）< CLI 参数`。`--net` 自动启用虚拟 SIM，除非显式传入 `--no-sim`。
   - 7 个受支持的核心路径环境变量为 `MTK6235_CONFIG`、`MTK6235_FIRMWARE_DIR`、`MTK6235_FACTORY_ARCHIVE`、`MTK6235_FACTORY_CONFIG_DIR`、`MTK6235_NAND_IMAGE`、`MTK6235_SD_IMAGE`、`MTK6235_SD_PACK_DIR`。
   - 禁止在仓库源码、配置模板或测试中硬编码个人本机路径；严禁提交 `emulator.toml`、`.env`、固件二进制或 `data/` 下的镜像与抓帧产物。

2. **Unicorn 内存、双别名与 JIT 缓存不变量**：
   - 所有通过 `uc.mem_map_ptr(...)` 映射给 Unicorn 的 `ctypes` 缓冲区（RAM、Demand Paging、SysRAM、ITCM/DTCM、UART VFIFO、HLE 跳板、DSP iDMA 等）必须在 `MT6235Machine` 实例生命周期内保持强引用，防止被 GC 回收导致悬垂指针崩溃。
   - 32 MiB LPSDRAM 同时映射到物理地址 `0x00000000` 与缓存别名地址 `0xF0000000`。向 guest 代码区写入补丁或 `BKPT` 后，必须调用 `HookManager.invalidate_cache(addr, size)` 同步失效双侧 JIT 缓存。
   - 固件加载前必须通过 `load_firmware_images` 完成非空检查、容量上限检查以及 `ROM` 与 `SECONDARY_ROM` 区间重叠校验，禁止未经校验直接 `memmove`。
   - **性能红线**：严禁注册全局 `UC_HOOK_CODE`。无状态短桩优先使用 `HookManager.patch_return` 写入原生 ARM/Thumb 返回指令；需要 Python 回调时统一复用单个 `UC_HOOK_INTR` + `BKPT` 陷阱机制。

3. **RTOS/ILM 线程安全与资源生命周期**：
   - 后台线程（摄像头采集、网络桥接与代理）向 guest 投递 Nucleus ILM 时，只能通过 `GuestIlmInjector` 入队，并在 `IdleTask` 让出点经 `HLE_TRAMPOLINE_BASE` Thumb-1 跳板统一注入，严禁在后台线程直接读写 `Uc` 寄存器或内存。
   - 使用 `with MT6235Machine(...) as machine:` 上下文管理或在退出路径调用幂等 `machine.close()`，确保网络代理、摄像头子进程、音频后端有序关闭并刷盘虚拟磁盘。

4. **跨平台兼容（Windows / macOS / Linux）与安全边界**：
   - 外部可执行文件（`ffmpeg`、`fluidsynth`、`unrar`/`7z`）探测、环境变量与 `~` 路径展开、SSL 上下文与 Windows 无控制台窗口子进程参数统一经由 [src/mtk6235/platform.py](src/mtk6235/platform.py) 处理；外部工具缺失时必须优雅降级，不得阻塞核心 CPU 模拟。
   - SDL2 事件处理必须保留 macOS `Cmd+Q` 退出、系统组合修饰键过滤（含 Windows `Alt+F4` 隔离）及窗口失焦时自动释放已按下键位的逻辑，避免粘滞按键。
   - 保持 HTTP→HTTPS 转发代理与转码器的请求体、响应体、解压体积与图像像素上限保护，以及 FAT16 工厂归档（`.zip`）解压时的路径穿越校验；保留 [run.py](run.py) 与 `mtk6235.{machine,symbols,diagnostics}` 的向后兼容导出。

## 开发与验证门禁

- **依赖同步**：首次或依赖变更后运行 `uv sync`（Python `>= 3.13`）。
- **分层验证**：
  - **纯单元测试（不依赖本地固件，秒级完成）**：修改配置、固件边界校验、存储构造或跨平台逻辑时，先运行对应精准用例或：
    ```bash
    uv run pytest tests/test_config.py tests/test_firmware_loader.py tests/test_cross_platform.py tests/test_storage.py -v
    ```
  - **全量测试（含真实固件冷启动与端到端集成测试）**：需提前通过 `emulator.toml` 或 `MTK6235_FIRMWARE_DIR` 配置有效固件（73 项测试，约耗时 2 分钟）：
    ```bash
    uv run pytest -v
    ```
- **风险驱动 TDD 与证据诚实性**：
  - 核心纯逻辑、配置解析、边界校验与协议状态机修改应遵循先失败后修复（Red-Green）。
  - 纯文档或 Skill 调整无需执行耗时的固件集成测试，也不得编写无意义的占位测试。
  - 交付前执行 `git diff --check` 确保格式洁净；最终报告必须严格区分**已验证项**、**未执行项及原因**与**剩余风险**，绝不把未运行或依赖缺失跳过的检查汇报为通过。

## 提交信息规范与 Skills

`.agents/skills/` 是本仓库 Skill 的唯一真源，`.claude/skills/` 通过相对软链接保持同步。生成或校验提交信息时，统一遵循以下规范（仅要求生成提交说明时只读取暂存区，不修改索引、不自动 `git add`，默认不改写 Git 历史且不推送）：

- **标题格式**：`type(scope): emoji 中文描述`（`scope` 必填，emoji 与中文描述之间保留一个空格）。
- **描述结构**：采用“动词 + 名词 + 效果 / 目的 / 解决的问题”，推荐以 `新增`、`修复`、`优化`、`重构`、`补充` 等动词开头，明确改动对象与结果。

### 允许的 `type` 与 `emoji`

| type | emoji | 适用场景 |
| --- | --- | --- |
| `feat` | `✨` | 新增功能 |
| `fix` | `🐛` | 修复缺陷 |
| `docs` | `📝` | 文档更新 |
| `style` | `🎨` | 格式调整（不影响逻辑） |
| `refactor` | `♻️` | 代码重构 |
| `perf` | `⚡️` | 性能提升 |
| `test` | `✅` | 测试相关 |
| `chore` | `🔨` | 开发工具、工作流与构建配置 |

### 允许的 `scope`

| scope | 对应范围与职责 |
| --- | --- |
| `core` | `src/mtk6235/core/` 机器调度、切片、诊断与开机跳过 |
| `config` | `src/mtk6235/config/`、`emulator.example.toml` 配置模式与加载 |
| `firmware` | `src/mtk6235/firmware/` 固件校验加载与符号表 |
| `storage` | `src/mtk6235/storage/` 与 `hle/storage_fdm5.py` FAT16 磁盘与虚拟存储 |
| `mmio` | `src/mtk6235/mmio/` 总线与硬件外设寄存器模拟 |
| `hle` | `src/mtk6235/hle/` 通用 HLE 钩子、MMU 与 ILM 注入基础设施 |
| `audio` | `src/mtk6235/hle/audio/` 音频合成、解码与后端 |
| `camera` | `src/mtk6235/hle/camera/` 摄像头采集、测试图生成与 JPEG/MJPEG |
| `network` | `src/mtk6235/hle/network/` ABM/SOC 桥接、HTTPS 代理与页面转码 |
| `sim` | `src/mtk6235/hle/virtual_sim.py` 与 `mmio/sim.py` 虚拟 SIM 卡与 GSM 模拟 |
| `ui` | `src/mtk6235/ui/` SDL2/Pygame 窗口、渲染循环与键位映射 |
| `server` | `src/mtk6235/server/`、`docs/protocol/` sidecar 二进制协议、传输层、桥接与离线工具 |
| `cli` | `src/mtk6235/cli.py`、`__main__.py`、`run.py` 命令行与启动入口 |
| `platform` | `src/mtk6235/platform.py` 跨平台工具探测与路径/子进程适配 |
| `test` | `tests/` 测试用例与公共夹具 |
| `docs` | `README.md`、`README_en.md`、`AGENTS.md` 等文档 |
| `dev-workflow` | `.agents/skills/`、`.claude/skills/` 与开发工作流配置 |
| `deps` | `pyproject.toml`、`uv.lock` 与依赖版本管理 |
