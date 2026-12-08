from fastapi import FastAPI

app = FastAPI(title="PaySplit API")

@app.get("/health")
def health():
    return {"status": "ok"}