FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Runs as a non-root user (student code executes here).
RUN useradd -m runner
USER runner

ENV PORT=8090
EXPOSE 8090
CMD ["python", "app.py"]
