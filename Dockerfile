# WhatsApp pilot server, see PILOT.md. Only code is copied in: no .env, no local data.
FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY caltrack caltrack
COPY skill skill
ENV PYTHONUNBUFFERED=1 CALTRACK_DB=/data/caltrack.db
CMD ["python", "-m", "caltrack.pilot"]
