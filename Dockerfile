FROM python:3.11-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

# 使用中科大镜像安装系统依赖，可按部署环境调整。
RUN sed -i 's|http://deb.debian.org|http://mirrors.ustc.edu.cn|g' \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates tini tzdata \
    && ln -sf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo "$TZ" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 12306FairTicket 项目代码
COPY vendor/12306FairTicket /app/12306FairTicket

# 修 12306 余票接口迁移：上游 client.py 写的老接口名 (query/queryA/queryZ) 已被
# 12306 切到 status:false 返回 c_url=leftTicket/queryG。queryG 加在第一位作主接口，
# 其余保留 fallback。
# 守卫逻辑：先看是否已含 queryG（prepare.sh 拉到上游已合的版本就属此情况），
# 是则跳过；否则跑 sed；最后再校验最终结果含 queryG，避免上游又改字段名却静默 no-op。
RUN if ! grep -q '"queryG"' /app/12306FairTicket/ticket_app/client.py; then \
        sed -i 's/("query", "queryA", "queryZ")/("queryG", "query", "queryA", "queryZ")/' \
            /app/12306FairTicket/ticket_app/client.py; \
    fi \
    && grep -q '"queryG"' /app/12306FairTicket/ticket_app/client.py \
    || (echo "ERROR: queryG patch failed — 上游 client.py 接口结构变了，重新审视 Dockerfile patch" >&2; exit 1)

# 安装全部固定版本 Python 依赖（含 12306FairTicket 的 requests、FastAPI/uvicorn、
# apscheduler、chinese-calendar 以及解析订单确认页 JS 所需的 json5）
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY scripts/patch_trial_runner.py /tmp/patch_trial_runner.py
COPY scripts/order_page_parser.py scripts/patch_order_page.py scripts/patch_seat_code.py scripts/patch_order_submit.py /tmp/order-fixes/
RUN python3 /tmp/patch_trial_runner.py /app/12306FairTicket/ticket_app/runner.py \
    && python3 /tmp/order-fixes/patch_order_page.py /app/12306FairTicket/ticket_app/helpers.py \
    && python3 /tmp/order-fixes/patch_seat_code.py /app/12306FairTicket/ticket_app/helpers.py \
    && python3 /tmp/order-fixes/patch_order_submit.py /app/12306FairTicket/ticket_app/runner.py \
    && rm -rf /tmp/patch_trial_runner.py /tmp/order-fixes

# 应用代码
COPY app /app/app

# data/ 与 runtime/ 用 volume 持久化（routes.json、session.cookies 等）
VOLUME ["/app/runtime", "/app/log", "/app/data"]

EXPOSE 8000

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=127.0.0.1", "--log-level", "info"]
