# 验证方式

测试只使用临时合成卡片、ZIPMOD 和回环 HTTP。不能把测试通过解释为所有真实游戏数据和第三方插件均兼容。

## 自动与桌面检查

```powershell
.venv-build/Scripts/python -X utf8 -B -m unittest discover -s tests -q
uv tool run ruff check src tests tools --select F --output-format concise
py -3.12 -X utf8 -B tools/verify_desktop.py --out <新的证据目录>
py -3.12 -X utf8 -B tools/verify_upgrade.py --out <新的升级证据目录>
py -3.12 -X utf8 -B tools/verify_navigation.py --out <新的导航证据目录>
py -3.12 -X utf8 -B tools/verify_gemini_layout.py --out <新的布局证据目录>
py -3.12 -X utf8 -B tools/verify_detail_lifecycle.py --out <新的状态生命周期证据目录>
```

桌面脚本创建实际 Tk 窗口，通过控件执行扫描、选择、文件预览、安装、下载、备份、恢复、撤销、报告导出与健康检查。对话框目标和确认由测试提供；截图限定在程序自己的窗口。检查数包含等待后台完成和布局断言，不代表同等数量的产品功能。截图须人工查看，特别是最低尺寸、长文字和底部操作区。

测试还覆盖下载取消后的完整队列、回执写入失败时的保留状态、离线导入取消、损坏缓存重读、同 GUID 异游戏候选、重复与 CRC 损坏等边界。原型中普通文件操作一旦完成，不因取消自动撤销。

0.4 的升级验收覆盖原生 HDROP 消息、中文多路径输入、KK/KKS 切换、任务继续、目录完整分页、搜索和筛选，以及旧 INI 迁移。原生消息验收不冒充真人从资源管理器拖动鼠标。续传测试另使用回环 HTTP 和自己创建的子进程，验证强制结束后在新进程恢复；它不是物理断电测试。

导航验收使用真实 Tk、两万条合成目录与可控制的慢读取，检查单窗口、页面状态保留、忙碌时导航与取消、任务回调不抢页、过期读取隔离、失败重试及最小尺寸。输出的切页时延是本机样例结果，不是跨电脑性能承诺。重复循环的断言数不能当作独立功能数量。

0.5布局检查打开右侧详情并保留列表，切换不同页面核对详情隔离、关闭和返回选择，验证目录菜单、选中与忙碌按钮、搜索防抖、设置dirty与行内错误、取消游戏切换时的草稿保留。1120×800及1440×900截图只捕获测试自己的窗口；窗口尺寸测试不等于实际多显示器混合DPI验收。脚本记录运行前后源码摘要，期间代码发生变化的记录不能当作发行基线。

状态生命周期脚本使用 9 个独立临时场景，验证回执导出与当前页／标签显示内容一致性、计划到执行的原始页面归属、隐藏设置页保存失败时的页内错误呈现、延迟退出期间新草稿／已确认草稿的二次核对，以及详情与检查范围两标签的独立滚动恢复。

## 发行程序

`tools/build.ps1` 先跑测试再生成目录包。`tools/verify_portable.py` 将程序复制到全新的中文空格目录，建立隔离用户配置、合成游戏和资料目录，PATH 仅保留 Windows 系统目录；它只控制自己启动的、路径核对一致的 EXE。

```powershell
py -3.12 -X utf8 -B tools/verify_portable.py prepare --out <新的证据目录> --bundle dist/KKS-Mod-Resolver
py -3.12 -X utf8 -B tools/verify_portable.py start --out <证据目录> --tag first
py -3.12 -X utf8 -B tools/verify_portable.py inspect --out <证据目录> --tag first
py -3.12 -X utf8 -B tools/verify_portable.py close --out <证据目录> --tag first
py -3.12 -X utf8 -B tools/verify_portable.py start --out <证据目录> --fixture --tag scan
py -3.12 -X utf8 -B tools/verify_portable.py scan --out <证据目录> --tag scan
```

向独立 EXE 提供合成卡片路径，通过原生 F5 触发“开始检查”，确认报告来自该进程及指定卡片。重新启动核对保存的配置、历史与随包 Python/Tcl/Tk 模块；最后正常关闭。拖放处理另由源码中的同进程原生 HDROP 检查覆盖，不等同于便携 EXE 的真人 Explorer 拖放；后者保持未验。环境或人工控制阻止的步骤要标未完成，不能用源码生成报告替代独立 EXE 扫描。

`tools/package_release.py --out releases/<新版本>` 只收许可的源码/运行文件，拒绝个人状态、原程序、反编译文件与链接越界。每个包内有文件摘要，外层有 ZIP 摘要。实际测试系统、未签名与跨电脑未测情况写入本轮发布说明。
