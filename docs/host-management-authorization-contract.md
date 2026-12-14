# 当前 Host 管理鉴权合同

验证基线为 AstrBot 4.29.1，commit `dffe922773725e9c178392c423676ad65044748c`。版本是测试出处，不是运行时精确版本开关。

## 账号 Cookie 交换的应用参数绑定

当凭据还需绑定指定应用参数时，在独立的标量账号交换来源上声明 PlayerDelivery.bind_cookie_application。来源合同随之变化。签发方须事先签署应用参数绑定，同一授权内不得轮换。此策略不能用于角色专用来源或多字段交换。

单模板签署 `cookie_application_sha256`。同一来源需要多种模板时，改为签署非空对象 `cookie_applications`，键必须精确覆盖 `exchange_inputs.cookie`，每个值仅含 `sha256` 和布尔值 `device_enrollment`。两种格式不能并存。逐项绑定不能授予来源策略以外的设备权限，也不能通过更新回执更改其他输入的模板或权限。此格式需预先知道全部输入摘要，增加或替换输入须重新授权。既有存量设备资料仍须限定单个会话。

调用方通过现有 exchange_player_reference 提交紧凑 ASCII JSON 数组 ["cookie-application-v1", 账号主体, 已授权输入摘要, 应用参数摘要] 的 SHA-256。Core 先验证完整绑定，再以原始输入摘要匹配签发服务和后续设备步骤。已确认的重复请求也须通过相同校验。只提交内部输入、替换应用或切换账号不能复用回执。具体请求模板、设备资料和协议由受信服务审核，Core 不接收应用头或游戏凭据原文。已有调度与取消语义不变。

## 无游戏会话时的角色设备初始化

私有写能力可单独声明一个仅供设备初始化的来源。配置 PlayerDelivery 的 role_exchange 为 device_initialize，绑定固定的角色查询、唯一签发路径和受信签发方。禁止关联资源服务器、额外资源、账号路径、设备登记链或会话交换。仍须先取得当前主体在该模块和来源下的有效签名授权。没有游戏会话并不免除宿主授权。

签发声明的 exchange_inputs 两个列表均为空，单独的 device_input_sha256 限定一种已审核的初始化参数。通过既有 exchange_player_device 的 initialize 阶段提交紧凑 ASCII JSON 数组 ["role-device-v1", 主体, 角色, 区域, 参数摘要] 的 SHA-256。宿主核对外层绑定后只向签发服务提交获准的内部摘要。签发方负责执行受控操作。回执只能返回操作、父票据摘要、业务码和 PlayerDeviceResult 的四项设备元数据。不可扩展授权或变更凭据。复用已有的在途保留、确认回执、撤销检查和版本比较写入。同一授权重开可读已确认结果，新的操作须重新授权。

## 原生模块页面查询

Dashboard 模块页面通过 `POST admin/module-invoke` 查询、`POST admin/module-preview` 预览图片；两者属于现有 `READ_CONFIG` 管理页面动作。请求仅含 `owner`、`page`、`runtime_id`、`module_epoch`、`page_session`、`capability_id`、`parameters`，参数对象遵守原公共查询预算。真实宿主验证、当前页面会话与服务端声明的页面能力必须同时匹配；调用与最终返回继续验证会话、代次、epoch、路由及取消状态，不提供私有能力或聊天身份。

此链复用 Gateway 的公共安全能力集合、结果投影及图片预算，不依赖可选 `web_public_origin`。外部公共 `/invoke`、`/invoke-images` 仍要求已配置的 origin 及原公共入口授权；留空不会开放公共查询。原生页面查询沿用已有页面会话续签，传输或权限失败不自动重试业务查询。

## 管理请求

`register_web_api` 注册现行管理路由。v1 入口按官方宿主分发转到普通 Dashboard 入口；管理权限只来自真实请求绑定的宿主 Dashboard JWT 验证器。

- 仅精确 POST 路径；同源 Origin；单 Authorization 和单 Origin
- 严格 Bearer JWT 形状，不接受 X-API-Key
- 当前请求的 `dashboard_app_adapter._app` 必须就是请求应用；验证器必须是该 adapter 的 Dashboard server 上真实绑定的同步方法，拒绝 coroutine、generator 和 async-generator 函数
- 验证器签名必须能绑定 token、精确路径两个位置参数；参数名称、兼容的可选参数与 varargs 不构成拒绝理由。返回必须是精确二元 tuple，payload 为精确 dict，error 为精确空字符串；异常、不兼容或异步返回均拒绝，已创建的 coroutine 会关闭
- 必须为普通用户 token，无 token_type；未过期，username 与 PluginRequest 和 Dashboard middleware 状态一致
- 资产 token 仅用于静态文件，不能授予配置、凭据或模块管理权限
- 所有普通字段/凭据/模块管理操作仍需独立 Core source-owned proof、声明资源范围和 revision/CAS；异步边界继续验证授权 generation

