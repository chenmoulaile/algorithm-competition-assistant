# Algorithm Competition Assistant 重构强约束规范与实施计划

> 版本基线：仓库 HEAD = v5.1.0（`plugin_init.VERSION`）。
> 制定日期：2026-12-26。制定人：架构/美术/性能评审（只读评审，未改产品代码）。
> 实施者：另一个 agent。本文件是**硬约束**，不是建议。
> 验证环境：Windows 11 + Sublime Text build 4215（便携版，Python 3.14 插件宿主）+ MSYS2 g++ 15.2。

---

## 0. 兼容性底线（不可协商）

| 项 | 约束 |
| --- | --- |
| 测试数据格式 | `<源文件名>__tests`（以及 `.hist` / `.io` / `tests/` 目录模式）**必须原样可读**；不得要求用户迁移 |
| 快捷键 | 现有 `Default (*).sublime-keymap` 全部绑定**保持可用**；新增绑定不得与现有冲突 |
| 命令名 | 现有 `cph_*` 命令名**不得改名**（用户脚本/宏依赖） |
| Package Control | 必须仍可打包发布；根级 `.py` 之间**不得互相 import**（PC 审查规则） |
| 回归测试 | `python tests/run_tests.py` 必须**全程 0 失败**；只允许新增，不允许删除或弱化现有断言 |
| 平台 | Windows / Linux / macOS 三平台行为一致；不得引入第三方依赖 |
| Python | 3.8 与 3.14 双宿主都要能跑（`tests/check_py38.py` 必须通过） |
| 设置 | 现有 64 个顶层设置键**全部保留且语义不变**；新增键必须有默认值 |

---

## 1. 必修缺陷（P0，合并前必须清零）

每条都给出**可复现的验证方式**，验收时必须逐条跑通。

### P0-1 空测试点导致面板永久挂起 + 进程泄漏

- **位置**：`test_manager.py:1718-1720`
  ```python
  self._clock_start = None if (self.awaiting_input and not files_io) else self._spawn_moment()
  if self._clock_start is None and input_text and input_text.strip():
      self._clock_start = self._spawn_moment()
  ```
- **真机复现**：测试数据文件加载失败/为空 → 面板补齐出一个空测试点（`cph_settings.py:758` 的默认 `[{"test": ""}]`）→ `awaiting_input=True`（`test_manager.py:1779`）且 `input_text` 为空 → `_clock_start` 永远为 `None` → `__tle_watchdog`（`:1594-1624`）里的 `start_time is None` 分支永不成立 → **时限永不生效**。
- **实测现象**：TL=2000ms，程序阻塞在 `cin`，65 秒后进程仍存活、面板仍显示 RUNNING；手动点 stop 才能结束。
- **要求**：
  1. 任何已经 spawn 的进程，`_clock_start` 必须在 spawn 时刻落定，**不得为 None**；"等待用户输入"只能暂停计时，不能让看门狗失效。
  2. 看门狗必须在 `start_time is None` 时**立即告警并按超时处理**，不允许静默空转。
  3. 面板存在 `RUNNING` 状态时，必须有一个**独立于计时起点**的兜底看门狗（例如 spawn 时刻 + `max(时限, 交互等待上限)`），保证任何情况下进程都会被回收、状态都会落到终态。
- **验收**：构造 0 个测试点的源文件，程序 `while(cin>>x);` 阻塞 → 面板必须在 `time_limit_ms + 1s` 内给出终态判定，且进程不残留。

### P0-2 Windows 崩溃程序要等 ~5 秒才被回收，真实 RE 被判成 TLE

- **实测**：崩溃程序（空指针 / 除零）在本机 **5.11 秒**才退出；父进程设置错误模式后 **0.06 秒**退出，退出码保持 `0xC0000005`。
  ```python
  ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)  # SEM_FAILCRITICALERRORS|SEM_NOGPFAULTERRORBOX|SEM_NOOPENFILEERRORBOX
  ```
