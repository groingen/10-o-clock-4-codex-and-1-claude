FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 -m app && mkdir /app/instance && chown app /app/instance
COPY server server
COPY frontend frontend
COPY data data
COPY run.py .
USER app
ENV HOST=0.0.0.0 PORT=8080
EXPOSE 8080
CMD ["python", "run.py"]
