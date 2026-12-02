# 本地专注分析

这是一个 Windows 自用的离线行为分析工具。它记录分钟级操作统计，估计深度专注、高频切换、低活跃漂移和空闲时段，并通过本地看板查看变化、完成自评和比较干预效果。状态代表行为模式，无法从键鼠频率直接得知注意力或真实产出。

仓库包含源码、测试和演示数据生成命令。SQLite 数据库与 Python 虚拟环境在本机创建。从新检出的仓库运行时，先按下文安装依赖并生成演示库。

## 先用演示数据体验

### Windows 桌面刘海

安装下文的项目依赖后，双击 `start-notch.cmd`，或在项目目录执行 `python -m focus.notch`。默认是小药丸，与屏幕上沿留有间隙。切换后才展开为贴屏刘海。

- **Ctrl+Alt+F11** 在小药丸和贴屏刘海之间切换。
- **Ctrl+Alt+F12** 关闭桌面表情。
- 鼠标移动时眼睛短暂跟视；停下后视线回中。平时有眨眼和轻微呼吸，闲置约 12 秒开始犯困，约 24 秒闭眼显示 `zZ`。再次移动鼠标即可唤醒。
- 平时显示一对发光眼睛。打呼时，闭眼和右侧的 `zZ` 作为一组居中。布局参考 [Apple 实时活动设计指南](https://developer.apple.com/cn/design/human-interface-guidelines/live-activities)。
- 左键长按表情约半秒，可切换成贴屏刘海或收起为小药丸。刘海状态下表情居中，右侧有收起按钮。
- 右键可以切换形态、关闭浮层，或在「试试表情」里预览开心、好奇、惊讶、弹吉他、敲架子鼓和弹钢琴。展开时会短暂眯眼笑，从睡眠唤醒时会睁大眼睛。浮层周围的透明区域可点击穿透。
- 勾选右键菜单中的「跟随系统播放演奏」，或用 `python -m focus.notch --music` 启动音频联动。「演奏乐器」可选吉他、架子鼓和钢琴。通过 Windows Core Audio 读取默认播放设备的实时音量峰值，估算 BPM 后按拍演奏，响度决定动作幅度。识别出稳定节拍前先用 100 BPM，静音后回到普通表情。该功能只读本地播放电平，无需麦克风。
- Apple Music、Spotify 等受支持的桌面音乐客户端提供封面时，圆形封面会从小药丸后方向右弹出。切换到贴屏刘海后，外侧封面收起，改在刘海左侧的内嵌凹位显示。封面周围留有深色间距，点击可打开对应播放器。暂停或退出时封面收回，浏览器播放及系统提示音不会显示封面。

### 启动看板

在本目录打开 PowerShell。建议使用 Python 3.13，项目支持 Python 3.10 及以上满足依赖约束的版本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m focus --db data/demo.sqlite demo
.\.venv\Scripts\python.exe -m focus --db data/demo.sqlite dashboard
```

打开 [本地看板](http://127.0.0.1:8501)。按 Ctrl+C 停止服务。演示数据库预置 14 天的合成行为和标签，重复启动看板可以复用。重新生成演示时指定一个新的空数据库路径。

### 万级合成训练数据

运行下列命令会生成并训练一个独立的 64 天合成语料库。它改变每天的会话数量、开始时间、片段顺序和时长，并包含安静阅读、有目的的跨应用查询、单应用分心、持续跨应用分心和疲劳等情境。一天内的活跃程度和各片段的观测都有随机波动。随机种子固定，以便复现。

```powershell
.\.venv\Scripts\python.exe -m focus --db data/focus-training-10k.sqlite demo --large
.\.venv\Scripts\python.exe -m focus --db data/focus-training-10k.sqlite report
.\.venv\Scripts\python.exe -m focus --db data/focus-training-10k.sqlite dashboard
```

数据库中的 `synthetic_context` 保存每分钟的合成情境，`manual_labels` 保存生成器设定的参考状态。两者供审计和评估使用，训练只读取行为指标。训练、验证和测试按日期隔离，万级目标按训练分区的有效在线分钟计算。这个语料库适合做压力测试，真实任务上的准确率仍需使用人工标注的真实数据验证。

固定种子生成了 21,835 条原始分钟记录。其中训练 44 天、14,675 个在线分钟，验证 10 天、3,220 分钟，测试 10 天、3,111 分钟。测试集上 HMM v2 准确率为 56.5%，规则基线为 63.1%。HMM 对专注分钟的高频切换误报由 22.0% 降到 12.0%，高频切换召回率由 89.9% 降到 47.7%。单应用分心、低输入阅读和疲劳滚动仍是主要误判来源。

首次安装依赖通常需要联网。已有本机平台对应的离线 wheel 目录时，可使用 `pip install --no-index --find-links <wheel目录> -r requirements.txt`。安装完成后，采集、训练、统计和看板都在本机运行。看板只监听回环地址，关闭了 Streamlit 使用统计。

## 梯度提升树与自动上下文对照

在同一套日期切分上分别训练两套梯度提升树。基线使用 8 个行为特征，上下文版再读取当前任务上下文和其他上下文的观测时长占比。归并使用当时已经观测到的窗口历史，无需选择任务或绑定窗口。

```powershell
.\.venv\Scripts\python.exe -m focus --db data/context-replay.sqlite benchmark-context --replay
.\.venv\Scripts\python.exe -m focus --db data/context-replay.sqlite train --model boosting --without-context
.\.venv\Scripts\python.exe -m focus --db data/context-replay.sqlite train --model boosting
.\.venv\Scripts\python.exe -m focus --db data/context-replay.sqlite report
.\.venv\Scripts\python.exe -m focus --db data/context-replay.sqlite dashboard
```

`--replay` 要求新数据库。复跑已有回放库，或用含自动上下文和人工标注的本地数据库评估时，直接运行 `benchmark-context`。两次 `train` 会分别保存两套模型，可在看板切换。默认使用最后训练的版本。直接运行 `train` 仍会训练 HMM。

受控回放包含 64 天、16,640 个带标签分钟。按时间顺序划为训练 44 天（11,440 分钟）、验证 10 天（2,600 分钟）和测试 10 天（2,600 分钟）。验证集用于早停。上下文 ID、场景名和参考状态不作为特征。

| 留出测试集指标 | 仅行为 | 行为＋自动上下文 |
| --- | ---: | ---: |
| 准确率 | 60.0% | 80.0% |
| Macro F1 | 0.622 | 0.786 |
| 专注误判为高频切换 | 34.1% | 0% |
| 高频切换召回率 | 56.8% | 66.7% |

两类配对场景贡献了增益，一类是有目的的跨应用查询与分心，另一类是同一应用内不同窗口的工作与分心。窗口上下文无法区分的同应用活动、低输入阅读与漂移两个负对照均维持 50%。这些数字来自特意构造的配对场景。真实桌面上的净增益仍需在带参考标签的留出日期上验证，参考标签用于训练和评估，日常识别全自动运行。

### 浏览器内活动与低输入区分

Windows 采集器用当前浏览器窗口标题的短期内存指纹统计同一窗口内的页面变化和重复返回。标题和指纹均不落盘。滚动只保存垂直滚动的次数聚合，包括滚动段数、同一滚动段内的换向次数和从第一次到最后一次滚动的时间跨度，不保存每次事件的时间和坐标。标题相同的页面可能无法区分，动态标题也可能产生额外变化。浏览器或输入源覆盖不足时，对应字段为空。

训练会用验证日期比较是否加入这组证据，并校准是否启用低置信度拒判。看板把拒判分钟显示为「证据不足」，实时提醒只使用已经判定为高频切换的连续分钟。支持旧库和旧模型。

| 受控回放的留出场景 | 分钟数 | 原上下文准确率 | 加入信号且强制分类 | 启用拒判后的覆盖率 |
| --- | ---: | ---: | ---: | ---: |
| 同一浏览器窗口，有页面轨迹 | 412 | 50.0% | 86.2% | 89.3% |
| 低输入阅读与漂移，有滚动轨迹 | 376 | 50.0% | 69.9% | 90.7% |
| 两类场景的观察完全相同 | 252 | 50.0% | 50.0% | 0% |

全部 2,600 个测试分钟中，强制分类准确率为 88.6%。开启拒判后，覆盖率 86.9%，已判定分钟准确率 93.8%，把拒判计入分母时正确比例为 81.6%。页面返回和滚动节奏是行为证据，真实工作和分心也可能产生相似的轨迹，因此仍需实测。

```powershell
.\.venv\Scripts\python.exe -m focus --db data/focus-activity-replay.sqlite benchmark-context --replay --activity
.\.venv\Scripts\python.exe -m focus --db data/focus-activity-replay.sqlite train --model boosting
.\.venv\Scripts\python.exe -m focus --db data/focus-activity-replay.sqlite report
```

### 短时行为特征

`train --model boosting` 会比较原特征组与扩展特征组。扩展组加入当前分钟的切换、键盘、鼠标和活跃时长，以及包含当前分钟的两分钟滚动统计。两套候选在验证日期早停并按验证准确率选择，同分保留原特征组。预测只读取当前及过去的数据。已保存的 v1 模型继续使用原特征组。

| 数据库 | 测试分钟 | 原梯度提升树准确率 | 验证集选定模型准确率 | Macro F1 变化 |
| --- | ---: | ---: | ---: | ---: |
| 万级合成库（仅行为） | 3,111 | 77.88% | 80.91% | 0.775 → 0.808 |
| 配对上下文回放 | 2,600 | 80.00% | 80.00% | 0.786 → 0.786 |

配对回放的验证准确率同分，沿用原特征组。万级库的高频切换召回率从 70.31% 升至 76.14%，专注误判为高频切换从 7.13% 降至 6.80%。

```powershell
.\.venv\Scripts\python.exe -m scripts.benchmark_recent data/focus-training-10k.sqlite --without-context
.\.venv\Scripts\python.exe -m scripts.benchmark_recent data/context-replay.sqlite
```

### 年度基准

标准年按 365 天 × 1,440 分钟计算，总计 **525,600 个日历分钟**。年度合成回放覆盖 2026-01-01 至 2026-12-31，使用独立的随机种子。共生成 126,557 条实际回放记录，其中 121,763 分钟有在线状态标签，4,794 分钟有空闲记录，剩余 399,043 分钟没有回放记录。

| 分区 | 日期数 | 带标签在线分钟 |
| --- | ---: | ---: |
| 训练 | 255 | 85,351 |
| 验证 | 55 | 18,364 |
| 测试 | 55 | 18,048 |

| 同一留出测试集 | 训练分钟 | 准确率 | Macro F1 |
| --- | ---: | ---: | ---: |
| 原行为特征 | 85,351 | 77.48% | 0.759 |
| 加短时行为特征，前 44 个训练日 | 14,741 | 80.78% | 0.797 |
| 加短时行为特征，全部训练日 | 85,351 | 81.14% | 0.801 |

年度回放使用行为特征，自动任务上下文仍由配对回放评估。年度指标衡量合成数据上的效果。

```powershell
.\.venv\Scripts\python.exe -m focus --db data/focus-year-525600.sqlite demo --year
.\.venv\Scripts\python.exe -m scripts.benchmark_recent data/focus-year-525600.sqlite --without-context --training-days 44
.\.venv\Scripts\python.exe -m focus --db data/focus-year-525600.sqlite report
```

### 公共辅助数据

| 数据 | 可用于 | 标签和访问条件 |
| --- | --- | --- |
| [TaskPit 软件公司交互日志](https://zenodo.org/records/4500028) | 用人工任务标注训练窗口动作之间的任务切换检测 | CC BY 4.0，公开的是两个哈希化选段，标签是编程、测试、文档、行政和休闲 |
| [BEHACOM](https://data.mendeley.com/datasets/cg4br62535/2) | 用 12 位用户、55 天采集期的分钟行为做特征分布和缺失压力测试 | CC BY 4.0，缺少本项目的三分类标签 |
| [SWELL-KW](https://doi.org/10.17026/DANS-X55-69ZP) | 用 25 人知识工作实验的键鼠与应用统计验证受打断条件 | 工作条件和问卷用于实验验证，粒度与逐分钟的专注、切换和漂移不同 |
| [SENSE-42](https://zenodo.org/records/20328099) | 用 42 人模拟桌面实验的键鼠和每五分钟自评研究低警觉 | Zenodo 文件需申请，量表标签与低活跃漂移不同 |

下载 TaskPit v1 的 `annotation_dev_excerpt_hashed.csv` 和 `annotation_lead_excerpt_hashed.csv` 后运行以下命令。用一个完整选段训练、另一段测试，然后交换。两段共 198 条动作，形成 196 个相邻动作对，其中 14 次任务变化。梯度提升辅助模型在开发选段、组长选段上的平衡准确率分别为 0.406、0.477，仅按应用变化的基线分别为 0.802、0.820。因此实验只用于外部对照，项目三状态模型使用本项目标签训练。

```powershell
.\.venv\Scripts\python.exe -m scripts.benchmark_taskpit path/to/annotation_dev_excerpt_hashed.csv path/to/annotation_lead_excerpt_hashed.csv
```

## 采集和评估自己的数据

### 半小时冒烟测试

双击 `start-smoke.cmd`。它创建独立的 `data/smoke-*.sqlite`，采集 30 分钟后打印完整分钟、四个来源都健康的分钟、有效在线分钟、浏览器采样分钟和滚动分钟。至少有一个健康在线分钟时会运行推断并启动本地看板。到时在终端打开打印的本地地址，按 Ctrl+C 关闭看板。采集过滤首尾的残段，连续运行通常记录 29 个完整分钟。

测试期间可以照常使用电脑，例如在浏览器里切换和返回页面、滚动阅读一会儿，再切回常用应用。与项目目录并排有 `focus-activity-replay.sqlite` 时，冒烟工具只把其中已训练好的基础 XGBoost 导入本次数据库。只有源码时使用规则基线。数据库新建，干预通知关闭。

30 分钟用于验收采集、推断和看板。新训 XGBoost 需要至少三个有在线记录的日期，训练分区每种状态至少 10 条标签，验证分区至少 10 条标签。个人化训练还需要基础模型验证期之后至少五天的反馈，并达到各分区门槛。

### 日常采集

以下命令使用独立的 `data/focus.sqlite`。第一条命令持续运行，按 Ctrl+C 停止。看板可在另一个 PowerShell 窗口运行。

```powershell
.\.venv\Scripts\python.exe -m focus collect
.\.venv\Scripts\python.exe -m focus analyze
.\.venv\Scripts\python.exe -m focus dashboard
```

| 阶段 | 操作 |
| --- | --- |
| 第 1–5 天 | 静默采集。用 `analyze` 更新看板，每日在「抽样标注」核对约 15 分钟。请按当时实际任务标注，尤其注意阅读、思考和休息后的过渡分钟。 |
| 第 6–10 天 | 运行 `train`。检查时间轴、变点和误判，用 `report --split validation` 查看验证集。最终比较保留时间更晚的测试集。 |
| 第 11–14 天 | 用 `collect --experiment` 启用实验，并在看板填写每天主要任务类型。阶段结束后运行 `analyze` 补齐结果窗口，再导出指标和日志。若每个分层的组内样本不足，继续积累可比日期。 |

```powershell
.\.venv\Scripts\python.exe -m focus train
.\.venv\Scripts\python.exe -m focus report --csv data/test-results.csv
.\.venv\Scripts\python.exe -m focus collect --experiment
```

### 从反馈学习个人习惯

看板的「识别反馈」并列显示模型判断和你的判断。可按实际活动标记深度专注、高频切换或低活跃漂移，同时也可以确认模型已经判对的分钟。只保存你实际填写或修改的反馈。清空你的判断会撤回该条反馈。通知的接受、忽略等操作用于干预统计。

先在本地数据库训练一版基础梯度提升树，再积累其验证期之后的反馈。点击「学习我的习惯」或运行下面的命令，会基于基础模型分数、分钟行为和应用角色训练浅层梯度提升树。反馈按日期分成训练、验证和留出三组，至少需要 5 个日期、24 条训练反馈及验证和留出各 8 条，训练反馈需覆盖至少两种状态。

```powershell
.\.venv\Scripts\python.exe -m focus --db data/focus.sqlite personalize
.\.venv\Scripts\python.exe -m focus --db data/focus.sqlite report
```

留出的反馈至少多判对 2 条、判定覆盖率不下降，且没有新增「深度专注」误判为「高频切换」的分钟时，才会保存并启用个人模型。基础模型保留在看板版本列表。个人版本使用训练当时的反馈，撤回或修改反馈后可再训练。模型和反馈保存在本机 SQLite 中。反馈留出分数反映用户所标记的分钟，日常桌面整体表现需要更有代表性的样本评估。

合成验收模拟了一个反馈习惯，将部分几乎没有输入的阅读标为专注。基础模型在时间靠后的 30 条启用留出反馈中判对 24 条，个人模型判对 30 条。独立的下一天 64 分钟上判对数由 52 增至 64，新增正确分钟来自此前被判断为证据不足的低输入阅读。

- 初次训练至少需要 3 个有记录的日期、30 个训练分钟和 10 个验证分钟。训练、验证、测试按日期先后约 70% / 15% / 15% 切分。后来追加的日期保留为未分组，可用 `report --split all` 查看，并注明该汇总覆盖训练数据。
- 采集每 250 毫秒抽样前台窗口和空闲状态。键鼠只累计次数，标题、按键内容、光标坐标、剪贴板和正文都不落盘。前台进程按固定白名单保留基础名称，其他进程统一写为 `other`。首尾未完整采集的分钟不入库。
- Windows 通过 Win32 获取前台窗口，再用 `psutil` 读取进程名称和启动时间，避免自动上下文把复用 PID 后的新进程接到旧窗口。进程启动时间和 PID 只在内存使用。应用角色继续按本地映射归类。
- 看板左侧「自动任务上下文」展示前台窗口、键盘、鼠标、系统输入状态四个来源的心跳和事件数。正常零事件与采集故障分别计数。训练与实时推断跳过来源质量不足的分钟，旧数据沿用原口径。
- 采集器根据持续驻留和短程切出后反复返回自动归并窗口，无需选任务或绑定。数据库保存无名上下文 ID 和每分钟的归属时长；窗口和进程标识只用于内存中的关联，重启后重新推断。无法归并的窗口显示为未知，同一浏览器窗口里的不同标签页可能无法区分。
- HMM v3 用前台可执行文件名自动归类应用，VS Code、Blender 为生产力，Steam 为娱乐，浏览器保持未知。标签只小幅调整本分钟的状态权重。娱乐标签仅在已有其他上下文证据时提高碎片切换权重，高频切换仍需实际观测确认。已有数据库运行 `focus train` 可生成 v3。
- 同日、相邻在线记录之间最多补齐 2 个缺失分钟并标记。更长的缺失、空闲和跨日会重置滚动窗口。看板汇总排除补齐分钟。模型的时间周期特征供分析使用，状态推断主要使用行为特征。
- 训练使用三状态对角高斯 HMM，比较多组随机种子，并展示四状态候选的 AIC、BIC 和验证似然。新版加入跨类别切换频率和对数驻留时长，训练和验证跳过补齐分钟。离线状态回放与实时干预统一使用逐分钟前向过滤。PELT 变点仍用于事后回顾。
- 新版确认高频切换需要持续的模型判断和最近三分钟内两次可观察的跨类别切换高峰。补齐分钟只推进状态转移。输入少而持续在线时，系统会减少仅由低输入引起的疲劳判定。这些指标仍是行为代理，完全离开键鼠的阅读可能被系统标作空闲。
- 实验按自然周交替，同一星期几在相邻两周交换组别。新版 HMM 连续 3 分钟确认高频切换时，干预组提示、对照组静默记录。规则基线和旧模型仍支持原有触发。两组均按每天最多 4 次、间隔至少 45 分钟记录触发。相邻周的任务安排可能不同，实验结果是探索性比较。
- 干预报告按任务类型和工作日或周末分层，提供 Mann–Whitney U 检验，以及触发后 15 分钟专注时长和 30 分钟切换速率。结果窗口存在缺失分钟时保留为空。

## 验证与两个附录脚本

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m focus --db data/demo.sqlite report
.\.venv\Scripts\python.exe -m scripts.evaluate_states
.\.venv\Scripts\python.exe -m scripts.benchmark_baseline
```

`focus report` 默认使用留出的测试日期，人工标签用于准确率、Cohen’s κ、F1 和误报率，状态抖动与驻留时长基于完整分钟序列。附录脚本支持各自格式的 `--csv`，也能读 `focus report --csv` 导出的结果。附录 B 自带的样例使用预设预测，演示数据库的报告则基于实际训练出的 HMM。

SQLite WAL、分析结果、实验日志和人工标签存储在选定的本地数据库。项目使用单个 SQLite 文件管理数据，分钟级分析结果可以导出为 CSV。当前版本实现了 Windows 实时采集，尚未验证真实桌面上的通知交互或个人连续两周的效果。

### 小型合成数据验收结果

14 天共 2,520 分钟，留出的测试日期有 510 个带标签的在线分钟。合成场景包含低输入阅读、一次性密集切屏和持续跨类别切换。

| 指标 | 规则基线 | HMM |
| --- | ---: | ---: |
| 准确率 | 74.3% | 97.3% |
| Cohen’s κ | 0.465 | 0.948 |
| 深度专注分钟误判为高频切换 | 9.4% | 0% |
| 高频切换分钟召回率 | 94.8% | 93.8% |
| 每小时状态切换次数 | 2.12 | 1.41 |

这些结果来自合成数据。新版确认高频切换需要更多证据，因此持续切换开始时可能晚约一分钟。真实使用中的误报率和干预效果需要人工标注评估。已有数据库可运行 `focus train` 生成新版模型，旧模型继续保留在分析版本列表中。
