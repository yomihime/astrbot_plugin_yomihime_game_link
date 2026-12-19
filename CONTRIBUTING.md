# 贡献指南

本文件面向仓库开发者，不随插件 ZIP 发布。面向插件用户的说明在[README](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/README.md)；用户可见更新记录在[CHANGELOG](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/CHANGELOG.md)。

## 环境

发布构建使用 Python 3.13.9，并固定 setuptools 80.9.0 和 wheel 0.45.1。本地验证使用以下环境：

- 代码检查使用 Ruff 0.12.0
- 安装时使用 `requirements.txt`。只有具体调用依赖某版接口或返回值时才声明版本下限。本地可用 `-c requirements-verified.txt` 复现一组实测版本，覆盖网络、签名、日历与图像。日历使用系统 IANA 时区库或 tzdata；地区规则变更后，提醒时间取决于部署环境的数据版本
- 离线 Host 合同测试依赖单独放在 `requirements-test.txt`：PyJWT 2.10.1、FastAPI 0.135.2、Starlette 0.52.1、HTTPX 0.28.1、Quart 0.20.0、jsonschema 4.23.0；运行依赖声明检查使用 packaging 26.3。它们不加入插件运行依赖。其余传递依赖由 pip 解析，此文件不是完整依赖锁定文件
- Node.js 24 用于前端类型检查、构建及页面状态/DOM 合成测试；前端依赖由 `pages/frontend/package.json` 和锁文件声明，使用 `npm ci --prefix pages/frontend` 安装，不是插件运行依赖

主测试与发布构建使用 Python 3.13.9。最低宿主 AstrBot v4.29.0 的 Python 要求为 `>=3.12`，SDK 的要求为 `>=3.11`；Host 合同测试因此要求 Python 3.12 或以上，并不提高 SDK 的最低版本。可另建 Python 3.12.14 虚拟环境验证 FF14/Host 合同；发布构建仍使用 3.13.9。

本地在隔离虚拟环境中安装相同版本：

```powershell
& 'C:\Path\To\Python313\python.exe' --version # 先确认明确路径为 3.13.9
& 'C:\Path\To\Python313\python.exe' -m venv .architecture-refactor/test-venv
. .architecture-refactor/test-venv/Scripts/Activate.ps1
python -m pip install setuptools==80.9.0 wheel==0.45.1 ruff==0.12.0
python -m pip install -r requirements.txt
python -m pip install -r requirements-test.txt
```

## 准备离线 Host 合同源码

