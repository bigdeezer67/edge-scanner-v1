"""
Nexora Research Lab Page Router
===============================

Phase 3 UI route. The page is intentionally separated from the Research API:
- /research-lab renders the browser interface
- /api/research/* supplies JSON analytics data
"""

from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates


router = APIRouter(tags=["Research Lab UI"])
templates = Jinja2Templates(directory="app/templates")


@router.get("/research-lab")
def research_lab_page(request: Request):
    return templates.TemplateResponse(
        "research_lab.html",
        {
            "request": request,
        },
    )