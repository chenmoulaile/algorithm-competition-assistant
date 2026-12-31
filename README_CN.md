# Algorithm Competition Assistant

Sublime Text 4（build 4095 及以上）的算法竞赛本地测评插件。在源码文件里按 `Ctrl+Alt+B`，
它按你配置的编译命令和运行命令跑测试点，给出判定、用时和内存；点 `详情` 能看到输入、
期望输出、实际输出、标准错误输出，以及逐行差异。

**适合谁**：在 Sublime Text 里刷题、想不离开编辑器完成"编译 → 跑样例 → 看差异"的人。
改动的重点在本地判题：内存和超时按真实进程测量，运行错误尽量定位到源码行，编译有缓存，
另外补了文件输入输出（NOI / CSP-S）、抓题、对拍、练习统计这些本地调试会用到的功能。
它不解题，也不联网判题。

**五分钟上手**：打开源码文件 → 按 `Ctrl+Alt+B` 运行 → 点 `详情` 看差异。完整步骤见下文
「上手」一节。

这个插件是 [FastOlympicCoding](https://github.com/Jatana/FastOlympicCoding) 的 fork。
运行面板、测试点编辑、对拍和 Competitive Companion 监听的骨架来自原项目，快捷键也沿用
原来的布局。判题结果的显示方式参考了 VSCode 的
[cph-ng](https://github.com/langningchen/cph-ng)，浏览器导入的思路参考了
[FastOlympicCodingHook](https://github.com/DrSchwad/FastOlympicCodingHook)。

英文简介见 [README.md](README.md)，逐版本改动见
[RELEASE_NOTES_CN.md](https://github.com/chenmoulaile/algorithm-competition-assistant/blob/main/RELEASE_NOTES_CN.md)。
注意：GitHub 自动生成的源码压缩包（zip / tar.gz）按 `.gitattributes` 的 export-ignore
规则裁掉了 `RELEASE_NOTES_CN.md` 和 `tests/`，直接下载压缩包的用户请到上面这个在线地址
阅读。

## 安装

### 文件夹安装（想改代码就用这个）

1. 克隆或下载仓库；
2. 把整个文件夹放进 Sublime 的 `Packages` 目录，目录名随意；
3. 重启 Sublime。

Sublime 不热重载插件，改了 `.py` 要重启才生效。

### Package Control

`Ctrl+Shift+P` → `Package Control: Install Package` → 搜
`Algorithm Competition Assistant`。装完即用，升级走 `Package Control: Upgrade Package`。

Package Control 装的是 `Installed Packages/…sublime-package`，`Packages/` 下没有对应的
文件夹。要改配置，用 `Preferences → Package Settings → Algorithm Competition Assistant →
Settings`：左边是只读的默认值，右边是可编辑的
`Packages/User/Algorithm Competition Assistant.sublime-settings`，保存后升级不丢。

**两种方式不要同时用。** `Packages/` 下同时有同名文件夹和 zip 时，Package Control 升级
zip 会把那个文件夹清空，现象是"改了代码、重启、什么都没变"。启动时会在控制台和状态栏
提示检测到两份安装，`Ctrl+Alt+Shift+D` 会写明当前加载的是文件夹还是 zip。

## 从文件夹导入测试样例（重点）

如果题目目录里已经有一组或多组 `.in/.out` 文件，可以直接批量导入，不需要逐个打开。

### 推荐的目录结构

最简单的格式是输入和答案同名：

```text
2026 NOIP 模拟赛 Day 2/
└── B/
    ├── 1.in
    ├── 1.out
    ├── 2.in
    ├── 2.out
    ├── 3.in
    └── 3.out
```

也支持 `.ans`、`.in.txt`、`.out.txt` 和 `.ans.txt` 后缀，例如 `1.in.txt` 会匹配 `1.out.txt`。答案文件可以缺省；缺少答案的测试点仍会导入，只是需要之后手动填写标准答案。

### 操作步骤

1. 先在 Sublime Text 中打开对应题目的源代码，例如 `B.cpp`。
2. 打开命令面板（`Ctrl+Shift+P`），搜索 **Algorithm Competition Assistant: Import Tests**，或从 ACA 菜单进入导入功能。
3. 选择 **Import from folder（从文件夹导入）**。
4. 在路径输入框中输入样例文件夹路径，例如 `D:\\Contest\\2026 NOIP 模拟赛 Day 2\\B`，按 Enter。
5. 插件扫描该目录下的 `.in` / `.out` 文件对，合并到当前源文件对应的测试点中，并刷新 `-run` 测试面板。

Windows 用户也可以直接从资源管理器复制文件夹路径粘贴。路径带空格时，资源管理器通常会自动附带一对英文双引号；插件会自动去掉这对引号并规范化路径。

**注意：** 请选中存放样例文件的那个文件夹（例如 `B`），而不是把文件夹当成单个输入文件导入。若使用 **Import from file（从文件导入）** 时误选了文件夹，插件现在会转交给批量文件夹导入流程。

### 常见问题

- **提示找不到 .in 文件：** 检查所选目录的这一层是否直接包含 `1.in`、`2.in` 等文件。当前批量导入扫描所选目录，不会自动递归进入更深层子目录。
- **只有输入，没有答案：** 仍然可以导入；之后在测试卡片上编辑答案即可。
- **重复导入：** 插件按输入内容合并已有测试点，不会简单地重复追加相同输入；已有手工答案不会被覆盖。
- **中文乱码：** 导入支持 UTF-8、UTF-8 BOM、UTF-16 和 GB18030/GBK 常见编码。

## 上手

1. 打开 C++ 源码文件。默认配置只覆盖 C++，编译器要在 `PATH` 上。
2. `Ctrl+Alt+B` 运行。右侧面板每个测试点一张卡片，卡片上是 verdict、用时、内存；
   题目的时限 / 内存限制只在面板最上方显示一次（`TL 2000ms · ML 256MB`），卡片里不重复。
3. 点 `详情` 看完整内容。点 `编辑` 打开输入和标准答案两个标签页，在答案页保存后会
   自动重判。
4. 命令面板搜 `Algorithm` 能看到全部命令，`View → Algorithm Competition Assistant`
   里有同样的一套。

顶部菜单栏还有 `ACA` 菜单（与 `Preferences` 同级），运行、抓题、工具等常用入口都在里面，
新手可以从这里开始。

默认 C++ 编译命令是 `g++ … -std=c++17 -O2`。**`-O2` 不要省**：没优化时，一个正确的程序
也可能跑到超时。

## 判题

### 判定标记

| 标记 | 含义 |
| --- | --- |
| `AC` | 通过 |
| `WA` | 输出与答案不一致 |
| `TLE` | 超过时限，进程已被终止 |
| `MLE` | 峰值内存超过上限 |
| `RE` | 非零退出、崩溃或触发断言 |
| `PE` | 内容一致，空白或换行不同 |
| `PC` | 部分正确（checker 判定，退出码 7） |
| `CE` | 编译失败 |
| `SK` | 被手动停止 |
| `UKE` | 没有得出结论，例如程序没启动起来 |

`CE` 和其它判定不一样：**编译失败是面板级状态**。它只显示在运行面板的编译条上，不写入
`<名>__tests`，重启后不会还原；其余判定都随测试点保存，重开文件还能看到。

运行结束后卡片下面有 `accept` / `decline`：前者把当前输出记成正确答案，后者记成错误
答案。同一题可以有多个被接受的答案，判题时匹配其中任意一个都算通过。

### 时间和内存

计时从进程创建成功开始，到第一次观测到进程退出为止。插件自己的开销不算在你的程序头上：
`Popen`、抽干管道、读 stderr、停内存采样器都在计时区间之外。喂 stdin 的时间算你的，
评测机上那也是程序在读。串行和并行用同一套口径，同一个二进制不会一边 TLE 一边 AC。

时限是严格比较的。唯一多出来的是最多 50 ms 的观测余量，它决定"多久之后动手杀"，
不决定程序能跑多久。

内存取进程峰值。Windows 用 `GetProcessMemoryInfo`，Linux 读 `/proc/<pid>/status` 里的
`VmHWM`，macOS 用 `libproc.proc_pid_rusage`。超限判 `MLE`。

超时由看门狗终止整个进程树，死循环和它 fork 出来的子进程都会被收掉。

用了时限 90%–99% 的通过会有一条状态栏提醒。只提醒，不改判定。

### 运行错误定位

程序崩溃时，插件先在输出里找位置：`-fsanitize` 的诊断或 gdb 回溯都能解析出
`文件:行`，卡片和状态栏都会显示，点一下跳到源码。定位到行时，运行面板对应的卡片上会
直接出现一个红色的 `↗ 文件:行` 小标签，点它就能跳到那一行，不用先打开详情。

C++ 的裸段错误本身不带行号。这种情况插件会用 gdb 回放崩溃现场，从调用栈里找属于你自己
的那一帧。默认的 Release 构建现在也带 `-g` 调试符号（只在二进制里加符号表，**不影响
运行速度**），所以裸段错误在默认模式就能定位到行。只有想让有符号溢出、数组越界这类
原本不崩的未定义行为也变成 RE 时，用 `Ctrl+Alt+G` 切到 Debug。

默认的 `build_mode` 是 `"auto"`：平时用 Release（`-O2`，速度最快、计时与评测机
可比）；某个文件某次运行跑出 RE 后，该文件的下一次运行自动切到 Debug 把越界 / 有符号
溢出 / 断言失败查出来并给出崩溃行，那次运行如果没有 RE 就自动切回 Release。手动用
`Ctrl+Alt+G` 选过模式的文件以手动选择为准，自动模式不会改它；也可以把设置写成
`"release"` 或 `"debug"` 固定住。

Debug 模式加的是
`-g -fsanitize=undefined -fsanitize-trap=undefined -fno-omit-frame-pointer -D_GLIBCXX_ASSERTIONS`。
用 trap 形式是因为它不需要运行库：MSYS2 的 mingw 没带 `libubsan`，普通的
`-fsanitize=undefined` 会链接失败。有符号溢出、栈数组越界、除零会变成非零退出码判
`RE`，`std::vector` 越界由断言宏报出来。

堆越界不在默认覆盖范围内。需要的话自己往 `compile_cmd` 里加 `-fsanitize=address`，
前提是工具链有 `libasan`。

### 编译

编译有缓存：源文件（含本地 `#include "..."`）和编译命令都没变时跳过编译，
`Ctrl+Alt+Shift+R` 强制重编。

**`-std` 自动升档，默认不动。** 升档逻辑由 `auto_std_switch`（默认开）和 `std_floor`
（默认 `c++17`）控制，但它的起跳条件是 `compile_cmd` 里写了一个比 `std_floor` 高的
`-std`。默认配置下两者都是 `c++17`，阶梯为空，**开箱不会自动升档**，也不会去试
C++20 / 23——编译命令写什么标准，就用什么标准编。

把 `compile_cmd` 里的 `-std` 写高的用户（例如 `-std=c++23`）才会用到这套机制：插件先从
`std_floor` 那一档编起，只有编译器自己说"这个要 C++NN 才有"（或源码里出现只有新标准才
有的头文件）时才升档，最高升到你写的那一档，编得过的档位记在测试数据旁边的
`<名>__tests.std` 里。这样做有具体原因：解析 `<bits/stdc++.h>` 的耗时随标准上升，
开发机上 `-fsyntax-only` 实测 c++17 1.29 s、c++20 2.43 s、c++23 2.53 s，写死 c++23
等于每次重新编译多等一秒多。普通的语法错误不会触发重试，报错原样给你。

多文件编译用 `extra_sources`（glob）和 `include_dirs`，在编译命令里用
`{extra_sources}` / `{include_dirs}` 占位。

### 多套编译配置与编译器自动选择

C++ 默认提供 `Release`、`Debug`、`ASan` 三套配置。打开命令面板，执行
`Algorithm Competition Assistant: Select build profile`，即可切换当前源文件的编译配置。
选择结果按源文件记忆；编译缓存会把最终编译命令纳入指纹，切换配置后会自动重新编译。

默认配置在 GCC 和 Clang 都可用时优先选择 GCC；如果找不到 GCC，则自动选择 Clang。
可在 User Settings 中设置 `compiler_preference` 为 `"gcc"` 或 `"clang"` 强制指定。
当前自动适配覆盖 GCC / Clang 的命令语法；MSVC 的 `cl.exe` 参数和产物规则不同，
请先为 MSVC 单独写一套自定义 `compile_cmd`，不要直接把 GCC 命令交给 MSVC。

自定义配置写在对应语言的 `run_settings` 项中，例如：

```json
"build_profiles": {
  "Release": {
    "compile_cmds": {
      "gcc": "g++ \"{source_file}\" -std=c++17 -O2 -o \"{file_name}.exe\"",
      "clang": "clang++ \"{source_file}\" -std=c++17 -O2 -o \"{file_name}.exe\""
    }
  },
  "Fast local": {
    "compile_cmd": "g++ \"{source_file}\" -std=c++20 -O3 -march=native -o \"{file_name}.exe\""
  }
}
```

每个配置可以是单条 `compile_cmd`，也可以用 `compile_cmds` 按编译器分别指定命令。
当前 profile 选择命令不会再叠加旧的 Debug / Release 自动改写，命令中的编译参数完全由配置本身负责。

## 大样例与防卡死

插件会把测试输入完整送入程序，但不会把整份大样例无条件塞进 Sublime 的 Minihtml 卡片：
- 标准输出仍受 `max_output_bytes` 限制（默认 8 MiB），超出部分不再无限收集；
- 输入、答案、实际输出和错误输出在详情页中按 `large_sample_preview_chars` 截取预览（默认 65536 字符），不会因为一个超大字符串生成巨型 HTML；
- stdin 使用分块写入，避免大样例遇到短写时反复复制剩余数据；
- 预览截断不代表送给程序的数据被截断，程序仍会收到完整测试输入。

如果你确实需要查看完整输入或输出，可以使用复制测试输入 / 复制实际输出命令，或直接查看对应的测试数据文件。需要注意，`max_output_bytes` 是输出保护上限，不建议为了大输入而把它设成很大的数。

`large_sample_preview_chars` 只影响界面预览，不影响判题数据：

```json
{
  "large_sample_preview_chars": 65536,
  "max_output_bytes": 8388608
}
```

## 详情页

`详情` 打开的是一个真实的编辑器标签页，文字可以选中、复制。里面有：

- 输入、期望输出、实际输出、差异、信息、标准错误输出，每块一张可折叠的卡片；
- 输入和答案的行数与字节数；
- 配了 `subtasks` 时，这个测试点属于哪一组、那组得了多少分；
- 文件输入输出题会写明通道，例如 `add.in -> add.out`。

每个测试点的运行历史仍然记在 `<名>__tests.hist` 里（保留最近 20 次），详情页不显示
这些派生数字。

点区块名折叠或展开。重跑后自动刷新时会保留折叠状态。

颜色用 region 和卡片头实现，不改缓冲区内容：选中、复制、粘出去的文字和看到的一致。
设 `"detail_rich": false` 回到无卡片、无颜色的纯文本详情；`"detail_style": "phantom"`
是旧的嵌入式面板，那种模式下文字不能选中。

详情页和运行面板共用右侧那一列，列宽由运行面板的卡片决定。运行面板的宽度自动跟着内容走：
卡片放不下时会加宽，内容变短时也会收窄，上下限是 8% 窗口宽和 `max_panel_width_ratio`
（默认半个窗口）。手动拖动分隔条后，下次面板刷新或切回运行面板时会按内容重新自适应；
唯一例外是详情页在前台时不会被收窄。

## 文件输入输出（NOI / CSP-S）

有些题要求 `freopen("add.in", "r", stdin)`、结果写到 `add.out`，用管道喂样例跑不起来。
这类题按题设置一次即可：`View → Algorithm Competition Assistant → Problem → This
problem reads/writes files`，两个文件名会按源码名预填（`add.cpp` → `add.in` /
`add.out`），通常连按两次回车。

设置存在测试数据旁边的 `<名>__tests.io` 里，只对这一题生效，重启不丢。

运行时，样例被写进临时目录的 `add.in`，程序也在那个目录里启动，所以 `freopen` 找得到；
答案从程序写出的 `add.out` 读回来判。你的题目目录不会被写入。程序没写出文件时会直接
说明，而不是拿空输出判一个 WA。

限制：文件模式下对拍会拒绝开始。对拍靠管道喂数据，三方程序都按文件读写的话看不到数据，
每轮都会"一致"。要本地对拍就把三份程序改成 stdin/stdout。RE 的 gdb 回放同理，行号仍
可用，文件读取会失败。

另外，`run_cmd` 里如果用相对路径调产物（`./a.out`），文件模式下会找不到——程序是在
临时目录里启动的。默认设置用的是 `{source_file_dir}` 绝对路径，不受影响。

### 导出失败测试点

在命令面板执行 `Algorithm Competition Assistant: Export failed tests with diagnostics`，
输入目标目录即可只导出已经判定为失败的测试点。导出目录中会包含：
- `.in`：测试输入；
- `.ans`：标准答案（如果有）；
- `.actual`：程序最近一次实际输出；
- `.stderr`：程序标准错误输出（如果有）；
- `manifest.json`：测试点编号、判定、运行时间和内存信息。

该命令不会导出尚未运行或仍在运行的测试点，也不会把 AC 测试点混入失败样例目录。

### 对拍反例自动缩减

对拍发现 WA / RE 后，默认会在后台自动尝试缩减反例；也可以在命令面板执行
`Algorithm Competition Assistant: Minimize last stress counterexample` 手动重试。

插件会在独立临时目录重新编译待测程序和标准程序，然后：
1. 尝试按行删除输入块（Delta Debugging）；
2. 尝试把数字缩小到 0、1、-1 或原值的一半；
3. 每次修改后都重新运行程序，只有仍能复现原问题的候选输入才会保留；
4. 将更小的反例保存到测试数据，并显示原始长度和缩减后长度。

缩减过程在后台执行，不会阻塞编辑器。可通过 `stress_auto_minimize` 关闭自动缩减，
用 `stress_minimize_max_attempts` 与 `stress_minimize_time_limit_seconds` 限制尝试次数和总耗时。
当前版本暂不对自定义 checker（SPJ）反例执行缩减；如果源代码或编译环境已经改变、原反例无法复现，
插件会停止而不会覆盖原始样例。

尝试次数上限由 `stress_minimize_max_attempts` 控制（默认 320，最大 2000）；先分配约三分之二给按行缩减，剩余预算用于整数简化。超大反例在对拍页面中也只显示预览，完整输入仍保存在测试数据中。

## 对拍

准备三个文件，放在同一目录：

- 你的程序：当前打开的文件；
- 标准程序：暴力或题解，默认找 `std.cpp`；
- 生成器：往 stdout 打印一组随机数据，默认找 `gen.cpp`。

在源码视图按 `Ctrl+Alt+S`。正解和生成器从哪来由 `stress_file_source` 决定：

- `pick_once`（默认）：同目录找到一对匹配文件就先用它，不问；没有才第一次问你，选完记在
  `<名>__tests.stress`，以后直接开跑；
- `same_dir`：只在同目录按文件名主干找，平时不弹窗。正解匹配文件名含 `std` / `brute` /
  `bf` / `baoli` / `sol` / `standard` / `correct` / `right` / `暴力` 之一的，生成器匹配
  含 `gen` / `data` / `maker` / `make` / `rand` / `random` / `generator` / `shuju` /
  `生成` / `数据` 之一的；找不到时会提示搜索过的目录，并弹出文件选择框让你手动指定；
- `auto`：同目录找不到就用设置里手填的 `stress_std_file` / `stress_generator_file`
  （这两个键插件不自动写入），仍不确定才问。

选到同一个文件会被拒绝：程序跟自己比，每轮必然一致。

结果在 `<文件> -stress` 页面里滚动显示。发现不一致就停下，打印输入、两边的输出和逐行
差异；跑满轮数则报告通过。`Ctrl+Alt+Shift+S` 停止当前页这一场，立即生效。多个文件可以
同时对拍，各自有页面。

生成器有独立时限（`stress_generator_time_limit_seconds`，默认 10 秒）。造数据通常比
解题慢，用程序时限卡它会把"生成器超时"误判成失败。超时会跳过该轮，连续 3 次才停。

配了 `checker` 时由 checker 判定，多解题和浮点题不会被逐行比对误报；没配时
`float_tolerance` 生效。

## Competitive Companion

装好浏览器扩展，Sublime 启动后约 1.2 秒开始在 `12345` 端口监听（`companion_auto_listen`，
默认开），不用先打开文件。扩展的端口列表里要加入 `12345`，这一步在浏览器里，插件
代劳不了。

一次点击送去哪儿，有两种：

- `Ctrl+Alt+L`：按题面新建 `<题名>.cpp`，存好样例和限制，然后停下——不编译、不跑。
  代码还没写，跑没有意义；
- `Ctrl+Alt+F`：把样例送进当前文件并立刻跑一遍。

`companion_target` 决定默认行为，右键菜单和命令面板里两项都有。`new_file` 模式下
"固定目标文件"不生效，一题一个文件就是这个模式的意思。

列表页要注意：AtCoder、洛谷的题目列表页点一次会把整包题目都发过来（实测 7 个请求），
里面是好几道**不同的题**，这种页面用 `Ctrl+Alt+L`；用 `Ctrl+Alt+F` 的话，这几道题的样例
会全并进当前那个文件。但对**同一道题**（题名 + URL 相同）重复抓取时，会先清空该题的旧
样例，再写入新样例。同一文件的重复自动运行会合并成一轮（2 秒防抖），不会连编七次。

新文件建在哪，按顺序取第一个能用的：`auto_create_dir` → 执行命令时那个 cpp 的目录 →
当前文件所在目录 → 工作区第一个文件夹。注释头可以用 `auto_create_header` 自定义，
占位符是 `{problem}` `{url}` `{time}` `{memory}`。

点扩展没反应时，打开 `companion_debug_log` 再点一次，日志在
`Data/Log/aca-companion.log`。日志里有 `refused 403 origin=…` 说明请求到了但被本地鉴权
挡了；日志完全没动，多半是扩展的端口列表里没有 `12345`。

## 交互题

自动交互（`interactor`）之外还有一个手动终端：`Ctrl+Alt+Shift+X` 打开一个 scratch 视图
运行当前程序，输出实时上屏，`Enter` 发一行输入，`Ctrl+D` 发 EOF，`Ctrl+X` 停程序。
自己当交互器的场合用这个。

`interactor` 按 testlib 约定接：`interactor <输入> <输出> <答案>`，从 stdin 读选手输出、
往 stdout 写发给选手的内容，退出码即判决。

## 其他工具

| 工具 | 入口 | 干什么 |
| --- | --- | --- |
| Benchmark | `Ctrl+Alt+Shift+K` | 当前测试点跑 N 次（`benchmark_runs`，默认 5），报最快、平均、最慢。 |
| 机器校准 | 命令面板 `Calibrate this machine's speed` | 算出本机相对参考评测机的速度系数，状态栏显示等效时限。判题仍按你设的原始时限。 |
| 练习统计 | 命令面板 `Show practice statistics` | 总览、Solved 总数、判题分布（总计）、按日统计、对拍轮数（总计）、总时长，以及"需练习"列表里每题的尝试次数、首次 AC、对拍轮数。数据在本插件自己的文件里。 |
| 比赛计时器 | `Ctrl+Alt+Shift+T` | 状态栏倒计时，剩 30 / 10 / 5 分钟各提醒一次。默认时长 `contest_duration_minutes`（120 分钟），0 表示每次手输。 |
| 模板片段 | `Ctrl+Alt+T` | 光标停在关键字后展开。查找顺序：`algorithms_base` 目录 → `templates` 字典 → 内置片段（fastio / main / bf / debug / testlib）。 |
| 环境自检 | `Ctrl+Alt+Shift+D` | 编译器、端口、路径、资源，另附一段可以粘进 issue 的 Markdown 报告。 |

## 快捷键

绑定随包加载，不写进你的 keymap；禁用或卸载插件时按键会自动还回去。`Ctrl` 和 `Alt`
都是字面按键，macOS 上是 Control + Option（包里没有 `super+`）。设
`"enable_keybindings": false` 可以整体让出键位。例外是测试编辑视图内部的按键
（`Enter` / `Ctrl+D` / `Ctrl+X` / `Ctrl+Alt+B`）：它们只按视图的 selector / `edit_mode` 把关，
不受这个设置影响，仍然可用。

| 按键 | 功能 |
| --- | --- |
| `Ctrl+Alt+B` | 运行测试 |
| `Ctrl+Alt+Shift+B` | 跑完全部，失败也继续 |
| `Ctrl+Alt+R` | 只重跑失败的测试点 |
| `Ctrl+Alt+Shift+R` | 强制重编后运行 |
| `Ctrl+Alt+Shift+P` | 并行跑全部（`parallel_workers`，默认 4） |
| `Ctrl+Alt+Shift+X` | 交互终端 |
| `Ctrl+Alt+I` | 从文件导入测试 |
| `Ctrl+Alt+V` | 用剪贴板新增测试点 |
| `Ctrl+Alt+E` | 导出为 `.in` / `.out` |
| `Ctrl+Alt+C` / `Ctrl+Alt+Shift+C` | 复制期望 / 实际输出 |
| `Ctrl+Alt+M` | 键盘选测试点，再选操作 |
| `Ctrl+Alt+S` | 开始对拍 |
| `Ctrl+Alt+Shift+S` | 停止当前对拍页 |
| `Ctrl+Alt+L` | Companion：一题一个新文件 |
| `Ctrl+Alt+F` | Companion：送进当前文件并运行 |
| `Ctrl+Alt+Shift+L` | 停止 Companion 监听 |
| `Ctrl+Alt+Shift+F` | 从 URL 抓题 |
| `Ctrl+Alt+Shift+V` | 题面转 Markdown |
| `Ctrl+Alt+Shift+K` | Benchmark 当前测试点 |
| `Ctrl+Alt+Shift+T` | 比赛计时器 |
| `Ctrl+Alt+G` | Debug / Release 切换 |
| `Ctrl+Alt+Shift+D` | 环境自检 |
| `Ctrl+Alt+J` | 跳到第一个错误位置 |
| `Ctrl+Alt+T` | 展开模板片段 |
| `Ctrl+Alt+P` / `Ctrl+K, Ctrl+P` | 收起 / 恢复运行面板 |
| `Ctrl+Alt+Shift+H` | 隐藏 / 显示测试卡片 |

`Ctrl+Alt+T` 只在 C++ 文件（`source.c++`）里生效；其它语言可以从命令面板调用。

在插件的测试编辑视图里（`source.TestSyntax`）：`Enter` 插入行，`Ctrl+Enter`
新建测试，`Ctrl+V` 粘贴，`Ctrl+X` 停进程，`Ctrl+D` 删除测试，`Ctrl+Shift+Up/Down`
交换顺序。

## 设置

五个设置面板在 `View → Algorithm Competition Assistant` 菜单里（前四个在 `Settings`
子菜单，最后一个在 `Problem` 子菜单），改的就是设置文件里那几个键，改完立刻生效：

| 面板 | 管什么 |
| --- | --- |
| `Verdict rules` | 浮点容差、PE 是否算 AC、第一个失败是否停、判题时是否忽略 stderr |
| `Stress test options` | std / gen 从哪来、挑文件方式、反例是否存成测试点、轮数、每轮时限 |
| `Competitive Companion options` | 默认送哪儿、启动是否自动监听、是否记录点击日志 |
| Panel width options | 运行面板列宽是否自动跟随内容、最大宽度比例，以及卡片样式（第三行：`full` 判题卡片 / `classic` 原插件那种没有 verdict 徽章的简洁小卡片） |
| `This problem reads/writes files` | 这一题按 stdin 还是按文件，以及文件名 |

`companion_auto_listen` 是其中唯一要下次启动监听才生效的一项；端口同理，只在启动监听时
读一次。

设置示例：

```json
{
	"language": "zh",
	"run_settings": [
		{
			"name": "C++",
			"extensions": ["cpp"],
			"compile_cmd": "g++ \"{source_file}\" {extra_sources} {include_dirs} -std=c++17 -O2 -o \"{file_name}.exe\"",
			"run_cmd": "\"{source_file_dir}/{file_name}.exe\" {args}",
			"time_limit_ms": 2000,
			"memory_limit_mb": 256
		}
	],
	"float_tolerance": 0,
	"max_output_bytes": 8388608
}
```

其余设置项的注释都在 `Algorithm Competition Assistant.sublime-settings` 里。

### 面板主题

`panel_theme` 选面板长什么样。三个主题功能完全一样，只差外观：

| 主题 | 特点 |
| --- | --- |
| `modern`（默认） | 安静：全部通过时没有底色，只有失败行整行变红；耗时/内存接近时限才变色；WA 卡片直接写出第一处差异 |
| `rail` | 竖轨：颜色只出现在每行左侧一条 4px 竖轨上，一列竖轨从上排到下，判定一眼扫完 |
| `classic` | 原版外观，与 5.1.0 完全一致 |

改完重新 Run 一次即可看到效果。

`pch_enabled`（默认关闭）是另一个新设置：开启后第一次编译会先花几秒预编译
`<bits/stdc++.h>`（GCC 生成 `.gch`，Clang 生成 `.pch` 并用 `-include-pch` 加载），
之后每次编译的编译时间约降到一半以下。编译器不带 `<bits/stdc++.h>` 时（例如 macOS
上 Apple Clang 配 libc++），会自动改用一组可移植的标准 C++ 头文件预编译。

## 界面语言

默认中文，`"language": "zh"`。切英文的入口：`View → Algorithm Competition Assistant →
Settings → Switch language (中/EN)`（旁边就是 `Switch to English`），或命令面板里的
`Algorithm Competition Assistant: Switch to English`。状态栏、弹窗和面板文案会跟着变；
命令面板里只有五个设置面板和运行模式命令的描述跟随语言，其余命令标题是固定英文。
菜单项是静态 JSON，不跟语言，文案一律英文——例外是三个入口特意带上中文标注
（语言切换的两个入口和中文说明入口），方便中文用户找得到。

界面切到英文后，详情页 `[信息]` 区块里插件自己写的判决附言（RE 位置、输出截断提示、
TLE 原因）可以仍然用中文：设 `"message_language": "zh"`（默认 `"auto"`，跟随界面）。
这些话是"下一步该看哪里"的结论，读错比读慢更伤。checker 程序自己打印的原文不受影响。

## 已知限制

- macOS 的内存是单进程采样得到的峰值，不是内核统计的峰值 RSS，可能比活动监视器略低。
- `sync_output` 默认关闭。开启后每个字符刷新一次视图，只适合交互程序。
- stderr 只在详情页显示，卡片上不挂。
- 空测试点（没有输入也没有答案）不存盘，它只是接收粘贴的占位。
- 计时从进程启动开始；还没粘贴样例时，计时和看门狗都停着，从第一个字符或第一行输出
  开始算。
- 程序崩溃时优先判 `RE`：退出码带崩溃信号，或输出里有崩溃特征，即使正好被超时杀掉也判
  RE。普通的 `cerr` 输出不算。
- `PE` 只在 token 完全相同、空白不同时给出。OJ 把 PE 也算通过的话，设
  `regard_pe_as_ac`。
- 输出超过 `max_output_bytes`（默认 8 MB）会被截断并提示。
- 抓题有体积和超时上限（`max_fetch_bytes` 8 MB、`fetch_timeout_seconds` 25 秒）。
  靠脚本渲染的题面会解析成空，提示"可能需要在浏览器里登录"。
- Windows 上编译器按 ANSI 代码页写出的非 ASCII 文件名，和磁盘上的实际名字可能不一致。
  插件编译后会核对产物、按真实文件名运行，并在控制台说明。
- 文件模式下对拍不可用，gdb 回放读不到输入文件。
- 插件不热重载：改 `.py` 后要重启 Sublime。

## 开发

- **插件宿主**：包内新增 `.python-version`（内容 `3.8`），把宿主固定下来，不再随
  `disable_plugin_host_3.3` 设置在 3.3 与 3.14 之间摇摆：build 4050–4204 用 Python 3.8，
  build 4205+ 用 Python 3.14（该版本起二进制里已移除 3.8，`3.8` 是官方保留的等价写法）。
  `tests/check_py38.py` 把代码限制在这个区间内，并拦截 3.9–3.14 已删除的模块与 API。
- 回归测试：`python tests/run_tests.py`，Windows 当前 1388 项（POSIX 多 2 项进程组检查，
  共 1390 项），0 失败。测试用假的 `sublime` 模块，不需要装 Sublime；性能回归门禁在
  `tests/check_perf.py`。
- CI 跑 Linux（3.9 / 3.12 / 3.14）、Windows、macOS。
- 版本号在 `plugin_init.py`。发版要往 `messages.json` 加对应键、放
  `messages/<版本>.txt`，并在 `RELEASE_NOTES_CN.md` 里加 `# vX.Y.Z` 小节；
  `tests/check_messages.py` 会交叉核对版本小节与键。

## 致谢

FastOlympicCoding（Jatana）是这个插件的基础；判题结果的显示方式参考了 cph-ng
（langningchen）；Competitive Companion 的接入参考了 FastOlympicCodingHook（DrSchwad）。
MIT 协议，见 `LICENSE`。


## 多套编译配置与编译器自动选择

打开 C++ 源文件，在命令面板执行 **Algorithm Competition Assistant: Select build profile**，
或从 ACA → Run → Select build profile 选择配置。默认提供：

- **Release**：正常刷题和计时，使用 \`-O2\`；
- **Debug**：UBSan / 断言检查，便于定位未定义行为；
- **ASan**：AddressSanitizer + UBSan，检查堆越界、释放后使用等内存问题。

默认 \`compiler_preference: "auto"\` 会检查 PATH 中的 GCC 和 Clang，并使用可用的编译器。
也可以设为 \`gcc\` 或 \`clang\` 强制选择。配置按源文件记忆，切换后编译命令变化会使缓存自动失效。
ASan 需要工具链提供对应运行库；若链接失败，使用 Debug 或 Release。

自定义配置写在对应语言的 \`run_settings\` 项下：

\`\`\`json
"build_profiles": {
  "Release": {
    "compile_cmds": {
      "gcc": "g++ \\"{source_file}\\" -std=c++17 -O2 -o \\"{file_name}.exe\\"",
      "clang": "clang++ \\"{source_file}\\" -std=c++17 -O2 -o \\"{file_name}.exe\\""
    }
  },
  "My profile": {
    "compile_cmd": "g++ \\"{source_file}\\" -std=c++20 -O2 -DLOCAL -o \\"{file_name}.exe\\""
  }
}
\`\`\`

普通运行与对拍会使用同一套命名配置。自定义配置可使用 \`compile_cmd\`，也可通过 \`compile_cmds\`
分别提供 GCC / Clang / MSVC 命令；占位符与原有编译命令相同。

## 导出失败测试点与缩减对拍反例

运行完测试后，在命令面板执行 **Export failed tests with diagnostics**，选择目标目录。
插件会导出已判定的非 AC 测试点，包括输入、标准答案、实际输出、stderr 和 \`manifest.json\`；
清单包含测试点序号、判定、运行时间和内存，便于整理成回归测试包。

对拍发现 WA 或崩溃后，切换到对应的 \`-stress\` 页面，执行
**Minimize last stress counterexample**。插件会在临时目录重新编译用户程序和正解，
尝试删除输入行、缩小整数，并对每个候选输入重新运行验证。成功后将缩小后的样例另存为新测试点，
不会覆盖原始反例。通用缩减无法理解所有题目格式；目前配置了自定义 checker（SPJ）的题目会跳过自动缩减。
\`stress_minimize_max_attempts\` 可控制尝试上限。缩减运行在后台，耗时较长时可用 Stop stress test 停止。

## 文件夹导入报错排查

导入一整组样例时，选择 **Import from folder**，路径应指向直接包含 \`1.in\`、\`1.out\` 等文件的目录，
例如 \`...\2026 NOIP 模拟赛 Day 2\B\`。不要在 **Import from file** 中把文件夹当作单个输入文件；
现在如果误选文件夹，插件会自动转交给批量导入流程。Windows 资源管理器复制的带引号路径和重复反斜杠
会先被规范化。若看到 \`No cph-ng sample files found\`，说明选的是 cph-ng 单文件格式入口；
普通的 \`.in/.out\` 文件夹应使用 **Import from folder**。
