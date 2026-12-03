"""RightSizer HTTP API + dashboard.  Run: uvicorn rightsizer.api:app --port 8403"""

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .engine import InputError, Policy, analyze

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "samples" / "shop-cluster-7d.csv"
MAX_BODY = 25_000_000

app = FastAPI(
    title="RightSizer", version=__version__, description="Kubernetes requests/limits recommendations from real usage."
)


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return JSONResponse({"detail": "request is too large (max 25 MB)"}, status_code=413)
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path == "/":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
        )
    return response


class PolicyIn(BaseModel):
    margin: float = Field(default=0.15, ge=0, le=2)
    half_life_h: float = Field(default=24, ge=0.5, le=720)
    set_cpu_limit: bool = False
    price_vcpu_hour: float = Field(default=0.0316, ge=0, le=10)
    price_gib_hour: float = Field(default=0.0042, ge=0, le=10)


class AnalyzeRequest(BaseModel):
    csv: str | None = Field(default=None, max_length=MAX_BODY)
    policy: PolicyIn = Field(default_factory=PolicyIn)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.post("/api/analyze")
def post_analyze(body: AnalyzeRequest) -> dict:
    text = body.csv if body.csv else SAMPLE.read_text(encoding="utf-8")
    try:
        result = analyze(text, Policy(**body.policy.model_dump()))
    except InputError as exc:
        raise HTTPException(422, str(exc)) from exc
    result["source"] = "upload" if body.csv else "sample: shop-cluster-7d.csv (synthetic)"
    return result


@app.get("/api/sample.csv", include_in_schema=False)
def sample_csv() -> FileResponse:
    return FileResponse(SAMPLE, media_type="text/csv", filename="shop-cluster-7d.csv")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")