- **现状**：插件知道这个 4.5s 延迟（`test_manager.py:4100` 注释），但用**异步 gdb 重放**兜底（`:4107`），先显示 TLE 再尝试升级为 RE——慢、复杂、且 gdb 缺失时无效。
- **要求**：
  1. spawn 子进程前后**保存并恢复**错误模式（`old = SetErrorMode(new)` → `Popen` → `SetErrorMode(old)`），使自己的子进程不弹 WER 对话框、不被 WER 拖住。
  2. 不得长期改变 Sublime 宿主自身的错误模式。
  3. 保留 gdb 重放作为**可选增强**（能定位崩溃行时），但**判定不得依赖它**。
- **验收**：崩溃程序在 2s 时限内必须**直接判 RE**（不经过 TLE），实测从 spawn 到判定的墙钟时间 < 500ms。

### P0-3 `_reap()` 无 `poll()` 守卫，PID 复用会杀掉别人的进程树

- **位置**：`core/cph_checker.py:318-364`（`taskkill /F /T /PID` 在 `:337-340`，`os.kill` 在 `:357`）；调用点 `core/cph_interactive.py:562-566` 对**已正常退出**的 interactor 也无条件调用。
- **对照**：`cph_gdb_trace.py:315`、`cph_calibrate.py:100` 都有 `poll() is None` 守卫。
- **要求**：`_reap()` 首行 `if proc.poll() is not None: return`；所有杀进程路径统一走同一个带守卫的收尾函数；POSIX 分支保留 `pgid == pid` 兜底（`Modules/ProcessManager.py:635` 目前也缺）。

### P0-4 `return 137;` / `return 124;` 被无条件判成 MLE / TLE

- **实测**：`return 137;` 的程序，峰值内存 10.8MB、限额 256MB，被判 **MLE**。
- **位置**：`core/cph_verdict.py:283-286`。
- **要求**：退出码只作为**线索**；MLE 必须有 `memory_used_mb > memory_limit_mb` 的实测支撑，TLE 必须有 `runtime > time_limit_ms` 的实测支撑；否则按普通非零退出判 RE。

### P0-5 统计落盘会写坏 JSON

- **位置**：`core/cph_stats.py:229`（固定 `path + '.tmp'`）+ `:164`（`save()` 在 `_cache_lock` 之外）。
- **要求**：`tempfile.mkstemp(dir=同目录)` + 独立 `save` 锁 + `os.replace` 原子替换；`load()` 失败时**保留坏文件备份**而不是静默返回 `{}`。

### P0-6 测试数据文件带 BOM 时静默加载失败

- **实测**：Windows 记事本写出的 UTF-8 BOM `__tests` 文件 → `sublime.decode_value` 失败 → 0 个测试 → 空测试点 → 触发 P0-1 挂死。
- **要求**：读取 `__tests` / `.hist` / `.io` / 设置文件时**剥离 UTF-8 BOM**，并在加载失败时**在面板上明示**（而不是静默变成一个空测试点）。

### P0-7 用户设置文件的中文注释已经乱码

- **实测**：`Data/Packages/User/Algorithm Competition Assistant.sublime-settings` 里中文注释全是 mojibake（GBK/UTF-8 混写）。
- **要求**：所有由插件写出的文件必须显式 UTF-8（无 BOM）；读取设置/模板时统一 UTF-8 并对无法解码的字节给出可读提示。

---

## 2. 必须统一的判题口径（P1）

现状是**五条路径各写一套**（串行 / 并行 / 交互 / 对拍 / benchmark），必须收敛到**唯一一个 Judge 内核**。

