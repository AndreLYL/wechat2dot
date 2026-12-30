ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy WECHAT2DOT_HOME=/data
WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.12.24
COPY pyproject.toml uv.lock README.md LICENSE NOTICE.txt MANIFEST.in ./
COPY licenses/ licenses/
COPY wechat2dot/ wechat2dot/
COPY wechat_dot_bridge/ wechat_dot_bridge/
# COPY preserves private source modes. The non-root worker reads the editable
# packages. Only normalize bundled code, never credentials or /data.
RUN uv sync --frozen --no-dev --extra setup \
    && chmod -R a+rX /app/wechat2dot /app/wechat_dot_bridge \
    && useradd --uid 10001 --create-home bridge \
    && mkdir -m 700 /data \
    && chown bridge:bridge /data
USER 10001:10001
RUN /app/.venv/bin/wechat2dot --version
ENTRYPOINT ["/app/.venv/bin/wechat2dot"]
CMD ["run"]
