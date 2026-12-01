FROM python:3.13-slim

# Debian security fixes published since the python:3.13-slim tag was last
# rebuilt.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# LiteLLM powers LLM-based standards (provider abstraction + the agentic loop in
# llm.py). It pulls pydantic. This is the sandbox image's first runtime dep and
# grows it to a few hundred MB — note the impact on the air-gap bundle size.
# Pinned to 1.88.6 (latest 1.88.x patch): 1.89+ lazily imports litellm.proxy ->
# fastapi during completion() with tools, which isn't installed here and would
# crash standard execution. Keep in lockstep with the app's pyproject pin.
# pip is removed afterwards: nothing in the sandbox installs packages, and a
# standard shouldn't be able to either.
RUN pip install --no-cache-dir litellm==1.88.6 && pip uninstall -y pip

COPY providers/ /providers/
COPY project_context.py /project_context.py
COPY standard_log.py /standard_log.py
COPY llm.py /llm.py
COPY entrypoint.py /entrypoint.py

# Standards are user-supplied code: run them as an unprivileged user, not
# root. Everything they read is mounted read-only and world-readable, and
# /tmp is a tmpfs; HOME points there so libraries that cache under ~ can.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
ENV HOME=/tmp
USER sandbox

# Version stamp baked at build time. Empty for ad-hoc builds; the airgap
# bundle script passes both via --build-arg so operators can prove which
# source tree the bundled sandbox image came from. Symmetric with the
# app image's stamping — both ship together and either could drift.
ARG GIT_SHA=""
ARG GIT_TAG=""
ENV GIT_SHA=$GIT_SHA \
    GIT_TAG=$GIT_TAG

ENTRYPOINT ["python", "/entrypoint.py"]
