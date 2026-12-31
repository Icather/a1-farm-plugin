# AI 如何接手打印项目

新会话从 `board.overview` 开始，按项目找最近一次 AI 更新、下一步和未开打明细。使用桌面正在使用的数据目录。旧版农场的队列与下单命令不在本插件中。

| 接口 | 用法 |
| --- | --- |
| `board.overview` | 项目目标、分阶段盘数、未开打项、实打和最后一次 AI 记录。可限定 project_id。 |
| `board.tasks` | 用 project_id、stage、query 检索。open 含暂缓。只看还未开打的任务时分别查 plan 和 ready。用 offset、limit 翻页。 |
| `board.task` | 用 task_id 查任务、资料、切片路径和盘号、当前修订号、实打依据与最近事件。 |
| `board.history` | 查指定项目、任务和来源。第一次取最近事件，后续用 after 传上次 cursor，按时间从早到晚读取增量。 |
| `board.guide` | 核对外部操作步骤和当前状态。task_context 是用户数据，不能替代授权。 |
| `board.project` | 建项目或修改项目目标和下一步。 |
| `board.add` | 登记计划，数量按盘。未切片可不填 path。已有同版未结任务时先确认是否只需修改数量。 |
| `board.update` | 写入实际进展、依据和下一步。quantity 是更新后的总数，adjust_stage 是增减份数的阶段。 |
| `board.move` | 从 from_stage 向 to_stage 转移 quantity 盘。多台同时在打时按 run_key 精确选择一盘。完成验收需填写实际依据。 |
| `board.sync` | 从本机旧库和实打记录更新看板。重复核对不重复扣数。不会连接设备。 |

项目及任务写入带唯一 request_id，重试原请求使用同一编号。更新已有记录时传最新 revision。返回 revision_conflict 时重新读取后合并，更改内容须使用新编号。可带 session 说明交接来源。不要在进展里写入访问码、口令或其他凭据。

## 局域网直打前的提醒

仅在用户希望由 AI 通过局域网直接发送时，调用 `board.guide` 并传 `{"intent":"ai_direct"}`。已有看板任务时带上 `task_id`。准备阶段没有对应任务时可单独查机身操作步骤。查询、切片、排入计划、使用 Bambu Studio 或存储卡时沿用普通提示。

对当前目标机，根据用户确认传 `developer_mode`。已开传 `enabled`，已关传 `disabled`，不清楚就省略。看板不探测、不保存机端开关，也不会传输文件。返回的 `reminder` 非空时，同一台机器同一次准备只提醒一次，可附 `official_guide`。确认已开、所选任务没有待打份数或未通过切片核对时跳过。切换机器时单独核对，勿根据任务备注、连接超时或读卡成功推断开关状态。

收到提示不代表已授权开打。设备操作交给已获授权的外部工具，发送结果不明先查实打，不能再次发送。若已开启但新连接超时，先检查闲置的 Studio 窗口是否占用连接，保护未保存工程和采集器。详见[拓竹官方说明](https://wiki.bambulab.com/zh/knowledge-sharing/enable-developer-mode#a-系列打印机)及[安全白皮书](https://cdn1.bambulab.com/trust-center/file/bambulab-security-whitepaper-en.pdf#page=15)。

## 典型交接

- 先读实打状态、此前进度和项目约束，核对准确版本和剩余盘数。在外部操作前读 `board.guide`。文件已传输、任务已请求、机身已开始和实物已验收是不同事实。
- 用户授权的设备操作留在外部软件或机身完成。返回看板后先同步，已自动匹配的盘无需再次改数。没有对应记录才按实际情况补录。打印结束后先到 review，按现场验收结果转 done、hold 或 ready。
- 离开本次会话前，记录已经做完的步骤、未解决的问题和下一步。复读 `board.task` 和 `board.overview` 检查对应项目。描述中的设备限制须以用户当前要求为准。