不解析宿主私钥、不复制宿主 JWT 签名实现、不使用允许 API-key fallback 的 require_scope 代替普通管理用户合同。

全局普通配置、历史配置 copy、主密钥等管理动作也由 source live 围栏重新调用真实 Dashboard 验证器，核对原请求、同一主体、同一 Bearer 会话、Origin 和当前 authority；不因复核延长原 deadline。在异步边界、SQLite 提交前及最后一次 await 后继续复核，验证器异常或撤权即安全拒绝。提交前拒绝保证事务零写；提交后回执丢失不能承诺回滚，也不能自动重试写入。

## 4.29.1 页面

官方首选 `AstrBotPluginView` bridge。`pages/` 仍为支持的目录，`views/` 若存在会优先；本项目只保留一种目录，避免双根遮蔽。官方 `/views/{view}/_t/{token}/...` 路径令牌使浏览器原生相对 URL 在 HTML、CSS、JavaScript 静态/动态导入间继承资产权限。插件不再假定宿主会重写 JS/CSS，不自行传播或持久化令牌。

当前正式 Host 在 API 失败时仅把响应 `message` 作为字符串交给子页，HTTP status 和 `code` 不随 bridge 的 `Error(message)` 保留。因此插件对已确认的管理拒绝固定返回 HTTP 403、`code: admin_authorization_denied` 和精确相同的 `message` 标记。页面只精确识别该标记或受支持的结构化分类，不匹配模糊提示；其它未知失败仍为未确认错误，不冒称授权拒绝。后端校验与响应无缓存要求不变。

### 模块管理页面会话

唯一正式根为 `00-game-link`。模块的配置与凭据动作还要求独立的、仅内存保存的 `page_session`；它不能由静态资产令牌、页面名称、Referer或客户端角色声明替代。

`POST admin/module-page-session` 接收当前目录中的 `owner`、`page`、`runtime_id`、`module_epoch`，可选 `previous_session` 仅旋转本视图先前的opaque proof。后端先验证真实Dashboard JWT、Origin及当前请求身份，再核当前注册／启用／active模块与运行identity，并将页面声明字段和受信部署资源取交集，独立核普通配置及凭据字段的READ／UPDATE授权。请求携带 `relative_expiry: true` 时返回 `{page_session, expires_in}`，其中相对秒数从 Host 签发时刻计算，受 JWT 期限和 30 秒上限约束。省略此参数时返回旧版 `{page_session, expires_at}`，期限为 UTC epoch 秒。两个响应格式使用同一服务端期限。会话表只在内存保存最多 128 项及对应的 Bearer 摘要，并清理到期项。

六个 `module-config-current/save/clear`、`module-credential-status/replace/clear` 请求在原身份正文之外携带 `page_session`。Host逐次检查真实会话、scope、runtime／epoch、字段交集及generation，再签发当前动作的Core管理proof；后续异步边界及提交围栏继续检查。会话不能选择任意管理API、全局密钥、Core主题或其他owner字段。`module-page-session-close` 只关闭绑定到同一真实会话的本proof，正文仅 `{page_session}`。两个视图各有独立proof；刷新仅替换自己的previous proof，不使另一视图的并发读取失效。卸载、runtime更换、关闭或到期使旧proof失效。

前端把proof留在服务闭包中。挂载前取得会话，刷新为singleflight，写操作不因过期或UNKNOWN而自动重试；离开时关闭本proof。该模型针对受审可信模块代码，不能隔离同页恶意JavaScript。

AstrBot 4.29.1父页bridge用普通Dashboard JWT发送API请求，没有向插件后端传递可验证的来源DOM证明。这里证明的是经Host认证且有范围的页面授权，不声称证明实际请求来自某个DOM。旧shell／management资产token一律不能换成管理权限；发行包不再发现其index，不转移／复用这些token。

## 当前配置与恢复

