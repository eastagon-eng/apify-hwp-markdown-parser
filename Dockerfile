# HWP / HWPX parsing is pure Python, so the image stays small.
# Python 3.12 is used because it is the oldest interpreter with wheels for every
# dependency (cryptography, cffi) that this Actor pins.
FROM apify/actor-python:3.12

COPY --chown=myuser:myuser requirements.txt ./
RUN echo "Python version:" \
 && python --version \
 && echo "Pip version:" \
 && pip --version \
 && echo "Installing dependencies:" \
 && pip install --no-cache-dir -r requirements.txt \
 && echo "All installed Python packages:" \
 && pip freeze

COPY --chown=myuser:myuser . ./

RUN python -m compileall -q src/

CMD ["python", "-m", "src"]
