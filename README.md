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

共同速率单入口在同一检修拍上为 1 至 12 家业务裁定一张共同整数速率单：每家在所有固定支路（合计不超过 8 条链路）交付相同的实际整数速率，不超过签约上限，也不低于请求给出的共同最低值。`uniform` 交可兑现的最高共同速率；`joint` 以从小到大排序的各家速率向量为第一目标取字典序最大，向量并列时优先照顾较小家 ID，允许同批在多条链路上一起重分整数余量；`local` 复现逐链整数水位公平、跨支路取最小的常规做法。核定后复用原生预约与准入一次完整提交，任一支路拒绝则整批不落账；链路证据或既有义务换代后，持旧快照的速率单被拒绝，须从当前快照重算。

```bash
python -m cloudcourt shared --db state.sqlite --fixture fixtures/shared-raised-right.json
```

业务边界：容量是时窗可用上限，保底预留先于突发借用；借用不得侵占其他租户保底；事故窗口必须有持续的流量证据，单点峰值不足以归责。系统只做合成离线裁定，不实现多链路路由、真实网络采集或实际支付。