全新安装从当前SQLite值和声明默认值启动。普通历史字段只有经受信、闭合的copy policy才能按目标字段名作临时effective projection；目标已有值即停止，source保留。显式plan／execute进行双revision CAS，不能任意读取Core配置；详情见[架构规范](code-architecture.md)及[凭据存储](credential-storage.md)。显式无效值保留，管理读取只返回安全状态；管理员修正后按全部目标revision重新验证恢复。恢复不重置数据库、生成秘密或改变订阅。

加密诊断只返回 `key_state`、`codec_state` 固定枚举。缺少部署密钥仅阻止需要秘密的操作，不阻止非秘密能力。

`POST admin/scheduler-diagnostics` 仅接受 `{module_id}`，按该模块已声明的普通配置资源验证 `READ_CONFIG`。它只读后台调度状态、固定失败类别，以及该模块公开采集器的订阅、任务、租约、检查点和投递状态计数；数据库读取受独立工作预算约束。不返回订阅 ID、目标、参数、正文或凭据，不执行采集、发送、重置或重试。Core Ready 与后台调度正常运行是两个独立状态；`unknown` 投递计数也不证明发送失败，不能据此补发。

## 测试边界

离线合同测试读取并核验官方独立源码，真实集成测试执行完整宿主安装、鉴权和页面服务。测试根目录、JWT/凭据及所有来源响应均为隔离 fixture；不代表用户生产实例、真实业务 API 或 Windows 原生文件系统实机通过。

## Player roles on private reads

The host may set `PlayerReadPolicy.role_query` to `PlayerRoleQuery("role_id", "server", ("eur", "asia"))` when the issuer attests one role. The names and accepted regions are host configuration. The signed ticket must contain a single decimal-string `role_id` and a `region` from that list. The SDK call takes the same source and path as above. Before sending the GET, Core verifies the stored ticket against the current issuer key, audience, client, purpose, login nonce, expiration and grant account. It then supplies the two query fields. A change of role requires a fresh issuer confirmation.

## Matching a private read to a credential presented by the current player

A cooperating resource server can opt in to credential-bound reads. Declare its source with `authorization_only: true` and zero redirects. In trusted host composition, set `PlayerReadPolicy.delivery` to a `PlayerDelivery` and supply the issuer's `delivery_endpoint`. The latter must use the fixed resource hostname and verified HTTPS on port 443. One policy covers one module, owner capability and source. It can allow an account GET with one account parameter and a role GET using the configured role and region parameters. The login issuer independently verifies the player's original credential, then includes its exact-byte SHA-256, the decimal account ID in `sub`, and the configured policy's `scope` in `read_contract` in the signed login ticket. A role read also needs its signed role and region.

GET argument names start with a lowercase ASCII letter and accept up to 31 more ASCII letters, digits or underscores. The exact spelling is bound to the authorization and sent to the resource server. Names differing only in case cannot coexist or shadow role and region fields.

The host can authorize several fixed role paths on the same source with `PlayerReadPolicy.additional_roles`. Each `PlayerRoleResource(path, query, body=None)` declares a GET with its own bounded fields, or a JSON POST when a standard PlayerRoleBody is present. All paths share the confirmed role, allowed regions, application profile and device policy. A path must be distinct from the account, exchange and other role paths. A policy accepts up to 31 additional resources. Paths, methods, field schemas and limits participate in the signed read contract. Adding or changing a resource therefore requires fresh authorization. A single-resource policy retains its existing scope.

For a resource that explicitly requires JSON on GET, the host can set
`PlayerRoleBody(get_flags=(("extended", True),))`. This is a separate signed
contract. The SDK call is still a bodyless GET with no query or headers.
The host builds JSON from the verified role and region plus one to eight
distinct boolean flags. No caller fields, lists or records are accepted.
Issuer confirmation binds the method, empty query and exact JSON. The static
lease carries these fields only after confirmation, with cache storage disabled.
The authenticated transport proof covers the body. The application comparison,
when used, appends `["fixed-role-get-v1", [[name, value], ...]]` after any
role projection and before any request identifier. A dedicated policy may
omit the proof on the resource wire but must still include the role in JSON.

A private role GET may declare a PlayerPrivateQuery layout. Each ordered
field is a fixed string, a verified role or bounded argument prefixed by @,
or the single @credential slot. The issuer checks the logical role query and
layout before issuing short-lived query_value material over its TLS channel.
Only a high-entropy value whose SHA-256 matches the opaque session reference
is accepted. The login grant and current read both bind the reference digest.
Core fills the slot inside its static credential lease with redirects disabled.
The transport proof covers the final query. Raw or URL-encoded credential
echoes are rejected in JSON and redacted in headers. Modules have no general
query injection right. A host that logs complete URLs must exclude these sources.

