# 开发说明 · LifeAfter Image Clicker

Windows x64，建议 Python 3.12 x64。原项目 MIT 许可见 LICENSE。模板是独立图片，不会嵌入可执行文件。

## 本地学习库（只用于图片匹配）
- learned.py：以原图的像素内容、完整客户区或手机原始帧宽高索引，PC 与安卓分别保存在 learned_pc、learned_android。默认自动；可设 read 只读或 off 关闭；用「保存本模式」持久化选项。安卓多设备共享当前模式样本，点击状态按目标隔离。PNG 文件名含校验信息，异常样本跳过；校验不是数字签名，勿导入来源不明的文件。
- main.py、phone_runner.py：AI 自主定位或 AI 建议尺寸真正命中后，从再次采集、校验通过的画面中截取图标。预览走 check_only，禁止发送鼠标或触屏输入；实点要有已发送结果才写入。纯本地命中、学习库命中、失败、过小或不唯一的样本不学习。每个原图最多 12 个尺寸，内存按需缓存，删除不影响原图。
- matching.py：每张原图先查一个同尺寸样本，没有且启用自动缩放时取方向一致、各轴 0.5～2 倍、轴比例比值 0.8～1.25 的最近样本，在本地按宽、高分别重采样。未匹配则退回原流程，不增加请求。关闭 AI 服务仍可读库，关闭学习库不影响原图或 AI。
- small_guard.py：所有学习样本都做双帧、唯一性、实时复核。常规尺寸图标的高分辨率帧按行分块检查重复峰值；小图仍限制搜索面积。不要绕过低分与竞争点保护。学习库文件不加入分享包或图片清单。

## DeepSeek 直连诊断
- 当前代码的 DeepSeek 预设为 deepseek-flash 与 /chat/completions；服务商支持的模型和参数可能变化，以实际接口测试为准。预设置于独立配置槽，不读取兼容服务已有密钥。
- 仅在主动使用「仅测网络」或 --check-deepseek-network 时，向官方 /models 发送无密钥 GET。200 / 401 退出 0，其余退出 4。这个检测不调用模型，也不能证明密钥可用或模型提取准确。

## 防误点及用量控制
- small_guard.py：在 PC / 安卓共享的 ScanSession.process 中执行。未命中和被安全门拒绝是两种不同的状态；后者不会绕道请求 AI。小目标本地得分需 ≥ max(匹配阈值, small_threshold)，原始彩色相关 ≥0.85。图片模式的 small_threshold 可设 0.60～0.99，精度 0.01，随电脑或安卓配置单独保存；旧配置缺项或无效时回退到 0.91。设置只控制本地小目标得分这一关，不控制普通大图、AI 自主定位、文字定点、学习库自身的匹配或入库质量线。再次确认当前帧与前帧一致，筛除其他接近的峰值；相邻位置重复时不会简单选最高值。按下前用新截图复核。AI 直接定位以原帧和当前帧作为两次观察，仍在输入前再复查。
- 极小标注仅在实际选区比客户区小、唯一完整金色按钮宽 ≥46 高 ≥8、覆盖度 ≥95%、四周留边、字图 ≥10×5、原始分 ≥0.90、校正分 ≥0.93 且两帧稳定时允许。普通极小图案不适用此例外。防误点有召回成本，并非零误点保证。
- usage_meter.py：按返回字段记录已有 Token 用量；不从像素数推断价格。独立保存每个目标、选区、模板在最近明确阴性时的低分辨率画面摘要，90 秒后过期；只减少请求，不产生点击许可。启动预算由 Connections 指定；自动请求默认不限次（None），可选正整数总量；无限模式仍统计请求和实报 Token，保留频率限制、去重、错误退避及停止开关，省调用开关不影响本地搜索节奏。手动测试另计。
- vision.py 和 region_ai.py 使用相同的按轮预算和不同策略。省调用精简图像与提示，减少重复阴性请求；401/402/403 停止当前轮 AI，429 退避。UID、文件名和日志只在本地使用。具体限制和设置见《使用说明.txt》。

