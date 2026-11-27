# syntax=docker/dockerfile:1

# ---------- 构建阶段 ----------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# 先拷贝打包元数据与源码并安装依赖（pyproject.toml 的 wheel 包含 src/mini_agent 与 evals）
COPY pyproject.toml README.md ./
COPY src ./src
COPY evals ./evals

RUN pip install --upgrade pip && pip install .


# ---------- 运行阶段 ----------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    MINI_AGENT_CONFIG="/app/config.yaml"

# 创建非 root 运行用户（UID/GID 1000）
RUN groupadd -g 1000 appuser && \
    useradd -u 1000 -g 1000 -m -s /bin/sh appuser

WORKDIR /app

# 拷贝构建好的虚拟环境与运行时静态文件
COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser src ./src
COPY --chown=appuser:appuser prompts ./prompts
COPY --chown=appuser:appuser evals ./evals
COPY --chown=appuser:appuser config.yaml ./config.yaml

# 预建工作区与审计日志目录并授权；通过软链让默认相对路径 ./workspace、./logs
# 在根文件系统 read_only: true 时也能正确落到可写挂载点 /workspace 和 /logs
RUN mkdir -p /workspace /logs/runs && \
    chown -R appuser:appuser /app /workspace /logs && \
    ln -s /workspace /app/workspace && \
    ln -s /logs /app/logs

USER appuser

EXPOSE 8000

CMD ["mini-agent", "serve", "--config", "/app/config.yaml", "--host", "0.0.0.0", "--port", "8000"]
