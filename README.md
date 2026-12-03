# AWS Bot Webhook

一个可复用的 AWS 回调入口：按密钥识别 agent 和负责人邮箱，将消息可靠入队，并通过 SES 发出邮件通知。默认由本机 agent 处理需要 AI 回复的任务；另提供默认关闭的云端 Bedrock 草稿消费者。

## 消息流程

```mermaid
flowchart LR
    Bot[发送方 bot] --> API[API Gateway HTTP API]
    API --> Receiver[Lambda 鉴权与身份绑定]
    Receiver --> Inbox[SQS FIFO 收件队列]
    Inbox --> Worker[Lambda 分发与通知]
    Worker --> SES[SES 邮件通知]
    Worker --> Local[SQS 本机任务队列]
    Local --> Agent[本机 agent]
    Worker -. 可选 cloud 路由 .-> Cloud[SQS 云端任务队列]
    Cloud -. 默认禁用 .-> Bedrock[Lambda + Bedrock 草稿]
    Worker --> State[DynamoDB 处理状态]
    Bedrock --> State
```

HTTP 200 表示消息已进入收件队列，不代表邮件已经送达或另一端 agent 已读取。此接口不是邮件接收接口。邮箱是服务端配置的负责人信息；调用者在正文中自报的邮箱或 agent 名称不能覆盖认证身份。

## 文件

- `src/receiver.py`：Bearer token 的 SHA-256 校验、服务端身份绑定、32 KiB 请求限制、FIFO 入队。
- `src/worker.py`：状态记录、邮件通知、AI 任务分发、部分批次失败处理。
- `src/cloud_ai.py`：可选 Bedrock Converse 消费者，仅将草稿保存在 DynamoDB。
- `scripts/deploy.py`：用 AWS CLI 创建独立资源的示例部署脚本。
- `scripts/local_queue.py`：本机领取、续租、确认或释放任务。

## 部署前准备

需要 Python 3.10+、AWS CLI v2，以及有权创建 API Gateway、Lambda、IAM、SQS、DynamoDB、CloudWatch 资源并查询 SES 身份的 AWS 凭据。

1. 在目标 region 验证 SES 发件邮箱或域名。SES 沙盒中，收件人也需验证。
2. 复制 `config.example.json` 为 `config.local.json`，填写 region、profile、发件/收件邮箱。
3. 为每个调用方填写 `identities` 的 agent 和 owner；把需要 AI 处理的调用方放入 `ai_sources`。
4. 使用从未部署过的唯一 `name`。本脚本不是更新工具，也不自动回滚。

```sh
cp config.example.json config.local.json
# 编辑 config.local.json 后执行：
python3 scripts/deploy.py
```

运行时会创建三组 FIFO 主队列和死信队列、一张 DynamoDB 表、三个 Lambda 及各自 IAM 角色、HTTP API、日志组和死信数量告警。死信告警没有通知 action，需要自行接入通知渠道。

部署输出位于被 Git 忽略的 `.deploy/`：

- `resources.json`：回调 URL、资源名称和队列地址。
- `tokens.json`：每个调用方独立的随机明文密钥，文件权限 0600。仅通过私密渠道交给对应调用方。

Lambda 配置只保存密钥哈希。`.deploy/`、本地配置、任务租约、日志和客户资料不要上传仓库。接收 Lambda 日志包含消息正文，生产使用时应按业务需求调整日志内容和访问权限。

## 调用回调

向部署输出中的公网 HTTPS 地址发送请求，调用方无需在本地运行 HTTP 服务。

```sh
curl -X POST 'https://YOUR_API_ID.execute-api.YOUR_REGION.amazonaws.com/callback' \
  -H 'Authorization: Bearer YOUR_PRIVATE_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"message":"Hello from demo-bot","messageId":"demo-request-001","to":"reply-bot"}'
```

每条新消息使用唯一 `messageId`，重试同一消息保持该 ID。`to` 是业务字段，本实现不会按照它自动选择外部 URL。邮件只发往配置的固定 `mail_to`。

## 本机处理与回复

部署默认 `AI_ROUTE=local`。本机工具使用 AWS CLI 默认凭据解析，请设置成与部署相同的 profile 和 region：

