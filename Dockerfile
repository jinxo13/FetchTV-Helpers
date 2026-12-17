FROM python:3.15-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY helpers/ helpers/
COPY fetchtv_upnp.py fetchtv_scheduler.py ./
USER 1000:1000
WORKDIR /recordings
ENTRYPOINT ["python", "/app/fetchtv_scheduler.py"]
CMD ["--help"]