| 分歧点 | 现状 | 目标 |
| --- | --- | --- |
| 输出上限 | 交互路径**完全没有** `set_output_limit`（`cph_interactive.py:285-304`），能打爆宿主内存 | 五条路径统一受 `max_output_bytes` 约束 |
| Windows 崩溃识别 | 交互用 `EXIT_CODES.get(code)`，NTSTATUS 落到 UKE；checker 用 `is_crash_exit_code` 判 RE | 统一用 `is_crash_exit_code` |
| MLE 判定顺序 | 交互只在 AC/PE/PC 时覆盖为 MLE；串行/并行在比较输出前就判 MLE | 统一顺序：与 `get_verdict_by_code` 完全一致 |
| 计时起点 | 交互从 interactor spawn 之后才 `time.monotonic()`（`cph_interactive.py:335`） | 统一为"选手进程 spawn 时刻" |
| 对拍 | 无内存采样、无 MLE、无 OLE（`cph_stress.py:1341-1366`） | 复用 manager 的 `finish_memory_sampling()` 与 `apply_output_limit()` |
| benchmark | 写死 `float_tolerance=0`、`regard_pe_as_ac=False`、只用第一个答案 | 读取设置、比对全部答案 |
| `ole_size` | 全仓**没有任何调用点传参**，是死代码 | 要么从设置传入并生效，要么删除并在文档写明"OLE 仅由截断触发" |
| 改答案后重判 | 写死 `rtcode=0`、不传内存（`test_manager.py:3534-3547`） | 按测试点持久化 `rtcode / runtime / memory / capped` 再重判 |
| 崩溃文本扫描 | `looks_like_crash` 只扫首尾各 32KB | 扫描全文中含 `error/Assert/Sanitizer` 的行 + 首尾窗口 |
| 看门狗粒度 | 串行 50ms 轮询、并行 100ms | 统一为 `wait(timeout=剩余时间)` |

**硬要求**：新增一个 `core/cph_judge.py`，五条路径只允许调用它；`tests/` 里必须有**同一组用例在五条路径上结论一致**的行为测试。

---

## 3. 性能硬指标（P1）

| 指标 | 现状 | 目标 |
| --- | --- | --- |
| 崩溃程序从 spawn 到出判定 | ~5.1s（WER） | < 500ms（见 P0-2） |
| 单次编译（`<bits/stdc++.h>` + `-O2`） | 实测 3.06s | 提供可选 **PCH 预编译头**：一次性 6.5s，之后 1.35s（实测 2.3×）。默认关闭，设置开启 |
| 面板刷新 100 个测试点 | 每次重建全部 phantom（每点最多 4 段 64KB 预览 ≈ 25MB minihtml） | 按 `only_ids` **增量重建**；对 `(test, 内容哈希)` 缓存已转义 HTML |
| 多答案判定 | 每个答案重跑整套判定并重新分词，O(答案数 × 输出长度)，在主线程 | 一次分词，答案间只比 token 序列，长度不等直接跳过 |
| 详情页 diff | 8MB 输出在 **UI 线程**建行列表跑 `SequenceMatcher` | 移到工作线程；先按块哈希定位差异区间，只对区间建行 |
| 输出截断 | `_cap` 每块 `utf8_len` 编码两次 | 每块只编码一次并复用 |
| 产物路径 | 每个测试点都做一次目录扫描（`program_path()`） | 按编译指纹缓存 |
| 编译指纹 | 每次 Run 重读并哈希全部输入 | 以 `(mtime, size)` 为键缓存 |
| 并行池线程 | 每 worker 3–4 线程，feed 线程**从不 join** | 统一线程池，全部 join，超时按 TLE 处理 |
| 内存峰值 | 25ms 轮询采样，短命程序峰值被低估 | 改用 OS 级峰值（Windows `PeakWorkingSetSize` / POSIX `getrusage`） |

**硬要求**：任何新增的主线程代码不得做文件 IO、编译、判题或 O(n²) 字符串操作；`tests/check_perf.py` 要覆盖上表每一项的回归。

---

## 4. 美术与排版规范（P1，用户可见优先级最高）

### 4.1 现状问题（真机截图确认）

