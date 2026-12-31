FROM python:3.12.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 app

COPY auth.py cloudflare_access.py config.py database.py host_signing_config.py image_utils.py launch_economy.py login_guard.py localized_text.py main.py media_playback.py party_settings.py presence_client.py product_economics.py r2_client.py tools.py ./
COPY models/ ./models/
COPY routers/ ./routers/
COPY templates/ ./templates/
COPY static/ ./static/

USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
