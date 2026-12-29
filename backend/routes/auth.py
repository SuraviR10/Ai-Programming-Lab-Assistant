"""
Authentication Routes
POST /api/auth/login — authenticates student or faculty and returns profile state
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import get_db, User

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    user_id: str
    role: str = "student"


@router.post("/login")
def login(request: LoginRequest, db: Session = Depends(get_db)):
    user_id = request.user_id.strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required.")
    
    # Query user from DB
    user = db.query(User).filter(User.user_id == user_id).first()
    
    if not user:
        # Auto-provision user for seamless lab access if not existing
        role = request.role if request.role in ["student", "faculty"] else "student"
        full_name = ("Student " + user_id) if role == "student" else ("Dr. " + user_id)
        user = User(
            user_id=user_id,
            full_name=full_name,
            role=role,
            email=f"{user_id.lower()}@college.edu",
            current_xp=0,
            level=1,
            rank="Novice Coder" if role == "student" else "Faculty Officer",
            streak_days=1 if role == "student" else 0,
            section="A"
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    return {
        "success": True,
        "user_id": user.user_id,
        "full_name": user.full_name,
        "role": user.role,
        "email": user.email or f"{user.user_id.lower()}@college.edu",
        "current_xp": user.current_xp,
        "level": user.level,
        "rank": user.rank,
        "streak_days": user.streak_days,
        "section": user.section
    }
