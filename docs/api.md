# API 文档

基础地址：`http://127.0.0.1:8000`。除登录、注册和 `/api/blog/` 公共接口外，请求头需包含：

```http
Authorization: Bearer <access_token>
X-Request-ID: <uuid>
```

## 统一响应

```json
{
  "code": 200,
  "message": "success",
  "data": {}
}
```

验证错误使用对应 HTTP 4xx 状态；未处理异常为 500。写请求在五分钟内重复使用同一 `X-Request-ID` 时返回 409。

## 认证

### 登录

登录前先获取一次性的滑动图形验证码，拖动拼图对齐缺口后把 `captcha_id` 与滑块在图片坐标系中的 `captcha_x` 一并提交（验证码一次有效，默认 120 秒过期）：

```http
GET /api/auth/captcha/
```

响应 `data` 含 `captcha_id`、`bg_image`、`piece_image`（PNG data URI）、`piece_y`、`piece_size`、`image_width`、`image_height`。目标坐标只保存在服务端缓存，不会下发。

```http
POST /api/auth/login/
Content-Type: application/json

{"username":"admin","password":"your-password","captcha_id":"...","captcha_x":128}
```

- 验证码缺失、错误或重复使用返回 HTTP `428`（`data.captcha_invalid = true`），不计入密码失败次数。
- 同一 IP + 账号连续失败 5 次、或同一 IP 跨账号失败 15 次后锁定 15 分钟，返回 HTTP `429` 与 `Retry-After`，即使密码正确也会被拒绝直到锁定结束（阈值可通过环境变量调整）。
- 账号开启两步验证时，密码校验通过后不会立即签发令牌，而是返回 `data: {require_2fa: true, two_factor_token, expires_in}`（默认 300 秒、与来源 IP 绑定、单次有效）。

成功响应的 `data` 只包含短期 `access`。长期 `refresh` 由服务端写入 `HttpOnly`、`Secure`、`SameSite=Lax` Cookie，前端脚本和 localStorage 都无法读取。

### 两步验证（TOTP）

用户可在个人中心绑定基于 TOTP 的身份验证器（Google Authenticator、1Password 等）。登录第二步：

```http
POST /api/auth/2fa/verify/
Content-Type: application/json

{"token":"<two_factor_token>","code":"123456"}
```

`code` 可以是 6 位 TOTP 码或一枚恢复码（恢复码启用时一次性返回，仅以哈希保存，每个只能用一次）。验证成功返回与登录相同的 `{access}` 并写入 refresh Cookie；同一挑战令牌和同一 TOTP 时间步都不可重放。连续输错默认 5 次后挑战作废。

### 其他认证接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/auth/captcha/` | 获取登录滑动验证码 |
| POST | `/api/auth/register/` | 注册 |
| POST | `/api/token/refresh/` | 自动读取并轮换 HttpOnly Cookie |
| POST | `/api/auth/logout/` | 拉黑当前 access 与 refresh token 并清理 Cookie |
| GET | `/api/auth/info/` | 当前用户 |
| PUT | `/api/auth/password/` | `old_password`、`new_password` |
| PUT | `/api/auth/profile/` | 部分更新资料 |
| GET | `/api/auth/2fa/status/` | 当前两步验证状态（需登录） |
| POST | `/api/auth/2fa/setup/` | 生成 TOTP 密钥与 `otpauth://` 配置链接（需登录） |
| POST | `/api/auth/2fa/enable/` | 提交 6 位验证码完成绑定并返回恢复码（需登录） |
| POST | `/api/auth/2fa/disable/` | 提交当前密码关闭两步验证（需登录） |
| POST | `/api/auth/2fa/verify/` | 完成登录第二步验证 |

## 内容管理（需登录）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/POST | `/api/dynamics/` | 列表、创建 |
| GET/PUT/PATCH/DELETE | `/api/dynamics/{id}/` | 详情、更新、删除 |
| GET/POST | `/api/categories/` | 分类列表、创建 |
| PUT/PATCH/DELETE | `/api/categories/{id}/` | 分类更新、删除 |
| GET/POST | `/api/tags/` | 标签列表、创建 |
| PUT/PATCH/DELETE | `/api/tags/{id}/` | 标签更新、删除 |
| GET/POST | `/api/comments/` | 评论列表、创建 |
| PUT | `/api/comments/{id}/approve/` | 审核通过 |
| PUT | `/api/comments/{id}/reject/` | 审核拒绝 |
| GET | `/api/stats/` | 总量、近七天趋势、分类/标签统计 |

