FROM python:3.11-slim-bookworm

# Media tools: ffmpeg (transcoding), MKVToolNix (mkvinfo/mkvpropedit for
# Matroska track inspection and tagging) and MediaInfo (alternative metadata
# reader).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        mkvtoolnix \
        mediainfo \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Language detection model (fastText lid.176.ftz, ~1 MB). It is bundled in
# the image so a fresh installation works out of the box, even without network
# access at runtime.
RUN mkdir -p /opt/thresherr/models \
 && python -c "import shutil,urllib.request as u; r=u.urlopen('https://dl.fbaipublicfiles.com/fasttext/supervised-models/lid.176.ftz', timeout=120); f=open('/opt/thresherr/models/lid.176.ftz','wb'); shutil.copyfileobj(r,f); f.close()" \
 && ls -l /opt/thresherr/models
COPY ./app /app

# The app never writes temp media; this empty directory only lets the UI's
# temp-path picker browse /temp. Real temp storage is mounted in the worker.
RUN mkdir -p /temp

EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
