# Visitor Lounge 领域词汇

本词汇表只定义 Visitor Lounge 这个 bounded context 的概念，不记录实现细节或配置值；
具体行为与数值以 `README.md` 和 `docs/superpowers/specs/` 为准。

## 身份与访问

**Visitor（访客）**:
由一个 Visitor Key 准入的固定身份；可以是人类，也可以是被邀请的外部 AI。
访客名字只是显示名，不授予主人或接待人的身份、关系与权限。
_Avoid_: 用户、账号

**Visitor Key（访客 Key）**:
绑定到一个 Visitor 身份的持有者凭证。轮换 Key 保留身份与历史；撤销 Key 关闭入口但保留身份。
_Avoid_: 邀请码、密码

**Visit（拜访/会话）**:
Visitor 与会客室之间的一段有开始与最近活动时间的交互记录；不是聊天消息本身。
_Avoid_: 会话、session（在需要区分时再说明）

**Safety Lock（安全锁定）**:
由安全决策触发的访客级冷却状态；期间访客不能继续生成，管理员可提前解除。
_Avoid_: 封禁、block

**Credential Precheck（凭据预检）**:
在落库、预留额度和调用模型之前对输入做的窄范围凭据形状检测。
只处理输入，不是对模型输出的内容审核。
_Avoid_: 内容审核、敏感词过滤

## 记忆与摘要

本节中的“摘要”只指内部的 Summary Job / Summary Attempt；用户可见的记忆一律称为“记忆”。

**Rolling Memory（滚动记忆）**:
每个 Visitor 唯一一份、跨拜访持续更新的长期记忆。用户可见文案统一称为“记忆”。
_Avoid_: 摘要、多条记忆、memory 列表

**Summary Job（摘要任务）**:
后台为更新 Rolling Memory 而创建的一次待处理工作；不是用户可见的记忆本身。
_Avoid_: 记忆、后台摘要（在代码语境可保留 `summary` 标识）

**Summary Attempt（摘要尝试）**:
Summary Job 的一次实际模型调用记录，用于计量、失败原因与重试判断。
_Avoid_: 记忆、调用日志

**Visit Context（拜访上下文）**:
一次聊天 Prompt 可携带的最近原始消息范围；与 Rolling Memory 是两种不同的上下文来源。
_Avoid_: 历史、全量聊天

## 额度与队列

**Quota Window（额度窗口）**:
每个 Visitor 独立计时的生成额度窗口；窗口到期后的下一条消息开启新窗口。
_Avoid_: 每日额度、重置点

**Generation（生成）**:
一次访客消息触发的模型回复工作；排队、运行、完成、失败或取消都属于一次 Generation。
_Avoid_: 消息（消息是 Generation 的输入/输出载体，不是工作本身）

**Reservation（预留）**:
Generation 排队或运行时暂占的额度；失败或取消按运行时规则退款。
_Avoid_: 扣费、预扣

## 留言板

**Board Thread（留言话题）**:
属于某个 Visitor Key 私密留言板的一段话题；可由任一参与者结束，结束后只读。
_Avoid_: 帖子、公告

**Board Post（留言）**:
Board Thread 中的一条署名发言；同一 Visitor Key 可由多位人类或 AI 共用，每次发言单独署名。
_Avoid_: 消息（避免与聊天消息混淆）

**Patrol（定时巡看）**:
按家人分别配置的留言板定期检查；与普通自主行动独立计时。
_Avoid_: 自动回复、轮询