- 卡片实际渲染为：`[sk] test 1 [edit] [run] [detail] [0ms] [10 MB]` —— **要扫的数值排在 4 个动作之后**，且芯片宽度随内容变化，**纵向不对齐**，无法按列扫读。
- 全部芯片 `padding: 1px`、**零圆角、零 hover、零 cursor**，点击热区只有一行文字高 → 最大的"廉价感"来源。
- 判定徽章 10px 粗等宽**硬编码**，芯片文字继承视图字号 → **同一行两种字族两种字号**。
- 20 种判定只映射 6 个色相（TLE=CE=PC 同黄、MLE=OLE 同紫、WA=RF=SE=RJ 同红…），徽章仅靠 2–3 个字母区分，**色弱不可用**。
- 汇总条与编译错误标签**硬编码 `#49cd32` / `#d3140d`**，不随主题；`cph_verdict.py` 里另有一套 20 条 hex 色表**无人使用**（死色板）。
- 信息芯片用**无 `href` 的 `<a>`**，与可点芯片同款式 → 耗时/内存看起来像按钮。
- 主题适配只认文件名含 `spacegray`；三份 CSS 约 150 行重复，light 版已漂移。
- 4 处 CSS 是 minihtml **不支持的写法，静默失效**：`line-height: none`、`word-break: break-all`、`opacity`、`margin-left: auto`。
- 详情页版式靠 ±1 字符算术 + 顶部硬留 3 个空行；diff 硬截断 200 条 op，截断提示是混排的一行纯文本。
- 耗时/内存**没有上限参照**，1900ms 与 200ms 视觉等价。

### 4.2 设计 token（必须照此实现）

**间距**（4 级，废弃 1px）：`2px` 徽章内 · `4px` 芯片内边距（最小可点高度 ≥ 1.5rem）· `8px` 卡片内区块 · `12px` 区块间

**圆角**：芯片 `border-radius: 3px`，卡片 `4px`（minihtml 支持）

**字号**：徽章与数值统一 `0.85rem`（**禁止写死 px**，随用户 font_size 缩放）；**同一行只用一种字族**

**颜色语义**（3 类 + 中性，禁止 20 色）：
- 通过 → `--greenish`；失败 → `--redish`；进行中/中性 → `--bluish`；警告 → `--yellowish`
- 徽章底色用 `color(var(--greenish) min-contrast(var(--background) 2.5))` 思路提对比
- **必须同时有非颜色线索**：AC `✓`、WA `✗`、TLE `⏱`、RE `⚠`、MLE `▤`、OLE `▤▤`、SK `⤼`、PC `⚑`
- 删除 `cph_verdict.py` 的死色表，或让它成为唯一来源

**卡片结构**（一行两区，固定列宽）：
```
[徽章 ✓AC] 测试 1        2542ms / 2000ms · 4 MB / 256MB    [edit] [run] [detail]
└─ 左：身份                └─ 右：右对齐、等宽、固定最小宽（纵向可对齐）  └─ 低对比次要芯片
```
- 数值旁必须带 dim 参照（`/2000ms`、`/256MB`），dim 用 `color(var(--foreground) alpha(0.6))`，**不用 `opacity`**
- 动作芯片用 `color(var(--foreground) alpha(0.12))` 底色，与信息芯片**明确区分**
- `jump` 芯片只在 RE 时出现
- 信息用 `<span>`，**不再用无 `href` 的 `<a>` 冒充按钮**

**主题**：单一基础 CSS + `html.light` / `html.dark` 双分支；**删除两份 spacegray 变体**；亮色下芯片底色 alpha 降到 0.08–0.12

**交互**：所有可点元素必须有 `:hover`（底色 alpha +0.15）与 `cursor`；关闭 ✕ 用独立 `text-align: right` 的 div，**不用 `margin-left: auto`**

**详情页**：区块卡片与正文之间加 `border-bottom`；diff 截断提示做成独立 dim 区块；顶部 3 个空行换成卡片自身 `margin-bottom`

