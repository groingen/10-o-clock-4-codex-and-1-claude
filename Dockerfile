FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 -m app && mkdir /app/instance && chown app /app/instance
ARG INSTALL_OCR=false
COPY ml/requirements.txt requirements-ocr.txt
RUN if [ "$INSTALL_OCR" = "true" ]; then \
    pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch>=2.6' \
    && pip install --no-cache-dir -r requirements-ocr.txt; fi
COPY server server
COPY frontend frontend
COPY data data
COPY ml ml
COPY run.py .
USER app
ENV HOST=0.0.0.0 PORT=8080
EXPOSE 8080
CMD ["python", "run.py"]
