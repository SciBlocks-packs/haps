# syntax=docker/dockerfile:1
#
# The image of the `asymille` application: Asymille's engine and the scripts of
# its page, Node to run them, and ONE command, `asymille-job RUNDIR NAME`.
#
# Nothing of the HAPS is in it. The runtime (asymille_haps/runtime.py) runs on
# the administrator's machine and starts this image for each job, with
# `apptainer exec --containall --cleanenv` and the run directory alone mounted.
#
#   docker build -t asymille-job services/asymille/image
#
# The workflow .github/workflows/asymille-image.yml builds it and pushes it to
# ghcr.io/sciblocks-packs/asymille-job; service.toml and asymille.xml name it
# BY DIGEST. To serve another commit of Asymille: change ASYMILLE_COMMIT below,
# let the workflow build, and pin the digest it prints.
#
# Behind a proxy that intercepts TLS, give its certificate for the time of the
# build (it does not stay in the image), and build on the host's network:
#   docker build --network host --secret id=ca,src=/path/to/ca-bundle.crt …

# By digest: a tag can move, a digest cannot. python:3.12-slim as of 2026-12-13.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# Node lays the figures out (the page's own plot.js); Liberation Sans has the
# metrics of Arial and Helvetica, which the journal presets ask for.
RUN apt-get update && apt-get install -y --no-install-recommends nodejs fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /opt/application/requirements.txt
RUN --mount=type=secret,id=ca,required=false \
    if [ -s /run/secrets/ca ]; then export PIP_CERT=/run/secrets/ca; fi \
    && pip install --no-cache-dir -r /opt/application/requirements.txt \
    && pip freeze > /opt/application/installed.txt

# Asymille, at ONE commit of its public repository: its engine and the scripts
# of its page, and nothing else of it. The commit is part of what the image is.
ARG ASYMILLE_COMMIT=af4877880fe06d3a872862666486a2bc4670b461
ADD https://github.com/SciBlocks/fit/archive/${ASYMILLE_COMMIT}.tar.gz /tmp/asymille.tar.gz
RUN mkdir -p /opt/asymille \
    && tar -xzf /tmp/asymille.tar.gz -C /opt/asymille --strip-components=1 \
         "fit-${ASYMILLE_COMMIT}/asymille" "fit-${ASYMILLE_COMMIT}/page/js" \
    && rm -rf /tmp/asymille.tar.gz /opt/asymille/asymille/web \
    && test -f /opt/asymille/asymille/fitting.py && test -f /opt/asymille/page/js/plot.js

# The one command of the application.
COPY --chmod=755 asymille_job.py /opt/application/asymille_job.py
COPY page.js /opt/application/page.js
RUN ln -s /opt/application/asymille_job.py /usr/local/bin/asymille-job

# matplotlib's list of the fonts of this image, made once here: a job copies it
# instead of spending two seconds making its own (see asymille_job.py).
RUN MPLCONFIGDIR=/opt/application/fonts python -c "import matplotlib.font_manager" \
    && python -m compileall -q /opt/asymille/asymille /opt/application/asymille_job.py

ENV ASYMILLE_HOME=/opt/asymille ASYMILLE_COMMIT=${ASYMILLE_COMMIT} \
    ASYMILLE_FONTS=/opt/application/fonts PYTHONDONTWRITEBYTECODE=1

# Where this image comes from. The registry reads `source` to attach the image
# to its repository: without it, a first push from a workflow has no repository
# to take its permissions from.
LABEL org.opencontainers.image.source="https://github.com/SciBlocks-packs/haps" \
      org.opencontainers.image.description="The asymille HAPS application: Asymille's engine and page at one commit, and the command asymille-job" \
      org.opencontainers.image.revision="${ASYMILLE_COMMIT}"

# For `docker run`. Apptainer runs as whoever starts it, whatever this says.
RUN useradd --create-home runner
USER runner
ENTRYPOINT ["asymille-job"]
