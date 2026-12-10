FROM python:3.11-slim

WORKDIR /srv/snowgun
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv/snowgun/src

COPY src /srv/snowgun/src
COPY data /srv/snowgun/data
COPY pyproject.toml requirements.txt /srv/snowgun/

COPY tests ./tests
EXPOSE 8000
CMD ["python", "-m", "snowgun_opt.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
