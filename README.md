# REAPER 模仿修音

在 REAPER 里选一段干声，再给它一段唱同一句的参考人声。脚本会对齐两段旋律，根据参考音高和修音强度调整音符。默认模式将 Melodyne 5 挂在原片段的事件 FX 上，修完可以继续拖动音符，旁通 FX 就能对比原声。

[下载 Windows 版 ZIP](https://github.com/yxiaomi45-arch/reaper-mimic-tune/releases/latest/download/reaper-mimic-tune.zip) · [反馈问题](https://github.com/yxiaomi45-arch/reaper-mimic-tune/issues)

## 原创说明

这套 REAPER 模仿修音脚本和演示视频是我的原创作品。我主导了技术方案设计、脚本开发、模型训练和实际测试，也完成了视频录制与解说。开发时我使用了 AI 辅助编程，视频封面由 AI 生成。

我希望自动修音后，仍能像手修时一样逐个调整音符。为此，脚本会读取 REAPER 工程中 Melodyne 的 ARA 数据，参照另一段人声修正音高，再把结果写回原片段。你可以在 Melodyne 里继续微调，也可以旁通事件 FX 对比原声。

**演示版与公开版的区别**　我用过去手修 100 多首歌时留下的记录训练了个人模型，并在视频演示中启用了它。这里分享的公开版根据参考人声和通用规则修音，不含个人模型、训练工具或音频，效果会与视频有所不同。脚本在本地处理音频，不会克隆音色。

视频中涉及的第三方软件及音乐素材，其权利归各自权利人所有。

## 安装

1. 使用 Windows 64 位、REAPER 7 x64 和 [Python 3.13 或 3.12 x64](https://www.python.org/downloads/windows/)。安装 Python 时建议启用 Python Launcher。
2. 按要用的模式自行安装 Melodyne 5 VST3（支持 ARA）或 OpenTune VST3。在 REAPER 中确认插件能正常打开并完成必要的授权。压缩包不含插件和宿主。
3. **完整解压**到自己有写入权限的固定文件夹，双击 `install.cmd`。首次安装需要联网下载 Python 依赖。看到 `OK` 和 `Ready` 再继续。若要移动目录，移动后重新运行安装程序。
4. 打开 REAPER，按 `?` 进入动作列表，选择「新建动作 → 加载 ReaScript」，只加载 `REAPER_模仿修音.lua`。不要单独移动 Lua 文件，也不用加载 `takefx_worker.lua` 或打开模板工程。

## 第一次试用

- **先另存一份测试工程**，把参考人声和待修干声放在不同轨道。选同一段歌词，先让两轨在时间线上大致对齐。尽量使用独唱干声，伴奏和多声部会影响音高识别。
- 选中一小段待修人声，运行动作。分别核对「参考片段」和「待修片段」，也可以用「取选中片段」手动指定。参考轨已挂 Melodyne 时，脚本会尝试读取其音高数据。
- 选择「Melodyne 5 原片段事件 FX」，先试 75% 强度。两轨调性不同时，填写参考移调半音数。只想修某一句时，先框选时间范围再勾选「仅时间选区」。
- 点击「开始原片段修音」。处理期间请勿编辑、另存、切换或关闭工程。完成后打开片段 FX 窗口试听，重点检查滑音、尾音、气声和换八度处。

## 输出模式

| 模式 | 得到什么 |
| --- | --- |
| Melodyne 原片段事件 FX | 在当前工程写回并重载，不另建人声轨 |
| Melodyne 新轨 WAV | 渲染到新轨，保留可编辑工程 |
| Melodyne 独立可编辑工程 | 在新工程标签页调整音符 |
| OpenTune 可编辑工程 | 在新工程里调整音符与音高曲线 |
| OpenTune WAV | 新建一条渲染后的人声轨 |

## 工程保护与限制

- 原片段模式会保存工程副本、启动独立的 REAPER 实例分析，然后核对工程状态并写回 RPP。重载可能清空撤销历史。需要恢复时，打开工程目录内的 `制作记录/melodyne_bak_操作前_*.rpp`，核对后另存。备份引用原素材，请保留媒体文件。
- 原片段模式只处理完整落入选区的音符，跳过能识别出的手动编辑。遇到同名素材、重复使用同一音符或不支持的拉伸等情况可能中止。可改用独立工程试验。
- 请确保 REAPER 资源目录及工程目录可写。脚本需要在资源目录中临时复制 reaper.ini。如果 REAPER 提示波形峰值缓存路径不可写，请在首选项里改用有写权限的目录，否则提示窗口可能让后台处理超时。
- 脚本读写特定版本的 ARA 工程数据，插件或宿主版本变化可能影响兼容性。请先在副本里验证。反馈问题时附上版本、模式和脱敏报错即可，保留好自己的工程和人声文件。

## 命令行与离线测试

在解压目录打开 PowerShell。以下命令用 Praat PSOLA 生成独立 WAV，可用于检查音频处理环境，无需加载插件。

```powershell
.\.venv\Scripts\python.exe -X utf8 mimic_tune.py --target dry.wav --ref ref.wav --out tuned.wav --mode imitate_psola --strength 0.85
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

如需从命令行调用依赖 REAPER 的模式，便携安装用户可以通过环境变量 `REAPER_DIR` 和 `REAPER_RESOURCE_DIR` 分别指定 reaper.exe 和 reaper.ini 所在的文件夹。正常从动作列表运行时由 REAPER 自动提供路径。
