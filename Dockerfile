FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DATABASE_PATH=/data/digital_khata.db COOKIE_SECURE=0
RUN mkdir -p /data && useradd -m khata && chown -R khata /data /app
USER khata
EXPOSE 8000
CMD ["gunicorn","app:app","--workers","1","--threads","4","--bind","0.0.0.0:8000"]
