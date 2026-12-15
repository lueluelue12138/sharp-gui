# Sharp GUI v2.0.0 ComfyUI 工作台补丁 / ComfyUI Workbench Patch

适用于 Sharp GUI v2.0.0 正式发布的 Windows 便携包。原版和已装「单图预览热修复」的便携包都可直接安装。 / For the officially released Sharp GUI v2.0.0 Windows portable bundles, with or without the previous single-image preview hotfix.

1. 退出 Sharp GUI。 / Close Sharp GUI.
2. 把补丁 ZIP 的全部文件解压到 `portable-run.bat` 所在目录。 / Extract every file from the patch ZIP into the folder containing `portable-run.bat`.
3. 双击 `apply-comfy-workbench-patch.bat`。成功后从 `portable-run.bat` 启动。 / Double-click `apply-comfy-workbench-patch.bat`. When it succeeds, launch `portable-run.bat`.
4. 在图库工具里打开「编辑」「扩展」或「空间重构」。 / Open Edit, Expand, or Spatial Reframing under Gallery Tools.

请在运行 Sharp GUI 的那台电脑上安装并启动 ComfyUI，并按工作台中「查看工作流」所列的清单准备自定义节点和模型。工作台默认连接 `http://127.0.0.1:8000`。使用其他端口时，在启动 Sharp GUI 前设置 `SHARP_PORTRAIT_COMFY_URL`。 / Install and launch ComfyUI on the Sharp GUI host. Use View Workflow in each workbench to find the required custom nodes and models. The default address is `http://127.0.0.1:8000`. For another port, set `SHARP_PORTRAIT_COMFY_URL` before launching Sharp GUI.

要撤销补丁，关闭 Sharp GUI 后运行 `revert-comfy-workbench-patch.bat`。它会恢复安装补丁前的状态。如果当时已装旧热修复，旧热修复也会恢复。使用内置更新前，请先撤销已安装的补丁。 / To uninstall, close Sharp GUI and run `revert-comfy-workbench-patch.bat`. This restores the state from before installation, including the previous preview hotfix when present. Remove installed patches before using the in-app updater.

补丁包含 `websocket-client` 1.8.0 的运行代码，用于实时任务进度。Apache 2.0 许可证随补丁安装到 `backend/services/_workbench_vendor/WEBSOCKET-CLIENT-LICENSE.txt`。 / The patch includes the runtime code of `websocket-client` 1.8.0 for live job progress. Its Apache 2.0 license is installed at `backend/services/_workbench_vendor/WEBSOCKET-CLIENT-LICENSE.txt`.