## AI 自主找图和日志
- 停止扫描后选择服务和策略，两端分别保存在 Connections 内存对象。可指定单个 AI 目标或轮询。日志按钮显示尝试次数，详细记录保留最近 500 条。测试连接不计入自动调用。
- main.py 的 ScanSession.process 同时服务 PC / 安卓：优先本地；自主模式仅在指定的局部选区内、没有本地命中时调用 region_ai.RegionFinder。不要求本地先找到大致图标。启用即同意将一张模板和整个已选区域发送给所选服务（包括预览）。默认关闭。
- region_ai.py: 只接受 {"found":false} 或 {"found":true,"confidence":0.98,"box":[left,top,right,bottom]}，坐标以选区左上角为原点，横纵分别归一化到 0～1000。必须为唯一、有效且不越界的框，置信度至少 0.92，短边至少 6，面积至少 64 且不超过选区 80%。宽高比相对模板在 0.42～2.4，缩略图外观 NCC 至少 0.32，新的目标框图像与原框 NCC 至少 0.86，逐通道平均绝对差不超过 14，原始帧到点击不超过 18 秒。由程序计算框中心，不采纳操作指令。通过不代表一定识别正确。
- 自主模式在 10 秒间隔后可用新画面再次问询，按目标隔离结果，过期或尺寸改变即丢弃。单次锁观察已点图案，避免因本地常规匹配连续漏识别而反复点击。沿用原 PC / ADB 复核入口。不允许将整窗当作回退选区。
- 缩放模式在同一帧附近区域比较两个候选尺寸的原始 NCC（cv2.TM_CCOEFF_NORMED 峰值）；另记录下一帧是否采用及本地评分。前后分数不是模型自报，不能与模型置信度等同。

## 缩放校准（可选）

