FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --default-timeout=120 --retries=10 -r requirements.txt
COPY main.py .
COPY app app
COPY scripts scripts
ENV PORT=8080
EXPOSE 8080
CMD ["python", "main.py"]
