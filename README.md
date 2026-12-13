# YSU 校园网自动连接（校园网自动重连 v3.9.3）

面向燕山大学（YSU）校园网的 Windows 桌面端自动监测与重连工具，提供断网检测、本地离线验证码识别、WiFi 优先级切换、运营商服务核实、断联诊断与录屏取证，以及本机 HTTP API 服务。

## 主要功能

- **自动断线检测与重连**：支持常规门户与学校 HTTPS 门户 `/portal/` 预检；自动识别账号登录表单与「请选择服务」页面，并勾选核实「记住本设备的上网选择」。
- **离线验证码识别**：集成 `ddddocr` + `onnxruntime` 在本机完成验证码识别，不向第三方上传图像或凭据。
- **保护与限流机制**：同一段持续断网及滚动 24 小时均限制最多 5 次自动认证，状态与冷却时间持久化保存在 SQLite（跨重启生效）；检测到密码错误、账号冻结或登录频繁时自动暂停。
- **WiFi 优先级与运营商核实**：支持按自定义优先级选择 Windows 已保存的无线网络（不读取 WiFi 密码）；支持定期通过学校只读接口核实当前出口运营商，并在不一致时自动切回目标服务。
- **Clash TUN 分流配合**：内置燕山大学校园网直连规则辅助脚本（`source/clash-campus-direct.js`、`source/install_clash_rules.py`）与认证期间的 TUN 守护逻辑。
- **断联诊断与重连录屏**：记录断连事件日志、网卡与无线状态、DNS/TCP/TLS/HTTP 诊断快照、失败截图与本地 MJPEG AVI 重连录屏，所有数据仅保存在本机 `%USERPROFILE%\ysu_auto_net\data`。
- **本机控制 API**：运行后在 `http://127.0.0.1:48763/api/v1` 提供本地接口（仅本机免密访问），支持状态查询、受限浏览器操作与异步任务追踪，详见 [API文档.md](./API文档.md) 和 [openapi.json](./openapi.json)。

## 目录结构

```text
.
├── source/                  # 核心源码、单元测试与打包脚本
│   ├── app.py               # 桌面主程序入口（CustomTkinter + 系统托盘）
│   ├── portal.py            # 校园网门户驱动与本地 OCR
│   ├── network.py           # 外网连通性与校园网入口探测
│   ├── network_status.py    # Windows 网卡/WiFi 状态与切换
│   ├── safety.py            # 限流账本、加密配置存储与单实例锁
│   ├── service_guard.py     # 出口运营商核实与服务纠正
│   ├── proxy_guard.py       # Clash TUN 状态保护与直连检查
│   ├── outage_report.py     # 断联诊断报告采集
│   ├── media.py             # 重连过程录屏与截图
│   ├── api_*.py             # 本机 HTTP API 服务、Schema 与 Python 客户端 SDK
│   ├── test_*.py            # 单元测试套件
│   ├── requirements-lock.txt# 锁定的 Python 依赖版本
│   ├── YSUAutoNetV3.spec    # PyInstaller 打包配置
│   ├── repack.py            # 增量重打包脚本
│   └── deploy.ps1           # 本地安装与更新脚本
├── 使用说明.md              # 详细使用与策略说明
├── API文档.md               # 本机 API 接口文档与调用示例
├── openapi.json             # OpenAPI 3 规范文件
└── 第三方许可/              # 第三方开源组件许可声明
```

## 快速开始（从源码运行）

运行环境要求：Windows 10/11、Python 3.12、已安装 Microsoft Edge。

```powershell
# 1. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装依赖
pip install -r source/requirements-lock.txt

# 3. 启动主程序
python source/app.py
```

### 运行单元测试

```powershell
python -m unittest discover -s source -p "test_*.py"
```

### 使用 PyInstaller 打包可执行文件

```powershell
pyinstaller source/YSUAutoNetV3.spec
```

打包产物位于 `dist/校园网自动重连.exe`。本仓库仅包含源码与文档，未提交打包后的二进制文件。

## 隐私与安全说明

- 账号、密码与浏览器登录状态仅在用户本机加密保存于 `%USERPROFILE%\ysu_auto_net\data`，不会包含在本仓库中。
- 本仓库不包含任何个人运行日志、历史数据库、截图或录屏文件。
- 第三方依赖许可文件见 [第三方许可/](./第三方许可)。
