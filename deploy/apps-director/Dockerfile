FROM node:24-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git python3 python3-venv \
    && rm -r /var/lib/apt/lists/* \
    && groupadd --gid 3000 director \
    && useradd --uid 3000 --gid director --home-dir /home/director director

WORKDIR /opt/director
COPY requirements.txt .
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

COPY --chown=director:director . .
RUN install -d /opt/director/runs /opt/guard \
    && install -m 0555 deploy/apps-director/guard.py /opt/guard/claude \
    && install -m 0555 deploy/apps-director/guard.py /opt/guard/codex

ENV HOME=/home/director \
    PATH=/opt/guard:/opt/venv/bin:$PATH \
    PYTHONPATH=/opt/director \
    PYTHONDONTWRITEBYTECODE=1 \
    DIRECTOR_INTAKE_PROJECTS=/opt/director/data/projects.json \
    DIRECTOR_APPS_LIMITS_FILE=/limits/snapshot.json
USER director
ENTRYPOINT ["python", "deploy/apps-director/apps.py"]
CMD ["limits"]
