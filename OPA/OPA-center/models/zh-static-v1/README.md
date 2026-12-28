# zh-static-v1

中文能力检索用的静态词向量。权重从 [shibing624/text2vec-base-chinese](https://huggingface.co/shibing624/text2vec-base-chinese/tree/183bb99aa7af74355fb58d16edf8c13ae7c5433e) 派生。上游模型卡标注 Apache-2.0，本目录附许可副本。

本项目以原编码器对词表和组织业务短语分别做上下文编码及平均池化，再去均值、移除第一主成分、投影到 160 维并量化为 int8。服务端通过最长词匹配、向量池化和余弦相似度进行检索。词表之外的表达可由已知子词组成。与完整上下文编码器相比，这种发布方式占用较小，对否定、歧义及长句的区分能力有限。

复现命令为 `python tools/distill_vectors.py <本地上游模型快照目录> models/zh-static-v1`。部署时只需本目录，无模型下载、Python 或 GPU 依赖。
