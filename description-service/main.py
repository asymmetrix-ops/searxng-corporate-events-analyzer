from fastapi import FastAPI

from schemas import DescriptionRequest, DescriptionResponse
from service import generate

app = FastAPI(title="description-service")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/generate-description", response_model=DescriptionResponse)
def generate_description(payload: DescriptionRequest):
    return generate(payload)
