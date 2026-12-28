"""Distill a local shibing624/text2vec-base-chinese snapshot for offline OPA search.
Usage: python tools/distill_vectors.py SNAPSHOT models/zh-static-v1
The build requires numpy, torch, transformers. The deployed registry requires none of them.
"""
import pathlib
import struct
import sys
import numpy as np
import torch
from transformers import AutoModel, BertTokenizer

snapshot, output = map(pathlib.Path, sys.argv[1:])
torch.set_num_threads(4)
tokenizer = BertTokenizer.from_pretrained(snapshot, local_files_only=True)
device = "cuda" if torch.cuda.is_available() else "cpu"
model = AutoModel.from_pretrained(snapshot, local_files_only=True).eval().to(device)
vocab = tokenizer.get_vocab()
pieces = sorted({w.removeprefix("##") for w in vocab if w.removeprefix("##").isalnum()})
# Domain compounds are encoded by the trained encoder exactly like every other phrase.
phrases = """会议纪要 开会记录 会议记录 整理会议纪要 会议摘要 会议总结 讨论要点 讨论摘要 会议预约 预订会议室 安排会议 会场预定 日程安排 会议预订 召集会议 预约会议室 项目管理 项目经理 项目计划 进度跟踪 风险评估 财务报销 差旅报销 报销发票 发票审核 会计记账 费用报销 差旅费用 招聘面试 人才招聘 求职面试 员工入职 人力资源 合同审查 法律咨询 法务审核 协议审查 代码审查 软件开发 修复故障 程序开发 数据分析 统计分析 图表制作 预算编制 翻译文档 中英互译 英文翻译 技术写作 文档编写 申请专利 专利检索 客户服务 处理投诉 客户支持 网络运维 系统维护 数据库维护 信息安全 产品设计 平面设计 医疗健康 采购审批 订单管理 整理 记录 总结 预约 预订 安排 发票 费用 报销 财务 培训 招聘""".split()
pieces = sorted(set(pieces).union(phrases))
rows = []
with torch.inference_mode():
    for start in range(0, len(pieces), 96):
        inputs = tokenizer(pieces[start:start + 96], padding=True, return_tensors="pt")
        inputs = {k: v.to(device) for k, v in inputs.items()}
        hidden = model(**inputs).last_hidden_state
        mask = inputs["attention_mask"].unsqueeze(-1)
        rows.append(((hidden * mask).sum(1) / mask.sum(1)).cpu().numpy())
        if start % 1920 == 0:
            print(f"encoded {start}/{len(pieces)}", flush=True)
matrix = np.vstack(rows)
matrix -= matrix.mean(0)
_, axes = np.linalg.eigh(matrix.T @ matrix)
# Remove the dominant common direction and retain the next 160 semantic dimensions.
matrix = matrix @ axes[:, -161:-1]
matrix /= np.linalg.norm(matrix, axis=1, keepdims=True).clip(1e-8)
quantized = np.rint(matrix * 127).astype(np.int8)
output.mkdir(parents=True, exist_ok=True)
with (output / "vectors.bin").open("wb") as f:
    f.write(b"OPAEMB01" + struct.pack("<II", matrix.shape[1], len(pieces)))
    for term, vector in zip(pieces, quantized):
        word = term.encode("utf-8")
        f.write(struct.pack("<H", len(word)) + word + vector.tobytes())
