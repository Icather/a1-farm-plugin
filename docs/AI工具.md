# 农场插件本机 AI 工具

### 本机 AI 打印操作

桌面 0.16.1 起配合队列管理、打印下单 2.6.1，AI 打开相机、开启或撤回局域网控制、确认清盘、控制设备、撤销未派份数、清空或复用指定修订的草稿，均直接返回结果或操作编号。客户端不需要替用户点击弹窗。单次提交、派单和直接开打仍沿用原接口。

- 先按设备刷新状态。`queue.authorize` 只影响明确列出的设备和本次会话，不改机端配对和固件模式。
- `queue.clear_beds` 表示调用方已核实取件、清除残料和放好打印板。用户已现场核实时无需再开相机。清盘会直连复查，设备忙、报错、上次任务结果不明或任务身份变化时不放行。机器显示空闲不等于已取件。
- `queue.control` 按原参数范围执行。授权、状态、温度和并发上限仍有效。保留手动页面的确认以及配对、证书等专用流程。
- `operation_id` 交由同前缀的 `operation` 查回执。收到拒绝时先查设备实际状态，结果未知时不要重发。

版本 2.2.2。打印下单和队列管理可分别安装。与支持 AI 工具的桌面版搭配使用。两页打开后共用一份本机队列、切片库和设备会话。接口调用沿用桌面正在编辑的订单草稿。

| 工作 | 工具 |
| --- | --- |
| 本机订单 | `orders.catalog`、`orders.targets`、`orders.draft`、`orders.draft_settings`、`orders.draft_lines`、`orders.draft_remove`、`orders.draft_clear`、`orders.import`、`orders.history`、`orders.draft_repeat`、`orders.submit`、`orders.prediction` |
| 项目和队列 | `queue.jobs`、`queue.enqueue`、`queue.edit_job`、`queue.cancel_job`、`queue.move_job`、`queue.projects`、`queue.save_project`、`queue.assign_project`、`queue.delete_project` |
| 切片库 | `queue.library`、`queue.import`、`queue.edit_plate`、`queue.delete_plate`、`queue.prediction` |
| 调度 | `queue.preflight`、`queue.dispatch`、`queue.direct_print`、`queue.settings`、`queue.configure`、`queue.test_alert` |
| 设备和网络 | `queue.devices`、`queue.refresh_devices`、`queue.firmware`、`queue.edit_device`、`queue.group_devices`、`queue.authorize`、`queue.clear_beds`、`queue.control`、`queue.device_details`、`queue.live_refresh`、`queue.pair`、`queue.discover`、`queue.pair_roster`、`queue.replace_ca`、`queue.remove_device`、`queue.manage_host_devices`、`queue.camera`、`queue.network`、`queue.export_network` |
| 统计与维护 | `queue.runs`、`queue.audit`、`queue.missing_holds`、`queue.resolve_missing_hold`、`queue.trend`、`queue.reports`、`queue.export_reports`、`queue.export_audit`、`queue.share_status`、`queue.share_manage`、`queue.share_stop`、`queue.backup`、`queue.restore` |

## 查机、看盘与核对开打

桌面及命令行入口用 0.12.4 或更新版，队列管理用 2.2.2 或更新版。只读取缓存时调用 `queue.preflight`。需要实时查询时指定 `device_ids` 并加 `refresh: true`。可加 `project_id` 或 `job_ids` 缩小范围。返回的盘按预计秒数从长到短排列，包含份数、耗材、校准选项、当前阻碍和近期失败回执。查询不重排任务、不申请控制、不开相机、不放行清盘、不发送文件。匹配范围还要结合暂缓状态、当前设备、供电和网络配额判断。

```json
{"name":"queue.preflight","arguments":{"project_id":"项目编号","device_ids":["队列设备编号"],"refresh":true,"wait_ms":15000}}
{"name":"queue.camera","arguments":{"device_id":"队列设备编号"}}
{"name":"camera.status","arguments":{"queue_device_id":"队列设备编号","wait_ms":6000}}
{"name":"camera.close","arguments":{"queue_device_id":"队列设备编号"}}
```

- 同时查看一至四台空闲设备时，`camera.open`、`camera.status` 和 `camera.close` 都可只传 `queue_device_ids` 列表。看板复用已打开的实时串流，不再逐台反复申请快照。未开串流时可点击对应卡片的「相机」。
- `idle_stream` 对应空闲、上一单结束或失败。调用 `queue.camera` 后直接使用主程序的空闲串流。也可按同一个队列编号调 `camera.status` 和 `camera.open`，不要同时传 `device_id` 与 `queue_device_id`。重复打开已有串流不会将它关闭。
- `frame_ready` 为真说明预览窗口已成功显示近 5 秒收到的帧。需现场反馈或实况核实打印板，不能据此自动清盘。看完关闭串流。打印中、准备中或暂停时，`recorded_preview` 只显示已有跟拍，缺帧不会另开直连。接口不返回图像字节。
- `refresh` 表示先刷新该设备，`unpaired` 表示先检查宿主配对。若仅需查询一个设备，使用 `queue.camera` 时会先复核过期状态。清盘时对过期设备先刷新，确认后再比对任务和设备是否变化。
- `phase` 区分校验、上传、发送前检查、发布和机端回复。`queue.runs` 可追踪原任务。`accepted` 后还要核对实际运行任务和层号。命令校验失败时先查重，再使用已配对的官方 Studio。收到 `unknown`、结果矛盾或回执丢失时保留原占用，不能盲目重发。

## 用法

1. 先读取草稿的 `revision` 和切片盘 ID。修改草稿或提交时带上最新版 `revision`。修改后重新读取。`orders.submit` 复核切片字节与目标，只把整单写进本机队列。
2. 调用 `queue.jobs` 并传入 `summary: true`，可只读查看任务的可派数量和阻塞原因。要派发队列任务时，调用 `queue.dispatch` 并传入明确的 `job_ids`。要把一盘切片直接发给单台机器打印一份时，调用 `queue.direct_print` 并传入 `plate_id` 和 `device_id`。两种调用都会直接安排符合条件的机器。执行时会核对设备空闲状态、控制授权、清盘记录、耗材兼容性和调度额度。本机 AI 调用局域网控制授权与清盘时不再弹窗。
3. 返回 `accepted` 时，使用同前缀的 `operation` 工具查询 `operation_id`。通用操作状态包括正在后台运行、等待真人核对、已完成、已取消和失败。操作票据属于当前程序进程。派单结果以设备接单回执和机身实际状态为准。
4. 配对访问码、证书选择和共享账号口令在各自的本机窗口中填写。共享从本机界面开启并设定访问范围。工具响应省略保存的访问码、账号、序列号、IP 地址、证书路径、申请人、订单备注和快照字节。需要核对相机画面时在本机窗口查看。
5. 导入、导出和备份使用本机绝对路径。CSV 导出只写新文件。备份含本机任务和设备信息，归档为 ZIP，请选可信本机目录。恢复完成时关闭两页并清除本次设备授权。重新打开后查恢复的队列和待核对设备。

## 插件入口

`ai_tools(plugin_id)` 列出名称、说明、JSON Schema、操作模式，以及需要显示原生界面的标记。主程序在 Qt 界面线程调用 `ai_call(page, name, args)`。耗时操作使用工作页的原生后台执行器。主程序对 `confirm` 工具按名称和参数发起真实交互确认，各专用窗口仍负责现场核对。

两个插件包仅包含清单和对应的白名单模块。隔离测试在临时目录中安装真实包并创建真实 Qt 工作页，使用模拟打印机检查调度和接单回执。
