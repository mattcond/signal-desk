FROM python:3.12-slim
WORKDIR /app
# seme fisso: stessi dati, stesse regole
ENV PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scripts scripts
COPY signal_desk signal_desk
CMD ["gunicorn", "--workers", "1", "--timeout", "120", "--bind", ":8000", "signal_desk.app:create_app()"]
