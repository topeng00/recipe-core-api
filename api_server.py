from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from recipe_extractor import (
    COOKIES_PATH,
    MODEL_NAME,
    _clean_error_text,
    extract_recipe_from_image,
    extract_recipe_from_text,
    extract_recipe_from_url,
)

app = FastAPI(title="Smart Recipe Extractor API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class UrlRequest(BaseModel):
    url: str


class TextRequest(BaseModel):
    text: str


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "model": MODEL_NAME,
        "cookies_loaded": COOKIES_PATH.exists(),
    }


@app.post("/extract/url")
def api_extract_url(req: UrlRequest):
    try:
        return extract_recipe_from_url(req.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=_clean_error_text(str(e)))


@app.post("/extract/text")
def api_extract_text(req: TextRequest):
    try:
        return extract_recipe_from_text(req.text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=_clean_error_text(str(e)))


@app.post("/extract/image")
def api_extract_image(file: UploadFile = File(...)):
    try:
        image_bytes = file.file.read()
        mime_type = file.content_type or "image/jpeg"
        return extract_recipe_from_image(image_bytes, mime_type=mime_type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=_clean_error_text(str(e)))