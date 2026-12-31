# 继续使用队列管理和打印下单

**[下载 2.x 兼容包](https://github.com/Icather/a1-farm-plugin/releases/download/v3.0.2/a1-farm-compat-v2.6.4.zip)** · [ZIP 校验文件](https://github.com/Icather/a1-farm-plugin/releases/download/v3.0.2/a1-farm-compat-v2.6.4.sha256) · [返回打印看板](../README.md)

只要记录项目进展，用打印看板即可。需要沿用旧版下单、派单和共享功能时，再下载兼容包。先备份原数据和切片，核对 ZIP 摘要。解压后保留两个插件各自的校验文件，在「插件 → 从本机安装」中选择需要的文件。

| 组件 | 功能和边界 |
| --- | --- |
| 队列管理 2.6.4 | 管理设备、切片、调度和共享。点击派单或调用直接打印接口会请求真实设备开打。支持直接开关指定设备的会话控制、停止共享和移除指定配对 |
| 打印下单 2.6.1 | 将预测页或切片库中的盘加入草稿，按份数和设备提交到队列。提交订单不会启动设备。清空和复用草稿按请求中的修订号直接办理 |

开启控制不会自行清盘或打印。关闭控制后，后续操作不能沿用已撤回的授权。确认清盘表示已经核实取件、清洁和放板。停止共享会断开成员会话，移除独立配对后需要重新配对。已在使用打印下单 2.6.0 的工作区也通过了与新版队列的加载测试。

[下单、派单和设备条件](../docs/用途与实现.md) · [本地共享](../docs/本地共享.md) · [AI 操作和回执](https://github.com/Icather/a1-print-risk/blob/v0.17.3/AI接口.md) · [局域网协议依据](../docs/局域网协议依据.md)

<details>
<summary>旧版工作页示例（桌面 0.16.0，演示数据）</summary>

![队列管理](../docs/队列管理.png)

![打印下单](../docs/打印下单.png)

![插件管理](../docs/插件管理.png)

</details>

## 从源码重建

使用带 PySide6 的 Python。在当前仓库根目录执行下列命令。基线提交同时构建两款 2.6.1 插件。发布包只采用其中的打印下单，队列从该基线和当前设备页、接口实现重建。

```powershell
git worktree add --detach ../a1-farm-2.6.1 c546b83e117af72965ca4860330675d680d9b3cf
python -B -X utf8 ../a1-farm-2.6.1/build_plugin.py
$base = "../a1-farm-2.6.1/dist/队列管理_v2.6.1.a1plugin"
$orders = "../a1-farm-2.6.1/dist/打印下单_v2.6.1.a1plugin"
python -B -X utf8 compat/build_queue.py --baseline $base
python -B -X utf8 compat/verify_queue.py --baseline $base --candidate dist/队列管理_v2.6.4.a1plugin --orders $orders --host-source ../a1-print-risk
```

最后一个参数指向 [桌面套件源码](https://github.com/Icather/a1-print-risk/tree/v0.17.3)。验证脚本在隔离目录加载真实插件，用两台模拟设备检查两种加载顺序、控制与撤回、指定设备、操作去重及忙碌状态。测试不安装插件，不向打印机发指令。
