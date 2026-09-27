# LLM 网关镜像（手册 01 §1.5.1：一份部署单元、单机一键拉起）。
#
# 与 systemd 形态（deploy/systemd/llm-gateway.service）**同一份运行约定**：
# 同一个入口 `gateway.main:app`、同一个端口 8001、**都不加 --workers**——
# 每个 worker 都会跑一遍 lifespan（账单滚动 / 告警评估 / 数据保留各跑 N 份），
# 而且第 2 个 worker 绑 GW_ADMIN_PORT 会失败（见那个 unit 里的注释）。
#
# 基础镜像做成**构建参数**：HTTPS 出口被拦的环境（本项目所在的内网就是）拉不到 Docker Hub，
# 需要换成可用的镜像源。默认仍是官方镜像，不改配置的人拿到的就是标准形态。
# 用法：docker compose build --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.11-slim
ARG PYTHON_IMAGE=python:3.11-slim
FROM ${PYTHON_IMAGE}

# - 不写 .pyc：容器不可变，写它只是徒增层
# - 不缓冲输出：容器里要**立刻**看到一行行 JSON 日志（手册 01 §1.5.2）
# - UTF8：源码、契约与日志里有中文（systemd unit 里那条 PYTHONIOENCODING 同理）
# - TZ：日志时间戳与账单按本地时区（本项目在 +0800）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    TZ=Asia/Shanghai

WORKDIR /srv/gateway

# 依赖单独一层：requirements.txt 不变就不会重装。
# 走国内 HTTP 镜像：本机/内网 HTTPS 出口被拦（见 README 的环境约束）。
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
      --index-url http://mirrors.aliyun.com/pypi/simple/ \
      --trusted-host mirrors.aliyun.com

# 运行期资产：网关代码 + 建库脚本（MySQL 形态用；SQLite 形态的表结构在 gateway/db/ 里）
COPY gateway ./gateway
COPY deploy ./deploy

# 运行期数据目录（SQLite / 审计队列落盘产物）——由命名卷挂载，容器重建不丢
RUN mkdir -p var
VOLUME ["/srv/gateway/var"]

EXPOSE 8001

# 配置**只从环境变量与挂载的 .env 来**（gateway/envfile.py 会读 WORKDIR 下的 .env）：
# 密钥绝不进镜像，.dockerignore 已排除 .env。
# --no-server-header：不回 uvicorn 版本，少给扫描者一条信息。
CMD ["python", "-m", "uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8001", "--no-server-header"]
