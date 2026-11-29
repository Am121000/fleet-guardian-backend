FROM python:3.11-slim
WORKDIR /app
# Dependencies are vendored in wheels/ (Linux x86-64, Python 3.11) so the build does not need access to the package index.
COPY requirements.txt .
COPY wheels wheels
RUN pip install --no-cache-dir --no-index --find-links=wheels -r requirements.txt
COPY main.py .
COPY app app
COPY scripts scripts
ENV PORT=8080
EXPOSE 8080
CMD ["python", "main.py"]
