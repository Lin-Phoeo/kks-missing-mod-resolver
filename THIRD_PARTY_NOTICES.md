# 来源与依赖

本项目是独立的 Python 实现；`src` 不包含原 MMManager 的反编译模块、原程序内置下载数据库、图标或用户卡片。

## 数据格式参考

- IllusionMods/KKManager，固定提交 `71d7c85178e427d59343e83579c28bdc2e6d6aab`：角色卡、服装卡及块目录格式。
  https://github.com/IllusionMods/KKManager/tree/71d7c85178e427d59343e83579c28bdc2e6d6aab
- IllusionMods/BepisPlugins，固定提交 `3f3af735cb0449f2e5f6cc0ff843c416c367a58d`：KKEx、Sideloader引用字段及ZIPMOD清单。
  https://github.com/IllusionMods/BepisPlugins/tree/3f3af735cb0449f2e5f6cc0ff843c416c367a58d

这些项目保留各自许可。本项目引用格式与行为事实，不附带它们的源码文件。私有研究中的反编译参考稿与本项目分开放置，不列为本项目源码。

## 运行与打包依赖

- Python：PSF License；标准库 tkinter 调用 Tcl/Tk。
- Tcl/Tk：Tcl/Tk许可，便携版保留其授权文件。
- msgpack-python：Apache-2.0。
- PyInstaller：GPL-2.0-or-later with bootloader exception，作为构建工具；其例外允许打包独立程序，原许可文本随构建材料保留。
- Cython（可选构建工具）：Apache-2.0，仅用于 `tools/build_protected.py` 在构建期将源码编译为原生 `.pyd` 扩展模块。

本项目自有代码采用 MIT 许可证（见根目录 `LICENSE`）。第三方依赖的许可不因复制或打包而改变。
