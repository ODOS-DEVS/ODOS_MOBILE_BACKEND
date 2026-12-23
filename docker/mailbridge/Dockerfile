# Stdlib only — nothing to install, so the image is the base plus one file.
FROM python:3.13-slim
WORKDIR /srv
COPY bridge.py .
USER nobody
EXPOSE 8080
CMD ["python", "-u", "bridge.py"]
