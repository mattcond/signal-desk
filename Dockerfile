FROM python:3.12-slim
WORKDIR /app
# seme fisso: stessi dati, stesse regole
ENV PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy
RUN pip install --no-cache-dir --root-user-action=ignore uv
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv uv pip install --system -r requirements.txt
COPY scripts scripts
COPY signal_desk signal_desk
CMD ["gunicorn", "--workers", "1", "--timeout", "120", "--bind", ":8000", "signal_desk.app:create_app()"]
