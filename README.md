# LifeAfter Image Clicker

面向 Windows 的图像匹配和文字定点工具。电脑模式只列出标题包含「明日之后」的窗口；安卓模式通过 ADB 读取已授权手机的原始画面，可同时处理多台设备，无需保持投屏窗口开启。项目为非官方工具，不提供游戏素材或账号服务。

**第一次使用请先选「只识别，不点击」**，检查日志里的目标、范围和落点。只在有权操作且允许自动化的环境中使用。相似图标、窗口缩放、遮挡等都可能导致错误识别，请勿用于付费、删除等敏感操作。

## 直接运行

1. 请先查看 [Releases](https://github.com/lianlianlian39/-opencv-/releases)。若没有对应当前源码的完整压缩包，请按下文从源码运行。旧版单独的 EXE 不含本版的新功能。若有完整发行包，下载 `LifeAfterImageClicker.zip`，核对该版本的 `SHA256.txt`。GitHub 自动生成的 Source code 是源码，不含 EXE。
2. 将整个压缩包解压到可写目录，保留 `ocr_models`、`ocr_licenses`、`licenses` 等文件夹，运行 `LifeAfterImageClicker.exe`。安卓模式需要另行准备可信的 [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools) 和已授权设备。
3. 选择电脑或安卓模式，绑定目标。**开源版不附带游戏图标**。电脑模板放在 `templates/`，安卓模板放在 `templates_android/`。请自行准备有权使用的清晰小图，点击「读取模板目录」，再框选包含一个目标的识别范围。
4. 先预览，再决定是否开始点击。停止时点「停止」，或在主窗口有焦点时按 Esc。两端设置须分别点「保存本模式」。

详细操作见 [使用说明](使用说明.txt)，程序结构和打包方式见 [开发说明](DEVELOPMENT.md)。

## 功能与数据

- **图像识别**：根据参考画面自适应缩放。小目标得分可调，默认 0.91，实际取它与匹配阈值的较高值。保留双帧、位置唯一性和点击前复核。
- **文字定点**：使用本地 OCR，在指定区域读到目标文字后点击另一个指定位置。不会检查落点的含义。
- **可选 AI**：支持缩放校准与框选区域找图。默认关闭。启用后，预览也可能把模板和画面局部或整个框选区域发给所选服务。自动请求默认不限次数，云端可能持续计费，可手动设上限。
- **本地学习库**：自动学习开启时，复核通过的图标可保存至 `learned_pc/` 或 `learned_android/`，下次优先在本地匹配。可设只读、关闭或删除样本。不要提交个人配置、截图、学习结果、设备信息或 API 密钥。

## 从源码运行

建议使用 Windows 10/11 x64 和 Python 3.12 x64。在仓库根目录打开 PowerShell：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py --check-ocr
.\.venv\Scripts\python.exe main.py
```

OCR 自检仅使用程序生成的文字，不需要手机、游戏或云端密钥。若要自己打包，使用 `requirements-build.txt` 和 [开发说明](DEVELOPMENT.md) 中的步骤。不要将运行过的本地工作目录直接作为发行包。

## 反馈与许可

提交问题时请说明系统、平台、原图尺寸、当前尺寸、选区以及复现步骤。请先隐去账号、设备编号、界面内容和密钥。

主程序源代码沿用 [MIT License](LICENSE)。第三方依赖和随附的 OCR 模型按各自条款提供，来源与许可见 [OCR 组件声明](ocr_licenses/ATTRIBUTIONS.txt)。本项目不授予任何第三方游戏素材的许可。