Host 页面和 runtime 测试从独立的 [AstrBot 上游源码](https://github.com/AstrBotDevs/AstrBot/tree/db4ce0c4b0ae94f443c641f0f78cc9228ddabbeb) 读取真实 DTO 和 auth/dispatch AST，最低版本为 v4.29.0、commit `db4ce0c4b0ae94f443c641f0f78cc9228ddabbeb`，合同测试也接受官方 v4.29.1（`dffe922773725e9c178392c423676ad65044748c`）。环境变量 `YGL_TEST_ASTRBOT_SOURCE` 必须指向该 checkout 下的 `astrbot` 目录，不能指向插件仓库或正在运行的用户实例。

以下 PowerShell 命令仅准备源码；不会启动 Host、运行 Host 安装脚本或修改实例配置：

```powershell
Add-Content -LiteralPath .git/info/exclude -Value '/.architecture-refactor/host-contract/'
git clone --filter=blob:none --no-checkout https://github.com/AstrBotDevs/AstrBot.git .architecture-refactor/host-contract
git -C .architecture-refactor/host-contract sparse-checkout init --cone
git -C .architecture-refactor/host-contract sparse-checkout set astrbot/api astrbot/dashboard astrbot/core
git -C .architecture-refactor/host-contract checkout --detach db4ce0c4b0ae94f443c641f0f78cc9228ddabbeb
$env:YGL_TEST_ASTRBOT_SOURCE = (Resolve-Path .architecture-refactor/host-contract/astrbot).Path
```

Linux 可用相同 Git 命令，并设置 `export YGL_TEST_ASTRBOT_SOURCE="$PWD/.architecture-refactor/host-contract/astrbot"`。源码目录通过 Git 本地 exclude 忽略，不作为插件或 SDK 构建输入。

helper 每次加载前检查 checkout 根目录、HEAD、两处版本声明、相关源文件的 SHA256（UTF-8、LF 换行）和相关文件的 Git 脏改。缺少环境变量、源码、Git 或固定测试依赖，以及版本、commit、摘要或依赖版本不匹配，均报告 `AstrBot contract test environment` 错误；不得用 skip 或 mock Host 合同绕过。无需安装 AstrBot 的完整依赖或访问任何真实实例。

管理鉴权回归执行所选宿主版本的源码。可运行 `python -m unittest -v tests.host.test_admin_pages tests.host.test_global_admin_commit_fence tests.packaging.test_runtime_dependencies` 核对真实 auth/dispatch、验证器接口及依赖声明；完整 discover 也包含这些入口。验证器必须是当前请求应用自有 adapter 所绑定服务器的同步方法，可接受两个位置参数并返回精确二元 tuple，错误项必须为精确空字符串；重命名参数、兼容的可选参数与 varargs 不应误拒。异常、不兼容签名、异步或生成器接口均拒绝，不能按宿主版本标签代替接口合同。此回归不扩大元数据声明的宿主支持范围，也不替代真实 Host 验收。

## 构建插件包

发布所需的前端编译产物（含 `modules/ff14/pages/dist/`）、资源索引 `pages/resources.json` 与 manifest 资源摘要随源码入库，供仓库链接安装使用。按依赖顺序执行前端安装、类型检查、构建、测试字体准备、前端构建验证，最后执行发行构建：

```powershell
npm ci --prefix pages/frontend
npm run typecheck --prefix pages/frontend
npm run build --prefix pages/frontend
python scripts/prepare_test_font.py
python scripts/verify_frontend_build.py
python scripts/build_release.py
```

生成 `dist/astrbot_plugin_yomihime_game_link-v0.2.16.zip` 与 `dist/SHA256SUMS`。默认普通 ZIP 包含闭合全文件清单、私有 SDK 和完整静态页面，无需配置签名身份或逐包批准。显式 `--signing-key` / `--test-signing` 保留旧签名格式兼容，普通构建不需要这些参数。

`--tag v0.2.16` 仅验证 metadata 版本，不创建 tag。Core 与 DLC 独立构建和发布；每 ZIP 严格小于 16,000,000 字节。Core 的默认分支归档同时支持 AstrBot 仓库链接安装。市场条目也可用 download_url 指向指定版本的 Release ZIP。详见[完整发布包](docs/release-packaging.md)。

发布前，先运行前端构建和 `scripts/build_release.py`，再用 `python scripts/repository_archive.py --write-manifest dist/astrbot_plugin_yomihime_game_link-v0.2.16.zip` 刷新仓库根目录的 `release.json`。随该提交纳入更新的页面和清单。打标签前可用 `python scripts/repository_archive.py dist/astrbot_plugin_yomihime_game_link-v0.2.16.zip` 对照当前提交的 Git 归档与 Release ZIP。

### SDK 发行版本或 ABI 变化

生产模块使用每代私有 SDK facade，通过模块契约与 features 协商兼容性，不依赖全局 pip SDK 发行号。新协议内兼容更新通过生命周期排空切换，不要求整个 Host 重启。共享或原生依赖变更需要单独环境维护；旧 pre-coordinator alpha 的首次迁移不承诺热切换。外部降级（含普通手动上传）拒绝，仅支持当前授权下内部 last-good 回退，无公开跳过版本校验。

## 日志与诊断

新增或修改失败链路时遵循[日志分级与诊断契约](docs/logging-contract.md)：正常成功不刷屏，失败按调用聚合，DEBUG 保留有界安全阶段，取消和权限控制不被诊断吞掉。

## 验证

GitHub Actions 仅在推送新建的 `v主版本.次版本.修订版本` 标签时运行发布构建。Ubuntu 单任务检查前端类型、编译结果与仓库内容，构建带标签校验的干净 ZIP，对照 Git 归档和 SHA-256，运行离线安装和升级冒烟，再上传 ZIP 与 `SHA256SUMS`。分支推送、PR、移动或删除标签均不会运行发布构建。

提交前在本地运行 Ruff，并按下文准备全量测试所需的前端、字体、离线 Host 合同和 SDK wheel。

```text
ruff check .
ruff format --check .
```

准备上述环境后，可先运行限定测试：

```text
python -m unittest -v tests.host.test_astrbot_contract tests.host.test_ff14_pages tests.host.test_astrbot_runtime tests.host.test_item_display_contract tests.modules.ff14.test_item_display
node tests/pages/ff14/test_ui_a.mjs
node tests/pages/ff14/test_item_display.mjs
```

第二个 Node 测试调用当前 PATH 中的 `python` 导出实际产品与 `project_result` DTO，再交给页面渲染器验证；运行时需已激活对应虚拟环境，也可用 `YGL_TEST_PYTHON` 明确指定虚拟环境解释器。页面测试验证合成 DOM、状态和 bridge 交互边界，不替代真实 AstrBot 页面中的亮暗主题、窄屏、键盘和截图验收。

全量测试需要明确指定刚构建并验证的 SDK wheel：

```powershell
$env:YGL_TEST_SDK_WHEEL = (Resolve-Path dist/yomihime_game_link_sdk-0.1.0a25.dev60-py3-none-any.whl).Path
python -m unittest discover -s tests -t . -v
python scripts/check_doc_links.py
```

上述 unittest 前，先按“构建插件包”完成前端 build 和 `verify_frontend_build.py`。页面输出、安全与发行包边界专项回归可运行：

```text
python -m unittest -v tests.storage.test_windows_ci_boundaries tests.integration.test_managed_key_acl_boundaries tests.packaging.test_build_output_safety
node --test tests/packaging/build-output.test.mjs
```

Linux 对应 `export YGL_TEST_SDK_WHEEL="$PWD/dist/yomihime_game_link_sdk-0.1.0a25.dev60-py3-none-any.whl"`。真实宿主 ZIP 冒烟测试使用独立完整宿主环境，步骤见[真实宿主验证](docs/real-host-smoke.md)。

每次验证应报告已通过、失败和跳过的用例，并记录真实宿主安装、浏览器交互与实际 IM 投递各自的结果。

可在隔离环境中执行 `python -m pip install -r requirements.txt -r requirements-test.txt -c requirements-verified.txt` 和 `python -m pip check`，再运行全量回归，或使用 `python -m unittest -v tests.packaging.test_runtime_dependencies` 检查依赖声明。

在本地 NTFS 开发目录中，可以用以下命令验证原生文件操作及 SDK/Core 启动。记录跳过用例的原因；正式包的宿主安装另见真实宿主验证。

```powershell
$env:YGL_TEST_S4_WORK_ROOT = (Get-Location).Path
python -m unittest tests.extensions.test_windows_fs tests.integration.test_s4_core_runtime -v
```

在 Linux 或容器中，使用运行 AstrBot 的普通账户和可写数据卷验证数据库初始化与重载。凭据目录依赖 POSIX 目录文件描述符、所有者检查及禁止跟随链接。离线迁移监督另需 pidfd_open。macOS 与 ARM64 的验收应记录宿主启动及目标平台原生依赖的安装结果。

## 文档与许可

README、CHANGELOG 和本文件用于公开项目说明；仓库中的设计、路线图和协作材料可能面向开发过程，不应作为插件已经提供的用户功能说明。提交插件代码或资源时，请保留其各自适用的版权与许可声明；本指南不重新定义或合并不同工件的许可。

R5 isolated tool tests require the pinned Host core/agent, core/provider, core/star, core/platform, core/pipeline/process_stage and astr_agent_context.py sources. Prepare astrbot/core through sparse-checkout before running the tests; tests validate every required source hash and never fetch missing files automatically.
