"""Start from the interactive Windows session with .venv-ocr."""

from api.boss_ocr_control import create_app

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=2937, workers=1, access_log=False)
