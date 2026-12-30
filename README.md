# 如月怜的游戏连结

面向 AstrBot 的游戏信息插件，当前仍处于开发阶段。插件介绍、安装包和开发说明也可查看[仓库](https://github.com/yomihime/astrbot_plugin_yomihime_game_link)。

> Windows 存储：全新且没有旧库存的实例会在运行身份的 KnownFolder LocalAppData 下选择专属私密存储，不要求先修改整个 AstrBot 数据目录的 ACL。现有布局保留原位；只有权威根和数据库安全性确认后才可隔离不安全凭据子树。若凭据存储进入 `blocked/unknown`，不读取环境密钥、不降级到其他目录或新库，秘密读写均关闭；部署者修复运行身份/访问条件后，正常冷重启同一 Host。不要清 selector、改真实 ACL 或重填旧密钥。CLI 仅提供迁移计划，当前不支持生产旧库迁移；Windows 本地证据与 Ubuntu CI 分开，详见下方[Windows 文件系统要求](#windows-文件系统要求)。

游戏连结可通过 AstrBot 的插件管理安装和更新。Steam DLC 单独安装，Core 就绪且通过兼容性检查后，DLC 会自动接入。

## FF14 功能

- `/ygl help`：当前模块目录；`/ygl ff14 help`：FF14 能力目录；具体指令后加 `help` 查看参数。
- `/ygl ff14 status`：查看当前功能状态和上游限制。
- `/ygl ff14 item <物品名称或 ID>`：查询公开物品资料与已验证的获取途径。
- `/ygl ff14 market <物品名称或 ID> [region=cn|global] [server=服务器|dc=大区] [quality=all|nq|hq] [intent=overview|min|listings]`：手动查询 Universalis 行情。省略范围时使用 FF14 模块的默认区域；名称有歧义时选择候选后保留原范围、品质和意图。最低价仅指本次返回数据，挂牌明细最多 5 条样本，不保证全部服务器覆盖或实时可买。
- `/ygl ff14 logs <服务器名> <角色名> [metric=rdps|ndps|cdps]`：查询公开角色战绩，例如 `/ygl ff14 logs 紫水栈桥 "角色名"`。服务器名或角色名含空格时可用双引号包起；也可用 `server_hint=...` 缩小重名服务器结果。
- `/ygl ff14 calendar <国服|国际服> [days=7] [timezone=Asia/Shanghai]`：查询从当前本地日期开始的日历活动，`days` 范围为 1 到 30。
- `/ygl ff14 calendar subscribe <国服|国际服> [timezone=Asia/Shanghai] [time=08:00]`：主动订阅每日活动摘要，默认每天本地 08:00。首次完整采集在设定时刻或之后完成时，当天不发送，从次日开始发送。实际发送受同步结果与任务调度影响，不承诺精确准点。
- `/ygl ff14 calendar subscriptions [page=1]`：查看本人订阅，每页最多 10 条；日历订阅管理需从本人私聊发出。
- `/ygl ff14 calendar update <subscription-id> <expected-revision> [timezone=IANA] [time=HH:MM]`：按当前 revision 修改本人订阅。
- `/ygl ff14 calendar cancel <subscription-id> <expected-revision>`：按当前 revision 取消本人订阅。

FFLogs 角色战绩查询需要按区域配置 OAuth 客户端凭据，维护步骤和平台限制见下节。国服和国际服凭据分别设置；未配置的区域会明确拒绝查询，不会改用匿名请求。物品和日历查询不需要 FFLogs 凭据。

普通聊天可查询物品、市场和公开角色 Logs。模型结合同一用户在当前会话中的相关前文理解简称、追问和选择，模块校验参数、可信目录与真实用户事件；工具返回的内容不会成为新的用户指令。物品名称或 ID 可来自相关前文。候选支持明确名称、序号或候选中实际存在的区别；含糊、否定、多个选择和询问区别会继续澄清，候选条件保持不变。

市场服务器或大区重名时会先给可信目录候选，再按用户的明确选择查询；物品、市场范围和 Logs 服务器使用各自的候选批次与 ID，不可混用。续接保存原物品、品质、价格意图和配置快照，原始或确认消息不能再次消费同一选择。

Logs 可用 `查 FFLogs 国际服 Cerberus Synthetic Hero`、`Synthetic Hero@Cerberus` 等自然表达，含空格的角色名无需特殊聊天引号。简称由模型解释为标准服务器名，再由 FFLogs 目录验证。缺参时只需补充缺少的字段；例如先给角色名，再补服务器或国服。相关前文只由现有模型对话上下文理解，模块仅保留五分钟内的有界待补参数和候选；更正条件会替换旧批次。重名服务器需要明确一个候选或其区域/数据中心。市场与 Logs 的聊天默认范围依次考虑用户明确区域、可信服务器归属、当前查询表达的简繁中文或其他语言、最近相关用户请求语言，最后采用 FF14 模块默认；仅有名称、数字或不明确混合语言不会由名称推断范围，明确区域与服务器冲突时会澄清。命令与网页使用 FF14 模块配置的默认区域。

Logs 的 `metric=rdps|ndps|cdps` 省略时使用 rDPS；`zone_id=N difficulty=N partition=N` 必须一起提供。聊天最多返回 20 项，缺失值与来源更新时间保留未知；角色排名不表示全体输出分位或战斗分析。模型接收结构化来源事实并按既有人格组织回答。有限市场样本不能证明全服绝对最低，World 上传、来源获取及挂牌创建时间分别处理，未知不补零。“已配置但凭据不可用”时，具体原因未通过角色查询接口公开，请管理员从配置管理核对加密与来源状态。

FFLogs 输出统计尚未实现，当前不提供；旧 `output` 指令不再注册。

这些是开发版实现，离线检查、真实宿主启动与真实业务服务验收分别记录。当前入口与验证边界见[首版能力清单](docs/ff14-first-release.md)；实际 FFLogs、日历来源、订阅投递及 QQ/NapCat 仍需本地验证。

### FF14 插件页面

在 AstrBot 插件列表点击“打开视图”（显示器图标），默认进入 `00-game-link` 查询壳。导航来自本次运行的模块目录；FF14 提供物品、市场、公开角色 Logs 和日历页。退役的 `ff14` 定位页已删除。目录声明不自动授予网页调用或管理权限，无法确认的凭据状态和来源新鲜度显示未知。刷新状态、主题和语言不自动提交业务查询；同模块切页保留已加载资产，生命周期失效后须从宿主正式入口重新打开。

FF14 的服务器目录供 Logs 区域识别和市场范围解析共用，成功获取后持久保存。已知服务器直接使用保存的目录；首次没有目录或遇到未知名称、ID 时才向 Universalis 获取完整目录，重复未知输入受刷新冷却限制。刷新失败保留已有有效目录，不因时间流逝、重启或普通更新清除。需要重建时，在 FF14「业务配置」点击「清除服务器缓存」，下次查询会重新获取；此操作不清除行情、成绩、订阅或其他配置。未能确认归属的测试世界不会被当作可查询服务器。

网页查询需要正常 Dashboard 登录和有效的 `web_public_origin`，只在手动提交时请求来源。“停止展示”使旧结果不再显示，不保证取消后台请求。本人订阅仍从本人私聊管理。普通配置与 FFLogs 凭据在唯一 `00-game-link` 页面内的管理视图维护，不能从公开查询视图写入；管理操作仍使用独立的授权检查，AstrBot 模式无需再输入独立 Core 管理口令。更新按模块兼容和宿主生命周期合同处理，不要求为 alpha 阶段统一清库或重装。安装包上传成功不证明正在运行的实例已经重新载入。

### 配置归属与管理

从 `00-game-link` 内的管理视图读取当前值与 revision，修改后按 CAS 保存；发生冲突先重读并复核，不覆盖并发修改。FF14 默认区域和日历字段属于 FF14 模块；Core 只提供通用图片主题。无效当前配置可在已登录的设置页修正，再在配置维护重新校验恢复。保存保留授权和 revision/CAS 检查，不会静默重置数据。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| FF14 默认区域 | `cn` | FF14 游戏服务区域 `cn`/`global`，不是语言或时区；市场省略范围分别为国服全区、标准国际四区 |
| 日历默认查询天数 | `7` | 整数 1–30，用于省略 `days` 的新查询 |
| 日历默认时区 | `Asia/Shanghai` | 可解析的 IANA 时区，用于省略 `timezone` 的新查询和新订阅 |
| 新订阅每日摘要时间 | `08:00` | 严格的 24 小时制 `HH:MM`，用于显式新建订阅时省略 `time` 的情况 |
| 日历后台同步周期 | `21600` 秒 | 可选 6、12、24 小时；控制新同步调度 |
| 图片主题 | `warm_paper` | Core 默认主题；模块可选择跟随 Core 或独立覆盖 |
| FF14 订阅总开关 | 开启 | 仍须用户显式订阅；关闭不删除订阅，恢复不补发暂停窗口 |
| 宿主网页访问地址（`web_public_origin`） | 空 | 仍由原生插件配置管理；填写浏览器实际访问的单一 http(s) origin，仅协议、主机和端口 |

显式参数优先；修改默认值只影响之后的新查询或新建订阅，不自动创建订阅或改写既有订阅。候选续接固定原查询上下文。默认区域由 FF14 模块声明。旧 Core 普通配置中的 `default_region` 仅在 FF14 目标字段缺失时按受审复制策略作为兼容来源；这不表示所有旧配置或存储布局都可自动迁移。当前更新不要求清除配置或凭据。普通配置不存储 FFLogs 秘密；模块总开关不能替代用户的显式订阅授权。

网页访问地址留空或格式无效时，仅关闭网页查询，聊天和后台功能保持原有规则；修改后保存、重载并重新打开页面。使用反向代理时填写浏览器实际访问的地址，不填写内部服务地址。

服务端校验日历范围、IANA 时区和严格 `HH:MM`，非法值不得标为生效。若当前配置无效，使用受控管理读取及修复路径；不能靠重新打开公开查询或强制启用绕过。更新加载不会因此自动删除旧数据；当前不支持生产旧库迁移，详情见[迁移监督边界](docs/storage-migration-supervision.md)。

### FF14 国服新闻订阅

在 GameLink 的 FF14「业务配置 → 国服新闻订阅」中填写新闻推送目标，或先配置新闻管理员，再在目标私聊/群组执行 `/ygl ff14 news addhere`。

- 新闻管理员：`平台实例ID:账户ID`，多项用逗号分隔。默认留空，普通用户不能使用 `addhere`。这里是 AstrBot 的平台实例 ID，不是平台类型名称。
- 新闻推送目标：`平台实例ID:FriendMessage:账户ID` 或 `平台实例ID:GroupMessage:群ID`，多项用逗号分隔；最多 20 个目标。配置目标与 `addhere` 均由现有 Core 订阅和路由管理。
- QQ 官方机器人支持字母数字组成的 UID/OpenID，不要求填写数字 QQ 号。在目标会话执行 `/sid`，推送目标直接复制完整 UMO；新闻管理员填写其中的 `Bot ID:UID`。AstrBot 自身管理员列表仍按宿主要求填写 UID，与本插件的新闻管理员不是同一字段。私聊 UID、群会话 ID、平台实例 ID 不可互换；不同机器人实例的同名 UID 也不是同一个授权主体。
- 示例（虚构 ID）：管理员 `official_a:A1B2C3D4E5F60718293A4B5C6D7E8F90`；私聊目标 `official_a:FriendMessage:A1B2C3D4E5F60718293A4B5C6D7E8F90`。群目标应在对应群中重新执行 `/sid` 获取，不要把私聊目标改为 `GroupMessage`。
- QQ 官方主动推送（WebSocket 与 Webhook 两种接入）经 AstrBot 适配器发送，受平台权限、频率及宿主会话状态限制。部分宿主版本在重启后缺少群会话信息时可能静默跳过。宿主返回 `True` 不足以证明 QQ 已接收，因此官方 QQ 投递记为 `UNKNOWN`，不会自动重发以免重复；请查看 AstrBot 日志并在目标会话实际核验。此状态不表示消息一定失败，也不会停用订阅；后续新文章或新修订仍正常尝试投递。
- Steam ID32/ID64 属于游戏账户，与以上聊天身份独立，绑定规则不变。

- 每条消息按“标题 → 分类 → 时间 → 摘要或修改差异 → 原文链接 → 官网桌面版完整长截图”发送，不再生成新闻卡片。简述从正文抽取，不调用模型、不使用重复标题的列表摘要。新文章及每个已观察的新内容版本各推送一次，未变化内容不重复，回退旧内容也视为新修改；长图必要时完整分片放在同一消息链。当前 AstrBot 官方 QQ Webhook 适配器无法主动发送多图时，本插件在调用发送前改用完整文字和链接并提示截图不可用；单图及 WebSocket 多图仍走原发送链。截图保留官网实际排版及正文图片；只复用运行 AstrBot 环境已有的 Edge/Chrome/Chromium，不下载浏览器、不用远程截图服务；缺少浏览器或控制层、网页加载失败或长图超限时，保留文字和链接并说明截图暂不可用。截图环境与边界见[新闻版本与长截图](docs/ff14-news-mobile-screenshot.md)。
- 首次完整采集只建立基线，不补发历史新闻；此后默认每 15 分钟检查，每个订阅每轮最多处理 3 篇，其余积压持久保存。可将周期改为 60 分钟。
- 相同完整目的地的重叠订阅合并；官方 QQ 同一机器人实例内，独立会话产生的不同 UMO 若实际指向同一群，也按业务新闻版本去重，原始 UMO 和授权保持不变；同一官网新闻 ID 的实质内容新版本会再次推送，未变化内容不重复，回退旧内容也视为新修改。发送结果为 `UNKNOWN` 时不自动重发，也不声称已送达或端到端 exactly once。
- 从配置中删除目标只取消该配置创建的订阅；同一会话由 `addhere` 创建的订阅仍保留。总订阅开关同时控制日历和新闻。

新闻来源是国服官网的公开 JSON 接口。多个订阅共享采集结果，保留官网最近 50 篇的详细摘要和正文对比片段。更早的公告在目录内保留精简版本信息，观察到内容变化时仍可通知。旧正文已清理时，消息会提示修改并附原文链接。目录较大时，采集器分轮检查历史分页，每轮最多获取 12 篇详情。已从完整目录消失又重新上架的公告可能被重新识别为新公告。详情失败时保留已确认的基线。官网未提供标题或可用正文时会明确标注。同一平台实例、同一会话 ID 的群组与私聊类型冲突时，Core 保留原路由并拒绝覆盖。

此变更处于云端开发验证阶段；真实 Host、用户平台路由、字体与实际 IM 投递待本地验证，步骤见[新闻功能交接](docs/ff14-news-cloud-handoff.md)。


### FFLogs 来源凭据

在 `00-game-link` 页面内的管理视图之 FF14 分组分别管理国服、国际服 Client ID 与 Client Secret。托管主密钥只会在受限插件数据目录、存储状态允许时初始化；“凭据存储”面板可查看状态、重试初始化和验证恢复原密钥。已有加密数据、未知文件或来源冲突不会自动换钥；全域重置须明确确认，会使所有模块的加密配置和授权凭据失效，保留普通配置与授权记录。高级部署也可在 AstrBot 进程环境中显式提供 `YGL_SECRET_KEY`。空字符串按未设置处理。已选择环境密钥的实例仍需原密钥，非空错误值会阻止凭据读写。读取只显示配置状态和 revision，两个输入不会回填旧值；选择保留不发写入，更新须输入完整一对，清除须明确确认。凭据经 Core 加密保存，冲突后重读，不覆盖其他管理员修改。保存成功只表示“已保存、上游未验证”，不证明 FFLogs 认证或角色查询成功。加密状态未就绪时拒绝保存，不能降级为明文。

不要在公开查询页、原生普通配置、聊天、URL 或日志中填写凭据。未配置、已配置但不可使用、认证拒绝、超时、限流与上游异常分别处理；国服与国际服不相互借用。新的表单和错误分类仍须另行真实验收，不以合成凭据测试证明上游可用。

### 独立或离线管理员维护（保留入口）

以下是独立认证的离线运维入口，不是 AstrBot 管理页的必需前置，也不能在运行中的实例上执行。它保留文件所有权、安全目录与独立管理员凭据校验。

先停止 AstrBot，并确认该逻辑插件实例已经由 Host 初始化。在安装包目录 `astrbot_plugin_yomihime_game_link/` 的父目录，用具备本地文件所有者权限的交互终端运行；`--data-dir` 是逻辑插件数据根目录，须为绝对路径且不得含 `..` 路径分量。工具通过与运行时相同的私密存储选择器找到现有数据库、密钥和密文目录；Windows 新实例的数据库可能不在逻辑根下。平台验证边界见下文。不要从源码工作树或聊天命令执行：

```text
python -m astrbot_plugin_yomihime_game_link.scripts.admin_credentials --database <selected-existing-database> bootstrap
python -m astrbot_plugin_yomihime_game_link.scripts.configure_source_credentials --data-dir <existing-data-dir> --realm cn set
python -m astrbot_plugin_yomihime_game_link.scripts.configure_source_credentials --data-dir <existing-data-dir> --realm global set
```

首次使用先对 Host 已选中的现有数据库 bootstrap 独立管理员凭据；不要把保留的旧 source 数据库当成迁移后的当前库。凭据仅通过隐藏提示输入。FFLogs 客户端 ID 和密钥也使用隐藏提示，可按区域分别设置；清除区域凭据使用对应命令并将 `set` 改为 `clear`。凭据维护命令持有选中存储的本地维护锁和私密目录 guard，使用其持久主密钥；托管来源无需另设环境变量，高级环境来源必须在 AstrBot 与维护命令中显式提供同一份 `YGL_SECRET_KEY`（base64 编码的 32 字节密钥）。缺失、错误或冲突的来源、选择器冲突、未知／旧 schema、fenced epoch 或权限不足均拒绝，不创建空数据库、不自动迁移、重置或回退到旧 source。Windows 存储解析可能建立空私密目录脚手架，不会因此创建数据库或密钥。迁移 CLI 只允许读取 plan；管理页只有计划查看，没有执行按钮，后端 execute 请求也会安全拒绝。当前没有生产旧部署 supervisor；停止 Host 不能使迁移 execute 可用，详见[存储迁移监督边界](docs/storage-migration-supervision.md)。不要把密钥或凭据放在命令行参数中。工具要求数据库、脚本和父目录权限受限。维护进程本身不启动业务 Core，也不执行网络查询；完成配置后由管理员重新启动 AstrBot。

POSIX 入口保留交互终端和文件所有者检查；Windows 入口检查运行身份与 NTFS 目录访问权限。身份、权限或文件状态无法确认时拒绝执行。操作者须先停止 AstrBot，工具不负责停止宿主。文件系统要求见下文及[贡献指南](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/CONTRIBUTING.md)。

## 安装

在 AstrBot 的插件管理页任选一种方式安装 Core：

- **插件市场**。上架后搜索游戏连结并核对作者和仓库地址。Steam DLC 需要单独安装，先确认 Core 已就绪。
- **从链接安装**。粘贴仓库地址 `https://github.com/yomihime/astrbot_plugin_yomihime_game_link`。AstrBot 会下载默认分支中的插件和已构建页面。
- **上传 ZIP**。从 [GitHub Releases](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/releases) 下载对应版本的 `astrbot_plugin_yomihime_game_link-v版本号.zip`，在插件管理页直接上传。

安装后启用 Core。Steam DLC 单独安装，兼容的扩展会在 Core 就绪后接入。

Release 附带的 `SHA256SUMS` 可用于核对下载的安装包。

如果 AstrBot 插件市场提供完整安装包，也可从市场更新。上传后可在模块管理中查看已安装版本和运行状态。

同一协议内的兼容更新无需重启 AstrBot。Core 更新后，兼容的扩展会自动接入。首次从早期 alpha 迁移，以及共享依赖、原生库或运行环境变更，请按对应版本的维护说明操作。

更新前请备份配置、数据库和现有密钥。回退前请核对旧版本能否读取升级后的数据库。安装包的兼容、校验和恢复边界见[完整发布包](docs/release-packaging.md)。

### 安装和数据目录

在 AstrBot 实例的 `data/` 下，插件代码放在 `plugins/`，插件配置由宿主放在 `config/`。Core 和单独安装的 Steam DLC 各有自己的安装目录。下图列出两者与生成资源的主要位置。

```text
data/
├─ plugins/
│  ├─ astrbot_plugin_yomihime_game_link/
│  │  ├─ main.py
│  │  ├─ modules/ff14/             内置 FF14
│  │  └─ pages/00-game-link/       管理页面
│  └─ astrbot_plugin_yomihime_game_link_steam_dlc/  安装 DLC 时出现
│     └─ packages/steam_dlc/
├─ config/
│  └─ astrbot_plugin_yomihime_game_link_config.json
└─ plugin_data/astrbot_plugin_yomihime_game_link/
   ├─ .ygl-runtime-owner.lock      运行锁
   ├─ resources/
   │  ├─ fonts/                    下载或上传的运行字体
   │  └─ <来源>/registered/        模块登记并需要保留的资源
   ├─ cache/
   │  ├─ steam_dlc-steam/covers/   游戏封面，如 730.jpg
   │  ├─ steam_dlc-cs2/avatars/    头像，文件名不含账号
   │  └─ <来源>/thumbnails/        生成拼图时复用的缩略图
   ├─ outputs/<来源>/
   │  ├─ jobs/                     后台作业生成的图片
   │  └─ collages/                 拼图结果页
   └─ tmp/                         写入中的文件及未完成登记的标记
```

资源目录按需创建，封面采用实际图片格式的扩展名。旧 DLC 未提供用途时，Core 将下载的素材归入该模块的原图目录。同一访问范围内，内容相同的文件沿用首次存放的位置；同一素材有多个有效版本时，已有引用仍能读到对应版本。过期和正在使用的资源由 Core 根据 SQLite 登记处理。FF14 查询缓存和公告快照保存在 SQLite，普通物品查询不会单独生成物品图标目录。

普通旧库及非 Windows 布局使用插件数据目录下的 `runtime.sqlite3`。全新 Windows 实例通常使用当前运行用户的 `LocalAppData/yomihime-game-link/instances/<实例标识>/storage/` 存放数据库与密钥。备份时保留所选布局下的数据库、`keys/` 和 `secrets/`。

### Launcher 升级后缺少依赖

Launcher 更新实例时可能重建 Python 环境，保留下来的插件目录里没有这些依赖。Core 启动时会检查运行依赖，发现缺项后用 AstrBot 的安装器尝试补装一次。请在启动日志里查看缺失的包名。如果安装失败，请检查当前实例的安装源和网络，在该实例中按 [requirements.txt](requirements.txt) 补齐缺项，然后重载 Core。

日历解析和 SVG 渲染依赖分别补装，其中一项安装失败不影响另一项。Core 对这两项合计最多等待 15 秒，之后先启动其余功能。后台补装好日历依赖后，当前 Core 会自动复查并恢复可用的功能，无需等待 SVG 安装或手动重载。

缺少 `icalendar>=7` 或日历所需的 `python-dateutil` 接口时，FF14 日历查询、新增和修改订阅暂停，已有订阅仍可查看和取消。缺少 `resvg_py>=0.1.6` 或本机无法加载它时，FFLogs 等普通战绩卡片会改用随包校验的 FF14 标志 PNG。其他必需的 SVG 素材仍需渲染器。

公开查询已取得数据却只返回文字时，可在 AstrBot 日志中查找 `image_fallback`。`fallback` 为 `png_logo` 表示改用备用标志，为 `text` 表示回退文字。`category` 可区分渲染库缺失（`svg_missing`）、加载失败（`svg_load`）、接口不兼容（`svg_api`）、转换或输出异常（`svg_render`、`svg_output`），以及字体、图片大小和发送前组件构造等问题。已安装但无法加载的包需要在实例内修复，Core 不自动覆盖现有版本。

如果安装清单或文件校验失败，请通过 AstrBot 插件管理重装完整包，保留插件数据目录、配置和密钥。

### 旧缓存与大数据库

升级后，“下次加载时清理旧缓存”默认开启。Core 就绪后分批处理无引用的旧观测和可识别的退役代码副本，完成后自动关闭该选项。需要重新扫描旧缓存时，可以打开该项、保存并重载。

订阅投递的完成记录保留 30 天，之后由后台 GC 分批清理。旧记录缺少完成时间时，从升级日起保留 30 天。等待发送、待重试和送达状态未知的记录继续保留。普通事件在明细清理后被来源再次上报时，可能再次投递。公开合并事件保留业务键与路由封存记录，用来拦截晚到的重复公告。实际用量还取决于未完成任务、订阅状态、摘要窗口与可选短评。

Core 按部署机器的本地时间，每天在 **02:00–06:00** 选一个随机起点，分批清理到期查询缓存、输出记录、公开缓存素材、投递历史、已无引用的快照，以及到期的后台任务和结果。后台任务默认保留 7 天，正在运行的任务保留到结束。重载会沿用当天的起点和完成记录。实例错过整个窗口时，留到次日窗口；到 06:00 停止启动新批次。FFLogs 历史成绩缓存的有效期为 15 分钟，到期立即视为未命中，旧数据等到清理窗口再删除。访问仍有效的旧格式成绩时沿用原数据和过期时间。

白天如果查询缓存接近容量预算，Core 仍可优先释放过期项，再淘汰可移除的公开缓存。无引用的小快照也可随采集提交顺手回收。夜间清完积压后，SQLite 空闲页至少占 64 MiB 且达到全库的 25% 时才开始向操作系统归还空间。低于门槛的空闲页供新写入复用。新库默认启用增量回收，每个维护轮次最多处理约 4 MiB 空闲页。旧缓存清理开关单独控制升级后的旧数据整理。

旧库首次启用增量模式需要重写数据库。达到上述回收门槛且使用中的页不超过 128 MiB 时，GC 可以自动完成一次转换。使用中的页更多时，Core 会记录 `offline_required` 对应的维护提示，继续正常运行。管理员可在升级后停止实例和其他写入进程，备份实际使用的数据库及密钥，预留重写所需的临时空间，然后用运行实例的系统账号执行一次以下命令。普通目录和 Windows 私有存储均应填写实际使用的数据库绝对路径。

```text
python scripts/compact_legacy_database.py --host-stopped --enable-incremental "<数据库目录>/runtime.sqlite3"
```

这条命令原地转换旧库。完成后启动实例，后续由 GC 增量回收。已经启用增量或全量自动回收的库会直接返回当前模式。

如果 Launcher 已经因为 v0.2.12 的旧库过大而无法备份升级，可在停止相关实例后从解开的新包运行以下只读检查。将占位符替换为插件数据目录的绝对路径。

```text
python scripts/compact_legacy_database.py --host-stopped --data-root "<插件数据目录>"
```

对可识别的普通数据库，添加 `--output "<备份树以外的私有目录>/reduced.db"` 可生成同一数据库版本的紧凑副本，原库仍在原处。支持升级前的 0250 和升级后的 0270、0280、0290、0300、0310。请保持停机，用匹配版本核验候选及启动器备份恢复后再切换。私有迁移布局或存在未结算日志的库会报告原因。新版数据库不支持用旧插件降级打开。

## 开发

开发环境、构建命令和验证范围见[贡献指南](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/CONTRIBUTING.md)。项目更新记录见[CHANGELOG](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/CHANGELOG.md)。本地 `python scripts/build_release.py --output-dir <构建目录>` 生成普通完整 ZIP 与 `SHA256SUMS`，不需要签名密钥。旧签名格式仅作为兼容选项保留，见[完整发布包](docs/release-packaging.md)。发布插件到 AstrBot 市场时，请以[AstrBot 插件发布说明](https://docs.astrbot.app/dev/star/plugin-publish.html)为准。

Core、Host、SDK、FF14 的职责与模块入口见[模块维护速查](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/docs/module-maintainer-guide.md)；首版能力、离线检查和待真实验收范围见[FF14 首版能力表](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/docs/ff14-first-release.md)。当前文档及构建完成不代表新版本已经部署、真实 FFLogs 或全部平台验收通过。

## 来源与许可

插件骨架由 AstrBot 的[helloworld 插件模板](https://github.com/Soulter/helloworld)初始化。仓库许可证见[LICENSE](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/blob/master/LICENSE)（AGPL-3.0）；独立 SDK 及随包示例使用 [MIT](SDK-LICENSE)，两者分开授权，第三方组件保留各自许可。

## 当前安装边界

最低宿主版本为 AstrBot 4.29.0（Python 3.12 及以上），安装时由 AstrBot 检查插件元数据。仓库链接和 Release ZIP 均附带管理页面及文件清单。当前页面使用 4.29.0 引入的 Dashboard 桥接和资源令牌接口。

已验证环境为 Windows 10.0.26300 x64、Python 3.13.9、AstrBot 4.29.0，覆盖安装、启动、管理页和热更新。其他环境可以直接尝试。遇到问题可在仓库提交 issue，附宿主、Python 和系统版本，以及出错的操作。

管理入口要求当前请求应用自有 adapter 上绑定的同步 Dashboard token 验证方法，并逐次检查同源、身份、有效期、POST 与精确路径；接口缺失或返回合同不匹配时拒绝授权。宿主版本标签不代替接口验证，离线源码合同回归不代表已在目标实例安装验收。

全新空库存会在受限插件数据目录建立持久托管主密钥，普通用户可从设置页配置 FFLogs；设置页“凭据存储”只显示安全状态，不显示密钥。备份须对一致的数据库、`secrets` 与私有 `keys` 文件做受保护的完整保存，不能只复制数据库。已明确为 `needs_restore` 且库存可核对时，才按面板状态执行原密钥恢复；若状态为 `unknown/blocked`、库存数量/摘要未知或安全边界未确认，不读取环境密钥、不重填旧密钥、不清 selector、不新建存储或重置。由部署者修正运行身份或访问条件后，正常冷重启同一 Host。高级环境来源 `YGL_SECRET_KEY` 需要标准 Base64 编码的 32 字节 AES 密钥；空字符串等同未设置，只有空格的值仍属格式错误。非空值格式错误或与已选托管密钥冲突时保持阻断。普通设置、帮助和无需凭据的功能可继续使用。不要把密钥写入聊天或日志。

日常启动和写入凭据时，Windows 只核验存储根下的数据库、SQLite 旁文件和凭据子目录，无关的备份目录或正被占用的笔记文件不再阻止启动。

清点 `keys/` 和 `secrets/` 时会忽略系统生成的普通单链接文件 `desktop.ini`、`Thumbs.db` 和 `.DS_Store`，并原样保留它们。其他未知文件仍需核实。

### Windows 文件系统要求

Windows 旧实例的数据库仍在插件数据目录。使用加密凭据时，Launcher 及数据目录、SQLite 文件、`secrets/` 和已有的 `keys/` 及密钥文件可继承“已验证用户”或“用户”组的常见读取、修改权限。旧库的 `secrets/` 目录、`.blob` 密文和保存时的加密临时文件还可继承其他账户的读取和执行权限。此项兼容不适用于密钥。新密钥仍按私有权限创建。插件不会更改原有 ACL 或自动换钥。FFLogs 等业务凭据以 AES-GCM 密文保存。请保护主密钥文件和备份。能同时读取旧密钥和密文的本机账户或程序可以解密凭据。

Windows 下，数据和插件目录使用本地 NTFS 盘符路径。Core 使用 Win32 文件句柄校验文件身份、链接与访问权限，并在调用前检查所需的原生结构布局。32 位和 64 位 Python 3.13.9 均已实测原生文件操作。完整宿主的验证环境见上文。UNC 路径、重解析点和硬链接仍受现有文件操作限制。

全新且无旧数据库、密钥或秘密库存的 Windows 实例由存储选择器在运行身份的 KnownFolder LocalAppData 下建立实例专属私密目录，敏感数据库、密钥及相关临时和恢复文件使用选中的布局；不信任 `LOCALAPPDATA` 环境变量，也不先改整个 AstrBot 数据目录的 ACL。对私有布局，Host 先核验权威存储根和数据库；通过后才尝试隔离凭据子树。若子树权限不合格，安全状态会显示 blocked/unknown，环境密钥和库存摘要保持未知，所有秘密读写被锁存拒绝。身份或访问条件修正后需正常冷重启同一 Host；selector、数据库及原密钥保留。不要用手动改 ACL、清 selector、删除数据或重填原密钥排障。CLI 只提供只读计划，生产旧库迁移 adapter 尚不支持。原有目录 ACL 不会被自动修复；详见[凭据存储合同](docs/credential-storage.md)和[Windows 文件系统要求](#windows-文件系统要求)。
