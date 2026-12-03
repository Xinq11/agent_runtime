"""Expense assistant HTTP application with metrics, trace dashboards and log shipping."""
import asyncio
from contextlib import asynccontextmanager, suppress
import os

from fastapi import Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg import sql

from agent_runtime.api.main import create_app
from enterprise_expense import EnterpriseExpensePlugin
from enterprise_expense.telemetry import Telemetry


def configure_reader(store, password):
    with store.transaction() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname='grafana_reader'")
        if cur.fetchone() is None:
            cur.execute("CREATE ROLE grafana_reader LOGIN")
        cur.execute(sql.SQL("ALTER ROLE grafana_reader PASSWORD {}").format(sql.Literal(password)))
        cur.execute("GRANT USAGE ON SCHEMA public TO grafana_reader")
        cur.execute("GRANT SELECT ON runtime_traces, agent_spans TO grafana_reader")


@asynccontextmanager
async def observability(store, client):
    if password := os.getenv("GRAFANA_PG_PASSWORD"):
        await asyncio.to_thread(configure_reader, store, password)
    telemetry = Telemetry(store, client)
    worker = asyncio.create_task(telemetry.push())
    try:
        yield telemetry
    finally:
        try:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(telemetry.queue.join(), 3)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker


app = create_app(extensions=[EnterpriseExpensePlugin()], observability=observability)


@app.get("/metrics")
def metrics(request: Request):
    return Response(generate_latest(request.app.state.runtime.obs.prom),
                    headers={"Content-Type": CONTENT_TYPE_LATEST})