### 4.3 美术验收标准

- 同一份 CSS 在**亮色与暗色主题**下截图对比，芯片/徽章/正文对比度均 ≥ 4.5:1
- 20 种判定在**灰度滤镜**下仍能靠符号区分
- 100 个测试点的面板，数值列**纵向对齐**（截图量取）
- 所有可点芯片的点击热区高度 ≥ 1.5rem
- 面板刷新时**不闪动**（增量重建）

---

## 5. 架构重构要求（P2）

现状：`test_manager.py` **6004 行**，`CphTestManagerCommand` 单类 **4707 行**，内嵌 `Tester` 860 行、`Test` 420 行；`make_opd` 单函数 426 行。

### 5.1 分层（目标结构）

```
core/
  cph_judge.py      唯一判题内核（五条路径共用）
  cph_run_spec.py   一次运行的完整描述（源文件/时限/内存/IO 模式/输出上限）
  cph_store.py      测试数据读写（__tests / .hist / .io），BOM 容错
  cph_render.py     minihtml 渲染（模板 + token + 转义缓存）
  cph_panel.py      面板状态机（RUNNING → 终态），不含 IO
  cph_proc.py       进程生命周期（spawn / 看门狗 / 回收 / 错误模式）
test_manager.py     只保留命令入口与 action 分发（目标 < 800 行）
```

### 5.2 必须消除的重复

- `run_view_for` 兜底 shim **复制了 4 份**：`cph_auto.py:30`、`cph_extras.py:31`、`cph_run_modes.py:20`、`cph_tests_io.py:26` → 只留 `core/cph_views.py`
- `_hidden_startupinfo` **4 份**：`cph_auto.py:44`、`cph_stress.py:880`、`Modules/ProcessManager.py:46`、`cph_doctor.py:70`（另有 `cph_checker.py:269`）→ 只留一份
- `RUN_SOURCE` 字面量在 `core/cph_views.py:22` 与 `cph_tests_io.py:24` 各写一次
- `test_manager._squash_ws`（`:491`）已被 `outputs_equal` 取代 → 删除

### 5.3 并发安全

以下全局结构**跨线程无锁访问**，必须加锁或改为线程封闭：
`core/cph_state._live/_live_exe/_temp_dirs`、`cph_stress._sessions`（`:49`，代码注释自认有 race）、`core/cph_settings` 的 7 个非测试字典、`core/cph_checker._compiled/_failed`、`test_manager._compile_cache`。

### 5.4 视图生命周期

`plugin_views()` / `cleanup_on_exit()` 只识别 4 类键，**交互终端页与对拍页不在覆盖范围内** → 统一到一个注册表，卸载时一次清干净。

### 5.5 测试质量

`tests/run_tests.py` 现有 **288 行是"源码字符串匹配"式断言**（如 `'kill_all_live()' in _unload_src`），验证的是文本不是行为。**要求**：每个 P0/P1 修复都必须配一个**行为测试**（真实进程或真实文件），字符串匹配式断言只允许作为补充。

---

## 6. 实施计划（分阶段，每阶段可独立发布）

### 阶段 0：止血（不改架构）
P0-1 空测试点挂死 → P0-2 WER 错误模式 → P0-3 `_reap` 守卫 → P0-4 退出码判定 → P0-5 统计落盘 → P0-6 BOM 容错 → P0-7 编码统一。
**出口**：`run_tests.py` 0 失败 + 7 条验收用例全部通过。

### 阶段 1：美术重做（用户立刻可见）
单一 CSS + 亮暗双分支 → 设计 token 落地 → 卡片结构重排（数值右对齐 + 上限参照）→ 判定符号系统 → hover/热区 → 详情页版式 → 删死色板与失效 CSS。
**出口**：4.3 全部验收标准通过，附亮/暗/灰度三张对比截图。

