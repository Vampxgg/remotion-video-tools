import os

import azure.functions as func

app = func.FunctionApp()

if os.environ.get("CREDIT_MODE") == "audit":
    from azure_credits.job import run

    # One monitored timer prevents overlapping invocations across workers.
    @app.timer_trigger(
        schedule="0 0,10 1,10,15 * * *",
        arg_name="timer",
        run_on_startup=True,
        use_monitor=True,
    )
    @app.retry(strategy="fixed_delay", max_retry_count="2", delay_interval="00:02:00")
    def credit_audit(timer: func.TimerRequest):
        run()
elif os.environ.get("CREDIT_MODE") == "view":
    from azure_credits.storage import read
    from azure_credits.web import handle

    @app.route(
        route="usage/credits/{*path}",
        auth_level=func.AuthLevel.ANONYMOUS,
        methods=["GET", "POST"],
    )
    def credit_report(req: func.HttpRequest) -> func.HttpResponse:
        code, headers, body = handle(
            req.method,
            req.route_params.get("path", ""),
            {k.lower(): v for k, v in req.headers.items()},
            req.get_body(),
            read,
        )
        return func.HttpResponse(body, status_code=code, headers=headers)
