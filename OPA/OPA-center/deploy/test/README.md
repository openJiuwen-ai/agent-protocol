# OPA-center 与 OPA-relay 性能回归

[核心结果](../../README.md#performance) · [各并发档 QPS 与时延](results/2026-12-25-capacity.md) · [容量 JSON](results/2026-12-25-capacity.json) · [固定负载报告](results/2026-12-25.md) · [基线 JSON](results/2026-12-25.json)

| 想了解什么 | 测试入口 | 固定条件 |
|---|---|---|
| 在给定并发数下，服务最快能完成多少业务，时延多高 | [capacity](#capacity) | 固定在途业务数，完成后立即补发 |
| 更新后同一批业务还能否按时完成 | [baseline](#baseline) | 固定发起速率，自动对比两个版本 |
| 在线人数增加后，多少人能同时参与收发 | [mixed_load](../../tests/performance/mixed.md#repeat) | 每对用户每 30 秒一轮，逐档提高参与人数 |

**2026-12-25 基线备注**　五个场景均通过。在前四个场景的最后一个窗口结束后，临时 Nchan 关闭连接时共报告 14 次「发布 410 状态时找不到通道」。计量期间未观察到投递失败。长期反复断连与重连需单独测试。

## 在服务器复跑

在有完整仓库的 Ubuntu 24.04 服务器，从 `OPA-center/` 执行。选负载较低的时段串行运行。使用已在服务器构建的发行程序，可以直接指定待升级版本，无需切换线上服务。

- 需要 systemd、cgroup v2、OpenSSL、Nginx 1.24.0 和 Nchan 1.3.6。测试单元由 root 启动，进程以 `opa-build` 身份运行，需要能读取源码、模型和待测程序。
- 首次基线使用系统 Python 3.12.3，PyYAML 6.0.1、jsonschema 4.10.3、cryptography 41.0.7、httpx 0.28.1、httpcore 1.0.9、websockets 16.0。若依赖已离线准备在单独的目录，先将 `OPA_TEST_DEPS` 设为该目录的绝对路径。
- [启动脚本](run.sh)设置独立网络、12 核 CPU 配额、14 GiB 内存上限、512 个任务和 65,536 个文件描述符上限。发压进程和服务共用这些资源。容量测试总超时 70 分钟，其余测试 30 分钟。每次新建输出目录，脚本拒绝覆盖已有文件。

```bash
set -eu
binary=/opt/opa-center/current/opa-center
out=$(mktemp -d /var/tmp/opa-perf.XXXXXXXX)
chown opa-build "$out"
echo "$out"
sh deploy/test/run.sh quick "$binary" "$out/quick.json"
```

`quick` 使用 24 个账号，每项预热 5 秒、测量 5 秒，用于检查链路和数据校验。验证通过后，在同一终端选择下面的测试。

<a id="capacity"></a>

## 按并发数测满载吞吐量

```bash
sh deploy/test/run.sh capacity "$binary" "$out/capacity.json"
python3 -B deploy/test/capacity_report.py "$out/capacity.json" --chart > "$out/capacity.md"
```

只测一项时，在第一条命令末尾追加 `exact`、`keyword`、`semantic`、`dialogue`、`relay`（默认站点）或 `relay-2g`（对照实验）。[容量入口](capacity_suite.py)串行执行各项，保存原始结果。发布时保留全部场景和失败记录。[报告生成器](capacity_report.py)检查档位、计数、判定和复测序列。

**并发档位。** [capacity.py](capacity.py) 使用 8 个发压进程。查询、完整对话和 Relay 对照实验在 8 并发预热 10 秒，再按并发数从低到高各测 15 秒。每完成一次业务就立即补一次，窗口结束时停止发起，等待已发业务完成。各档只测一次。QPS 为窗内成功完成数除以 15 秒，时延统计全部成功样本，包含收尾。取各通过档中最大的实测值，保留其余各档供比较。短时峰值不能直接作为长期运行指标。

| 场景 | 并发数 | 每个在途操作 |
|---|---|---|
| 三种查询 | 1、4、8、16、32、64、128、256 | 一次带校验的 `Query profile` |
| Relay | 同上 | 一次 1 KiB HTTPS POST 和对应的 WSS 收件 |
| 完整对话 | 1、2、4、8 | 用例 2.4 从发现到答复验签的整轮业务 |

单项固定 512 人在线，完整对话固定 4,000 人在线。每个进程从自己的配对中轮转取用，低并发档可能只有部分进程发起业务。后台签名心跳按每人每 30 秒一次的速率另行调度，跨窗轮转，汇总和同步间隔暂停发起。心跳不占业务并发数。单项通过[独立 HTTPS 长连接](capacity_http.py)减小客户端开销，完整对话继续使用基准的协议客户端。两种测试的驱动成本不同。

**固定速率复测。** [搜索脚本](capacity_plan.py)以并发档实测峰值的约 70% 起步，每档探测 10 秒，按约 1.4 倍递增。遇到未达标或发压受限档后，在已测区间折半查找，间距达到低档的 5% 或每秒 1 次时停止细分。选出的速率须再通过两个 30 秒窗口，窗间等待收尾和同步。确认失败则降档重试。报告给出实际通过的速率下限，同时区分最低未达标档和发压受限档。

**Relay 默认站点与对照。** 首轮满载预热时，临时 Nchan 报告共享内存耗尽并返回 HTTP 500。为避免一次耗尽影响后续档位，[默认站点测试](relay_limits.py)每档新建实例并重新登录，省略满载预热，首次请求或心跳错误即停止发起。中断前的吞吐量仅用于诊断。另从 800 条/秒起按两倍速率逐档探测，每档 15 秒，最高探至 25,600 条/秒。出现失败后回到上一通过档，用两个独立的 30 秒窗口复测，必要时继续减半。

若已找到上下两档，[细测脚本](relay_refine.py)在两档之间取中点。新档必须两次各通过 30 秒才提高下界，遇到失败即降低上界。两档间距小于等于下界的 5% 或每秒 1 条时停止。每档独立重建，所以两轮通过不能证明持续运行 60 秒或更久。

[对照脚本](relay_pool.py)只在一次性副本的 Nginx 配置中添加 `nchan_shared_memory_size 2G`。该参数控制 [Nchan 共享内存池](https://nchan.io/#nchan_shared_memory_size)。对照数据用于判断内存池大小对投递的影响。正式站点和仓库中的部署模板均保持原配置。

**判定。** 业务和心跳沿用下表的时延门槛及零失败、零漏发、全部在线、收尾比例不超过 5% 的约束。若发压进程占用单核达到 95%、调度延迟 P99 达到 25 ms、到达迟到 100 ms 或用户对用尽，该档单列为发压受限。后两种情况记漏发，不补发。按计划时间归属窗口，窗外才启动的请求另记 `late_starts`。不能据此将吞吐瓶颈归因于被测服务。脚本正常完成表示已找到可复测的速率，各高档的未达标记录仍保留在报告中。

<a id="baseline"></a>

## 固定负载 v1

比较两个版本时，用同一套脚本依次测量已部署版本和候选版本。将 `candidate` 设为服务器上候选程序的绝对路径。迁移目录后脚本摘要已变，[历史基线](results/2026-12-25.json)仅供查阅。

```bash
: "${candidate:?请先将 candidate 设为候选程序的绝对路径}"
sh deploy/test/run.sh baseline "$binary" "$out/reference.json"
sh deploy/test/run.sh baseline "$candidate" "$out/candidate.json"
python3 -B deploy/test/compare.py "$out/reference.json" "$out/candidate.json"
python3 -B deploy/test/report.py "$out/candidate.json" > "$out/candidate.md"
```

每个版本的固定负载测试约 13 分钟，任一窗口未通过即停止。先查 JSON 的 `status`、`reasons`、`errors` 和 `drops`。启动异常或进程中断时，空报告或未完成报告均无效。发布新基线时保留旧文件，将已核实的 JSON 按日期放在 `deploy/test/results/`，再对该文件运行 [report.py](report.py)，将同名 Markdown 存在相邻位置。变更测试方法、站点或机器时，先在新条件下重测旧版，再测候选版。

[perf.py](perf.py) 按下表顺序为每个场景新建数据库、账号、名片索引、独立的 Center 和 Nginx/Nchan。实际密码登录、建连和首次绑定不计时。每个用户一张可发现的名片、一把独立密钥和一条 WSS，每 30 秒向 Center 发送一次签名心跳。表中业务速率另加心跳。每项预热 30 秒，随后在同一实例上连续测三窗，窗间等待收尾、汇总并同步下一次起点。

| 场景 | 在线人数 | 每秒计划业务量 | 每窗 | 每窗业务量 | 业务 P95 门槛 |
|---|---:|---:|---:|---:|---:|
| 精确查询 | 512 | 300 次 | 30 秒 | 9,000 次 | < 100 ms |
| 关键词查询 | 512 | 100 次 | 30 秒 | 3,000 次 | < 250 ms |
| 语义查询 | 512 | 80 次 | 30 秒 | 2,400 次 | < 250 ms |
| Relay 单播 | 512 | 400 条 | 30 秒 | 12,000 条 | < 100 ms |
| 完整对话 | 4,000 | 16⅔ 轮 | 60 秒 | 1,000 轮 | < 1,000 ms |

- **查询**　向 Center 发 `Query profile`。依次按名片名、职责子串、完整职责文本检索。语义查询不限制用户名。核对首屏目标的身份、路由、绑定版本、公钥和租约。
- **Relay 单播**　向对端路由 POST 1,024 字节的唯一 JSON，收到 HTTP 201 且目标 WSS 收件与原文完全相同才通过。此项单独验证转发，不做业务签名和目录查询。
- **完整对话**　1,000 人组成 500 对，每对每 30 秒一轮，其余 3,000 人只保活。按[用例 2.4](../../docs/README.md#routing)从按职责找人，到对端查公钥、验签、落库、返回回执，再到发起方收到答复、验签并核对关联。每轮有 9 次 Center 查询、3 次 Relay 投递，请求和答复各 200 汉字。分阶段时延都从首次查询起算。
- **适用范围**　[协议客户端](workload.py)模拟 Gateway，使用真实 TLS、持久连接、站点模板和临时证书。只接受非特权、仅有回环接口的环境，不接受线上 URL。测试不覆盖公网、真实 Gateway 的全部业务处理、模型推理、登录峰值或长时间稳定性。

## 如何判定

**发压与统计。** 四个进程按单调时钟错峰发起，前一项没有完成也不会减少计划量。各进程最多同时执行 32 个操作，同一对用户不重叠发起业务。超限计 `busy`，迟到 100 ms 或已过窗口计 `late`，均不补发。每项自实际开始起超时 10 秒。业务和心跳分别合并本窗所有进程样本，再取最近秩分位数。三窗中位数用于版本比较，三个窗口均须独立通过。

| JSON 指标 | 统计口径 |
|---|---|
| `planned / sent / success` | 计划量、实际开始量、最终校验成功量。失败、漏发另计，只有成功样本进入时延分位数。 |
| `drained / goodput_s` | 窗外完成的成功数、窗内成功速率。速率等于（成功数 − 窗外完成数）÷ 窗口秒数。 |
| `latency_ms / scheduled_ms / lag_ms` | 实际开始至完成、计划开始至完成、计划至实际开始。对外报告实发时延，绝对门槛包含调度等待。 |
| `resources` | Center、Nginx 和四个发压进程的 CPU 秒及各发压进程的在途峰值。CPU 为窗口附近的进程计数差，包含收尾。预热的 Nginx 计数还包含建连，不用于对比。 |

**单次运行。** 预热和计量窗都要求 WSS 及租约全部存活，心跳和业务全部成功、无漏发，各自窗外完成比例不超过 5%。按计划起点计时，心跳 P99 小于 1 秒，业务 P95 见表。调度过晚、计数不闭合或发压进程异常判为无效。以上数值是本项目的回归门槛。

**版本比较。** [compare.py](compare.py) 校验负载、窗口、环境、站点模板和测试脚本摘要相同，允许 Center 程序摘要变化。对各场景的业务及其背景心跳分别比较三窗中位数。窗内成功速率下降超过 2%，或实发 P95 同时增长超过 20% 且增加超过 5 ms 时判为回归。脚本退出码 `0` 表示通过，`1` 表示有效测试未达标，`2` 表示无效或不可比。离线检查统计与比较逻辑可运行 `python3 -B -m unittest discover -s deploy/test`。

## 方法依据

- [Gateway PR 691 的运行指南](https://gitcode.com/openJiuwen/agent-gateway/blob/f9178fb0300b519daffa71e3a91f4ae608dc3bad/docs/zh/how-to/gateway-forwarding-perf.md)提供快速验证、固定基线、容量探测三种用途，以及按业务完成终态计数、收尾和版本对比的方法。
- [Grafana k6 固定到达率](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/)及[漏发统计](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/dropped-iterations/)用于设计独立调度与未发出请求的计数。
- [Envoy 基准测试建议](https://www.envoyproxy.io/docs/envoy/latest/faq/performance/how_to_benchmark_envoy)与 [EMQX 单播实测](https://docs.emqx.com/en/emqx/latest/guides/performance/performance-reference.html)用于确定回环隔离、明确连接和负载条件、观察端到端时延及资源消耗的方法。
