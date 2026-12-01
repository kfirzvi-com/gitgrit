---
title: "Try GitGrit Locally"
description: "Run GitGrit on your laptop in about 15 minutes: clone it, start it, connect a repo with a token, and see your first grade before you roll it out to your company."
---

# Try It Locally

Run GitGrit on your own machine to see it work on your repositories before
you set it up for your company. It takes about 15 minutes and needs no
OAuth apps, domains or certificates.

!!! note "This is a trial, not a deployment"
    The local setup runs Django's development server with debug settings.
    Use it to evaluate GitGrit. For your team, use the
    [cloud product](../getting-started/quickstart.md) or a proper
    [self-hosted install](index.md).

## What you need

- **Docker**, running. GitGrit's Postgres runs in it, and so does every standard (each one runs in an isolated sandbox container).
- **[uv](https://docs.astral.sh/uv/getting-started/installation/)**. It installs Python 3.13 for you if you don't have it.
- **git**.
- A **personal access token** for GitHub or GitLab, with read access to one or two repositories you want to try.
- Port **5432** free for Postgres, and port **8000** for GitGrit.

## 1. Get the code

```bash
git clone https://github.com/kfirzvi-com/gitgrit.git
cd gitgrit
echo "DEBUG=True" > .env
echo "DOCKER_HOST=$(docker context inspect --format '{{.Endpoints.docker.Host}}')" >> .env
```

- `DEBUG=True` switches on local defaults: a development secret key and database password, so you don't have to generate any. Without it GitGrit refuses to start.
- `DOCKER_HOST` points GitGrit at the Docker your `docker` command uses. Docker Desktop and OrbStack on macOS don't always provide the default socket, and without this line every standard fails with `Error while fetching server API version`.

## 2. Install and prepare

```bash
docker compose up -d     # Postgres (and Mailpit, a local inbox at http://localhost:8025)
uv sync                  # Python dependencies
uv run poe sandbox       # build the sandbox image standards run in
uv run poe migrate       # create the database tables
uv run poe seed          # load the marketplace standards and packs
```

The sandbox build takes a few minutes the first time.

## 3. Start GitGrit

GitGrit has two processes: the web app, and a worker that runs the
standards. Start each in its own terminal, from the `gitgrit` folder:

=== "Terminal 1: web app"

    ```bash
    uv run poe dev
    ```

=== "Terminal 2: worker"

    ```bash
    uv run poe worker
    ```

!!! warning "Don't skip the worker"
    The web app only queues standard runs. Without the worker, results stay
    on "running" forever.

## 4. Create your admin account

Open [http://localhost:8000](http://localhost:8000). A fresh install sends
you to **Set up GitGrit**, which asks for a setup token. Copy it from the
web app's terminal (`GitGrit has no users yet. Open /setup/?token=…`), or
print it:

```bash
uv run python manage.py setup_token
```

Enter the token, an email and a password, and click **Create admin**.

![Set up GitGrit: create the admin account](../images/local/01-setup-admin.jpg){ .gg-shot .gg-shot--narrow loading=lazy }

Then name your first workspace and click **Create**. You're its owner.

![Create your first workspace](../images/local/02-create-workspace.jpg){ .gg-shot .gg-shot--narrow loading=lazy }

## 5. Connect your repositories

1. Open **Marketplace**, pick **Repository Hygiene**, and click **Install All**.
2. Go to **Dashboard** and click **Connect git platform**.
3. Pick **GitHub** or **GitLab**, paste your personal access token, and click **Add Connection**. **How to generate a token?** lists the permissions it needs.
4. GitGrit takes you to **Add Project** and lists your repositories. Click **Select** next to one.
5. Under **Attach standards**, check the box in the table's header, click **Attach**, then **Add Project**.

The standards start running right away. Within a minute the project page
shows its grade, and **Results** shows what passed, what failed and why.
[Adding Projects](../getting-started/projects.md) and
[Writing Standards](../getting-started/standards.md) work the same
locally as in the cloud.

!!! info "Pushes don't trigger runs locally"
    GitHub and GitLab can't reach `localhost`, so GitGrit can't register a
    webhook on your repository. It warns "Project added but webhook
    registration failed"; that's expected locally. To
    run the standards again, open the project's **Results** tab and click
    **Run on latest commit**.

## Stop or start over

```bash
# Stop: Ctrl+C in both terminals, then
docker compose stop

# Start over with an empty database
docker compose down -v
```

## Taking it to your company

When you've seen enough, pick where your team's GitGrit lives:

- **[Cloud](../getting-started/quickstart.md)**: nothing to operate, connect with the GitHub App, and pushes are checked automatically. See [pricing](../pricing.md).
- **[Self-hosted](index.md)**: run it in your own network, including air-gapped environments with a self-hosted GitLab.
