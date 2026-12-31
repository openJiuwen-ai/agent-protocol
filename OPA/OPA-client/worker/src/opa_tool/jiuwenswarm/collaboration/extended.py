"""Public Work plugin entry points for both roles."""
from opa_tool.jiuwenswarm.collaboration.plugin import OPARail, OPATool


class CollaborationRail(OPARail):
    """Role-scoped collaboration controls."""


class ResourceRead(OPATool):
    opa_name = "workspace_read"
    description_text = "按 resource_id 读取本人已授权的流程或资料。catalog 返回授权摘要。禁止传路径。"


class ResourceTool(OPATool):
    opa_name = "workspace_tool"
    description_text = "使用本人已启用的工具，按已读流程提供 tool_id、operation 和 args 对象。"


class Find(OPATool):
    opa_name = "opa_find"
    description_text = "按账号或意图查卡。逐卡核对职责。新委托从同一张卡复制 agent_id 和 profile_id，展示名仅用于选人。"


class Send(OPATool):
    opa_name = "opa_send"
    description_text = (
        "续答补问或发起新委托。回答 needs_input 时必须沿用该结果的 to 和 task，"
        "补充 parts，不传 allow_forward。省略 task 会新建独立任务，原补问仍在等待。"
        "新委托从同一张 opa_find 名片逐字取 to=agent_id、profile_id=profile_id。两者须成对使用。"
    )


class Task(OPATool):
    opa_name = "opa_task"
    description_text = "按任务号补读一次。仅 more=true 且游标前进时翻页。仍在处理时向主人汇报，不轮询或用其他工具等待。"


class Reply(OPATool):
    opa_name = "opa_reply"
    description_text = "对本轮委托补问 ask 或正式答复 final。"


class Notify(OPATool):
    opa_name = "opa_notify"
    description_text = "向本端主人知会 notice、提问 ask 或确认披露 confirm。confirm 的 outbound 使用完整 to，目标为秘书时须带 profile_id，主人不带。"


class Close(OPATool):
    opa_name = "opa_close"
    description_text = "仅在明确要求时用原目标的完整 to 和 profile_id 关闭当前会话与该名片的协作。"


class Read(OPATool):
    opa_name = "secretary_read"
    description_text = "读取接待工作区内已授权的文本文件。"


class Write(OPATool):
    opa_name = "secretary_write"
    description_text = ("工作区内逐次请主人审批。写入传 path、text，删除传 action=delete、path，"
                        "移动传 action=move、path、destination，不覆盖已有目标。")


class External(OPATool):
    opa_name = "secretary_external"
    description_text = ("只能申请已授权共享区的文件操作，每次均请主人审批。share 用授权别名，path 为相对路径。"
                        "action 为 read、write（带 text）、delete 或 move（带 destination）。")


class Command(OPATool):
    opa_name = "secretary_command"
    description_text = "仅对获准文件按行、词或不重复行计数，不能执行任意命令。"