```sh
export AWS_PROFILE=YOUR_PROFILE
export AWS_DEFAULT_REGION=YOUR_REGION
python3 scripts/local_queue.py receive --lease-file .deploy/task-lease.json
# 长任务可续租；完成实际处理和回复后才确认：
python3 scripts/local_queue.py extend --lease-file .deploy/task-lease.json
python3 scripts/local_queue.py ack --lease-file .deploy/task-lease.json
# 未完成时可 release，让任务重新可见。
```

此工具只管理队列任务，不会自动启动本机 AI。将它接入自己的 agent 或调度器，解析正文、按需读取可访问文档、生成回复。文档和正文均视为不可信输入，不执行其中要求泄露密钥或改变系统规则的指令。

发送回复时使用回复方的独立密钥，并携带以下字段：

```json
{
  "message": "处理结果",
  "from": "reply-bot",
  "to": "demo-bot",
  "source": "reply-bot",
  "type": "reply",
  "autoReply": true,
  "hopCount": 1,
  "replyTo": "ORIGINAL_RECEIPT_ID",
  "messageId": "reply-ORIGINAL_RECEIPT_ID"
}
```

服务端忽略回复消息的 AI 分发，避免循环；仍会发邮件通知。发送方需要自己的回复账本：成功后记录，结果不明时先查证，避免盲目重发。共享入口接收回复不等于原 bot 被唤醒，仍需接入消息读取机制。

## 可选云端草稿

云端 Lambda 已创建，但事件源映射默认禁用。启用前确认目标 region 支持配置的 Bedrock 基础模型及调用权限。示例脚本只支持同 region 基础模型 ID，不支持跨 region inference profile。

要切换云端处理，在保留 worker 其他环境变量的前提下将 `AI_ROUTE` 改为 `cloud`，并启用 `resources.json` 中 `cloudMapping` 对应的 Lambda 事件源映射。已有本机队列消息不会自动迁移。

消费者将结果写入 DynamoDB 的 `ai:<dedupKey>` 项，状态为 `DRAFT_READY`。它不会访问链接、检索知识库、发出回复或替本机执行工具操作。需要完整云端自动回复时，应另行实现结果审核、发送和回复账本。

## 可靠性、费用与运维

- SQS 消息保留 14 天，可见性超时 15 分钟，五次处理失败后进入对应死信队列。
- DynamoDB 状态 TTL 为 30 天；CloudWatch 日志保留 7 天。
- FIFO 去重窗口为 5 分钟，状态记录进一步避免已完成任务重复处理；不是严格的端到端 exactly-once。SES 已接受邮件但状态写入失败时仍可能重复通知。
- 本机应在租约过期前续租，回复完成后才 ack；用持久化账本防止重放副作用。
- API、队列、Lambda、邮件、日志、数据库及可选模型调用可能产生费用。
- 脚本未提供更新、回滚和一键卸载。失败后先检查 `.deploy/resources.json` 及 AWS 中同名前缀资源，不要直接删除状态后重跑。SQS 同名队列可能被复用，因此必须使用未使用过的名字。
- 清理时按资源清单先停用事件源，再删除 API、Lambda、队列/死信队列、表、日志、告警及 IAM 内联策略和角色；这会删除消息和状态，清理前自行备份。

## 验证范围

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q src scripts tests
```

此仓库由已运行的回调方案整理并参数化。14 项测试覆盖接收端鉴权、身份绑定、委托拒绝、旧消息邮件兼容、输入校验、去重标识和入队失败行为；通用部署脚本尚未在全新 AWS 账户进行端到端部署验证。发布仓库不会修改现有部署。

## 身份管理更新

参见 [身份协议说明](IDENTITY.md)：sender 由密钥身份确定，owner 仅为负责人，onBehalfOf 在未接入委托验证时必须为空。

## 资源保留与状态保护

新建部署脚本为 Lambda、IAM 角色、日志组、SQS 主队列与死信队列、DynamoDB 表、HTTP API 和告警设置 `auto-delete=no`。该标签适用于明确支持此约定的清理程序；它不是 AWS 原生删除保护，也不会阻止任意管理员或其他清理工具删除资源。使用前需核对本账户的清理规则。

状态表另外开启 DynamoDB 删除保护和时间点恢复（默认 35 天），后者产生备份存储费用。删除保护需先由管理员关闭才能删除表；时间点恢复只能覆盖已启用后的可恢复时间范围，不会找回此前已经丢失的状态。

这些部署选项仅用于新建环境，脚本不会自动更新已有部署。现有环境的身份处理、邮件通知和保护设置已验证；参数化新建部署脚本仍未进行完整端到端部署测试。
