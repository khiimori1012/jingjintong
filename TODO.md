# TODO

待办按优先级排序。完成后从这里删除即可，不写已完成事项。

## 候补购票端到端真实验证（v0.6 下沉）

[app/candidate_purchase.py](app/candidate_purchase.py) 已实装完整调用序列（submitOrderRequest → passengerInitApi → checkOrderInfo → confirmHB → queryQueue），但 12306 候补端点字段名/必填项不公开稳定，**第一次实际兑现前必须手动跑通一次**：

```bash
# 1) UI 扫码登录
# 2) 找一个真失败概率高的目标日期（或自己挂个候补再撤）
curl -X POST 'http://localhost:12306/api/routes/<name>/candidate?dry_run=true&target_date=YYYY-MM-DD'
# 3) 看返回 {ok, step, msg}：哪一步炸了就到 candidate_purchase.py 调字段
# 4) dry_run=true 通过后再 dry_run=false 真提交一次（注意 12306 每用户 6 单上限）
```

调通后撤掉 `_attempted_keys` 24h 限制可能会更激进，但当前保守值能避免 grab_runner 反复失败把候补名额耗光。

如果发现 12306 已经把端点搬家（例如将 `/otn/afterNate/` 改成 `/lcquery/`），需要：
1. 浏览器开 DevTools 复现一次「立即候补」
2. 把抓到的端点 + 字段贴回 [candidate_purchase.py](app/candidate_purchase.py)
3. 跑 `POST /api/routes/<name>/candidate?dry_run=true` 验证

## NAS 部署支持

用户自己负责迁移到 NAS。需要确认：
- `prepare.sh` 已不再下 supercronic（v0.3 起被 apscheduler 替代，prepare 会清理 vendor 里的旧二进制）
- 12306FairTicket 源码 + python:3.11-slim 基础镜像在 amd64 NAS 上 build 时会拉对应架构，无需手动处理
- NAS 上的 IP 与 Mac 不同，cookie 大概率失效，必须重新扫码
- 跨主机访问时浏览器走非同源（`https://train.example.com:8443` 而非 `http://localhost:12306`），需要在 `.env` 加 `ALLOW_ORIGINS=https://train.example.com:8443`，否则 CORS 拦掉

## 起售时间不显示后的可视化

UI 已隐藏 start_at 字段。但用户可能想知道某条路线对应的起售时间。

可以在路线列表新增一列「起售」展示，或路线详情 hover 显示。当前是黑盒。

后端 `POST /api/sale-times/refresh` 已就位（拉 12306 qss_v*.js 自动覆盖到 `data/sale_time_overrides.json`）；UI 可以加一个「同步起售时间表」按钮直接调用。

## 微信公众号 / Telegram 推送

仅 Bark + Server 酱可能不够全。考虑加：
- 钉钉机器人
- Telegram Bot
- 微信企业号
