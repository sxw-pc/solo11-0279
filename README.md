# 集群东西向带宽预留与拥塞赔付庭

离线模拟集群内部链路保底、租户突发借用与拥塞赔付。使用 Python 3.11+、SQLite 和标准库；不连接真实 CNI 或网络设备。

链路容量入口记录代际样本、故障降额和带时窗的保底预留。流量承诺入口管理租户合同、突发借用、流量准入与归还。拥塞归责入口从持续流量事实、有效容量、预留与故障回执判定责任，并在迟到证据出现时重开已结案结果。原始事件与业务状态同事务保存，重试幂等，异内容同事件 ID 拒绝。

在仓库根目录执行：

```bash
python -m cloudcourt demo --db demo.sqlite
python -m cloudcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口可以单独运行，例如：

```bash
python -m cloudcourt capacity --db state.sqlite --fixture fixtures/capacity-normal.json
python -m cloudcourt contract --db state.sqlite --fixture fixtures/contract-normal.json
python -m cloudcourt congestion --db state.sqlite --fixture fixtures/congestion-normal.json
```

每个入口都有相应 `-failure.json`。合同样例自带必要容量事件；拥塞样例自带必要容量与合同事件，因此可在空数据库独立运行。`demo` 在同一库上按顺序执行六份样例，随后从事件日志重建并逐业务表核对。

业务边界：容量是时窗可用上限，保底预留先于突发借用；借用不得侵占其他租户保底；事故窗口必须有持续的流量证据，单点峰值不足以归责。系统只做合成离线裁定，不实现多链路路由、真实网络采集或实际支付。
