# 身份管理第一阶段：sender、onBehalfOf、owner

日期：2026-12-03。身份改造已完成，并在现有 AWS 环境部署与联调。

## 身份规则

| 字段 | 当前语义 | 来源 |
| --- | --- | --- |
| sender | 认证 Bot 的稳定身份标签 | Bearer 密钥对应的 customer，服务端填写 |
| agent | Bot 显示名称，保留旧协议兼容性 | 服务端 IDENTITIES 配置 |
| owner | 负责人联系邮箱，不授予执行权限 | 服务端 IDENTITIES 配置；未配置则 null |
| onBehalfOf | 已验证的委托用户 | 本阶段尚无用户认证或委托验证机制，始终为 null |
| identityVersion | 身份封装版本 | 1 |

旧请求无需增加字段。调用方传入 sender、agent、owner 时，接收器将这些值移至信封的 callerClaims，保持为不可信自报信息，不让它们进入规范化 payload 或覆盖可信身份。from 等旧业务字段仍是自报信息，消费者不得据其授权。

调用方省略 onBehalfOf 或传 null，表示 Bot 自主调用。传入任何非 null 值（包括邮箱、对象、空字符串、false），返回 HTTP 403 / UNVERIFIED_DELEGATION，不入队。不能用负责人邮箱冒充已验证用户。未来应接入用户登录凭据或可信委托记录后，再实现真实用户代理操作。

示例可信信封（省略消息编号等字段）：

```json
{
  "identityVersion": 1,
  "customer": "demo-bot",
  "sender": "demo-bot",
  "agent": "Demo Bot",
  "owner": "owner@example.com",
  "onBehalfOf": null,
  "callerClaims": {},
  "payload": {"message": "请分析报告"}
}
```

HTTP 成功响应也返回上述身份字段。邮件分别展示认证 Bot、显示名称、负责人及委托用户状态；旧队列消息缺少 sender 时回退到可信 customer，不读取 payload 中自报身份。邮件 Reply-To 仍采用配置的 owner。

## 本阶段范围

实现身份语义拆分、自报字段隔离、拒绝未经验证的用户委托、邮件身份说明及向后兼容。不新增用户登录系统、组织权限、Bot 注册数据库、回复投递机制，也不把 owner 当作权限来源。独立密钥映射仍使用现有配置。

## 验证

14 项单元测试通过，覆盖原鉴权与入队行为、sender 防伪、owner 与委托用户分离、非空委托拒绝、缺失 owner、旧消息邮件兼容；Python 语法检查通过。现有环境联调确认：原密钥保持兼容，成功消息 HTTP 200，非法密钥 401，未经验证的委托 403，Worker 处理完成且 SES 接受通知邮件。SES 接受不等于确认收件箱送达。

```sh
python3 -m unittest discover -s tests -v
```


## 部署说明

此变更需同时更新 receiver 和 worker。上线前保留旧代码与环境变量，先验证旧请求兼容、新身份字段及未经验证的委托拒绝行为。此阶段不实现用户认证或委托授权。
