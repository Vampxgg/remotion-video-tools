"""Independent local-only control server; use scripts/start_boss_control.ps1."""
from api.boss_control import create_app

app = create_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("boss_control_server:app", host="127.0.0.1", port=2927, workers=1)
