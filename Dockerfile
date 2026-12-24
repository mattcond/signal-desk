FROM python:3.12-slim
WORKDIR /app
# seme fisso: stessi dati, stesse regole
ENV PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scripts scripts