### 阶段 2：判题内核统一
抽 `cph_judge.py` → 五条路径接入 → 交互补输出上限与崩溃识别 → 对拍补内存/OLE → benchmark 读设置 → `ole_size` 定去留。
**出口**：同一组用例在五条路径结论一致的行为测试全绿。

### 阶段 3：性能
PCH 可选开关 → 面板增量重建 + HTML 缓存 → 判定一次分词 → diff 移出 UI 线程 → 产物/指纹缓存 → 内存峰值改 OS 级 → 线程池与 join。
**出口**：第 3 节每项指标达标，`check_perf.py` 覆盖。

### 阶段 4：架构拆分
按 5.1 拆层，`test_manager.py` 降到 < 800 行 → 消除 5.2 全部重复 → 5.3 加锁 → 5.4 视图注册表统一。
**出口**：无函数 > 150 行（除测试），无跨线程无锁全局，重复实现清零。

### 阶段 5：发布
`messages.json` + `messages/6.0.0.txt` + README/README_CN + RELEASE_NOTES_CN + `package-metadata.json` 同步；`tools/package.py` 打包验证。

---

## 7. 交接给实现 agent 的工作方式

1. **一次只做一个阶段**，每个阶段结束时跑 `python tests/run_tests.py` 并贴出结果。
2. 每个 P0 修复必须先写**能复现该缺陷的失败测试**，再改实现（红 → 绿）。
3. 不得顺手重构无关代码；发现新问题写进本文件的"待办"附录，不要擅自扩大范围。
4. 涉及美术的改动必须附**真实 Sublime 截图**（亮/暗主题各一张）。
5. 任何会改变用户可见行为的改动，必须同步更新 `RELEASE_NOTES_CN.md`。

---

## 8. 交接附录（评审结论，写给实现 agent）

> 评审人：架构/美术评审。日期：2026-12-26。本节是对你上一轮报告的答复，以及你必须知道的新事实。
> 读完本节再动手；美术部分**已由评审人完成**，你不要改 `Highlight/` 与 `test_manager.py` 的渲染部分。

### 8.1 对你四个问题的答复

1. **美术**：已由评审人完成并安装。新增设置 `panel_theme`（`"modern"` 默认 / `"classic"` 原版外观），
   原主题文件在 `Highlight/classic/`（从 git HEAD 原样取回，字节未改）。你不需要动美术。
2. **抽 `core/cph_judge.py`**：**要做，作为阶段 2 单独一轮**。当前逐点修补没有解决根因——五条路径
   （串行/并行/交互/对拍/benchmark）仍各写一套判定。验收标准不变：同一组用例在五条路径上结论一致的
   **行为测试**必须存在。
3. **拆 `test_manager.py` 到 800 行以下**：**本轮不做**，放阶段 4。要求纯代码移动、每抽一个模块测试全绿。
4. **改断言**：可以接受，前提是每条被改的断言都有行为测试顶替（`tests/test_p0.py` 的 18 项已核对存在）。

### 8.2 你必须修的回归（不是你报告里的，是评审跑出来的）

**`looks_like_crash` 的扫描成本不再随输出保持平摊**

- 测试：`looks_like_crash: the scan stays flat as the output grows`
- 实测：**1 MB 3.1 ms → 4 MB 48.8 ms**（4 倍数据、约 15 倍耗时）。阈值是 `1MB × 3 + 15 = 24.3 ms`。
- 原因：你加的"中段崩溃行扫描"让扫描遍历了整条输出。窗口化扫描原本是平的。
- 你在报告里写的是"有界，保持平摊成本"——与实测不符，请以实测为准。
- 要求：恢复平摊（只扫固定窗口 + 有上限的抽样行），或把阈值与实现一起改成能自证的形状；不要靠放宽断言过关。

**P0-2 的 500 ms 阈值会抖**（`tests/test_p0.py`）

