"""Video generation configuration console."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.models.base import get_db
from app.services.video_generation_config import (
    VideoConfigConflict,
    VideoConfigError,
    public_settings,
    read_settings,
    update_settings,
)

router = APIRouter()


@router.get("")
def get_config(db: Session = Depends(get_db)):
    try:
        return public_settings(read_settings(db))
    except VideoConfigError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.put("")
def save_config(payload: dict, db: Session = Depends(get_db)):
    try:
        return update_settings(db, payload)
    except VideoConfigConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except VideoConfigError as exc:
        raise HTTPException(422, str(exc)) from exc