- 操作步骤见「使用说明.txt」。关闭时不请求视觉服务；PC / Android 各持一个 Connections，仅存在于当前进程。不将密钥、端点或选择写入 JSON。需要支持两张图并能按要求输出 JSON 的视觉模型；不需要额外 Python SDK。
- matching.py 在原始模板上分轴推算并重采样。开启「抗畸变」时，靠近阈值的候选用相同的抗锯齿滤波、颜色和梯度检查；不是直接降低全局阈值。搜索与点按前复核采用一致的评分函数。关掉自动缩放同时禁用抗畸变及缩放校准，不影响另选的自主找图。
- vision.py 接口：[Ollama /api/chat](https://docs.ollama.com/api/chat) 的 [images 数组](https://docs.ollama.com/capabilities/vision)，或 [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) 多图消息和可选 Bearer。仅直连，不跟随重定向，不在 URL 填密钥。
- 模型返回示例：{"same":true,"confidence":0.95,"scale_x":1.04,"scale_y":0.88}。比例基于局部候选的像素宽高，非模板原图或屏幕。不同或无法判定用 {"same":false}。必须为有限数字、置信度 >= 0.85、两轴比例均在 [0.60,1.55]。拒绝附带操作或坐标的肯定答复。协议无法匹配时不采用建议。
- UI 线程和扫描线程不等待网络。每轮共享限频与可选的次数预算，缩放校准时每个目标/尺寸状态/模板至多发一次；跨目标不复用。取响应时只接受 45 秒内、相同尺寸与阈值的建议；后续作为模板尺寸候选，窗口变更则清除。只有本机通过匹配并再次复核后才可能点击。

## 运行和打包

保留 hooks/hook-vision.py 并使用下方的 --additional-hooks-dir hooks 参数。若构建用的 Python 在创建 SSLContext 时需要同目录的证书限制文件，该文件会原样进入发布包。标准 Python 不需要该补充文件时不添加。不关闭证书链或主机名校验。如需测试外部服务连通性，可自行运行 --check-deepseek-network；普通本地使用不需要。

在本目录打开 PowerShell，执行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

- 单文件打包：双击 build_onefile_windows.bat，或在虚拟环境装 requirements-build.txt 后执行下方命令。
- 目录版：双击 build_windows.bat。请保留完整的 dist/LifeAfterImageClicker 目录。
- 两种方式都不会内置图片。将仓库原版的 templates、templates_android、ocr_models、ocr_licenses 四个目录复制到生成的 EXE 旁，保留主程序及第三方组件许可声明。仅放模板说明，不包含本地图片、学习记录或个人配置。

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --onefile --name LifeAfterImageClicker --collect-all cv2 --collect-binaries onnxruntime --additional-hooks-dir hooks main.py
```

## 模块

- main.py：Tk 界面、配置、扫描工作线程、按下前复查与子窗口坐标转换。保存配置时程序目录内图片转相对路径；外部图片保留绝对路径。支持老版本 JSON。
- selector.py：拖选虚拟桌面或游戏客户区，返回绝对物理像素半开矩形。
- capture.py：窗口用 PrintWindow 和 32 位 DIB，窗口框模式只转换框内像素；屏幕框只 BitBlt 对应交集。对最小化、无交集和失效窗口暂停。
- matching.py：预测模板缩放比例、历史比例和分轮探测，灰度定位后彩色原像素复核，缓存模板与静态帧结果。1 个窗口独立维护 1 份匹配状态；小字宽高可独立微调，大图可在同一像素网格上对照。原模板短边至少 5 像素、面积至少 64 像素。只对完整金色按钮内的高置信文字，局部缩放允许面积低至 48 像素且分数至少 0.90。近纯色图不适用。
- buttons.py：识别金色按钮候选，文字和颜色复查通过才允许点击。完整按钮取中心，无法确认边界时仍按文字落点。窗口改变尺寸时先舍弃一次窗口截图再匹配。
- templates/：只提供说明文本。自行放入有权使用的图标，模板不嵌入 EXE。

自动缩放是启发式搜索，不保证任意尺寸或任何游戏画面均能命中。窗口框随缩放，屏幕框固定物理坐标。使用方法与限制请看 使用说明.txt。



## 安卓模块
- adb_bridge.py：解析受信任路径与 devices -l，按 -s 指定序列号，独立子进程执行截图、前台查询、触摸。带停止和超时，不执行 kill-server。
- phone_runner.py：按连接身份和包名绑定，分别启动线程。每台设备独立 Matcher / 冷却 / 单次锁；共享只读图片及可选的视觉请求限流器。节能/普通分别最多 2/4 个匹配任务并行。原始 PNG 在内存中解码，不落地；触摸之前重新截屏并核验像素、连接与前台。ADB 调用非原子，系统限制及命令发出之后的界面变化无法完全消除。
- phone_ui.py / phone_preview.py：设备列表、显式绑定、预览原始截图与按比例选区、保存 PNG 选区到安卓专用目录。不使用电脑投屏坐标。
- main.py：两个独立配置文件，保存时不记录已绑定手机或手机截图。PC 继续用 templates；安卓使用 templates_android，发布时仅放提示文本，无预置安卓图片。不要将本机配置、调试工具或个人截图打进分享包。
- 安卓需要用户安装/指定可信的 Windows adb.exe；可选择 QtScrcpy 配套的 adb.exe，或将官方 platform-tools 文件夹放在程序旁边。启动程序和进入安卓模式不会启动 ADB，刷新只列举设备。使用前确认设备授权和应用绑定。


## 文字定点
- main.py：顶部图片 / 文字方式选择，设备模式独立保存 kind、rules、text_threshold、text_once；兼容不含这些字段的双模式旧配置。文字使用完整游戏帧，不套用图片的屏幕框。
- text_picker.py：冻结一帧；拖动定义检测框，单击设置动作点；OCR 试读在后台运行。规则不包含整张截图。
- text_ocr.py：惰性加载外置 PP-OCRv4 中文单行模型，使用 ONNX Runtime CPU、CTC 解码、低分时增强对比度复试。模型 SHA-256 与许可见 ocr_licenses。仅识别用户框出的一行，不做全屏文本检测。
- text_rules.py：校验归一化半开区间和独立点位，按目标隔离缓存、单次锁和冷却。首次命中后用原有 PC / ADB 发送器对 A 区执行第二次 OCR，复核不通过不点 B。窗口坐标、设备切换和前台保护沿用双模式版。一次仅运行一种匹配方式。
- 运行自检：python main.py --check-ocr。读取模型并对程序生成的 READY 测试行做推理；成功退出 0。无需 ADB、真实游戏或网络。
