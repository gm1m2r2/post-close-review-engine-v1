"""CLI entrypoint. One binary, multiple commands:

    review-engine server         # start the FastAPI server
    review-engine scheduler      # start the APScheduler process
    review-engine run-once       # run one pipeline pass synchronously
    review-engine attribution    # run one attribution pass synchronously
    review-engine dashboard      # regenerate dashboard HTML once
    review-engine demo           # run the local end-to-end demo (no creds needed)

Designed so the same image runs as a web server pod, a scheduler pod, or
a one-off cron job pod just by changing the command.
"""
from __future__ import annotations

import sys

import click


@click.group()
def cli():
    """Opendoor Post-Close Review Engine."""


@cli.command()
def server():
    """Start the FastAPI HTTP server."""
    import uvicorn
    from .config import get_settings
    settings = get_settings()
    uvicorn.run(
        "src.server:app",
        host=settings.server_host,
        port=settings.server_port,
        log_config=None,  # we configure structlog ourselves
        workers=1,         # add more in front of a load balancer
    )


@cli.command()
def scheduler():
    """Start the APScheduler background process."""
    from . import scheduler as sched_mod
    sched_mod.main()


@cli.command()
def run_once():
    """Run one pipeline pass synchronously. Useful for ops cron-style triggers."""
    from . import scheduler as sched_mod
    sched_mod.job_pipeline_pass()


@cli.command()
def attribution():
    """Run one attribution pass synchronously."""
    from . import scheduler as sched_mod
    sched_mod.job_attribution_pass()


@cli.command()
def dashboard():
    """Regenerate the dashboard HTML from Snowflake."""
    from . import scheduler as sched_mod
    sched_mod.job_dashboard_regen()


@cli.command()
def demo():
    """Run the local end-to-end demo against mock data."""
    import subprocess
    subprocess.check_call([sys.executable, "demo/run_demo.py"])


if __name__ == "__main__":
    cli()