内容列表查询支持 `page`、`pageSize`、`title`、`content`、`type`、`status`、`categoryId`、`tagIds` 和 `sort`。

创建/更新内容示例：

```json
{
  "title": "Vue 请求层重构",
  "content": "正文内容",
  "type": "text",
  "status": "published",
  "mediaUrls": [],
  "categoryId": 1,
  "tags": [1, 2]
}
```

## 公开博客

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/blog/dynamics/` | 已发布内容分页 |
| GET | `/api/blog/dynamics/{id}/` | 已发布内容详情，不修改阅读量 |
| GET | `/api/blog/dynamics/hot/?limit=6` | 热门内容，`limit` 为 1–100 |
| GET | `/api/blog/dynamics/recent/?limit=6` | 最近内容 |
| PUT | `/api/blog/dynamics/{id}/view/` | 增加阅读量 |
| POST | `/api/blog/dynamics/{id}/like/` | 按访问 IP 点赞 |
| GET/POST | `/api/blog/comments/` | `dynamic_id` 查询已通过评论或提交评论 |
| GET | `/api/blog/categories/` | 分类及已发布内容数 |
| GET | `/api/blog/categories/{id}/dynamics/` | 分类内容 |
| GET | `/api/blog/tags/` | 标签列表 |
| GET | `/api/blog/tags/{id}/dynamics/` | 标签内容 |
| GET | `/api/blog/search/?keyword=vue` | 搜索 |

公开评论列表不会暴露待审核或已拒绝内容；评论提交响应仍会返回本次提交结果。阅读量仅由明确的 `PUT /view/` 请求增加，重复读取详情不会产生副作用。管理端分类、标签和评论接口均要求登录。

### 公开接口限流与防爬

- 评论提交：同一 IP 默认 `5/minute` 且 `30/hour`；评论列表：默认 `60/minute`。
- 评论表单带隐藏蜜罐字段 `hp`，正常用户不会填写；一旦非空，后端直接拒绝且不写入数据库。
- 公开 `/api/blog/` 读取接口额外做跨接口的 IP 总量限制（默认 `90/minute`），超限返回 `429` 与 `Retry-After`；常见脚本/无头浏览器 UA（`curl`、`python-requests`、`scrapy` 等）直接返回 `403`，搜索引擎爬虫 UA 放行。
- 这些阈值可通过环境变量 `LOGIN_*`、`TWO_FACTOR_*`、`PUBLIC_ANTI_SCRAPE_*` 调整，默认值见后端仓库 `.env.example`。

## SEO

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/sitemap.xml` | 站点地图：静态页 + 已发布文章 + 标签 + 分类（15 分钟缓存） |
| GET | `/feed.xml` | RSS 2.0，最近 20 篇已发布文章 |
| GET | `/robots.txt` | 爬虫规则，指向 sitemap |

域名由环境变量 `PUBLIC_SITE_URL` 配置（默认线上域名）。nginx 需对这三条路径精确转发到 Django（见前端仓库 `ops/nginx/myblog-admin.conf`）。

内容分页响应（2026-10 起全部接口统一为此形状，含分类、标签、评论、
文件与访问日志；分类/标签动态流为 `data: {category|tag, total, items}`）：

```json
{
  "code": 200,
  "message": "success",
  "data": {"total": 1, "items": []}
}
```

例外：`/api/blog/dynamics/timeline/|hot/|recent/` 与 `/api/access-log-rules/`
返回裸数组；`/api/access-logs/profiles/` 为 `{list, summary, total, …}`。

字段命名统一 snake_case（`created_at`、`dynamic_count`、`media_urls`…）。
写接口仍接受既有的 camelCase 请求字段（`mediaUrls`、`categoryId`、`fileIds`、`tags`）。
分页参数统一为 `page` / `pageSize`（上限 100）。

## 文件

文件接口以 `/api/upload/` 为前缀且需要登录：

- `POST /api/upload/upload/`：通用文件上传
- `POST /api/upload/avatar/`：头像上传
- `/api/upload/files/`：文件管理
- `/api/upload/categories/`：文件分类
- `/api/upload/tags/`：文件标签