A session role exchange may carry one named profile. It requires a single
profile input and no ordinary exchange inputs. The consent alias must equal
the signed role. The caller cannot downgrade it to a scalar request.

A dedicated PlayerDelivery.role_exchange source has a write capability and
a single cookie or session selector. Its registered host and path identify
the upstream operation. It has no resource endpoint or account read rights.
The issuer must sign the account, role, region, credential digest and exactly
one allowed operation digest. The SDK input is the SHA-256 of compact ASCII
JSON ["role-exchange-v1", kind, account, role, region, credential hash,
operation digest]. Only the inner digest goes to the issuer after verification.
The receipt cannot replace the original credential or change consent.
A new exchange requires a new grant. Retrying a confirmed input reuses its
receipt without repeating the issuer operation.

An ordered role GET may declare a nonempty PlayerDelivery.role_prefix.
These names must exactly match the first fixed query fields, in order.
The host places them before the two verified role fields and appends the
remaining fixed fields. This requires a dedicated role GET with no body,
no account path and no additional resources. The projection in the signed
scope, issuer target and application comparison is
`["ordered-role-get-v1", [prefix names], forward_proof]`. The comparison
and exact cookie bundle digest remain mandatory even for a cookie-only
profile. Such a profile explicitly disables proof forwarding and omits
application headers, so its compared application list is empty. Issuer
confirmation of the precise target and proof is still required.

A module uses the private generation's public SDK:

```python
expected = ygl.PlayerReadExpectation(account_id, cookie_sha256, role_id, region)
response = await scope.http.fetch_player(ygl.HttpRequest(source_id, path), expected=expected)
```

For an account read omit both role arguments. The request has no headers, query or body. Core compares the supplied expectations against the signed ticket before deriving URL parameters. The credential digest is never a URL parameter. A grant for another player or digest cannot establish ownership of a newly submitted credential.

Core sends a bounded HTTPS POST to the configured material endpoint with its grant ticket as a Bearer token and a JSON object identifying the nonce, client, source, module, capability, purpose, policy contract, GET origin, path, ordered query, account and credential digest. The destination operator authenticates that ticket, authorizes the exact request, and returns an object with the identical `target`, an `expires_at` UTC epoch within 60 seconds, a `cookies` object and a `proof` value. The target object must match the POST body field for field. The endpoint must issue material redeemable only once for the specified request. The host restricts cookie and proof header names to its configured profile and constructs the request itself. It verifies the live grant, ticket, invocation and material lifetime before sending and before returning the response. Credentials live in memory for one request. Known credential values in the response are redacted. SourceHttp returns only the fixed source URL in `final_url`.

The loopback tests use a separate test CA and fabricated credentials. A live service needs participation from its identity and resource servers.

### Application headers on the approved resource GET

Trusted host composition may set `account_headers` or `role_headers` on
`PlayerDelivery`. Each applies to its own fixed path. For example, an
independent archive source can use these settings on its account endpoint:

```python
PlayerDelivery(
    "/profile",
    account_headers=PlayerApplicationHeaders(
        (("User-Agent", "Archive/3"), ("X-App-Version", "3.0")),
        issuer_device=True,
        device_format="app",
    ),
)
```

The supported constant names are `User-Agent`, `Origin`, `Referer`,
`X-Requested-With`, `X-App-Version`, `x-rpc-app_version`,
`x-rpc-client_type`, and `x-rpc-language`. Each has its own bounded syntax.
The account and role configurations enter the signed `read_contract`.
Changing either requires a new login confirmation. Omitting both preserves
the existing scope and material wire format.

For a configured path, the material request's `target.application` contains
the constant name/value map under `constants` and the boolean `issuer_device`.
When true, it also specifies `device_format`. The cooperating issuer verifies
the target against the ticket, returns the exact target and adds one `device`
object to the material. The issuer supplies its own account-bound lowercase
UUID in `id` and its validated fingerprint in `fp`. The `app` format sends
`X-App-Device-Id` and `X-App-Device-Fingerprint` (64 lowercase hex digits).
The `rpc` format sends `x-rpc-device_id` and `x-rpc-device_fp` (13 lowercase
hex digits). The format selects field names and validation only. The SDK
caller still supplies only its existing read expectations. Core includes the
device values in response redaction and rechecks the grant before the GET.
