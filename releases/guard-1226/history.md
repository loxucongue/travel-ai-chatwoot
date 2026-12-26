# 32 项历史回归核对

同一批 18 个文件、288 条用例，旧版有 256 项通过和 32 项失败，独立修复副本已通过 288 项。没有跳过、标记预期失败或删除用例。11 项暴露业务风险，21 项涉及测试模拟、断言或旧协议。数量按测试用例统计，不代表线上受影响客户数。

| 原失败编号 | 项数 | 原因与验收 |
|---|---:|---|
| 1–6 | 6 | 顾问交回后，跟进草稿可能又比价、重问。同文直接等待，其余可发文本才复核一次，最多 12 秒、700 输出 token。超时、编号错误、缺字段均不发整条。客户新消息、15 分钟互动不调用该复核。 |
| 7 | 1 | 同一素材已使用时，当前协议拒绝整次选择。校验明确异常和历史不变，防止重复发图。 |
| 8–9 | 2 | 有限间隔当天等待可能耗尽机会，次日还可能先发图文。符合条件时保留次数至次日开窗，保持原客户截止时间。核验次日首次邀联依据，报价后专属邀联和 15 分钟互动各自处理。 |
| 10–11 | 2 | 顾问补充后旧草稿应失效，同时保留 AI 的答疑权限。满足有效回复条件才清首响计时，验证待认领任务保留、既有超时提醒取消、新客户问题仍能进入接待。 |
| 12–14 | 3 | 日志新增上下文预算、模型消息新增原话提醒，人数更改要原文证据。分别检查预算和有效调用顺序、完整历史及提醒位置、真实消息编号和引文。 |
| 15 | 1 | 仅询问另一线路时，有正文的错误选线也可能改写当前产品。生成和落库均检查当前有效的选线证据，保留明确改选、推荐和跨线询价。 |
| 16–18 | 3 | 修复提示应紧接错误草稿。过期判断不复用，语义连续三次无效后记录降级并由主流程继续。核验原始任务、拒绝原因、调用上限和降级状态。 |
| 19–21 | 3 | 旧断言要求单次失败就转人工。按到期时间推进，前两次保留待答问题且不生成草稿，第三次失败后升级。复发保留事件并防止重复提醒。 |
| 22 | 1 | 旧模拟每天给相同话术。七条不同内容逐日送达并到期停止，同文负例单独验证只送达一次。 |
| 23 | 1 | 旧首句与配置稿不同。核对整段配置原文和无随车医生、协助联系正规医院的服务说明。 |
| 24–32 | 9 | 60、90、120 秒等待分别遇到人数范围、先介绍、集合地点三类输入。旧模拟只给资料，未发起介绍。补齐动作并核验开始和结束两个事件、原话及人数范围保留。 |

## 顾问接待与提醒的边界

仅处理同一会话里允许 AI 协助的待认领联系方式或联系图片任务。顾问公开答复有内容、时间晚于任务且状态符合历史接收协议时，清首响计时并用任务版本防止覆盖并发认领。正式认领、添加联系方式、完成任务仍各走原流程。没有把顾问补充当成已加好友，也没有自动恢复已停用的接待。

私有消息、空消息、发送失败、投递结果不明、机器人、旧时间戳均不清首响计时。旧渠道缺少状态字段时仍按现有公开消息创建事件处理。顾问身份依赖渠道发送者和回声归因，公开补充只能证明会话内有响应，不能证明站外联络成功。仍需关注待认领任务的实际处理进度。

## 额外对照和证据

- 补充 15 条负例见 [test_history_guard.py](history_tests/test_history_guard.py)。另跑的 7 条顾问补充用例已包含在 288 项中，不重复计算。
- 共用测试请求解析器的另外 7 项，旧版和修正前副本均有相同 3 项失败。补回原始航班资料并核对哈希，分别核验无选线和仅问路线图、证件未知和已确认的当月出行条件，7 项通过。
- 合并候选对照见 [check_baseline.py](check_baseline.py)。清单哈希前缀 `2f361ae7d8b3` 对应 104 个应用文件未变、11 个按清单更新。10 条线路的 160 组任务、60 组指定日期和 360 组按月核价均与原版一致，400 组首轮请求连同工具逐字段相同。另核验阿里 11 组、冬季 3 组和 20 条知识及线路隔离检查。该对照使用同一份固定产品数据，不代表实际客户一定获得同样的模型输出。合并版复跑额外 15 条和相邻 7 条共 22 项通过。见本地 `catalog-final.log` 和 `adjacent-combined.log`。
- 历史中仅有一项调整用例名。原 `test_schema_repair_is_bounded_and_classified_as_nonretryable` 对应 `test_schema_repair_is_bounded_then_drops_unverified_inference`，继续核验连续无效输出不会进入额外重试。
- 本地证据位于 `tmp/advisor-1226/hist-quote.log` 和 `tmp/guard-1226/hist/` 下的 `final.log`、`negative.log`、`adjacent-prior.log`、`adjacent-done.log`。唯一警告来自 Starlette 测试客户端的依赖弃用提示。所有测试禁用外联，真实会话回放、合并后验收和上线情况另行记录。

