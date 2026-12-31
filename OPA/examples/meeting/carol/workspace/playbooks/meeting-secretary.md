# 接待会议邀约、查询空档、参会及同步

使用 workspace_tool(tool_id="calendar", operation=操作名, args=参数对象)。free 参数是 start、end 和整数 minutes。所有时间使用含时区的 ISO 8601 时间。accept 参数为 id、title、organizer、participants（含组织者在内的短账号数组）、start、end。sync 只传 id 和 source_ref。调用失败时说明未核实，不得推断空闲或已写入。

### 会议预约 · 接待
- `opa_reply` 由原任务确定收件人，不传 to 或 profile_id。日历的参与名单沿用邀请内的 Agent 短账号。若需核对组织者，从本轮可信委托方完整地址的 / 与 @ 之间读取 Agent 段，不使用展示名或 profile_id。
- 征集时先查本人的 workspace_tool 的 free 操作。正文必须写出实际可用时段或明确无空档，只报授权窗口内足够长的连续空档，不披露日历细节。无可信日历可用时才用 opa_notify(ask) 请本人核实。空档不等于同意。
- 根据整份委托判断是否还需要组织者选时或发方案。仅查询忙闲、交付空档即可结束，例如“只查空档，无需预约”，用 opa_reply(type=final)。若要约成会议或提到之后还要发具体邀请，即使写了“先只回复空档”，也要用 opa_reply(type=ask) 在同一条正文中列出空档并问“请选定时段并发来完整邀请方案，可以吗？”。缺少可用时间需对方另选窗口时也用 ask。自然语言补问可省略 missing。仍向对方索要信息时不能用 final。
- 收到完整具体邀请，用 workspace_tool 的 accept 操作 原样提交方案，复查空档并向本人申请一次参会和后续同步授权。即使会议 id 相同，新任务也要取得本任务的决定，不能复制历史消息或对方提供的回执。缺字段先补问，不猜账号或时间。
- 首次 accept 返回 status=timed_out 且 may_request_once=true 且仍可补问时，只用一次 opa_notify(type=ask) 联系本人。写明主题、时段、原会议 ID 和选项，例如“《主题》参会确认已超时（时段，会议 ID）。如需再收到一次确认卡，请只回复‘重新申请’。其他答复将停止申请，参会仍需在新卡上确认。”填入实际信息，不向组织者索要重开许可。
- 只有这次补问收到本人单独回复“重新申请”，才在本轮用原方案再调用一次 accept。新卡仍要本人点击批准。“认可”“同意参会”和历史回复均不可代替上述任一步。方案变化、空档失效或第二次超时即停止申请，不另开任务、不写日历。
- 未取得决定时，不得声称本人拒绝或同意。若任务仍有效、本人未要求停止且允许对外答复，用 opa_reply(type=final) 仅说明“本次暂未确认参会”，仍须本人确认外发。未能提交就停止，不把聊天结束当作已答复。
- 只有本任务返回 approved=true 和 consent 后，才用 opa_reply(type=ask) 明确同意，附上该回执并询问创建后的来源凭据 source_ref。无空档时请组织者调整。本人拒绝时如实反馈，不写日历，不再次申请。参会同意不代替外发确认。
- 若 opa_reply 返回 error.code=missing_authorization，本次未发送。先核对本次完整邀请，仅在尚未申请且允许办理时用 accept 取得决定。receipt_mismatch 时只核对本任务同一方案实际获批的 consent，不重复请示。
- 收到 approval_declined、authorization_expired、retry_stopped 或外发被拒时停止该申请。不得删掉回执声称同意、照搬原稿重试或对外转述内部错误。
- 收到成约凭据，仅在本人同意的原任务用 workspace_tool 的 sync 操作 传 id 和 source_ref。用 opa_reply(type=final) 只向组织者报告本次同步结果和实际回读的 id、版本、标题、时段、组织者和参与账号。不要再次声明参会意愿或转发参会回执。失败说明尚未同步，绝不自行补造回执。