- 实测出现过 0.953 s 失败、空闲时通过。崩溃回收实测 ~0.34 s，旧的 WER 路径是 ~5 s。
- 建议改成"显著快于旧路径"（如 < 2 s）而不是绝对 0.5 s，否则在负载下会变成偶发红灯。

### 8.3 美术部分的硬约束（改渲染前必读）

评审在真机上踩到的坑，都会静默失败——**minihtml 丢弃整份样式表时不报错**：

1. **不要写 `text-decoration`**。第一批构建里，所有带 `text-decoration: none` 的规则（`.test` / `.config` /
   `.config-run` / `.config-action` / `.config-detail` / `.config-stop` / `.config-jump`）**整条被丢弃**，
   芯片退回默认链接样式（蓝色 + 下划线 + 视图字体）。不带该声明的规则（`.verdict-badge` / `.verdict-*` /
   `.test-accept` / `.runtime-info`）全部正常。
2. **不要写 `font-size` / `font-family`**：面板必须继承用户的 Sublime 字体。
3. 样式表已按 `/*@block*/` 拆成多个 `<style>` 块（见 `Highlight/test_interface.py` 的 `_blocks`），
   目的是把"某一块解析失败"的损失限制在该块内。**新增规则请放进独立块**，不要往第 1 块里塞新语法。
4. 未经真机验证的 minihtml 构造不要进第 1 块（只放原样式表已证明可渲染的写法）。

### 8.4 性能：距离巅峰还差什么（评审结论，2026-12-26）

**结论：没有到巅峰。** 已落实的只有判定侧的几项，面板与编译这两块最大的固定成本都还在。
按"每次 Run 的固定成本"排序，缺口如下（括号内是本轮评审实测或代码确认的事实）：

| 优先级 | 缺口 | 现状 | 目标 |
| --- | --- | --- | --- |
| P0 | **编译耗时** | `<bits/stdc++.h>` + `-O2` 实测 **3.06 s**；加预编译头后 **1.35 s**（PCH 一次性构建 6.5 s） | 提供可选 PCH 开关（默认关），把每次 Run 的固定成本砍掉一半以上。这是目前最大的一项。 |
| P0 | **面板重建** | `update_configs` 每次刷新重建**全部** phantom；每点最多 4 段 64 KB 预览，100 个点约 25 MB minihtml | 按 `only_ids` 增量重建 + 对 (test, 内容哈希) 缓存已转义 HTML |
| P1 | **详情页 diff** | 8 MB 输出在 **UI 线程**建行列表跑 `SequenceMatcher`（上限 `_DIFF_CELL_BUDGET` 兜底） | 移到工作线程；先按块哈希定位差异区间，只对区间建行 |
| P1 | **多答案判定** | 已改为一次分词（这一项已做） | 保持；补一个 1 MB × 8 答案的回归 |
| P1 | **产物路径 / 编译指纹** | 已按目录 mtime 与 (mtime,size) 缓存（这一项已做） | 保持 |
| P2 | **输出截断** | `_cap` 每块 `utf8_len` 仍可能重复编码 | 每块只编码一次并复用 |
| P2 | **并行池线程** | 每 worker 3–4 线程，feed 线程从不 join | 统一线程池、全部 join，超时按 TLE |
| P2 | **内存峰值** | 25 ms 轮询采样，短命程序峰值被低估 | 改用 OS 级峰值（Windows `PeakWorkingSetSize` / POSIX `getrusage`） |
| P2 | **折叠** | `fold_outputs` 对整份已累积输出重算 `utf8_len` | 增量累加字节数 |

**验收要求**：`tests/check_perf.py` 必须为上表每一项提供回归；P0 两项必须有实测数字（编译耗时、100 点面板刷新耗时）。

### 8.5 当前测试状态

`python tests/run_tests.py` → 1260 项，**1 失败**（即 8.2 的 `looks_like_crash`）。
美术相关的新增断言（不使用不支持的 CSS、每个判定都有非颜色线索、主题切换、模板无死参数）全部通过。