## 逐条复测索引

从原始失败日志提取 32 个用例编号，在最终候选上按编号另跑一次。第 18 项使用上文列出的新测试名。逐条核对输出后得到 32 项通过，未重复计入总数。见本机 `tmp/guard-1226/reverify-32.log`。

| 编号 | 复测用例 | 类别 | 结果 |
|---:|---|---|---|
| 1 | `tests/test_advisor_followup_boundaries_20261029.py::test_replay_493_followup_roles_and_reprice_suppression` | 业务行为 | 通过 |
| 2 | `tests/test_advisor_followup_boundaries_20261029.py::test_followup_review_failure_waits_without_replaying_or_escalating[timeout]` | 业务行为 | 通过 |
| 3 | `tests/test_advisor_followup_boundaries_20261029.py::test_followup_review_failure_waits_without_replaying_or_escalating[invalid_ids]` | 业务行为 | 通过 |
| 4 | `tests/test_advisor_followup_boundaries_20261029.py::test_followup_review_failure_waits_without_replaying_or_escalating[malformed]` | 业务行为 | 通过 |
| 5 | `tests/test_advisor_followup_boundaries_20261029.py::test_novel_followup_allowed_then_repeated_question_is_suppressed` | 业务行为 | 通过 |
| 6 | `tests/test_advisor_followup_boundaries_20261029.py::test_timer_review_wait_has_no_outbound_and_customer_returns_to_advisor` | 业务行为 | 通过 |
| 7 | `tests/test_entry_followup_incidents_20261106.py::test_comparison_allows_only_shared_materials_and_keeps_route` | 模拟或协议 | 通过 |
| 8 | `tests/test_lead_priority.py::test_finite_same_day_slots_move_to_next_day_without_exhaustion` | 业务行为 | 通过 |
| 9 | `tests/test_lead_priority.py::test_model_protocol_repairs_priority_without_sending_first_wash` | 业务行为 | 通过 |
| 10 | `tests/test_manual_lead_assist.py::test_lead_assistance_stops_on_operator_or_global_control[human_reply]` | 业务行为 | 通过 |
| 11 | `tests/test_manual_lead_assist.py::test_overdue_reminder_does_not_take_back_ai_and_advisor_reply_cancels_reminder` | 业务行为 | 通过 |
| 12 | `tests/test_reception_v3_skills.py::test_protocol_repair_follows_recurring_context_and_preserves_reply` | 模拟或协议 | 通过 |
| 13 | `tests/test_reception_v3_skills.py::test_dialogue_and_customer_preferences_remain_in_current_context` | 模拟或协议 | 通过 |
| 14 | `tests/test_reception_v3_skills.py::test_switch_loads_new_route_without_losing_conversation` | 模拟或协议 | 通过 |
| 15 | `tests/test_route_understanding_20261031.py::test_inquiry_then_explicit_selection_are_separate_turns` | 业务行为 | 通过 |
| 16 | `tests/test_route_understanding_20261031.py::test_choice_repair_contains_rejected_candidate_and_authority_after_product_tools` | 模拟或协议 | 通过 |
| 17 | `tests/test_route_understanding_20261031.py::test_execution_reuses_verified_inference_and_rejects_stale_input` | 模拟或协议 | 通过 |
| 18 | `tests/test_route_understanding_20261031.py::test_schema_repair_is_bounded_then_drops_unverified_inference` | 模拟或协议 | 通过 |
| 19 | `tests/test_route_understanding_20261031.py::test_contract_failure_ends_once_while_transport_keeps_retry` | 模拟或协议 | 通过 |
| 20 | `tests/test_route_understanding_20261031.py::test_optional_failed_outreach_waits_but_does_not_hide_customer_question[introduction_completed-True]` | 模拟或协议 | 通过 |
| 21 | `tests/test_route_understanding_20261031.py::test_operator_retry_keeps_incident_and_does_not_notify_again` | 模拟或协议 | 通过 |
| 22 | `tests/test_seven_day_followup_20261020.py::test_seven_daily_touches_then_stop_without_customer_reply` | 模拟或协议 | 通过 |
| 23 | `tests/test_v3_business_corrections.py::test_service_facts_and_original_script_reach_generation_and_delivery` | 模拟或协议 | 通过 |
| 24 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[60-4～6位-profile0]` | 模拟或协议 | 通过 |
| 25 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[60-先介紹吧-profile1]` | 模拟或协议 | 通过 |
| 26 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[60-在哪裡集合？-profile2]` | 模拟或协议 | 通过 |
| 27 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[90-4～6位-profile0]` | 模拟或协议 | 通过 |
| 28 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[90-先介紹吧-profile1]` | 模拟或协议 | 通过 |
| 29 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[90-在哪裡集合？-profile2]` | 模拟或协议 | 通过 |
| 30 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[120-4～6位-profile0]` | 模拟或协议 | 通过 |
| 31 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[120-先介紹吧-profile1]` | 模拟或协议 | 通过 |
| 32 | `tests/test_v3_intake_followup.py::test_any_ordinary_answer_starts_intro_and_keeps_question[120-在哪裡集合？-profile2]` | 模拟或协议 | 通过 |
